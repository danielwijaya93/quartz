"""Shared protocol, socket framing, command validation, and file-argument hashing.

Must remain Python 3.13+ standard-library-only so it can be copied to
``/usr/local/lib/quartz-sudo/`` and executed by system ``/usr/bin/python3``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Any

IS_MACOS = sys.platform == "darwin"

# Default runtime paths
RUNTIME_DIR = Path("/usr/local/lib/quartz-sudo")
CONFIG_DIR = Path("/etc/quartz-sudo")
STATE_DIR = Path("/var/lib/quartz-sudo")
LOG_DIR = Path("/var/log/quartz-sudo")
RUN_DIR = Path("/var/run/quartz-sudo") if IS_MACOS else Path("/run/quartz-sudo")
WEB_RUN_DIR = Path("/var/run/quartz-sudo-web") if IS_MACOS else Path("/run/quartz-sudo-web")
DEFAULT_EXEC_CWD = "/var/root" if IS_MACOS else "/root"

REQ_SOCK = RUN_DIR / "req.sock"
CTRL_SOCK = RUN_DIR / "ctrl.sock"
WEB_SOCK = WEB_RUN_DIR / "web.sock"

CONFIG_FILE = CONFIG_DIR / "config.json"
NOTIFY_FILE = CONFIG_DIR / "notify.json"
CREDENTIALS_FILE = CONFIG_DIR / "credentials.json"
AUDIT_LOG = LOG_DIR / "audit.jsonl"

DEFAULT_PORT = 9443
DEFAULT_TIMEOUT_SECONDS = 240
DEFAULT_CMD_TIMEOUT_SECONDS = 120
DEFAULT_COOLDOWN_SECONDS = 300
DENY_COOLDOWN_SECONDS = 5
MAX_PENDING_REQUESTS = 5
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_MAX_REQUESTS_PER_HOUR = 30
DEFAULT_OUTPUT_TAIL_BYTES = 65_536
DEFAULT_MAX_HASH_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB per file argument
DEFAULT_MAX_TOTAL_HASH_BYTES = 512 * 1024 * 1024  # 512 MiB total per request
MAX_IPC_MESSAGE_BYTES = 262_144  # 256 KiB

TRUSTED_BIN_DIRS: tuple[str, ...] = (
    "/usr/bin",
    "/usr/sbin",
    "/bin",
    "/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/lib",
    "/usr/libexec",
)

# Unicode bidirectional / invisible control characters that can visually spoof commands.
_FORBIDDEN_BIDI_CHARS: frozenset[str] = frozenset(
    {
        "\u200e",  # LRM
        "\u200f",  # RLM
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
        "\u061c",  # ALM
        "\ufeff",  # BOM / ZWNBSP
    }
)


class ValidationError(ValueError):
    """Raised when a sudo request fails security validation."""


def validate_text_clean(text: str, field: str, *, max_len: int = 4096) -> None:
    """Reject control characters, newlines, and Unicode bidi/spoofing characters."""
    if not isinstance(text, str):
        raise ValidationError(f"{field} must be a string")
    if len(text) > max_len:
        raise ValidationError(f"{field} exceeds maximum length ({max_len})")
    for ch in text:
        code = ord(ch)
        if ch in _FORBIDDEN_BIDI_CHARS:
            raise ValidationError(f"{field} contains forbidden directional/invisible character U+{code:04X}")
        if code < 0x20 or code == 0x7F:
            raise ValidationError(f"{field} contains forbidden control character U+{code:04X}")
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf"):
            raise ValidationError(f"{field} contains forbidden format/control character U+{code:04X}")


def _check_root_owned_safe_path(path: Path, *, expect_file: bool) -> None:
    """Verify that ``path`` and all of its parent directories are root-owned and non-writable by group/others."""
    current = path
    checked: list[Path] = []
    while True:
        checked.append(current)
        if current == current.parent:
            break
        current = current.parent

    for idx, part in enumerate(checked):
        try:
            st = os.lstat(part)
        except OSError as exc:
            raise ValidationError(f"Cannot stat path component {part}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValidationError(f"Symlink not allowed in resolved path component: {part}")
        if st.st_uid != 0:
            raise ValidationError(f"Path component {part} is not owned by root (uid={st.st_uid})")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValidationError(f"Path component {part} is writable by group or others")
        if idx == 0 and expect_file:
            if not stat.S_ISREG(st.st_mode):
                raise ValidationError(f"Program {part} is not a regular file")
            if not (st.st_mode & stat.S_IXUSR):
                raise ValidationError(f"Program {part} is not executable")


def validate_command(
    argv: list[str],
    reason: str,
    *,
    trusted_dirs: tuple[str, ...] = TRUSTED_BIN_DIRS,
    check_root_ownership: bool = True,
) -> tuple[str, list[str]]:
    """Validate reason and argv, returning ``(resolved_binary, argv)``.

    Raises ``ValidationError`` on any policy violation.
    """
    if not isinstance(argv, list) or not argv:
        raise ValidationError("Command argv must be a non-empty list")
    if len(argv) > 128:
        raise ValidationError("Command has too many arguments (max 128)")
    if not reason or not reason.strip():
        raise ValidationError("Reason must be a non-empty string")

    validate_text_clean(reason, "reason", max_len=512)
    for i, arg in enumerate(argv):
        validate_text_clean(arg, f"argv[{i}]", max_len=4096)

    prog = argv[0]
    if not os.path.isabs(prog):
        raise ValidationError(f"Program path must be absolute: {prog!r}")

    try:
        resolved = Path(os.path.realpath(prog))
    except OSError as exc:
        raise ValidationError(f"Cannot resolve program path {prog!r}: {exc}") from exc

    # Ensure resolved binary sits inside a trusted directory.
    resolved_trusted = [Path(os.path.realpath(d)) for d in trusted_dirs if os.path.exists(d)]
    if not any(resolved.parent == td or td in resolved.parents for td in resolved_trusted):
        raise ValidationError(f"Program {resolved} is outside trusted directories: {trusted_dirs}")

    if not resolved.exists():
        raise ValidationError(f"Program does not exist: {resolved}")

    if check_root_ownership:
        _check_root_owned_safe_path(resolved, expect_file=True)

    return str(resolved), list(argv)


def _is_unresolved_root_owned_safe_file(path: Path) -> bool:
    """Return True only if ``path`` and every parent are non-symlinks, root-owned, and non-writable by non-root."""
    try:
        _check_root_owned_safe_path(path, expect_file=False)
        st = os.lstat(path)
        return stat.S_ISREG(st.st_mode)
    except (ValidationError, OSError) as _exc:
        return False


def snapshot_file_arguments(
    argv: list[str],
    *,
    max_file_bytes: int = DEFAULT_MAX_HASH_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_HASH_BYTES,
) -> dict[str, dict[str, Any]]:
    """Hash any existing regular file referenced in ``argv[1:]`` whose path is not root-owned end-to-end.

    Only skips a path when the *unresolved* path and all of its parent directories are
    non-symlinks, root-owned, and non-writable by group/others. This prevents symlink-to-root
    TOCTOU bypasses (e.g. ``/tmp/link -> /etc/hostname`` flipped to ``/tmp/evil``).
    """
    snapshots: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for arg in argv[1:]:
        candidate = arg
        if "=" in arg and arg.startswith("-"):
            _, rhs = arg.split("=", 1)
            if rhs.startswith("/"):
                candidate = rhs
        if not candidate.startswith("/"):
            continue
        if _is_unresolved_root_owned_safe_file(Path(candidate)):
            continue
        try:
            real = os.path.realpath(candidate)
            st = os.stat(real)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > max_file_bytes:
            raise ValidationError(f"Non-root file argument {candidate} exceeds {max_file_bytes} bytes")
        total_bytes += st.st_size
        if total_bytes > max_total_bytes:
            raise ValidationError(f"Total non-root file arguments exceed {max_total_bytes} bytes")
        h = hashlib.sha256()
        with open(real, "rb") as f:
            while chunk := f.read(65_536):
                h.update(chunk)
        snapshots[candidate] = {
            "realpath": real,
            "sha256": h.hexdigest(),
            "size": st.st_size,
            "uid": st.st_uid,
            "dev": st.st_dev,
            "ino": st.st_ino,
        }
    return snapshots


def verify_file_snapshots(snapshots: dict[str, dict[str, Any]]) -> None:
    """Re-verify every snapshotted file argument immediately before execution."""
    for arg, expected in snapshots.items():
        try:
            real = os.path.realpath(arg)
            st = os.stat(real)
        except OSError as exc:
            raise ValidationError(f"File argument {arg} disappeared before execution: {exc}") from exc
        if real != expected["realpath"]:
            raise ValidationError(f"File argument {arg} realpath changed before execution (TOCTOU blocked)")
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_size != expected["size"]
            or st.st_dev != expected.get("dev", st.st_dev)
            or st.st_ino != expected.get("ino", st.st_ino)
        ):
            raise ValidationError(f"File argument {arg} modified before execution (TOCTOU blocked)")
        h = hashlib.sha256()
        with open(real, "rb") as f:
            while chunk := f.read(65_536):
                h.update(chunk)
        if h.hexdigest() != expected["sha256"]:
            raise ValidationError(f"File argument {arg} SHA-256 changed before execution (TOCTOU blocked)")


def canonical_command_hash(
    request_id: str,
    resolved_binary: str,
    argv: list[str],
    file_snapshots: dict[str, dict[str, Any]],
) -> str:
    """Return a deterministic SHA-256 hex digest of the exact command payload."""
    payload = json.dumps(
        {
            "request_id": request_id,
            "binary": resolved_binary,
            "argv": argv,
            "files": file_snapshots,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def send_json_line(sock: socket.socket, obj: dict[str, Any]) -> None:
    """Send a single newline-delimited JSON object over ``sock``."""
    raw = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw) > MAX_IPC_MESSAGE_BYTES:
        raise ValueError("IPC message exceeds maximum size")
    sock.sendall(raw)


def recv_json_line(sock: socket.socket, *, max_bytes: int = MAX_IPC_MESSAGE_BYTES) -> dict[str, Any]:
    """Read a single newline-delimited JSON object from ``sock``."""
    buf = bytearray()
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError("IPC message exceeds maximum size")
    if not buf:
        raise EOFError("Peer closed connection before sending a complete line")
    data = json.loads(buf.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("IPC message must be a JSON object")
    return data


def ipc_call(sock_path: Path | str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """Perform a single request/response JSON-line call over a Unix domain socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        send_json_line(s, payload)
        return recv_json_line(s)
