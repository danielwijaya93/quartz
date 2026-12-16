"""The transport-independent half of slash commands: results, not printing.

Every test here talks to `quartz.core.commands` only. That is the point of the
module -- if a command can be exercised without a terminal, another front end can
run it too.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.core.commands import COMMAND_REGISTRY, CommandResult
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session

#: Commands with no core handler: the terminal front end owns their execution.
TERMINAL_ONLY = {"/login", "/logout", "/session", "/continue", "/image"}

KINDS = {"text", "list", "error"}


class _FakeKernel:
    """The slice of `KernelClient` commands actually touch."""

    dirty = False

    def __init__(self) -> None:
        self.vars: dict[str, str] = {}
        self.jobs: list[dict[str, object]] = []
        self.restarts = 0

    def list_vars(self) -> dict[str, str]:
        return self.vars

    def list_helpers(self) -> dict[str, object]:
        return {
            "helpers": [
                {"name": "bash", "source": "builtin", "signature": "bash(cmd)", "doc": "Run it"},
                {"name": "zap", "source": "custom", "signature": "zap()", "doc": "Custom"},
            ],
            "warnings": ["zap shadows nothing"],
        }

    def running_bash_jobs(self) -> list[dict[str, object]]:
        return self.jobs

    def restart(self) -> None:
        self.restarts += 1


def _make_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    return AgentRuntime(
        cwd=tmp_path,
        kernel=_FakeKernel(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=Session.create(tmp_path),
        messages=[{"role": "user", "content": "hello"}],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=True,
        headless=True,
    )


def _run(rt: AgentRuntime, name: str, arg: str = "") -> CommandResult | None:
    cmd = COMMAND_REGISTRY.get(name)
    assert cmd is not None, f"{name} is not registered"
    assert cmd.handler is not None, f"{name} only runs in the terminal"
    return cmd.handler(rt, arg)


async def _run_async(rt: AgentRuntime, name: str, arg: str = "") -> CommandResult | None:
    cmd = COMMAND_REGISTRY.get(name)
    assert cmd is not None and cmd.handler is not None, f"{name} has no core handler"
    raw = cmd.handler(rt, arg)
    return await raw if inspect.isawaitable(raw) else raw


def test_the_registry_lists_every_command_once() -> None:
    names = [cmd.name for cmd in COMMAND_REGISTRY.list_commands()]
    assert len(names) == len(set(names))
    assert set(names) == {
        "/login",
        "/logout",
        "/model",
        "/effort",
        "/rename",
        "/continue",
        "/image",
        "/helpers",
        "/session",
        "/usage",
        "/compact",
        "/settings",
        "/mcp",
        "/prompt",
        "/reset",
        "/jobs",
        "/schedule",
        "/todo",
        "/help",
        "/theme",
        "/exit",
    }


def test_aliases_resolve_to_their_command() -> None:
    assert COMMAND_REGISTRY.get("/quit") is COMMAND_REGISTRY.get("/exit")
    assert COMMAND_REGISTRY.get("/nope") is None


def test_effort_command_changes_only_effort_and_only_for_this_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.providers.registry import load_model_config

    rt = _make_rt(tmp_path, monkeypatch)
    client_before = rt.client

    res = _run(rt, "/effort", "low")

    assert res is not None and res.kind == "text"
    assert rt.effort == "low"
    assert rt.client is client_before
    assert rt.model == "deepseek-flash"
    rt.active_session.save_messages(rt.messages)
    loaded, _ = Session.load(rt.active_session.id, sessions_dir=rt.active_session.sessions_dir)
    assert loaded.effort == "low"
    assert load_model_config() == {}


def test_effort_command_rejects_unsupported_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)

    res = _run(rt, "/effort", "ultra")

    assert res is not None and res.kind == "error"
    assert rt.effort == "high"


def test_effort_command_without_arg_lists_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)

    res = _run(rt, "/effort", "")

    assert res is not None and res.kind == "text"
    assert "high" in res.body
    assert rt.effort == "high"


async def test_every_command_returns_a_documented_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler either says something (`CommandResult`) or says nothing (`/exit`)."""
    rt = _make_rt(tmp_path, monkeypatch)
    for cmd in COMMAND_REGISTRY.list_commands():
        if cmd.exits:
            assert await _run_async(rt, cmd.name) is None, "/exit leaves; it has nothing to render"
            continue
        if cmd.handler is None:
            assert cmd.name in TERMINAL_ONLY, f"{cmd.name} has no handler but is not terminal-only"
            continue
        result = await _run_async(rt, cmd.name)
        assert isinstance(result, CommandResult), f"{cmd.name} returned {result!r}"
        assert result.kind in KINDS, f"{cmd.name} returned kind={result.kind!r}"


