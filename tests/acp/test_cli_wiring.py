"""CLI wiring tests: --acp-direct flag, systemd rendering/unit names, quartz acp doctor."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from quartz.acp.types import DoctorReport
from quartz.channels.cli import (
    DEFAULT_ACP_STATE_DB,
    DEFAULT_STATE_DB,
    _resolve_state_db,
    _resolve_systemd_unit_name,
    build_parser,
    render_systemd_unit,
)


def test_channel_email_parser_accepts_acp_direct() -> None:
    args = build_parser().parse_args(
        ["email", "--inbox", "agent@example.com", "--allow", "user@example.com", "--acp-direct"]
    )
    assert args.acp_direct is True
    assert args.inbox == "agent@example.com"


def test_channel_email_parser_defaults_off() -> None:
    args = build_parser().parse_args(["email", "--inbox", "agent@example.com", "--allow", "user@example.com"])
    assert args.acp_direct is False


def test_render_systemd_unit_includes_acp_direct_only_when_set() -> None:
    base = {
        "inbox": "agent@example.com",
        "allowed_senders": ["user@example.com"],
        "transport": "jmap",
        "jmap_url": "https://example.invalid",
    }
    plain = render_systemd_unit(**base)  # type: ignore[arg-type]
    direct = render_systemd_unit(**base, acp_direct=True)  # type: ignore[arg-type]
    assert "--acp-direct" not in plain
    assert "--acp-direct" in direct


def test_resolve_systemd_unit_name_defaults() -> None:
    assert (
        _resolve_systemd_unit_name(SimpleNamespace(acp_direct=False, unit_name=None)) == "quartz-channel-email.service"
    )
    assert _resolve_systemd_unit_name(SimpleNamespace(acp_direct=True, unit_name=None)) == "quartz-channel-agy.service"


def test_resolve_systemd_unit_name_explicit() -> None:
    assert _resolve_systemd_unit_name(SimpleNamespace(acp_direct=True, unit_name="custom")) == "custom.service"
    assert _resolve_systemd_unit_name(SimpleNamespace(acp_direct=False, unit_name="custom.service")) == "custom.service"


def test_resolve_state_db_matches_email_and_systemd(tmp_path: Path) -> None:
    assert _resolve_state_db(SimpleNamespace(state_db=None, acp_direct=False), for_systemd=False) == DEFAULT_STATE_DB
    assert _resolve_state_db(SimpleNamespace(state_db=None, acp_direct=True), for_systemd=False) == DEFAULT_ACP_STATE_DB
    assert _resolve_state_db(SimpleNamespace(state_db=None, acp_direct=False), for_systemd=True) is None
    assert _resolve_state_db(SimpleNamespace(state_db=None, acp_direct=True), for_systemd=True) == DEFAULT_ACP_STATE_DB
    custom = tmp_path / "custom.db"
    assert _resolve_state_db(SimpleNamespace(state_db=custom, acp_direct=True), for_systemd=False) == custom


def test_email_command_delegates_to_quartz_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from quartz.channels.cli import _run_email_command

    db_path = tmp_path / "should-not-exist.db"
    raw_argv = [
        "email",
        "--inbox",
        "agent@example.com",
        "--allow",
        "user@example.com",
        "--jmap-url",
        "https://example.invalid",
        "--state-db",
        str(db_path),
        "--acp-direct",
    ]
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr("quartz.channels.cli.shutil.which", lambda name: "/usr/local/bin/quartz-go")
    monkeypatch.setattr(
        "quartz.channels.cli.os.execvp",
        lambda cmd, argv: exec_calls.append((cmd, list(argv))),
    )
    _run_email_command(parser, args, raw_argv)
    assert exec_calls == [("/usr/local/bin/quartz-go", ["/usr/local/bin/quartz-go", "channel", *raw_argv])]
    assert not db_path.exists()


def test_acp_doctor_parser() -> None:
    from quartz.cli.subcommands import _build_acp_parser

    args = _build_acp_parser().parse_args(["doctor", "--json", "--cwd", "/tmp"])
    assert args.action == "doctor"
    assert args.json is True
    assert args.cwd == Path("/tmp")


def test_handle_acp_doctor_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    async def _fake_doctor(cwd: Path) -> DoctorReport:
        return DoctorReport(command="fake-agent", found=True, agent_name="Fake", agent_version="1", models=("m1",))

    monkeypatch.setattr("quartz.cli.subcommands._acp_doctor", _fake_doctor)
    from quartz.cli.subcommands import _handle_acp_cli

    _handle_acp_cli(["doctor", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["found"] is True
    assert payload["models"] == ["m1"]


def test_handle_acp_doctor_failure_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_doctor(cwd: Path) -> DoctorReport:
        return DoctorReport(command="missing-agent", found=False, error="not found")

    monkeypatch.setattr("quartz.cli.subcommands._acp_doctor", _fake_doctor)
    from quartz.cli.subcommands import _handle_acp_cli

    with pytest.raises(SystemExit) as excinfo:
        _handle_acp_cli(["doctor", "--json"])
    assert excinfo.value.code == 1
