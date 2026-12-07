"""Tests for the Python REPL kernel, prompt discovery, and compaction helpers."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from conftest import RecordingObserver

from quartz.core.background import format_bash_events
from quartz.core.compact import _find_safe_split_index, format_python_state_notice
from quartz.core.loop import TurnUsage
from quartz.core.prompt import build_system_prompt
from quartz.kernel.client import KernelClient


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
        r = await kernel.exec_cell(
            "import asyncio\nawait asyncio.sleep(0.01)\n'done_async'"
        )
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
            f"import os\nos.chdir({str(sub)!r})\nh = bash('pwd')\nres = await h\n(res.exit_code, res.output.strip())"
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
        r = await kernel.exec_cell("bg = bash('sleep 0.15 && echo bg_ok')")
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
        r = await kernel.exec_cell("bg = bash('sleep 0.25 && echo wake_test')")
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
        r = await kernel.exec_cell("res = await bash('sleep 10', timeout=0.2)\nres.timed_out")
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
    res = await kernel.exec_cell("h = bash('sleep 60'); h.pid")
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
        "---\n"
        "name: demo-skill\n"
        "description: >\n"
        "  First line of description\n"
        "  and second line.\n"
        "---\n"
        "\nBody\n",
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
            dummy_client, "m", msgs, kernel, keep_recent_tokens=16  # type: ignore[arg-type]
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
        res = await kernel.exec_cell("h = bash('echo hello_world')\nr = await h\n(r.output.strip(), h.output().strip(), h.tail(1).strip())")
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

    async def fake_call_tool(
        server: str, tool: str, arguments: dict[str, object] | None = None
    ) -> str:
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
        res = await kernel.exec_cell(
            f"edit({str(target)!r}, \"return 'hi'\", \"return 'hello'\")"
        )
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
        timer = asyncio.get_running_loop().call_later(
            0.25, lambda: (abort_event.set(), kernel.interrupt())
        )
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
                tool_calls=[ToolCall(id="tc_shutdown", name="ipython", arguments='{"code": "import time; time.sleep(5)"}')],
                usage=None,
            )

    class _SlowKernel:
        def __init__(self) -> None:
            self.interrupted = False

        async def exec_cell(self, code: str):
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
            "h = bash('for i in $(seq 1 20500); do echo line$i; done')\n"
            "same_threads = threading.active_count() == before\n"
            "r = await h\n"
            "(same_threads, r.exit_code, h.dropped_lines, r.output.count('\\n'), r.output.splitlines()[-1], h.poll() is r)\n"
        )
        res = await kernel.exec_cell(code)
        assert res.ok, res.stderr
        assert res.result == "(True, 0, 500, 20000, 'line20500', True)"

        res = await kernel.exec_cell("h2 = bash('printf partial; sleep 5'); await asyncio.sleep(0.5); h2.kill(); r2 = await h2; (r2.output, h2.running)")
        assert res.ok, res.stderr
        assert res.result == "('partial', False)"
    finally:
        kernel.close()


