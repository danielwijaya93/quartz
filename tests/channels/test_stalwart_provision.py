"""Tests for unattended Stalwart 1.3+ JMAP provisioner."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx2
import pytest

from quartz.channels.stalwart_provision import (
    StalwartAccountSpec,
    StalwartProvisionError,
    StalwartProvisionSpec,
    add_stalwart_accounts,
    bootstrap_stalwart,
    configure_stalwart,
    load_provision_spec,
    raise_local_rate_limits,
    wait_for_stalwart_jmap,
    write_provision_spec,
)

STALWART_BIN = Path("/usr/local/bin/stalwart")


def _sample_spec(**overrides: Any) -> StalwartProvisionSpec:
    defaults: dict[str, Any] = {
        "hostname": "laptop.tail999.ts.net",
        "domain": "example.internal",
        "data_dir": "/var/lib/stalwart/",
        "log_dir": "/var/log/stalwart/",
        "cert_path": "/etc/stalwart/certs/laptop.tail999.ts.net.crt",
        "key_path": "/etc/stalwart/certs/laptop.tail999.ts.net.key",
        "http_bind": "127.0.0.1:8080",
        "https_port": 8444,
        "accounts": (
            StalwartAccountSpec(name="user", password="pw-user-secret", description="User personal"),
            StalwartAccountSpec(name="quartz", password="pw-quartz-secret", description="Quartz laptop"),
        ),
    }
    defaults.update(overrides)
    return StalwartProvisionSpec(**defaults)


def test_spec_round_trip_and_permissions(tmp_path: Path) -> None:
    spec = _sample_spec()
    target = tmp_path / "nested" / "spec.json"
    written = write_provision_spec(spec, target)
    assert written == target
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600
    loaded = load_provision_spec(target)
    assert loaded == spec


def test_spec_validation_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="cert_path and key_path"):
        _sample_spec(key_path=None)
    with pytest.raises(ValueError, match="https_port"):
        _sample_spec(https_port=70000)
    with pytest.raises(ValueError, match="hostname"):
        _sample_spec(hostname="  ")
    with pytest.raises(ValueError, match="account name"):
        StalwartAccountSpec(name="", password="abc")


@pytest.mark.asyncio
async def test_bootstrap_stalwart_sends_verified_payload() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/jmap/"
        assert request.headers["authorization"].startswith("Basic ")
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx2.Response(
            200,
            json={
                "methodResponses": [
                    [
                        "x:Bootstrap/set",
                        {
                            "updated": {
                                "singleton": {
                                    "username": "admin@example.internal",
                                    "secret": "generated-admin-pw",
                                }
                            }
                        },
                        "b1",
                    ]
                ]
            },
        )

    spec = _sample_spec()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        creds = await bootstrap_stalwart(
            "http://127.0.0.1:18080",
            "admin",
            "ephemeral-pw",
            spec,
            client=client,
        )

    assert creds == {"username": "admin@example.internal", "secret": "generated-admin-pw"}
    assert len(seen) == 1
    assert seen[0]["using"] == ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]
    method, args, call_id = seen[0]["methodCalls"][0]
    assert method == "x:Bootstrap/set"
    assert call_id == "b1"
    s = args["update"]["singleton"]
    assert s["defaultHostname"] == "laptop.tail999.ts.net"
    assert s["defaultDomain"] == "example.internal"
    assert s["requestTlsCertificate"] is False
    assert s["generateDkimKeys"] is False
    assert s["publishMx"] is False
    assert s["dataStore"]["@type"] == "RocksDb"
    assert s["dataStore"]["path"] == "/var/lib/stalwart/"
    assert s["blobStore"] == {"@type": "Default"}
    assert s["searchStore"] == {"@type": "Default"}
    assert s["inMemoryStore"] == {"@type": "Default"}
    assert s["directory"] == {"@type": "Internal"}
    assert s["dnsServer"] == {"@type": "Manual"}
    assert s["tracer"]["@type"] == "Log"
    assert s["tracer"]["path"] == "/var/log/stalwart/"


@pytest.mark.asyncio
async def test_bootstrap_stalwart_raises_on_not_updated() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "methodResponses": [
                    [
                        "x:Bootstrap/set",
                        {"notUpdated": {"singleton": {"type": "invalidProperties", "description": "bad host"}}},
                        "b1",
                    ]
                ]
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(StalwartProvisionError, match="invalidProperties"):
            await bootstrap_stalwart("http://127.0.0.1:18080", "admin", "pw", _sample_spec(), client=client)


@pytest.mark.asyncio
async def test_configure_stalwart_creates_and_is_idempotent() -> None:
    """First run creates cert/listeners/accounts and destroys smtp/pop3s/sieve; second run updates without duplicating."""
    state: dict[str, Any] = {
        "domains": [{"id": "d1", "name": "example.internal"}],
        "certs": [],
        "default_cert": None,
        "listeners": {
            "l_smtp": {"id": "l_smtp", "name": "smtp", "protocol": "smtp", "bind": {"[::]:25": True}},
            "l_pop3s": {"id": "l_pop3s", "name": "pop3s", "protocol": "pop3", "bind": {"[::]:995": True}},
            "l_sieve": {"id": "l_sieve", "name": "sieve", "protocol": "managesieve", "bind": {"[::]:4190": True}},
            "l_http": {"id": "l_http", "name": "http", "protocol": "http", "bind": {"[::]:8080": True}},
        },
        "accounts": {},
        "next_id": 1,
    }

    def next_id(prefix: str) -> str:
        val = state["next_id"]
        state["next_id"] += 1
        return f"{prefix}{val}"

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        responses: list[list[Any]] = []
        for method, args, call_id in body["methodCalls"]:
            if method == "x:Domain/get":
                responses.append([method, {"list": state["domains"]}, call_id])
            elif method == "x:NetworkListener/query":
                responses.append([method, {"ids": list(state["listeners"].keys())}, call_id])
            elif method == "x:NetworkListener/get":
                ids = args.get("ids") or list(state["listeners"].keys())
                responses.append(
                    [method, {"list": [state["listeners"][i] for i in ids if i in state["listeners"]]}, call_id]
                )
            elif method == "x:Certificate/get":
                responses.append([method, {"list": list(state["certs"])}, call_id])
            elif method == "x:Certificate/set":
                created: dict[str, Any] = {}
                for k, obj in (args.get("create") or {}).items():
                    cid = next_id("c")
                    state["certs"].append({"id": cid, **obj})
                    created[k] = {"id": cid}
                responses.append([method, {"created": created}, call_id])
            elif method == "x:SystemSettings/set":
                state["default_cert"] = args["update"]["singleton"]["defaultCertificateId"]
                responses.append([method, {"updated": {"singleton": {}}}, call_id])
            elif method == "x:NetworkListener/set":
                destroyed = []
                for lid in args.get("destroy") or []:
                    if lid in state["listeners"]:
                        del state["listeners"][lid]
                        destroyed.append(lid)
                created = {}
                for k, obj in (args.get("create") or {}).items():
                    lid = next_id("l_")
                    state["listeners"][lid] = {"id": lid, **obj}
                    created[k] = {"id": lid}
                updated = {}
                for lid, patch in (args.get("update") or {}).items():
                    cur = state["listeners"][lid]
                    if "bind" in patch:
                        new_bind = dict(cur.get("bind") or {})
                        for addr, val in patch["bind"].items():
                            if val is None:
                                new_bind.pop(addr, None)
                            else:
                                new_bind[addr] = val
                        cur["bind"] = new_bind
                    for pk, pv in patch.items():
                        if pk != "bind":
                            cur[pk] = pv
                    updated[lid] = {}
                responses.append([method, {"created": created, "updated": updated, "destroyed": destroyed}, call_id])
            elif method == "x:Account/get":
                responses.append([method, {"list": list(state["accounts"].values())}, call_id])
            elif method == "x:Account/set":
                created = {}
                for k, obj in (args.get("create") or {}).items():
                    aid = next_id("a")
                    state["accounts"][aid] = {"id": aid, **obj}
                    created[k] = {"id": aid}
                updated = {}
                for aid, patch in (args.get("update") or {}).items():
                    state["accounts"][aid].update(patch)
                    updated[aid] = {}
                responses.append([method, {"created": created, "updated": updated}, call_id])
            else:
                raise AssertionError(f"Unexpected method: {method}")
        return httpx2.Response(200, json={"methodResponses": responses})

    spec = _sample_spec()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        first = await configure_stalwart("http://127.0.0.1:18080", "admin", "pw", spec, client=client)

    assert first["certificate_created"] is True
    assert first["certificate_id"] == state["default_cert"]
    assert set(first["listeners_destroyed"]) == {"l_smtp", "l_pop3s", "l_sieve"}
    assert set(first["listeners_created"]) == {"https", "imaps", "submissions"}
    assert first["listeners_updated"] == ["l_http"]
    assert set(first["accounts_created"]) == {"user", "quartz"}
    assert first["accounts_updated"] == []
    # Passwords must never leak in the summary dict
    assert "pw-user-secret" not in json.dumps(first)
    assert "pw-quartz-secret" not in json.dumps(first)

    # Verify exact listener bindings after first run
    by_name = {v["name"]: v for v in state["listeners"].values()}
    assert set(by_name.keys()) == {"http", "https", "imaps", "submissions"}
    assert by_name["http"]["bind"] == {"127.0.0.1:8080": True}
    assert by_name["https"]["bind"] == {"[::]:8444": True}
    assert by_name["imaps"]["bind"] == {"[::]:993": True}
    assert by_name["submissions"]["bind"] == {"[::]:465": True}

    # Re-run with rotated password — must not duplicate certs, listeners, or accounts!
    rotated = _sample_spec(
        accounts=(
            StalwartAccountSpec(name="user", password="pw-user-rotated", description="User personal"),
            StalwartAccountSpec(name="quartz", password="pw-quartz-rotated", description="Quartz laptop"),
        )
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        second = await configure_stalwart("http://127.0.0.1:18080", "admin", "pw", rotated, client=client)

    assert second["certificate_created"] is False
    assert second["certificate_id"] == first["certificate_id"]
    assert len(state["certs"]) == 1
    assert second["listeners_destroyed"] == []
    assert second["listeners_created"] == []
    assert len(state["listeners"]) == 4
    assert second["accounts_created"] == []
    assert set(second["accounts_updated"]) == {"user", "quartz"}
    assert len(state["accounts"]) == 2
    by_acct = {v["name"]: v for v in state["accounts"].values()}
    assert by_acct["user"]["credentials"]["0"]["secret"] == "pw-user-rotated"


@pytest.mark.asyncio
async def test_wait_for_stalwart_jmap_retries_then_succeeds() -> None:
    attempts = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise httpx2.ConnectError("connection refused")
        return httpx2.Response(200, json={"methodResponses": [], "sessionState": "s1"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        data = await wait_for_stalwart_jmap(
            "http://127.0.0.1:18080",
            "admin",
            "pw",
            timeout_s=5.0,
            client=client,
        )
    assert attempts == 2
    assert data["sessionState"] == "s1"


@pytest.mark.asyncio
async def test_wait_for_stalwart_jmap_fails_fast_on_401() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, text="Unauthorized")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(StalwartProvisionError, match="HTTP 401"):
            await wait_for_stalwart_jmap("http://127.0.0.1:18080", "admin", "bad", timeout_s=5.0, client=client)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
@pytest.mark.skipif(not STALWART_BIN.is_file(), reason="/usr/local/bin/stalwart not installed")
async def test_live_stalwart_binary_bootstrap_and_configure(tmp_path: Path) -> None:
    """Real end-to-end wire compatibility smoke test against local Stalwart 1.3+ binary."""
    config_dir = tmp_path / "etc"
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    for d in (config_dir, data_dir, log_dir):
        d.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.json"

    port = _find_free_port()
    http_port = _find_free_port()
    https_port = _find_free_port()
    recovery_pw = "ephemeral-test-recovery-pw"
    env = {
        **os.environ,
        "STALWART_RECOVERY_MODE": "true",
        "STALWART_RECOVERY_ADMIN": f"admin:{recovery_pw}",
        "STALWART_RECOVERY_MODE_BIND": "127.0.0.1",
        "STALWART_RECOVERY_MODE_PORT": str(port),
    }
    url = f"http://127.0.0.1:{port}"
    spec = StalwartProvisionSpec(
        hostname="test-node.example.ts.net",
        domain="example.internal",
        data_dir=f"{data_dir}/",
        log_dir=f"{log_dir}/",
        cert_path=None,
        key_path=None,
        http_bind=f"127.0.0.1:{http_port}",
        https_port=https_port,
        accounts=(
            StalwartAccountSpec(name="user", password="live-pw-user-123", description="User test"),
            StalwartAccountSpec(name="quartz", password="live-pw-quartz-123", description="Quartz test"),
        ),
    )

    def spawn() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [str(STALWART_BIN), "--config", str(config_path)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    async def stop(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            await asyncio.to_thread(proc.wait, 10)

    # Phase 1: bootstrap without config.json
    proc1 = spawn()
    try:
        await wait_for_stalwart_jmap(url, "admin", recovery_pw, timeout_s=15.0)
        creds = await bootstrap_stalwart(url, "admin", recovery_pw, spec)
        assert creds["username"].endswith("@example.internal")
        assert creds["secret"]
        assert config_path.is_file()
    finally:
        await stop(proc1)

    # Phase 2: restart in recovery mode with generated config.json and run configure twice (idempotency)
    proc2 = spawn()
    try:
        await wait_for_stalwart_jmap(url, "admin", recovery_pw, timeout_s=15.0)
        first = await configure_stalwart(url, "admin", recovery_pw, spec)
        assert first["domain"] == "example.internal"
        assert set(first["accounts_created"]) == {"user", "quartz"}

        second = await configure_stalwart(url, "admin", recovery_pw, spec)
        assert second["accounts_created"] == []
        assert set(second["accounts_updated"]) == {"user", "quartz"}
        assert second["listeners_created"] == []
        assert second["listeners_destroyed"] == []

        # Verify actual Stalwart listener state: ONLY the 4 private listeners exist
        async with httpx2.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{url}/jmap/",
                auth=httpx2.BasicAuth("admin", recovery_pw),
                json={
                    "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
                    "methodCalls": [
                        ["x:NetworkListener/query", {}, "lq"],
                        [
                            "x:NetworkListener/get",
                            {"#ids": {"resultOf": "lq", "name": "x:NetworkListener/query", "path": "/ids"}},
                            "lg",
                        ],
                        ["x:Account/get", {}, "ag"],
                    ],
                },
            )
            assert resp.status_code == 200
            by_id = {cid: payload for _m, payload, cid in resp.json()["methodResponses"]}
            listeners = {item.get("name") or item.get("id"): item for item in by_id["lg"]["list"]}
            assert set(listeners.keys()) == {"http", "https", "imaps", "submissions"}
            assert listeners["http"]["bind"] == {f"127.0.0.1:{http_port}": True}
            assert listeners["https"]["bind"] == {f"[::]:{https_port}": True}
            assert listeners["imaps"]["bind"] == {"[::]:993": True}
            assert listeners["submissions"]["bind"] == {"[::]:465": True}
            acct_names = {item["name"] for item in by_id["ag"]["list"]}
            assert {"user", "quartz"} <= acct_names

        # Phase 3: add a new remote account surgically without touching existing accounts or listeners
        add_spec = StalwartProvisionSpec(
            hostname="localhost.localdomain",
            domain="example.internal",
            accounts=(StalwartAccountSpec(name="macmini", password="macmini-test-pw", description="Mac Mini"),),
        )
        added = await add_stalwart_accounts(url, "admin", recovery_pw, add_spec)
        assert added["accounts_created"] == ["macmini"]
        assert added["accounts_updated"] == []

        with pytest.raises(StalwartProvisionError, match="already exist"):
            await add_stalwart_accounts(url, "admin", recovery_pw, add_spec, allow_update=False)

        rotated = await add_stalwart_accounts(url, "admin", recovery_pw, add_spec, allow_update=True)
        assert rotated["accounts_created"] == []
        assert rotated["accounts_updated"] == ["macmini"]
    finally:
        await stop(proc2)


@pytest.mark.asyncio
async def test_add_stalwart_accounts_surgical_mock() -> None:
    calls: list[list[Any]] = []
    existing_accounts = [
        {"id": "a1", "name": "user", "domainId": "d1", "description": "Personal"},
        {"id": "a2", "name": "quartz", "domainId": "d1", "description": "Laptop"},
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        responses: list[list[Any]] = []
        for name, args, cid in body["methodCalls"]:
            calls.append([name, args, cid])
            if name == "x:Domain/get":
                responses.append(["x:Domain/get", {"list": [{"id": "d1", "name": "example.internal"}]}, cid])
            elif name == "x:Account/get":
                responses.append(["x:Account/get", {"list": list(existing_accounts)}, cid])
            elif name == "x:Account/set":
                created = {k: {"id": f"new-{k}"} for k in (args.get("create") or {})}
                updated = {k: None for k in (args.get("update") or {})}
                responses.append(["x:Account/set", {"created": created, "updated": updated}, cid])
        return httpx2.Response(200, json={"methodResponses": responses})

    spec = StalwartProvisionSpec(
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        accounts=(StalwartAccountSpec(name="macmini", password="mac-pw", description="Mac Mini"),),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        res = await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", spec, client=client)

    assert res == {
        "domain": "example.internal",
        "domain_id": "d1",
        "accounts_created": ["macmini"],
        "accounts_updated": [],
    }
    called_methods = [c[0] for c in calls]
    assert "x:NetworkListener/set" not in called_methods
    assert "x:Certificate/set" not in called_methods
    assert "x:Account/set" in called_methods

    # Duplicate account fails unless allow_update=True
    dup_spec = StalwartProvisionSpec(
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        accounts=(StalwartAccountSpec(name="quartz", password="new-pw", description="Laptop"),),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(StalwartProvisionError, match=r"quartz@example\.internal"):
            await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", dup_spec, client=client)
        rotated = await add_stalwart_accounts(
            "http://127.0.0.1:18080", "admin", "pw", dup_spec, allow_update=True, client=client
        )
    assert rotated["accounts_updated"] == ["quartz"]


@pytest.mark.asyncio
async def test_add_stalwart_accounts_ignores_non_users_rejects_dups_and_clears_extra_creds() -> None:
    captured_set_args: list[dict[str, Any]] = []
    existing_accounts = [
        {"id": "g1", "@type": "Group", "name": "macmini", "domainId": None, "description": "Group"},
        {"id": "a0", "@type": "User", "name": "admin", "domainId": None, "description": "Built-in admin"},
        {
            "id": "u1",
            "@type": "User",
            "name": "quartz",
            "domainId": "d1",
            "description": "Laptop",
            "credentials": {
                "0": {"@type": "Password", "secret": "old-0"},
                "1": {"@type": "Password", "secret": "old-1"},
            },
        },
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        responses: list[list[Any]] = []
        for name, args, cid in body["methodCalls"]:
            if name == "x:Domain/get":
                responses.append(["x:Domain/get", {"list": [{"id": "d1", "name": "example.internal"}]}, cid])
            elif name == "x:Account/get":
                responses.append(["x:Account/get", {"list": list(existing_accounts)}, cid])
            elif name == "x:Account/set":
                captured_set_args.append(args)
                created = {k: {"id": f"new-{k}"} for k in (args.get("create") or {})}
                updated = {k: None for k in (args.get("update") or {})}
                responses.append(["x:Account/set", {"created": created, "updated": updated}, cid])
        return httpx2.Response(200, json={"methodResponses": responses})

    # Non-User Group named "macmini" with domainId=None must be ignored so User "macmini" is created
    spec_new = StalwartProvisionSpec(
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        accounts=(StalwartAccountSpec(name="macmini", password="pw-1", description="Mac Mini"),),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        res = await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", spec_new, client=client)
    assert res["accounts_created"] == ["macmini"]
    assert res["accounts_updated"] == []

    # Case-insensitive duplicate accounts in the same spec must raise StalwartProvisionError
    spec_dup = StalwartProvisionSpec(
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        accounts=(
            StalwartAccountSpec(name="MacMini", password="pw-1"),
            StalwartAccountSpec(name="macmini", password="pw-2"),
        ),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(StalwartProvisionError, match="Duplicate account name"):
            await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", spec_dup, client=client)

    # Password rotation clears secondary credential slot "1"
    spec_rot = StalwartProvisionSpec(
        hostname="laptop.tail999.ts.net",
        domain="example.internal",
        accounts=(StalwartAccountSpec(name="quartz", password="rotated-pw"),),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", spec_rot, allow_update=True, client=client)
    assert captured_set_args[-1]["update"]["u1"]["credentials"]["1"] is None
    assert captured_set_args[-1]["update"]["u1"]["credentials"]["0"]["secret"] == "rotated-pw"

    # Missing x:Account/set call_id in methodResponses must raise (never silently succeed)
    def missing_resp_handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        responses: list[list[Any]] = []
        for name, _args, cid in body["methodCalls"]:
            if name == "x:Domain/get":
                responses.append(["x:Domain/get", {"list": [{"id": "d1", "name": "example.internal"}]}, cid])
            elif name == "x:Account/get":
                responses.append(["x:Account/get", {"list": []}, cid])
            # Intentionally omit x:Account/set response
        return httpx2.Response(200, json={"methodResponses": responses})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(missing_resp_handler)) as client:
        with pytest.raises(StalwartProvisionError, match="did not return a response"):
            await add_stalwart_accounts("http://127.0.0.1:18080", "admin", "pw", spec_new, client=client)


@pytest.mark.skipif(not STALWART_BIN.is_file(), reason="/usr/local/bin/stalwart not installed")
async def test_live_stalwart_raise_local_rate_limits_in_normal_mode(tmp_path: Path) -> None:
    """Stalwart seeds default 25/hr MTA throttles on first normal startup, not in recovery mode."""

    def free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    recovery_port = free_port()
    http_port = free_port()
    https_port = free_port()
    config_path = tmp_path / "config.json"
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()

    recovery_pw = "live-recovery-secret-456"
    recovery_url = f"http://127.0.0.1:{recovery_port}"
    normal_url = f"http://127.0.0.1:{http_port}"
    rec_env = {
        **os.environ,
        "STALWART_RECOVERY_MODE": "true",
        "STALWART_RECOVERY_ADMIN": f"admin:{recovery_pw}",
        "STALWART_RECOVERY_MODE_BIND": "127.0.0.1",
        "STALWART_RECOVERY_MODE_PORT": str(recovery_port),
    }
    spec = StalwartProvisionSpec(
        hostname="localhost.localdomain",
        domain="example.internal",
        data_dir=f"{data_dir}/",
        log_dir=f"{log_dir}/",
        cert_path=None,
        key_path=None,
        http_bind=f"127.0.0.1:{http_port}",
        https_port=https_port,
        accounts=(StalwartAccountSpec(name="user", password="live-pw-user-123", description="User test"),),
    )

    def spawn(proc_env: dict[str, str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [str(STALWART_BIN), "--config", str(config_path)],
            env=proc_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    async def stop(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            await asyncio.to_thread(proc.wait, 10)

    # Phase 1: bootstrap
    p1 = spawn(rec_env)
    try:
        await wait_for_stalwart_jmap(recovery_url, "admin", recovery_pw, timeout_s=15.0)
        creds = await bootstrap_stalwart(recovery_url, "admin", recovery_pw, spec)
    finally:
        await stop(p1)

    # Phase 2: configure in recovery mode; remove privileged/shared listeners so normal mode binds only http_port
    p2 = spawn(rec_env)
    try:
        await wait_for_stalwart_jmap(recovery_url, "admin", recovery_pw, timeout_s=15.0)
        await configure_stalwart(recovery_url, "admin", recovery_pw, spec)
        async with httpx2.AsyncClient(timeout=10.0) as client:
            listed = await client.post(
                f"{recovery_url}/jmap/",
                auth=httpx2.BasicAuth("admin", recovery_pw),
                json={
                    "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
                    "methodCalls": [
                        ["x:NetworkListener/query", {}, "lq"],
                        [
                            "x:NetworkListener/get",
                            {"#ids": {"resultOf": "lq", "name": "x:NetworkListener/query", "path": "/ids"}},
                            "lg",
                        ],
                    ],
                },
            )
            listeners = listed.json()["methodResponses"][1][1]["list"]
            destroy_ids = [item["id"] for item in listeners if item.get("name") != "http"]
            if destroy_ids:
                await client.post(
                    f"{recovery_url}/jmap/",
                    auth=httpx2.BasicAuth("admin", recovery_pw),
                    json={
                        "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
                        "methodCalls": [["x:NetworkListener/set", {"destroy": destroy_ids}, "ld"]],
                    },
                )
    finally:
        await stop(p2)

    # Phase 3: normal-mode startup seeds the default 25/hr senderDomain+rcpt throttle; raise_local_rate_limits updates it
    p3 = spawn(dict(os.environ))
    try:
        await wait_for_stalwart_jmap(normal_url, creds["username"], creds["secret"], timeout_s=15.0)
        first = await raise_local_rate_limits(normal_url, creds["username"], creds["secret"])
        assert first["inbound_found"] >= 1
        assert first["inbound_updated"] >= 1

        second = await raise_local_rate_limits(normal_url, creds["username"], creds["secret"])
        assert second["inbound_found"] >= 1
        assert second["inbound_updated"] == 0
    finally:
        await stop(p3)
