"""Unit tests for `quartz channel doctor` diagnostics engine."""

from __future__ import annotations

import asyncio
import json
import os
import ssl
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.channels.cli import render_systemd_unit
from quartz.channels.doctor import (
    DoctorCheck,
    DoctorOptions,
    DoctorProbes,
    DoctorReport,
    parse_launchd_plist_args,
    parse_systemd_unit_execstart,
    run_channel_doctor,
)
from quartz.channels.jmap import (
    JMAP_CORE_CAPABILITY,
    JMAP_MAIL_CAPABILITY,
    JMAP_SUBMISSION_CAPABILITY,
)
from quartz.channels.setup import render_launchd_plist
from quartz.channels.store import ChannelStore

_FIXED_NOW = 1_760_000_000.0
_SECRET_PW = "super-secret-jmap-pw-999"
_SECRET_KEY = "am_live_secret_key_888"


def _make_jmap_transport(
    *,
    api_url: str = "https://mail.ts.net:8444/jmap/api",
    session_status: int = 200,
    api_html: bool = False,
    mailboxes: list[dict[str, Any]] | None = None,
    identities: list[dict[str, Any]] | None = None,
    captured_methods: list[str] | None = None,
) -> httpx2.MockTransport:
    mb_list = (
        [
            {"id": "mb-inbox", "name": "Inbox", "role": "inbox"},
            {"id": "mb-sent", "name": "Sent", "role": "sent"},
            {"id": "mb-drafts", "name": "Drafts", "role": "drafts"},
        ]
        if mailboxes is None
        else mailboxes
    )
    id_list = [{"id": "id-bot", "email": "bot@mail.ts.net", "name": "Quartz"}] if identities is None else identities

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET" and request.url.path.endswith(("/.well-known/jmap", "/jmap/session")):
            if session_status != 200:
                return httpx2.Response(session_status, json={"detail": f"error {_SECRET_PW}"})
            return httpx2.Response(
                200,
                json={
                    "capabilities": {
                        JMAP_CORE_CAPABILITY: {},
                        JMAP_MAIL_CAPABILITY: {},
                        JMAP_SUBMISSION_CAPABILITY: {},
                    },
                    "primaryAccounts": {
                        JMAP_CORE_CAPABILITY: "acc-1",
                        JMAP_MAIL_CAPABILITY: "acc-1",
                    },
                    "apiUrl": api_url,
                    "uploadUrl": "https://mail.ts.net:8444/jmap/upload/{accountId}/",
                    "downloadUrl": "https://mail.ts.net:8444/jmap/download/{accountId}/{blobId}/{name}",
                    "eventSourceUrl": "https://mail.ts.net:8444/jmap/eventsource/",
                },
            )
        if request.method == "POST":
            if api_html:
                return httpx2.Response(
                    200,
                    headers={"content-type": "text/html"},
                    text="<html><body>Streamlit</body></html>",
                )
            body = json.loads(request.content.decode("utf-8"))
            responses: list[list[Any]] = []
            for name, _args, call_id in body.get("methodCalls", []):
                if captured_methods is not None:
                    captured_methods.append(name)
                if name == "Mailbox/get":
                    responses.append(["Mailbox/get", {"accountId": "acc-1", "list": mb_list}, call_id])
                elif name == "Identity/get":
                    responses.append(["Identity/get", {"accountId": "acc-1", "list": id_list}, call_id])
                elif name == "Email/set":
                    created = {
                        create_id: {"id": "msg-test-1", "threadId": "thr-test-1"}
                        for create_id in (_args.get("create") or {})
                    }
                    responses.append(["Email/set", {"accountId": "acc-1", "created": created}, call_id])
                elif name == "EmailSubmission/set":
                    created = {create_id: {"id": "sub-1"} for create_id in (_args.get("create") or {})}
                    responses.append(["EmailSubmission/set", {"accountId": "acc-1", "created": created}, call_id])
            return httpx2.Response(200, json={"methodResponses": responses})
        return httpx2.Response(404, json={"detail": "not found"})

    return httpx2.MockTransport(handler)


