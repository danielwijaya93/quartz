"""Architectural invariants: import boundaries, module modularity, runtime split, typed seams.

Merged from `test_import_boundaries.py`, `test_module_modularity.py`, `test_runtime_split.py`, `test_typed_boundaries.py`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import get_type_hints
from unittest.mock import MagicMock

from quartz.core.loop import TurnUsage, _completion_to_dict
from quartz.core.runtime import AgentRuntime, SessionState, ViewConfig
from quartz.core.session import Session
from quartz.kernel.client import KernelClient
from quartz.kernel.fake import FakeKernel
from quartz.providers.base import CompletionResult, ToolCall, Usage
from quartz.providers.google import (
    build_cloudcode_request,
    get_thinking_config,
    is_selectable_runtime_id,
    parse_sse_payload,
)

# --- from test_import_boundaries.py ---
SRC = Path(__file__).resolve().parents[2] / "src"
PKG = SRC / "quartz"


def _modules() -> dict[str, ast.Module]:
    out: dict[str, ast.Module] = {}
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(SRC).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts.pop()
        out[".".join(parts)] = ast.parse(path.read_text(encoding="utf-8"))
    return out


def _imports(name: str, tree: ast.Module) -> set[str]:
    """Absolute names a module imports, resolving relative imports against ``name``."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                found.add(node.module or "")
                continue
            parts = name.split(".")[:-1][: -(node.level - 1) or None]
            found.add(".".join([*parts, node.module]) if node.module else ".".join(parts))
    return found


def _belongs_to(module: str, package: str) -> bool:
    return module == package or module.startswith(f"{package}.")


def test_tui_does_not_import_cli() -> None:
    offenders = [
        f"{name} -> {imported}"
        for name, tree in _modules().items()
        if _belongs_to(name, "quartz.tui")
        for imported in _imports(name, tree)
        if _belongs_to(imported, "quartz.cli")
    ]
    assert offenders == []