#: Commands that must answer while a turn is running. They either touch only local
#: state or read a value the kernel already pushed; none of them waits on the worker.
#: `/jobs` belongs here because its whole purpose is showing the background work that a
#: running turn kicked off -- queueing it behind that turn made it answer the wrong
#: question, which is the bug this set exists to keep fixed.
IMMEDIATE = {"/jobs", "/schedule", "/settings", "/help", "/theme"}


def test_the_immediate_commands_are_exactly_the_ones_that_never_wait() -> None:
    """The dock runs these beside a live turn, so the set must not drift silently."""
    immediate = {cmd.name for cmd in COMMAND_REGISTRY.list_commands() if cmd.immediate}
    assert immediate == IMMEDIATE
    for name in ("/helpers",):
        cmd = COMMAND_REGISTRY.get(name)
        assert cmd is not None and cmd.immediate is False, f"{name} asks the kernel; it must queue"


def test_terminal_only_commands_are_exactly_the_handlerless_ones() -> None:
    """A missing handler *is* the declaration; the set must not drift silently."""
    handlerless = {cmd.name for cmd in COMMAND_REGISTRY.list_commands() if cmd.handler is None}
    assert handlerless == TERMINAL_ONLY


def test_help_lists_every_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    result = _run(rt, "/help")
    assert isinstance(result, CommandResult)
    assert result.kind == "text"
    for cmd in COMMAND_REGISTRY.list_commands():
        if cmd.name == "/help":
            continue  # the help text lists the others, as it always has
        assert cmd.name in result.body
    assert "Keybindings:" in result.body


def test_session_is_declared_terminal_only() -> None:
    """The terminal's own `/session` draws the paths, so core carries no handler."""
    cmd = COMMAND_REGISTRY.get("/session")

    assert cmd is not None
    assert cmd.handler is None


#: Keys the help must list; they are the whole reason the block lives in core.
_TERMINAL_KEYS = ("Ctrl+Q", "Ctrl+D", "Ctrl+C", "Ctrl+J", "@path", "\\+Enter")


def test_help_lists_the_terminal_keybindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)

    help_result = _run(rt, "/help")
    assert isinstance(help_result, CommandResult)
    assert help_result.body == COMMAND_REGISTRY.format_help()
    for key in _TERMINAL_KEYS:
        assert key in help_result.body, f"/help lost the {key} keybinding"

    for cmd in COMMAND_REGISTRY.list_commands():
        if cmd.name != "/help":
            assert cmd.name in help_result.body


def test_helpers_put_builtins_first_and_carry_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    result = _run(rt, "/helpers")
    assert isinstance(result, CommandResult)
    assert [item["name"] for item in result.items] == ["bash", "zap"]
    assert "zap shadows nothing" in result.body


def test_jobs_returns_raw_rows_the_label_is_the_transport_s_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    idle = _run(rt, "/jobs")
    assert isinstance(idle, CommandResult)
    assert idle.kind == "text" and "No background jobs" in idle.body

    rt.kernel.jobs = [{"pid": 42, "command": "pytest -q", "elapsed_s": 3.5}]  # type: ignore[attr-defined]
    busy = _run(rt, "/jobs")
    assert isinstance(busy, CommandResult)
    # Legacy jobs carry no kind; cmd_jobs defaults them to "bash".
    assert busy.items == [
        {"pid": 42, "command": "pytest -q", "elapsed_s": 3.5, "kind": "bash"}
    ]


