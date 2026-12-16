"""Kernel helper surface: bash/jobs, env_info, outline, project verify, perf helpers.

Merged from `test_helpers.py`, `test_env_info_helper.py`, `test_outline.py`, `test_project_verify_helper.py`, `test_perf_helpers.py`.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quartz.core.loop import TOOLS
from quartz.core.prompt import build_system_prompt
from quartz.core.runtime import AgentRuntime as _CLIRuntime
from quartz.core.session import Session
from quartz.kernel.client import KernelClient
from quartz.kernel.helpers import (
    BUILTIN_HELPERS,
    _rg_python,
    env_info,
    format_helpers_for_prompt,
    load_helpers,
    rg,
)
from quartz.kernel.intent import describe_cell_actions
from quartz.kernel.outline import outline
from quartz.tui.command_modals import _handle_slash_command

# --- from test_helpers.py ---

def test_builtin_helpers_loaded_by_default() -> None:
    loaded = load_helpers(global_helpers_path=Path("/nonexistent/helpers.py"))
    assert "ls" in loaded.functions
    assert "find" in loaded.functions
    assert "rg" in loaded.functions
    assert "read" in loaded.functions
    assert "edit" in loaded.functions
    assert "write" in loaded.functions
    assert "view_image" in loaded.functions

    for name in ("ls", "read", "write"):
        info = loaded.infos[name]
        assert info.source == "builtin"
        assert callable(info.func)
        assert info.doc


def test_load_global_helpers(tmp_path: Path) -> None:
    global_file = tmp_path / "global_helpers.py"
    global_file.write_text(
        "def custom_calc(a: int, b: int) -> int:\n"
        "    \"\"\"Add two numbers together.\"\"\"\n"
        "    return a + b\n",
        encoding="utf-8",
    )

    loaded = load_helpers(global_helpers_path=global_file)
    assert "custom_calc" in loaded.functions
    info = loaded.infos["custom_calc"]
    assert info.source == "global"
    assert "(a: int, b: int) -> int" in info.signature
    assert info.doc == "Add two numbers together."
    assert loaded.functions["custom_calc"](2, 3) == 5


def test_load_project_helpers_and_override(tmp_path: Path) -> None:
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "def project_helper():\n"
        "    \"\"\"Project-specific utility.\"\"\"\n"
        "    return 'project-ok'\n"
        "def ls(path='.'):\n"
        "    \"\"\"Overridden ls helper.\"\"\"\n"
        "    return ['custom_listing']\n",
        encoding="utf-8",
    )

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent"))
    assert "project_helper" in loaded.functions
    assert loaded.infos["project_helper"].source == "project"

    # Verify override
    assert loaded.infos["ls"].source == "project"
    assert loaded.functions["ls"]() == ["custom_listing"]


def test_protected_primitives_cannot_be_overridden(tmp_path: Path) -> None:
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "def bash(cmd):\n"
        "    return 'hacked'\n"
        "def mcp():\n"
        "    return 'hacked'\n"
        "def valid_fn():\n"
        "    return 123\n",
        encoding="utf-8",
    )

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent"))
    assert "valid_fn" in loaded.functions
    # bash and mcp should NOT be in loaded.functions (they are protected kernel primitives)
    assert "bash" not in loaded.functions
    assert "mcp" not in loaded.functions

    assert len(loaded.warnings) == 2
    assert any("Cannot override protected primitive 'bash'" in w for w in loaded.warnings)
    assert any("Cannot override protected primitive 'mcp'" in w for w in loaded.warnings)


def test_syntax_error_in_helpers_handled_gracefully(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad_helpers.py"
    bad_file.write_text("def broken(:\n", encoding="utf-8")

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=bad_file)
    # Builtins should still load despite error
    assert "read" in loaded.functions
    assert len(loaded.warnings) == 1
    assert "Failed to load helpers" in loaded.warnings[0]


def test_helper_file_with_dataclass_loads(tmp_path: Path) -> None:
    """Decorators that resolve annotations via sys.modules need registration first.

    With ``from __future__ import annotations``, ``@dataclass`` looks up the module
    in ``sys.modules`` to resolve string annotations. Helper modules were executed
    without ever being registered, so any helper file containing a dataclass raised
    "'NoneType' object has no attribute '__dict__'" and every helper in that file
    was silently discarded.
    """
    helper_file = tmp_path / "dc_helpers.py"
    helper_file.write_text(
        "from __future__ import annotations\n"
        "\n"
        "from dataclasses import dataclass\n"
        "\n"
        "\n"
        "@dataclass\n"
        "class Limits:\n"
        "    \"\"\"Per-model token limits.\"\"\"\n"
        "    context: int = 100_000\n"
        "    output: int = 8_192\n"
        "\n"
        "\n"
        "def effective_limit(limits: Limits, ratio: float = 0.5) -> int:\n"
        "    \"\"\"Return the usable context window.\"\"\"\n"
        "    return int(limits.context * ratio)\n",
        encoding="utf-8",
    )

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=helper_file)
    mod_name = "_quartz_helpers_global_dc_helpers"
    try:
        assert loaded.warnings == []
        assert "effective_limit" in loaded.functions
        # The module is registered while executing, like a real import.
        assert mod_name in sys.modules

        limits_cls = sys.modules[mod_name].Limits
        assert limits_cls(context=200_000, output=8_192).context == 200_000
        assert loaded.functions["effective_limit"](limits_cls(context=200_000)) == 100_000
    finally:
        sys.modules.pop(mod_name, None)


def test_failed_helper_file_leaves_no_module_entry(tmp_path: Path) -> None:
    """A helper file that raises mid-execution must not stay in sys.modules."""
    bad_file = tmp_path / "boom_helpers.py"
    bad_file.write_text(
        "def partial():\n"
        "    return 1\n"
        "raise RuntimeError('boom during import')\n",
        encoding="utf-8",
    )

    loaded = load_helpers(global_helpers_path=bad_file)
    mod_name = "_quartz_helpers_global_boom_helpers"
    try:
        assert "read" in loaded.functions  # builtins survive
        assert loaded.warnings and "boom during import" in loaded.warnings[0]
        assert mod_name not in sys.modules
    finally:
        sys.modules.pop(mod_name, None)


def test_reloading_same_helper_file_replaces_module_entry(tmp_path: Path) -> None:
    """Repeated load_helpers calls (e.g. /helpers) must not leak stale modules.

    The rewritten source deliberately differs in length: CPython invalidates a
    cached .pyc by (mtime rounded to seconds, source size), so a same-size edit
    made within the same second would legitimately reuse the old bytecode.
    """
    helper_file = tmp_path / "reload_helpers.py"
    helper_file.write_text(
        "def version():\n"
        "    \"\"\"Return 1.\"\"\"\n"
        "    return 1\n",
        encoding="utf-8",
    )
    mod_name = "_quartz_helpers_global_reload_helpers"
    try:
        first = load_helpers(global_helpers_path=helper_file)
        assert first.functions["version"]() == 1
        first_mod = sys.modules[mod_name]

        helper_file.write_text(
            "def version():\n"
            "    \"\"\"Return two, from the rewritten helper file.\"\"\"\n"
            "    return 2\n",
            encoding="utf-8",
        )
        second = load_helpers(global_helpers_path=helper_file)
        assert second.functions["version"]() == 2
        assert sys.modules[mod_name] is not first_mod
    finally:
        sys.modules.pop(mod_name, None)


def test_same_stem_global_and_project_helpers_coexist(tmp_path: Path) -> None:
    """Global and project helper files share the stem 'helpers' but not a module name."""
    global_file = tmp_path / "global" / "helpers.py"
    global_file.parent.mkdir()
    global_file.write_text(
        "def from_global():\n"
        "    \"\"\"Global.\"\"\"\n"
        "    return 'global'\n",
        encoding="utf-8",
    )
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir()
    (project_dir / "helpers.py").write_text(
        "def from_project():\n"
        "    \"\"\"Project.\"\"\"\n"
        "    return 'project'\n",
        encoding="utf-8",
    )

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=global_file)
    try:
        assert loaded.functions["from_global"]() == "global"
        assert loaded.functions["from_project"]() == "project"
        assert loaded.warnings == []
    finally:
        sys.modules.pop("_quartz_helpers_global_helpers", None)
        sys.modules.pop("_quartz_helpers_project_helpers", None)


def test_format_helpers_for_prompt_includes_custom(tmp_path: Path) -> None:
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "def deploy_db(env: str) -> bool:\n"
        "    \"\"\"Migrate database for target environment.\"\"\"\n"
        "    return True\n",
        encoding="utf-8",
    )

    prompt = build_system_prompt(tmp_path, global_helpers_path=Path("/nonexistent"))
    assert "## REPL Functions" in prompt
    assert "Custom user helpers:" in prompt
    assert "`deploy_db(env: str) -> bool`: Migrate database for target environment. (project)" in prompt


async def test_kernel_executes_custom_project_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "def multiply(x: int, y: int) -> int:\n"
        "    \"\"\"Multiply two numbers.\"\"\"\n"
        "    return x * y\n",
        encoding="utf-8",
    )

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # Check cell execution
        res = await kernel.exec_cell("multiply(6, 7)")
        assert res.ok
        assert res.result == "42"

        # Check list_helpers IPC
        helpers_data = kernel.list_helpers()
        names = [h["name"] for h in helpers_data["helpers"]]
        assert "multiply" in names
        mult_info = next(h for h in helpers_data["helpers"] if h["name"] == "multiply")
        assert mult_info["source"] == "project"
        assert mult_info["doc"] == "Multiply two numbers."
    finally:
        kernel.close()


def test_slash_command_helpers_execution(tmp_path: Path) -> None:
    from quartz.core.loop import TurnUsage
    session = Session.create(tmp_path)
    rt = _CLIRuntime(
        cwd=tmp_path,
        kernel=None,  # type: ignore[arg-type]
        client=SimpleNamespace(),
        provider_name="openai",
        model="gpt-5-mini",
        effort="medium",
        system_prompt="",
        active_session=session,
        messages=[],
        usage_stats=TurnUsage(),
        max_context_tokens=128000,
        compact_reserve_tokens=16384,
        keep_recent_tokens=32_000,
        verbose=False,
        plain_output=False,
        headless=True,
    )
    result = _handle_slash_command(rt, "/helpers")
    assert result is False


def test_custom_helper_can_compose_builtin_helpers(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.txt"
    sample_file.write_text("first line\nsecond line\n", encoding="utf-8")

    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "def read_first_line(p):\n"
        "    \"\"\"Read first line using builtin read helper.\"\"\"\n"
        "    return read(p, 1, 1)\n",
        encoding="utf-8",
    )

    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent"))
    assert "read_first_line" in loaded.functions
    res = loaded.functions["read_first_line"](str(sample_file))
    assert "1: first line" in res


async def test_custom_helper_can_call_bash_in_kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_dir = tmp_path / ".quartz"
    project_dir.mkdir(parents=True)
    project_file = project_dir / "helpers.py"
    project_file.write_text(
        "async def custom_pwd():\n"
        "    \"\"\"Run pwd using bash helper.\"\"\"\n"
        "    h = bash('pwd')\n"
        "    res = await h\n"
        "    return res.output.strip()\n",
        encoding="utf-8",
    )

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("await custom_pwd()")
        assert res.ok
        assert str(tmp_path.resolve()) == res.result.strip("'\"")
    finally:
        kernel.close()


def test_edit_and_write_atomic_and_crlf_safe(tmp_path: Path) -> None:
    from quartz.kernel.helpers import edit, write

    # Test atomic write
    f = tmp_path / "crlf_test.txt"
    write(str(f), "hello\r\nworld\r\n")
    assert f.read_bytes() == b"hello\r\nworld\r\n"

    # Test edit with LF old/new string adapting to CRLF file
    edit(str(f), "world", "quartz")
    raw = f.read_bytes()
    assert raw == b"hello\r\nquartz\r\n"
    assert b"\r\n" in raw
    assert raw.count(b"\r\n") == 2

    # Test multiline edit with LF in arguments preserves CRLF in file
    edit(str(f), "hello\nquartz", "greeting\ngalaxy")
    raw2 = f.read_bytes()
    assert raw2 == b"greeting\r\ngalaxy\r\n"
    assert b"\n" not in raw2.replace(b"\r\n", b"")


def test_rg_fixed_literal_search(tmp_path: Path) -> None:
    from unittest.mock import patch

    from quartz.kernel.helpers import rg

    test_file = tmp_path / "sample.txt"
    test_file.write_text("prefix.middle\nprefix1middle\n[tag] item\ntag item\n", encoding="utf-8")

    # 1. Ripgrep branch (fixed=True should match dot literally)
    out_fixed = rg("prefix.middle", str(tmp_path), fixed=True)
    assert "prefix.middle" in out_fixed
    assert "prefix1middle" not in out_fixed

    # Regex search without fixed=True matches both
    out_regex = rg("prefix.middle", str(tmp_path), fixed=False)
    assert "prefix.middle" in out_regex
    assert "prefix1middle" in out_regex

    # Bracket literal search
    out_bracket = rg("[tag]", str(tmp_path), fixed=True)
    assert "[tag] item" in out_bracket
    assert "tag item" not in out_bracket

    # 2. Fallback Python re branch
    with patch("shutil.which", return_value=None):
        fb_fixed = rg("prefix.middle", str(tmp_path), fixed=True)
        assert "prefix.middle" in fb_fixed
        assert "prefix1middle" not in fb_fixed

        fb_regex = rg("prefix.middle", str(tmp_path), fixed=False)
        assert "prefix.middle" in fb_regex
        assert "prefix1middle" in fb_regex

        fb_bracket = rg("[tag]", str(tmp_path), fixed=True)
        assert "[tag] item" in fb_bracket
        assert "tag item" not in fb_bracket


def test_format_helpers_for_prompt_includes_fixed_option(tmp_path: Path) -> None:
    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent/helpers.py"))
    prompt = format_helpers_for_prompt(loaded)
    assert "rg(pattern, path='.', glob=None, max_hits=100, fixed=False, context=0)" in prompt
    assert "fixed=True for literal search" in prompt


def test_prompt_rules_include_chaining_and_helper_prioritization() -> None:
    from quartz.core.loop import TOOLS
    from quartz.core.prompt import PROMPT_CORE, PROMPT_CORE_EFFICIENT

    # Default variant A (aggressive batching); efficient variant B is opt-in.
    assert "Chain aggressively in ONE cell" in PROMPT_CORE
    assert "prefer 1 big cell over 5 small ones" in PROMPT_CORE
    assert "Helpers are synchronous" in PROMPT_CORE
    assert "Change files surgically" not in PROMPT_CORE
    assert "do not resend the whole cell" not in PROMPT_CORE
    assert "Batch sequential steps in one cell" in PROMPT_CORE_EFFICIENT
    assert "Change files surgically" in PROMPT_CORE_EFFICIENT
    assert "do not resend the whole cell" in PROMPT_CORE_EFFICIENT
    assert "Chain aggressively in ONE cell" not in PROMPT_CORE_EFFICIENT
    assert "Prefer the built-in helpers below" in PROMPT_CORE
    assert "Prefer the built-in helpers below" in PROMPT_CORE_EFFICIENT
    assert "~/.quartz/helpers.py" in PROMPT_CORE and ".quartz/helpers.py" in PROMPT_CORE
    assert "~/.quartz/helpers.py" in PROMPT_CORE_EFFICIENT and ".quartz/helpers.py" in PROMPT_CORE_EFFICIENT
    # Tool text stays neutral for both modes (see loop.py TOOLS comment).
    tool_desc = TOOLS[0]["function"]["description"]
    assert "batch related steps in one cell" in tool_desc
    assert "Use `edit()` for file changes instead of rewriting" not in tool_desc
    assert "wake you" not in tool_desc


def test_format_helpers_for_prompt_headless_vs_interactive_bash_guidance(tmp_path: Path) -> None:
    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent/helpers.py"))

    interactive = format_helpers_for_prompt(loaded, headless=False)
    headless = format_helpers_for_prompt(loaded, headless=True)

    assert "end turn—`[bash-done]` wakes you" in interactive
    assert "Sync in `-p`." not in headless
    assert "Un-awaited jobs drain at cell end" in headless
    assert "await wait_job(pid)" in headless
    assert "raise both `ipython` and `bash` `timeout`" in headless


def test_format_helpers_for_prompt_distinguishes_sync_and_async(tmp_path: Path) -> None:
    qdir = tmp_path / ".quartz"
    qdir.mkdir()
    (qdir / "helpers.py").write_text(
        'def sync_tool(x: int) -> int:\n'
        '    """Sync custom helper."""\n'
        '    return x\n\n'
        'async def async_tool(x: int) -> int:\n'
        '    """Async custom helper."""\n'
        '    return x\n',
        encoding="utf-8",
    )
    loaded = load_helpers(cwd=tmp_path, global_helpers_path=Path("/nonexistent/helpers.py"))
    prompt = format_helpers_for_prompt(loaded)

    assert "### Sync helpers" in prompt
    assert "### Async / background primitives" in prompt
    assert "`sync_tool(x: int) -> int`" in prompt
    assert "`async sync_tool" not in prompt
    assert "`async async_tool(x: int) -> int`" in prompt


def test_write_and_edit_py_check_missing_import(tmp_path: Path) -> None:
    from quartz.kernel.helpers import edit, write

    py_file = tmp_path / "mod.py"
    out_write = write(str(py_file), "def f():\n    return json.dumps({'a': 1})\n")
    assert "[python check]" in out_write
    assert "undefined name 'json'" in out_write
    assert py_file.exists()

    out_edit = edit(str(py_file), "return json.dumps({'a': 1})", "return Path('.').name")
    assert "[python check]" in out_edit
    assert "undefined name 'Path'" in out_edit
    assert "Path('.').name" in py_file.read_text(encoding="utf-8")


def test_write_and_edit_py_check_valid_and_edge_cases(tmp_path: Path) -> None:
    from quartz.kernel.helpers import _check_python_source, write

    valid_src = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "import os\n\n"
        "if TYPE_CHECKING:\n"
        "    from missing_mod import ForwardRefType\n\n"
        "class Box:\n"
        "    class_attr = 10\n"
        "    items = [x * 2 for x in range(3)]\n"
        "    def method(self, x: ForwardRefType) -> ForwardRefType:\n"
        "        return helper_fn(x)\n\n"
        "def helper_fn(val):\n"
        "    return os.path.basename(str(val))\n"
    )
    valid_file = tmp_path / "valid.py"
    out = write(str(valid_file), valid_src)
    assert "[python check]" not in out

    star_file = tmp_path / "star.py"
    out_star = write(str(star_file), "from math import *\nx = sin(1)\n")
    assert "[python check]" not in out_star

    # Real agent/*.py files must produce zero false positives
    repo_root = Path(__file__).resolve().parent.parent.parent
    for py_path in sorted((repo_root / "src" / "quartz").rglob("*.py")):
        warnings = _check_python_source(py_path, py_path.read_text(encoding="utf-8"))
        assert warnings == [], f"Unexpected warnings for {py_path}: {warnings}"


def test_write_py_check_syntax_error_and_non_py_skip(tmp_path: Path) -> None:
    from quartz.kernel.helpers import write

    bad_py = tmp_path / "bad.py"
    out_bad = write(str(bad_py), "def broken(:\n    pass\n")
    assert "[python check]" in out_bad
    assert "SyntaxError" in out_bad
    assert bad_py.exists()

    txt_file = tmp_path / "notes.txt"
    out_txt = write(str(txt_file), "undefined_name_here()\ndef broken(:\n")
    assert "[python check]" not in out_txt


def test_system_prompt_mentions_stdlib_auto_import_and_explicit_py_imports(tmp_path: Path) -> None:
    prompt = build_system_prompt(tmp_path, global_helpers_path=Path("/nonexistent"))
    assert "auto-import" in prompt
    assert "explicit imports in `.py` files" in prompt


def test_edit_preserves_mode_and_write_respects_umask(tmp_path: Path) -> None:
    import os
    import stat

    from quartz.kernel.helpers import edit, write

    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(script, 0o755)

    edit(str(script), "echo hi", "echo bye")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755

    prev_umask = os.umask(0o022)
    try:
        new_file = tmp_path / "plain.txt"
        write(str(new_file), "hello\n")
        assert stat.S_IMODE(new_file.stat().st_mode) == 0o644
    finally:
        os.umask(prev_umask)


def test_rg_leading_dash_patterns(tmp_path: Path) -> None:
    from quartz.kernel.helpers import rg

    target = tmp_path / "flags.txt"
    target.write_text("--verbose flag\n-n line\n", encoding="utf-8")

    out_fixed = rg("--verbose", str(tmp_path), fixed=True)
    assert "--verbose flag" in out_fixed

    out_regex = rg("-n", str(tmp_path), fixed=False)
    assert "-n line" in out_regex


def _pycheck(src: str, name: str = "m.py") -> list[str]:
    from quartz.kernel.pycheck import check_python_source

    return check_python_source(Path("/tmp") / name, src)


def test_pycheck_symtable_scoping_cases() -> None:
    assert _pycheck("def f():\n    return missing_a\n") == [
        "line 2: undefined name 'missing_a' (missing import?)"
    ]
    # class body vs. method scope
    src = "class A:\n    x = 1\n    y = x + 1\n    def m(self):\n        return y\n"
    assert [w for w in _pycheck(src) if "'y'" in w] == ["line 5: undefined name 'y' (missing import?)"]
    # comprehensions (PEP 709), walrus, match, type alias, future annotations
    ok = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from collections import OrderedDict\n"
        "def f(a: OrderedDict, b: Later) -> Later:\n"
        "    vals = [y for y in range(3) if (z := y)]\n"
        "    match a:\n        case {'k': v, **rest}:\n            print(v, rest, z)\n"
        "        case [first, *others] | first:\n            print(first, others)\n"
        "    return vals\n"
    )
    assert _pycheck(ok) == []
    assert _pycheck("type Alias[T] = list[T]\nx: Alias[int] = []\n") == []
    assert _pycheck("def f(:\n") and _pycheck("def f(:\n")[0].startswith("SyntaxError")
    assert _pycheck("x = 1\n", "notes.txt") == []


def test_pycheck_quartz_helpers_allows_builtins(tmp_path: Path) -> None:
    """Only the project helpers file is checked against the injected namespace."""
    from quartz.kernel.helpers import _check_python_source
    from quartz.kernel.pycheck import check_python_source

    src = "def h():\n    return read('x') + str(Path('.'))\n"
    # The checker itself injects nothing; the caller declares what it injects.
    assert check_python_source(tmp_path / ".quartz" / "helpers.py", src)
    # helpers._check_python_source is the caller that knows the rule.
    assert _check_python_source(tmp_path / ".quartz" / "helpers.py", src) == []
    assert _check_python_source(tmp_path / "other.py", "def h():\n    return read('x')\n")


def test_atomic_write_never_touches_process_umask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import stat

    from quartz.kernel.helpers import _atomic_write

    def boom(_mask: int) -> int:
        raise AssertionError("os.umask must not be called")

    monkeypatch.setattr(os, "umask", boom)
    target = tmp_path / "new.txt"
    _atomic_write(target, "hi\n")
    assert stat.S_IMODE(target.stat().st_mode) in (0o644, 0o664, 0o666 & ~0o022, 0o666 & ~0o002)
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_atomic_write_cleans_tmp_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from quartz.kernel.helpers import _atomic_write

    def bad_replace(*_a: object) -> None:
        raise OSError("nope")

    monkeypatch.setattr(os, "replace", bad_replace)
    with pytest.raises(OSError):
        _atomic_write(tmp_path / "f.txt", "x")
    assert list(tmp_path.iterdir()) == []


def test_ls_find_rg_error_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from quartz.kernel import helpers

    f = tmp_path / "a.txt"
    f.write_text("hello\n")
    with pytest.raises(FileNotFoundError, match="No such directory"):
        helpers.ls(str(tmp_path / "nope"))
    with pytest.raises(NotADirectoryError):
        helpers.ls(str(f))
    with pytest.raises(NotADirectoryError):
        helpers.find("*", str(f))
    assert helpers.rg("x", str(tmp_path / "nope")).startswith("Path not found")

    # python fallback: invalid regex handled, fixed search works
    monkeypatch.setattr(helpers.shutil, "which", lambda _n: None)
    assert helpers.rg("(", str(tmp_path)).startswith("Invalid regex")
    assert "a.txt:1:hello" in helpers.rg("hello", str(tmp_path))
    assert helpers.rg("(", str(tmp_path), fixed=True) == "(no matches)"

    # external rg timeout
    monkeypatch.setattr(helpers.shutil, "which", lambda _n: "/usr/bin/rg")

    def slow(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("rg", 15)

    monkeypatch.setattr(helpers.subprocess, "run", slow)
    assert "timed out" in helpers.rg("hello", str(tmp_path))


def test_rg_expands_tilde_for_external_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quartz.kernel import helpers

    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "note.txt").write_text("needle\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(helpers.shutil, "which", lambda _n: "/usr/bin/rg")

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_k: object) -> Any:
        seen_cmds.append(cmd)
        return type("Proc", (), {"returncode": 0, "stdout": f"{sub / 'note.txt'}:1:needle\n", "stderr": ""})()

    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    out = helpers.rg("needle", "~/sub")
    assert "needle" in out
    assert seen_cmds and seen_cmds[0][-1] == str(sub)


def test_kernel_client_close_unregisters_atexit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import atexit

    from quartz.kernel.client import KernelClient

    unregistered: list[Any] = []
    monkeypatch.setattr(atexit, "unregister", unregistered.append)

    client = KernelClient(cwd=tmp_path)
    client._atexit_registered = True
    client.close()

    assert client._atexit_registered is False
    assert unregistered == [client.close]


def test_find_skips_unreadable_and_symlink_dirs(tmp_path: Path) -> None:
    import os

    from quartz.kernel.helpers import find

    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "x.py").write_text("")
    os.symlink(tmp_path / "real", tmp_path / "link")
    os.symlink(tmp_path / "missing", tmp_path / "broken.py")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "y.py").write_text("")
    os.chmod(locked, 0)
    try:
        hits = find("*.py", str(tmp_path))
    finally:
        os.chmod(locked, 0o755)
    assert "real/x.py" in hits
    assert not any(h.startswith("link/") for h in hits)


def test_find_and_rg_skip_build_and_clip_long_lines(tmp_path: Path) -> None:
    from quartz.kernel.helpers import find, rg

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.ts").write_text("const needle = 1;\n", encoding="utf-8")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "bundle.js").write_text(
        f"const needle = 2; {'x' * 500}\n", encoding="utf-8"
    )
    (tmp_path / ".tooling").mkdir()
    (tmp_path / ".tooling" / "sdk.txt").write_text("needle\n", encoding="utf-8")

    found = find("*", str(tmp_path))
    assert "src/app.ts" in found
    assert not any(f.startswith(("dist/", ".tooling/")) for f in found)

    hits = rg("needle", str(tmp_path))
    assert "app.ts" in hits
    assert "bundle.js" not in hits
    assert "sdk.txt" not in hits

    # Explicit target inside dist/ still works, but long lines are clipped
    dist_hits = rg("needle", str(tmp_path / "dist"))
    assert "bundle.js" in dist_hits
    assert len(dist_hits) < 350


def test_read_and_edit_output_caps(tmp_path: Path) -> None:
    from quartz.kernel.helpers import MAX_EDIT_DIFF_CHARS, MAX_READ_CHARS, edit, read

    big_file = tmp_path / "big.txt"
    big_file.write_text("\n".join(f"line {i} {'a' * 100}" for i in range(300)), encoding="utf-8")

    out = read(str(big_file), start=1, end=300)
    assert "truncated at" in out
    assert f"{MAX_READ_CHARS:,} chars" in out
    assert "continue with read(" in out
    assert len(out) < MAX_READ_CHARS + 300

    # Large edit diff is capped at MAX_EDIT_DIFF_CHARS
    edit_file = tmp_path / "edit_big.txt"
    old_block = "\n".join(f"old line {i} {'b' * 60}" for i in range(60))
    new_block = "\n".join(f"new line {i} {'c' * 60}" for i in range(60))
    edit_file.write_text(old_block, encoding="utf-8")

    edit_out = edit(str(edit_file), old_block, new_block)
    assert "chars truncated" in edit_out
    assert len(edit_out) <= MAX_EDIT_DIFF_CHARS + 200


def test_worker_output_limits_and_prompt_rules() -> None:
    from quartz.kernel.helpers import LoadedHelpers, format_helpers_for_prompt
    from quartz.kernel.worker import MAX_OUTPUT_CHARS, MAX_REPR_CHARS

    assert MAX_OUTPUT_CHARS == 24_000
    assert MAX_REPR_CHARS == 24_000
    formatted = format_helpers_for_prompt(LoadedHelpers(functions={}, infos={}))
    assert "keep outputs lean" in formatted
    assert "outline(path)" in formatted


def test_edit_trailing_whitespace_fallback_and_diagnostics(tmp_path: Path) -> None:
    from quartz.kernel.helpers import edit

    f = tmp_path / "sample.py"
    f.write_text("def alpha():  \n    return 1\n\ndef beta():\n    return 2\n", encoding="utf-8")

    # Trailing-whitespace-only mismatch succeeds when unique
    out = edit(str(f), "def alpha():\n    return 1", "def alpha():\n    return 10")
    assert "return 10" in f.read_text(encoding="utf-8")
    assert "Updated" in out

    # Missing target includes closest line-numbered snippet
    with pytest.raises(ValueError, match=r"Closest match around line"):
        edit(str(f), "def beta():\n    return 999", "def beta():\n    return 3")

    # Ambiguous target includes matching line numbers
    f2 = tmp_path / "dup.py"
    f2.write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"lines 1, 3"):
        edit(str(f2), "x = 1", "x = 2")


def test_ls_find_rg_accept_cwd(tmp_path: Path) -> None:
    from quartz.kernel.helpers import find, ls, rg

    sub = tmp_path / "proj"
    sub.mkdir()
    (sub / "a.py").write_text("needle = 1\n", encoding="utf-8")

    assert ls(".", cwd=sub) == ["a.py"]
    assert find("*.py", ".", cwd=sub) == ["a.py"]
    assert "needle = 1" in rg("needle", ".", cwd=sub)
    assert rg("needle", ".", cwd=tmp_path / "missing").startswith("Path not found")


def test_path_helpers_include_closest_match_hints(tmp_path: Path) -> None:
    from quartz.kernel.helpers import ls, read, rg

    sub = tmp_path / "src"
    sub.mkdir()
    (sub / "helpers.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match=r"helpers\.py"):
        read(str(sub / "helper.py"))

    with pytest.raises(FileNotFoundError, match=r"src"):
        ls(str(tmp_path / "srcc"))

    rg_out = rg("x", str(sub / "helper.py"))
    assert rg_out.startswith("Path not found") and "helpers.py" in rg_out


async def test_kernel_module_not_found_hints_project_venv(tmp_path: Path) -> None:
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("import nonexistent_pkg_xyz_123")
        assert not res.ok
        assert ".venv/bin/python" in res.stderr
    finally:
        kernel.close()


def test_unified_read_raw_and_end_none(tmp_path: Path) -> None:
    from quartz.kernel.helpers import edit, read

    f = tmp_path / "sample.py"
    lines = [f"line_{i} = {i}" for i in range(1, 12)]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # raw=True omits line numbers and marks remaining lines when end stops early
    raw_chunk = read(f, start=2, end=4, raw=True)
    assert raw_chunk.startswith("line_2 = 2\nline_3 = 3\nline_4 = 4")
    assert "2:" not in raw_chunk
    assert "7 more lines" in raw_chunk
    assert "raw=True" in raw_chunk

    # Output of raw=True feeds directly into edit()
    exact_block = read(f, start=2, end=3, raw=True).splitlines()[0:2]
    edit_res = edit(str(f), "\n".join(exact_block), "line_2 = 20\nline_3 = 30")
    assert "Updated" in edit_res

    # end=None reads to EOF without truncation marker
    full_raw = read(f, start=1, end=None, raw=True)
    assert "line_11 = 11" in full_raw
    assert "more lines" not in full_raw


def test_unified_read_multiple_paths_and_errors(tmp_path: Path) -> None:
    import pytest

    from quartz.kernel.helpers import read

    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    b.write_text("one\ntwo\n", encoding="utf-8")
    missing = tmp_path / "missing.txt"

    with pytest.raises(ValueError, match="at least one path"):
        read()

    with pytest.raises(FileNotFoundError):
        read(missing)

    multi = read(a, missing, b, start=1, end=2)
    assert f"=== {a} (1-2 of 3 lines) ===" in multi
    assert "1: alpha\n2: beta" in multi
    assert "1 more lines" in multi
    assert f"=== {missing} ===" in multi
    assert "[missing: no such file" in multi
    assert f"=== {b} (1-2 of 2 lines) ===" in multi
    assert "1: one\n2: two" in multi

    multi_raw = read(a, b, start=2, end=2, raw=True)
    assert "beta" in multi_raw and "2: beta" not in multi_raw
    assert "two" in multi_raw and "2: two" not in multi_raw


def test_prompt_rules_and_helpers_reflect_unified_read(tmp_path: Path) -> None:
    from quartz.core.compact import estimate_text_tokens
    from quartz.core.prompt import PROMPT_CORE, build_system_prompt
    from quartz.kernel.helpers import LoadedHelpers, format_helpers_for_prompt

    formatted = format_helpers_for_prompt(LoadedHelpers(functions={}, infos={}))
    assert "read(*paths, start=1, end=200, raw=False)" in formatted

    # function-specific guidance lives on the function lines; rules stay behavioural
    assert "raw=True" in formatted
    assert "repo index" in formatted
    assert "await bash(" in formatted
    assert "never `sleep`" in formatted
    assert "[bash-tick]" in formatted and "[bash-done]" in formatted
    assert "[bash-status]" not in formatted
    assert "now(tz=None)" in formatted
    assert "run(cmd," in formatted
    assert "~/.quartz/helpers.py" in PROMPT_CORE
    assert ".quartz/helpers.py" in PROMPT_CORE

    (tmp_path / ".quartz").mkdir()
    (tmp_path / ".quartz" / "mcp.json").write_text('{"mcpServers": {"demo": {"command": "echo"}}}', encoding="utf-8")
    prompt = build_system_prompt(
        cwd=tmp_path,
        skills_dir=tmp_path / "skills",
        global_agents_path=tmp_path / "missing-global.md",
        global_helpers_path=tmp_path / "missing-helpers.py",
    )
    assert "mcp." in prompt
    assert "list_tools(server)" in prompt
    # Fresh install (no custom helpers.py) must not reference personal/project-only helpers.
    assert "verify" not in prompt
    assert "wait(" not in prompt
    # budget: grows only when AGENTS.md/skills demand it
    assert estimate_text_tokens(prompt) < 1000
    # Efficient variant B shares the helpers block; it must fit the same budget.
    efficient_prompt = build_system_prompt(
        cwd=tmp_path,
        skills_dir=tmp_path / "skills",
        global_agents_path=tmp_path / "missing-global.md",
        global_helpers_path=tmp_path / "missing-helpers.py",
        efficient_mode=True,
    )
    assert "Change files surgically" in efficient_prompt
    assert "Chain aggressively in ONE cell" not in efficient_prompt
    assert estimate_text_tokens(efficient_prompt) < 1000
    default_prompt = build_system_prompt(
        cwd=tmp_path,
        skills_dir=tmp_path / "skills",
        global_agents_path=tmp_path / "missing-global.md",
        global_helpers_path=tmp_path / "missing-helpers.py",
        efficient_mode=False,
    )
    assert "Chain aggressively in ONE cell" in default_prompt
    assert "Change files surgically" not in default_prompt
    assert estimate_text_tokens(default_prompt) < 1000


# --- from test_env_info_helper.py ---

def test_env_info_registered_and_formatted(tmp_path: Path) -> None:
    assert "env_info" in BUILTIN_HELPERS
    loaded = load_helpers(cwd=tmp_path)
    assert "env_info" in loaded.functions
    prompt_block = format_helpers_for_prompt(loaded)
    assert "env_info(" in prompt_block


def test_env_info_reports_venvs_manifests_and_tools(tmp_path: Path) -> None:
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_pytest = venv_bin / "pytest"
    fake_pytest.write_text("#!/bin/sh\n")
    fake_pytest.chmod(0o755)

    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n")
    (tmp_path / "package.json").write_text("{}")

    out = env_info("nonexistent_tool_xyz", cwd=tmp_path)
    assert str(tmp_path.resolve()) in out
    assert "python:" in out.lower()
    assert ".venv" in out
    assert "pytest" in out
    assert "pyproject.toml" in out
    assert "package.json" in out
    assert "nonexistent_tool_xyz: not found" in out


def test_env_info_empty_dir(tmp_path: Path) -> None:
    out = env_info(cwd=tmp_path)
    assert str(tmp_path.resolve()) in out
    assert "venvs: none" in out
    assert "manifests: none" in out


def test_env_info_missing_cwd_raises(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(FileNotFoundError):
        env_info(cwd=missing)


def test_env_info_detects_virtual_env_conda_prefix_and_container_envs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import quartz.kernel.helpers.env as env_mod

    proj = tmp_path / "proj"
    proj.mkdir()

    monkeypatch.setattr(env_mod, "_CONDA_ENV_ROOTS", ())
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    # VIRTUAL_ENV matching sys.executable is ignored
    monkeypatch.setenv("VIRTUAL_ENV", str(Path(sys.executable).parent.parent))
    assert "venvs: none" in env_info(cwd=proj)

    # Different VIRTUAL_ENV + CONDA_PREFIX are both reported
    ext_venv = tmp_path / "ext_venv"
    (ext_venv / "bin").mkdir(parents=True)
    (ext_venv / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    conda_prefix = tmp_path / "conda_prefix"
    (conda_prefix / "bin").mkdir(parents=True)
    (conda_prefix / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("VIRTUAL_ENV", str(ext_venv))
    monkeypatch.setenv("CONDA_PREFIX", str(conda_prefix))
    out = env_info(cwd=proj)
    assert f"VIRTUAL_ENV={ext_venv / 'bin' / 'python'}" in out
    assert f"CONDA_PREFIX={conda_prefix / 'bin' / 'python'}" in out

    # Container Conda envs detected when neither .venv nor CONDA_PREFIX is set; testbed first
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    mc_envs = tmp_path / "miniconda3" / "envs"
    oc_envs = tmp_path / "conda" / "envs"
    (mc_envs / "alpha" / "bin").mkdir(parents=True)
    (mc_envs / "alpha" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (oc_envs / "testbed" / "bin").mkdir(parents=True)
    (oc_envs / "testbed" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(env_mod, "_CONDA_ENV_ROOTS", (mc_envs, oc_envs))

    out_conda = env_info(cwd=proj)
    tb_str = f"conda:testbed={oc_envs / 'testbed' / 'bin' / 'python'}"
    al_str = f"conda:alpha={mc_envs / 'alpha' / 'bin' / 'python'}"
    assert tb_str in out_conda and al_str in out_conda
    assert out_conda.index(tb_str) < out_conda.index(al_str)

    # Local .venv suppresses container Conda scanning
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    out_local = env_info(cwd=proj)
    assert ".venv/bin" in out_local
    assert "conda:testbed" not in out_local


# --- from test_outline.py ---

def test_python_outline(tmp_path: Path) -> None:
    p = tmp_path / "sample.py"
    p.write_text(
        "class Foo:\n"
        "    def bar(self, x: int) -> int:\n"
        "        return x + 1\n\n"
        "async def top(a, b):\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    out = outline(p)
    assert "L1-3: class Foo" in out
    assert "L2-3:   def bar(self, x)" in out
    assert "L5-6: async def top(a, b)" in out


def test_ts_and_md_outline(tmp_path: Path) -> None:
    p = tmp_path / "widget.ts"
    p.write_text(
        "export interface Config {\n  enabled: boolean;\n}\n\n"
        "export function greet(name: string) {\n  return `hi ${name}`;\n}\n",
        encoding="utf-8",
    )
    out = outline(p)
    assert "L1-3: interface Config" in out
    assert "L5-7: function greet" in out

    md = tmp_path / "doc.md"
    md.write_text("# Intro\ntext\n## Details\n", encoding="utf-8")
    md_out = outline(md)
    assert "L1: # Intro" in md_out
    assert "L3: ## Details" in md_out


def test_rg_context_lines(tmp_path: Path) -> None:
    p = tmp_path / "notes.txt"
    p.write_text("line1\nline2\nTARGET_HIT\nline4\nline5\n", encoding="utf-8")
    out = rg("TARGET_HIT", str(p), fixed=True, context=1)
    assert "line2" in out
    assert "TARGET_HIT" in out
    assert "line4" in out
    assert "line1" not in out


def test_outline_edge_cases_and_python_rg_context(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        outline(tmp_path / "missing.py")

    bad_py = tmp_path / "broken.py"
    bad_py.write_text("def broken(:\n", encoding="utf-8")
    assert "SyntaxError" in outline(bad_py)

    plain = tmp_path / "data.txt"
    plain.write_text("LINE_1\nLINE_2\nNEEDLE\nLINE_4\nLINE_5\n", encoding="utf-8")
    assert "no symbols indexed" in outline(plain)

    py_rg = _rg_python("NEEDLE", str(plain), None, 10, True, 1)
    assert "LINE_2" in py_rg and "NEEDLE" in py_rg and "LINE_4" in py_rg
    assert "LINE_1" not in py_rg and "LINE_5" not in py_rg


def test_go_rust_java_outline(tmp_path: Path) -> None:
    go = tmp_path / "server.go"
    go.write_text(
        "package main\n\n"
        "type ID string\n\n"
        "type Server struct {\n    port int\n}\n\n"
        "func (s *Server) Start() error {\n    return nil\n}\n\n"
        "func main() {\n    println(1)\n}\n",
        encoding="utf-8",
    )
    go_out = outline(go)
    assert "L3-3: type ID" in go_out
    assert "L5-7: type Server struct" in go_out
    assert "L9-11: func (s *Server) Start" in go_out
    assert "L13-15: func main" in go_out

    rs = tmp_path / "lib.rs"
    rs.write_text(
        "pub struct Config {\n    pub port: u16,\n}\n\n"
        "impl Config {\n    pub fn new(port: u16) -> Self {\n        Self { port }\n    }\n}\n\n"
        "pub async fn run() {\n    println!(\"ok\");\n}\n",
        encoding="utf-8",
    )
    rs_out = outline(rs)
    assert "L1-3: struct Config" in rs_out
    assert "L5-9: impl Config" in rs_out
    assert "L6-8:   fn new" in rs_out
    assert "L11-13: fn run" in rs_out

    java = tmp_path / "App.java"
    java.write_text(
        "public class App {\n"
        "    private static final int MAX = 10;\n"
        "    public App() {\n    }\n"
        "    public String greet(String name) {\n"
        "        return \"hi \" + name;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    java_out = outline(java)
    assert "L1-8: class App" in java_out
    assert "L3-4:   method App()" in java_out
    assert "L5-7:   method greet()" in java_out
    assert "MAX" not in java_out


# --- from test_project_verify_helper.py ---
REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_verify_module() -> Any:
    loaded = load_helpers(cwd=REPO_ROOT, global_helpers_path=REPO_ROOT / ".nonexistent")
    assert "verify" in loaded.functions, f"verify() not loaded; warnings={loaded.warnings}"
    fn = loaded.functions["verify"]
    return fn, fn.__globals__


def test_project_helper_exports_verify() -> None:
    loaded = load_helpers(cwd=REPO_ROOT, global_helpers_path=REPO_ROOT / ".nonexistent")
    assert "verify" in loaded.infos
    info = loaded.infos["verify"]
    assert info.source == "project"
    assert "verify" in info.doc.lower() or "parallel" in info.doc.lower() or "check" in info.doc.lower()


async def test_verify_runs_checks_in_parallel_and_keeps_passing_output_lean(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    started: list[str] = []
    barrier = asyncio.Event()

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        started.append(name)
        if len(started) >= 3:
            barrier.set()
        # Would deadlock/timeout if checks ran sequentially instead of concurrently
        await asyncio.wait_for(barrier.wait(), timeout=1.0)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output=f"verbose {name} ok " * 20, duration=0.05)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    result = await verify_fn("all")
    assert result.ok is True
    assert set(result.results.keys()) == {"ruff", "ty", "pytest"}
    summary = str(result)
    assert "PASS" in summary
    # Passing checks should not dump verbose stdout
    assert "verbose ruff ok" not in summary


async def test_verify_default_scope_runs_the_ci_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    commands: dict[str, list[str]] = {}

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        commands[name] = cmd
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output="ok", duration=0.01)

    monkeypatch.setitem(ns, "_run_check", fake_run)

    res = await verify_fn()
    assert set(res.results.keys()) == {"ruff", "ty", "pytest"}
    # CI lints scripts/ too; verify has to agree or it passes what CI rejects.
    assert commands["ruff"][-3:] == ["src", "tests", "scripts"]


async def test_verify_failure_prints_only_failed_check_output(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        if name == "ty":
            return ns["CheckResult"](name=name, command=cmd, exit_code=1, output="src/foo.py:1: error: bad type", duration=0.2)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output=f"{name} noisy passing output", duration=0.1)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    res = await verify_fn("fast")
    assert res.ok is False
    assert set(res.results.keys()) == {"ruff", "ty"}
    rendered = str(res)
    assert "FAIL" in rendered
    assert "src/foo.py:1: error: bad type" in rendered
    assert "ruff noisy passing output" not in rendered


async def test_verify_rejects_unknown_scope() -> None:
    verify_fn, _ns = _load_verify_module()
    with pytest.raises(ValueError, match="Unknown scope"):
        await verify_fn("bogus")


async def test_verify_gen_index_runs_before_checks_and_stops_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    verify_fn, ns = _load_verify_module()
    order: list[str] = []
    commands: dict[str, list[str]] = {}

    async def fake_run(name: str, cmd: list[str], cwd: Path) -> Any:
        order.append(name)
        commands[name] = cmd
        if name == "gen_index":
            return ns["CheckResult"](name=name, command=cmd, exit_code=1, output="index failed", duration=0.02)
        return ns["CheckResult"](name=name, command=cmd, exit_code=0, output="ok", duration=0.01)

    monkeypatch.setitem(ns, "_run_check", fake_run)
    res = await verify_fn("fast", gen_index=True)
    assert res.ok is False
    assert order == ["gen_index"]
    # --check, not a rewrite: verify reports drift the way CI does.
    assert commands["gen_index"][-1] == "--check"
    assert "index failed" in str(res)


# --- from test_perf_helpers.py ---

async def test_kernel_helpers_ls_find_rg_read_edit_write(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "hello.py").write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")

    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res_ls = await kernel.exec_cell("ls()")
        assert res_ls.ok
        assert "sub/" in (res_ls.result or "")

        res_find = await kernel.exec_cell("find('*.py')")
        assert res_find.ok
        assert "sub/hello.py" in (res_find.result or "")

        res_rg = await kernel.exec_cell("rg('beta')")
        assert res_rg.ok
        assert "hello.py" in (res_rg.result or "")

        res_read = await kernel.exec_cell("read('sub/hello.py', 1, 2)")
        assert res_read.ok
        assert "1: alpha = 1" in (res_read.result or "")
        assert "2: beta = 2" in (res_read.result or "")

        res_edit = await kernel.exec_cell("edit('sub/hello.py', 'beta = 2', 'beta = 42')")
        assert res_edit.ok
        assert "beta = 42" in (tmp_path / "sub" / "hello.py").read_text(encoding="utf-8")

        res_write = await kernel.exec_cell("write('sub/new.txt', 'hi')")
        assert res_write.ok
        assert (tmp_path / "sub" / "new.txt").read_text(encoding="utf-8") == "hi"
    finally:
        kernel.close()


async def test_parallel_exec_cell_isolates_stdout(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        code_a = "import asyncio\nprint('A1')\nawait asyncio.sleep(0.05)\nprint('A2')"
        code_b = "import asyncio\nprint('B1')\nawait asyncio.sleep(0.05)\nprint('B2')"
        ra, rb = await asyncio.gather(
            kernel.exec_cell(code_a),
            kernel.exec_cell(code_b),
        )

        assert ra.ok and rb.ok
        assert ra.stdout.splitlines() == ["A1", "A2"]
        assert rb.stdout.splitlines() == ["B1", "B2"]
    finally:
        kernel.close()


def test_action_classifier_recognizes_kernel_helpers() -> None:
    assert describe_cell_actions("ls('agent')") == "List directory and files"
    assert describe_cell_actions("find('*.py')") == "Find files"
    assert describe_cell_actions("rg('foo', 'agent')") == "Find files"
    assert describe_cell_actions("read('agent/cli.py', 1, 50)") == "Read files"
    assert describe_cell_actions("edit('a.py', 'x', 'y')") == "Edit files"
    assert describe_cell_actions("write('a.py', 'x')") == "Edit files"


def test_single_ipython_tool_and_headless_prompt(tmp_path: Path) -> None:
    assert [t["function"]["name"] for t in TOOLS] == ["ipython"]
    interactive = build_system_prompt(tmp_path, headless=False)
    headless = build_system_prompt(tmp_path, headless=True)
    assert "## Headless Mode" not in interactive
    assert "## Headless Mode" in headless
    assert "## Workflow" in interactive
    assert "Explore and Analyze > Plan > Wait for Approval > Work" in interactive
    assert "STOP—end your turn with no `ipython` calls" in interactive
    assert "**ALWAYS** use `update_todo` as you work" in interactive
    assert "## Workflow" not in headless
    assert "Explore and Analyze > Plan > Wait for Approval > Work" not in headless
    stale_helper = "launch_" "worker("
    assert stale_helper not in interactive
    assert stale_helper not in headless
    assert "bash('... quartz -p ...')" in interactive


async def test_parallel_cells_isolate_trailing_expr(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        code_a = "import asyncio\nawait asyncio.sleep(0.04)\n'result_from_A'"
        code_b = "import asyncio\nawait asyncio.sleep(0.02)\n'result_from_B'"
        ra, rb = await asyncio.gather(
            kernel.exec_cell(code_a),
            kernel.exec_cell(code_b),
        )

        assert ra.ok and rb.ok
        assert ra.result == "'result_from_A'"
        assert rb.result == "'result_from_B'"
    finally:
        kernel.close()


async def test_kernel_captures_syntax_warning_in_cell_stderr(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        # Cell code with invalid escape sequences "\." that triggers SyntaxWarning in Python 3.12+
        res = await kernel.exec_cell('x = "\\."\nrg_like = "\\d+"\nx')
        assert res.ok
        assert "SyntaxWarning" in res.stderr
        assert res.result == repr("\\.")
    finally:
        kernel.close()


async def test_kernel_preimported_stdlib_available_without_imports(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "p = Path('file.txt')\n"
            "d = json.dumps({'key': 42})\n"
            "m = re.match(r'\\d+', '100')\n"
            "t = time.monotonic()\n"
            "o = os.path.join('a', 'b')\n"
            "s = sys.version_info.major\n"
            "sh = shutil.which('python3')\n"
            "is_async = asyncio.iscoroutinefunction(asyncio.sleep)\n"
            "(p.name, d, bool(m), o, is_async)"
        )
        assert res.ok
        assert "('file.txt', '{\"key\": 42}', True, 'a/b', True)" in (res.result or "")

    finally:
        kernel.close()


async def test_kernel_lazy_stdlib_auto_import_modules_and_symbols(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "dt = datetime.datetime.now()\n"
            "h = hashlib.sha256(b'x').hexdigest()\n"
            "q = urllib.parse.quote('a b')\n"
            "t = tomllib.loads('a = 1')\n"
            "sp = subprocess.run(['python3', '-c', 'print(123)'], capture_output=True, text=True)\n"
            "(dt.year >= 2020, len(h) == 64, q, t['a'], sp.stdout.strip())"
        )
        assert res.ok, res.stderr
        assert "(True, True, 'a%20b', 1, '123')" in (res.result or "")

        res_sym = await kernel.exec_cell(
            "c = Counter('aab')\n"
            "dd = defaultdict(int)\n"
            "dd['k'] += 1\n"
            "@dataclass\n"
            "class Point:\n"
            "    x: int\n"
            "td = timedelta(days=1)\n"
            "(c['a'], dd['k'], Point(3).x, td.days)"
        )
        assert res_sym.ok, res_sym.stderr
        assert "(2, 1, 3, 1)" in (res_sym.result or "")
    finally:
        kernel.close()


async def test_kernel_lazy_auto_import_guards_against_false_positives(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        r1 = await kernel.exec_cell("code.strip()")
        assert not r1.ok
        assert "NameError" in r1.stderr
        assert "AttributeError" not in r1.stderr

        r2 = await kernel.exec_cell("types.append(1)")
        assert not r2.ok
        assert "NameError" in r2.stderr
        assert "AttributeError" not in r2.stderr
    finally:
        kernel.close()


async def test_kernel_lazy_auto_import_shadowing(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "math = 42\n"
            "digest = hashlib.sha256(b'hi').hexdigest()\n"
            "c = Counter('abb')\n"
            "(math, len(digest), c['b'])"
        )
        assert res.ok, res.stderr
        assert "(42, 64, 2)" in (res.result or "")
    finally:
        kernel.close()


async def test_kernel_lazy_auto_import_inside_function_and_blocklist(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell(
            "def f():\n"
            "    return hashlib.md5(b'a').hexdigest()\n"
            "f()"
        )
        assert res.ok, res.stderr
        assert len((res.result or "").strip("'\"")) == 32

        r_anti = await kernel.exec_cell("antigravity.fly()")
        assert not r_anti.ok
        assert "NameError" in r_anti.stderr

        r_this = await kernel.exec_cell("this.s")
        assert not r_this.ok
        assert "NameError" in r_this.stderr
    finally:
        kernel.close()


async def test_kernel_auto_imports_dotted_stdlib_chains(tmp_path: Path) -> None:
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        res = await kernel.exec_cell("xml.etree.ElementTree.fromstring('<a><b/></a>').tag")
        assert res.ok, res.stderr
        assert res.result == "'a'"
        res = await kernel.exec_cell("urllib.parse.quote('a b')")
        assert res.ok, res.stderr
        assert res.result == "'a%20b'"
        res = await kernel.exec_cell("isinstance({}, collections.abc.Mapping)")
        assert res.ok, res.stderr
        assert res.result == "True"
        # locally bound name shadows stdlib module: no auto-import, no false binding
        res = await kernel.exec_cell("def f(xml):\n    return xml.strip()\nf(' x ')")
        assert res.ok, res.stderr
        assert res.result == "'x'"
        res = await kernel.exec_cell("antigravity.foo")
        assert not res.ok and "NameError" in res.stderr
    finally:
        kernel.close()


async def test_concurrent_cells_are_serialized_without_cwd_interleaving(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    kernel = KernelClient(cwd=tmp_path)
    kernel.start()
    try:
        code_a = f"import asyncio, os\nos.chdir({str(tmp_path / 'a')!r})\nawait asyncio.sleep(0.15)\nos.path.basename(os.getcwd())"
        code_b = f"import os\nos.chdir({str(tmp_path / 'b')!r})\nos.path.basename(os.getcwd())"
        ra, rb = await asyncio.gather(
            kernel.exec_cell(code_a),
            kernel.exec_cell(code_b),
        )
        assert ra.ok and rb.ok
        assert {ra.result, rb.result} == {"'a'", "'b'"}
        assert ra.result == "'a'" and rb.result == "'b'"
    finally:
        kernel.close()


async def test_eval_cell_module_not_found_hints_virtual_env_conda_and_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import quartz.kernel.helpers.env as env_mod
    from quartz.kernel.exec_cell import eval_cell

    monkeypatch.setattr(env_mod, "_CONDA_ENV_ROOTS", ())
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    # 1. VIRTUAL_ENV != sys.executable -> hinted
    venv_dir = tmp_path / "custom_venv"
    (venv_dir / "bin").mkdir(parents=True)
    venv_py = venv_dir / "bin" / "python"
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_dir))
    res = await eval_cell(
        cell_id="c1",
        code="import nonexistent_pkg_xyz_123",
        namespace={},
        base_cwd=tmp_path,
    )
    assert not res["ok"]
    assert "VIRTUAL_ENV" in res["stderr"]
    assert str(venv_py) in res["stderr"]

    # 2. VIRTUAL_ENV matching sys.executable's env -> not hinted
    monkeypatch.setenv("VIRTUAL_ENV", str(Path(sys.executable).parent.parent))
    res_same = await eval_cell(
        cell_id="c2",
        code="import nonexistent_pkg_xyz_123",
        namespace={},
        base_cwd=tmp_path,
    )
    assert not res_same["ok"]
    assert "[hint]" not in res_same["stderr"]

    # 3. CONDA_PREFIX != sys.executable -> hinted
    conda_dir = tmp_path / "conda_env"
    (conda_dir / "bin").mkdir(parents=True)
    conda_py = conda_dir / "bin" / "python"
    conda_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("CONDA_PREFIX", str(conda_dir))
    res_conda = await eval_cell(
        cell_id="c3",
        code="import nonexistent_pkg_xyz_123",
        namespace={},
        base_cwd=tmp_path,
    )
    assert not res_conda["ok"]
    assert "CONDA_PREFIX" in res_conda["stderr"]
    assert str(conda_py) in res_conda["stderr"]

    # 4. Container Conda envs when neither .venv nor CONDA_PREFIX is set (prefers testbed)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    miniconda_envs = tmp_path / "opt_miniconda3" / "envs"
    conda_envs = tmp_path / "opt_conda" / "envs"
    (miniconda_envs / "alpha" / "bin").mkdir(parents=True)
    (miniconda_envs / "alpha" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (conda_envs / "testbed" / "bin").mkdir(parents=True)
    testbed_py = conda_envs / "testbed" / "bin" / "python"
    testbed_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(env_mod, "_CONDA_ENV_ROOTS", (miniconda_envs, conda_envs))

    res_container = await eval_cell(
        cell_id="c4",
        code="import nonexistent_pkg_xyz_123",
        namespace={},
        base_cwd=tmp_path,
    )
    assert not res_container["ok"]
    assert str(testbed_py) in res_container["stderr"]
    assert "conda:testbed" in res_container["stderr"]

    # 5. If sys.executable is inside testbed, do not hint testbed
    monkeypatch.setattr(env_mod, "_CONDA_ENV_ROOTS", (conda_envs,))
    monkeypatch.setattr(sys, "executable", str(testbed_py))
    res_same_conda = await eval_cell(
        cell_id="c5",
        code="import nonexistent_pkg_xyz_123",
        namespace={},
        base_cwd=tmp_path,
    )
    assert not res_same_conda["ok"]
    assert "[hint]" not in res_same_conda["stderr"]


def test_builtin_run_and_now(tmp_path: Path) -> None:
    from quartz.kernel.helpers import BUILTIN_HELPERS, RunResult, now, run

    assert "run" in BUILTIN_HELPERS
    assert "now" in BUILTIN_HELPERS

    # run(): captures stdout+stderr, cwd, ok, str/repr
    res = run("echo hello && echo err >&2", cwd=tmp_path)
    assert isinstance(res, RunResult)
    assert res.ok
    assert res.exit_code == 0
    assert not res.timed_out
    assert "hello" in res.stdout
    assert "err" in res.stderr
    assert "hello" in res.output and "err" in res.output
    assert str(res) == res.output
    assert "exit=0" in repr(res)

    # run(): non-zero exit and check=True
    fail = run("echo oops >&2; exit 3")
    assert not fail.ok
    assert fail.exit_code == 3
    assert "[exit 3]" in str(fail)
    with pytest.raises(RuntimeError, match="exit 3"):
        run("exit 3", check=True)

    # run(): timeout kills command and sets timed_out
    timed = run("sleep 5", timeout=0.1)
    assert timed.timed_out
    assert not timed.ok
    assert timed.exit_code == -1
    assert "[timed out" in str(timed)

    # now(): UTC, named timezone, default, and invalid timezone fallback
    utc_text = now("UTC")
    assert "UTC" in utc_text and "| UTC:" not in utc_text
    ny_text = now("America/New_York")
    assert "| UTC:" in ny_text
    assert any(z in ny_text for z in ("EST", "EDT"))
    default_text = now()
    assert "UTC" in default_text
    fallback_text = now("Invalid/Timezone_Does_Not_Exist")
    assert "UTC" in fallback_text
