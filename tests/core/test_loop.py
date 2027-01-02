"""Agent loop: streaming turns, tool dispatch, retries, abort/steering, token accounting.

Merged from `test_agent.py`, `test_async_loop.py`, `test_loop_reliability.py`, `test_p0_reliability.py`.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeStream, RecordingObserver

from quartz.core.background import format_bash_events
from quartz.core.commands import cmd_compact
from quartz.core.compact import (
    CompactionReason,
    _find_safe_split_index,
    _serialize_for_summary,
    clear_old_tool_results,
    compact_messages,
    format_python_state_notice,
)
from quartz.core.loop import TurnAborted, TurnUsage, agent_loop
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import AgentRuntime
from quartz.core.runtime import AgentRuntime as _CLIRuntime
from quartz.core.session import Session
from quartz.core.turn import TurnStatus, TurnView, run_interactive_turn
from quartz.errors import ContextOverflowError, ProviderError
from quartz.kernel.base import CellResult
from quartz.kernel.client import KernelClient
from quartz.providers.base import (
    CompletionResult,
    TextDelta,
    ThinkingDelta,
    ToolCallDelta,
    Usage,
    UsageEvent,
)
from quartz.providers.registry import resolve_provider_credentials

# --- from test_agent.py ---


async def test_kernel_trailing_expr_and_stateless_isolation(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("x = 21 * 2\ndef double(n): return n * 2\ndouble(x)")
        assert r1.ok
        assert r1.result == "84"

        r2 = await kernel.exec_cell("'x' in globals()")
        assert r2.ok
        assert r2.result == "False"
    finally:
        kernel.close()


async def test_kernel_top_level_await(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell("import asyncio\nawait asyncio.sleep(0.01)\n'done_async'")
        assert r.ok
        assert r.result == "'done_async'"
    finally:
        kernel.close()


async def test_kernel_bash_await_and_chdir(tmp_path: Path) -> None:
    sub = tmp_path / "subdir"
    sub.mkdir()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell(
            f"import os\nos.chdir({str(sub)!r})\nres = bash('pwd')\n(res.exit_code, res.output.strip())"
        )
        assert r1.ok
        assert f"(0, {str(sub)!r})" == r1.result
    finally:
        kernel.close()


async def test_kernel_bash_background_event(tmp_path: Path) -> None:
    import asyncio

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell("bg = spawn('sleep 0.15 && echo bg_ok')")
        assert r.ok
        # Wait for the background command to finish after the cell ended
        events = []
        for _ in range(30):
            events = kernel.drain_events()
            if events:
                break
            await asyncio.sleep(0.05)

        assert len(events) == 1
        assert events[0]["event"] == "bash_done"
        assert events[0]["exit_code"] == 0
        notice = format_bash_events(events)
        assert notice is not None
        assert "[bash-done" in notice
        assert "bg_ok" in notice
    finally:
        kernel.close()


async def test_kernel_wait_for_events_and_running_count(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell("bg = spawn('sleep 0.25 && echo wake_test')")
        assert r.ok
        assert kernel.running_bash_count() == 1
        events = kernel.wait_for_events(timeout=3.0)
        assert len(events) == 1
        assert events[0]["event"] == "bash_done"
        assert "wake_test" in events[0]["tail"]
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


async def test_kernel_bash_timeout(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r = await kernel.exec_cell("res = bash('sleep 10', timeout=0.2)\nres.timed_out")
        assert r.ok
        assert r.result == "True"
    finally:
        kernel.close()


def test_prompt_discovery(tmp_path: Path) -> None:
    global_agents = tmp_path / "global_AGENTS.md"
    global_agents.write_text("Global rule: be concise.", encoding="utf-8")

    (tmp_path / "AGENTS.md").write_text("Always use pytest.", encoding="utf-8")
    # Project-local .agents/skills should NOT be scanned; only explicit/global ~/.agents/skills
    ignored_skill_dir = tmp_path / ".agents" / "skills" / "ignored-skill"
    ignored_skill_dir.mkdir(parents=True)
    (ignored_skill_dir / "SKILL.md").write_text(
        "---\nname: ignored-skill\ndescription: Should not be loaded\n---\n",
        encoding="utf-8",
    )

    skills_root = tmp_path / "global_skills"
    skill_dir = skills_root / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: A demo skill for testing\n---\n\nDetails here.\n",
        encoding="utf-8",
    )

    prompt = build_system_prompt(tmp_path, skills_dir=skills_root, global_agents_path=global_agents)
    assert "one tool: ipython" in prompt
    assert "update_todo(todos)" in prompt
    assert "## Workflow" in prompt
    assert "## Environment" not in prompt
    assert prompt.index("## Workflow") < prompt.index("## Session")
    assert "Global rule: be concise." in prompt
    assert "Always use pytest." in prompt
    assert prompt.index("Global rule: be concise.") < prompt.index("Always use pytest.")
    assert "1 installed" in prompt
    assert "find_skills(query)" in prompt
    assert "`demo-skill`" in prompt
    assert "A demo skill for testing" not in prompt
    assert "ignored-skill" not in prompt
    assert "Details here." not in prompt


def test_compaction_safe_split_and_python_state() -> None:
    messages = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "r1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "2"}]},
        {"role": "tool", "tool_call_id": "2", "content": "r2"},
    ]
    # A small keep budget cuts inside the last tool loop; the split walks back to
    # the assistant owning the tool call so the pair is never orphaned.
    split = _find_safe_split_index(messages, 3)
    assert split == 5
    assert messages[split]["role"] == "assistant"
    assert messages[split]["tool_calls"][0]["id"] == "2"
    assert messages[split + 1]["role"] == "tool"

    # A budget larger than the whole conversation leaves everything intact.
    assert _find_safe_split_index(messages, 10_000) == 0

    notice = format_python_state_notice()
    assert "[python-state]" in notice
    assert "stateless" in notice.lower()

    notice_with_helpers = format_python_state_notice(helper_names=["read_json", "sh"])
    assert "[python-state]" in notice_with_helpers
    assert "Loaded REPL helpers are available in every cell: read_json(), sh()." in notice_with_helpers


def test_turn_usage_telemetry() -> None:
    from quartz.providers.base import Usage

    stats = TurnUsage()
    stats.update(Usage(input_tokens=1000, output_tokens=200, cached_tokens=750))
    assert stats.prompt_tokens == 1000
    assert stats.cached_tokens == 750
    assert stats.cache_hit_rate == 0.75
    assert round(stats.context_pct(10_000), 1) == 10.0

    # Provider without cached_tokens: pt>0 carries a new last-turn pair,
    # so the cached count resets to 0 (0/500 = 0.0) while totals accumulate.
    stats.update(Usage(input_tokens=500, output_tokens=50))
    assert stats.total_prompt_tokens == 1500
    assert stats.total_cached_tokens == 750
    assert stats.cache_hit_rate == 0.0


def test_turn_usage_empty_update_preserves_last_turn_pair() -> None:
    from quartz.providers.base import Usage

    stats = TurnUsage()
    stats.update(Usage(input_tokens=1000, output_tokens=200, cached_tokens=750))
    # An empty / partial event must not clobber the last-turn CH pair.
    stats.update(Usage())
    assert stats.prompt_tokens == 1000
    assert stats.cached_tokens == 750
    assert stats.cache_hit_rate == 0.75
    # Totals are unchanged by an empty event.
    assert stats.total_prompt_tokens == 1000
    assert stats.total_cached_tokens == 750

    stats.update(None)
    assert stats.cache_hit_rate == 0.75


def test_turn_usage_cache_hit_rate_clamped() -> None:
    from quartz.providers.base import Usage

    # Providers may report cached > prompt (field-semantics differences).
    stats = TurnUsage()
    stats.update(Usage(input_tokens=100, output_tokens=10, cached_tokens=150))
    assert stats.cache_hit_rate == 1.0
    assert not stats.is_overflowing(1000)
    assert stats.is_overflowing(50)
    assert stats.context_pct(50) == 200.0  # raw, unclamped


async def test_agent_loop_abort_event(tmp_path: Path) -> None:
    import asyncio

    import pytest

    from quartz.core.loop import TurnAborted, agent_loop

    abort_event = asyncio.Event()
    abort_event.set()

    class _DummyClient:
        async def complete(self, **kwargs: object) -> object:
            raise AssertionError("Should not call API when already aborted")

    dummy_client = _DummyClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        messages = [{"role": "user", "content": "hi"}]
        with pytest.raises(TurnAborted):
            await agent_loop(
                dummy_client,  # type: ignore[arg-type]
                "m",
                "sys",
                messages,
                kernel,
                stream=False,
                abort_event=abort_event,
                steering_queue=asyncio.Queue(),
            )
    finally:
        kernel.close()


async def test_agent_loop_steering_queue(tmp_path: Path) -> None:
    import asyncio

    from quartz.core.loop import agent_loop

    steering_q: asyncio.Queue[str] = asyncio.Queue()
    observer = RecordingObserver()
    calls = [0]

    from quartz.providers.base import CompletionResult, Usage

    class _DummyClient:
        async def complete(self, **kwargs: object) -> CompletionResult:
            del kwargs
            calls[0] += 1
            if calls[0] == 1:
                # Queue a steering message mid-turn before returning first answer
                steering_q.put_nowait("Actually check bar too")
                text = "First step done"
            else:
                text = "Checked bar as well"
            return CompletionResult(
                text=text,
                tool_calls=[],
                usage=Usage(input_tokens=10, output_tokens=5),
            )

    dummy_client = _DummyClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        messages = [{"role": "user", "content": "check foo"}]
        answer, updated, _ = await agent_loop(
            dummy_client,  # type: ignore[arg-type]
            "m",
            "sys",
            messages,
            kernel,
            stream=False,
            steering_queue=steering_q,
            observer=observer,
        )
        assert answer == "Checked bar as well"
        assert calls[0] == 2
        assert observer.steering == ["Actually check bar too"]
        assert any(m.get("role") == "user" and m.get("content") == "Actually check bar too" for m in updated)
    finally:
        kernel.close()


async def test_kernel_close_cleans_up_child_processes(tmp_path: Path) -> None:
    import asyncio
    import os

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    res = await kernel.exec_cell("h = spawn('sleep 60'); h.pid")
    assert res.ok and res.result
    child_pid = int(res.result)
    kernel.close()

    # Give OS a moment to reap the terminated child
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"Child process {child_pid} survived kernel.close()")


def test_multiline_skill_frontmatter_discovery(tmp_path: Path) -> None:
    from quartz.core.prompt import discover_skills

    skills_dir = tmp_path / "skills"
    sdir = skills_dir / "demo-skill"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: >\n  First line of description\n  and second line.\n---\n\nBody\n",
        encoding="utf-8",
    )
    found = discover_skills(skills_dir=skills_dir)
    assert len(found) == 1
    assert found[0][0] == "demo-skill"
    assert found[0][1] == "First line of description and second line."


def test_find_skills_helper(tmp_path: Path) -> None:
    from quartz.kernel.helpers import find_skills

    skills_dir = tmp_path / "skills"
    for name, desc in [
        ("pdf-reader", "Extract text and tables from PDF files"),
        ("xlsx-editor", "Create and edit Excel spreadsheets"),
        ("docx-writer", "Generate Word documents"),
    ]:
        sdir = skills_dir / name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n", encoding="utf-8")

    hits = find_skills("excel", skills_dir=skills_dir)
    assert len(hits) == 1
    assert hits[0]["name"] == "xlsx-editor"
    assert hits[0]["path"].endswith("xlsx-editor/SKILL.md")

    assert len(find_skills("", skills_dir=skills_dir)) == 3  # default limit must not truncate
    limited = find_skills("", skills_dir=skills_dir, limit=2)
    assert len(limited) == 2


def test_discover_skills_includes_project_local_and_overrides_global(tmp_path: Path) -> None:
    from quartz.kernel.helpers import discover_skills, find_skills

    global_dir = tmp_path / "global_skills"
    (global_dir / "shared-skill").mkdir(parents=True)
    (global_dir / "shared-skill" / "SKILL.md").write_text(
        "---\nname: shared-skill\ndescription: Global version\n---\n",
        encoding="utf-8",
    )
    (global_dir / "global-only").mkdir(parents=True)
    (global_dir / "global-only" / "SKILL.md").write_text(
        "---\nname: global-only\ndescription: Only global\n---\n",
        encoding="utf-8",
    )

    project_dir = tmp_path / "repo"
    local_skills = project_dir / ".agents" / "skills"
    (local_skills / "shared-skill").mkdir(parents=True)
    (local_skills / "shared-skill" / "SKILL.md").write_text(
        "---\nname: shared-skill\ndescription: Local override\n---\n",
        encoding="utf-8",
    )
    (local_skills / "repo-only").mkdir(parents=True)
    (local_skills / "repo-only" / "SKILL.md").write_text(
        "---\nname: repo-only\ndescription: Only in this repo\n---\n",
        encoding="utf-8",
    )

    found = {name: (desc, path) for name, desc, path in discover_skills(skills_dir=global_dir, cwd=project_dir)}
    assert set(found) == {"shared-skill", "global-only", "repo-only"}
    assert found["shared-skill"][0] == "Local override"
    assert found["repo-only"][1] == local_skills / "repo-only" / "SKILL.md"

    hits = find_skills("repo", skills_dir=global_dir, cwd=project_dir)
    assert [h["name"] for h in hits] == ["repo-only"]


def test_skill_slash_commands_and_prompt_expansion(tmp_path: Path) -> None:
    from quartz.kernel.helpers import (
        expand_skill_prompt,
        resolve_skill_command,
        skill_slash_commands,
        strip_skill_injection,
    )

    skills_dir = tmp_path / "skills"
    (skills_dir / "demo-skill").mkdir(parents=True)
    skill_md = skills_dir / "demo-skill" / "SKILL.md"
    skill_md.write_text(
        "---\nname: demo-skill\ndescription: Run demo workflow\n---\n\nStep 1: Do the thing.\n",
        encoding="utf-8",
    )
    (skills_dir / "bad-name").mkdir(parents=True)
    (skills_dir / "bad-name" / "SKILL.md").write_text(
        "---\nname: has space\ndescription: Invalid slash token\n---\n",
        encoding="utf-8",
    )

    cmds = skill_slash_commands(skills_dir=skills_dir)
    assert cmds == {"/demo-skill": "[skill] Run demo workflow"}

    resolved = resolve_skill_command("/DEMO-SKILL fix the bug", skills_dir=skills_dir)
    assert resolved is not None
    assert resolved[0] == "demo-skill"
    assert resolved[2] == skill_md
    assert resolved[3] == "fix the bug"
    assert resolve_skill_command("not a slash command", skills_dir=skills_dir) is None
    assert resolve_skill_command("/unknown-skill", skills_dir=skills_dir) is None

    expanded, matched = expand_skill_prompt("/demo-skill fix the bug", skills_dir=skills_dir)
    assert matched == "demo-skill"
    assert expanded.startswith('/demo-skill fix the bug\n\n<skill name="demo-skill"')
    assert str(skill_md) in expanded
    assert "Step 1: Do the thing." in expanded
    assert strip_skill_injection(expanded) == "/demo-skill fix the bug"

    plain, plain_matched = expand_skill_prompt("hello world", skills_dir=skills_dir)
    assert plain == "hello world"
    assert plain_matched is None


async def test_compact_messages_summarizes_and_keeps_kernel(tmp_path: Path) -> None:
    from quartz.core.compact import CompactionReason, compact_messages
    from quartz.providers.base import CompletionResult, Usage

    class _DummyClient:
        async def complete(self, **kwargs: object) -> CompletionResult:
            del kwargs
            return CompletionResult(text="Summary of earlier work.", tool_calls=[], usage=Usage())

    dummy_client = _DummyClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        await kernel.exec_cell("answer = 42")
        msgs = [
            {"role": "user", "content": "msg 1"},
            {"role": "assistant", "content": "reply 1"},
            {"role": "user", "content": "msg 2"},
            {"role": "assistant", "content": "reply 2"},
            {"role": "user", "content": "msg 3"},
        ]
        result = await compact_messages(
            dummy_client,
            "m",
            msgs,
            kernel,
            keep_recent_tokens=16,  # type: ignore[arg-type]
        )
        assert result.summarized == 2
        assert result.kept == 3
        assert result.reason is CompactionReason.SUMMARIZED
        assert "[compaction-summary]" in result.messages[0]["content"]
        assert "Summary of earlier work." in result.messages[0]["content"]
        assert "[python-state]" in result.messages[0]["content"]
    finally:
        kernel.close()


async def test_bash_handle_pruned_and_output_preserved(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "h = spawn('echo hello_world')\nr = await h\n(r.output.strip(), h.output().strip(), h.tail(1).strip())"
        )
        assert res.ok
        assert res.result == "('hello_world', 'hello_world', 'hello_world')"
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


def test_kernel_wait_for_events_returns_fast_on_close(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    kernel.close()
    t0 = time.monotonic()
    events = kernel.wait_for_events(timeout=30.0)
    elapsed = time.monotonic() - t0
    assert events == []
    assert elapsed < 2.0


async def test_kernel_spill_large_output(tmp_path: Path) -> None:
    import re

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    spill_file: Path | None = None
    try:
        res = await kernel.exec_cell("print('A' * 140_000, end='')")
        assert res.ok
        assert "chars truncated" in res.stdout
        m = re.search(r"saved to ([^;]+); use read\(\)/rg\(\) to inspect", res.stdout)
        assert m is not None
        spill_file = Path(m.group(1))
        assert spill_file.is_file()
        assert len(spill_file.read_text(encoding="utf-8")) == 140_000
    finally:
        if spill_file is not None and spill_file.exists():
            spill_file.unlink()
        kernel.close()


def test_mcp_proxy_delegates_to_call_tool() -> None:
    import asyncio

    from quartz.mcp.client import MCPManager

    mgr = MCPManager()
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    async def fake_call_tool(server: str, tool: str, arguments: dict[str, object] | None = None) -> str:
        calls.append((server, tool, arguments))
        return "ok"

    mgr.call_tool = fake_call_tool  # type: ignore[method-assign]

    async def _run() -> None:
        r1 = await mgr.github.search_issues(q="bug", limit=5)
        r2 = await mgr["my-server"]["my-tool"](x=1)
        assert r1 == "ok"
        assert r2 == "ok"

    asyncio.run(_run())
    assert calls == [
        ("github", "search_issues", {"q": "bug", "limit": 5}),
        ("my-server", "my-tool", {"x": 1}),
    ]


async def test_kernel_interrupt_sync_loop(tmp_path: Path) -> None:
    import asyncio

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        task = asyncio.create_task(kernel.exec_cell("while True: pass", timeout=10.0))
        await asyncio.sleep(0.2)
        kernel.interrupt()
        res = await asyncio.wait_for(task, timeout=3.0)
        assert not res.ok
        assert "KeyboardInterrupt" in res.stderr

        # Kernel remains alive and responsive after interrupting a sync loop
        r2 = await kernel.exec_cell("1 + 1")
        assert r2.ok
        assert r2.result == "2"
    finally:
        kernel.close()


async def test_kernel_edit_returns_unified_diff(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(f"edit({str(target)!r}, [(\"return 'hi'\", \"return 'hello'\")])")
        assert res.ok
        assert res.result is not None
        assert "Updated" in res.result
        assert "-    return 'hi'" in res.result
        assert "+    return 'hello'" in res.result
    finally:
        kernel.close()


async def test_agent_loop_abort_during_parallel_ipython(tmp_path: Path) -> None:
    import asyncio

    from quartz.core.loop import TurnAborted, agent_loop
    from quartz.providers.base import CompletionResult, ToolCall, Usage

    class _ParallelAbortClient:
        async def complete(self, **kwargs):
            del kwargs
            return CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(id="tc_1", name="ipython", arguments='{"code": "import asyncio; await asyncio.sleep(5)"}'),
                    ToolCall(id="tc_2", name="ipython", arguments='{"code": "import asyncio; await asyncio.sleep(5)"}'),
                ],
                usage=Usage(),
            )

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    abort_event = asyncio.Event()
    messages: list[dict] = [{"role": "user", "content": "run two"}]
    try:
        timer = asyncio.get_running_loop().call_later(0.25, lambda: (abort_event.set(), kernel.interrupt()))
        try:
            with pytest.raises(TurnAborted):
                await agent_loop(
                    _ParallelAbortClient(),  # type: ignore[arg-type]
                    "test-model",
                    "sys",
                    messages,
                    kernel,
                    stream=False,
                    abort_event=abort_event,
                )
        finally:
            timer.cancel()

        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["tc_1", "tc_2"]
        assert all("KeyboardInterrupt" in m["content"] or m["content"] == "[aborted by user]" for m in tool_msgs)
    finally:
        kernel.close()


async def test_agent_loop_records_explicit_abort_reason_on_tool_message(tmp_path: Path) -> None:
    import asyncio

    from quartz.core.loop import AbortSignal, TurnAborted, agent_loop
    from quartz.providers.base import CompletionResult, ToolCall

    class _SlowToolClient:
        async def complete(self, **kwargs):
            return CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(id="tc_shutdown", name="ipython", arguments='{"code": "import time; time.sleep(5)"}')
                ],
                usage=None,
            )

    class _SlowKernel:
        def __init__(self) -> None:
            self.interrupted = False

        async def exec_cell(self, code: str, timeout: float | None = None):
            del timeout
            del code
            await asyncio.sleep(5)
            raise AssertionError("should be cancelled")

        def drain_events(self) -> list[dict]:
            return []

        def interrupt(self) -> None:
            self.interrupted = True

    signal = AbortSignal()
    kernel = _SlowKernel()
    messages: list[dict] = [{"role": "user", "content": "run"}]

    async def _run() -> None:
        await agent_loop(
            _SlowToolClient(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            kernel,  # type: ignore[arg-type]
            stream=False,
            abort_event=signal,
        )

    task = asyncio.create_task(_run())
    await asyncio.sleep(0.05)
    signal.trigger("server shutdown")
    task.cancel()
    with pytest.raises(TurnAborted):
        await task

    assert kernel.interrupted is True
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"] == "[aborted: server shutdown]"


async def test_agent_loop_streaming_steering_preemption(tmp_path: Path) -> None:
    import asyncio

    from quartz.core.loop import agent_loop
    from quartz.providers.base import TextDelta

    steering_q: asyncio.Queue[str] = asyncio.Queue()
    observer = RecordingObserver()
    calls = [0]
    chunks_yielded = [0]

    class _DummyStream:
        def __init__(self, gen) -> None:
            self._gen = gen

        def __aiter__(self):
            return self._gen

        async def aclose(self) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

    class _DummyClient:
        async def stream(self, **kwargs: object) -> _DummyStream:
            del kwargs
            calls[0] += 1
            if calls[0] == 1:

                async def _gen():
                    for i in range(10):
                        chunks_yielded[0] += 1
                        if i == 1:
                            steering_q.put_nowait("Stop and do Y instead")
                        await asyncio.sleep(0)
                        yield TextDelta(text=f"Chunk {i} ")

                return _DummyStream(_gen())
            else:

                async def _gen2():
                    yield TextDelta(text="Handled Y instead")

                return _DummyStream(_gen2())

    dummy_client = _DummyClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        messages = [{"role": "user", "content": "do X"}]
        answer, updated, _ = await agent_loop(
            dummy_client,  # type: ignore[arg-type]
            "m",
            "sys",
            messages,
            kernel,
            stream=True,
            steering_queue=steering_q,
            observer=observer,
        )
        assert answer == "Handled Y instead"
        assert calls[0] == 2
        assert observer.steering == ["Stop and do Y instead"]
        assert chunks_yielded[0] < 10
        assert any(m.get("role") == "user" and m.get("content") == "Stop and do Y instead" for m in updated)
    finally:
        kernel.close()


async def test_kernel_fd1_write_does_not_corrupt_protocol(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell('import os; os.write(1, b"NO_NEWLINE")')
        assert r1.ok
        r2 = await kernel.exec_cell("1 + 2")
        assert r2.ok
        assert r2.result == "3"
        assert not kernel.has_pending_events()
    finally:
        kernel.close()


async def test_bash_handle_api_zero_threads_and_dropped_lines(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        code = (
            "import threading\n"
            "before = threading.active_count()\n"
            "h = spawn('for i in $(seq 1 20500); do echo line$i; done')\n"
            "same_threads = threading.active_count() == before\n"
            "r = await h\n"
            "(same_threads, r.exit_code, h.dropped_lines, r.output.count('\\n'), r.output.splitlines()[-1], h.poll() is r)\n"
        )
        res = await kernel.exec_cell(code)
        assert res.ok, res.stderr
        assert res.result == "(True, 0, 0, 20500, 'line20500', True)"

        res = await kernel.exec_cell(
            "h2 = spawn('printf partial; sleep 5'); await asyncio.sleep(0.5); h2.kill(); r2 = await h2; (r2.output, h2.running)"
        )
        assert res.ok, res.stderr
        assert res.result == "('partial', False)"
    finally:
        kernel.close()


# --- from test_async_loop.py ---


class _FakeAsyncProvider:
    def __init__(
        self,
        streams: list[FakeStream] | None = None,
        completions: list[CompletionResult] | None = None,
    ) -> None:
        self._streams = list(streams or [])
        self._completions = list(completions or [])
        self.stream_calls: list[list[dict[str, Any]]] = []
        self.complete_calls: list[list[dict[str, Any]]] = []

    async def stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> FakeStream:
        del model, tools, effort
        self.stream_calls.append([dict(m) for m in messages])
        return self._streams.pop(0)

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        effort: str | None = None,
    ) -> CompletionResult:
        del model, tools, effort
        self.complete_calls.append([dict(m) for m in messages])
        if self._completions:
            return self._completions.pop(0)
        return CompletionResult(text="Summary of earlier conversation.", tool_calls=[], usage=Usage())


class _FakeKernel:
    dirty = False

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.timeouts: list[float | None] = []
        self.interrupted = 0
        self.vars = {"x": "int"}

    async def exec_cell(self, code: str, timeout: float | None = 300.0) -> CellResult:
        self.timeouts.append(timeout)
        self.executed.append(code)
        return CellResult(ok=True, stdout="42\n", stderr="", result=None)

    async def wait_event(self, timeout: float | None = None) -> bool:
        del timeout
        return False

    def interrupt(self) -> None:
        self.interrupted += 1

    def drain_events(self) -> list[dict[str, Any]]:
        return []

    def has_pending_events(self) -> bool:
        return False

    def consume_restart_notice(self) -> str | None:
        return None

    def list_vars(self, timeout: float = 5.0) -> dict[str, str]:
        del timeout
        return dict(self.vars)

    def list_helpers(self, timeout: float = 5.0) -> dict[str, Any]:
        del timeout
        return {"helpers": [{"name": "sh", "source": "global"}]}


async def test_agent_loop_streaming_and_tool_calls() -> None:
    stream1 = FakeStream(
        [
            ThinkingDelta("Planning"),
            ToolCallDelta(index=0, id="tc_1", name="ipython", arguments_delta=json.dumps({"code": "print(42)"})),
            UsageEvent(Usage(input_tokens=100, output_tokens=20, cached_tokens=50)),
        ]
    )
    stream2 = FakeStream(
        [
            TextDelta("Done: "),
            TextDelta("42"),
            UsageEvent(Usage(input_tokens=150, output_tokens=10, cached_tokens=100)),
        ]
    )
    provider = _FakeAsyncProvider(streams=[stream1, stream2])
    kernel = _FakeKernel()
    obs = RecordingObserver()
    usage_stats = TurnUsage()
    messages: list[dict[str, Any]] = [{"role": "user", "content": "compute"}]

    answer, updated, tokens = await agent_loop(
        provider,  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        kernel,  # type: ignore[arg-type]
        observer=obs,
        usage_stats=usage_stats,
    )

    assert answer == "Done: 42"
    assert tokens == 150
    assert kernel.executed == ["print(42)"]
    assert obs.thinking_deltas == ["Planning"]
    assert obs.text_deltas == ["Done: ", "42"]
    assert obs.tool_calls == [("tc_1", "print(42)")]
    assert len(obs.tool_results) == 1
    assert usage_stats.prompt_tokens == 150
    assert updated[-1] == {"role": "assistant", "content": "Done: 42"}


async def test_compact_messages_and_loop_compaction() -> None:
    provider = _FakeAsyncProvider(completions=[CompletionResult(text="Concise summary.", tool_calls=[], usage=Usage())])
    kernel = _FakeKernel()
    msgs = [
        {"role": "user", "content": "a " * 3000},
        {"role": "assistant", "content": "b " * 3000},
        {"role": "user", "content": "c " * 3000},
        {"role": "assistant", "content": "d " * 3000},
        {"role": "user", "content": "latest question"},
    ]

    res = await compact_messages(
        provider,  # type: ignore[arg-type]
        "test-model",
        msgs,
        kernel,
        budget_tokens=100,
        keep_recent_tokens=50,
    )
    assert res.reason is CompactionReason.SUMMARIZED
    assert "Concise summary." in res.messages[0]["content"]
    assert "[python-state]" in res.messages[0]["content"]
    assert "sh()" in res.messages[0]["content"]

    stream = FakeStream([TextDelta("All good")])
    provider2 = _FakeAsyncProvider(
        streams=[stream],
        completions=[CompletionResult(text="Loop summary.", tool_calls=[], usage=Usage())],
    )
    obs = RecordingObserver()
    loop_msgs = [dict(m) for m in msgs]
    answer, _, _ = await agent_loop(
        provider2,  # type: ignore[arg-type]
        "test-model",
        "sys",
        loop_msgs,
        kernel,  # type: ignore[arg-type]
        observer=obs,
        max_context_tokens=5_000,
        compact_reserve_tokens=4_500,
        keep_recent_tokens=50,
    )
    assert answer == "All good"
    assert len(obs.compactions) == 1
    assert obs.compactions[0].reason is CompactionReason.SUMMARIZED


async def test_agent_loop_abort_via_asyncio_event() -> None:
    stream = FakeStream(
        [TextDelta("part1"), TextDelta("part2"), TextDelta("part3")],
        delay_s=0.05,
    )
    provider = _FakeAsyncProvider(streams=[stream])
    kernel = _FakeKernel()
    abort = asyncio.Event()

    async def _trigger_abort() -> None:
        await asyncio.sleep(0.03)
        abort.set()

    trigger = asyncio.create_task(_trigger_abort())
    with pytest.raises(TurnAborted):
        await agent_loop(
            provider,  # type: ignore[arg-type]
            "test-model",
            "sys",
            [{"role": "user", "content": "hi"}],
            kernel,  # type: ignore[arg-type]
            abort_event=abort,
        )
    await trigger
    assert stream.closed


async def test_agent_loop_mid_turn_steering() -> None:
    stream1 = FakeStream(
        [TextDelta("initial "), TextDelta("slow1"), TextDelta("slow2")],
        delay_s=0.04,
    )
    stream2 = FakeStream([TextDelta("steered answer")])
    provider = _FakeAsyncProvider(streams=[stream1, stream2])
    kernel = _FakeKernel()
    obs = RecordingObserver()
    steering: asyncio.Queue[str] = asyncio.Queue()

    async def _send_steer() -> None:
        await asyncio.sleep(0.03)
        steering.put_nowait("change direction")

    steer_task = asyncio.create_task(_send_steer())
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    answer, updated, _ = await agent_loop(
        provider,  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        kernel,  # type: ignore[arg-type]
        observer=obs,
        steering_queue=steering,
    )
    await steer_task
    assert answer == "steered answer"
    assert obs.steering == ["change direction"]
    assert any(m.get("role") == "user" and m.get("content") == "change direction" for m in updated)


async def test_run_interactive_turn_outcomes(tmp_path: Path) -> None:
    class _View(TurnView):
        def __init__(self) -> None:
            super().__init__()
            self.final: list[str] = []

        def show_final(self, answer: str) -> None:
            self.final.append(answer)

    def _make_rt(provider: Any) -> AgentRuntime:
        return AgentRuntime(
            cwd=tmp_path,
            kernel=_FakeKernel(),  # type: ignore[arg-type]
            client=provider,
            provider_name="test",
            model="test-model",
            effort="",
            system_prompt="sys",
            active_session=Session.create(tmp_path),
            messages=[{"role": "user", "content": "hi"}],
            usage_stats=TurnUsage(),
            max_context_tokens=128_000,
            compact_reserve_tokens=16_384,
            keep_recent_tokens=32_000,
            verbose=False,
            plain_output=True,
            headless=True,
        )

    # OK
    rt_ok = _make_rt(_FakeAsyncProvider(streams=[FakeStream([TextDelta("ok")])]))
    outcome_ok = await run_interactive_turn(rt_ok, _View())
    assert outcome_ok.status is TurnStatus.OK
    assert rt_ok.turn_count == 1

    # ABORTED
    rt_abort = _make_rt(_FakeAsyncProvider(streams=[FakeStream([TextDelta("x")], delay_s=0.1)]))
    abort_ev = asyncio.Event()
    abort_ev.set()
    outcome_abort = await run_interactive_turn(rt_abort, _View(), abort_event=abort_ev)
    assert outcome_abort.status is TurnStatus.ABORTED

    # ERROR
    class _BoomProvider:
        async def stream(self, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            raise RuntimeError("boom")

    rt_err = _make_rt(_BoomProvider())
    outcome_err = await run_interactive_turn(rt_err, _View())
    assert outcome_err.status is TurnStatus.ERROR
    assert isinstance(outcome_err.error, RuntimeError)
    assert len(rt_err.messages) == 1


# --- from test_loop_reliability.py ---


def _make_events_test_p0_reliability(content: str | None = None, prompt_tokens: int = 0) -> FakeStream:
    events: list[Any] = []
    if content is not None:
        events.append(TextDelta(text=content))
    if prompt_tokens:
        events.append(UsageEvent(usage=Usage(input_tokens=prompt_tokens, output_tokens=10)))
    return FakeStream(events)


async def test_steering_preemption_swallows_close_error_and_omits_empty_assistant(tmp_path: Path) -> None:
    steering_q: asyncio.Queue[str] = asyncio.Queue()
    stream_started = asyncio.Event()
    stream_closed = asyncio.Event()
    calls = 0

    class _BlockingStream:
        def __init__(self) -> None:
            self._done = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: object) -> None:
            await self.aclose()

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._done:
                raise StopAsyncIteration
            stream_started.set()
            await asyncio.wait_for(stream_closed.wait(), timeout=3.0)
            self._done = True
            raise OSError("socket closed by preemption")

        async def aclose(self) -> None:
            stream_closed.set()

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            nonlocal calls
            del model, messages, tools, effort
            calls += 1
            if calls == 1:
                return _BlockingStream()
            return _make_events_test_p0_reliability("Done B", prompt_tokens=50)

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:

        async def _inject_steering() -> None:
            await asyncio.wait_for(stream_started.wait(), timeout=2.0)
            steering_q.put_nowait("please stop and do B")

        steer_task = asyncio.create_task(_inject_steering())

        messages = [{"role": "user", "content": "start A"}]
        text, updated, _ = await agent_loop(
            client,  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            kernel,
            steering_queue=steering_q,
        )
        await steer_task

        assert text == "Done B"
        assert updated == [
            {"role": "user", "content": "start A"},
            {"role": "user", "content": "please stop and do B"},
            {"role": "assistant", "content": "Done B"},
        ]
    finally:
        kernel.close()


async def test_initial_prompt_tokens_does_not_trigger_premature_compaction(tmp_path: Path) -> None:
    observer = RecordingObserver()

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return _make_events_test_p0_reliability("ok", prompt_tokens=60_100)

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # ~60k tokens of existing history (~240k chars) + 1 new short user message
        messages = [
            {"role": "user", "content": "x" * 120_000},
            {"role": "assistant", "content": "y" * 120_000},
            {"role": "user", "content": "next question"},
        ]
        text, _, _ = await agent_loop(
            client,  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            kernel,
            max_context_tokens=128_000,
            compact_reserve_tokens=16_384,
            initial_prompt_tokens=60_000,
            observer=observer,
        )
        assert text == "ok"
        assert observer.compactions == []
    finally:
        kernel.close()


async def test_overflow_compaction_does_not_double_compact(tmp_path: Path) -> None:
    observer = RecordingObserver()
    calls = 0

    class _FakeClient:
        async def complete(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return CompletionResult(text="Short summary.", tool_calls=[], usage=Usage())

        async def stream(self, model, messages, tools=None, *, effort=None):
            nonlocal calls
            del model, messages, tools, effort
            calls += 1
            if calls == 1:
                raise ContextOverflowError("prompt too long")
            return _make_events_test_p0_reliability("Recovered.", prompt_tokens=5_000)

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # 12 messages totaling ~12k tokens (~48k chars) -> overflow compacts to ~4-6k tokens.
        # With compact_threshold = 20_000 - 4_000 = 16_000, double-counting would exceed 16k
        # and trigger a second compaction if measured_message_count were reset to 0.
        messages = []
        for i in range(6):
            messages.append({"role": "user", "content": f"u{i} " + ("a" * 4_000)})
            messages.append({"role": "assistant", "content": f"a{i} " + ("b" * 4_000)})

        text, _, _ = await agent_loop(
            client,  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            kernel,
            max_context_tokens=20_000,
            compact_reserve_tokens=4_000,
            keep_recent_tokens=8_000,
            observer=observer,
        )
        assert text == "Recovered."
        assert len(observer.compactions) == 1
    finally:
        kernel.close()


async def test_compaction_mutates_messages_in_place_before_turn_aborted(tmp_path: Path) -> None:
    abort_event = asyncio.Event()
    observer = RecordingObserver()

    class _FakeClient:
        async def complete(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return CompletionResult(text="Compacted summary.", tool_calls=[], usage=Usage())

        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            abort_event.set()
            return _make_events_test_p0_reliability("partial")

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        messages = []
        for i in range(10):
            messages.append({"role": "user", "content": f"u{i} " + ("a" * 4_000)})
            messages.append({"role": "assistant", "content": f"a{i} " + ("b" * 4_000)})
        original_len = len(messages)

        with pytest.raises(TurnAborted):
            await agent_loop(
                client,  # type: ignore[arg-type]
                "test-model",
                "sys",
                messages,
                kernel,
                max_context_tokens=16_000,
                compact_reserve_tokens=4_000,
                keep_recent_tokens=4_000,
                observer=observer,
                abort_event=abort_event,
            )

        assert len(observer.compactions) == 1
        assert len(messages) < original_len
    finally:
        kernel.close()


async def test_agent_loop_rolls_back_assistant_tool_call_on_exec_error() -> None:
    from quartz.providers.base import ToolCall

    class _FailingKernel:
        async def exec_cell(self, code: str, timeout: float | None = 300.0):
            del code, timeout
            raise RuntimeError("Python kernel failed to start within 10.0s.")

        def drain_events(self) -> list[dict]:
            return []

        def interrupt(self) -> None:
            pass

    class _Provider:
        async def complete(self, **kwargs):
            del kwargs
            return CompletionResult(
                text="",
                tool_calls=[ToolCall(id="tc_1", name="ipython", arguments='{"code": "1+1"}')],
                usage=Usage(input_tokens=1, output_tokens=1),
            )

    messages: list[dict] = [{"role": "user", "content": "Run 1+1"}]
    with pytest.raises(RuntimeError, match="Python kernel failed to start"):
        await agent_loop(_Provider(), "test-model", "sys", messages, _FailingKernel(), stream=False)  # type: ignore[arg-type]

    assert messages == [{"role": "user", "content": "Run 1+1"}]


class _IdleKernel:
    def drain_events(self) -> list[dict]:
        return []

    def interrupt(self) -> None:
        pass


async def test_agent_loop_retries_transient_503_before_output_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quartz.core.loop as loop_mod
    from quartz.errors import ProviderError

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    attempts = 0

    class _FlakyStreamProvider:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            if attempts <= 2:
                raise ProviderError("service unavailable", status_code=503)
            return FakeStream([TextDelta(text="recovered"), UsageEvent(Usage(input_tokens=10, output_tokens=5))])

    obs = RecordingObserver()
    messages: list[dict] = [{"role": "user", "content": "hello"}]
    answer, _, _ = await agent_loop(
        _FlakyStreamProvider(),  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        _IdleKernel(),  # type: ignore[arg-type]
        observer=obs,
    )

    assert answer == "recovered"
    assert attempts == 3
    assert len(sleeps) == 2
    assert 0.75 <= sleeps[0] <= 1.25
    assert 1.5 <= sleeps[1] <= 2.5
    assert any(s and "retrying" in s.lower() for s in obs.statuses)


async def test_agent_loop_retries_429_respects_capped_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quartz.core.loop as loop_mod
    from quartz.errors import RateLimitError

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    attempts = 0

    class _RateLimitedProvider:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            if attempts == 1:
                raise RateLimitError("too many requests", status_code=429, retry_after=120.0)
            if attempts == 2:
                raise RateLimitError("too many requests", status_code=429, retry_after=2.5)
            return FakeStream([TextDelta(text="ok")])

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    answer, _, _ = await agent_loop(
        _RateLimitedProvider(),  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        _IdleKernel(),  # type: ignore[arg-type]
    )

    assert answer == "ok"
    assert attempts == 3
    assert sleeps == [30.0, 2.5]


async def test_agent_loop_stops_after_max_transient_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quartz.core.loop as loop_mod
    from quartz.errors import ProviderError

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    attempts = 0

    class _Always503Provider:
        async def complete(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            raise ProviderError("overloaded", status_code=503)

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    with pytest.raises(ProviderError, match="overloaded"):
        await agent_loop(
            _Always503Provider(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            _IdleKernel(),  # type: ignore[arg-type]
            stream=False,
        )

    assert attempts == 4  # 1 initial + 3 retries
    assert len(sleeps) == 3
    assert 0.75 <= sleeps[0] <= 1.25
    assert 1.5 <= sleeps[1] <= 2.5
    assert 3.0 <= sleeps[2] <= 5.0


@pytest.mark.parametrize(
    "exc",
    [
        # Bad request, auth failure, forbidden, not found must fail immediately
        pytest.param("400", id="http-400"),
        pytest.param("401", id="http-401"),
        pytest.param("403", id="http-403"),
        pytest.param("404", id="http-404"),
    ],
)
async def test_agent_loop_never_retries_non_retryable_errors(
    exc: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quartz.core.loop as loop_mod
    from quartz.errors import AuthenticationError, ProviderError

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    code = int(exc)
    err = (
        AuthenticationError("auth failed", status_code=code)
        if code in (401, 403)
        else ProviderError("client error", status_code=code)
    )
    attempts = 0

    class _FailProvider:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            raise err

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    with pytest.raises(ProviderError):
        await agent_loop(
            _FailProvider(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            _IdleKernel(),  # type: ignore[arg-type]
        )

    assert attempts == 1
    assert sleeps == []


async def test_agent_loop_never_retries_after_partial_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import quartz.core.loop as loop_mod
    from quartz.errors import ProviderError

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    attempts = 0

    class _PartialErrorStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def __aiter__(self):
            yield TextDelta(text="already sent ")
            raise ProviderError("mid-stream drop", status_code=502)

        async def aclose(self) -> None:
            return None

    class _Provider:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            return _PartialErrorStream()

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    with pytest.raises(ProviderError, match="mid-stream drop"):
        await agent_loop(
            _Provider(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            _IdleKernel(),  # type: ignore[arg-type]
        )

    assert attempts == 1
    assert sleeps == []


async def test_agent_loop_abort_cancels_retry_backoff_immediately() -> None:
    from quartz.errors import RateLimitError

    abort_event = asyncio.Event()
    attempts = 0

    class _RateLimitedOnce:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            asyncio.get_running_loop().call_later(0.05, abort_event.set)
            raise RateLimitError("slow down", status_code=429, retry_after=30.0)

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(TurnAborted):
        await agent_loop(
            _RateLimitedOnce(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            messages,
            _IdleKernel(),  # type: ignore[arg-type]
            abort_event=abort_event,
        )
    elapsed = asyncio.get_running_loop().time() - t0
    assert attempts == 1
    assert elapsed < 1.0


async def test_agent_loop_steering_preempts_retry_backoff_immediately() -> None:
    from quartz.errors import RateLimitError

    sq: asyncio.Queue[str] = asyncio.Queue()
    attempts = 0
    seen_messages: list[list[dict]] = []

    class _RateLimitedThenOk:
        async def stream(self, **kwargs):
            nonlocal attempts
            attempts += 1
            seen_messages.append([dict(m) for m in kwargs["messages"]])
            if attempts == 1:
                asyncio.get_running_loop().call_later(0.05, sq.put_nowait, "change plan")
                raise RateLimitError("slow down", status_code=429, retry_after=30.0)
            return FakeStream([TextDelta(text="steered answer")])

    messages: list[dict] = [{"role": "user", "content": "hello"}]
    t0 = asyncio.get_running_loop().time()
    answer, _, _ = await agent_loop(
        _RateLimitedThenOk(),  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        _IdleKernel(),  # type: ignore[arg-type]
        steering_queue=sq,
    )
    elapsed = asyncio.get_running_loop().time() - t0
    assert answer == "steered answer"
    assert attempts == 2
    assert elapsed < 1.0
    assert any(m.get("content") == "change plan" for m in seen_messages[1])


async def test_agent_loop_retries_pre_token_network_error_and_stops_after_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2

    import quartz.core.loop as loop_mod

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(loop_mod.asyncio, "sleep", _fake_sleep)

    attempts = 0

    class _FlakyNetProvider:
        async def stream(self, **kwargs):
            nonlocal attempts
            del kwargs
            attempts += 1
            if attempts == 1:
                raise httpx2.ConnectError("connection reset")
            return FakeStream([TextDelta(text="back online")])

    messages: list[dict] = [{"role": "user", "content": "ping"}]
    answer, _, _ = await agent_loop(
        _FlakyNetProvider(),  # type: ignore[arg-type]
        "test-model",
        "sys",
        messages,
        _IdleKernel(),  # type: ignore[arg-type]
    )
    assert answer == "back online"
    assert attempts == 2
    assert len(sleeps) == 1 and 0.75 <= sleeps[0] <= 1.25

    # Once a token was already emitted, mid-stream network drops must NOT retry.
    mid_attempts = 0

    class _MidStreamDropStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aclose(self):
            return None

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield TextDelta(text="partial")
            raise httpx2.ReadTimeout("stream dropped mid-reply")

    class _MidDropProvider:
        async def stream(self, **kwargs):
            nonlocal mid_attempts
            del kwargs
            mid_attempts += 1
            return _MidStreamDropStream()

    with pytest.raises(httpx2.ReadTimeout):
        await agent_loop(
            _MidDropProvider(),  # type: ignore[arg-type]
            "test-model",
            "sys",
            [{"role": "user", "content": "ping"}],
            _IdleKernel(),  # type: ignore[arg-type]
        )
    assert mid_attempts == 1


# --- from test_p0_reliability.py ---


def _make_events(text: str | None = None, prompt_tokens: int = 100) -> FakeStream:
    events = []
    if text is not None:
        events.append(TextDelta(text=text))
    events.append(UsageEvent(usage=Usage(input_tokens=prompt_tokens, output_tokens=10)))
    return FakeStream(events)


async def test_running_bash_count_push_does_not_kill_sync_cell(tmp_path: Path) -> None:
    """Repeated running_bash_count() calls must not use IPC or SIGINT-kill a running sync cell."""
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        assert kernel.running_bash_count() == 0

        # Run a 1.2s synchronous sleep in a task while querying running_bash_count repeatedly.
        task = asyncio.create_task(kernel.exec_cell("import time; time.sleep(1.2); 'done'"))
        counts: list[int] = []
        for _ in range(15):
            counts.append(kernel.running_bash_count(timeout=0.05))
            await asyncio.sleep(0.05)
        res = await asyncio.wait_for(task, timeout=10.0)
        assert res.ok, res.stderr
        assert res.result == "'done'"
        assert all(c == 0 for c in counts)

        # Now start a background bash job and verify bg_count push updates start -> 1 -> finish -> 0.
        res_start = await kernel.exec_cell("h = spawn('sleep 0.3')")
        assert res_start.ok, res_start.stderr
        deadline = time.monotonic() + 3.0
        saw_one = False
        while time.monotonic() < deadline:
            if kernel.running_bash_count() == 1:
                saw_one = True
                break
            await asyncio.sleep(0.02)
        assert saw_one

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if kernel.running_bash_count() == 0:
                break
            await asyncio.sleep(0.02)
        assert kernel.running_bash_count() == 0
    finally:
        kernel.close()


async def test_list_helpers_does_not_block_or_interrupt_running_cell(tmp_path: Path) -> None:
    """Host-side list_helpers() answers immediately without touching a running cell."""
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        interrupts: list[bool] = []
        kernel.interrupt = lambda: interrupts.append(True)  # type: ignore[method-assign]
        task = asyncio.create_task(kernel.exec_cell("import time; time.sleep(0.3); 'ok'"))
        await asyncio.sleep(0.05)
        helpers = kernel.list_helpers()
        assert "helpers" in helpers
        res = await asyncio.wait_for(task, timeout=5.0)
        assert res.ok
        assert res.result == "'ok'"
        assert interrupts == []
    finally:
        kernel.close()


async def test_kernel_stderr_over_128kib_does_not_deadlock(tmp_path: Path) -> None:
    """Writing >128 KiB to fd 2 / sys.__stderr__ must be drained without deadlocking."""
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "import os\n"
            "payload = (b'X' * 1023 + b'\\n') * 140\n"  # > 140 KiB
            "os.write(2, payload)\n"
            "'wrote'"
        )
        assert res.ok, res.stderr
        assert res.result == "'wrote'"
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(kernel._stderr_tail) == 0:
            await asyncio.sleep(0.01)
        assert len(kernel._stderr_tail) > 0
    finally:
        kernel.close()


def test_resolve_provider_credentials_no_openai_fallback_for_deepseek(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QUARTZ_AUTH_FILE", str(tmp_path / "missing_auth.json"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")

    ds_key, _, ds_src = resolve_provider_credentials("deepseek")
    assert ds_key is None
    assert ds_src == "none"

    # OPENAI_API_KEY alone no longer authenticates openai: login-only.
    oai_key, _, oai_src = resolve_provider_credentials("openai")
    assert oai_key is None
    assert oai_src == "none"


async def test_agent_loop_raises_provider_error_with_nonempty_steering_queue(tmp_path: Path) -> None:
    """A real ProviderError during stream iteration must not be swallowed when steering_queue is non-empty."""

    class _ErrorStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            await self.aclose()

        async def __aiter__(self):
            yield TextDelta(text="partial ")
            raise ProviderError("upstream failure", status_code=502)

        async def aclose(self) -> None:
            pass

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return _ErrorStream()

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        sq: asyncio.Queue[str] = asyncio.Queue()
        sq.put_nowait("steer me")
        messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
        with pytest.raises(ProviderError, match="upstream failure"):
            await agent_loop(
                client,
                "test-model",
                "sys",
                messages,
                kernel,
                steering_queue=sq,
            )
    finally:
        kernel.close()


async def test_agent_loop_abort_event_closes_stream_immediately(tmp_path: Path) -> None:
    closed = asyncio.Event()
    started = asyncio.Event()

    class _SlowStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            await self.aclose()

        async def __aiter__(self):
            started.set()
            yield TextDelta(text="hello ")
            await asyncio.wait_for(closed.wait(), timeout=5.0)
            raise RuntimeError("stream closed")

        async def aclose(self) -> None:
            closed.set()

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return _SlowStream()

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        abort_ev = asyncio.Event()

        async def _trigger_abort() -> None:
            await asyncio.wait_for(started.wait(), timeout=2.0)
            abort_ev.set()

        trig = asyncio.create_task(_trigger_abort())
        messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
        with pytest.raises(TurnAborted):
            await agent_loop(
                client,
                "test-model",
                "sys",
                messages,
                kernel,
                abort_event=abort_ev,
            )
        await trig
        assert closed.is_set()
        assert len(messages) == 1
    finally:
        kernel.close()


async def test_agent_loop_steering_preemption_discards_partial_text(tmp_path: Path) -> None:
    closed = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    class _PreemptedStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            await self.aclose()

        async def __aiter__(self):
            started.set()
            yield TextDelta(text="truncated half-")
            await asyncio.wait_for(closed.wait(), timeout=5.0)
            raise RuntimeError("stream closed by preempt")

        async def aclose(self) -> None:
            closed.set()

    class _FakeClient:
        async def stream(self, model, messages, tools=None, *, effort=None):
            nonlocal calls
            del model, messages, tools, effort
            calls += 1
            if calls == 1:
                return _PreemptedStream()
            return _make_events("Final steered answer.")

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        sq: asyncio.Queue[str] = asyncio.Queue()

        async def _push_steering() -> None:
            await asyncio.wait_for(started.wait(), timeout=2.0)
            sq.put_nowait("change direction")

        steer_task = asyncio.create_task(_push_steering())
        messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
        final_text, updated, _ = await agent_loop(
            client,
            "test-model",
            "sys",
            messages,
            kernel,
            steering_queue=sq,
        )
        await steer_task
        assert final_text == "Final steered answer."
        # No truncated half-sentence should remain in messages.
        assert all("truncated half-" not in (m.get("content") or "") for m in updated)
        assert any(m.get("role") == "user" and m.get("content") == "change direction" for m in updated)
    finally:
        kernel.close()


async def test_cmd_compact_resets_prompt_tokens_preventing_double_compact(tmp_path: Path, monkeypatch) -> None:
    class _FakeClient:
        async def complete(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return CompletionResult(text="Compact summary.", tool_calls=[], usage=Usage())

        async def stream(self, model, messages, tools=None, *, effort=None):
            del model, messages, tools, effort
            return _make_events("Done.", prompt_tokens=2_000)

    client = _FakeClient()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        session = Session.create(tmp_path, sessions_dir=tmp_path / "sessions")
        messages = []
        for i in range(6):
            messages.append({"role": "user", "content": f"u{i} " + ("x" * 2_000)})
            messages.append({"role": "assistant", "content": f"a{i} " + ("y" * 2_000)})

        rt = _CLIRuntime(
            client=client,
            provider_name="deepseek",
            model="test-model",
            effort="medium",
            cwd=tmp_path,
            system_prompt="sys",
            messages=messages,
            kernel=kernel,
            active_session=session,
            usage_stats=TurnUsage(prompt_tokens=90_000),
            max_context_tokens=20_000,
            compact_reserve_tokens=4_000,
            keep_recent_tokens=2_000,
            verbose=False,
            plain_output=True,
            headless=True,
        )
        await cmd_compact(rt, "")
        assert rt.usage_stats.prompt_tokens < 16_000

        observer = RecordingObserver()
        text, _, _ = await agent_loop(
            client,
            "test-model",
            "sys",
            rt.messages,
            kernel,
            max_context_tokens=20_000,
            compact_reserve_tokens=4_000,
            keep_recent_tokens=2_000,
            initial_prompt_tokens=rt.usage_stats.prompt_tokens,
            observer=observer,
        )
        assert text == "Done."
        assert observer.compactions == []
    finally:
        kernel.close()


def test_session_load_survives_corrupt_line_and_detects_prefix_replacement(tmp_path: Path) -> None:
    sdir = tmp_path / "sessions"
    s = Session.create(tmp_path, sessions_dir=sdir)
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "assistant", "content": "hi"},
    ]
    s.save_messages(msgs)

    # Append a truncated trailing JSONL line.
    with s.jsonl_path.open("a", encoding="utf-8") as f:
        f.write('{"type": "message", "message": {"role": "user", "con\n')

    with pytest.warns(UserWarning, match="Skipping corrupt JSONL line"):
        loaded, loaded_msgs = Session.load(s.id, sessions_dir=sdir)
    assert loaded_msgs == msgs

    # Replace a persisted message (compaction-style) and ensure save_messages
    # detects the prefix change. In-place mutation is outside the append-only
    # contract; production paths build replacements instead.
    loaded_msgs[0] = {"role": "user", "content": [{"type": "text", "text": "replaced"}]}
    loaded.save_messages(loaded_msgs)

    with pytest.warns(UserWarning, match="Skipping corrupt JSONL line"):
        _, reloaded_msgs = Session.load(s.id, sessions_dir=sdir)
    assert reloaded_msgs[0]["content"][0]["text"] == "replaced"


def test_serialize_for_summary_respects_max_total_chars_and_clear_old_tool_results_safe_split() -> None:
    msgs = [{"role": "user", "content": f"msg {i}: " + ("z" * 400)} for i in range(50)]
    serialized = _serialize_for_summary(msgs, max_total_chars=2_500)
    assert len(serialized) <= 2_500
    assert "older messages omitted" in serialized

    # Parallel tool calls in one assistant turn should not be split unevenly.
    conv = [
        {"role": "user", "content": "start"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "ipython", "arguments": "{}"}},
                {"id": "t2", "type": "function", "function": {"name": "ipython", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "A" * 1_000},
        {"role": "tool", "tool_call_id": "t2", "content": "B" * 1_000},
    ]
    # Keep budget only covers the second tool result (~250 tokens), so _find_safe_split_index
    # walks back to the assistant message (index 1) and neither tool result is cleared.
    cleared_msgs, cleared_count = clear_old_tool_results(conv, keep_recent_tokens=300)
    assert cleared_count == 0
    assert cleared_msgs == conv


async def test_kernel_crash_leaves_next_cell_clean(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        crashed = await kernel.exec_cell("import os; os._exit(2)")
        assert not crashed.ok
        res = await kernel.exec_cell("1 + 1")
        assert res.ok
        assert res.result == "2"
    finally:
        kernel.close()


def test_kernel_close_is_idempotent(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    assert not kernel._active_procs
    kernel.close()
    kernel.close()


def test_parse_tool_calls_timeout_default_clamp_and_invalid() -> None:
    from quartz.core.loop import _parse_tool_calls
    from quartz.kernel.types import DEFAULT_CELL_TIMEOUT_S, MAX_TIMEOUT_S

    def tc(call_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": call_id,
            "type": "function",
            "function": {"name": "ipython", "arguments": json.dumps(args)},
        }

    parsed, errors = _parse_tool_calls(
        [
            tc("a", {"code": "x", "timeout": 99999}),
            tc("b", {"code": "y"}),
            tc("c", {"code": "z", "timeout": -5}),
            tc("d", {"code": "w", "timeout": 45}),
        ]
    )
    assert not errors.get(0) and not errors.get(1) and not errors.get(3)
    assert parsed[0][3] == MAX_TIMEOUT_S
    assert parsed[1][3] == DEFAULT_CELL_TIMEOUT_S == 120.0
    assert parsed[3][3] == 45.0
    assert "timeout" in errors[2]


async def test_agent_loop_forwards_ipython_timeout_to_kernel() -> None:
    stream1 = FakeStream(
        [
            ToolCallDelta(
                index=0,
                id="tc_to",
                name="ipython",
                arguments_delta=json.dumps({"code": "print(1)", "timeout": 600}),
            ),
            UsageEvent(Usage()),
        ]
    )
    stream2 = FakeStream([TextDelta("ok"), UsageEvent(Usage())])
    provider = _FakeAsyncProvider(streams=[stream1, stream2])
    kernel = _FakeKernel()
    await agent_loop(
        provider,  # type: ignore[arg-type]
        "test-model",
        "sys",
        [{"role": "user", "content": "x"}],
        kernel,  # type: ignore[arg-type]
        observer=RecordingObserver(),
        usage_stats=TurnUsage(),
    )
    assert kernel.executed == ["print(1)"]
    assert kernel.timeouts == [600.0]


async def test_wait_preempt_awaits_cancelled_waiter_tasks() -> None:
    from quartz.core.loop import SteeringQueue, _wait_preempt

    # 1) When abort wins FIRST_COMPLETED, the steer waiter task is cancelled and awaited.
    abort = asyncio.Event()
    steer_q = SteeringQueue()
    before_tasks = set(asyncio.all_tasks())
    task = asyncio.create_task(_wait_preempt(abort, steer_q))
    await asyncio.sleep(0)
    abort.set()
    assert await task == "abort"
    assert set(asyncio.all_tasks()) == before_tasks

    # 2) When _wait_preempt itself is cancelled, both waiter tasks are cancelled and awaited.
    abort2 = asyncio.Event()
    steer_q2 = SteeringQueue()
    task2 = asyncio.create_task(_wait_preempt(abort2, steer_q2))
    await asyncio.sleep(0)
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2
    assert set(asyncio.all_tasks()) == before_tasks
