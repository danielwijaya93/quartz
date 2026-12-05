"""Tests for /api/jobs subagent metadata and POST /api/jobs/{pid}/steer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from quartz.core.loop import TurnUsage
from quartz.core.runtime import AgentRuntime
from quartz.core.session import Session
from quartz.web.app import create_app
from quartz.web.session import SessionManager


class _FakeSteerableKernel:
    def __init__(self) -> None:
        self.dirty = False
        self.closed = False
        self.steered: list[tuple[int, str]] = []
        self._jobs: list[dict[str, Any]] = [
            {
                "pid": 101,
                "command": 'quartz -p "build feature" --cwd .',
                "elapsed_s": 12.0,
                "kind": "subagent",
                "steerable": True,
                "steerCount": 0,
                "lastSteer": None,
            },
            {
                "pid": 202,
                "command": "pytest -q",
                "elapsed_s": 5.0,
                "kind": "bash",
                "steerable": False,
                "steerCount": 0,
                "lastSteer": None,
            },
        ]

    def running_bash_jobs(self) -> list[dict[str, Any]]:
        return list(self._jobs)

    def running_bash_count(self) -> int:
        return len(self._jobs)

    async def asteer_bash(self, pid: int, text: str) -> dict[str, Any]:
        for job in self._jobs:
            if job["pid"] == pid:
                if not job["steerable"]:
                    raise ValueError(f"Job {pid} does not support mid-run steering")
                self.steered.append((pid, text))
                job["steerCount"] += 1
                job["lastSteer"] = text
                return {
                    "pid": pid,
                    "queued": True,
                    "text": text,
                    "steerCount": job["steerCount"],
                }
        raise KeyError(f"Job {pid} is not running")

    def interrupt(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def test_web_jobs_list_and_steer_route(tmp_path: Path) -> None:
    fake_kernel = _FakeSteerableKernel()

    def build(_session_id: str | None, cwd: Path | None = None) -> tuple[AgentRuntime, bool]:
        root = cwd or tmp_path
        session = Session.create(root, sessions_dir=tmp_path / "sessions")
        messages: list[dict[str, Any]] = [{"role": "user", "content": "Work"}]
        session.save_messages(messages)
        rt = AgentRuntime(
            cwd=root,
            kernel=fake_kernel,  # type: ignore[arg-type]
            client=object(),  # type: ignore[arg-type]
            provider_name="stub",
            model="stub",
            effort="medium",
            system_prompt="stub",
            active_session=session,
            messages=messages,
            usage_stats=TurnUsage(),
            max_context_tokens=128_000,
            compact_reserve_tokens=16_384,
            keep_recent_tokens=32_000,
            transport="web",
        )
        return rt, False

    app = create_app(build=build, cwd=tmp_path, auth_token=None)
    manager: SessionManager = app.state.manager
    ws = manager.create_session(tmp_path)
    sid = ws.runtime.active_session.id
    client = TestClient(app)

    resp = client.get(f"/api/jobs?sessionId={sid}")
    assert resp.status_code == 200
    jobs = resp.json()["jobs"]
    assert len(jobs) == 2
    assert jobs[0]["kind"] == "subagent"
    assert jobs[0]["steerable"] is True
    assert jobs[1]["kind"] == "bash"
    assert jobs[1]["steerable"] is False

    # Happy path: steer running subagent
    steer_resp = client.post(
        f"/api/jobs/101/steer?sessionId={sid}",
        json={"text": "Skip docs for now"},
    )
    assert steer_resp.status_code == 200
    assert steer_resp.json() == {
        "pid": 101,
        "queued": True,
        "text": "Skip docs for now",
        "steerCount": 1,
    }
    assert fake_kernel.steered == [(101, "Skip docs for now")]

    # Empty message -> 400
    empty_resp = client.post(
        f"/api/jobs/101/steer?sessionId={sid}",
        json={"text": "   "},
    )
    assert empty_resp.status_code == 400

    # Non-steerable shell job -> 400
    non_steer = client.post(
        f"/api/jobs/202/steer?sessionId={sid}",
        json={"text": "hello"},
    )
    assert non_steer.status_code == 400

    # Unknown pid -> 404
    missing = client.post(
        f"/api/jobs/999/steer?sessionId={sid}",
        json={"text": "hello"},
    )
    assert missing.status_code == 404