def _make_probes(
    *,
    ts_state: str = "Running",
    ts_dns: str = "mail.ts.net.",
    serve_output: str = "https://mail.ts.net\n|-- /jmap proxy http://127.0.0.1:8080/jmap\n|-- /.well-known/jmap proxy http://127.0.0.1:8080/.well-known/jmap\n",
    ss_output: str = "LISTEN 0 128 127.0.0.1:8444 0.0.0.0:*\nLISTEN 0 128 127.0.0.1:2525 0.0.0.0:*\n",
    service_rc: int = 0,
    service_state: str = "active",
    cert_days: float = 60.0,
    cert_error: Exception | None = None,
    port_open: dict[int, bool] | None = None,
    tailscale_missing: bool = False,
    systemctl_missing: bool = False,
) -> DoctorProbes:
    open_map = port_open if port_open is not None else {993: True, 465: True, 25: False}

    def run_cmd(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        if cmd[:2] == ["tailscale", "status"]:
            if tailscale_missing:
                raise FileNotFoundError("tailscale")
            payload = {
                "BackendState": ts_state,
                "Self": {"DNSName": ts_dns, "TailscaleIPs": ["100.64.0.10"]},
            }
            return 0, json.dumps(payload), ""
        if cmd[:3] == ["tailscale", "serve", "status"]:
            return 0, serve_output, ""
        if cmd[:2] == ["ss", "-tln"]:
            return 0, ss_output, ""
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            if systemctl_missing:
                raise FileNotFoundError("systemctl")
            return service_rc, f"{service_state}\n", ""
        return 1, "", f"unexpected command: {cmd}"

    def inspect_tls(host: str, _port: int, _timeout: float) -> dict[str, Any]:
        if cert_error is not None:
            raise cert_error
        return {
            "common_name": host,
            "not_after": "2026-12-01 00:00:00 GMT",
            "not_after_ts": _FIXED_NOW + cert_days * 86400.0,
        }

    def tcp_connect(_host: str, port: int, _timeout: float) -> bool:
        return open_map.get(port, False)

    return DoctorProbes(
        run_command=run_cmd,
        inspect_tls_cert=inspect_tls,
        tcp_connect=tcp_connect,
        local_hostnames=lambda: {"localhost", "127.0.0.1", "::1"},
        now_fn=lambda: _FIXED_NOW,
    )


def _write_secret(path: Path, value: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _checks_by_name(report: Any) -> dict[str, Any]:
    return {check.name: check for check in report.checks}


def test_parse_systemd_unit_execstart_jmap_and_escaping(tmp_path: Path) -> None:
    pw_file = tmp_path / "my dir" / "jmap%pw.txt"
    db_file = tmp_path / "state%dir" / "state.db"
    unit_text = render_systemd_unit(
        inbox="bot@mail.ts.net",
        allowed_senders=["alice@example.com", "bob@example.com"],
        transport="jmap",
        jmap_url="https://mail.ts.net:8444",
        jmap_username="quartz-bot",
        password_file=pw_file,
        state_db=db_file,
        cwd=tmp_path,
    )
    unit_path = tmp_path / "quartz-channel-email.service"
    unit_path.write_text(unit_text, encoding="utf-8")

    parsed = parse_systemd_unit_execstart(unit_path)
    assert parsed["transport"] == "jmap"
    assert parsed["inbox"] == "bot@mail.ts.net"
    assert parsed["jmap_url"] == "https://mail.ts.net:8444"
    assert parsed["jmap_username"] == "quartz-bot"
    assert parsed["password_file"] == pw_file
    assert parsed["state_db"] == db_file
    assert parsed["allow_senders"] == ("alice@example.com", "bob@example.com")


def test_parse_systemd_unit_execstart_edge_cases(tmp_path: Path) -> None:
    # Missing file returns empty dict cleanly
    assert parse_systemd_unit_execstart(tmp_path / "missing.service") == {}

    # Line continuations, comments, and --flag=value form
    custom = (
        "# comment\n"
        "[Service]\n"
        "ExecStart=/usr/bin/quartz channel email \\\n"
        "  --transport=jmap \\\n"
        "  --inbox=a@b.test \\\n"
        "  --jmap-url=https://b.test\n"
    )
    parsed_custom = parse_systemd_unit_execstart(custom)
    assert parsed_custom["transport"] == "jmap"
    assert parsed_custom["inbox"] == "a@b.test"
    assert parsed_custom["jmap_url"] == "https://b.test"


def test_run_channel_doctor_jmap_happy_path_autodiscovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "QUARTZ_CHANNEL_TRANSPORT",
        "QUARTZ_CHANNEL_INBOX",
        "QUARTZ_JMAP_URL",
        "QUARTZ_JMAP_USERNAME",
        "QUARTZ_CHANNEL_ALLOW",
        "QUARTZ_JMAP_PASSWORD",
    ):
        monkeypatch.delenv(var, raising=False)

    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)
    db_file = tmp_path / "state.db"
    store = ChannelStore(db_file)
    store.mark_channel_initialized("email")
    store.upsert_thread("email", "thr-1", "sess-1", "Hello")
    store.close()

    unit_path = tmp_path / "quartz-channel-email.service"
    unit_path.write_text(
        render_systemd_unit(
            inbox="bot@mail.ts.net",
            allowed_senders=["alice@example.com"],
            transport="jmap",
            jmap_url="https://mail.ts.net:8444",
            password_file=pw_file,
            state_db=db_file,
            cwd=tmp_path,
        ),
        encoding="utf-8",
    )

    async def _run() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport()) as client:
            return await run_channel_doctor(
                DoctorOptions(systemd_unit_path=unit_path),
                http_client=client,
                probes=_make_probes(),
            )

    report = asyncio.run(_run())
    assert report.ok is True
    assert report.transport == "jmap"
    assert report.inbox == "bot@mail.ts.net"
    checks = _checks_by_name(report)
    assert checks["config"].status == "pass"
    assert "systemd" in checks["config"].summary
    assert checks["credentials"].status == "pass"
    assert checks["tailscale"].status == "pass"
    assert checks["local_ports"].status == "pass"
    assert checks["tls_mail_ports"].status == "pass"
    assert "60d left" in checks["tls_mail_ports"].summary
    assert checks["jmap_discovery"].status == "pass"
    assert checks["service"].status == "pass"
    assert checks["state_db"].status == "pass"
    assert "1 thread(s)" in checks["state_db"].summary

    text = report.format_text()
    as_json = json.dumps(report.to_dict())
    assert "[PASS]" in text
    assert "Summary: OK" in text
    assert _SECRET_PW not in text
    assert _SECRET_PW not in as_json


