"""End-to-end tests: the real CLI, a real socket, a real kernel subprocess.

These are the only tests that run the product the way a user does. Everything in
`tests/core`, `tests/tui` and `tests/kernel` drives functions through fakes, so none
of them can fail when the pieces stop fitting together -- a broken entry point, a
drifted wire format, or a kernel subprocess that never exits. Each test here spawns
`python -m quartz`, points it at a localhost provider, and asserts on what a user
would see.
"""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest
from stub_provider import StubProvider, text_turn, tool_turn

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"


def _env(home: Path, stub: StubProvider, **extra: str) -> dict[str, str]:
    """A hermetic environment: every persisted path under `home`, provider on the stub."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"openai": {"api_key": "test-key", "base_url": stub.base_url}}))
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PYTHONPATH": str(SRC),
        "QUARTZ_AUTH_FILE": str(home / "auth.json"),
        "QUARTZ_DB_PATH": str(home / "quartz.db"),
        "QUARTZ_CONFIG_FILE": str(home / "config.json"),
        "SESSION_DIR": str(home / "sessions"),
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    env.update(extra)
    return env


def _run(
    args: list[str], home: Path, stub: StubProvider, stdin: str | None = None, **extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "quartz", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=_env(home, stub, **extra),
        cwd=str(home),
        timeout=180,
    )


def test_headless_turn_streams_the_model_answer(tmp_path: Path) -> None:
    with StubProvider([text_turn("Hello from the stub.")]) as stub:
        result = _run(["-p", "hi", "--provider", "openai", "--model", "gpt-4.1"], tmp_path, stub)

    assert result.returncode == 0, result.stderr
    assert "Hello from the stub." in result.stdout
    assert stub.requests[0]["messages"][-1]["content"] == "hi"


def test_tool_call_round_trips_through_the_kernel(tmp_path: Path) -> None:
    """The full loop: provider over HTTP -> agent loop -> kernel worker -> result back."""
    with StubProvider([tool_turn("print(2 + 2)"), text_turn("The answer is 4.")]) as stub:
        result = _run(["-p", "what is 2+2", "--provider", "openai", "--model", "gpt-4.1"], tmp_path, stub)

    assert result.returncode == 0, result.stderr
    assert "The answer is 4." in result.stdout
    assert len(stub.requests) == 2
    assert stub.tool_results(1) == ["4"]


def test_cells_execute_in_a_separate_process(tmp_path: Path) -> None:
    """Kernel isolation is a process boundary; an in-process regression would hide elsewhere."""
    code = "import os; print(os.getpid())"
    with StubProvider([tool_turn(code), text_turn("done")]) as stub:
        result = _run(["-p", "pid", "--provider", "openai", "--model", "gpt-4.1"], tmp_path, stub)

    assert result.returncode == 0, result.stderr
    cell_pid = stub.tool_results(1)[0].strip()
    assert cell_pid.isdigit()
    assert cell_pid != str(os.getpid())


def test_plain_repl_starts_and_exits_cleanly(tmp_path: Path) -> None:
    """No terminal required: the line REPL must run, print its banner, and honour /quit."""
    with StubProvider([text_turn("unused")]) as stub:
        result = _run(["--provider", "openai", "--model", "gpt-4.1"], tmp_path, stub, stdin="/quit\n", QUARTZ_TUI="plain")

    assert result.returncode == 0, result.stderr
    assert "Run /help for commands" in result.stdout


def test_textual_tui_renders_and_quits(tmp_path: Path) -> None:
    """The TUI needs a terminal: drive it through a pty and assert it draws then exits 0."""
    with StubProvider([text_turn("unused")]) as stub:
        env = _env(tmp_path, stub, TERM="xterm-256color")
        primary, secondary = pty.openpty()
        proc = subprocess.Popen(
            [sys.executable, "-m", "quartz", "--provider", "openai", "--model", "gpt-4.1"],
            stdin=secondary,
            stdout=secondary,
            stderr=secondary,
            env=env,
            cwd=str(tmp_path),
            close_fds=True,
        )
        os.close(secondary)
        screen = b""
        deadline = time.monotonic() + 40.0
        try:
            while time.monotonic() < deadline and b"/help for commands" not in screen:
                ready, _, _ = select.select([primary], [], [], 0.5)
                if ready:
                    try:
                        chunk = os.read(primary, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    screen += chunk
            assert b"/help for commands" in screen, screen[-2000:].decode("utf-8", "replace")
            os.write(primary, b"/quit\r")
            assert proc.wait(timeout=40) == 0
        finally:
            os.close(primary)
            if proc.poll() is None:
                proc.kill()
                pytest.fail("quartz TUI did not exit after /quit")