def test_tui_sources_do_not_even_name_the_cli_package() -> None:
    # `sys.modules.get("quartz.cli.app")` is a reference without an import; the
    # string check is what catches it.
    offenders = [
        str(path.relative_to(PKG))
        for path in sorted((PKG / "tui").rglob("*.py"))
        if "quartz.cli" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_core_turn_has_no_front_end_edge() -> None:
    tree = _modules()["quartz.core.turn"]
    imported = _imports("quartz.core.turn", tree)
    assert sorted(m for m in imported if _belongs_to(m, "quartz.tui") or _belongs_to(m, "quartz.cli")) == []


def test_core_never_imports_a_front_end() -> None:
    """`core/` is the transport-independent half of quartz.

    A `rich` import in core is how "the TUI cannot reuse this" starts:
    the command layer would print again, and the TUI's only remaining option
    would be a second implementation. Same for `quartz.tui`, which owns the terminal.
    """
    offenders = sorted(
        f"{name} -> {imported}"
        for name, tree in _modules().items()
        if _belongs_to(name, "quartz.core")
        for imported in _imports(name, tree)
        if imported == "rich"
        or imported.startswith("rich.")
        or _belongs_to(imported, "quartz.tui")
    )
    assert offenders == []
_SUBPACKAGES = ("storage", "auth", "mcp", "providers", "kernel", "core", "tui", "cli")


def _subpackage_of(module: str) -> str | None:
    for pkg in _SUBPACKAGES:
        if _belongs_to(module, f"quartz.{pkg}"):
            return pkg
    return None


def test_subpackage_dependency_graph_is_acyclic() -> None:
    """The subpackage dependency graph across src/quartz must be a strict DAG."""
    edges: dict[str, set[str]] = {pkg: set() for pkg in _SUBPACKAGES}
    for name, tree in _modules().items():
        src_pkg = _subpackage_of(name)
        if src_pkg is None:
            continue
        for imported in _imports(name, tree):
            dst_pkg = _subpackage_of(imported)
            if dst_pkg is not None and dst_pkg != src_pkg:
                edges[src_pkg].add(dst_pkg)

    # Standard 3-color DFS cycle detection
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {pkg: WHITE for pkg in _SUBPACKAGES}
    cycles: list[list[str]] = []

    def dfs(node: str, stack: list[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for nxt in sorted(edges[node]):
            if color[nxt] == GRAY:
                idx = stack.index(nxt)
                cycles.append([*stack[idx:], nxt])
            elif color[nxt] == WHITE:
                dfs(nxt, stack)
        stack.pop()
        color[node] = BLACK

    for pkg in _SUBPACKAGES:
        if color[pkg] == WHITE:
            dfs(pkg, [])

    assert cycles == [], f"Circular subpackage dependencies found: {cycles}"


def _forbidden_edges(src_pkg: str, forbidden: tuple[str, ...]) -> list[str]:
    offenders: list[str] = []
    for name, tree in _modules().items():
        if not _belongs_to(name, f"quartz.{src_pkg}"):
            continue
        for imported in _imports(name, tree):
            for target in forbidden:
                if "." in target:
                    hit = _belongs_to(imported, target)
                elif target in _SUBPACKAGES:
                    hit = _belongs_to(imported, f"quartz.{target}")
                else:
                    hit = imported == target or imported.startswith(f"{target}.")
                if hit:
                    offenders.append(f"{name} -> {imported}")
    return sorted(offenders)


def test_storage_layer_boundaries() -> None:
    assert (
        _forbidden_edges(
            "storage",
            ("auth", "mcp", "providers", "kernel", "core", "tui", "cli", "fastapi", "rich"),
        )
        == []
    )


def test_auth_layer_boundaries() -> None:
    assert _forbidden_edges("auth", ("providers", "kernel", "core", "tui", "cli")) == []


def test_providers_layer_boundaries() -> None:
    assert _forbidden_edges("providers", ("core", "kernel", "tui", "cli")) == []


def test_kernel_layer_boundaries() -> None:
    assert _forbidden_edges("kernel", ("core", "providers", "auth", "tui", "cli")) == []


def test_mcp_layer_boundaries() -> None:
    assert _forbidden_edges("mcp", ("core", "kernel", "providers", "auth", "tui", "cli")) == []


def test_core_layer_boundaries() -> None:
    assert _forbidden_edges("core", ("tui", "cli", "rich", "fastapi")) == []


def test_tui_layer_boundaries() -> None:
    assert _forbidden_edges("tui", ("cli", "fastapi")) == []


# --- from test_module_modularity.py ---
ROOT = Path(__file__).resolve().parents[2]
DECOMPOSED_MODULES = (
    "src/quartz/kernel/client.py",
    "src/quartz/kernel/client_transport.py",
    "src/quartz/providers/google.py",
    "src/quartz/providers/google_catalog.py",
    "src/quartz/providers/google_codec.py",
    "src/quartz/tui/command_render.py",
    "src/quartz/tui/command_modals.py",
    "src/quartz/core/loop.py",
    "src/quartz/core/loop_model.py",
)


def test_decomposed_modules_exist_and_stay_under_500_lines() -> None:
    missing: list[str] = []
    oversized: list[str] = []
    for rel in DECOMPOSED_MODULES:
        path = ROOT / rel
        if not path.is_file():
            missing.append(rel)
            continue
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > 500:
            oversized.append(f"{rel} ({loc} LOC)")
    assert missing == [], f"Missing extracted modules: {missing}"
    assert oversized == [], f"Modules exceeding 500 LOC budget: {oversized}"


def test_backward_compatible_reexports_preserved() -> None:
    import quartz.core.loop as loop_mod
    import quartz.kernel.client as client_mod
    import quartz.providers.google as google_mod
    import quartz.tui.command_modals as tui_cmds_mod

    for name in ("KernelClient", "_AsyncProcHandle", "_HOST_IMAGE_SINK"):
        assert hasattr(client_mod, name), f"quartz.kernel.client missing {name}"

    for name in (
        "GoogleAntigravityProvider",
        "build_cloudcode_request",
        "parse_sse_payload",
        "discover_antigravity_models",
        "resolve_antigravity_runtime",
        "get_thinking_config",
        "get_max_output_tokens",
        "clear_antigravity_catalog_cache",
        "is_selectable_runtime_id",
        "parse_model_suffix",
    ):
        assert hasattr(google_mod, name), f"quartz.providers.google missing {name}"

    for name in (
        "render_command_result",
        "_handle_slash_command",
        "_handle_slash_command_async",
        "_terminal_model",
        "_terminal_settings",
        "_terminal_jobs",
        "_terminal_mcp",
    ):
        assert hasattr(tui_cmds_mod, name), f"quartz.tui.command_modals missing {name}"

    for name in (
        "TurnAborted",
        "TurnUsage",
        "TOOLS",
        "drain_bash_events",
        "_completion_to_dict",
        "agent_loop",
    ):
        assert hasattr(loop_mod, name), f"quartz.core.loop missing {name}"


# --- from test_runtime_split.py ---

def test_view_config_defaults_and_mutation() -> None:
    cfg = ViewConfig()
    assert cfg.verbose is False
    assert cfg.plain_output is False

    cfg.verbose = True
    assert cfg.verbose is True


def test_session_state_delegation(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    state = SessionState(session=session, messages=[{"role": "user", "content": "hello"}])
    assert state.session.id == session.id
    assert len(state.messages) == 1
    assert state.turn_count == 0


def test_agent_runtime_composes_view_config_and_session_state(tmp_path: Path) -> None:
    session = Session.create(tmp_path)
    kernel = FakeKernel(tmp_path)
    client = MagicMock()

    view_cfg = ViewConfig(verbose=True)
    session_st = SessionState(session=session, messages=[{"role": "user", "content": "test"}])

    rt = AgentRuntime(
        cwd=tmp_path,
        kernel=kernel,
        client=client,
        provider_name="test",
        model="m",
        effort="e",
        system_prompt="sys",
        active_session=session,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=1000,
        compact_reserve_tokens=100,
        keep_recent_tokens=100,
        session_state=session_st,
        view_config=view_cfg,
    )

    # Assert composite properties forward to sub-components
    assert rt.view_config is view_cfg
    assert rt.session_state is session_st
    assert rt.verbose is True
    assert rt.messages == [{"role": "user", "content": "test"}]
    assert rt.active_session.id == session.id

    # Mutating via property updates sub-component
    rt.verbose = False
    assert view_cfg.verbose is False

    rt.messages.append({"role": "assistant", "content": "reply"})
    assert len(session_st.messages) == 2


def test_agent_runtime_from_configs_and_property_sync(tmp_path: Path) -> None:
    from quartz.core.runtime import ModelConfig, RuntimeOptions

    session = Session.create(tmp_path)
    kernel = FakeKernel(tmp_path)
    client = MagicMock()

    model_cfg = ModelConfig(
        provider_name="anthropic",
        model="claude-sonnet-4-5",
        effort="high",
        system_prompt="be helpful",
        max_context_tokens=200_000,
        compact_reserve_tokens=16_000,
        keep_recent_tokens=24_000,
    )
    session_st = SessionState(session=session, messages=[{"role": "user", "content": "hi"}])
    view_cfg = ViewConfig(verbose=True)
    opts = RuntimeOptions(
        headless=True,
        progress_every=5,
        notifications=False,
    )

    rt = AgentRuntime.from_configs(
        cwd=tmp_path,
        kernel=kernel,
        client=client,
        model_config=model_cfg,
        session_state=session_st,
        view_config=view_cfg,
        options=opts,
    )

    assert rt.model_config is model_cfg
    assert rt.options is opts
    assert rt.view_config is view_cfg
    assert rt.session_state is session_st

    # Read-through properties
    assert rt.provider_name == "anthropic"
    assert rt.model == "claude-sonnet-4-5"
    assert rt.effort == "high"
    assert rt.system_prompt == "be helpful"
    assert rt.max_context_tokens == 200_000
    assert rt.compact_reserve_tokens == 16_000
    assert rt.keep_recent_tokens == 24_000
    assert rt.headless is True
    assert rt.progress_every == 5
    assert rt.notifications is False
    assert rt.pending_images == []

    # Mutating via AgentRuntime properties syncs back to ModelConfig / RuntimeOptions
    rt.provider_name = "openai"
    rt.model = "gpt-5"
    rt.effort = "medium"
    rt.system_prompt = "new prompt"
    rt.max_context_tokens = 128_000
    rt.compact_reserve_tokens = 8_000
    rt.keep_recent_tokens = 12_000
    assert model_cfg.provider_name == "openai"
    assert model_cfg.model == "gpt-5"
    assert model_cfg.effort == "medium"
    assert model_cfg.system_prompt == "new prompt"
    assert model_cfg.max_context_tokens == 128_000
    assert model_cfg.compact_reserve_tokens == 8_000
    assert model_cfg.keep_recent_tokens == 12_000

    rt.headless = False
    rt.progress_every = 10
    rt.notifications = True
    assert opts.headless is False
    assert opts.progress_every == 10
    assert opts.notifications is True


def test_agent_runtime_from_configs_defaults(tmp_path: Path) -> None:
    from quartz.core.runtime import ModelConfig

    session = Session.create(tmp_path)
    kernel = FakeKernel(tmp_path)
    client = MagicMock()
    model_cfg = ModelConfig(
        provider_name="test",
        model="m",
        effort="low",
        system_prompt="sys",
        max_context_tokens=1000,
        compact_reserve_tokens=100,
        keep_recent_tokens=100,
    )
    session_st = SessionState(session=session)

    rt = AgentRuntime.from_configs(
        cwd=tmp_path,
        kernel=kernel,
        client=client,
        model_config=model_cfg,
        session_state=session_st,
    )
    assert rt.headless is False
    assert rt.progress_every == 0
    assert rt.notifications is True
    assert rt.verbose is False
    assert rt.pending_images == []


# --- from test_typed_boundaries.py ---

def test_typed_contract_modules_exist_and_expose_expected_types() -> None:
    from quartz.kernel.types import (
        BashJobInfo,
        HelperListResult,
        HostRpcParams,
        HostRpcResult,
        KernelRpcFrame,
    )
    from quartz.providers.types import (
        ChatMessage,
        CloudCodeEnvelope,
        CloudCodeModelInfo,
        CloudCodeRequestBody,
        ThinkingConfig,
        ToolCallAccumulator,
        ToolCallDict,
        ToolDef,
    )
    for td in (
        ChatMessage,
        ToolCallDict,
        ToolDef,
        ToolCallAccumulator,
        ThinkingConfig,
        CloudCodeModelInfo,
        CloudCodeRequestBody,
        CloudCodeEnvelope,
        KernelRpcFrame,
        BashJobInfo,
        HelperListResult,
        HostRpcParams,
        HostRpcResult,
    ):
        assert hasattr(td, "__annotations__"), f"{td} must be a TypedDict"


def test_completion_to_dict_matches_chat_message_contract() -> None:
    from quartz.providers.types import ChatMessage, ToolCallDict

    res = CompletionResult(
        text="Done",
        tool_calls=[
            ToolCall(
                id="tc-1",
                name="ipython",
                arguments='{"code": "1+1"}',
                meta={"thought_signature": "sig-abc"},
            )
        ],
        usage=Usage(input_tokens=10, output_tokens=5),
    )
    msg = _completion_to_dict(res)
    assert set(msg.keys()) <= set(get_type_hints(ChatMessage).keys())
    assert msg["role"] == "assistant"
    assert msg["content"] == "Done"
    tcs = msg["tool_calls"]
    assert len(tcs) == 1
    assert set(tcs[0].keys()) <= set(get_type_hints(ToolCallDict).keys())
    assert tcs[0]["thought_signature"] == "sig-abc"


def test_google_cloudcode_request_and_thinking_config_match_contracts() -> None:
    from quartz.providers.types import CloudCodeEnvelope, ThinkingConfig

    thinking = get_thinking_config("gemini-4-hydrogen", "gemini-4-hydrogen", "medium")
    assert thinking is not None
    assert set(thinking.keys()) <= set(get_type_hints(ThinkingConfig).keys())

    # Edge case: legacy/partial messages + malformed JSON args + extra unknown keys
    messages = [
        {"role": "system", "content": "You are helpful.", "extra_legacy": True},
        {"role": "user", "content": [{"type": "text", "text": "Hi"}, "not-a-dict"]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "ipython", "arguments": "not-json"}}
            ],
        },
        {"role": "tool", "tool_call_id": "1", "content": "ok"},
    ]
    envelope = build_cloudcode_request("gemini-4-hydrogen", "proj-1", messages, effort="low")
    assert set(envelope.keys()) == set(get_type_hints(CloudCodeEnvelope).keys())
    assert envelope["model"] == "gemini-4-hydrogen-low"
    assert len(envelope["request"]["contents"]) == 3


def test_google_unhappy_paths_malformed_sse_and_unselectable_models() -> None:
    assert parse_sse_payload({}, [0]) == []
    assert parse_sse_payload({"response": {"candidates": [{"content": {"parts": ["bad", {}]}}]}}, [0]) == []
    assert is_selectable_runtime_id("gemini-disabled", {}) is False
    assert is_selectable_runtime_id("gemini-x", {"disabled": True}) is False
    assert is_selectable_runtime_id("gemini-x", {"isInternal": True}) is False
    assert is_selectable_runtime_id("tab_complete", {}) is False
    assert is_selectable_runtime_id("gemini-image-gen", {}) is False
    assert is_selectable_runtime_id("gemini-4-hydrogen", {"displayName": "Gemini 4"}) is True


def test_kernel_client_helpers_match_typed_contract(tmp_path: Path) -> None:
    from quartz.kernel.types import HelperListResult

    kc = KernelClient(cwd=tmp_path)
    helpers = kc.list_helpers()
    assert set(helpers.keys()) == set(get_type_hints(HelperListResult).keys())


def test_hot_boundary_modules_minimize_untyped_dict_any() -> None:
    """Prevent untyped dict[str, Any] regression in our hardened hot boundaries."""
    root = Path(__file__).resolve().parents[2]
    budgets = {
        "src/quartz/core/loop.py": 4,
        "src/quartz/providers/google.py": 4,
        "src/quartz/kernel/client.py": 2,
    }
    for rel, limit in budgets.items():
        text = (root / rel).read_text(encoding="utf-8")
        count = len(re.findall(r"dict\[str,\s*Any\]", text))
        assert count <= limit, f"{rel} has {count} dict[str, Any] (budget <= {limit})"


# --- global size ratchet (one rule, tightens over time) ---

_CONTROL = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.Match)
# Modules may not grow past their current size; lower these as modules shrink.
_FILE_BUDGET: dict[str, int] = {
    "src/quartz/core/session.py": 684,
    "src/quartz/core/session_index.py": 815,
    "src/quartz/kernel/helpers.py": 985,
    "src/quartz/kernel/worker.py": 760,
    "src/quartz/mcp/client.py": 833,
    "src/quartz/providers/registry.py": 630,
    "src/quartz/storage/migrations.py": 543,
    "src/quartz/tui/render.py": 671,
    "src/quartz/tui/textual_dock.py": 810,
}
_DEFAULT_FILE_BUDGET = 500
_FUNCTION_BUDGET = 100
# Modules that were decomposed under a stricter 80-line function rule keep it:
# the global 100-line budget above is the default, these are pinned tighter.
_FUNCTION_MODULE_BUDGET: dict[str, int] = {
    "src/quartz/kernel/client.py": 80,
    "src/quartz/kernel/client_transport.py": 80,
    "src/quartz/providers/google.py": 80,
    "src/quartz/providers/google_catalog.py": 80,
    "src/quartz/providers/google_codec.py": 80,
    "src/quartz/tui/command_render.py": 80,
    "src/quartz/tui/command_modals.py": 80,
    "src/quartz/core/loop.py": 80,
    "src/quartz/core/loop_model.py": 80,
}
_FUNCTION_ALLOWLIST: dict[tuple[str, str], int] = {
    ("src/quartz/bootstrap.py", "build_runtime"): 189,
    ("src/quartz/cli/subcommands.py", "_handle_mcp_cli"): 143,
    ("src/quartz/auth/google.py", "login_google_interactive"): 124,
    ("src/quartz/core/session_index.py", "sync_dir"): 112,
}
_NESTING_BUDGET = 6
# Pre-existing deep functions; the ratchet forbids new ones but permits these.
_NESTING_ALLOWLIST: dict[tuple[str, str], int] = {
    ("src/quartz/kernel/actions.py", "classify_cell_actions"): 10,
    ("src/quartz/kernel/history.py", "_format_message_text"): 7,
    ("src/quartz/kernel/actions.py", "_classify_bash_command"): 7,
    ("src/quartz/core/turn.py", "_record_cell_meta"): 7,
}