def test_credentials_missing_empty_and_loose_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUARTZ_JMAP_PASSWORD", raising=False)
    missing_unit = tmp_path / "no-unit.service"

    # Missing password file -> fail
    async def _run_missing() -> Any:
        return await run_channel_doctor(
            DoctorOptions(
                transport="jmap",
                inbox="bot@mail.ts.net",
                jmap_url="https://mail.ts.net:8444",
                password_file=tmp_path / "missing.pw",
                state_db=tmp_path / "missing.db",
                systemd_unit_path=missing_unit,
            ),
            probes=_make_probes(),
        )

    missing_report = asyncio.run(_run_missing())
    assert missing_report.ok is False
    checks = _checks_by_name(missing_report)
    assert checks["credentials"].status == "fail"
    assert "chmod 600" in (checks["credentials"].remediation or "")
    assert checks["jmap_discovery"].status == "skip"

    # Loose permissions (0o644) -> warn on POSIX
    if os.name == "posix":
        pw_loose = _write_secret(tmp_path / "loose.pw", _SECRET_PW, mode=0o644)

        async def _run_loose() -> Any:
            async with httpx2.AsyncClient(transport=_make_jmap_transport()) as client:
                return await run_channel_doctor(
                    DoctorOptions(
                        transport="jmap",
                        inbox="bot@mail.ts.net",
                        jmap_url="https://mail.ts.net:8444",
                        password_file=pw_loose,
                        state_db=tmp_path / "missing.db",
                        systemd_unit_path=missing_unit,
                    ),
                    http_client=client,
                    probes=_make_probes(),
                )

        loose_report = asyncio.run(_run_loose())
        assert loose_report.ok is True
        checks_loose = _checks_by_name(loose_report)
        assert checks_loose["credentials"].status == "warn"
        assert "chmod 600" in (checks_loose["credentials"].remediation or "")
        assert _SECRET_PW not in loose_report.format_text()


