"""Security and end-to-end tests for ``quartz.sudo`` (WebAuthn + Broker + Web UI)."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from quartz.sudo.broker import BrokerConfig, SudoBroker, serve_broker
from quartz.sudo.protocol import (
    ValidationError,
    ipc_call,
    snapshot_file_arguments,
    validate_command,
    verify_file_snapshots,
)
from quartz.sudo.web import serve_web
from quartz.sudo.webauthn import (
    COSE_ALG_EDDSA,
    COSE_ALG_ES256,
    FLAG_AT,
    FLAG_UP,
    FLAG_UV,
    WebAuthnError,
    b64url_encode,
    load_credentials,
    verify_assertion,
    verify_registration,
)

# ---------------------------------------------------------------------------
# Minimal CBOR encoder (test helper only) to craft real WebAuthn objects
# ---------------------------------------------------------------------------


def _cbor_uint(major: int, val: int) -> bytes:
    prefix = major << 5
    if val < 24:
        return bytes([prefix | val])
    if val < 256:
        return bytes([prefix | 24, val])
    if val < 65536:
        return bytes([prefix | 25]) + struct.pack(">H", val)
    return bytes([prefix | 26]) + struct.pack(">I", val)


def _cbor_encode(obj: Any) -> bytes:
    if isinstance(obj, int):
        if obj >= 0:
            return _cbor_uint(0, obj)
        return _cbor_uint(1, -1 - obj)
    if isinstance(obj, bytes):
        return _cbor_uint(2, len(obj)) + obj
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        return _cbor_uint(3, len(raw)) + raw
    if isinstance(obj, dict):
        out = bytearray(_cbor_uint(5, len(obj)))
        for k, v in obj.items():
            out.extend(_cbor_encode(k))
            out.extend(_cbor_encode(v))
        return bytes(out)
    raise TypeError(f"Unsupported test CBOR type: {type(obj)}")


def _make_es256_registration(
    *,
    rp_id: str,
    origin: str,
    challenge_b64: str,
    flags: int = FLAG_UP | FLAG_UV | FLAG_AT,
    sign_count: int = 1,
) -> tuple[ec.EllipticCurvePrivateKey, bytes, dict[str, Any]]:
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    cose_key = {
        1: 2,  # EC2
        3: COSE_ALG_ES256,
        -1: 1,  # P-256
        -2: nums.x.to_bytes(32, "big"),
        -3: nums.y.to_bytes(32, "big"),
    }
    cred_id = os.urandom(32)
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    aaguid = bytes(16)
    auth_data = (
        rp_hash
        + bytes([flags])
        + struct.pack(">I", sign_count)
        + aaguid
        + struct.pack(">H", len(cred_id))
        + cred_id
        + _cbor_encode(cose_key)
    )
    att_obj = _cbor_encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
    client_data = json.dumps({"type": "webauthn.create", "challenge": challenge_b64, "origin": origin}).encode("utf-8")
    resp_json = {
        "id": b64url_encode(cred_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": b64url_encode(client_data),
            "attestationObject": b64url_encode(att_obj),
            "transports": ["internal"],
        },
    }
    return priv, cred_id, resp_json


def _make_ed25519_registration(
    *,
    rp_id: str,
    origin: str,
    challenge_b64: str,
) -> tuple[ed25519.Ed25519PrivateKey, bytes, dict[str, Any]]:
    priv = ed25519.Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes_raw()
    cose_key = {1: 1, 3: COSE_ALG_EDDSA, -1: 6, -2: pub_raw}
    cred_id = os.urandom(32)
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = (
        rp_hash
        + bytes([FLAG_UP | FLAG_UV | FLAG_AT])
        + struct.pack(">I", 0)
        + bytes(16)
        + struct.pack(">H", len(cred_id))
        + cred_id
        + _cbor_encode(cose_key)
    )
    att_obj = _cbor_encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
    client_data = json.dumps({"type": "webauthn.create", "challenge": challenge_b64, "origin": origin}).encode("utf-8")
    resp_json = {
        "id": b64url_encode(cred_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": b64url_encode(client_data),
            "attestationObject": b64url_encode(att_obj),
            "transports": ["internal"],
        },
    }
    return priv, cred_id, resp_json


def _make_assertion(
    *,
    priv: ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey,
    cred_id: bytes,
    rp_id: str,
    origin: str,
    challenge_b64: str,
    flags: int = FLAG_UP | FLAG_UV,
    sign_count: int = 2,
) -> dict[str, Any]:
    rp_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sign_count)
    client_data = json.dumps({"type": "webauthn.get", "challenge": challenge_b64, "origin": origin}).encode("utf-8")
    signed = auth_data + hashlib.sha256(client_data).digest()
    if isinstance(priv, ec.EllipticCurvePrivateKey):
        sig = priv.sign(signed, ec.ECDSA(hashes.SHA256()))
    else:
        sig = priv.sign(signed)
    return {
        "id": b64url_encode(cred_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": b64url_encode(client_data),
            "authenticatorData": b64url_encode(auth_data),
            "signature": b64url_encode(sig),
        },
    }


# ---------------------------------------------------------------------------
# 1. Command validation & TOCTOU tests
# ---------------------------------------------------------------------------


def test_validate_command_security(tmp_path: Path) -> None:
    # Relative binary rejected
    with pytest.raises(ValidationError, match="absolute"):
        validate_command(["id"], "check id")

    # Control characters & bidi spoofing rejected
    with pytest.raises(ValidationError, match="control"):
        validate_command(["/usr/bin/id", "foo\nbar"], "check id")
    with pytest.raises(ValidationError, match="directional"):
        validate_command(["/usr/bin/id", "foo\u202ebar"], "check id")
    with pytest.raises(ValidationError, match="control"):
        validate_command(["/usr/bin/id"], "bad\rreason")

    # User-owned script outside trusted dirs rejected
    script = tmp_path / "evil.sh"
    script.write_text("#!/bin/sh\necho pwned\n")
    script.chmod(0o755)
    with pytest.raises(ValidationError, match="outside trusted"):
        validate_command([str(script)], "run evil")

    # Valid root-owned binary passes
    resolved, argv = validate_command(["/usr/bin/id", "-u"], "check uid")
    assert os.path.isabs(resolved)
    assert argv == ["/usr/bin/id", "-u"]


def test_file_argument_toctou_detection(tmp_path: Path) -> None:
    cfg = tmp_path / "payload.conf"
    cfg.write_text("safe=true\n")
    snaps = snapshot_file_arguments(["/usr/bin/cat", str(cfg)])
    assert str(cfg) in snaps
    verify_file_snapshots(snaps)

    # Mutate file after snapshot -> TOCTOU must be blocked
    cfg.write_text("safe=false\n")
    with pytest.raises(ValidationError, match=r"TOCTOU|modified"):
        verify_file_snapshots(snaps)

    # Zero-race symlink-to-root-file TOCTOU bypass must be snapshotted and blocked!
    root_target = Path("/etc/hosts")
    if root_target.is_file():
        sym = tmp_path / "payload_link"
        sym.symlink_to(root_target)
        sym_snaps = snapshot_file_arguments(["/usr/bin/cat", str(sym)])
        assert str(sym) in sym_snaps
        # Flip symlink to attacker-controlled file
        evil = tmp_path / "evil.sh"
        evil.write_text("echo pwned\n")
        sym.unlink()
        sym.symlink_to(evil)
        with pytest.raises(ValidationError, match=r"TOCTOU|realpath"):
            verify_file_snapshots(sym_snaps)


# ---------------------------------------------------------------------------
# 2. WebAuthn cryptographic verification tests
# ---------------------------------------------------------------------------


def test_webauthn_es256_and_ed25519_roundtrip() -> None:
    rp_id = "laptop.tail999.ts.net"
    origin = f"https://{rp_id}:9443"

    # ES256
    reg_chal = b64url_encode(os.urandom(32))
    priv, cred_id, reg_resp = _make_es256_registration(rp_id=rp_id, origin=origin, challenge_b64=reg_chal)
    stored = verify_registration(
        response_json=reg_resp,
        expected_challenge_b64=reg_chal,
        expected_rp_id=rp_id,
        expected_origin=origin,
    )
    assert stored.alg == COSE_ALG_ES256

    auth_chal = b64url_encode(os.urandom(32))
    assertion = _make_assertion(
        priv=priv, cred_id=cred_id, rp_id=rp_id, origin=origin, challenge_b64=auth_chal, sign_count=2
    )
    matched = verify_assertion(
        response_json=assertion,
        credentials=[stored],
        expected_challenge_b64=auth_chal,
        expected_rp_id=rp_id,
        expected_origin=origin,
    )
    assert matched.sign_count == 2

    # Replaying same sign_count=2 must fail
    with pytest.raises(WebAuthnError, match="signCount"):
        verify_assertion(
            response_json=assertion,
            credentials=[stored],
            expected_challenge_b64=auth_chal,
            expected_rp_id=rp_id,
            expected_origin=origin,
        )

    # Missing UV (biometrics) flag must fail
    no_uv = _make_assertion(
        priv=priv, cred_id=cred_id, rp_id=rp_id, origin=origin, challenge_b64=auth_chal, flags=FLAG_UP, sign_count=3
    )
    with pytest.raises(WebAuthnError, match="UV"):
        verify_assertion(
            response_json=no_uv,
            credentials=[stored],
            expected_challenge_b64=auth_chal,
            expected_rp_id=rp_id,
            expected_origin=origin,
        )

    # Wrong origin must fail
    bad_origin = _make_assertion(
        priv=priv, cred_id=cred_id, rp_id=rp_id, origin="https://evil.example", challenge_b64=auth_chal, sign_count=3
    )
    with pytest.raises(WebAuthnError, match="origin"):
        verify_assertion(
            response_json=bad_origin,
            credentials=[stored],
            expected_challenge_b64=auth_chal,
            expected_rp_id=rp_id,
            expected_origin=origin,
        )

    # Ed25519
    ed_chal = b64url_encode(os.urandom(32))
    ed_priv, ed_id, ed_reg = _make_ed25519_registration(rp_id=rp_id, origin=origin, challenge_b64=ed_chal)
    ed_stored = verify_registration(
        response_json=ed_reg,
        expected_challenge_b64=ed_chal,
        expected_rp_id=rp_id,
        expected_origin=origin,
    )
    assert ed_stored.alg == COSE_ALG_EDDSA
    ed_assert = _make_assertion(
        priv=ed_priv, cred_id=ed_id, rp_id=rp_id, origin=origin, challenge_b64=auth_chal, sign_count=0
    )
    verify_assertion(
        response_json=ed_assert,
        credentials=[ed_stored],
        expected_challenge_b64=auth_chal,
        expected_rp_id=rp_id,
        expected_origin=origin,
    )


# ---------------------------------------------------------------------------
# 3. Broker state machine, TOCTOU, lockout, cooldown, and execution tests
# ---------------------------------------------------------------------------


def _make_broker(tmp_path: Path, **overrides: Any) -> SudoBroker:
    rp_id = "laptop.tail999.ts.net"
    cfg = BrokerConfig(
        rp_id=rp_id,
        origin=f"https://{rp_id}:9443",
        allowed_uids=[os.getuid()],
        req_sock=tmp_path / "req.sock",
        ctrl_sock=tmp_path / "ctrl.sock",
        credentials_file=tmp_path / "credentials.json",
        audit_log=tmp_path / "audit.jsonl",
        exec_cwd=str(tmp_path),
        cooldown_s=overrides.pop("cooldown_s", 5),
        max_attempts=overrides.pop("max_attempts", 5),
        request_timeout_s=overrides.pop("request_timeout_s", 60),
        cmd_timeout_s=overrides.pop("cmd_timeout_s", 15),
        **overrides,
    )
    return SudoBroker(cfg)


def _enroll_key(broker: SudoBroker) -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    start = broker.ctrl_begin_enroll(label="Pixel Phone")
    assert start["ok"]
    opts = broker.ctrl_get_enroll_options(start["token"])
    assert opts["ok"]
    priv, cred_id, reg_resp = _make_es256_registration(
        rp_id=broker.cfg.rp_id,
        origin=broker.cfg.origin,
        challenge_b64=opts["options"]["challenge"],
    )
    done = broker.ctrl_complete_enroll(start["token"], reg_resp)
    assert done["ok"]
    assert len(load_credentials(broker.cfg.credentials_file)) == 1
    return priv, cred_id


def _wait_broker_done(broker: SudoBroker, req_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = broker.ctrl_get_status(req_id)
        if st.get("ok") and st.get("status") not in ("pending", "running"):
            return st
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for request {req_id} to finish")


def test_broker_approve_executes_without_shell_and_blocks_toctou(tmp_path: Path) -> None:
    broker = _make_broker(tmp_path, max_pending=2)
    priv, cred_id = _enroll_key(broker)

    # 1. Approve /usr/bin/echo with shell metacharacters — must stay literal!
    sub = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/echo", "hello && id"],
        reason="Test echo without shell",
        wait=False,
    )
    assert sub["ok"]
    req_id = sub["request_id"]

    # Bounded FIFO queue allows up to max_pending concurrent requests, rejecting overflow
    sub_b = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="Second queued request",
        wait=False,
    )
    assert sub_b["ok"]
    overflow = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="Third overflows queue",
        wait=False,
    )
    assert not overflow["ok"]
    assert "Too many pending" in overflow["error"]

    # List pending includes both queued items in FIFO order
    pending = broker.ctrl_list_pending()
    assert pending["ok"]
    assert [r["request_id"] for r in pending["requests"]] == [req_id, sub_b["request_id"]]

    opts = broker.ctrl_get_auth_options(req_id)
    assert opts["ok"]
    assertion = _make_assertion(
        priv=priv,
        cred_id=cred_id,
        rp_id=broker.cfg.rp_id,
        origin=broker.cfg.origin,
        challenge_b64=opts["options"]["challenge"],
        sign_count=2,
    )
    approved = broker.ctrl_submit_assertion(req_id, assertion, opts["command_hash"])
    assert approved["ok"]
    assert approved["auth_ok"] is True
    assert approved["status"] == "running"

    final_st = _wait_broker_done(broker, req_id)
    assert final_st["status"] == "completed"
    assert final_st["exit_code"] == 0
    assert final_st["stdout_tail"] == "hello && id\n"

    st = broker.get_status(req_id)
    assert st["result"]["stdout"] == "hello && id\n"

    # 2. Argument TOCTOU attack: mutate file after request created, before approval
    target = tmp_path / "script.txt"
    target.write_text("original\n")
    sub2 = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/cat", str(target)],
        reason="Read file",
        wait=False,
    )
    assert sub2["ok"]
    req2 = sub2["request_id"]
    target.write_text("tampered!\n")

    opts2 = broker.ctrl_get_auth_options(req2)
    assertion2 = _make_assertion(
        priv=priv,
        cred_id=cred_id,
        rp_id=broker.cfg.rp_id,
        origin=broker.cfg.origin,
        challenge_b64=opts2["options"]["challenge"],
        sign_count=3,
    )
    res2 = broker.ctrl_submit_assertion(req2, assertion2, opts2["command_hash"])
    assert res2["ok"] is True
    assert res2["auth_ok"] is True
    assert res2["status"] == "running"
    final2 = _wait_broker_done(broker, req2)
    assert final2["status"] == "failed"
    assert "TOCTOU" in (final2.get("error") or "") or "modified" in (final2.get("error") or "")


def test_broker_deny_and_lockout_cooldown(tmp_path: Path) -> None:
    broker = _make_broker(tmp_path, cooldown_s=60, deny_cooldown_s=5, max_attempts=3)
    priv, cred_id = _enroll_key(broker)

    # Normal deny triggers short deny_cooldown_s (5s), not the full 60s lockout cooldown
    sub = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="Test deny",
        wait=False,
    )
    assert sub["ok"]
    denied = broker.ctrl_deny_request(sub["request_id"])
    assert denied["ok"]
    assert denied["cooldown_s"] == 5
    blocked = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="During short deny cooldown",
        wait=False,
    )
    assert not blocked["ok"]
    assert "cooldown" in blocked["error"]

    # Deny with pause=True triggers full cooldown_s (60s)
    broker._cooldown_until_mono = 0.0
    sub_pause = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="Test deny pause",
        wait=False,
    )
    assert sub_pause["ok"]
    paused = broker.ctrl_deny_request(sub_pause["request_id"], pause=True)
    assert paused["ok"]
    assert paused["cooldown_s"] == 60

    # Reset cooldown for lockout test
    broker._cooldown_until_mono = 0.0
    sub2 = broker.submit_request(
        caller_uid=os.getuid(),
        caller_pid=os.getpid(),
        argv=["/usr/bin/id"],
        reason="Test lockout",
        wait=False,
    )
    req2 = sub2["request_id"]
    opts2 = broker.ctrl_get_auth_options(req2)
    bad_assertion = _make_assertion(
        priv=priv,
        cred_id=cred_id,
        rp_id=broker.cfg.rp_id,
        origin="https://wrong-origin.example",
        challenge_b64=opts2["options"]["challenge"],
        sign_count=2,
    )
    for _ in range(3):
        r = broker.ctrl_submit_assertion(req2, bad_assertion, opts2["command_hash"])
        assert not r["ok"]

    # 4th valid attempt must fail because request is locked out
    good_assertion = _make_assertion(
        priv=priv,
        cred_id=cred_id,
        rp_id=broker.cfg.rp_id,
        origin=broker.cfg.origin,
        challenge_b64=opts2["options"]["challenge"],
        sign_count=2,
    )
    late = broker.ctrl_submit_assertion(req2, good_assertion, opts2["command_hash"])
    assert not late["ok"]


# ---------------------------------------------------------------------------
# 4. Full HTTP + Unix socket end-to-end test (broker + web UI)
# ---------------------------------------------------------------------------


def test_end_to_end_http_security_headers_and_approval(tmp_path: Path) -> None:
    rp_id = "laptop.tail999.ts.net"
    cfg = BrokerConfig(
        rp_id=rp_id,
        origin=f"https://{rp_id}:9443",
        allowed_uids=[os.getuid()],
        req_sock=tmp_path / "req.sock",
        ctrl_sock=tmp_path / "ctrl.sock",
        credentials_file=tmp_path / "credentials.json",
        audit_log=tmp_path / "audit.jsonl",
        exec_cwd=str(tmp_path),
    )

    # Start broker & web in background threads (TCP loopback port 0 -> pick fixed ephemeral port)
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    stop_ev = threading.Event()
    t_broker = threading.Thread(target=serve_broker, args=(cfg,), kwargs={"stop_event": stop_ev}, daemon=True)
    t_broker.start()
    for _ in range(50):
        if cfg.req_sock.exists() and cfg.ctrl_sock.exists():
            break
        time.sleep(0.05)

    notify_file = tmp_path / "notify.json"
    notify_file.write_text(json.dumps({"type": "none"}), encoding="utf-8")
    t_web = threading.Thread(
        target=serve_web,
        kwargs={
            "ctrl_sock": cfg.ctrl_sock,
            "web_sock": None,
            "tcp_bind": ("127.0.0.1", port),
            "notify_file": notify_file,
            "stop_event": stop_ev,
        },
        daemon=True,
    )
    t_web.start()

    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.05)

        # Cross-site POST must be blocked by Sec-Fetch-Site CSRF guard
        csrf_req = urllib.request.Request(
            f"{base}/api/r/fake/deny",
            data=b"{}",
            headers={"Sec-Fetch-Site": "cross-site"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(csrf_req)
        assert exc_info.value.code == 403

        # Enroll via HTTP
        enr = ipc_call(cfg.ctrl_sock, {"action": "begin_enroll", "label": "Test Phone"})
        assert enr["ok"]
        token = enr["token"]

        with urllib.request.urlopen(f"{base}/enroll/{token}") as resp:
            assert resp.status == 200
            assert resp.headers["X-Frame-Options"] == "DENY"
            assert resp.headers["X-Content-Type-Options"] == "nosniff"
            assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]
            assert "nonce-" in resp.headers["Content-Security-Policy"]

        req_opt = urllib.request.Request(f"{base}/api/enroll/{token}/options", data=b"{}", method="POST")
        with urllib.request.urlopen(req_opt) as resp:
            opt_data = json.loads(resp.read().decode("utf-8"))
        priv, cred_id, reg_resp = _make_es256_registration(
            rp_id=rp_id, origin=cfg.origin, challenge_b64=opt_data["options"]["challenge"]
        )
        req_done = urllib.request.Request(
            f"{base}/api/enroll/{token}/complete",
            data=json.dumps({"response": reg_resp}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_done) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"]

        # Submit async request via req.sock and approve via HTTP
        sub = ipc_call(
            cfg.req_sock,
            {
                "action": "request",
                "reason": "Verify end to end",
                "argv": ["/usr/bin/echo", "biometric-ok"],
                "wait": False,
            },
        )
        assert sub["ok"]
        req_id = sub["request_id"]

        with urllib.request.urlopen(f"{base}/pending") as resp:
            pending_html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Verify end to end" in pending_html
            assert f"/r/{req_id}" in pending_html

        with urllib.request.urlopen(f"{base}/r/{req_id}") as resp:
            body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "biometric-ok" in body
            assert "Approve with Biometrics" in body
            assert "Deny &amp; Pause 5m" in body

        opt_req = urllib.request.Request(f"{base}/api/r/{req_id}/options", data=b"{}", method="POST")
        with urllib.request.urlopen(opt_req) as resp:
            auth_opts = json.loads(resp.read().decode("utf-8"))

        assertion = _make_assertion(
            priv=priv,
            cred_id=cred_id,
            rp_id=rp_id,
            origin=cfg.origin,
            challenge_b64=auth_opts["options"]["challenge"],
            sign_count=2,
        )
        app_req = urllib.request.Request(
            f"{base}/api/r/{req_id}/approve",
            data=json.dumps({"assertion": assertion, "command_hash": auth_opts["command_hash"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(app_req) as resp:
            app_res = json.loads(resp.read().decode("utf-8"))
        assert app_res["ok"]
        assert app_res["status"] == "running"

        # Poll /api/r/<id>/status until execution finishes
        polled: dict[str, Any] = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/api/r/{req_id}/status") as resp:
                polled = json.loads(resp.read().decode("utf-8"))
            if polled.get("status") not in ("pending", "running"):
                break
            time.sleep(0.02)
        assert polled["status"] == "completed"
        assert polled["exit_code"] == 0
        assert polled["stdout_tail"] == "biometric-ok\n"
        assert isinstance(polled["duration_ms"], int)

        # Viewing completed request renders a clean finished page (no broken empty form)
        with urllib.request.urlopen(f"{base}/r/{req_id}") as resp:
            done_html = resp.read().decode("utf-8")
            assert "Request Finished" in done_html
            assert "Approve with Biometrics" not in done_html

        st = ipc_call(cfg.req_sock, {"action": "status", "request_id": req_id})
        assert st["result"]["stdout"] == "biometric-ok\n"
    finally:
        stop_ev.set()
        t_broker.join(timeout=3.0)
        t_web.join(timeout=3.0)


def test_web_serves_over_unix_domain_socket(tmp_path: Path) -> None:
    import socket

    web_sock = tmp_path / "web.sock"
    ctrl_sock = tmp_path / "unused-ctrl.sock"
    notify_file = tmp_path / "notify.json"
    notify_file.write_text(json.dumps({"type": "none"}), encoding="utf-8")
    stop_ev = threading.Event()

    t = threading.Thread(
        target=serve_web,
        kwargs={
            "ctrl_sock": ctrl_sock,
            "web_sock": web_sock,
            "tcp_bind": None,
            "notify_file": notify_file,
            "stop_event": stop_ev,
        },
        daemon=True,
    )
    t.start()
    try:
        for _ in range(50):
            if web_sock.exists():
                break
            time.sleep(0.05)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5.0)
            s.connect(str(web_sock))
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            resp = b""
            while chunk := s.recv(4096):
                resp += chunk
        assert b"200 OK" in resp
        assert b'"quartz-sudo-web"' in resp
    finally:
        stop_ev.set()
        t.join(timeout=3.0)


def test_cbor_and_cose_adversarial_inputs() -> None:
    from quartz.sudo.webauthn import cbor_decode, cose_key_to_pem

    # Deeply nested CBOR tags must raise WebAuthnError, not RecursionError
    with pytest.raises(WebAuthnError, match="depth"):
        cbor_decode(b"\xc0" * 100 + b"\x00")

    # Unhashable map key (array as map key) must raise WebAuthnError, not TypeError
    with pytest.raises(WebAuthnError, match="map key"):
        cbor_decode(b"\xa1\x80\x01")

    # Off-curve EC point must raise WebAuthnError, not plain ValueError
    with pytest.raises(WebAuthnError, match="point"):
        cose_key_to_pem({1: 2, 3: COSE_ALG_ES256, -1: 1, -2: b"\x00" * 32, -3: b"\x00" * 32})


def test_sudo_runtime_modules_are_python_313_syntax_compatible() -> None:
    import ast

    root = Path(__file__).resolve().parents[1] / "src" / "quartz"
    files = [*sorted((root / "sudo").glob("*.py")), root / "_platform.py"]
    for py_file in files:
        ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file), feature_version=(3, 13))


def test_sudo_setup_private_network_registry_and_notifier_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from quartz.sudo import cli as sudo_cli
    from quartz.sudo import notifier as sudo_notifier
    from quartz.sudo import setup as sudo_setup

    # 1. _write_systemd_units includes PrivateNetwork=yes on broker unit
    broker_unit = tmp_path / "quartz-sudo-broker.service"
    web_unit = tmp_path / "quartz-sudo-web.service"
    monkeypatch.setattr(sudo_setup, "BROKER_UNIT", broker_unit)
    monkeypatch.setattr(sudo_setup, "WEB_UNIT", web_unit)
    sudo_setup._write_systemd_units("/usr/bin/python3", "sudobroker", "sudobroker")
    assert "PrivateNetwork=yes" in broker_unit.read_text(encoding="utf-8")

    # 2. _detect_existing_email_channel reads ~/.quartz/channels/config.json first
    pw_file = tmp_path / "reg.password"
    pw_file.write_text("reg-secret\n", encoding="utf-8")
    cfg_dir = tmp_path / ".quartz" / "channels"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps(
            {
                "version": 1,
                "default": "email",
                "channels": {
                    "email": {
                        "kind": "email",
                        "inbox": "reg@example.internal",
                        "jmap_url": "https://host.tail999.ts.net",
                        "password_file": str(pw_file),
                        "allow_senders": ["owner@example.internal"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    detected = sudo_setup._detect_existing_email_channel(tmp_path)
    assert detected is not None
    assert detected["from_addr"] == "reg@example.internal"
    assert detected["to_addr"] == "owner@example.internal"
    assert detected["password"] == "reg-secret"

    # 3. Notifier caches JMAP session/identity/mailbox across sends and invalidates on error
    sudo_notifier.clear_jmap_cache()
    discover_calls = 0
    send_calls = 0

    def _fake_discover(base_url: str, username: str, headers: dict[str, str]) -> dict[str, Any]:
        nonlocal discover_calls
        del base_url, username, headers
        discover_calls += 1
        return {
            "api_url": "http://127.0.0.1:8080/jmap",
            "account_id": "a1",
            "identity_id": "i1",
            "drafts_id": "d1",
            "sent_id": "s1",
        }

    def _fake_post(*_a: Any, **_kw: Any) -> None:
        nonlocal send_calls
        send_calls += 1
        if send_calls == 3:
            raise urllib.error.HTTPError("http://127.0.0.1:8080/jmap", 401, "Unauthorized", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(sudo_notifier, "_discover_jmap_meta", _fake_discover)
    monkeypatch.setattr(sudo_notifier, "_post_jmap_send", _fake_post)
    ncfg = {
        "type": "jmap",
        "jmap_url": "http://127.0.0.1:8080",
        "from_addr": "bot@example.internal",
        "to_addr": "owner@example.internal",
        "password": "secret",
    }
    sudo_notifier.send_wakeup(ncfg, {"request_id": "r1", "url": "https://h/r/r1"})
    sudo_notifier.send_wakeup(ncfg, {"request_id": "r2", "url": "https://h/r/r2"})
    assert discover_calls == 1
    # 3rd send fails with 401 -> invalidates cache, rediscovers once, retries and succeeds!
    sudo_notifier.send_wakeup(ncfg, {"request_id": "r3", "url": "https://h/r/r3"})
    assert discover_calls == 2
    assert send_calls == 4
    sudo_notifier.clear_jmap_cache()

    # 4. Self-elevation re-execs with sudo when non-root interactive POSIX (and skips when QUARTZ_SUDO_NO_REEXEC=1)
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("QUARTZ_SUDO_NO_REEXEC", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sudo_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sudo_cli.sys.stdout, "isatty", lambda: True)
    with (
        patch("shutil.which", return_value="/usr/bin/sudo"),
        patch("os.execvp", side_effect=lambda cmd, argv: exec_calls.append((cmd, list(argv)))),
    ):
        sudo_cli._maybe_reexec_with_sudo("setup", ["setup", "--port", "9443"])
        monkeypatch.setenv("QUARTZ_SUDO_NO_REEXEC", "1")
        sudo_cli._maybe_reexec_with_sudo("setup", ["setup"])
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == "sudo"
    assert "PYTHONDONTWRITEBYTECODE=1" in exec_calls[0][1]
    assert exec_calls[0][1][-3:] == ["setup", "--port", "9443"]


def test_async_approve_status_polling_pending_queue_and_deny_pause(tmp_path: Path) -> None:
    """Exercise Wave 2 async approve, /api/r/<id>/status, /pending, FIFO queue, and deny vs pause."""
    import socket

    rp_id = "laptop.tail999.ts.net"
    cfg = BrokerConfig(
        rp_id=rp_id,
        origin=f"https://{rp_id}:9443",
        allowed_uids=[os.getuid()],
        req_sock=tmp_path / "req.sock",
        ctrl_sock=tmp_path / "ctrl.sock",
        credentials_file=tmp_path / "credentials.json",
        audit_log=tmp_path / "audit.jsonl",
        exec_cwd=str(tmp_path),
        check_root_ownership=False,
        cooldown_s=60,
        deny_cooldown_s=5,
        max_pending=5,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    stop_ev = threading.Event()
    t_broker = threading.Thread(target=serve_broker, args=(cfg,), kwargs={"stop_event": stop_ev}, daemon=True)
    t_broker.start()
    for _ in range(50):
        if cfg.req_sock.exists() and cfg.ctrl_sock.exists():
            break
        time.sleep(0.05)

    notify_file = tmp_path / "notify.json"
    notify_file.write_text(json.dumps({"type": "none"}), encoding="utf-8")
    t_web = threading.Thread(
        target=serve_web,
        kwargs={
            "ctrl_sock": cfg.ctrl_sock,
            "web_sock": None,
            "tcp_bind": ("127.0.0.1", port),
            "notify_file": notify_file,
            "stop_event": stop_ev,
        },
        daemon=True,
    )
    t_web.start()

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                with opener.open(f"{base}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.05)

        # Enroll passkey
        enr = ipc_call(cfg.ctrl_sock, {"action": "begin_enroll", "label": "Phone"})
        with opener.open(
            urllib.request.Request(f"{base}/api/enroll/{enr['token']}/options", data=b"{}", method="POST")
        ) as r:
            opt_data = json.loads(r.read().decode("utf-8"))
        priv, cred_id, reg_resp = _make_es256_registration(
            rp_id=rp_id, origin=cfg.origin, challenge_b64=opt_data["options"]["challenge"]
        )
        with opener.open(
            urllib.request.Request(
                f"{base}/api/enroll/{enr['token']}/complete",
                data=json.dumps({"response": reg_resp}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            assert json.loads(r.read().decode("utf-8"))["ok"]

        # Queue 5 concurrent requests; 6th must be rejected
        req_ids: list[str] = []
        for idx in range(5):
            sub = ipc_call(
                cfg.req_sock,
                {"action": "request", "reason": f"Task {idx}", "argv": ["/usr/bin/echo", f"out-{idx}"], "wait": False},
            )
            assert sub["ok"]
            req_ids.append(sub["request_id"])
        sixth = ipc_call(
            cfg.req_sock,
            {"action": "request", "reason": "Overflow", "argv": ["/usr/bin/echo", "nope"], "wait": False},
        )
        assert not sixth["ok"]
        assert "Too many pending" in sixth["error"]

        # /pending lists all 5
        with opener.open(f"{base}/pending") as r:
            pending_html = r.read().decode("utf-8")
            for rid in req_ids:
                assert f"/r/{rid}" in pending_html

        # Async approve req_ids[0] -> immediate running status, then poll /api/r/<id>/status
        rid0 = req_ids[0]
        with opener.open(urllib.request.Request(f"{base}/api/r/{rid0}/options", data=b"{}", method="POST")) as r:
            auth_opts = json.loads(r.read().decode("utf-8"))
        assertion = _make_assertion(
            priv=priv,
            cred_id=cred_id,
            rp_id=rp_id,
            origin=cfg.origin,
            challenge_b64=auth_opts["options"]["challenge"],
            sign_count=2,
        )
        with opener.open(
            urllib.request.Request(
                f"{base}/api/r/{rid0}/approve",
                data=json.dumps({"assertion": assertion, "command_hash": auth_opts["command_hash"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            app_res = json.loads(r.read().decode("utf-8"))
        assert app_res["ok"] is True
        assert app_res["status"] == "running"

        polled: dict[str, Any] = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with opener.open(f"{base}/api/r/{rid0}/status") as r:
                polled = json.loads(r.read().decode("utf-8"))
            if polled.get("status") not in ("pending", "running"):
                break
            time.sleep(0.02)
        assert polled["status"] == "completed"
        assert polled["exit_code"] == 0
        assert polled["stdout_tail"] == "out-0\n"
        assert isinstance(polled["duration_ms"], int)

        # Normal deny returns short cooldown (5s); pause=True returns full cooldown (60s)
        with opener.open(
            urllib.request.Request(
                f"{base}/api/r/{req_ids[1]}/deny",
                data=json.dumps({"pause": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            d1 = json.loads(r.read().decode("utf-8"))
        assert d1 == {"ok": True, "status": "denied", "cooldown_s": 5}

        with opener.open(
            urllib.request.Request(
                f"{base}/api/r/{req_ids[2]}/deny",
                data=json.dumps({"pause": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            d2 = json.loads(r.read().decode("utf-8"))
        assert d2 == {"ok": True, "status": "denied", "cooldown_s": 60}
    finally:
        stop_ev.set()
        t_broker.join(timeout=3.0)
        t_web.join(timeout=3.0)


def test_macos_launchd_plists_and_peercred_and_email_autodetect(tmp_path: Path) -> None:
    import plistlib

    from quartz.sudo.broker import _unpack_macos_xucred
    from quartz.sudo.setup import (
        _detect_existing_email_channel,
        render_launchd_broker_plist,
        render_launchd_web_plist,
    )

    # 1. macOS xucred unpacking (version=0, uid=501, ngroups=1, pad=0, gid=20)
    raw_xucred = struct.pack("IIh2x16I", 0, 501, 1, 20, *([0] * 15))
    assert _unpack_macos_xucred(raw_xucred) == (501, 20)

    # 2. LaunchDaemon plists
    broker_p = plistlib.loads(render_launchd_broker_plist("/usr/local/lib/quartz-sudo/.venv/bin/python3"))
    assert broker_p["Label"] == "com.quartz.sudo.broker"
    assert broker_p["UserName"] == "root"
    assert broker_p["ProgramArguments"][0] == "/usr/local/lib/quartz-sudo/.venv/bin/python3"

    web_p = plistlib.loads(render_launchd_web_plist("/usr/local/lib/quartz-sudo/.venv/bin/python3", "_www"))
    assert web_p["Label"] == "com.quartz.sudo.web"
    assert web_p["UserName"] == "_www"
    assert "quartz.sudo.web" in web_p["ProgramArguments"]

    # 3. Auto-detect macOS LaunchAgent email channel
    pw_file = tmp_path / "jmap.password"
    pw_file.write_text("mac-jmap-secret\n", encoding="utf-8")
    la_dir = tmp_path / "Library/LaunchAgents"
    la_dir.mkdir(parents=True)
    (la_dir / "com.quartz.channel.email.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.quartz.channel.email",
                "ProgramArguments": [
                    "/Users/me/.local/bin/quartz",
                    "channel",
                    "email",
                    "--transport",
                    "jmap",
                    "--inbox",
                    "macmini@example.internal",
                    "--jmap-url",
                    "https://laptop.tail999.ts.net",
                    "--password-file",
                    str(pw_file),
                    "--allow",
                    "user@example.internal",
                ],
            }
        )
    )
    detected = _detect_existing_email_channel(tmp_path)
    assert detected is not None
    assert detected["from_addr"] == "macmini@example.internal"
    assert detected["to_addr"] == "user@example.internal"
    assert detected["jmap_url"] == "https://laptop.tail999.ts.net"
    assert detected["password"] == "mac-jmap-secret"


def test_snapshot_file_arguments_256m_default_and_total_cap(tmp_path: Path) -> None:
    from quartz.sudo.protocol import (
        DEFAULT_MAX_HASH_FILE_BYTES,
        DEFAULT_MAX_TOTAL_HASH_BYTES,
        snapshot_file_arguments,
    )

    assert DEFAULT_MAX_HASH_FILE_BYTES == 256 * 1024 * 1024
    assert DEFAULT_MAX_TOTAL_HASH_BYTES == 512 * 1024 * 1024

    f1 = tmp_path / "a.bin"
    f2 = tmp_path / "b.bin"
    f1.write_bytes(b"a" * 100)
    f2.write_bytes(b"b" * 100)

    snaps = snapshot_file_arguments(["/usr/bin/install", str(f1), str(f2)], max_file_bytes=120, max_total_bytes=250)
    assert set(snaps.keys()) == {str(f1), str(f2)}

    with pytest.raises(ValidationError, match="exceeds 50 bytes"):
        snapshot_file_arguments(["/usr/bin/install", str(f1)], max_file_bytes=50)

    with pytest.raises(ValidationError, match="Total non-root file arguments exceed 150 bytes"):
        snapshot_file_arguments(["/usr/bin/install", str(f1), str(f2)], max_file_bytes=120, max_total_bytes=150)

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"rp_id": "host.ts.net", "max_hash_file_bytes": 128 * 1024 * 1024}))
    cfg = BrokerConfig.from_file(cfg_path)
    assert cfg.max_hash_file_bytes == 128 * 1024 * 1024


def test_sudo_cli_restart_subcommand(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess
    from unittest.mock import patch

    from quartz.sudo import cli as sudo_cli
    from quartz.sudo import setup as sudo_setup

    parsed = sudo_cli._build_parser().parse_args(["restart"])
    assert parsed.action == "restart"
    assert "restart" in sudo_cli._ROOT_ACTIONS

    monkeypatch.setattr(sudo_setup, "IS_MACOS", False)
    monkeypatch.setattr(sudo_setup, "_require_root", lambda _action: None)

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(sudo_setup.subprocess, "run", side_effect=_fake_run):
        with pytest.raises(SystemExit) as exc_info:
            sudo_cli._handle_sudo_cli(["restart"])
        assert exc_info.value.code == 0

    out = capsys.readouterr().out
    assert "[OK] Restarted quartz-sudo-broker.service" in out
    assert "[OK] Restarted quartz-sudo-web.service" in out
    assert ["systemctl", "daemon-reload"] in calls
    assert ["systemctl", "restart", "quartz-sudo-broker.service"] in calls
    assert ["systemctl", "restart", "quartz-sudo-web.service"] in calls

    # When no units are installed, run_restart returns 1 with an error message.
    def _fake_missing(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "not found")

    with patch.object(sudo_setup.subprocess, "run", side_effect=_fake_missing):
        assert sudo_setup.run_restart() == 1
    assert "no quartz-sudo systemd units are installed" in capsys.readouterr().err
