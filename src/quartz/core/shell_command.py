"""Local `!command` shell execution with secure interactive `sudo` askpass support."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import struct
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

PasswordProvider = Callable[[str, int], Awaitable[str | None]]

_DEFAULT_MAX_OUTPUT_BYTES = 262_144
_COMMAND_WRAPPERS = frozenset({"time", "nohup", "exec", "env", "do", "then", "else", "elif", "!"})
_SUDO_OPTS_WITH_ARG = frozenset({"-C", "-D", "-g", "-h", "-p", "-r", "-R", "-t", "-T", "-u", "-U"})
_SUDO_AUTH_OVERRIDE_LONG = frozenset({"--askpass", "--non-interactive", "--stdin"})
_SUDO_AUTH_OVERRIDE_SHORT = frozenset({"A", "n", "S"})
_SHELL_DELIMITERS = frozenset(" \t\r\n;|&()")


@dataclasses.dataclass(frozen=True)
class ShellCommandResult:
    """Captured result of running a local `!command`."""

    command: str
    returncode: int
    stdout: str
    stderr: str
    cancelled: bool = False


def parse_shell_command(text: str) -> str | None:
    """Extract the shell command from `!cmd` input, or return None if not a shell command."""
    stripped = text.strip()
    if not stripped.startswith("!"):
        return None
    return stripped[1:].strip()


def _is_env_assignment(token: str) -> bool:
    if "=" not in token or token.startswith("="):
        return False
    name, _ = token.split("=", 1)
    return bool(name) and (name[0].isalpha() or name[0] == "_") and all(ch.isalnum() or ch == "_" for ch in name)


def _read_shell_word(command: str, pos: int) -> tuple[str, int, bool]:
    """Read one shell word starting at *pos*, returning ``(word, end_pos, was_quoted)``."""
    n = len(command)
    start = pos
    quoted = False
    while pos < n:
        ch = command[pos]
        if ch in _SHELL_DELIMITERS:
            break
        if ch == "\\" and pos + 1 < n:
            quoted = True
            pos += 2
            continue
        if ch in ("'", '"'):
            quoted = True
            quote = ch
            pos += 1
            while pos < n:
                if quote == '"' and command[pos] == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if command[pos] == quote:
                    pos += 1
                    break
                pos += 1
            continue
        pos += 1
    return command[start:pos], pos, quoted


def _sudo_has_auth_flag(command: str, pos: int) -> bool:
    """Return True if the `sudo` invocation starting at *pos* already specifies -A, -n, or -S."""
    n = len(command)
    skip_next = False
    while pos < n:
        while pos < n and command[pos] in " \t":
            pos += 1
        if pos >= n or command[pos] in ";|&()\r\n":
            return False
        word, pos, _quoted = _read_shell_word(command, pos)
        if skip_next:
            skip_next = False
            continue
        if word == "--" or not word.startswith("-") or word == "-":
            return False
        if word in _SUDO_AUTH_OVERRIDE_LONG:
            return True
        if word in _SUDO_OPTS_WITH_ARG:
            skip_next = True
            continue
        if not word.startswith("--") and any(ch in _SUDO_AUTH_OVERRIDE_SHORT for ch in word[1:]):
            return True
    return False


def _find_sudo_insert_positions(command: str) -> list[int]:
    """Return character indices right after each unquoted `sudo` command needing `-A`."""
    positions: list[int] = []
    n = len(command)
    pos = 0
    expect_cmd = True
    while pos < n:
        ch = command[pos]
        if ch in " \t":
            pos += 1
            continue
        if ch in ";|&()\r\n":
            expect_cmd = True
            pos += 1
            continue
        word, end, quoted = _read_shell_word(command, pos)
        if expect_cmd:
            if not quoted and word == "sudo":
                if not _sudo_has_auth_flag(command, end):
                    positions.append(end)
                expect_cmd = False
            elif not quoted and (_is_env_assignment(word) or word in _COMMAND_WRAPPERS):
                expect_cmd = True
            else:
                expect_cmd = False
        pos = end
    return positions


def command_uses_sudo(command: str) -> bool:
    """Return True if *command* invokes `sudo` in a position that may prompt for a password."""
    return bool(_find_sudo_insert_positions(command))


def prepare_sudo_command(command: str) -> tuple[str, bool]:
    """Inject `-A` into `sudo` invocations so sudo uses `SUDO_ASKPASS` when needed."""
    positions = _find_sudo_insert_positions(command)
    if not positions:
        return command, False
    out = command
    for idx in reversed(positions):
        out = out[:idx] + " -A" + out[idx:]
    return out, True


def _verify_peer_uid(writer: asyncio.StreamWriter) -> bool:
    """Verify the Unix socket peer belongs to the current user (fail closed on mismatch)."""
    if not hasattr(os, "getuid"):
        return True
    sock = writer.get_extra_info("socket")
    if sock is None:
        return False
    expected_uid = os.getuid()
    if hasattr(socket, "SO_PEERCRED"):
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            return uid == expected_uid
        except OSError:
            return False
    return True


_ASKPASS_PY_TEMPLATE = """\
import json, socket, sys

