"""Unit tests for `quartz channel` CLI parsing and systemd unit rendering."""

from __future__ import annotations

from pathlib import Path

import pytest

from quartz.channels.agentmail import AgentMailAdapter
from quartz.channels.cli import build_channel_adapter, build_parser, render_systemd_unit
from quartz.channels.jmap import DEFAULT_MAX_ATTACHMENT_BYTES, DEFAULT_PASSWORD_FILE, JmapAdapter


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


def test_parse_jmap_options_and_env_fallbacks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pw_file = tmp_path / "jmap.password"
    parser = build_parser()
    args = parser.parse_args(
        [
            "email",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "https://laptop.tail.ts.net",
            "--password-file",
            str(pw_file),
            "--max-attachment-mb",
            "12.5",
            "--allow",
            "user@example.internal",
        ]
    )
    assert args.transport == "jmap"
    assert args.jmap_url == "https://laptop.tail.ts.net"
    assert args.jmap_username is None
    assert args.password_file == pw_file
    assert args.max_attachment_mb == 12.5
    assert args.insecure_tls is False

    default_args = parser.parse_args(
        ["email", "--transport", "jmap", "--inbox", "quartz@example.internal", "--jmap-url", "http://127.0.0.1:8080"]
    )
    assert default_args.password_file == DEFAULT_PASSWORD_FILE
    assert default_args.max_attachment_mb is None

    monkeypatch.setenv("QUARTZ_CHANNEL_TRANSPORT", "jmap")
    monkeypatch.setenv("QUARTZ_JMAP_URL", "https://env.tail.ts.net")
    monkeypatch.setenv("QUARTZ_JMAP_USERNAME", "envuser@example.internal")
    env_parser = build_parser()
    env_args = env_parser.parse_args(["email", "--inbox", "quartz@example.internal", "--allow", "user@example.internal"])
    assert env_args.transport == "jmap"
    assert env_args.jmap_url == "https://env.tail.ts.net"
    assert env_args.jmap_username == "envuser@example.internal"


def test_build_channel_adapter_agentmail_default_and_explicit(tmp_path: Path) -> None:
    key_file = tmp_path / "agentmail.key"
    key_file.write_text("secret-agentmail-key\n", encoding="utf-8")
    parser = build_parser()

    default_args = parser.parse_args(
        ["email", "--inbox", "bot@example.com", "--api-key-file", str(key_file), "--allow", "alice@example.com"]
    )
    default_adapter = build_channel_adapter(parser, default_args, inbox="bot@example.com")
    assert isinstance(default_adapter, AgentMailAdapter)
    assert default_adapter.inbox_id == "bot@example.com"

    explicit_args = parser.parse_args(
        [
            "email",
            "--transport",
            "agentmail",
            "--inbox",
            "bot@example.com",
            "--api-key-file",
            str(key_file),
            "--allow",
            "alice@example.com",
        ]
    )
    explicit_adapter = build_channel_adapter(parser, explicit_args, inbox="bot@example.com")
    assert isinstance(explicit_adapter, AgentMailAdapter)


def test_build_channel_adapter_jmap_config_and_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pw_file = tmp_path / "jmap.password"
    pw_file.write_text("super-secret-pw\n", encoding="utf-8")
    pw_file.chmod(0o600)
    parser = build_parser()

    # Missing --jmap-url fails fast via parser.error
    missing_url_args = parser.parse_args(
        ["email", "--transport", "jmap", "--inbox", "quartz@example.internal", "--password-file", str(pw_file)]
    )
    with pytest.raises(SystemExit):
        build_channel_adapter(parser, missing_url_args, inbox="quartz@example.internal")

    # Non-positive --max-attachment-mb fails fast via parser.error
    bad_size_args = parser.parse_args(
        [
            "email",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "http://127.0.0.1:8080",
            "--password-file",
            str(pw_file),
            "--max-attachment-mb",
            "0",
        ]
    )
    with pytest.raises(SystemExit):
        build_channel_adapter(parser, bad_size_args, inbox="quartz@example.internal")

    # Defaults: username falls back to inbox, attachment limit is adapter default, verify_tls=True
    jmap_args = parser.parse_args(
        [
            "email",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "http://127.0.0.1:8080",
            "--password-file",
            str(pw_file),
        ]
    )
    adapter = build_channel_adapter(parser, jmap_args, inbox="quartz@example.internal")
    assert isinstance(adapter, JmapAdapter)
    assert adapter._config.server_url == "http://127.0.0.1:8080"
    assert adapter._config.username == "quartz@example.internal"
    assert adapter._config.self_address == "quartz@example.internal"
    assert adapter._config.password == "super-secret-pw"
    assert adapter._config.max_attachment_bytes == DEFAULT_MAX_ATTACHMENT_BYTES
    assert adapter._config.max_inbound_attachment_bytes == DEFAULT_MAX_ATTACHMENT_BYTES
    assert adapter._config.verify_tls is True

    # Custom username, attachment limit scaling, and --insecure-tls warning
    custom_args = parser.parse_args(
        [
            "email",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "https://localhost:8443",
            "--jmap-username",
            "login-user",
            "--password-file",
            str(pw_file),
            "--max-attachment-mb",
            "10",
            "--insecure-tls",
        ]
    )
    custom_adapter = build_channel_adapter(parser, custom_args, inbox="quartz@example.internal")
    assert isinstance(custom_adapter, JmapAdapter)
    assert custom_adapter._config.username == "login-user"
    assert custom_adapter._config.max_attachment_bytes == 10 * 1024 * 1024
    assert custom_adapter._config.max_inbound_attachment_bytes == 10 * 1024 * 1024
    assert custom_adapter._config.verify_tls is False
    assert "WARNING: --insecure-tls" in capsys.readouterr().err


