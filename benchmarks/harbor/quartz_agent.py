"""Harbor BaseInstalledAgent adapter for quartz-agent."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import uuid
from typing import Annotated, Literal, override

from pydantic import AliasChoices, Field

from harbor.agents.agent_auth_resolution import (
    ModelConnectionSpec,
    ProviderAccess,
    require_model_api_key,
)
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.agents.options import Cli, InstalledAgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

DEFAULT_QUARTZ_VERSION = "0.76.0"

_PROVIDER_KEY_ENV: dict[str, str] = {
    "openrouter": "OPENROUTER_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}


class QuartzOptions(InstalledAgentOptions):
    reasoning_effort: Annotated[
        Literal["low", "medium", "high", "max", "xhigh"] | None,
        Cli("--effort"),
    ] = Field(
        default=None,
        validation_alias=AliasChoices("reasoning_effort", "effort"),
        description="Reasoning effort level passed to `quartz --effort`.",
    )
    provider: str | None = Field(
        default=None,
        description="Explicit `quartz --provider` override (default: inferred from model prefix).",
    )
    no_meter: Annotated[
        bool,
        Cli("--no-meter"),
    ] = Field(
        default=False,
        description="Disable the per-turn [harness] meter via `quartz --no-meter`.",
    )
    wheel_path: str | None = Field(
        default=None,
        description="Optional local .whl path to upload and install instead of PyPI.",
    )
    binary_path: str | None = Field(
        default=None,
        description="Optional local static Go quartz binary to upload into ~/.local/bin/quartz.",
    )


class QuartzAgent(BaseInstalledAgent):
    """Installs released `quartz-agent` via `uv` and runs `quartz -p` headlessly."""

    capabilities = AgentCapabilities(
        base_url=False,
        reasoning_effort=True,
        atif=False,
        resume=False,
        skills=False,
        mcp_servers=False,
    )
    MODEL_CONNECTION = ModelConnectionSpec(
        base_url_destination_names={"default": None},
        agent_provider_access=ProviderAccess(
            api_key_candidate_names=[
                "OPENROUTER_API_KEY",
                "OPENCODE_GO_API_KEY",
                "OPENAI_API_KEY",
                "DEEPSEEK_API_KEY",
            ],
            base_url_candidate_names=[],
        ),
    )

    options_model = QuartzOptions
    options: QuartzOptions

    _OUTPUT_FILENAME = "quartz.txt"
    _DB_FILENAME = "quartz.db"
    _REMOTE_AUTH_PATH = "/tmp/harbor-quartz-auth.json"

    @classmethod
    @override
    def check_model_credentials(cls, connection, *, kwargs, env, explicit_env=None):
        require_model_api_key(connection, cls.name(), allow_empty=True)

    @staticmethod
    @override
    def name() -> str:
        return "quartz"

    @override
    def get_version_command(self) -> str | None:
        return 'export PATH="$HOME/.local/bin:$PATH"; quartz --version'

    @override
    def parse_version(self, stdout: str) -> str:
        return stdout.strip().splitlines()[-1].strip()

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        if self.options.binary_path:
            from pathlib import Path

            local_bin = Path(self.options.binary_path).expanduser().resolve()
            remote_tmp = f"/tmp/{local_bin.name}"
            await environment.upload_file(local_bin, remote_tmp)
            await self.exec_as_agent(
                environment,
                command=(
                    "set -euo pipefail; "
                    'mkdir -p "$HOME/.local/bin"; '
                    f'mv {shlex.quote(remote_tmp)} "$HOME/.local/bin/quartz"; '
                    'chmod 0755 "$HOME/.local/bin/quartz"; '
                    'export PATH="$HOME/.local/bin:$PATH"; '
                    "quartz --version"
                ),
            )
            return
        if self.options.wheel_path:
            from pathlib import Path

            local_wheel = Path(self.options.wheel_path).expanduser().resolve()
            remote_wheel = f"/tmp/{local_wheel.name}"
            await environment.upload_file(local_wheel, remote_wheel)
            pkg_spec = remote_wheel
        else:
            version = self._version or DEFAULT_QUARTZ_VERSION
            pkg_spec = "quartz-agent" if version == "latest" else f"quartz-agent=={version}"
        await self.ensure_system_dependencies(environment, ("curl",))
        await self.exec_as_agent(
            environment,
            command=(
                "set -euo pipefail; "
                'export PATH="$HOME/.local/bin:$PATH"; '
                "if ! command -v uv >/dev/null 2>&1; then "
                "  curl -LsSf https://astral.sh/uv/install.sh | sh; "
                "fi; "
                f"uv tool install --force --python 3.14 {shlex.quote(pkg_spec)}; "
                "quartz --version"
            ),
        )

    def _split_provider_and_model(self) -> tuple[str, str]:
        if not self.model_name:
            raise ValueError("Model name must be specified (e.g. openrouter/meta/muse-ember-1.1:free)")
        if self.options.provider:
            provider = self.options.provider
            prefix = f"{provider}/"
            model_id = self.model_name[len(prefix) :] if self.model_name.startswith(prefix) else self.model_name
            return provider, model_id
        provider, sep, rest = self.model_name.partition("/")
        if sep and provider in _PROVIDER_KEY_ENV:
            return provider, rest
        parsed_provider, parsed_model = self._parse_model_name(self.model_name)
        return parsed_provider or "auto", parsed_model

    @override
    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        provider, model_id = self._split_provider_and_model()
        env: dict[str, str] = dict(self.model_connection.env)

        key_env_name = _PROVIDER_KEY_ENV.get(provider)
        api_key: str | None = None
        if key_env_name:
            api_key = env.get(key_env_name) or self._get_env(key_env_name) or os.environ.get(key_env_name)
        if not api_key:
            api_key = self.model_connection.api_key
        if api_key:
            auth_payload = json.dumps({provider: {"api_key": api_key}}, indent=2) + "\n"
            await self._upload_config_text(
                environment,
                content=auth_payload,
                remote_path=self._REMOTE_AUTH_PATH,
                filename="auth.json",
            )
            await self.exec_as_agent(
                environment,
                command=f"chmod 600 {shlex.quote(self._REMOTE_AUTH_PATH)}",
            )
            env["QUARTZ_AUTH_FILE"] = self._REMOTE_AUTH_PATH

        db_path = self.environment_logs_dir / self._DB_FILENAME
        output_path = self.environment_logs_dir / self._OUTPUT_FILENAME
        env["QUARTZ_DB_PATH"] = str(db_path)

        instruction_shell_var = f"quartz_instruction_{uuid.uuid4().hex}"
        instruction_env_var = instruction_shell_var.upper()
        env[instruction_env_var] = instruction

        cli_flags = self.build_cli_flags()
        if cli_flags:
            cli_flags += " "

        log_path = shlex.quote(str(output_path))
        await self.exec_as_agent(
            environment,
            command=(
                f'{instruction_shell_var}="${instruction_env_var}"; '
                f"unset {instruction_env_var}; "
                'export PATH="$HOME/.local/bin:$PATH"; '
                f"mkdir -p {shlex.quote(str(self.environment_logs_dir))}; "
                "status=0; "
                f"quartz -p \"${instruction_shell_var}\" "
                f"--provider {shlex.quote(provider)} "
                f"--model {shlex.quote(model_id)} "
                f"{cli_flags}"
                f"> {log_path} 2>&1 || status=$?; "
                'if [ "$status" != 0 ]; then '
                f"  tail -c 8192 {log_path} >&2; "
                '  exit "${status:-1}"; '
                "fi"
            ),
            env=env,
        )

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        db_path = self.logs_dir / self._DB_FILENAME
        if not db_path.exists():
            return
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(input_tokens), 0),
                        COALESCE(SUM(output_tokens), 0),
                        COALESCE(SUM(cache_read_tokens), 0),
                        COALESCE(SUM(cost_usd), 0.0),
                        COUNT(*)
                    FROM usage_events
                    """
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self.logger.debug(f"Failed to read Quartz usage DB {db_path}: {exc}")
            return

        if row is None:
            return
        input_tokens, output_tokens, cache_tokens, cost_usd, event_count = row
        context.n_input_tokens = int(input_tokens or 0)
        context.n_output_tokens = int(output_tokens or 0)
        context.n_cache_tokens = int(cache_tokens or 0)
        context.cost_usd = float(cost_usd or 0.0)
        context.metadata = {**(context.metadata or {}), "llm_calls": int(event_count or 0)}
