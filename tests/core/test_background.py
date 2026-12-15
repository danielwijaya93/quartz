"""Background jobs, notices surfaced into the transcript, and turn progress reporting.

Merged from `test_background.py`, `test_background_notice.py`, `test_progress.py`.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeStream

from quartz.core.background import format_bash_events, is_bash_notice_text
from quartz.core.loop import agent_loop, drain_bash_events
from quartz.core.progress import (
    MAX_REFUSALS,
    PROGRESS_NOTICE,
    REFUSAL,
    ProgressCheckpointer,
    announced_to_user,
    progress_notice,
    resolve_every,
)
from quartz.kernel.client import CellResult, KernelClient
from quartz.providers.base import (
    TextDelta,
    ThinkingDelta,
    ToolCallDelta,
    Usage,
    UsageEvent,
)
from quartz.settings import (
    DEFAULT_PROGRESS_EVERY,
    Settings,
    load_settings,
    save_settings,
    settings_as_dict,
)

# --- from test_background.py ---

def test_format_done_notice_keeps_old_shape() -> None:
    notice = format_bash_events(
        [
            {
                "event": "bash_done",
                "pid": 7,
                "command": "make",
                "exit_code": 0,
                "duration": 1.25,
                "timed_out": True,
                "tail": "ok",
            }
        ]
    )
    assert notice == (
        "[bash-done pid:7 exit:0 duration:1.25s timed_out:true]\n"
        "command: make\ntail:\nok"
    )


def test_format_ignores_junk_and_reports_each_done() -> None:
    notice = format_bash_events(
        [
            {"event": "something_else"},
            {"event": "bash_done", "pid": 1, "command": "a", "exit_code": 0, "duration": 1},
            {"event": "bash_done", "pid": 2, "command": "b", "exit_code": 1, "duration": 2},
        ]
    )
    assert notice is not None
    assert notice.count("[bash-done") == 2
    assert "[bash-done pid:2 exit:1 duration:2s]" in notice


def test_format_events_with_nothing_usable_is_none() -> None:
    assert format_bash_events([]) is None
    assert format_bash_events([{"event": "other"}]) is None


def test_format_tick_notice_includes_detached_and_interval() -> None:
    notice = format_bash_events(
        [
            {
                "event": "bash_tick",
                "pid": 42,
                "command": "make",
                "elapsed": 5.0,
                "tail": "building",
                "detached": True,
                "kind": "bash-detached",
                "check_every": 5,
            }
        ]
    )
    assert notice == (
        "[bash-tick pid:42] [detached] elapsed:5.0s every 5s\n"
        "command: make\ntail:\nbuilding"
    )


def test_format_tick_notice_omits_interval_when_missing() -> None:
    for extra in ({}, {"check_every": None}):
        notice = format_bash_events(
            [
                {
                    "event": "bash_tick",
                    "pid": 42,
                    "command": "make",
                    "elapsed": 5.0,
                    "tail": "building",
                    "detached": True,
                    **extra,
                }
            ]
        )
        assert notice is not None
        assert notice.startswith("[bash-tick pid:42] [detached] elapsed:5.0s\n")
        assert "every" not in notice


def test_format_detached_done_notice_keeps_old_shape() -> None:
    notice = format_bash_events(
        [
            {
                "event": "bash_done",
                "pid": 42,
                "command": "make",
                "exit_code": 0,
                "duration": 1.25,
                "tail": "ok",
                "detached": True,
                "kind": "bash-detached",
            }
        ]
    )
    assert notice is not None
    assert notice.startswith("[bash-done pid:42 exit:0 duration:1.25s]\n")
    assert "[detached]" not in notice
@pytest.mark.parametrize(
    "text",
    [
        "[bash-done pid:1 exit:0 duration:2s]\ncommand: make\n",
        "[bash-tick pid:2 elapsed:3s]\ncommand: make\n",
        "[bash-status pid:42 elapsed:5m02s]\ncommand: make\n",
        "  [bash-done pid:1 exit:0 duration:2s]",
    ],
)
def test_is_bash_notice_text_matches_harness_prefixes(text: str) -> None:
    assert is_bash_notice_text(text) is True


@pytest.mark.parametrize("text", ["[bash] hello", "a real user message", "", "[progress] hi"])
def test_is_bash_notice_text_rejects_ordinary_text(text: str) -> None:
    assert is_bash_notice_text(text) is False


# --- from test_background_notice.py ---

async def test_drain_reports_done(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        assert (await kernel.exec_cell("bg = bash('sleep 1')")).ok
        messages: list[dict] = []
        notice = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            notice = drain_bash_events(kernel, messages)
            if notice:
                break
            time.sleep(0.05)
        assert notice is not None and "[bash-done" in notice
        # Injected through the only role the harness may use, with the tag the
        # system prompt documents ("messages starting with [<kind>] come from the harness").
        assert messages[-1]["role"] == "user"
        assert messages[-1]["content"].startswith("[bash-done pid:")
        assert "command: sleep 1" in messages[-1]["content"]
    finally:
        kernel.close()


def test_replay_hides_historical_bash_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bash notices are agent-only: replay renders nothing for them."""
    from quartz.tui import replay as replay_mod

    rendered: list[str] = []
    blocks: list[str] = []

    class _Printer:
        def reset(self) -> None: ...
        def block(self, *args, **kwargs) -> None:
            for arg in args:
                if arg is not None:
                    blocks.append(str(getattr(arg, "plain", arg)))
        def flush(self) -> None: ...

    monkeypatch.setattr(replay_mod, "_active_printer", lambda: _Printer())
    monkeypatch.setattr(
        replay_mod, "_render_gutter_block", lambda title, text, **kw: rendered.append(text)
    )
    monkeypatch.setattr(
        replay_mod, "render_user_prompt", lambda text: rendered.append(f"USER:{text}")
    )

    replay_mod._replay_session(
        [
            {
                "role": "user",
                "content": (
                    "[bash-status pid:42 elapsed:5m02s]\ncommand: make-status\ntail:\nbuilding-status\n"
                ),
            },
            {
                "role": "user",
                "content": "[bash-tick pid:43 elapsed:1s]\ncommand: make-tick\ntail:\nbuilding-tick\n",
            },
            {
                "role": "user",
                "content": "[bash-done pid:44 exit:0 duration:2s]\ncommand: make-done\ntail:\nbuilding-done\n",
            },
        ],
        [],
    )
    captured = "\n".join(rendered + blocks)
    assert rendered == []
    assert blocks == []
    assert "make-status" not in captured
    assert "building-tick" not in captured
    assert "make-done" not in captured
    assert "bash" not in captured


