"""Tests for the mailbox proxy server/client split."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from quartz.channels.jmap import JmapSession
from quartz.channels.mailbox_proxy import MailboxProxyServer, ProxyMailboxAdapter
from quartz.channels.types import (
    InboundAttachment,
    InboundMessage,
    OutboundAttachment,
    OutboundMessage,
    OutboundReply,
    OutboundSent,
)


def _msg(mid: str) -> InboundMessage:
    return InboundMessage(
        channel="email",
        thread_id="t1",
        message_id=mid,
        sender="human@q.network",
        sender_name="Human",
        subject="Hi",
        text=f"text-{mid}",
        raw_text=f"text-{mid}",
        timestamp="2026-12-28T00:00:00Z",
        labels=("$seen",),
        headers={"X-Test": "1"},
        attachments=(InboundAttachment("att-1", "a.txt", "text/plain", 5),),
        is_authenticated=True,
    )


class FakeAdapter:
    name = "email"
    self_address = "agent@q.network"

    def __init__(self) -> None:
        self._is_known: Callable[[str], bool] | None = None
        self._filter_unknown: Callable[[Sequence[str]], list[str]] | None = None
        self.messages = [_msg("m1"), _msg("m2")]
        self.sent_replies: list[tuple[OutboundReply, list[bytes]]] = []
        self.sent_threads: list[tuple[OutboundMessage, list[bytes]]] = []
        self.marked: list[str] = []
        self.keywords_calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False
        self._release = asyncio.Event()

    def set_known_check(self, fn: Callable[[str], bool] | None) -> None:
        self._is_known = fn

    def set_unknown_filter(self, fn: Callable[[Sequence[str]], list[str]] | None) -> None:
        self._filter_unknown = fn

    async def catch_up(self, on_message) -> int:
        ids = [m.message_id for m in self.messages]
        if self._filter_unknown is not None:
            ids = await asyncio.to_thread(self._filter_unknown, ids)
        elif self._is_known is not None:
            is_known = self._is_known
            known = await asyncio.to_thread(lambda: {mid for mid in ids if is_known(mid)})
            ids = [mid for mid in ids if mid not in known]
        by_id = {m.message_id: m for m in self.messages}
        count = 0
        for mid in ids:
            await on_message(by_id[mid])
            count += 1
        return count

    async def start(self, on_message) -> None:
        await on_message(self.messages[0])
        await self._release.wait()

    async def send_reply(self, reply: OutboundReply) -> str:
        self.sent_replies.append((reply, [Path(a.path).read_bytes() for a in reply.attachments]))
        return "sent-reply-1"

    async def send_new_thread(self, message: OutboundMessage) -> OutboundSent:
        self.sent_threads.append((message, [Path(a.path).read_bytes() for a in message.attachments]))
        return OutboundSent(thread_id="t-9", message_id="m-9")

    async def set_keywords(self, message_id: str, keywords) -> None:
        self.keywords_calls.append((message_id, dict(keywords)))

    async def mark_processed(self, message: InboundMessage) -> None:
        self.marked.append(message.message_id)

    async def download_attachment(self, message, attachment, dest_dir: Path) -> Path:
        path = Path(dest_dir) / attachment.filename
        path.write_bytes(b"download-bytes")
        return path

    async def discover_session(self) -> JmapSession:
        return JmapSession(
            account_id="acc-1",
            api_url="https://example.invalid/jmap/",
            upload_url=None,
            download_url=None,
            event_source_url=None,
            capabilities=frozenset({"urn:ietf:params:jmap:core"}),
            mailboxes_by_role={"inbox": "mb1", "drafts": "mb2", "sent": "mb3", "trash": "mb4"},
            junk_mailbox_ids=frozenset({"mb-junk"}),
            identity_id="id-1",
            identity_email=self.self_address,
        )

    async def close(self) -> None:
        self.closed = True
        self._release.set()


@contextlib.asynccontextmanager
async def _pair(tmp_path: Path, allowed_uids: set[int] | None = None):
    fake = FakeAdapter()
    server = MailboxProxyServer(
        fake,
        tmp_path / "proxy.sock",
        allowed_uids=allowed_uids if allowed_uids is not None else {os.getuid()},
    )
    await server.start()
    client = ProxyMailboxAdapter(tmp_path / "proxy.sock", name="email", self_address="agent@q.network")
    try:
        yield fake, client
    finally:
        await client.close()
        await server.close()


async def test_proxy_discover_and_identity(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (_fake, client):
        assert client.name == "email"
        assert client.self_address == "agent@q.network"
        session = await client.discover_session()
        assert session.account_id == "acc-1"
        assert session.identity_id == "id-1"
        assert session.identity_email == "agent@q.network"
        assert session.mailboxes_by_role == {"inbox": "mb1", "drafts": "mb2", "sent": "mb3", "trash": "mb4"}
        assert session.junk_mailbox_ids == frozenset({"mb-junk"})


async def test_proxy_catch_up_with_known_filter_reverse_rpc(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (_fake, client):
        client.set_known_check(lambda mid: mid == "m1")
        seen: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            seen.append(msg)

        count = await client.catch_up(on_message)
        assert count == 1
        assert [m.message_id for m in seen] == ["m2"]
        assert seen[0].attachments[0].filename == "a.txt"
        assert seen[0].headers == {"X-Test": "1"}


async def test_proxy_start_pushes_then_close(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (fake, client):
        got = asyncio.Event()
        seen: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            seen.append(msg)
            got.set()

        task = asyncio.create_task(client.start(on_message))
        await asyncio.wait_for(got.wait(), timeout=5)
        assert [m.message_id for m in seen] == ["m1"]
        await client.close()
        await asyncio.wait_for(task, timeout=5)
        # Client disconnect must not close the shared proxy adapter.
        assert fake.closed is False


async def test_proxy_client_close_does_not_poison_shared_adapter(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (fake, client):
        session = await client.discover_session()
        assert session.identity_email == "agent@q.network"
        await client.close()
        assert fake.closed is False
        # A fresh client can still use the same proxy server afterwards.
        client2 = ProxyMailboxAdapter(tmp_path / "proxy.sock", name="email", self_address="agent@q.network")
        try:
            session2 = await client2.discover_session()
            assert session2.account_id == "acc-1"
            sent = await client2.send_new_thread(
                OutboundMessage(recipient="human@q.network", subject="S", text="body")
            )
            assert sent.thread_id == "t-9"
        finally:
            await client2.close()
        assert fake.closed is False


async def test_proxy_send_reply_and_thread_attachments(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (fake, client):
        src = tmp_path / "hello.txt"
        src.write_bytes(b"hello-att")
        att = OutboundAttachment(path=src, filename="hello.txt", content_type="text/plain")
        result = await client.send_reply(
            OutboundReply(thread_id="t1", in_reply_to="m2", text="hi", attachments=(att,), recipient="human@q.network")
        )
        assert result == "sent-reply-1"
        reply, blobs = fake.sent_replies[0]
        assert reply.recipient == "human@q.network"
        assert blobs == [b"hello-att"]

        sent = await client.send_new_thread(
            OutboundMessage(recipient="human@q.network", subject="S", text="body", attachments=(att,))
        )
        assert sent == OutboundSent(thread_id="t-9", message_id="m-9")
        _msg_obj, blobs2 = fake.sent_threads[0]
        assert blobs2 == [b"hello-att"]


async def test_proxy_mark_keywords_download(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (fake, client):
        msg = _msg("m1")
        await client.mark_processed(msg)
        await client.set_keywords("m1", {"$seen": True})
        assert fake.marked == ["m1"]
        assert fake.keywords_calls == [("m1", {"$seen": True})]

        dest_dir = tmp_path / "dl"
        out = await client.download_attachment(msg, msg.attachments[0], dest_dir)
        assert out is not None
        assert out.read_bytes() == b"download-bytes"
        assert out.parent == dest_dir


async def test_proxy_rejects_wrong_uid(tmp_path: Path) -> None:
    async with _pair(tmp_path, allowed_uids={os.getuid() + 99991}) as (_fake, client):
        with pytest.raises((ConnectionError, RuntimeError, OSError)):
            await client.discover_session()



def test_build_adapter_mailbox_proxy() -> None:
    from quartz.channels.cli import build_channel_adapter, build_parser

    parser = build_parser()
    args = parser.parse_args(
        [
            "email",
            "--transport",
            "mailbox-proxy",
            "--proxy-socket",
            "/run/quartz-mail/quartz.sock",
            "--inbox",
            "quartz@q.network",
            "--allow",
            "user@example.internal",
        ]
    )
    adapter = build_channel_adapter(parser, args, inbox="quartz@q.network")
    assert isinstance(adapter, ProxyMailboxAdapter)
    assert adapter.self_address == "quartz@q.network"
    assert adapter._socket_path == Path("/run/quartz-mail/quartz.sock")


def test_render_mailbox_proxy_systemd_unit() -> None:
    from quartz.channels.cli import render_mailbox_proxy_systemd_unit

    unit = render_mailbox_proxy_systemd_unit(
        socket_path=Path("/run/quartz-mail/quartz.sock"),
        password_file=Path("/etc/quartz-channels/quartz.password"),
        service_user="quartzsvc",
        allowed_uids=[1000],
        inbox="quartz@q.network",
        jmap_url="https://mail.example.ts.net",
        slug="quartz",
    )
    assert "User=quartzsvc" in unit
    assert "RuntimeDirectory=quartz-mail-quartz" in unit
    assert "channel mailbox-proxy" in unit
    assert "--allowed-uid 1000" in unit
    assert "WantedBy=multi-user.target" in unit


def test_generate_secure_proxy_apply_script() -> None:
    from quartz.channels.setup import generate_secure_proxy_apply_script

    script = generate_secure_proxy_apply_script(
        human_user="alice",
        human_home=Path("/home/alice"),
        human_uid=1000,
        user_email="alice@q.network",
        agents=[
            {"inbox": "quartz@q.network", "acp_direct": False},
            {"inbox": "agy@q.network", "acp_direct": True},
        ],
        jmap_url="https://mail.example.ts.net",
        quartz_bin="quartz",
        webmail=True,
    )
    assert "ensure_user quartzsvc" in script
    assert "ensure_user agysvc" in script
    assert "ensure_user quartzmail" in script
    assert "/etc/quartz-channels/quartz.password" in script
    assert "/etc/quartz-channels/agy.password" in script
    assert "quartz-proxy-quartz.service" in script
    assert "quartz-proxy-agy.service" in script
    assert "--transport mailbox-proxy" in script
    assert "--proxy-socket /run/quartz-mail-agy/agy.sock" in script
    assert "shred -u" in script
    assert "u:sudobroker:r--" in script
    assert "--user daemon-reload" in script
    # Generated script must not embed any generated secret values.
    assert "token_urlsafe" not in script
    assert "BEGIN PRIVATE KEY" not in script


def test_setup_secure_proxy_cli_writes_apply_script(tmp_path: Path, capsys) -> None:
    from quartz.channels.cli import _handle_channel_cli

    _handle_channel_cli(
        [
            "setup",
            "--migrate-secure-proxy",
            "--yes",
            "--domain",
            "q.network",
            "--user-email",
            "user@example.internal",
            "--inbox",
            "quartz@q.network",
            "--extra-inbox",
            "agy@q.network",
            "--acp-direct",
            "--hostname",
            "mail.example.ts.net",
            "--output-dir",
            str(tmp_path),
        ]
    )
    out = capsys.readouterr().out
    script_path = tmp_path / "apply-secure-proxy.sh"
    assert script_path.is_file()
    assert f"sudo {script_path}" in out
    text = script_path.read_text()
    assert "quartz-proxy-quartz.service" in text
    assert "quartz-proxy-agy.service" in text



def _bind_unix_socket(path: Path) -> Path:
    import socket as _socket

    sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
    finally:
        sock.close()
    return path


def test_doctor_resolves_mailbox_proxy_unit(tmp_path: Path) -> None:
    from quartz.channels.doctor import (
        DoctorOptions,
        _check_config,
        _check_credentials,
        _resolve_config,
        parse_systemd_unit_execstart,
    )

    sock = _bind_unix_socket(tmp_path / "quartz.sock")
    unit = tmp_path / "quartz-channel-email.service"
    unit.write_text(
        "[Service]\n"
        f"ExecStart=quartz channel email --transport mailbox-proxy --proxy-socket {sock} "
        "--inbox quartz@q.network --allow user@example.internal\n"
    )
    parsed = parse_systemd_unit_execstart(unit)
    assert parsed["transport"] == "mailbox-proxy"
    assert parsed["proxy_socket"] == sock

    cfg = _resolve_config(DoctorOptions(systemd_unit_path=unit))
    assert cfg.transport == "mailbox-proxy"
    assert cfg.proxy_socket == sock
    assert _check_config(cfg).status == "pass"
    cred_check, secret = _check_credentials(cfg)
    assert cred_check.status == "pass"
    assert secret is None


async def test_doctor_discovery_via_proxy(tmp_path: Path) -> None:
    from quartz.channels.doctor import DoctorOptions, _check_jmap_discovery, _ResolvedConfig
    from quartz.channels.mailbox_proxy import MailboxProxyServer

    fake = FakeAdapter()
    sock = tmp_path / "proxy2.sock"
    server = MailboxProxyServer(fake, sock, allowed_uids={os.getuid()})
    await server.start()
    cfg = _ResolvedConfig(
        transport="mailbox-proxy",
        inbox="agent@q.network",
        jmap_url=None,
        jmap_username=None,
        password_file=tmp_path / "unused.password",
        state_db=tmp_path / "state.db",
        allow_senders=("user@example.internal",),
        unit_path=tmp_path / "quartz-channel-email.service",
        launchd_plist_path=tmp_path / "com.quartz.channel.email.plist",
        service_kind="systemd",
        sources={},
        proxy_socket=sock,
    )
    adapter = None
    try:
        check, adapter = await _check_jmap_discovery(cfg, DoctorOptions(), None, None)
        assert check.status == "pass"
        assert isinstance(adapter, ProxyMailboxAdapter)
    finally:
        if adapter is not None:
            await adapter.close()
        await server.close()



def test_provision_roles_roundtrip_and_plan(tmp_path: Path) -> None:
    from quartz.channels.stalwart_provision import (
        StalwartAccountSpec,
        StalwartProvisionSpec,
        _plan_account_changes,
        load_provision_spec,
        write_provision_spec,
    )

    spec = StalwartProvisionSpec(
        hostname="h.ts.net",
        domain="q.network",
        accounts=(StalwartAccountSpec(name="admin", password="pw-admin", roles="Admin"),),
    )
    path = write_provision_spec(spec, tmp_path / "spec.json")
    loaded = load_provision_spec(path)
    assert loaded.accounts[0].roles == "Admin"

    create, update, created, _updated = _plan_account_changes(
        [],
        "d1",
        (StalwartAccountSpec(name="admin", password="pw-admin", roles="Admin"),),
    )
    assert created == ["admin"]
    assert update == {}
    assert create["admin"]["roles"] == {"@type": "Admin"}

    existing = [{"id": "acc-q", "@type": "User", "name": "quartz", "domainId": "d1", "roles": {"@type": "User"}}]
    _create2, update2, _c2, updated2 = _plan_account_changes(
        existing,
        "d1",
        (StalwartAccountSpec(name="quartz", password="new-pw", roles="Admin"),),
    )
    assert updated2 == ["quartz"]
    assert update2["acc-q"]["roles"] == {"@type": "Admin"}


async def test_bootstrap_secret_persisted_to_file(tmp_path: Path, monkeypatch) -> None:
    import json as _json

    import quartz.channels.stalwart_provision as prov
    from quartz.channels.cli import _execute_provision_stalwart
    from quartz.channels.stalwart_provision import StalwartProvisionSpec, write_provision_spec

    async def _fake_wait(*_args, **_kwargs):
        return None

    async def _fake_bootstrap(*_args, **_kwargs):
        return {"username": "admin@q.network", "secret": "s3cr3t-value"}

    monkeypatch.setattr(prov, "wait_for_stalwart_jmap", _fake_wait)
    monkeypatch.setattr(prov, "bootstrap_stalwart", _fake_bootstrap)
    cred_file = tmp_path / "bootstrap-admin.json"
    monkeypatch.setenv("STALWART_ADMIN_CREDENTIALS_FILE", str(cred_file))
    spec_path = write_provision_spec(
        StalwartProvisionSpec(hostname="h.ts.net", domain="q.network"),
        tmp_path / "spec.json",
    )
    result = await _execute_provision_stalwart(
        phase="bootstrap",
        spec_path=spec_path,
        url="http://127.0.0.1:18080",
        admin_user="admin",
        admin_pass="recovery-pw",
        timeout_s=1.0,
    )
    assert result["username"] == "admin@q.network"
    assert result["admin_credentials_file"] == str(cred_file)
    assert "s3cr3t-value" not in str(result)
    saved = _json.loads(cred_file.read_text())
    assert saved["username"] == "admin@q.network"
    assert saved["password"] == "s3cr3t-value"


def test_generate_admin_repair_rotate_script() -> None:
    from quartz.channels.secure_repair import generate_admin_repair_rotate_script

    script = generate_admin_repair_rotate_script(
        human_user="alice",
        human_home=Path("/home/alice"),
        domain="q.network",
        user_email="alice@q.network",
        agent_inboxes=["quartz@q.network", "agy@q.network"],
        hostname="mail.example.ts.net",
        quartz_bin="quartz",
    )
    assert "--phase add-accounts --allow-update" in script
    assert "--phase raise-rate-limits" in script
    assert "openssl rand -base64 24" in script
    assert "admin@" in script
    assert "'roles': 'Admin'" in script
    assert "--set-path=/admin" in script
    assert "/etc/stalwart-admin/admin.txt" in script
    assert "/etc/quartz-channels/quartz.password" in script
    assert "export HOSTNAME DOMAIN SPEC_FILE" in script
    assert ".repair-work.XXXXXX" in script
    assert 'chown "$HUMAN_USER:$HUMAN_USER" "$SPEC_FILE"' in script
    assert '."echo "Next:' not in script
    assert "shred" in script


def test_setup_repair_cli_writes_script(tmp_path: Path, capsys) -> None:
    from quartz.channels.cli import _handle_channel_cli

    _handle_channel_cli(
        [
            "setup",
            "--repair-admin-rotate",
            "--yes",
            "--domain",
            "q.network",
            "--user-email",
            "user@example.internal",
            "--inbox",
            "quartz@q.network",
            "--extra-inbox",
            "agy@q.network",
            "--acp-direct",
            "--hostname",
            "mail.example.ts.net",
            "--output-dir",
            str(tmp_path),
        ]
    )
    out = capsys.readouterr().out
    script_path = tmp_path / "apply-admin-repair-rotate.sh"
    assert script_path.is_file()
    assert f"sudo {script_path}" in out
    assert "--allow-update" in script_path.read_text()



async def test_proxy_server_close_with_connected_subscriber(tmp_path: Path) -> None:
    fake = FakeAdapter()
    server = MailboxProxyServer(fake, tmp_path / "proxy.sock", allowed_uids={os.getuid()})
    await server.start()
    client = ProxyMailboxAdapter(tmp_path / "proxy.sock", name="email", self_address="agent@q.network")
    got = asyncio.Event()
    seen: list[InboundMessage] = []

    async def on_message(msg: InboundMessage) -> None:
        seen.append(msg)
        got.set()

    start_task = asyncio.create_task(client.start(on_message))
    await asyncio.wait_for(got.wait(), timeout=5)
    assert [m.message_id for m in seen] == ["m1"]
    await asyncio.wait_for(server.close(), timeout=5)
    await asyncio.wait_for(start_task, timeout=5)
    await client.close()



def test_setup_secure_fresh_generates_proxy_layout(tmp_path: Path) -> None:
    import subprocess

    from quartz.channels.setup import run_channel_setup

    out_dir = tmp_path / "out"
    systemd_dir = tmp_path / "systemd"
    result = run_channel_setup(
        mode="stalwart-native",
        secure_proxy=True,
        yes=True,
        hostname="mail.example.ts.net",
        domain="q.network",
        user_email="user@q.network",
        inbox="quartz@q.network",
        extra_inboxes=("agy@q.network",),
        output_dir=out_dir,
        systemd_unit_dir=systemd_dir,
        launchd_agents_dir=tmp_path / "launchd",
        install_service=True,
        webmail=True,
        reset=False,
    )
    worker_unit = (systemd_dir / "quartz-channel-email.service").read_text()
    assert "--transport mailbox-proxy" in worker_unit
    assert "--proxy-socket /run/quartz-mail-quartz/quartz.sock" in worker_unit
    assert "--password-file" not in worker_unit

    apply_script = out_dir / "apply-stalwart.sh"
    assert apply_script.is_file()
    text = apply_script.read_text()
    assert "quartz-proxy-quartz.service" in text
    assert "quartz-proxy-agy.service" in text
    assert "User=quartzsvc" in text
    assert "/etc/quartz-channels/agy.password" in text
    assert "--phase raise-rate-limits" in text
    assert "bootstrap-admin.json" in text
    assert text.index('trap cleanup EXIT') < text.index("HUMAN_USER=")
    assert text.index("HUMAN_USER=") < text.index('echo "==> Configuring Stalwart memory drop-in')
    assert 'STALWART_ADMIN_CREDENTIALS_FILE="$(dirname "${SPEC_FILE}")/bootstrap-admin.json"' in text
    assert "install -o root -g root -m 0600" in text
    assert "--set-path=/admin" in text
    syntax = subprocess.run(["bash", "-n", str(apply_script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    registry = (out_dir / "config.json").read_text()
    assert "mailbox-proxy" in registry
    assert "/etc/quartz-channels/quartz.password" in registry
    assert result.apply_script == apply_script



def test_peer_uid_darwin_mocked(monkeypatch) -> None:
    import socket as _socket
    import struct as _struct
    import sys as _sys

    from quartz.channels.mailbox_proxy import peer_uid

    class _FakeSock:
        def getsockopt(self, level, opt, buflen):
            assert level == 0
            assert opt == getattr(_socket, "LOCAL_PEERCRED", 1)
            return _struct.pack("II", 0, 4242) + b"\x00" * (buflen - 8)

    monkeypatch.setattr(_sys, "platform", "darwin")
    assert peer_uid(_FakeSock()) == 4242


def test_render_launchd_mailbox_proxy_worker_and_daemon() -> None:
    from quartz.channels.setup import render_launchd_plist, render_mailbox_proxy_launchd_plist

    worker = render_launchd_plist(
        inbox="testmac@q.network",
        allowed_senders=["user@example.internal"],
        transport="mailbox-proxy",
        proxy_socket=Path("/tmp/quartz-mail-testmac/testmac.sock"),
        label="com.quartz.channel.testmac",
    )
    assert "mailbox-proxy" in worker
    assert "/tmp/quartz-mail-testmac/testmac.sock" in worker
    assert "password-file" not in worker
    assert "com.quartz.channel.testmac" in worker

    daemon = render_mailbox_proxy_launchd_plist(
        socket_path=Path("/tmp/quartz-mail-testmac/testmac.sock"),
        password_file=Path("/Library/Quartz/channels/testmac.password"),
        service_user="quartztestmac",
        allowed_uids=[501],
        inbox="testmac@q.network",
        jmap_url="https://mail.example.ts.net",
        slug="testmac",
    )
    assert "com.quartz.mailbox.proxy.testmac" in daemon
    assert "<key>UserName</key>" in daemon
    assert "quartztestmac" in daemon
    assert "--allowed-uid" in daemon
    assert "<key>KeepAlive</key>" in daemon


def test_setup_remote_node_secure_macos_generates_apply_script(tmp_path: Path) -> None:
    import subprocess

    from quartz.channels.setup import run_channel_setup

    out_dir = tmp_path / "out"
    launch_dir = tmp_path / "launch"
    run_channel_setup(
        mode="remote-node",
        secure_proxy=True,
        target_platform="darwin",
        yes=True,
        domain="q.network",
        user_email="user@q.network",
        inbox="testmac@q.network",
        hostname="host.tail1234.ts.net",
        password="testpw",
        output_dir=out_dir,
        launchd_agents_dir=launch_dir,
        install_service=True,
    )
    worker_plist = launch_dir / "com.quartz.channel.testmac.plist"
    assert worker_plist.is_file()
    worker_text = worker_plist.read_text()
    assert "mailbox-proxy" in worker_text
    assert "/tmp/quartz-mail-testmac/testmac.sock" in worker_text
    assert "password-file" not in worker_text

    apply_script = out_dir / "apply-secure-remote-testmac.sh"
    assert apply_script.is_file()
    text = apply_script.read_text()
    assert "sysadminctl -addUser" in text
    assert "allow search" in text
    assert text.index("allow search") < text.index("launchctl bootstrap system")
    assert "dscl . -create /Groups/$SVC" in text
    assert any("sysadminctl -addUser" in ln and "2>&1" in ln for ln in text.splitlines())
    assert text.index("/Library/Quartz/home") < text.index("sysadminctl -addUser")
    assert "/Library/Quartz/channels/testmac.password" in text
    assert "launchctl bootstrap system" in text
    assert "com.quartz.mailbox.proxy.testmac" in text
    assert 'while [ "$P" != "/" ] && [ "$P" != "$HUMAN_HOME" ]' in text
    syntax = subprocess.run(["bash", "-n", str(apply_script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr


async def test_proxy_concurrent_start_and_catch_up_share_connection(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (_fake, client):
        seen: list[str] = []
        got = asyncio.Event()

        async def on_message(msg: InboundMessage) -> None:
            seen.append(msg.message_id)
            got.set()

        start_task = asyncio.create_task(client.start(on_message))
        count = await client.catch_up(on_message)
        await asyncio.wait_for(got.wait(), timeout=5)
        assert count == 2
        assert "m1" in seen
        assert "m2" in seen
        await client.close()
        await asyncio.wait_for(start_task, timeout=5)


async def test_proxy_event_handler_can_call_rpc_without_deadlock(tmp_path: Path) -> None:
    async with _pair(tmp_path) as (fake, client):
        marked_done = asyncio.Event()

        async def on_message(msg: InboundMessage) -> None:
            # Making a proxy RPC from inside an inbound event callback must not deadlock _RpcConnection.run().
            await client.mark_processed(msg)
            marked_done.set()

        start_task = asyncio.create_task(client.start(on_message))
        await asyncio.wait_for(marked_done.wait(), timeout=5)
        assert fake.marked == ["m1"]
        await client.close()
        await asyncio.wait_for(start_task, timeout=5)


def test_secure_native_apply_uses_actual_user_localpart(tmp_path: Path) -> None:
    from quartz.channels.setup import generate_native_apply_script

    script = generate_native_apply_script(
        hostname="mail.tail1234.ts.net",
        spec_path=tmp_path / "spec.json",
        webmail=True,
        secure_proxy=True,
        secure_context={
            "human_user": "alice",
            "human_home": tmp_path,
            "human_uid": 1000,
            "user_email": "alice@example.internal",
            "agent_inboxes": ["quartz@example.internal"],
        },
    )
    assert "'alice': ('/etc/quartz-mail/webmail.password', 'quartzmail')" in script



def test_append_account_credentials_dedupes_same_address(tmp_path: Path) -> None:
    from quartz.channels.setup import _append_account_credentials
    from quartz.channels.stalwart_provision import StalwartAccountSpec

    creds = tmp_path / "stalwart-credentials.txt"
    for pw in ("first-pw", "second-pw"):
        _append_account_credentials(
            creds,
            account=StalwartAccountSpec(name="testmac", password=pw, description="Remote Quartz daemon"),
            domain="q.network",
            remote_setup_command="quartz channel setup --mode remote-node",
        )
    text = creds.read_text()
    assert text.count("Added Account: testmac@q.network") == 1
    assert "second-pw" in text
    assert "first-pw" not in text