def test_port_25_warning_and_tls_expiry_states(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)
    opts = DoctorOptions(
        transport="jmap",
        inbox="bot@mail.ts.net",
        jmap_url="https://mail.ts.net:8444",
        password_file=pw_file,
        state_db=tmp_path / "missing.db",
        systemd_unit_path=tmp_path / "no-unit.service",
    )

    async def _run(probes: DoctorProbes) -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport()) as client:
            return await run_channel_doctor(opts, http_client=client, probes=probes)

    # Port 25 open + cert expiring in 10d -> warnings, report.ok still True
    warn_report = asyncio.run(
        _run(
            _make_probes(
                ss_output="LISTEN 0 128 0.0.0.0:25 0.0.0.0:*\nLISTEN 0 128 [::]:25 [::]:*\n",
                cert_days=10.0,
            )
        )
    )
    assert warn_report.ok is True
    warn_checks = _checks_by_name(warn_report)
    assert warn_checks["local_ports"].status == "warn"
    assert "Port 25" in warn_checks["local_ports"].summary
    assert "smtp" in (warn_checks["local_ports"].remediation or "")
    assert warn_checks["tls_mail_ports"].status == "warn"
    assert "10d" in warn_checks["tls_mail_ports"].summary

    # Expired cert -> fail
    expired_report = asyncio.run(_run(_make_probes(cert_days=-3.0)))
    assert expired_report.ok is False
    assert _checks_by_name(expired_report)["tls_mail_ports"].status == "fail"
    assert "EXPIRED" in _checks_by_name(expired_report)["tls_mail_ports"].summary

    # SSL verification error -> fail
    ssl_err_report = asyncio.run(_run(_make_probes(cert_error=ssl.SSLCertVerificationError("hostname mismatch"))))
    assert ssl_err_report.ok is False
    assert _checks_by_name(ssl_err_report)["tls_mail_ports"].status == "fail"


def test_jmap_401_html_api_mismatch_and_tailscale_serve_routes(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)

    # HTTP 401 failure -> clear remediation & zero secret leak
    async def _run_401() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(session_status=401)) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    transport="jmap",
                    inbox="bot@mail.ts.net",
                    jmap_url="https://mail.ts.net:8444",
                    password_file=pw_file,
                    state_db=tmp_path / "missing.db",
                    systemd_unit_path=tmp_path / "no-unit.service",
                ),
                http_client=client,
                probes=_make_probes(),
            )

    r401 = asyncio.run(_run_401())
    assert r401.ok is False
    jmap_401 = _checks_by_name(r401)["jmap_discovery"]
    assert jmap_401.status == "fail"
    assert "401" in jmap_401.summary
    assert "password" in (jmap_401.remediation or "").lower()
    assert _SECRET_PW not in r401.format_text()
    assert _SECRET_PW not in json.dumps(r401.to_dict())

    # Port 443 Streamlit HTML mismatch & missing tailscale serve routes
    async def _run_mismatch() -> Any:
        async with httpx2.AsyncClient(
            transport=_make_jmap_transport(api_url="https://mail.ts.net/jmap/api", api_html=True)
        ) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    transport="jmap",
                    inbox="bot@mail.ts.net",
                    jmap_url="https://mail.ts.net",
                    password_file=pw_file,
                    state_db=tmp_path / "missing.db",
                    systemd_unit_path=tmp_path / "no-unit.service",
                ),
                http_client=client,
                probes=_make_probes(serve_output="https://mail.ts.net\n|-- / proxy http://127.0.0.1:8501\n"),
            )

    rm = asyncio.run(_run_mismatch())
    assert rm.ok is False
    m_checks = _checks_by_name(rm)
    assert m_checks["tailscale"].status == "warn"
    assert "/jmap" in m_checks["tailscale"].summary
    assert m_checks["jmap_discovery"].status == "fail"
    assert "non-JSON" in m_checks["jmap_discovery"].summary