def test_replay_hides_done_notice_but_keeps_progress_and_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui import replay as replay_mod

    rendered: list[str] = []
    blocks: list[str] = []

    class _Printer:
        def reset(self) -> None: ...
        def block(self, *args, **kwargs) -> None:
            for arg in args:
                if arg is not None:
                    blocks.append(str(getattr(arg, "plain", arg)))
        def flush(self) -> None: ...

    monkeypatch.setattr(replay_mod, "_active_printer", lambda: _Printer())
    monkeypatch.setattr(
        replay_mod, "_render_gutter_block", lambda title, text, **kw: rendered.append(text)
    )
    monkeypatch.setattr(
        replay_mod, "render_user_prompt", lambda text: rendered.append(f"USER:{text}")
    )

    replay_mod._replay_session(
        [
            {"role": "user", "content": "[bash-done pid:1 exit:0 duration:2s]\ncommand: make\ntail:\nsecret-tail\n"},
            {"role": "user", "content": "[progress] Update the user now on the progress, then continue working, do not stop unless you are done or need user feedback."},
            {"role": "user", "content": "a real message"},
        ],
        [],
    )
    assert rendered == [
        "[progress] Update the user now on the progress, then continue working, do not stop unless you are done or need user feedback.",
        "USER:a real message",
    ]
    captured = "\n".join(rendered + blocks)
    assert "[bash-done" not in captured
    assert "command: make" not in captured
    assert "secret-tail" not in captured


# --- from test_progress.py ---

