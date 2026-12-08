"""A finished background job reaches the session as a `[bash-done]` notice."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from quartz.core.loop import drain_bash_events
from quartz.kernel.client import KernelClient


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


def test_replay_renders_a_historical_status_notice_as_a_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sessions written before the background clock was removed still replay cleanly."""
    from quartz.tui import replay as replay_mod

    rendered: list[str] = []

    class _Printer:
        def reset(self) -> None: ...
        def block(self, *args, **kwargs) -> None: ...
        def flush(self) -> None: ...

    monkeypatch.setattr(replay_mod, "_active_printer", lambda: _Printer())
    monkeypatch.setattr(
        replay_mod, "_render_bash_notice", lambda text: rendered.append(text)
    )
    monkeypatch.setattr(
        replay_mod, "render_user_prompt", lambda text: rendered.append(f"USER:{text}")
    )

    replay_mod._replay_session(
        [
            {
                "role": "user",
                "content": (
                    "[bash-status pid:42 elapsed:5m02s]\ncommand: make\ntail:\nbuilding\n"
                ),
            }
        ],
        [],
    )
    assert rendered and rendered[0].startswith("[bash-status")
    assert not any(r.startswith("USER:") for r in rendered)


def test_replay_renders_done_and_progress_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.tui import replay as replay_mod

    rendered: list[str] = []

    class _Printer:
        def reset(self) -> None: ...
        def block(self, *args, **kwargs) -> None: ...
        def flush(self) -> None: ...

    monkeypatch.setattr(replay_mod, "_active_printer", lambda: _Printer())
    monkeypatch.setattr(replay_mod, "_render_bash_notice", lambda text: rendered.append(text))
    monkeypatch.setattr(
        replay_mod, "render_user_prompt", lambda text: rendered.append(f"USER:{text}")
    )

    replay_mod._replay_session(
        [
            {"role": "user", "content": "[bash-done pid:1 exit:0 duration:2s]\ncommand: make\n"},
            {"role": "user", "content": "[progress] Update the user now on the progress, then continue working, do not stop unless you are done or need user feedback."},
            {"role": "user", "content": "a real message"},
        ],
        [],
    )
    assert rendered[0].startswith("[bash-done")
    assert rendered[1].startswith("[progress]")
    assert rendered[2] == "USER:a real message"
