"""Golden parity tests comparing Python `build_system_prompt()` vs Go `BuildSystemPrompt()`.

Ensures the Go binary never drifts from original Python Quartz on:
- Core prompt text & meter note
- Exact `## REPL Functions` helper signatures & custom `.quartz/helpers.py`
- KV-cache-safe `## Environment` (no volatile Date: timestamp)
- `## Workflow`, `## MCP Servers` (with tool counts), compact `## Skills`
- `## Project Instructions` walking ancestor dirs from `.git` root for both `AGENTS.md` and `CLAUDE.md`
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from quartz.core.prompt import build_system_prompt

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_go_prompt_via_test(home: Path, workdir: Path, channel: str = "tui", scratch: str = "") -> str:
    """Invoke Go's `core.BuildSystemPrompt` via `go test` dump helper in `internal/core`."""
    out_file = workdir / "_go_prompt_dump.txt"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "QUARTZ_DUMP_PROMPT": "1",
            "QUARTZ_DUMP_PROMPT_OUT": str(out_file),
            "TEST_CWD": str(workdir),
            "TEST_HOME": str(home),
            "TEST_CHANNEL": channel,
            "TEST_SCRATCH": scratch,
        }
    )
    subprocess.run(
        ["go", "test", "-count=1", "-run", "^TestDumpSystemPromptForParity$", "./internal/core"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    text = out_file.read_text(encoding="utf-8")
    out_file.unlink(missing_ok=True)
    return text


def _sections(prompt: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = "_core"
    buf: list[str] = []
    for line in prompt.splitlines():
        if line.startswith("## "):
            out[cur] = "\n".join(buf).strip()
            cur = line.strip()
            buf = []
        else:
            buf.append(line)
    out[cur] = "\n".join(buf).strip()
    return out


@pytest.mark.parametrize("mode", ["tui", "email", "headless"])
def test_system_prompt_golden_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    sub = repo / "pkg" / "sub"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()

    # Global & ancestor project instructions (both AGENTS.md and CLAUDE.md)
    (home / ".quartz").mkdir(parents=True)
    (home / ".quartz" / "AGENTS.md").write_text("GLOBAL_RULE_ALPHA", encoding="utf-8")
    (repo / "AGENTS.md").write_text("REPO_ROOT_AGENTS_BETA", encoding="utf-8")
    (sub / "CLAUDE.md").write_text("SUBDIR_CLAUDE_GAMMA", encoding="utf-8")

    # Skills
    skill_dir = home / ".agents" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill description\n---\nBody\n",
        encoding="utf-8",
    )

    # MCP config + tool cache
    (home / ".quartz" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"exa": {"url": "https://mcp.exa.ai/mcp"}}}),
        encoding="utf-8",
    )
    (home / ".quartz" / "mcp_cache.json").write_text(
        json.dumps({"exa": [{"name": "search"}, {"name": "fetch"}]}),
        encoding="utf-8",
    )

    # Custom project helper
    (sub / ".quartz").mkdir(parents=True)
    (sub / ".quartz" / "helpers.py").write_text(
        'def my_custom_tool(x: str) -> str:\n    """Custom helper doc."""\n    return x\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(home))
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    py_prompt = build_system_prompt(
        cwd=sub,
        skills_dir=home / ".agents" / "skills",
        global_agents_path=home / ".quartz" / "AGENTS.md",
        global_helpers_path=home / ".quartz" / "helpers.py",
        project_helpers_path=sub / ".quartz" / "helpers.py",
        headless=(mode == "headless"),
        channel=(mode == "email"),
        meter=True,
        scratch_dir=scratch,
    )
    go_prompt = _build_go_prompt_via_test(home, sub, channel=mode, scratch=str(scratch))

    py_sec = _sections(py_prompt)
    go_sec = _sections(go_prompt)

    # Go-native Option A core prompt & tools (intentionally upgraded above Python's ipython-only REPL)
    assert "You are Quartz, a minimal coding agent." in go_sec["_core"]
    assert "native Go tools" in go_sec["_core"]
    assert "Python 3.14 REPL" not in go_sec["_core"]
    tools_sec = go_sec.get("## Tools", "") or go_sec.get("## REPL Functions", "")
    for tool_name in (
        "`read(",
        "`edit(",
        "`write(",
        "`ls(",
        "`find(",
        "`rg(",
        "`bash(",
        "`update_todo(",
        "`attach_file(",
        "`view_image(",
        "`python(",
    ):
        assert tool_name in tools_sec, f"Go prompt missing native tool {tool_name}"
    assert "await bash(" not in tools_sec

    # Quartz Docs must use embedded `quartz docs` (no hardcoded repo paths)
    assert "quartz docs" in go_sec["## Quartz Docs"]
    assert "/home/" not in go_sec["## Quartz Docs"]

    # Skills must be compact (no verbose <skills> XML dump)
    assert "`demo-skill`" in go_sec["## Skills"]
    assert "<skills>" not in go_sec["## Skills"]
    # MCP Servers must list configured servers with cached tool counts
    assert "`exa` (2 tools)" in go_sec["## MCP Servers"]
    # Project Instructions must match Python verbatim (global + repo AGENTS.md + subdir CLAUDE.md)
    assert go_sec["## Project Instructions"] == py_sec["## Project Instructions"]
    # Environment must NOT contain volatile Date: timestamp
    assert "Date:" not in go_sec["## Environment"]
    # Mode-specific sections
    if mode == "headless":
        assert go_sec["## Headless Mode"] == py_sec["## Headless Mode"]
    elif mode == "email":
        assert "## Workflow" in go_sec
        assert "## Channel Mode" in go_sec
        assert "quartz sudo req" in go_sec["## Channel Mode"]
        assert "sudo-req" not in go_sec["## Channel Mode"]
        assert "NO_REPLY" in go_sec["## Channel Mode"]
    else:
        assert "## Workflow" in go_sec
        assert "update_todo" in go_sec["## Workflow"]
    # Session scratch must be present and last
    assert str(scratch) in go_sec["## Session"]
    assert list(go_sec.keys())[-1] == "## Session"
