"""Layer 3: Scripted mock-LLM end-to-end replay parity tests.

Runs both Python ``quartz`` and Go ``dist/quartz-go`` against the same local
OpenAI-compatible SSE server and verifies matching behavior for:
1. Streaming text output
2. Multi-turn Python cell tool execution + workspace side effects
3. ``--resume`` multi-turn session memory
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
QUARTZ_GO = REPO_ROOT / "dist" / "quartz-go"


def _require_go_binary() -> Path:
    if not QUARTZ_GO.is_file():
        pytest.fail(f"Go binary not found at {QUARTZ_GO}; run `make build` first.")
    return QUARTZ_GO


def _python_cmd() -> list[str]:
    return [sys.executable, "-m", "quartz"]


def _write_isolated_env(home_dir: Path, base_url: str, *, model: str = "mock-model") -> dict[str, str]:
    quartz_dir = home_dir / ".quartz"
    quartz_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir = quartz_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    auth_file = quartz_dir / "auth.json"
    auth_file.write_text(
        json.dumps({"openai": {"api_key": "sk-parity-test", "base_url": base_url}}),
        encoding="utf-8",
    )
    os.chmod(auth_file, 0o600)
    settings_file = quartz_dir / "settings.json"
    settings_file.write_text(
        json.dumps({"provider": "openai", "model": model, "effort": "low"}),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["SESSION_DIR"] = str(sessions_dir)
    env["QUARTZ_AUTH_FILE"] = str(auth_file)
    return env


def _sse_text_chunks(model: str, text: str) -> bytes:
    c1 = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
    }
    c2 = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
    }
    return f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode()


def _sse_tool_call_chunks(model: str, tool_name: str, args_dict: dict[str, Any], call_id: str = "call_parity_1") -> bytes:
    args_str = json.dumps(args_dict)
    c1 = {
        "id": "chatcmpl-tc-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {"name": tool_name, "arguments": args_str},
                        }
                    ],
                },
                "finish_reason": None,
            }
        ],
    }
    c2 = {
        "id": "chatcmpl-tc-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 12, "total_tokens": 20},
    }
    return f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode()


class _ScriptedSSEServer:
    """Thread-safe local OpenAI SSE mock server driven by a responder callback."""

    def __init__(self, responder: Callable[[dict[str, Any], int], bytes]) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                with outer._lock:
                    idx = len(outer.requests)
                    outer.requests.append(body)
                payload = outer.responder(body, idx)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


def _pick_python_tool_name(body: dict[str, Any]) -> str:
    tools = body.get("tools") or []
    names = [t.get("function", {}).get("name", "") for t in tools if isinstance(t, dict)]
    for candidate in ("python", "ipython"):
        if candidate in names:
            return candidate
    return names[0] if names else "python"


def _latest_session_id(sessions_dir: Path) -> str:
    files = sorted(sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    assert files, f"No session JSONL files found in {sessions_dir}"
    return files[0].stem


def test_streaming_text_parity(tmp_path: Path) -> None:
    """Both Python and Go stream 'pong from mock llm' against the same mock SSE server."""
    go_bin = _require_go_binary()
    srv = _ScriptedSSEServer(lambda body, _idx: _sse_text_chunks(body.get("model", "mock-model"), "pong from mock llm"))
    srv.start()
    try:
        for label, cmd_prefix in (("python", _python_cmd()), ("go", [str(go_bin)])):
            home_dir = tmp_path / f"{label}-home"
            work_dir = tmp_path / f"{label}-work"
            work_dir.mkdir(parents=True)
            env = _write_isolated_env(home_dir, srv.base_url)

            res = subprocess.run(
                [
                    *cmd_prefix,
                    "-p",
                    "ping",
                    "--provider",
                    "openai",
                    "--model",
                    "mock-model",
                    "--cwd",
                    str(work_dir),
                ],
                env=env,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert res.returncode == 0, f"[{label}] exit {res.returncode}\nstderr: {res.stderr}\nstdout: {res.stdout}"
            assert "pong from mock llm" in res.stdout, f"[{label}] unexpected stdout: {res.stdout!r}"
    finally:
        srv.stop()


def test_multiturn_python_cell_tool_parity(tmp_path: Path) -> None:
    """Both Python and Go execute a Python cell tool call and return 'done-parity'."""
    go_bin = _require_go_binary()
    cell_code = "from pathlib import Path; Path('parity_out.txt').write_text('hello-parity'); print('cell-ran')"

    def responder(body: dict[str, Any], _idx: int) -> bytes:
        messages = body.get("messages") or []
        has_tool_result = any(m.get("role") == "tool" for m in messages if isinstance(m, dict))
        model = body.get("model", "mock-model")
        if not has_tool_result:
            tool_name = _pick_python_tool_name(body)
            return _sse_tool_call_chunks(model, tool_name, {"code": cell_code})
        return _sse_text_chunks(model, "done-parity")

    srv = _ScriptedSSEServer(responder)
    srv.start()
    try:
        for label, cmd_prefix in (("python", _python_cmd()), ("go", [str(go_bin)])):
            srv.reset()
            home_dir = tmp_path / f"{label}-home"
            work_dir = tmp_path / f"{label}-work"
            work_dir.mkdir(parents=True)
            env = _write_isolated_env(home_dir, srv.base_url)

            res = subprocess.run(
                [
                    *cmd_prefix,
                    "-p",
                    "run the parity script",
                    "--provider",
                    "openai",
                    "--model",
                    "mock-model",
                    "--cwd",
                    str(work_dir),
                ],
                env=env,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert res.returncode == 0, f"[{label}] exit {res.returncode}\nstderr: {res.stderr}\nstdout: {res.stdout}"
            assert "done-parity" in res.stdout, f"[{label}] unexpected stdout: {res.stdout!r}"
            out_file = work_dir / "parity_out.txt"
            assert out_file.is_file(), f"[{label}] expected {out_file} to be created"
            assert out_file.read_text(encoding="utf-8") == "hello-parity", f"[{label}] unexpected file content"
    finally:
        srv.stop()


def test_resume_multiturn_memory_parity(tmp_path: Path) -> None:
    """Both Python and Go preserve turn-1 user memory across `--resume <session_id>`."""
    go_bin = _require_go_binary()
    srv = _ScriptedSSEServer(lambda body, idx: _sse_text_chunks(body.get("model", "mock-model"), f"ack-{idx + 1}"))
    srv.start()
    try:
        for label, cmd_prefix in (("python", _python_cmd()), ("go", [str(go_bin)])):
            srv.reset()
            home_dir = tmp_path / f"{label}-home"
            work_dir = tmp_path / f"{label}-work"
            work_dir.mkdir(parents=True)
            env = _write_isolated_env(home_dir, srv.base_url)
            sessions_dir = Path(env["SESSION_DIR"])

            t1 = subprocess.run(
                [
                    *cmd_prefix,
                    "-p",
                    "remember alpha",
                    "--provider",
                    "openai",
                    "--model",
                    "mock-model",
                    "--cwd",
                    str(work_dir),
                ]
                + (["--json"] if label == "go" else []),
                env=env,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert t1.returncode == 0, f"[{label} turn 1] stderr: {t1.stderr}\nstdout: {t1.stdout}"
            if label == "go":
                session_id = json.loads(t1.stdout)["session_id"]
            else:
                session_id = _latest_session_id(sessions_dir)
            assert session_id

            srv.reset()
            t2 = subprocess.run(
                [
                    *cmd_prefix,
                    "--resume",
                    session_id,
                    "-p",
                    "what did I say?",
                    "--provider",
                    "openai",
                    "--model",
                    "mock-model",
                    "--cwd",
                    str(work_dir),
                ],
                env=env,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert t2.returncode == 0, f"[{label} turn 2] stderr: {t2.stderr}\nstdout: {t2.stdout}"
            assert srv.requests, f"[{label}] turn 2 sent no HTTP request to mock server"
            turn2_body = json.dumps(srv.requests[0])
            assert "remember alpha" in turn2_body, f"[{label}] turn 2 request missing 'remember alpha': {turn2_body}"
    finally:
        srv.stop()