class _ToolLoopClient:
    """Streams ``calls`` ipython calls in a row, then a final answer.

    ``narrate`` makes each tool-calling turn also emit text, which is how a model
    that updates the user on its own looks. ``comply`` makes it write the update
    only when the harness asks for one -- the model that needs the reminder but
    obeys it. ``comply=False`` is the observed failure: the notice (and later the
    refusal) is answered with another tool call and no words.
    """

    def __init__(self, calls: int, *, narrate: bool = False, comply: bool = True) -> None:
        self._calls = calls
        self._narrate = narrate
        self._comply = comply
        self.seen_messages: list[list[dict[str, Any]]] = []

    @staticmethod
    def _update_owed(messages: list[dict[str, Any]]) -> bool:
        """True when the last thing the model read asks it to update the user."""
        for message in reversed(messages):
            content = str(message.get("content") or "")
            role = message.get("role")
            if role == "tool":
                return content == REFUSAL
            if role == "user":
                return content.startswith("[progress]")
            if role == "assistant":
                return False
        return False

    async def stream(self, model, messages, tools=None, *, effort=None):
        del model, tools, effort
        self.seen_messages.append([dict(m) for m in messages])
        usage = Usage(input_tokens=100, output_tokens=20)
        index = len(self.seen_messages) - 1
        if index < self._calls:
            events: list[Any] = []
            speaks = self._narrate or (self._comply and self._update_owed(messages))
            if speaks:
                events.append(TextDelta(text="Reading the logs now."))
            events.append(
                ToolCallDelta(
                    index=0,
                    id=f"tc-{index}",
                    name="ipython",
                    arguments_delta='{"code": "1 + 1"}',
                )
            )
            events.append(UsageEvent(usage=usage))
            return FakeStream(events)
        return FakeStream([TextDelta(text="All done."), UsageEvent(usage=usage)])


class _StubKernel:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    async def exec_cell(self, code: str, timeout: float | None = None) -> CellResult:
        del timeout
        self.executed.append(code)
        return CellResult(ok=True, stdout="", stderr="", result="2")

    def interrupt(self) -> None:
        pass


async def _run(
    calls: int, *, progress_every: int, narrate: bool = False, comply: bool = True
) -> tuple[Any, list[dict[str, Any]]]:
    client = _ToolLoopClient(calls, narrate=narrate, comply=comply)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "find it"}]
    kernel = _StubKernel()
    _, updated, _ = await agent_loop(
        client,  # type: ignore[arg-type]
        "fake-model",
        "sys",
        messages,
        kernel,  # type: ignore[arg-type]
        progress_every=progress_every,
    )
    client.kernel = kernel  # type: ignore[attr-defined]
    return client, updated


def _progress_messages(messages: list[dict[str, Any]]) -> list[str]:
    return [
        str(m["content"])
        for m in messages
        if m.get("role") == "user" and str(m.get("content", "")).startswith("[progress]")
    ]


async def test_disabled_by_default_never_asks_for_an_update() -> None:
    _, messages = await _run(6, progress_every=0)
    assert _progress_messages(messages) == []


async def test_asks_once_every_n_tool_calls() -> None:
    # 12 cells at n=5 -> checkpoints after cell 5 and cell 10, not a third at 12.
    _, messages = await _run(12, progress_every=5)
    assert len(_progress_messages(messages)) == 2


async def test_notice_lands_after_the_tool_results_it_was_raised_by() -> None:
    _, messages = await _run(5, progress_every=5)
    notice_idx = next(
        i for i, m in enumerate(messages) if str(m.get("content", "")).startswith("[progress]")
    )
    # The results it is reporting on are all behind it, so the model is not asked
    # to summarise work it has not done yet (the per-turn [harness] meter sits
    # between the tool result and the [progress] notice when meter is enabled).
    assert messages[notice_idx]["role"] == "user"
    prev = messages[notice_idx - 1]
    if prev["role"] == "user" and str(prev.get("content", "")).startswith("[harness] "):
        assert messages[notice_idx - 2]["role"] == "tool"
    else:
        assert prev["role"] == "tool"
    assert sum(1 for m in messages[:notice_idx] if m["role"] == "tool") == 5


def test_count_restarts_after_each_checkpoint() -> None:
    checkpointer = ProgressCheckpointer(3)
    assert checkpointer.take(user_was_told=False) is None
    checkpointer.record(2)
    assert checkpointer.take(user_was_told=False) is None
    checkpointer.record(1)
    assert checkpointer.take(user_was_told=False) is not None
    # The threshold was consumed: no second injection without fresh work.
    assert checkpointer.take(user_was_told=False) is None
    assert checkpointer.since == 0