def test_send_test_sends_proactive_email_and_reports_ids(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)
    methods: list[str] = []

    async def _run() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(captured_methods=methods)) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    transport="jmap",
                    inbox="bot@mail.ts.net",
                    jmap_url="https://mail.ts.net:8444",
                    password_file=pw_file,
                    allow_senders=("owner@example.com",),
                    send_test=True,
                    state_db=tmp_path / "missing.db",
                    systemd_unit_path=tmp_path / "no-unit.service",
                ),
                http_client=client,
                probes=_make_probes(),
            )

    report = asyncio.run(_run())
    assert report.ok is True
    send_check = _checks_by_name(report)["send_test"]
    assert send_check.status == "pass"
    assert "thr-test-1" in send_check.summary
    assert "msg-test-1" in send_check.summary
    assert "Email/set" in methods
    assert "EmailSubmission/set" in methods
    assert _SECRET_PW not in report.format_text()


def test_corrupt_state_db_and_failed_service_reported(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlite database")

    async def _run() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport()) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    transport="jmap",
                    inbox="bot@mail.ts.net",
                    jmap_url="https://mail.ts.net:8444",
                    password_file=pw_file,
                    state_db=corrupt_db,
                    systemd_unit_path=tmp_path / "no-unit.service",
                ),
                http_client=client,
                probes=_make_probes(service_rc=3, service_state="failed"),
            )

    report = asyncio.run(_run())
    assert report.ok is False
    checks = _checks_by_name(report)
    assert checks["service"].status == "fail"
    assert "journalctl" in (checks["service"].remediation or "")
    assert checks["state_db"].status == "fail"


def test_doctor_macos_launchd_and_remote_node_skips_local_serve(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.password", _SECRET_PW, mode=0o600)
    plist_path = tmp_path / "com.quartz.channel.email.plist"
    plist_path.write_text(
        render_launchd_plist(
            inbox="macmini@example.internal",
            allowed_senders=("user@example.internal",),
            jmap_url="https://laptop.tail999.ts.net",
            password_file=pw_file,
        ),
        encoding="utf-8",
    )

    parsed = parse_launchd_plist_args(plist_path)
    assert parsed["transport"] == "jmap"
    assert parsed["inbox"] == "macmini@example.internal"
    assert parsed["jmap_url"] == "https://laptop.tail999.ts.net"
    assert parsed["allow_senders"] == ("user@example.internal",)

    seen_cmds: list[list[str]] = []

    def run_cmd(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        seen_cmds.append(cmd)
        if cmd[:3] == ["tailscale", "status", "--json"]:
            # This machine is macmini, NOT laptop (remote Stalwart host)
            return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": "macmini.tail999.ts.net."}}), ""
        if cmd[:2] == ["launchctl", "list"]:
            return 0, '{\n "Label" = "com.quartz.channel.email";\n "PID" = 4242;\n};\n', ""
        raise AssertionError(f"Unexpected command on remote macOS node: {cmd}")

    probes = DoctorProbes(
        run_command=run_cmd,
        inspect_tls_cert=lambda _h, _p, _t: {"common_name": "laptop.tail999.ts.net", "days_remaining": 60.0},
        tcp_connect=lambda _h, _p, _t: True,
        local_hostnames=lambda: {"localhost", "127.0.0.1", "macmini"},
        now_fn=lambda: _FIXED_NOW,
    )

    async def _run() -> Any:
        async with httpx2.AsyncClient(
            transport=_make_jmap_transport(api_url="https://laptop.tail999.ts.net/jmap/api")
        ) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    launchd_plist_path=plist_path,
                    state_db=tmp_path / "missing.db",
                ),
                http_client=client,
                probes=probes,
            )

    report = asyncio.run(_run())
    assert report.ok is True
    checks = _checks_by_name(report)
    assert checks["config"].status == "pass"
    assert checks["tailscale"].status == "pass"
    assert "remote host" in checks["tailscale"].summary
    assert checks["local_ports"].status == "skip"
    assert checks["service"].status == "pass"
    assert "launchd" in checks["service"].summary
    assert "4242" in checks["service"].summary
    # Confirm `tailscale serve status` was never run on the remote node
    assert all(cmd[:2] != ["tailscale", "serve"] for cmd in seen_cmds)