def _nesting_depth(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Deepest statement-nesting in *fn* (`if`/`for`/`try`/...), elif arms included."""
    best = 0

    def visit(node: ast.AST, depth: int) -> None:
        nonlocal best
        best = max(best, depth)
        for child in ast.iter_child_nodes(node):
            visit(child, depth + 1 if isinstance(child, _CONTROL) else depth)

    for stmt in fn.body:
        visit(stmt, 1 if isinstance(stmt, _CONTROL) else 0)
    return best


def test_no_module_outgrows_its_line_budget() -> None:
    """No `src/quartz` module exceeds 500 lines unless pinned by its own budget."""
    offenders: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(SRC.parent).as_posix()
        budget = _FILE_BUDGET.get(rel, _DEFAULT_FILE_BUDGET)
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > budget:
            offenders.append(f"{rel} ({loc} LOC > {budget} budget)")
    assert offenders == [], f"Modules past their line budget: {offenders}"


def test_no_function_outgrows_its_line_budget() -> None:
    """Functions stay under 100 lines (80 in decomposed modules); pre-existing giants are pinned, not grown."""
    offenders: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(SRC.parent).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            span = (node.end_lineno or node.lineno) - node.lineno + 1
            budget = _FUNCTION_ALLOWLIST.get(
                (rel, node.name), _FUNCTION_MODULE_BUDGET.get(rel, _FUNCTION_BUDGET)
            )
            if span > budget:
                offenders.append(f"{rel}:{node.lineno} {node.name}() ({span} LOC > {budget} budget)")
    assert offenders == [], f"Functions past their line budget: {offenders}"


def test_no_function_nests_deeper_than_budget() -> None:
    """No new function nests past 6 statements deep; pre-existing ones are pinned."""
    offenders: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(SRC.parent).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            depth = _nesting_depth(node)
            budget = _NESTING_ALLOWLIST.get((rel, node.name), _NESTING_BUDGET)
            if depth > budget:
                offenders.append(
                    f"{rel}:{node.lineno} {node.name}() (nesting {depth} > {budget} budget)"
                )
    assert offenders == [], f"Functions past their nesting budget: {offenders}"