def test_announced_to_user_follows_the_latest_assistant_message() -> None:
    assert announced_to_user([]) is False
    assert announced_to_user([{"role": "user", "content": "hi"}]) is False
    assert announced_to_user([{"role": "assistant", "content": "working"}]) is True
    assert announced_to_user([{"role": "assistant", "content": "   "}]) is False
    # Tool results since the assistant message do not hide what it said.
    assert (
        announced_to_user(
            [
                {"role": "assistant", "content": "working on it"},
                {"role": "tool", "tool_call_id": "t", "content": "ok"},
            ]
        )
        is True
    )
    # Only the *latest* assistant message counts.
    assert (
        announced_to_user(
            [
                {"role": "assistant", "content": "starting"},
                {"role": "tool", "tool_call_id": "t", "content": "ok"},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "tool", "tool_call_id": "t2", "content": "ok"},
            ]
        )
        is False
    )


async def test_no_checkpoint_when_the_model_already_narrated() -> None:
    _, messages = await _run(12, progress_every=5, narrate=True)
    assert _progress_messages(messages) == []


def test_unprompted_narration_restarts_the_count() -> None:
    # Every turn narrates, so no checkpoint ever fires even though the threshold
    # is crossed repeatedly -- the user was already told.
    checkpointer = ProgressCheckpointer(2)
    checkpointer.record(2)
    assert checkpointer.take(user_was_told=True) is None
    assert checkpointer.since == 0


def test_notice_is_one_line_and_names_no_call_count() -> None:
    notice = progress_notice()
    text = notice["content"]
    assert notice["role"] == "user"
    assert text == PROGRESS_NOTICE
    assert text.startswith("[progress] Briefly update the user on your progress.")
    # One line: every extra one is paid for at every checkpoint.
    assert "\n" not in text
    # Only the harness counts. A number here would also be stale the moment the gate
    # refuses a tool call, since no second notice is injected to update it.
    assert not any(char.isdigit() for char in text)


async def test_tool_calls_are_refused_while_the_update_is_owed() -> None:
    # The observed failure: the notice is answered with another tool call, no words.
    client, messages = await _run(12, progress_every=5, comply=False)
    refusals = [
        m for m in messages if m.get("role") == "tool" and m.get("content") == REFUSAL
    ]
    assert refusals, "the gate never fired"
    assert client.kernel.executed  # the run still finished its cells
    # Every refusal replaces a result that would otherwise have run.
    for i, m in enumerate(messages):
        if m.get("role") == "tool" and m.get("content") == REFUSAL:
            assert messages[i - 1]["role"] == "assistant"
            assert messages[i - 1].get("content") is None


async def test_the_gate_stops_the_cell_the_checkpoint_was_raised_for() -> None:
    # 5 cells run, the notice goes out, and the 6th call is refused rather than run.
    _, messages = await _run(6, progress_every=5, comply=False)
    notice_idx = next(
        i for i, m in enumerate(messages) if str(m.get("content", "")).startswith("[progress]")
    )
    assert messages[notice_idx + 1]["role"] == "assistant"
    assert messages[notice_idx + 1].get("content") is None
    assert messages[notice_idx + 2] == {
        "role": "tool",
        "tool_call_id": messages[notice_idx + 1]["tool_calls"][0]["id"],
        "content": REFUSAL,
    }


async def test_writing_the_update_releases_the_gate_and_work_continues() -> None:
    client, messages = await _run(8, progress_every=5, comply=True)
    # The model that obeys loses no cells to the gate: nothing was refused.
    assert not [m for m in messages if m.get("content") == REFUSAL]
    assert len(client.kernel.executed) == 8


async def test_reasoning_is_not_an_update() -> None:
    class _ThinkingClient(_ToolLoopClient):
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, tools, effort
            self.seen_messages.append([dict(m) for m in messages])
            usage = Usage(input_tokens=100, output_tokens=20)
            index = len(self.seen_messages) - 1
            if index < self._calls:
                return FakeStream(
                    [
                        ThinkingDelta(text="I should tell the user..."),
                        ToolCallDelta(
                            index=0,
                            id=f"tc-{index}",
                            name="ipython",
                            arguments_delta='{"code": "1 + 1"}',
                        ),
                        UsageEvent(usage=usage),
                    ]
                )
            return FakeStream([TextDelta(text="All done."), UsageEvent(usage=usage)])

    kernel = _StubKernel()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "find it"}]
    await agent_loop(
        _ThinkingClient(6),  # type: ignore[arg-type]
        "fake-model",
        "sys",
        messages,
        kernel,  # type: ignore[arg-type]
        progress_every=5,
    )
    # Thinking is invisible to the user, so the 6th cell was refused, not run.
    assert len(kernel.executed) == 5
    assert any(m.get("content") == REFUSAL for m in messages)


