"""Interactive slash commands as seen from the TUI.

Merged from `test_commands.py`, `test_interactive_commands.py`, `test_settings_commands.py`.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

import quartz.tui.command_modals as command_modals
import quartz.tui.command_render as commands
import quartz.tui.modals as modals
import quartz.tui.render as render
from quartz.core.commands import CommandRegistry
from quartz.core.compact import CompactionReason, CompactionResult
from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.errors import CredentialError
from quartz.kernel.client import CellResult
from quartz.settings import DEFAULT_COMPACT_RESERVE_TOKENS, DEFAULT_PROGRESS_EVERY
from quartz.tui.command_modals import _handle_slash_command, _handle_slash_command_async
from quartz.tui.completion import CompletionEngine
from quartz.tui.render import BlockPrinter

# --- from test_commands.py ---


def test_command_registry_registration_and_dispatch() -> None:
    reg = CommandRegistry()
    calls: list[str] = []

    @reg.register("/foo", "Do foo", usage="[arg]", aliases=["/f"])
    def _foo_handler(rt: MagicMock, arg: str) -> bool | None:
        calls.append(f"foo:{arg}")
        return False

    assert reg.get("/foo") is not None
    assert reg.get("/f") is not None
    assert reg.get("/f").name == "/foo"
    assert reg.get("/unknown") is None

    # An alias resolves to the command that owns it
    assert reg.lookup("/f baz") is reg.get("/foo")
    assert reg.lookup("/unknown arg") is None
    assert reg.lookup("hello world") is None


def test_command_registry_completion_dict_and_help() -> None:
    reg = CommandRegistry()

    @reg.register("/alpha", "Alpha command", usage="<x>")
    def _alpha(rt: MagicMock, arg: str) -> bool | None:
        return False

    @reg.register("/beta", "Beta command")
    def _beta(rt: MagicMock, arg: str) -> bool | None:
        return False

    comp_dict = reg.to_completion_dict()
    assert comp_dict == {
        "/alpha": "Alpha command",
        "/beta": "Beta command",
    }

    help_text = reg.format_help()
    assert "/alpha <x>" in help_text
    assert "Alpha command" in help_text
    assert "/beta" in help_text
    assert "Beta command" in help_text


def test_builtin_commands_in_global_registry(tmp_path: Path) -> None:
    mock_rt = MagicMock()
    mock_rt.cwd = tmp_path
    mock_rt.active_session = Session.create(tmp_path)
    mock_rt.system_prompt = "system instructions"
    mock_rt.usage_stats = TurnUsage()
    mock_rt.max_context_tokens = 128_000
    mock_rt.kernel.list_vars.return_value = {}

    # /exit and /quit return True
    assert _handle_slash_command(mock_rt, "/exit") is True
    assert _handle_slash_command(mock_rt, "/quit") is True

    # /help returns False
    assert _handle_slash_command(mock_rt, "/help") is False

    # /prompt returns False
    assert _handle_slash_command(mock_rt, "/prompt") is False

    # /session returns False
    assert _handle_slash_command(mock_rt, "/session") is False

    # /usage returns False
    assert _handle_slash_command(mock_rt, "/usage") is False

    # Unknown command returns None
    assert _handle_slash_command(mock_rt, "/nonexistent_command") is None


def test_completion_engine_reflects_registry(tmp_path: Path) -> None:
    engine = CompletionEngine(tmp_path)
    offered = [c.value for c in engine.complete("/")]

    for expected in ["/login", "/logout", "/model", "/continue", "/attach", "/helpers", "/help", "/exit"]:
        assert expected in offered


def _make_real_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    restarted = []
    restored = []

    class _FakeKernel:
        dirty = False

        def list_vars(self) -> dict[str, str]:
            return {}

        def restart(self) -> None:
            restarted.append(True)

        def exec_cell(self, code: str) -> CellResult:
            restored.append(code)
            return CellResult(ok=True, stdout="", stderr="", result=None)

    sess = Session.create(tmp_path)
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=_FakeKernel(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=sess,
        messages=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ],
        usage_stats=TurnUsage(prompt_tokens=100, total_prompt_tokens=100),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=True,
        headless=True,
        cell_history=[("x = 1", CellResult(ok=True, stdout="", stderr="", result=None), 0.1)],
        total_elapsed_s=1.5,
        turn_count=2,
    )
    rt._restarted_log = restarted  # type: ignore[attr-defined]
    return rt


def test_real_runtime_cmd_compact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_real_runtime(tmp_path, monkeypatch)
    compacted_msgs = [
        {"role": "user", "content": "[compacted summary]"},
        {"role": "assistant", "content": "ready"},
    ]

    async def _fake_compact_messages(*args, **kwargs) -> CompactionResult:
        return CompactionResult(
            messages=compacted_msgs,
            summarized=2,
            kept=1,
            reason=CompactionReason.SUMMARIZED,
            estimated_tokens_before=500,
            estimated_tokens_after=40,
        )

    monkeypatch.setattr("quartz.core.runtime.compact_messages", _fake_compact_messages)

    assert _handle_slash_command(rt, "/compact keep key facts") is False
    assert rt.messages == compacted_msgs
    assert rt.usage_stats.prompt_tokens > 0
    _, loaded_msgs = Session.load(rt.active_session.id)
    assert loaded_msgs == compacted_msgs


def test_real_runtime_cmd_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_real_runtime(tmp_path, monkeypatch)
    old_session_id = rt.active_session.id

    assert _handle_slash_command(rt, "/reset") is False
    assert rt.messages == []
    assert rt.cell_history == []
    assert rt.pending_images == []
    assert rt.usage_stats.prompt_tokens == 0
    assert rt.total_elapsed_s == 0.0
    assert rt.turn_count == 0
    assert rt.active_session.id != old_session_id
    assert rt._restarted_log == [True]  # type: ignore[attr-defined]


def test_real_runtime_cmd_continue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_real_runtime(tmp_path, monkeypatch)
    target_session = Session.create(tmp_path)
    target_session.save_messages([{"role": "user", "content": "old task"}, {"role": "assistant", "content": "done"}])
    target_session.save_usage({"prompt_tokens": 420, "total_prompt_tokens": 420})
    assert _handle_slash_command(rt, f"/continue {target_session.id}") is False
    assert rt.active_session.id == target_session.id
    assert rt.messages[0]["content"] == "old task"
    assert rt.messages[-1]["content"] == "done"
    assert rt.usage_stats.prompt_tokens == 420
    # Stateless cells mean /continue rebinds session/scratch without killing running jobs.
    assert rt._restarted_log == []  # type: ignore[attr-defined]


def test_real_runtime_cmd_model_handles_credential_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_real_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr("quartz.tui.command_modals.is_provider_ready", lambda p: True)
    monkeypatch.setattr("quartz.tui.command_modals.discover_models", lambda p: (["deepseek-chat"], None))

    async def _pick(title: str, opts: list[tuple[str, str]], current: str | None = None) -> str:
        return "deepseek"

    async def _pick_model(title: str, models: list[str], **kwargs: object) -> tuple[str, str]:
        return ("deepseek-chat", "high")

    monkeypatch.setattr("quartz.tui.command_modals._pick_option", _pick)
    monkeypatch.setattr("quartz.tui.command_modals._pick_model_and_effort", _pick_model)

    def _raise_cred(*args, **kwargs):
        raise CredentialError("Missing key")

    monkeypatch.setattr("quartz.providers.selection.build_provider", _raise_cred)

    # Should catch CredentialError cleanly and return False without crashing
    assert _handle_slash_command(rt, "/model") is False
    assert rt.model == "deepseek-flash"


def test_real_runtime_cmd_model_switch_updates_max_context_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching models must re-resolve the ctx denominator (stale-64k bug)."""
    rt = _make_real_runtime(tmp_path, monkeypatch)
    rt.max_context_tokens = 64_000  # stale DeepSeek window at startup
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr("quartz.tui.command_modals.is_provider_ready", lambda p: True)
    monkeypatch.setattr("quartz.tui.command_modals.discover_models", lambda p: (["meta/muse-ember"], None))

    async def _pick(title: str, opts: list[tuple[str, str]], current: str | None = None) -> str:
        return "openrouter"

    async def _pick_model(title: str, models: list[str], **kwargs: object) -> tuple[str, str]:
        return ("meta/muse-ember", "high")

    monkeypatch.setattr("quartz.tui.command_modals._pick_option", _pick)
    monkeypatch.setattr("quartz.tui.command_modals._pick_model_and_effort", _pick_model)
    monkeypatch.setattr("quartz.tui.command_modals.policy_efforts", lambda p, m: ["high"])

    new_client = SimpleNamespace()

    def _build(provider, model_override=None, effort_override=None):
        assert provider == "openrouter"
        assert model_override == "meta/muse-ember"
        return new_client, "openrouter", "meta/muse-ember", "high"

    monkeypatch.setattr("quartz.providers.selection.build_provider", _build)

    assert _handle_slash_command(rt, "/model") is False
    assert rt.provider_name == "openrouter"
    assert rt.model == "meta/muse-ember"
    assert rt.max_context_tokens == 1_048_576