def test_doctor_macos_crashed_launchd_job_reports_fail(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.password", _SECRET_PW, mode=0o600)
    plist_path = tmp_path / "com.quartz.channel.email.plist"
    plist_path.write_text(
        render_launchd_plist(
            inbox="macmini@example.internal",
            allowed_senders=("user@example.internal",),
            jmap_url="https://laptop.tail999.ts.net",
            password_file=pw_file,
        ),
        encoding="utf-8",
    )

    def run_cmd(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        if cmd[:3] == ["tailscale", "status", "--json"]:
            return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": "macmini.tail999.ts.net."}}), ""
        if cmd[:2] == ["launchctl", "list"]:
            return 0, '{\n "Label" = "com.quartz.channel.email";\n "LastExitStatus" = 256;\n};\n', ""
        raise AssertionError(f"Unexpected command: {cmd}")

    probes = DoctorProbes(
        run_command=run_cmd,
        inspect_tls_cert=lambda _h, _p, _t: {"common_name": "laptop.tail999.ts.net", "days_remaining": 60.0},
        tcp_connect=lambda _h, _p, _t: True,
        local_hostnames=lambda: {"localhost", "127.0.0.1", "macmini"},
        now_fn=lambda: _FIXED_NOW,
    )

    async def _run() -> Any:
        async with httpx2.AsyncClient(
            transport=_make_jmap_transport(api_url="https://laptop.tail999.ts.net/jmap/api")
        ) as client:
            return await run_channel_doctor(
                DoctorOptions(launchd_plist_path=plist_path, state_db=tmp_path / "missing.db"),
                http_client=client,
                probes=probes,
            )

    report = asyncio.run(_run())
    assert report.ok is False
    checks = _checks_by_name(report)
    assert checks["service"].status == "fail"
    assert "LastExitStatus=256" in checks["service"].summary


def test_doctor_tailscale_serve_substring_bug_and_send_test_remediation(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)

    # /.well-known/jmap present WITHOUT /jmap must warn about missing /jmap (no substring false pass)
    only_well_known = (
        "https://mail.ts.net (tailnet only)\n|-- /.well-known/jmap proxy http://127.0.0.1:8080/.well-known/jmap\n"
    )

    async def _run() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(api_url="https://mail.ts.net/jmap/api")) as client:
            return await run_channel_doctor(
                DoctorOptions(
                    transport="jmap",
                    inbox="bot@mail.ts.net",
                    jmap_url="https://mail.ts.net",
                    password_file=pw_file,
                    send_test=True,
                    state_db=tmp_path / "missing.db",
                    systemd_unit_path=tmp_path / "no-unit.service",
                ),
                http_client=client,
                probes=_make_probes(serve_output=only_well_known),
            )

    report = asyncio.run(_run())
    checks = _checks_by_name(report)
    assert checks["tailscale"].status == "warn"
    assert "/jmap" in checks["tailscale"].summary
    # --send-test missing recipient remediation must reference actual CLI flag --to (not --send-test-to)
    assert checks["send_test"].status == "fail"
    assert "--to <email>" in (checks["send_test"].remediation or "")
    assert "--send-test-to" not in (checks["send_test"].remediation or "")


def test_doctor_checks_custom_unit_and_plist_names(tmp_path: Path) -> None:
    pw_file = _write_secret(tmp_path / "agy.pw", _SECRET_PW, mode=0o600)
    custom_unit = tmp_path / "quartz-channel-agy.service"
    custom_unit.write_text(
        "[Service]\n"
        f"ExecStart=quartz channel email --transport jmap --inbox agy@example.internal "
        f"--jmap-url https://mail.ts.net --password-file {pw_file} --acp-direct\n",
        encoding="utf-8",
    )

    seen_cmds: list[list[str]] = []

    def run_cmd_linux(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        seen_cmds.append(list(cmd))
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return 0, "active\n", ""
        if cmd[:2] == ["tailscale", "status"]:
            return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": "other.ts.net."}}), ""
        return 1, "", "unsupported"

    async def _run_linux() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(api_url="https://mail.ts.net/jmap/api")) as client:
            return await run_channel_doctor(
                DoctorOptions(systemd_unit_path=custom_unit, state_db=tmp_path / "missing.db"),
                http_client=client,
                probes=DoctorProbes(
                    run_command=run_cmd_linux,
                    inspect_tls_cert=lambda _h, _p, _t: {"common_name": "mail.ts.net", "days_remaining": 60.0},
                    tcp_connect=lambda _h, _p, _t: True,
                    local_hostnames=lambda: {"localhost"},
                    now_fn=lambda: _FIXED_NOW,
                ),
            )

    report = asyncio.run(_run_linux())
    checks = _checks_by_name(report)
    assert checks["service"].status == "pass"
    assert "quartz-channel-agy.service" in checks["service"].summary
    assert ["systemctl", "--user", "is-active", "quartz-channel-agy.service"] in seen_cmds

    # macOS custom launchd plist label
    import plistlib

    custom_plist = tmp_path / "com.quartz.channel.agy.plist"
    custom_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.quartz.channel.agy",
                "ProgramArguments": [
                    "/usr/local/bin/quartz",
                    "channel",
                    "email",
                    "--transport",
                    "jmap",
                    "--inbox",
                    "agy@example.internal",
                    "--jmap-url",
                    "https://mail.ts.net",
                    "--password-file",
                    str(pw_file),
                    "--acp-direct",
                ],
            }
        )
    )
    seen_mac_cmds: list[list[str]] = []

    def run_cmd_mac(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        seen_mac_cmds.append(list(cmd))
        if cmd[:2] == ["launchctl", "list"]:
            return 0, '{\n\t"PID" = 4242;\n};\n', ""
        if cmd[:2] == ["tailscale", "status"]:
            return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": "other.ts.net."}}), ""
        return 1, "", "unsupported"

    async def _run_mac() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(api_url="https://mail.ts.net/jmap/api")) as client:
            return await run_channel_doctor(
                DoctorOptions(launchd_plist_path=custom_plist, state_db=tmp_path / "missing.db"),
                http_client=client,
                probes=DoctorProbes(
                    run_command=run_cmd_mac,
                    inspect_tls_cert=lambda _h, _p, _t: {"common_name": "mail.ts.net", "days_remaining": 60.0},
                    tcp_connect=lambda _h, _p, _t: True,
                    local_hostnames=lambda: {"localhost"},
                    now_fn=lambda: _FIXED_NOW,
                ),
            )

    mac_report = asyncio.run(_run_mac())
    mac_checks = _checks_by_name(mac_report)
    assert mac_checks["service"].status == "pass"
    assert "com.quartz.channel.agy" in mac_checks["service"].summary
    assert ["launchctl", "list", "com.quartz.channel.agy"] in seen_mac_cmds


