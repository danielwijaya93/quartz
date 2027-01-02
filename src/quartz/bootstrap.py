"""Transport-neutral construction of a live `AgentRuntime`.

`cli/app.py` used to build the runtime inline from an `argparse.Namespace`: it read
`args.*` throughout, printed a red line on a credential problem, and called
`sys.exit(1)` when a resume target was missing. A library caller can do neither: it
has no command line, and it must not kill the process because one named session no
longer exists. So the *decisions* live here, expressed as a plain dataclass and
typed exceptions; each front end (terminal, headless) decides how to report them.

Layer note: this module sits above `core/` (it composes the provider, the kernel and
the session) and below `cli/`, which supplies the argparse adapter. It must not
import `quartz.tui` or `quartz.cli`; `tests/test_bootstrap.py` enforces that, because
importing a front end from here would make the headless entry point depend on the
terminal one.

Callers are responsible for process-level environment setup. `cli/app.py` calls
`_load_env_files()` before building a runtime; any other caller must do the same (or
supply configuration another way) before calling `build_runtime`.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quartz.core.loop import TurnUsage
from quartz.core.progress import resolve_every
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import (
    AgentRuntime,
    ModelConfig,
    RuntimeOptions,
    SessionState,
    ViewConfig,
)
from quartz.core.scratch import session_scratch_dir
from quartz.core.session import Session
from quartz.errors import SessionNotFoundError
from quartz.kernel.client import KernelClient
from quartz.providers.registry import resolve_context_tokens, resolve_effort
from quartz.providers.selection import build_provider
from quartz.settings import load_settings

logger = logging.getLogger(__name__)

__all__ = ["BootstrapOptions", "build_runtime"]


@dataclasses.dataclass(frozen=True)
class BootstrapOptions:
    """Everything `build_runtime` needs, with no reference to a command line.

    One field per input the old `_build_runtime(args)` read off the namespace. The
    terminal adapter fills it from argparse.
    """

    cwd: Path
    # `None` (or "") means "resolve automatically", exactly like the terminal's
    # `--provider auto` default -- NOT "no provider". `build_runtime` applies the
    # coercion, so no caller has to remember it. An explicit name still wins.
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    # Maps to `args.prompt`: non-None means headless. It only affects the system
    # prompt and the progress default; it is not "no output".
    headless: bool = False
    resume_id: str | None = None
    fork: bool = False
    cont: bool = False
    verbose: bool = False
    # Whether output is plain text. The terminal derives this from `--prompt` and
    # TTY detection; headless runs set it directly.
    plain_output: bool = False
    progress_every: int | None = None
    # Recorded in the session's `meta` record. Terminal entry points leave the
    # `core.session.ORIGIN_CLI` default; the channel gateway passes
    # `ORIGIN_CHANNEL` so resume-latest in a terminal skips channel sessions.
    origin: str = "cli"
    compact_reserve_tokens: int | None = None
    keep_recent_tokens: int | None = None
    max_context_tokens: int | None = None
    client_factory: Callable[[], tuple[Any, ...]] | None = None
    kernel_factory: Any | None = None
    # Model-facing per-turn `[harness]` status footer; enabled by default,
    # disabled via CLI `--no-meter`.
    meter: bool = True
    # Channel Gateway mode: enables channel prompt rules, session-scoped detached
    # job adoption, and defaults progress_every to 0.
    channel: bool = False
    # Share host MCP sessions across concurrent runtimes in the same process.
    shared_host_mcp: bool = False


def _build_kernel(options: BootstrapOptions, cwd: Path) -> Any:
    if options.kernel_factory is not None:
        return options.kernel_factory(cwd=cwd)
    if options.shared_host_mcp or options.channel:
        return KernelClient(
            cwd=cwd,
            shared_host_mcp=options.shared_host_mcp,
            adopt_detached=not options.channel,
        )
    return KernelClient(cwd=cwd)


def _resolve_provider_client(
    options: BootstrapOptions,
    *,
    session_id: str | None = None,
    session_provider: str | None = None,
    session_model: str | None = None,
    session_effort: str | None = None,
) -> tuple[Any, str, str, str, int]:
    """Build the provider client and return ``(client, provider, model, effort, max_ctx)``."""
    if options.client_factory is not None:
        factory_res = options.client_factory()
        if len(factory_res) == 5:
            client, provider_name, model, effort, resolved_ctx = factory_res
            max_ctx = (
                int(resolved_ctx) if resolved_ctx is not None else resolve_context_tokens(provider_name, model, client)
            )
        else:
            client, provider_name, model, effort = factory_res[:4]
            max_ctx = resolve_context_tokens(provider_name, model, client)
        return client, provider_name, model, effort, options.max_context_tokens or max_ctx

    build_kwargs: dict[str, Any] = {
        "provider": options.provider or "auto",
        "model_override": options.model,
        "effort_override": options.effort,
        "session_provider": session_provider,
        "session_model": session_model,
        "session_effort": session_effort,
    }
    if options.channel:
        build_kwargs["shared_http"] = True
    # Startup never blocks on /models (efforts and context tokens refresh in the background).
    # Inspect signature so monkeypatched test doubles without the newer kwargs still work.
    sig_params = inspect.signature(build_provider).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    if has_var_kw or "allow_network" in sig_params:
        build_kwargs["allow_network"] = False
    if session_id and (has_var_kw or "session_id" in sig_params):
        build_kwargs["session_id"] = session_id
    client, provider_name, model, effort = build_provider(**build_kwargs)
    # Resolve from the offline table immediately so startup never blocks on /models;
    # refreshed in the background once the runtime is built.
    max_ctx = resolve_context_tokens(provider_name, model, client=None)
    return client, provider_name, model, effort, options.max_context_tokens or max_ctx


def _load_or_create_session(options: BootstrapOptions, cwd: Path) -> tuple[Session, list[dict[str, Any]], bool]:
    if not (options.cont or options.resume_id):
        return Session.create(cwd, origin=options.origin), [], False
    target_id = (
        Session.resolve_resume_target(options.resume_id, cwd) if options.resume_id else Session.latest_id(cwd=cwd)
    )
    if not target_id:
        raise SessionNotFoundError(cwd)
    active_session, messages = Session.fork(target_id, cwd) if options.fork else Session.load(target_id)
    return active_session, messages, True


def _maybe_refresh_context_tokens(
    options: BootstrapOptions, runtime: AgentRuntime, client: Any, provider_name: str, model: str
) -> None:
    if (
        options.headless
        or options.client_factory is not None
        or not (callable(getattr(client, "list_model_details", None)) or callable(getattr(client, "list_models", None)))
    ):
        return

    def _refresh() -> None:
        try:
            if options.max_context_tokens is None:
                discovered = resolve_context_tokens(provider_name, model, client)
                if discovered > 0 and runtime.client is client and runtime.model == model:
                    runtime.max_context_tokens = discovered
            if runtime.client is client and runtime.model == model:
                resolved_effort = resolve_effort(
                    provider_name,
                    model,
                    override=runtime.effort,
                    override_source="startup-refresh",
                    allow_network=True,
                )
                if resolved_effort and resolved_effort != runtime.effort and runtime.model == model:
                    runtime.effort = resolved_effort
        except Exception:
            logger.debug("Background model metadata refresh failed", exc_info=True)

    threading.Thread(target=_refresh, daemon=True).start()


def _stamp_session_model_config(session: Session, provider_name: str, model: str, effort: str) -> None:
    """Record the resolved triple on the session (best effort).

    New sessions are born with the triple they resolved from the global
    default; resumed sessions keep theirs unless explicit CLI flags resolved
    something else, in which case the resolution wins and is what the next
    resume must restore. A session whose triple cannot be written still runs:
    persistence here is never worth failing startup over.
    """
    if (session.provider, session.model, session.effort) == (provider_name, model, effort):
        return
    try:
        session.set_model_config(provider=provider_name, model=model, effort=effort)
    except Exception:
        logger.debug("Failed to stamp model config on session %s", session.id, exc_info=True)


def build_runtime(options: BootstrapOptions) -> tuple[AgentRuntime, bool]:
    """Build a live runtime around a started kernel. Returns ``(runtime, resumed)``.

    Starts the kernel on a thread *before* building the provider so startup overlaps
    the kernel handshake with provider setup. Closes the kernel on any failure.
    """
    cwd = options.cwd.resolve()
    settings = load_settings()
    kernel = _build_kernel(options, cwd)
    kernel_err: list[BaseException] = []

    def _start_kernel() -> None:
        try:
            kernel.start()
        except BaseException as exc:
            kernel_err.append(exc)

    kernel_thread = threading.Thread(target=_start_kernel, daemon=True)
    kernel_thread.start()
    try:
        try:
            # Load (or create) the session first: a resumed session's persisted
            # provider/model/effort outranks the global default, so resolution
            # needs the session's triple before it builds a client.
            active_session, messages, resumed = _load_or_create_session(options, cwd)
            scratch_dir = session_scratch_dir(active_session.id, create=False)
            client, provider_name, model, effort, max_context_tokens = _resolve_provider_client(
                options,
                session_id=active_session.id,
                session_provider=active_session.provider,
                session_model=active_session.model,
                session_effort=active_session.effort,
            )
            system_prompt = build_system_prompt(
                cwd,
                headless=options.headless,
                channel=options.channel,
                meter=options.meter,
                scratch_dir=scratch_dir,
                no_reply_enabled=settings.no_reply_enabled,
            )
        finally:
            kernel_thread.join()
        if kernel_err:
            raise kernel_err[0]

        _stamp_session_model_config(active_session, provider_name, model, effort)
        if options.channel:
            kernel.configure(
                headless=options.headless,
                channel=True,
                inline_wait_s=settings.headless_inline_wait_s,
                scratch_dir=scratch_dir,
                session_id=active_session.id,
            )
        else:
            kernel.configure(
                headless=options.headless,
                channel=False,
                inline_wait_s=settings.headless_inline_wait_s,
                scratch_dir=scratch_dir,
                env_session_id=active_session.id,
            )

        compact_reserve_tokens = (
            options.compact_reserve_tokens
            if options.compact_reserve_tokens is not None
            else settings.compact_reserve_tokens
        )
        keep_recent_tokens = (
            options.keep_recent_tokens if options.keep_recent_tokens is not None else settings.keep_recent_tokens
        )
        runtime = AgentRuntime.from_configs(
            cwd=cwd,
            kernel=kernel,
            client=client,
            model_config=ModelConfig(
                provider_name=provider_name,
                model=model,
                effort=effort,
                system_prompt=system_prompt,
                max_context_tokens=max_context_tokens,
                compact_reserve_tokens=compact_reserve_tokens,
                keep_recent_tokens=keep_recent_tokens,
            ),
            session_state=SessionState(
                session=active_session,
                messages=messages,
                usage=TurnUsage.from_dict(active_session.last_usage),
            ),
            view_config=ViewConfig(verbose=options.verbose, plain_output=options.plain_output),
            options=RuntimeOptions(
                headless=options.headless,
                channel=options.channel,
                progress_every=resolve_every(
                    options.progress_every,
                    headless=options.headless or options.channel,
                    default=(
                        active_session.progress_every
                        if active_session.progress_every is not None
                        else settings.progress_every
                    ),
                ),
                notifications=settings.notifications,
                meter=options.meter,
            ),
        )
        _maybe_refresh_context_tokens(options, runtime, client, provider_name, model)
        return runtime, resumed
    except BaseException:
        kernel.close()
        raise