def test_real_runtime_cmd_image_and_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_real_runtime(tmp_path, monkeypatch)
    img_path = tmp_path / "sample.png"
    # 1x1 transparent PNG
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    img_path.write_bytes(png_bytes)

    assert _handle_slash_command(rt, "/attach sample.png") is False
    assert len(rt.pending_images) == 1
    assert rt.pending_images[0].label == "sample.png"

    assert _handle_slash_command(rt, "/attach clear") is False
    assert rt.pending_images == []


# --- from test_interactive_commands.py ---


@pytest.fixture()
def captured_output(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    test_console = Console(file=buf, force_terminal=False, width=120, color_system=None)
    monkeypatch.setattr(render, "console", test_console)
    monkeypatch.setattr(render, "printer", BlockPrinter(test_console))
    return buf


def _make_interactive_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    sess = Session.create(tmp_path)
    return AgentRuntime(
        cwd=tmp_path,
        kernel=MagicMock(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=sess,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        progress_every=5,
        verbose=False,
        plain_output=True,
        headless=False,
    )


class _FakeDock:
    """The slice of TextualDock a command handler touches."""

    is_running = True
    theme = "quartz-ansi"

    def __init__(self, answers: list[object] | None = None) -> None:
        self.asked: list[object] = []
        self.answers = list(answers or [])
        self.applied: list[str] = []

    async def ask(self, screen: object) -> object:
        self.asked.append(screen)
        return self.answers.pop(0) if self.answers else None

    def apply_theme(self, name: str) -> str:
        self.theme = name
        self.applied.append(name)
        return name

    def _refresh_bg_count(self) -> None:
        return None


def _use_dock(monkeypatch: pytest.MonkeyPatch, dock: object | None) -> None:
    monkeypatch.setattr(command_modals, "get_active_dock", lambda: dock)
    monkeypatch.setattr(modals, "get_active_dock", lambda: dock)


async def test_settings_opens_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    from quartz.tui.native_screens import NativeSettingsScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/settings") is False
    assert len(dock.asked) == 1
    assert isinstance(dock.asked[0], NativeSettingsScreen)


async def test_settings_prints_the_overview_without_a_dock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/settings") is False
    out = captured_output.getvalue()
    assert "reserve_tokens" in out
    assert f"{DEFAULT_COMPACT_RESERVE_TOKENS:,}" in out


async def test_settings_with_an_argument_never_opens_a_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/settings progress 15") is False
    assert dock.asked == []
    assert rt.progress_every == 15


async def test_jobs_opens_the_activity_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.tui.native_screens import NativeActivityScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/jobs") is False
    assert isinstance(dock.asked[0], NativeActivityScreen)


async def test_jobs_without_a_dock_prints_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    rt.kernel.running_bash_jobs.return_value = []  # type: ignore[attr-defined]
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/jobs") is False
    assert "No background jobs running." in captured_output.getvalue()


def test_render_jobs_labels_each_kind(
    captured_output: io.StringIO,
) -> None:
    from quartz.core.commands import CommandResult

    commands._render_jobs(
        SimpleNamespace(),
        CommandResult.listing(
            [
                {"pid": 42, "command": "pytest -q", "elapsed_s": 3.5, "kind": "bash"},
                {"pid": 43, "command": "sleep 9", "elapsed_s": 1.0, "kind": "bash-detached"},
                {"pid": 44, "command": "quartz -p hi", "elapsed_s": 2.0, "kind": "subagent"},
                {"pid": 45, "command": "git log", "elapsed_s": 0.5},
            ]
        ),
    )
    out = captured_output.getvalue()
    for header in ("KIND", "PID", "JOB", "ELAPSED", "SCHEDULE"):
        assert header in out
    assert "[bash]" in out
    assert "[detached]" in out
    assert "[subagent]" in out
    assert out.count("[bash]") == 2  # legacy jobs default to bash
    for pid in ("42", "43", "44", "45"):
        assert pid in out
    assert "\u2014" in out
    assert "pytest -q" in out
    assert "sleep 9" in out
    assert "quartz -p hi" in out
    assert "git log" in out


def test_native_job_surfaces_label_kind() -> None:
    from quartz.tui.native_renderer import build_progress_renderable
    from quartz.tui.native_screens import NativeActivityScreen

    jobs = [
        {"pid": 43, "command": "sleep 9", "elapsed_s": 1.0, "kind": "bash-detached"},
        {"pid": 44, "command": "pytest -q", "elapsed_s": 2.0},
    ]

    progress_buf = io.StringIO()
    Console(file=progress_buf, force_terminal=False, width=120, color_system=None).print(
        build_progress_renderable(
            aborting=False,
            replaying=False,
            replay_queued=0,
            live=None,
            status=None,
            jobs=jobs,  # type: ignore[arg-type]
        )
    )
    progress = progress_buf.getvalue()
    assert "[detached]" in progress
    assert "[bash]" in progress

    screen = object.__new__(NativeActivityScreen)
    screen._title = "Activity"  # type: ignore[attr-defined]
    screen._jobs = jobs  # type: ignore[attr-defined]
    screen._cursor = 0  # type: ignore[attr-defined]
    screen._tail_lines = []  # type: ignore[attr-defined]
    screen._status = ""  # type: ignore[attr-defined]
    lines, _cursor = screen.render(100)
    drawn = "\n".join(str(line) for line in lines)
    assert "[detached]" in drawn
    assert "[bash]" in drawn


async def test_theme_opens_the_preview_picker_and_persists_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock(answers=["nord"])
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/theme") is False
    assert dock.applied == ["nord"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "nord"
    assert "nord" in captured_output.getvalue()


async def test_theme_cancelled_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    del captured_output
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, _FakeDock(answers=[None]))

    assert await _handle_slash_command_async(rt, "/theme") is False
    assert not (tmp_path / "config.json").exists()


async def test_theme_list_names_every_selectable_theme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/theme list") is False
    out = captured_output.getvalue()
    for name in ("quartz-ansi", "nord", "gruvbox"):
        assert name in out


async def test_an_unknown_theme_is_rejected_with_the_available_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    _use_dock(monkeypatch, None)

    assert await _handle_slash_command_async(rt, "/theme nosuchtheme") is False
    out = captured_output.getvalue()
    assert "Unknown theme" in out
    assert "quartz-ansi" in out
    assert not (tmp_path / "config.json").exists()


async def test_a_named_theme_applies_live_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/theme gruvbox") is False
    assert dock.applied == ["gruvbox"]
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["theme"] == "gruvbox"
    assert "brings its own accents" in captured_output.getvalue()


async def test_mcp_opens_the_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.tui.native_screens import NativeMcpScreen

    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/mcp") is False
    assert isinstance(dock.asked[0], NativeMcpScreen)


async def test_mcp_with_an_argument_prints_instead_of_opening_a_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_output: io.StringIO
) -> None:
    rt = _make_interactive_rt(tmp_path, monkeypatch)
    dock = _FakeDock()
    _use_dock(monkeypatch, dock)

    assert await _handle_slash_command_async(rt, "/mcp list") is False
    assert dock.asked == []
    assert captured_output.getvalue().strip() != ""


# --- from test_settings_commands.py ---


def _make_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentRuntime:
    monkeypatch.setenv("SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("QUARTZ_CONFIG_FILE", str(tmp_path / "config.json"))
    sess = Session.create(tmp_path)
    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=MagicMock(),  # type: ignore[arg-type]
        client=SimpleNamespace(),  # type: ignore[arg-type]
        provider_name="deepseek",
        model="deepseek-flash",
        effort="high",
        system_prompt="You are helpful.",
        active_session=sess,
        messages=[{"role": "user", "content": "hello"}],
        usage_stats=TurnUsage(),
        max_context_tokens=128_000,
        compact_reserve_tokens=16_384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=True,
        headless=True,
    )
    return rt


def test_settings_show_does_not_change_rt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings") is False
    assert rt.compact_reserve_tokens == 16_384
    assert rt.keep_recent_tokens == 32_000


def test_settings_reserve_valid_updates_rt_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings reserve 32768") is False
    assert rt.compact_reserve_tokens == 32768
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["compact_reserve_tokens"] == 32768
    assert data["keep_recent_tokens"] == 32_000


def test_settings_keep_valid_updates_rt_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings keep 50000") is False
    assert rt.keep_recent_tokens == 50000
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["keep_recent_tokens"] == 50000
    assert data["compact_reserve_tokens"] == 16_384


def test_settings_progress_updates_rt_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings progress 10") is False
    assert rt.progress_every == 10
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["progress_every"] == 10
    # 0 is meaningful (off), not a rejection.
    assert _handle_slash_command(rt, "/settings progress 0") is False
    assert rt.progress_every == 0
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["progress_every"] == 0


def test_settings_progress_rejects_invalid_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings progress abc") is False
    assert _handle_slash_command(rt, "/settings progress -1") is False
    assert _handle_slash_command(rt, "/settings progress 5000") is False
    assert rt.progress_every == 0  # the _make_rt default, untouched
    assert not (tmp_path / "config.json").exists()


def test_settings_progress_edit_preserves_compaction_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings reserve 32768") is False
    assert _handle_slash_command(rt, "/settings progress 7") is False
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data == {
        "compact_reserve_tokens": 32768,
        "keep_recent_tokens": 32_000,
        "progress_every": 7,
        "headless_inline_wait_s": 120,
        "email_ack_after_seconds": 300,
        "notifications": True,
        "theme": "quartz-ansi",
        "agents_profile": "default",
        "no_reply_enabled": False,
    }


def test_settings_reset_restores_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings reserve 32768") is False
    assert _handle_slash_command(rt, "/settings progress 0") is False
    assert _handle_slash_command(rt, "/settings reset") is False
    assert rt.compact_reserve_tokens == 16_384
    assert rt.keep_recent_tokens == 32_000
    assert rt.progress_every == DEFAULT_PROGRESS_EVERY
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["compact_reserve_tokens"] == 16_384
    assert data["keep_recent_tokens"] == 32_000
    assert data["progress_every"] == DEFAULT_PROGRESS_EVERY


def test_settings_rejects_invalid_values_without_saving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings reserve abc") is False
    assert _handle_slash_command(rt, "/settings bogus 1") is False
    assert _handle_slash_command(rt, "/settings reserve -5") is False
    assert _handle_slash_command(rt, "/settings reserve 100") is False  # below minimum
    assert _handle_slash_command(rt, "/settings reserve") is False  # missing value
    assert rt.compact_reserve_tokens == 16_384
    assert not (tmp_path / "config.json").exists()


@pytest.mark.parametrize(
    "spelling",
    ["reserve", "reserve_tokens", "compact_reserve_tokens"],
)
def test_settings_accepts_the_config_file_key_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """Someone who opened config.json types its key, and it works."""
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, f"/settings {spelling} 32768") is False
    assert rt.compact_reserve_tokens == 32768
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["compact_reserve_tokens"] == 32768