def test_doctor_reads_channel_config_registry_first(tmp_path: Path) -> None:
    from quartz.channels.config import save_channel_entry

    pw_file = _write_secret(tmp_path / "jmap.pw", _SECRET_PW, mode=0o600)
    cfg_path = save_channel_entry(
        "email",
        {
            "kind": "email",
            "transport": "jmap",
            "inbox": "reg@example.internal",
            "jmap_url": "https://mail.ts.net",
            "password_file": str(pw_file),
            "state_db": str(tmp_path / "missing.db"),
            "allow_senders": ["owner@example.internal"],
        },
        path=tmp_path / "config.json",
        set_default=True,
    )

    async def _run() -> Any:
        async with httpx2.AsyncClient(transport=_make_jmap_transport(api_url="https://mail.ts.net/jmap/api")) as client:
            return await run_channel_doctor(
                DoctorOptions(config_path=cfg_path),
                http_client=client,
                probes=_make_probes(),
            )

    report = asyncio.run(_run())
    assert report.inbox == "reg@example.internal"
    checks = _checks_by_name(report)
    assert checks["config"].status == "pass"
    assert checks["config"].details["sources"]["inbox"] == "config"


def test_doctor_format_text_failed_shows_next_step() -> None:
    report = DoctorReport(
        transport="jmap",
        inbox=None,
        server_url=None,
        checks=(DoctorCheck(name="config", status="fail", summary="missing"),),
    )
    text = report.format_text()
    assert "Summary: FAILED" in text
    assert "Next: fix the first [FAIL] above, then re-run `quartz channel doctor`." in text


def test_doctor_format_text_ok_has_no_next_step() -> None:
    report = DoctorReport(
        transport="jmap",
        inbox=None,
        server_url=None,
        checks=(DoctorCheck(name="config", status="pass", summary="ok"),),
    )
    assert "Next:" not in report.format_text()
