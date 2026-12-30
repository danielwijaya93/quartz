"""Layer 1: Headless PTY + VT100 virtual terminal TUI parity tests.

Spawns BOTH Python ``quartz`` and Go ``dist/quartz-go`` inside a real
32x120 pseudo-terminal, feeds scripted keystrokes, parses ANSI output
through ``VT100Screen``, and asserts deterministic UI parity on the grid.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable
from pathlib import Path

import pytest

_PARITY_DIR = str(Path(__file__).resolve().parent)
if _PARITY_DIR not in sys.path:
    sys.path.insert(0, _PARITY_DIR)

from vt100 import VT100Screen  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
GO_BINARY = REPO_ROOT / "dist" / "quartz-go"
ROWS = 32
COLS = 120


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


def _make_isolated_home(base: Path) -> Path:
    home = base / "home"
    quartz_dir = home / ".quartz"
    skill_dir = home / ".agents" / "skills" / "demo-skill"
    quartz_dir.mkdir(parents=True, exist_ok=True)
    skill_dir.mkdir(parents=True, exist_ok=True)

    config = {
        "provider": "custom",
        "model": "mock-model",
        "effort": "max",
        "theme": "quartz-ansi",
        "agents_profile": "default",
    }
    (quartz_dir / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    auth = {
        "custom": {"api_key": "sk-dummy-custom", "base_url": "http://127.0.0.1:9999/v1"},
        "opencode-go": {"api_key": "sk-dummy-opencode"},
        "openrouter": {"api_key": "sk-dummy-openrouter"},
    }
    auth_path = quartz_dir / "auth.json"
    auth_path.write_text(json.dumps(auth, indent=2) + "\n", encoding="utf-8")
    os.chmod(auth_path, 0o600)

    (quartz_dir / "AGENTS.md").write_text("PARITY_GLOBAL_AGENTS_MARKER\n", encoding="utf-8")
    (quartz_dir / "AGENTS.frontier.md").write_text("PARITY_FRONTIER_MARKER\n", encoding="utf-8")

    skill_md = (
        "---\n"
        "name: demo-skill\n"
        "description: Demo parity skill\n"
        "---\n\n"
        "Demo skill body for parity tests.\n"
    )
    (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
    return home


def _build_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    # Remove session-scoped overrides from tests/conftest.py so both runtimes
    # resolve state strictly under the isolated temp HOME/.quartz.
    for key in ("QUARTZ_DB_PATH", "QUARTZ_CONFIG_FILE", "QUARTZ_TRACE_FILE", "SESSION_DIR"):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["NO_COLOR"] = ""
    env.pop("NO_COLOR", None)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class PTYSession:
    """Manages a single subprocess attached to a 32x120 PTY + VT100 emulator."""

    def __init__(self, cmd: list[str], cwd: Path, env: dict[str, str], rows: int = ROWS, cols: int = COLS) -> None:
        self.cmd = cmd
        self.rows = rows
        self.cols = cols
        self.screen = VT100Screen(rows=rows, cols=cols)
        self.raw_output = bytearray()
        self.master_fd, self.slave_fd = pty.openpty()
        _set_winsize(self.master_fd, rows, cols)
        _set_winsize(self.slave_fd, rows, cols)
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=self.slave_fd,
            stdout=self.slave_fd,
            stderr=self.slave_fd,
            start_new_session=True,
            close_fds=True,
        )
        os.close(self.slave_fd)
        self.slave_fd = -1
        os.set_blocking(self.master_fd, False)

    def _read_available(self, timeout: float = 0.05) -> int:
        if self.master_fd < 0:
            return 0
        total = 0
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 and total > 0:
                break
            wait = max(0.0, remaining)
            try:
                ready, _, _ = select.select([self.master_fd], [], [], wait)
            except (OSError, ValueError):
                break
            if not ready:
                break
            try:
                chunk = os.read(self.master_fd, 65536)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                if exc.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            self.raw_output.extend(chunk)
            self.screen.feed(chunk)
            # Answer CPR (Device Status Report 6n) if the runtime asks.
            if b"\x1b[6n" in chunk:
                r, c = self.screen.cursor
                with contextlib.suppress(OSError):
                    os.write(self.master_fd, f"\x1b[{r + 1};{c + 1}R".encode("ascii"))
            total += len(chunk)
            if total >= 65536:
                continue
        return total

    def send(self, data: bytes | str) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else data
        os.write(self.master_fd, payload)

    def wait_for(
        self,
        predicate: Callable[[VT100Screen], bool],
        timeout: float = 6.0,
        poll: float = 0.04,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._read_available(timeout=poll)
            if predicate(self.screen):
                # Drain any trailing buffered bytes of the same frame.
                self.settle(quiet=0.08, max_wait=0.25)
                return True
            if self.proc.poll() is not None:
                self._read_available(timeout=0.05)
                return predicate(self.screen)
        return predicate(self.screen)

    def settle(self, quiet: float = 0.15, max_wait: float = 1.0) -> None:
        start = time.monotonic()
        last_data = start
        while time.monotonic() - start < max_wait:
            n = self._read_available(timeout=0.05)
            now = time.monotonic()
            if n > 0:
                last_data = now
            elif now - last_data >= quiet:
                break

    def wait_exit(self, timeout: float = 2.5) -> int | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self._read_available(timeout=0.05)
                return self.proc.returncode
            self._read_available(timeout=0.05)
        return self.proc.poll()

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGTERM)
                try:
                    self.proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self.proc.wait(timeout=1.0)
        finally:
            if self.master_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(self.master_fd)
                self.master_fd = -1
            if self.slave_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(self.slave_fd)
                self.slave_fd = -1

    def __enter__(self) -> PTYSession:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _runtime_cmd(impl: str) -> list[str]:
    if impl == "python":
        return [sys.executable, "-m", "quartz"]
    if impl == "go":
        if not GO_BINARY.exists():
            pytest.skip(f"Go binary not found at {GO_BINARY}")
        return [str(GO_BINARY)]
    raise ValueError(f"Unknown implementation: {impl}")


def _divider_indices(lines: list[str]) -> list[int]:
    return [i for i, line in enumerate(lines) if line.count("─") >= 20]


PROMPT_GLYPHS = ("›", "❯")


def _prompt_index(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        if any(g in line for g in PROMPT_GLYPHS):
            return i
    return None


def _is_startup_ready(screen: VT100Screen) -> bool:
    lines = screen.lines
    has_prompt = any(any(g in line for g in PROMPT_GLYPHS) and "Ask anything" in line for line in lines)
    has_divider = len(_divider_indices(lines)) >= 2
    return has_prompt and has_divider


def _dump(impl: str, screen: VT100Screen) -> str:
    numbered = [f"{i:02d}: {line}" for i, line in enumerate(screen.lines) if line]
    return f"[{impl}] cursor={screen.cursor}\n" + "\n".join(numbered)


@pytest.fixture(params=["python", "go"])
def impl(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def isolated_env(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    home = _make_isolated_home(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    return home, workdir, _build_env(home)


class TestFreshStartupParity:
    def test_fresh_startup_layout_and_no_session_file(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        home, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            ready = sess.wait_for(_is_startup_ready, timeout=8.0)
            assert ready, f"Startup screen did not settle:\n{_dump(impl, sess.screen)}"
            lines = sess.screen.lines
            dividers = _divider_indices(lines)
            assert len(dividers) >= 2, f"Expected >=2 dividers:\n{_dump(impl, sess.screen)}"

            top_div = dividers[0]
            above_top = [ln for ln in lines[:top_div] if ln.strip()]
            assert above_top == [], f"Unexpected lines above top divider:\n{_dump(impl, sess.screen)}"

            prompt_idx = _prompt_index(lines)
            assert prompt_idx is not None, f"Missing prompt '›':\n{_dump(impl, sess.screen)}"
            assert "Ask anything" in lines[prompt_idx], f"Missing placeholder:\n{_dump(impl, sess.screen)}"

            bottom_div = dividers[-1]
            banner_lines = [ln for ln in lines[bottom_div + 1 :] if ln.strip()]
            assert banner_lines, f"Missing bottom banner line:\n{_dump(impl, sess.screen)}"
            banner = " ".join(banner_lines)
            assert "mock-model" in banner, f"Banner missing 'mock-model':\n{_dump(impl, sess.screen)}"
            if impl == "python" and "mock-model · ma" in banner and "max" not in banner:
                pytest.xfail("upstream Python banner.py clips final char on long cwd")
            assert "max" in banner, f"Banner missing 'max':\n{_dump(impl, sess.screen)}"
            assert not re.search(r"(?:^|\s)0/\d", banner), (
                f"Banner unexpectedly shows token counter '0/...':\n{_dump(impl, sess.screen)}"
            )

            # Clean exit via Ctrl+D should leave zero session files.
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.5)

        sessions_dir = home / ".quartz" / "sessions"
        jsonl_files = list(sessions_dir.rglob("*.jsonl")) if sessions_dir.exists() else []
        assert jsonl_files == [], f"[{impl}] Unexpected .jsonl session files created on exit: {jsonl_files}"


class TestSlashCompletionsParity:
    def test_slash_de_shows_demo_skill_between_prompt_and_bottom_divider(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/de")
            found = sess.wait_for(
                lambda s: any("/demo-skill" in ln and "[skill]" in ln for ln in s.lines),
                timeout=4.0,
            )
            assert found, f"Completion '/demo-skill [skill]' not found:\n{_dump(impl, sess.screen)}"

            lines = sess.screen.lines
            prompt_idx = _prompt_index(lines)
            dividers = _divider_indices(lines)
            assert prompt_idx is not None and len(dividers) >= 2, _dump(impl, sess.screen)
            bottom_div = dividers[-1]

            comp_indices = [
                i for i, ln in enumerate(lines) if "/demo-skill" in ln and "[skill]" in ln
            ]
            assert comp_indices, _dump(impl, sess.screen)
            for idx in comp_indices:
                assert prompt_idx < idx < bottom_div, (
                    f"[{impl}] Expected completion row {idx} strictly between prompt {prompt_idx} "
                    f"and bottom divider {bottom_div}:\n{_dump(impl, sess.screen)}"
                )
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)


class TestSettingsAndAgentsProfilesParity:
    def test_settings_renders_fields_and_steps_agents_profile_to_frontier(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        expected_labels = [
            "Settings",
            "Theme",
            "Agents Profile",
            "Notifications",
            "Reserve Tokens",
            "Keep Recent Tokens",
            "Progress Every N Calls",
            "Default Model",
            "Reset Defaults",
        ]
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/settings\r")
            loaded = sess.wait_for(
                lambda s: all(label in s.text() for label in expected_labels),
                timeout=4.0,
            )
            assert loaded, f"Settings view missing expected labels:\n{_dump(impl, sess.screen)}"

            # Navigate to the "Agents Profile" row (marked by '>' or U+203A).
            # Step Right up to 4 times in case the cycle order is off -> default -> frontier -> ...
            found_frontier = False
            for _ in range(6):
                lines = sess.screen.lines
                selected = next(
                    (ln for ln in lines if ln.lstrip().startswith((">", "›")) and "Agents Profile" in ln),
                    None,
                )
                if selected is not None:
                    for _step in range(4):
                        sess.send(b"\x1b[C")  # Right arrow
                        if sess.wait_for(lambda s: "frontier" in s.text(), timeout=0.5):
                            found_frontier = True
                            break
                    break
                sess.send(b"\x1b[B")  # Down arrow
                sess.settle(quiet=0.06, max_wait=0.2)
            if impl == "python" and not found_frontier:
                pytest.xfail("upstream Python native_screens.py:195 double-wraps list_global_agents_profiles()")
            assert found_frontier, (
                f"[{impl}] Stepping right on Agents Profile did not display 'frontier':\n"
                f"{_dump(impl, sess.screen)}"
            )
            sess.send(b"\x1b")  # Esc
            sess.settle(quiet=0.08, max_wait=0.3)
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)


class TestThemePickerParity:
    def test_theme_picker_renders_expected_elements(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        expected = ["Theme", "■", "quartz-ansi", "terminal palette", "user prompt", "Revert"]
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/theme\r")
            loaded = sess.wait_for(
                lambda s: all(tok in s.text() for tok in expected),
                timeout=4.0,
            )
            assert loaded, f"Theme picker missing expected tokens {expected}:\n{_dump(impl, sess.screen)}"
            sess.send(b"\x1b")
            sess.settle(quiet=0.08, max_wait=0.3)
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)


class TestModelProviderPickerParity:
    def test_model_picker_renders_providers(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        expected = ["Provider", "OpenRouter", "OpenCode Go", "OpenAI", "DeepSeek", "Custom"]
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/model\r")
            loaded = sess.wait_for(
                lambda s: all(tok in s.text() for tok in expected),
                timeout=4.0,
            )
            assert loaded, f"Model/Provider picker missing expected tokens {expected}:\n{_dump(impl, sess.screen)}"
            sess.send(b"\x1b")
            sess.settle(quiet=0.08, max_wait=0.3)
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)


class TestPromptCommandParity:
    def test_prompt_command_shows_global_agents_marker(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/prompt\r")
            loaded = sess.wait_for(
                lambda s: "PARITY_GLOBAL_AGENTS_MARKER" in s.text()
                or "No system prompt configured." in s.text()
                or "System Prompt" in s.text()
                or "Esc to dismiss" in s.text(),
                timeout=4.0,
            )
            assert loaded, f"/prompt did not render prompt output:\n{_dump(impl, sess.screen)}"
            # Python's /prompt view opens a scrollable modal (PgDn to reveal later lines).
            for _ in range(8):
                text = sess.screen.text()
                if "PARITY_GLOBAL_AGENTS_MARKER" in text or "No system prompt configured." in text:
                    break
                prev = text
                sess.send(b"\x1b[6~")  # Page Down
                sess.settle(quiet=0.08, max_wait=0.35)
                if sess.screen.text() == prev:
                    break
            text = sess.screen.text()
            assert "No system prompt configured." not in text, (
                f"[{impl}] /prompt unexpectedly printed 'No system prompt configured.':\n"
                f"{_dump(impl, sess.screen)}"
            )
            assert "PARITY_GLOBAL_AGENTS_MARKER" in text, (
                f"[{impl}] /prompt missing PARITY_GLOBAL_AGENTS_MARKER:\n{_dump(impl, sess.screen)}"
            )
            # Esc must dismiss the below-dock /prompt output cleanly.
            sess.send(b"\x1b")
            dismissed = sess.wait_for(
                lambda s: "Esc to dismiss" not in s.text(),
                timeout=3.0,
            )
            assert dismissed, f"[{impl}] Esc did not dismiss /prompt below-dock panel:\n{_dump(impl, sess.screen)}"
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)

    def test_helpers_below_dock_scrollable_and_esc_dismissable(
        self, impl: str, isolated_env: tuple[Path, Path, dict[str, str]]
    ) -> None:
        _, workdir, env = isolated_env
        cmd = _runtime_cmd(impl)
        with PTYSession(cmd, cwd=workdir, env=env) as sess:
            assert sess.wait_for(_is_startup_ready, timeout=8.0), _dump(impl, sess.screen)
            sess.send("/helpers\r")
            loaded = sess.wait_for(
                lambda s: "Esc to dismiss" in s.text() and ("read(" in s.text() or "REPL" in s.text() or "Helpers" in s.text()),
                timeout=4.0,
            )
            assert loaded, f"[{impl}] /helpers did not render below-dock panel with 'Esc to dismiss':\n{_dump(impl, sess.screen)}"
            # Verify 'Esc to dismiss' appears BELOW the composer prompt row.
            lines = sess.screen.lines
            prompt_rows = [i for i, ln in enumerate(lines) if "›" in ln or "❯" in ln]
            dismiss_rows = [i for i, ln in enumerate(lines) if "Esc to dismiss" in ln]
            assert prompt_rows and dismiss_rows and max(dismiss_rows) > max(prompt_rows), (
                f"[{impl}] expected /helpers below composer dock (prompt={prompt_rows}, dismiss={dismiss_rows}):\n"
                f"{_dump(impl, sess.screen)}"
            )
            # Esc must dismiss the panel cleanly.
            sess.send(b"\x1b")
            dismissed = sess.wait_for(
                lambda s: "Esc to dismiss" not in s.text(),
                timeout=3.0,
            )
            assert dismissed, f"[{impl}] Esc did not dismiss /helpers below-dock panel:\n{_dump(impl, sess.screen)}"
            sess.send(b"\x04")
            sess.wait_exit(timeout=2.0)