async def test_the_gate_gives_up_after_max_refusals_so_a_turn_cannot_wedge() -> None:
    client, messages = await _run(20, progress_every=5, comply=False)
    refusals = [m for m in messages if m.get("content") == REFUSAL]
    # The cap is per checkpoint: two thresholds, three attempts each.
    assert len(_progress_messages(messages)) == 2
    assert len(refusals) == MAX_REFUSALS * 2
    # It failed open: after the caps the remaining calls ran, and the turn reached
    # its final answer instead of looping on the gate forever.
    assert len(client.kernel.executed) == 20 - len(refusals)
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "All done."


async def test_a_silent_response_with_no_tool_call_is_also_refused() -> None:
    class _MuteClient(_ToolLoopClient):
        """Answers the first checkpoint with nothing -- no text and no call."""

        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, tools, effort
            self.seen_messages.append([dict(m) for m in messages])
            usage = Usage(input_tokens=100, output_tokens=0)
            index = len(self.seen_messages) - 1
            if index < self._calls:
                if index == 5:
                    return FakeStream([UsageEvent(usage=usage)])
                # After being told off, it does what it was asked.
                said = [TextDelta(text="Reading the logs now.")] if index > 5 else []
                return FakeStream(
                    [
                        *said,
                        ToolCallDelta(
                            index=0,
                            id=f"tc-{index}",
                            name="ipython",
                            arguments_delta='{"code": "1 + 1"}',
                        ),
                        UsageEvent(usage=usage),
                    ]
                )
            return FakeStream([TextDelta(text="All done."), UsageEvent(usage=usage)])

    kernel = _StubKernel()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "find it"}]
    await agent_loop(
        _MuteClient(7),  # type: ignore[arg-type]
        "fake-model",
        "sys",
        messages,
        kernel,  # type: ignore[arg-type]
        progress_every=5,
    )
    # An empty response would have ended the turn; the gate turned it into a prompt,
    # and the turn went on to run the remaining cell instead of stopping there.
    assert {"role": "user", "content": REFUSAL} in messages
    assert len(kernel.executed) == 6
    assert messages[-1]["content"] == "All done."


async def test_the_notice_is_not_repeated_while_the_update_is_owed() -> None:
    _, messages = await _run(12, progress_every=2, comply=False)
    # One notice per threshold, however many calls the gate has to refuse.
    assert len(_progress_messages(messages)) >= 1
    for i, m in enumerate(messages):
        if str(m.get("content", "")).startswith("[progress]"):
            assert not str(messages[i - 1].get("content", "")).startswith("[progress]")


@pytest.mark.parametrize(
    ("override", "headless", "default", "expected"),
    [
        (None, False, 5, 5),  # interactive: settings win
        (None, True, 5, 0),  # -p: off, whatever the settings say
        (10, True, 5, 10),  # -p opted in explicitly
        (0, False, 5, 0),  # interactive opt-out
        (None, False, 0, 0),  # settings say off
        (-3, False, 5, 0),  # nonsense clamps to off, never negative
    ],
)
def test_resolve_every(override: int | None, headless: bool, default: int, expected: int) -> None:
    assert resolve_every(override, headless=headless, default=default) == expected


def test_progress_every_round_trips_through_config(tmp_path: Any) -> None:
    path = tmp_path / "config.json"
    save_settings(Settings(progress_every=10), path)
    assert load_settings(path).progress_every == 10
    assert settings_as_dict(load_settings(path))["progress_every"] == 10
    save_settings(Settings(progress_every=0), path)
    assert load_settings(path).progress_every == 0
    # Out-of-range and junk values fall back to the default rather than sticking.
    for junk in (-1, 10_000, "lots", True):
        path.write_text(f'{{"progress_every": {junk!r}}}', encoding="utf-8")
        assert load_settings(path).progress_every == DEFAULT_PROGRESS_EVERY