def test_jobs_preserves_kind_and_detached_check_every(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    rt.kernel.jobs = [  # type: ignore[attr-defined]
        {"pid": 43, "command": "sleep 9", "elapsed_s": 1.0, "kind": "bash"},
        {
            "pid": 44,
            "command": "sleep 9",
            "elapsed_s": 2.0,
            "kind": "bash-detached",
            "check_every": 5,
        },
        {"pid": 45, "command": "quartz -p hi", "elapsed_s": 3.0, "kind": "subagent"},
    ]
    busy = _run(rt, "/jobs")
    assert isinstance(busy, CommandResult)
    assert [item["kind"] for item in busy.items] == ["bash", "bash-detached", "subagent"]
    assert busy.items[1]["check_every"] == 5
    # check_every is only carried when set, to keep the generic list renderer quiet.
    assert "check_every" not in busy.items[0]
    assert "check_every" not in busy.items[2]


def test_prompt_and_usage_are_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    prompt = _run(rt, "/prompt")
    assert isinstance(prompt, CommandResult)
    assert prompt.kind == "text"
    assert prompt.title == "System Prompt"
    assert prompt.body == "You are helpful."

    usage = _run(rt, "/usage")
    assert isinstance(usage, CommandResult)
    assert usage.kind == "text"
    assert "Last context:" in usage.body
    assert "128,000" in usage.body
    assert "Session cost:" in usage.body
    assert "$0.00" in usage.body


async def test_compact_says_nothing_to_do_and_reports_the_new_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    untouched = await _run_async(rt, "/compact")
    assert isinstance(untouched, CommandResult)
    assert untouched.kind == "text"
    assert untouched.body == "Nothing to compact yet."
    assert untouched.items == []


async def test_compact_carries_the_numbers_a_renderer_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compaction line is drawing, but its numbers are data."""
    from quartz.core.compact import CompactionReason, CompactionResult

    rt = _make_rt(tmp_path, monkeypatch)
    rt.messages = [{"role": "user", "content": "hello"}]

    async def _fake_compact(self: AgentRuntime, focus: str | None = None) -> CompactionResult:
        del focus
        return CompactionResult(
            messages=[{"role": "user", "content": "[summary]"}],
            summarized=4,
            kept=2,
            reason=CompactionReason.SUMMARIZED,
            estimated_tokens_before=900,
            estimated_tokens_after=120,
        )

    monkeypatch.setattr(AgentRuntime, "compact", _fake_compact)
    result = await _run_async(rt, "/compact", "keep the plan")
    assert isinstance(result, CommandResult)
    assert result.items == [
        {
            "reason": "summarized",
            "summarized": 4,
            "kept": 2,
            "cleared": 0,
            "tokens_before": 900,
            "tokens_after": 120,
        }
    ]
    assert "120" in result.body


def test_settings_mutates_the_live_runtime_and_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next turn -- terminal or web -- must see a /settings change immediately."""
    rt = _make_rt(tmp_path, monkeypatch)
    result = _run(rt, "/settings", "reserve 32768")
    assert isinstance(result, CommandResult)
    assert result.kind == "text"
    assert "reserve_tokens = 32,768" in result.body
    assert rt.compact_reserve_tokens == 32768
    stored = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert stored["compact_reserve_tokens"] == 32768

    progress = _run(rt, "/settings", "progress 0")
    assert isinstance(progress, CommandResult)
    assert "progress_every = 0 (off)" in progress.body
    assert rt.progress_every == 0


def test_settings_show_and_list_are_titled_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    shown = _run(rt, "/settings")
    assert isinstance(shown, CommandResult)
    assert shown.title == "Settings"
    assert "reserve_tokens: 16,384" in shown.body

    listed = _run(rt, "/settings", "list")
    assert isinstance(listed, CommandResult)
    assert listed.title == "Settings (stored)"
    assert json.loads(listed.body)["compact_reserve_tokens"] == 16_384


@pytest.mark.parametrize(
    "arg",
    ["reserve abc", "reserve 100", "reserve", "progress abc", "progress 5000", "bogus 1"],
)
def test_settings_errors_are_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arg: str
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    result = _run(rt, "/settings", arg)
    assert isinstance(result, CommandResult)
    assert result.kind == "error"
    assert result.message
    assert result.body.startswith("Usage:"), "an error says how to do it right"
    assert rt.compact_reserve_tokens == 16_384
    assert not (tmp_path / "config.json").exists()


def test_reset_starts_a_new_session_on_the_same_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    old_session_id = rt.active_session.id
    result = _run(rt, "/reset")
    assert isinstance(result, CommandResult)
    assert result.kind == "text"
    assert rt.messages == []
    assert rt.active_session.id != old_session_id
    assert rt.kernel.restarts == 1  # type: ignore[attr-defined]


def test_lookup_ignores_anything_that_is_not_a_command() -> None:
    assert COMMAND_REGISTRY.lookup("hello there") is None
    assert COMMAND_REGISTRY.lookup("/nope") is None
    assert COMMAND_REGISTRY.lookup("/usage") is not None