sock_path = {sock_path!r}
token = {token!r}
prompt = sys.argv[1] if len(sys.argv) > 1 else "[sudo] password: "

try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        payload = json.dumps({{"token": token, "prompt": prompt}}) + "\\n"
        s.sendall(payload.encode("utf-8"))
        data = b""
        while b"\\n" not in data and len(data) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    if not data:
        sys.exit(1)
    resp = json.loads(data.decode("utf-8").splitlines()[0])
    if not resp.get("ok"):
        sys.exit(1)
    sys.stdout.write(str(resp.get("password", "")) + "\\n")
    sys.stdout.flush()
except Exception:
    sys.exit(1)
"""


class SudoAskpassBridge:
    """Ephemeral `SUDO_ASKPASS` helper backed by a `0o600` Unix socket in a `0o700` temp dir."""

    def __init__(self, password_provider: PasswordProvider) -> None:
        self._password_provider = password_provider
        self._tmpdir: str | None = None
        self._sock_path: str | None = None
        self._script_path: str | None = None
        self._server: asyncio.AbstractServer | None = None
        self._token = secrets.token_hex(32)
        self._attempts = 0
        self._prompt_lock = asyncio.Lock()

    async def __aenter__(self) -> str:
        try:
            tmpdir = tempfile.mkdtemp(prefix="quartz-askpass-")
            os.chmod(tmpdir, 0o700)
            self._tmpdir = tmpdir
            self._sock_path = os.path.join(tmpdir, "askpass.sock")
            self._server = await asyncio.start_unix_server(self._handle_client, path=self._sock_path)
            os.chmod(self._sock_path, 0o600)

            py_path = os.path.join(tmpdir, "askpass.py")
            py_src = _ASKPASS_PY_TEMPLATE.format(sock_path=self._sock_path, token=self._token)
            self._write_private_file(py_path, py_src, 0o600)

            script_path = os.path.join(tmpdir, "askpass.sh")
            sh_src = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(py_path)} "$@"\n'
            self._write_private_file(script_path, sh_src, 0o700)
            self._script_path = script_path
            return script_path
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *_: Any) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        self._sock_path = None
        self._script_path = None

    @staticmethod
    def _write_private_file(path: str, content: str, mode: int) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if not _verify_peer_uid(writer):
                return
            raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8", errors="replace"))
            token = str(req.get("token", ""))
            if not secrets.compare_digest(token, self._token):
                return
            prompt = str(req.get("prompt", "[sudo] password: "))
            async with self._prompt_lock:
                self._attempts += 1
                attempt = self._attempts
                password = await self._password_provider(prompt, attempt)
            if password is None:
                resp_bytes = b'{"ok": false}\n'
            else:
                resp_bytes = (json.dumps({"ok": True, "password": password}) + "\n").encode("utf-8")
                password = ""
            writer.write(resp_bytes)
            await writer.drain()
        except Exception:
            with contextlib.suppress(Exception):
                writer.write(b'{"ok": false}\n')
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


async def _read_bounded(stream: asyncio.StreamReader | None, max_bytes: int) -> str:
    if stream is None:
        return ""
    buf = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
    text = buf.decode("utf-8", errors="replace")
    if truncated:
        text += "\n... [output truncated]"
    return text


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    use_pg = os.name == "posix" and hasattr(os, "killpg")
    if use_pg:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    else:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=1.0)
    except TimeoutError, asyncio.CancelledError:
        if use_pg:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()


async def _spawn_and_collect(
    shell_cmd: str,
    *,
    original_cmd: str,
    cwd: Path | str,
    env: dict[str, str] | None,
    max_output_bytes: int,
) -> ShellCommandResult:
    spawn_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        spawn_kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_shell(
        shell_cmd,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **spawn_kwargs,
    )
    try:
        stdout, stderr = await asyncio.gather(
            _read_bounded(proc.stdout, max_output_bytes),
            _read_bounded(proc.stderr, max_output_bytes),
        )
        returncode = await proc.wait()
    except asyncio.CancelledError:
        await _terminate_proc(proc)
        raise
    return ShellCommandResult(
        command=original_cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


async def run_shell_command(
    command: str,
    *,
    cwd: Path | str,
    password_provider: PasswordProvider | None = None,
    max_output_bytes: int = _DEFAULT_MAX_OUTPUT_BYTES,
) -> ShellCommandResult:
    """Run *command* in a local subshell, wiring secure `SUDO_ASKPASS` for `sudo` commands."""
    rewritten, needs_askpass = prepare_sudo_command(command)
    if needs_askpass and password_provider is not None and hasattr(socket, "AF_UNIX"):
        async with SudoAskpassBridge(password_provider) as askpass_path:
            env = {**os.environ, "SUDO_ASKPASS": askpass_path}
            return await _spawn_and_collect(
                rewritten,
                original_cmd=command,
                cwd=cwd,
                env=env,
                max_output_bytes=max_output_bytes,
            )
    return await _spawn_and_collect(
        command,
        original_cmd=command,
        cwd=cwd,
        env=None,
        max_output_bytes=max_output_bytes,
    )