def test_render_systemd_unit_jmap_omits_secrets_and_api_key_file(tmp_path: Path) -> None:
    pw_file = tmp_path / "jmap.password"
    pw_file.write_text("never-leak-this-password\n", encoding="utf-8")

    unit = render_systemd_unit(
        inbox="quartz@example.internal",
        allowed_senders=["user@example.internal"],
        cwd=tmp_path,
        transport="jmap",
        jmap_url="https://laptop.tail.ts.net",
        password_file=pw_file,
    )
    assert "--transport jmap" in unit
    assert "--inbox quartz@example.internal" in unit
    assert "--jmap-url https://laptop.tail.ts.net" in unit
    assert f"--password-file {pw_file}" in unit
    assert "--allow user@example.internal" in unit
    assert "--api-key-file" not in unit
    assert "--jmap-username" not in unit
    assert "--max-attachment-mb" not in unit
    assert "never-leak-this-password" not in unit
    assert "QUARTZ_JMAP_PASSWORD=" not in unit

    custom_unit = render_systemd_unit(
        inbox="quartz@example.internal",
        allowed_senders=["user@example.internal"],
        cwd=tmp_path,
        transport="jmap",
        jmap_url="https://laptop.tail.ts.net",
        jmap_username="custom-user",
        password_file=pw_file,
        max_attachment_mb=25.0,
    )
    assert "--jmap-username custom-user" in custom_unit
    assert "--max-attachment-mb 25.0" in custom_unit

    with pytest.raises(ValueError, match="jmap_url is required"):
        render_systemd_unit(
            inbox="quartz@example.internal",
            allowed_senders=["user@example.internal"],
            transport="jmap",
        )

    with pytest.raises(ValueError, match="Unsupported transport"):
        render_systemd_unit(
            inbox="quartz@example.internal",
            allowed_senders=["user@example.internal"],
            transport="smtp",
        )


def test_systemd_cli_validates_jmap_url_and_renders(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from quartz.channels.cli import _handle_channel_cli

    with pytest.raises(SystemExit):
        _handle_channel_cli(
            ["systemd", "--transport", "jmap", "--inbox", "quartz@example.internal", "--allow", "user@example.internal"]
        )

    pw_file = tmp_path / "jmap.password"
    _handle_channel_cli(
        [
            "systemd",
            "--transport",
            "jmap",
            "--inbox",
            "quartz@example.internal",
            "--jmap-url",
            "http://127.0.0.1:8080",
            "--password-file",
            str(pw_file),
            "--allow",
            "user@example.internal",
        ]
    )
    out = capsys.readouterr().out
    assert "--transport jmap" in out
    assert "--jmap-url http://127.0.0.1:8080" in out
    assert f"--password-file {pw_file}" in out
    assert "--api-key-file" not in out


def test_sanitize_url_for_display_strips_userinfo_and_query() -> None:
    from quartz.channels.cli import _sanitize_url_for_display

    assert _sanitize_url_for_display("https://user:secret@laptop.tail.ts.net:8443/jmap?tok=1#x") == (
        "https://laptop.tail.ts.net:8443/jmap"
    )
    assert _sanitize_url_for_display("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