@pytest.mark.parametrize("spelling", ["progress", "progress_every"])
def test_progress_accepts_both_spellings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, f"/settings {spelling} 12") is False
    assert rt.progress_every == 12


def test_saved_confirmation_says_when_it_applies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The missing fact: the edit lands now, but a running turn keeps its cadence."""
    rt = _make_rt(tmp_path, monkeypatch)
    printed: list[str] = []
    monkeypatch.setattr(commands, "console_print", lambda msg, **kw: printed.append(str(msg)))

    assert _handle_slash_command(rt, "/settings progress 20") is False
    assert len(printed) == 1
    assert "progress_every = 20" in printed[0]
    assert "next message" in printed[0]


def test_settings_list_shows_stored_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _make_rt(tmp_path, monkeypatch)
    assert _handle_slash_command(rt, "/settings reserve 12345") is False
    assert _handle_slash_command(rt, "/settings list") is False


def test_completion_and_palette_include_project_skills_without_overriding_builtins(tmp_path: Path) -> None:
    from quartz.tui.native_keys import KeyEvent
    from quartz.tui.native_pickers import NativeCommandPalette

    skills_root = tmp_path / ".agents" / "skills"
    (skills_root / "my-custom-skill").mkdir(parents=True)
    (skills_root / "my-custom-skill" / "SKILL.md").write_text(
        "---\nname: my-custom-skill\ndescription: Automate custom workflow\n---\n\nBody.\n",
        encoding="utf-8",
    )
    # Colliding with a built-in command must not override /help.
    (skills_root / "help").mkdir(parents=True)
    (skills_root / "help" / "SKILL.md").write_text(
        "---\nname: help\ndescription: Shadowed skill\n---\n",
        encoding="utf-8",
    )

    engine = CompletionEngine(tmp_path)
    matches = engine.complete("/my-cus")
    assert [c.value for c in matches] == ["/my-custom-skill"]
    assert matches[0].meta == "[skill] Automate custom workflow"

    help_matches = [c for c in engine.complete("/help") if c.value == "/help"]
    assert len(help_matches) == 1
    assert "Shadowed skill" not in help_matches[0].meta

    pal = NativeCommandPalette(cwd=tmp_path)
    for ch in "my-custom":
        pal.handle_event(KeyEvent(ch, text=ch))
    assert any(name == "/my-custom-skill" and "[skill]" in desc for name, desc in pal._matches)


@pytest.mark.asyncio
async def test_handle_submitted_idle_expands_skill_slash_command(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from quartz.tui.dock_turn import handle_submitted_idle

    skill_dir = tmp_path / ".agents" / "skills" / "quick-skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\nname: quick-skill\ndescription: Fast helper\n---\n\nFollow these exact instructions.\n",
        encoding="utf-8",
    )

    rt = SimpleNamespace(
        cwd=tmp_path,
        pending_images=[],
        messages=[],
        active_session=SimpleNamespace(id="s1", name=None, set_title=lambda _t: None),
    )
    turns: list[bool] = []
    printed: list[object] = []

    async def _run_turn() -> None:
        turns.append(True)

    dock = SimpleNamespace(
        rt=rt,
        terminal_width=80,
        set_command_output=lambda _items: None,
        _refresh_bg_count=lambda: None,
        _invalidate=lambda: None,
        exit=lambda: None,
        _execute_dock_turn=_run_turn,
    )
    printer = SimpleNamespace(block=lambda item: printed.append(item))

    await handle_submitted_idle(dock, "/quick-skill do the task", active_printer=printer)  # type: ignore[arg-type]

    assert turns == [True]
    assert len(rt.messages) == 1
    content = rt.messages[0]["content"]
    assert content.startswith('/quick-skill do the task\n\n<skill name="quick-skill"')
    assert str(skill_md) in content
    assert "Follow these exact instructions." in content
    # The printed user prompt stays clean without dumping SKILL.md.
    assert printed and "Follow these exact instructions." not in str(printed[0])
