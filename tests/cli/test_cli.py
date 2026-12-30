"""CLI entry point: environment handling and lazy imports.

Merged from `test_cli_env.py`, `test_lazy_imports.py`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import quartz.cli.app as cli

# --- from test_cli_env.py ---


def _prepare_home(tmp_path: Path, monkeypatch: Any) -> Path:
    home = tmp_path / "home"
    (home / ".quartz").mkdir(parents=True)
    (home / ".quartz" / ".env").write_text("QUARTZ_TEST_MARKER_FROM_HOME_ENV=loaded\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("QUARTZ_TEST_MARKER_FROM_HOME_ENV", raising=False)
    # Avoid picking up a real project .env while load_dotenv() searches upward.
    monkeypatch.chdir(tmp_path)
    return home


@pytest.mark.parametrize("subcommand", ["auth", "mcp"])
def test_subcommands_load_env_before_dispatch(tmp_path: Path, monkeypatch: Any, subcommand: str) -> None:
    import os

    _prepare_home(tmp_path, monkeypatch)

    seen: dict[str, str | None] = {}

    def _record(argv: list[str]) -> None:
        seen["marker"] = os.environ.get("QUARTZ_TEST_MARKER_FROM_HOME_ENV")

    monkeypatch.setattr(cli, "_handle_auth_cli", _record, raising=False)
    monkeypatch.setattr(cli, "_handle_mcp_cli", _record, raising=False)
    monkeypatch.setattr(cli.sys, "argv", ["quartz", subcommand])

    cli.main()

    assert seen["marker"] == "loaded"


def test_real_environment_wins_over_env_file(tmp_path: Path, monkeypatch: Any) -> None:
    import os

    _prepare_home(tmp_path, monkeypatch)
    monkeypatch.setenv("QUARTZ_TEST_MARKER_FROM_HOME_ENV", "from-shell")

    cli._load_env_files()

    assert os.environ["QUARTZ_TEST_MARKER_FROM_HOME_ENV"] == "from-shell"


# --- from test_lazy_imports.py ---


def test_cli_app_import_stays_lazy_without_rich_or_tui() -> None:
    code = """
import sys
import quartz.cli.app
loaded = [m for m in sys.modules if m == 'rich' or m.startswith(('rich.', 'quartz.tui', 'quartz.bootstrap'))]
print(loaded)
"""
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "[]"


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_cli_version_and_help_avoid_heavy_imports(flag: str) -> None:
    code = f"""
import contextlib, io, sys
import quartz.cli.app as app
sys.argv = ["quartz", {flag!r}]
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    try:
        app.main()
    except SystemExit as exc:
        assert exc.code in (0, None), f"unexpected exit code: {{exc.code}}"
forbidden = ("rich", "httpx2", "mcp")
loaded = sorted(m for m in sys.modules if m in forbidden or m.startswith(tuple(f"{{f}}." for f in forbidden)))
print(loaded)
"""
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "[]"


def test_dotenv_double_quoted_backslash_escapes(tmp_path: Path, monkeypatch: Any) -> None:
    import os

    from quartz.cli._dotenv import parse_and_load_dotenv

    env_file = tmp_path / ".env"
    env_file.write_text('QUARTZ_ESC_TEST="a\\\\nb\\nc"\n', encoding="utf-8")
    monkeypatch.delenv("QUARTZ_ESC_TEST", raising=False)
    parse_and_load_dotenv(env_file)
    assert os.environ["QUARTZ_ESC_TEST"] == "a\\nb\nc"


def test_empty_prompt_flag_rejected(monkeypatch: Any) -> None:
    monkeypatch.setattr(cli.sys, "argv", ["quartz", "-p", ""])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2


# --- dead-end error next steps (q-ux-simple) ---


def test_mcp_list_empty_shows_how_to_add(tmp_path: Path, capsys: Any) -> None:
    from quartz.cli.subcommands import _mcp_list

    _mcp_list(tmp_path / "mcp.json")
    out = capsys.readouterr().out
    assert "No MCP servers configured" in out
    assert "quartz mcp add <name> --url" in out
    assert "quartz mcp add <name> --" in out


def test_mcp_add_without_target_shows_concrete_examples(tmp_path: Path, capsys: Any) -> None:
    from quartz.cli.subcommands import _handle_mcp_cli

    with pytest.raises(SystemExit) as exc_info:
        _handle_mcp_cli(["add", "foo"])
    assert exc_info.value.code == 2
    out = capsys.readouterr().out
    squished = " ".join(out.split())
    assert "--url https://example.com/mcp" in squished
    assert "-- npx -y" in squished


def test_mcp_enable_without_name_points_at_list(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from quartz.cli.subcommands import _handle_mcp_cli

    monkeypatch.setenv("MCP_CONFIG", str(tmp_path / "mcp.json"))
    with pytest.raises(SystemExit) as exc_info:
        _handle_mcp_cli(["enable"])
    assert exc_info.value.code == 2
    out = capsys.readouterr().out
    assert "quartz mcp list" in out
    assert "quartz mcp enable <name>" in out


def test_resume_missing_named_session_names_it_and_suggests_continue(monkeypatch: Any, capsys: Any) -> None:
    from quartz.errors import SessionNotFoundError

    def _boom(_opts: Any) -> Any:
        raise SessionNotFoundError(Path("/some/project"))

    monkeypatch.setattr(cli, "build_runtime", _boom, raising=False)
    monkeypatch.setattr(cli, "_short_path", lambda cwd: str(cwd), raising=False)
    args = cli._build_arg_parser().parse_args(["-r", "nosuchsession", "-p", "hi"])
    with pytest.raises(SystemExit) as exc_info:
        cli._build_runtime(args)
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "nosuchsession" in combined
    assert "quartz -c" in combined
