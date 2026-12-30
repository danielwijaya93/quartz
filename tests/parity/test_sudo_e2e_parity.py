"""Layer 4B — Full Cross-Language ``quartz sudo`` Biometric ES256 WebAuthn E2E Parity Test.

Spawns real Go ``dist/quartz-go sudo broker`` and ``dist/quartz-go sudo web``
subprocesses configured from a Python-format ``credentials.json`` and
``config.json``, sends real Python ``quartz.sudo.protocol.ipc_call`` requests
over ``req.sock``, performs real ES256 WebAuthn assertion signing and approval
(and denial) over ``web.sock``, and verifies the blocking IPC responses and
``audit.jsonl`` records.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from quartz.sudo.protocol import ipc_call
from quartz.sudo.webauthn import (
    COSE_ALG_ES256,
    FLAG_UP,
    FLAG_UV,
    StoredCredential,
    b64url_encode,
    load_credentials,
    save_credentials,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GO_BIN = REPO_ROOT / "dist" / "quartz-go"


class _UnixHTTPConnection(http.client.HTTPConnection):
    """Minimal HTTP/1.1 client speaking over a Unix domain socket."""

    def __init__(self, sock_path: Path, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = str(sock_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def _unix_http(
    sock_path: Path,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = _UnixHTTPConnection(sock_path, timeout=timeout)
    try:
        req_headers: dict[str, str] = {"Host": "test.tailnet.ts.net:9443"}
        if headers:
            req_headers.update(headers)
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _make_es256_assertion(
    *,
    priv: ec.EllipticCurvePrivateKey,
    cred_id_b64: str,
    rp_id: str,
    origin: str,
    challenge_b64: str,
    flags: int = FLAG_UP | FLAG_UV,
    sign_count: int = 2,
) -> dict[str, Any]:
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sign_count)
    client_data = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": challenge_b64,
            "origin": origin,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    signed = auth_data + hashlib.sha256(client_data).digest()
    sig = priv.sign(signed, ec.ECDSA(hashes.SHA256()))
    return {
        "id": cred_id_b64,
        "type": "public-key",
        "response": {
            "clientDataJSON": b64url_encode(client_data),
            "authenticatorData": b64url_encode(auth_data),
            "signature": b64url_encode(sig),
        },
    }


def _wait_for_sockets_and_health(
    req_sock: Path,
    ctrl_sock: Path,
    web_sock: Path,
    procs: list[subprocess.Popen[str]],
    timeout: float = 5.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for p in procs:
            if p.poll() is not None:
                stdout, stderr = p.communicate(timeout=1.0)
                raise AssertionError(
                    f"Go subprocess exited early (rc={p.returncode})\nstdout={stdout}\nstderr={stderr}"
                )
        if req_sock.exists() and ctrl_sock.exists() and web_sock.exists():
            try:
                status, _, body = _unix_http(web_sock, "GET", "/healthz", timeout=1.0)
                if status == 200 and b'"quartz-sudo-web"' in body:
                    return
            except OSError:
                pass
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for req.sock, ctrl.sock, web.sock, and /healthz")


def _poll_pending_request_id(
    web_sock: Path,
    *,
    exclude: set[str] | None = None,
    timeout: float = 5.0,
) -> tuple[str, str]:
    """Poll GET /pending HTML over web.sock (neither Python nor Go exposes /api/pending)."""
    exclude = exclude or set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, _, data = _unix_http(web_sock, "GET", "/pending", timeout=2.0)
        assert status == 200, f"GET /pending returned HTTP {status}: {data!r}"
        html_body = data.decode("utf-8", errors="replace")
        for rid in re.findall(r'href="/r/([^"]+)"', html_body):
            if rid not in exclude:
                return rid, html_body
        time.sleep(0.03)
    raise AssertionError("Timed out waiting for pending request to appear on GET /pending")


def _read_audit_events(audit_log: Path) -> list[dict[str, Any]]:
    if not audit_log.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in audit_log.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events


def _wait_audit_event(
    audit_log: Path,
    event_name: str,
    request_id: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for ev in _read_audit_events(audit_log):
            if ev.get("event") == event_name and ev.get("request_id") == request_id:
                return ev
        time.sleep(0.02)
    raise AssertionError(f"Audit event {event_name!r} for {request_id!r} not found in {_read_audit_events(audit_log)}")


def _stop_procs(procs: list[subprocess.Popen[str]]) -> None:
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        if p.poll() is None:
            try:
                p.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2.0)


@pytest.mark.skipif(not GO_BIN.exists(), reason=f"Go binary not built: {GO_BIN}")
def test_python_req_to_go_sudo_broker_web_es256_approval(tmp_path: Path) -> None:
    rp_id = "test.tailnet.ts.net"
    origin = f"https://{rp_id}:9443"

    req_sock = tmp_path / "req.sock"
    ctrl_sock = tmp_path / "ctrl.sock"
    web_sock = tmp_path / "web.sock"
    creds_file = tmp_path / "credentials.json"
    audit_log = tmp_path / "audit.jsonl"
    config_file = tmp_path / "config.json"
    notify_file = tmp_path / "notify.json"

    # Generate synthetic ES256 (P-256) keypair and save Python-format credentials.json (0600)
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    cred_id_b64 = b64url_encode(os.urandom(32))
    stored_cred = StoredCredential(
        credential_id=cred_id_b64,
        alg=COSE_ALG_ES256,
        public_key_pem=pub_pem,
        sign_count=1,
        label="Parity Test Passkey",
        transports=["internal"],
        aaguid="00000000-0000-0000-0000-000000000000",
        backed_up=False,
        registered_at=time.time(),
    )
    save_credentials(creds_file, [stored_cred])
    assert (creds_file.stat().st_mode & 0o777) == 0o600

    config_file.write_text(
        json.dumps(
            {
                "rp_id": rp_id,
                "origin": origin,
                "allowed_uids": [os.getuid()],
                "req_sock": str(req_sock),
                "ctrl_sock": str(ctrl_sock),
                "web_sock": str(web_sock),
                "credentials_file": str(creds_file),
                "audit_log": str(audit_log),
                "exec_cwd": str(tmp_path),
                "deny_cooldown_s": 5,
                "cooldown_s": 60,
            }
        ),
        encoding="utf-8",
    )
    notify_file.write_text(json.dumps({"type": "none"}), encoding="utf-8")

    broker_proc = subprocess.Popen(
        [str(GO_BIN), "sudo", "broker", "--config", str(config_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    web_proc = subprocess.Popen(
        [
            str(GO_BIN),
            "sudo",
            "web",
            "--config",
            str(config_file),
            "--notify-config",
            str(notify_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    procs = [broker_proc, web_proc]

    try:
        _wait_for_sockets_and_health(req_sock, ctrl_sock, web_sock, procs)

        # ------------------------------------------------------------------
        # 1. Approval flow: blocking Python ipc_call -> ES256 WebAuthn approve
        # ------------------------------------------------------------------
        approve_box: dict[str, Any] = {}

        def _run_approved_req() -> None:
            try:
                approve_box["result"] = ipc_call(
                    req_sock,
                    {
                        "action": "request",
                        "reason": "parity e2e test",
                        "argv": ["/bin/echo", "biometric-parity-ok"],
                        "wait": True,
                    },
                    timeout=15.0,
                )
            except BaseException as exc:  # pragma: no cover - surfaced on join
                approve_box["error"] = exc

        t_approve = threading.Thread(target=_run_approved_req, daemon=True)
        t_approve.start()

        req_id, pending_html = _poll_pending_request_id(web_sock)
        assert "parity e2e test" in pending_html

        status, _, opt_raw = _unix_http(
            web_sock,
            "POST",
            f"/api/r/{req_id}/options",
            body={},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert status == 200, f"options returned HTTP {status}: {opt_raw!r}"
        opt_data = json.loads(opt_raw.decode("utf-8"))
        assert opt_data["ok"] is True
        challenge_b64 = opt_data["options"]["challenge"]
        command_hash = opt_data["command_hash"]

        assertion = _make_es256_assertion(
            priv=priv,
            cred_id_b64=cred_id_b64,
            rp_id=rp_id,
            origin=origin,
            challenge_b64=challenge_b64,
            sign_count=2,
        )
        status, _, app_raw = _unix_http(
            web_sock,
            "POST",
            f"/api/r/{req_id}/approve",
            body={"assertion": assertion, "command_hash": command_hash},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert status == 200, f"approve returned HTTP {status}: {app_raw!r}"
        app_data = json.loads(app_raw.decode("utf-8"))
        assert app_data["ok"] is True
        assert app_data["auth_ok"] is True

        t_approve.join(timeout=10.0)
        assert not t_approve.is_alive(), "Approved Python ipc_call did not unblock"
        assert "error" not in approve_box, f"ipc_call raised: {approve_box.get('error')!r}"
        res = approve_box["result"]
        assert res["ok"] is True
        assert res["exit_code"] == 0
        assert res["stdout"] == "biometric-parity-ok\n"

        # Verify Go persisted updated sign_count in Python-readable credentials.json
        reloaded = load_credentials(creds_file)
        assert len(reloaded) == 1
        assert reloaded[0].sign_count == 2

        # Verify audit.jsonl recorded both approval and execution completion
        approved_ev = _wait_audit_event(audit_log, "request_approved", req_id)
        assert approved_ev["credential_id"] == cred_id_b64
        exec_ev = _wait_audit_event(audit_log, "exec_finished", req_id)
        assert exec_ev["exit_code"] == 0

        # ------------------------------------------------------------------
        # 2. Denial flow: blocking Python ipc_call -> POST /api/r/<id>/deny
        # ------------------------------------------------------------------
        deny_box: dict[str, Any] = {}

        def _run_denied_req() -> None:
            try:
                deny_box["result"] = ipc_call(
                    req_sock,
                    {
                        "action": "request",
                        "reason": "parity e2e deny",
                        "argv": ["/bin/echo", "should-not-run"],
                        "wait": True,
                    },
                    timeout=15.0,
                )
            except BaseException as exc:  # pragma: no cover - surfaced on join
                deny_box["error"] = exc

        t_deny = threading.Thread(target=_run_denied_req, daemon=True)
        t_deny.start()

        deny_id, deny_html = _poll_pending_request_id(web_sock, exclude={req_id})
        assert "parity e2e deny" in deny_html

        status, _, deny_raw = _unix_http(
            web_sock,
            "POST",
            f"/api/r/{deny_id}/deny",
            body={"pause": False},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert status == 200, f"deny returned HTTP {status}: {deny_raw!r}"
        deny_data = json.loads(deny_raw.decode("utf-8"))
        assert deny_data["ok"] is True

        t_deny.join(timeout=10.0)
        assert not t_deny.is_alive(), "Denied Python ipc_call did not unblock"
        assert "error" not in deny_box, f"ipc_call raised: {deny_box.get('error')!r}"
        deny_res = deny_box["result"]
        assert deny_res["ok"] is False

        _wait_audit_event(audit_log, "request_denied", deny_id)
    finally:
        _stop_procs(procs)
