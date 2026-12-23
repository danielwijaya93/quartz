"""Unit tests for `quartz channel` CLI parsing and systemd unit rendering."""

from __future__ import annotations

from pathlib import Path

from quartz.channels.cli import build_parser, render_systemd_unit


def test_render_systemd_unit_has_restart_flags_and_no_secrets(tmp_path: Path) -> None:
    key_file = tmp_path / "agentmail.key"
    unit = render_systemd_unit(
        inbox="quartz@example.com",
        allowed_senders=["alice@example.com", "bob@example.com"],
        api_key_file=key_file,
        cwd=tmp_path,
        provider="openai",
        model="gpt-5",
        effort="high",
    )
    assert "Restart=always" in unit
    assert "--inbox quartz@example.com" in unit
    assert "--allow alice@example.com" in unit
    assert "--allow bob@example.com" in unit
    assert f"--api-key-file {key_file}" in unit
    assert "--provider openai" in unit
    assert "--model gpt-5" in unit
    assert "--effort high" in unit
    assert "AGENTMAIL_API_KEY=" not in unit
    assert "Bearer " not in unit


def test_parse_email_and_alias_subcommands() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "email",
            "--inbox",
            "bot@example.com",
            "--allow",
            "alice@example.com",
            "--allow",
            "bob@example.com",
            "--idle-minutes",
            "15",
            "--catchup-seconds",
            "60",
            "--max-replies-per-hour",
            "5",
            "--allow-unauthenticated",
        ]
    )
    assert args.subcommand == "email"
    assert args.inbox == "bot@example.com"
    assert args.allow == ["alice@example.com", "bob@example.com"]
    assert args.idle_minutes == 15.0
    assert args.catchup_seconds == 60.0
    assert args.max_replies_per_hour == 5
    assert args.allow_unauthenticated is True

    alias_args = parser.parse_args(["run", "--inbox", "bot@example.com", "--allow", "alice@example.com"])
    assert alias_args.subcommand == "run"


def test_parse_status_and_systemd_subcommands(tmp_path: Path) -> None:
    parser = build_parser()
    db_path = tmp_path / "state.db"
    status_args = parser.parse_args(["status", "--state-db", str(db_path)])
    assert status_args.subcommand == "status"
    assert status_args.state_db == db_path

    systemd_args = parser.parse_args(
        ["systemd", "--inbox", "bot@example.com", "--allow", "alice@example.com", "--install"]
    )
    assert systemd_args.subcommand == "systemd"
    assert systemd_args.install is True


def test_parse_email_process_backlog_flag() -> None:
    parser = build_parser()
    default_args = parser.parse_args(["email", "--inbox", "bot@example.com", "--allow", "alice@example.com"])
    assert default_args.process_backlog is False

    backlog_args = parser.parse_args(
        ["email", "--inbox", "bot@example.com", "--allow", "alice@example.com", "--process-backlog"]
    )
    assert backlog_args.process_backlog is True


def test_render_systemd_unit_escapes_percent_quotes_spaces_and_optional_flags(tmp_path: Path) -> None:
    work_dir = tmp_path / "my workspace"
    state_db = tmp_path / "state%dir" / "channels.db"
    unit = render_systemd_unit(
        inbox="quartz@example.com",
        allowed_senders=["alice@example.com"],
        api_key_file=tmp_path / "agentmail.key",
        cwd=work_dir,
        idle_minutes=45.0,
        catchup_seconds=120.0,
        max_replies_per_hour=20,
        state_db=state_db,
    )
    assert f'WorkingDirectory="{work_dir}"' in unit
    assert "state%%dir/channels.db" in unit
    assert "--idle-minutes 45.0" in unit
    assert "--catchup-seconds 120.0" in unit
    assert "--max-replies-per-hour 20" in unit
    assert "--state-db " in unit


def test_status_formats_uuid_threads_and_stderr_logging_is_idempotent(tmp_path: Path, capsys: object) -> None:
    import logging

    from quartz.channels.cli import _attach_channel_stderr_logging, _handle_channel_cli
    from quartz.channels.store import ChannelStore

    db_path = tmp_path / "state.db"
    store = ChannelStore(db_path)
    store.upsert_thread("email", "c98d71f5-9ece-44b0-b207-c15f5fb131de", "20261223-040028-9f57b1", "Smoke test")
    store.close()

    _handle_channel_cli(["status", "--state-db", str(db_path)])
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "c98d71f5-9ece-44b0-b207-c15f5fb131de" in out
    assert "20261223-040028-9f57b1" in out

    ch_logger = logging.getLogger("quartz.channels")
    _attach_channel_stderr_logging()
    count_after_first = sum(1 for h in ch_logger.handlers if getattr(h, "_quartz_channel_stderr_handler", False))
    _attach_channel_stderr_logging()
    count_after_second = sum(1 for h in ch_logger.handlers if getattr(h, "_quartz_channel_stderr_handler", False))
    assert count_after_first == 1
    assert count_after_second == 1
