"""Unattended Stalwart 1.3+ JMAP provisioner (recovery-mode bootstrap & idempotent config)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx2

from quartz.channels._common import write_private_file

__all__ = [
    "JMAP_CORE_CAPABILITY",
    "STALWART_JMAP_CAPABILITY",
    "UNWANTED_LISTENER_NAMES",
    "StalwartAccountSpec",
    "StalwartProvisionError",
    "StalwartProvisionSpec",
    "add_stalwart_accounts",
    "bootstrap_stalwart",
    "configure_stalwart",
    "load_provision_spec",
    "raise_local_rate_limits",
    "wait_for_stalwart_jmap",
    "write_provision_spec",
]

JMAP_CORE_CAPABILITY = "urn:ietf:params:jmap:core"
STALWART_JMAP_CAPABILITY = "urn:stalwart:jmap"
_USING = [JMAP_CORE_CAPABILITY, STALWART_JMAP_CAPABILITY]
UNWANTED_LISTENER_NAMES = frozenset({"smtp", "pop3s", "sieve"})
_DEFAULT_REQUEST_TIMEOUT_S = 15.0
_DEFAULT_POLL_INTERVAL_S = 0.25


class StalwartProvisionError(RuntimeError):
    """Raised when Stalwart JMAP provisioning fails."""


@dataclasses.dataclass(frozen=True, slots=True)
class StalwartAccountSpec:
    """Desired Stalwart internal user account."""

    name: str
    password: str
    description: str = ""
    roles: str | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("account name must be non-empty")
        if not self.password:
            raise ValueError(f"password for account {self.name!r} must be non-empty")
        if self.roles is not None and self.roles not in ("User", "Admin"):
            raise ValueError("roles must be 'User' or 'Admin' when set")


@dataclasses.dataclass(frozen=True, slots=True)
class StalwartProvisionSpec:
    """Declarative specification for bootstrapping and configuring a private Stalwart server."""

    hostname: str
    domain: str = "example.internal"
    data_dir: str = "/var/lib/stalwart/"
    log_dir: str = "/var/log/stalwart/"
    cert_path: str | None = None
    key_path: str | None = None
    http_bind: str = "127.0.0.1:8080"
    https_port: int = 8444
    accounts: tuple[StalwartAccountSpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.hostname or not self.hostname.strip():
            raise ValueError("hostname must be a non-empty FQDN")
        if not self.domain or not self.domain.strip():
            raise ValueError("domain must be non-empty")
        if not (1 <= self.https_port <= 65535):
            raise ValueError(f"https_port must be in 1..65535, got {self.https_port}")
        if bool(self.cert_path) != bool(self.key_path):
            raise ValueError("cert_path and key_path must both be set or both be None")


def _spec_to_dict(spec: StalwartProvisionSpec) -> dict[str, Any]:
    return {
        "hostname": spec.hostname,
        "domain": spec.domain,
        "data_dir": spec.data_dir,
        "log_dir": spec.log_dir,
        "cert_path": spec.cert_path,
        "key_path": spec.key_path,
        "http_bind": spec.http_bind,
        "https_port": spec.https_port,
        "accounts": [
            {
                "name": acct.name,
                "password": acct.password,
                "description": acct.description,
                **({"roles": acct.roles} if acct.roles else {}),
            }
            for acct in spec.accounts
        ],
    }


def write_provision_spec(spec: StalwartProvisionSpec, path: Path) -> Path:
    """Atomically write *spec* as JSON with ``0o600`` permissions."""
    payload = json.dumps(_spec_to_dict(spec), indent=2) + "\n"
    return write_private_file(path, payload, mode=0o600)


def load_provision_spec(path: Path) -> StalwartProvisionSpec:
    """Load and validate a :class:`StalwartProvisionSpec` from JSON file *path*."""
    raw = json.loads(path.expanduser().read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("provision spec JSON must be an object")

    raw_accounts = raw.get("accounts") or []
    if not isinstance(raw_accounts, list):
        raise ValueError("provision spec 'accounts' must be a list")

    accounts = tuple(
        StalwartAccountSpec(
            name=str(item["name"]),
            password=str(item["password"]),
            description=str(item.get("description", "")),
            roles=(str(item["roles"]) if item.get("roles") else None),
        )
        for item in raw_accounts
    )
    cert_path = str(raw["cert_path"]) if raw.get("cert_path") else None
    key_path = str(raw["key_path"]) if raw.get("key_path") else None
    return StalwartProvisionSpec(
        hostname=str(raw["hostname"]),
        domain=str(raw.get("domain", "example.internal")),
        data_dir=str(raw.get("data_dir", "/var/lib/stalwart/")),
        log_dir=str(raw.get("log_dir", "/var/log/stalwart/")),
        cert_path=cert_path,
        key_path=key_path,
        http_bind=str(raw.get("http_bind", "127.0.0.1:8080")),
        https_port=int(raw.get("https_port", 8444)),
        accounts=accounts,
    )


def _normalize_jmap_endpoint(url: str) -> str:
    raw = url.strip()
    if not raw:
        raise StalwartProvisionError("Stalwart URL must be non-empty")
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        raise StalwartProvisionError(f"Invalid Stalwart URL: {raw!r}")
    path = parsed.path or ""
    if path.endswith("/jmap/"):
        norm_path = path
    elif path.endswith("/jmap"):
        norm_path = f"{path}/"
    elif path in ("", "/"):
        norm_path = "/jmap/"
    else:
        norm_path = f"{path.rstrip('/')}/jmap/"
    return urlunsplit((parsed.scheme, parsed.netloc, norm_path, "", ""))


def _ensure_trailing_slash(path: str) -> str:
    return path if path.endswith("/") else f"{path}/"


@asynccontextmanager
async def _client_scope(client: httpx2.AsyncClient | None):
    if client is not None:
        yield client
        return
    async with httpx2.AsyncClient(timeout=_DEFAULT_REQUEST_TIMEOUT_S) as owned:
        yield owned


async def _jmap_call(
    client: httpx2.AsyncClient,
    endpoint: str,
    auth: httpx2.BasicAuth,
    method_calls: list[list[Any]],
) -> dict[str, dict[str, Any]]:
    body = {"using": _USING, "methodCalls": method_calls}
    try:
        resp = await client.post(endpoint, json=body, auth=auth)
    except httpx2.HTTPError as exc:
        raise StalwartProvisionError(f"Failed to reach Stalwart JMAP at {endpoint}: {exc}") from exc

    if resp.status_code >= 400:
        raise StalwartProvisionError(f"Stalwart JMAP HTTP {resp.status_code} at {endpoint}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise StalwartProvisionError(f"Invalid JSON from Stalwart JMAP at {endpoint}: {exc}") from exc

    responses = data.get("methodResponses")
    if not isinstance(responses, list):
        raise StalwartProvisionError(f"Missing methodResponses from Stalwart JMAP at {endpoint}")

    results: dict[str, dict[str, Any]] = {}
    for entry in responses:
        if not isinstance(entry, list) or len(entry) != 3:
            raise StalwartProvisionError(f"Malformed methodResponse entry: {entry!r}")
        method_name, payload, call_id = entry
        if method_name == "error":
            err_type = payload.get("type", "unknown") if isinstance(payload, Mapping) else "unknown"
            err_desc = payload.get("description", "") if isinstance(payload, Mapping) else str(payload)
            detail = f"{err_type}: {err_desc}" if err_desc else str(err_type)
            raise StalwartProvisionError(f"JMAP call {call_id!r} failed ({detail})")
        results[str(call_id)] = dict(payload) if isinstance(payload, Mapping) else {}
    return results


def _check_set_errors(call_id: str, result: Mapping[str, Any]) -> None:
    for field in ("notCreated", "notUpdated", "notDestroyed"):
        errors = result.get(field)
        if not isinstance(errors, Mapping) or not errors:
            continue
        formatted: list[str] = []
        for obj_id, info in errors.items():
            if isinstance(info, Mapping):
                err_type = info.get("type", "error")
                desc = info.get("description", "")
                formatted.append(f"{obj_id}={err_type}({desc})" if desc else f"{obj_id}={err_type}")
            else:
                formatted.append(f"{obj_id}={info}")
        raise StalwartProvisionError(f"JMAP {call_id} {field}: {', '.join(formatted)}")


async def wait_for_stalwart_jmap(
    url: str,
    username: str,
    password: str,
    *,
    timeout_s: float = 15.0,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, Any]:
    """Wait until Stalwart's recovery/admin JMAP endpoint accepts authenticated requests."""
    endpoint = _normalize_jmap_endpoint(url)
    auth = httpx2.BasicAuth(username, password)
    deadline = time.monotonic() + max(timeout_s, 0.1)
    last_error: str | None = None

    async with _client_scope(client) as http:
        while True:
            remaining = deadline - time.monotonic()
            req_timeout = min(_DEFAULT_REQUEST_TIMEOUT_S, max(0.1, remaining))
            try:
                resp = await http.post(
                    endpoint,
                    json={"using": _USING, "methodCalls": []},
                    auth=auth,
                    timeout=req_timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, Mapping) and "methodResponses" in data:
                        return dict(data)
                    last_error = "unexpected JMAP response payload"
                elif resp.status_code in (401, 403):
                    raise StalwartProvisionError(
                        f"Authentication rejected by Stalwart JMAP at {endpoint} (HTTP {resp.status_code})"
                    )
                else:
                    last_error = f"HTTP {resp.status_code}"
            except StalwartProvisionError:
                raise
            except (httpx2.HTTPError, ValueError) as exc:
                last_error = str(exc)

            if time.monotonic() >= deadline:
                raise StalwartProvisionError(
                    f"Timed out after {timeout_s:.1f}s waiting for Stalwart JMAP at {endpoint} ({last_error})"
                )
            await asyncio.sleep(min(_DEFAULT_POLL_INTERVAL_S, max(0.05, deadline - time.monotonic())))


def _build_bootstrap_payload(spec: StalwartProvisionSpec) -> dict[str, Any]:
    return {
        "defaultHostname": spec.hostname,
        "defaultDomain": spec.domain,
        "requestTlsCertificate": False,
        "generateDkimKeys": False,
        "publishMx": False,
        "dataStore": {
            "@type": "RocksDb",
            "path": _ensure_trailing_slash(spec.data_dir),
            "blobSize": 4096,
            "bufferSize": 8388608,
            "cacheSize": 16777216,
            "poolWorkers": 2,
        },
        "blobStore": {"@type": "Default"},
        "searchStore": {"@type": "Default"},
        "inMemoryStore": {"@type": "Default"},
        "directory": {"@type": "Internal"},
        "dnsServer": {"@type": "Manual"},
        "tracer": {
            "@type": "Log",
            "path": _ensure_trailing_slash(spec.log_dir),
            "prefix": "stalwart.log",
            "rotate": "daily",
            "ansi": False,
            "multiline": False,
            "enable": True,
            "level": "info",
            "lossy": False,
            "events": {},
            "eventsPolicy": "exclude",
        },
    }


async def bootstrap_stalwart(
    url: str,
    admin_user: str,
    admin_pass: str,
    spec: StalwartProvisionSpec,
    *,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, str]:
    """Run Phase 1 ``x:Bootstrap/set`` to write Stalwart's initial ``config.json``."""
    endpoint = _normalize_jmap_endpoint(url)
    auth = httpx2.BasicAuth(admin_user, admin_pass)
    method_calls = [["x:Bootstrap/set", {"update": {"singleton": _build_bootstrap_payload(spec)}}, "b1"]]

    async with _client_scope(client) as http:
        responses = await _jmap_call(http, endpoint, auth, method_calls)

    result = responses.get("b1", {})
    try:
        _check_set_errors("x:Bootstrap/set", result)
    except StalwartProvisionError as exc:
        if "Invalid default domain" in str(exc):
            raise StalwartProvisionError(
                f"{exc} — Stalwart requires an IANA-recognized TLD (e.g. .internal, .network, .dev, .bot, .sh, .box) "
                f"and rejects non-IANA TLDs (got {spec.domain!r})."
            ) from exc
        raise
    updated = result.get("updated")
    singleton = updated.get("singleton") if isinstance(updated, Mapping) else None
    if not isinstance(singleton, Mapping):
        raise StalwartProvisionError("x:Bootstrap/set did not return updated['singleton']")

    username = str(singleton.get("username") or f"admin@{spec.domain}")
    secret = str(singleton.get("secret") or "")
    if not secret:
        raise StalwartProvisionError("x:Bootstrap/set did not return generated admin secret")
    return {"username": username, "secret": secret}


def _desired_listeners(spec: StalwartProvisionSpec) -> dict[str, dict[str, Any]]:
    return {
        "http": {
            "name": "http",
            "protocol": "http",
            "bind": {spec.http_bind: True},
            "useTls": False,
            "implicitTls": False,
        },
        "https": {
            "name": "https",
            "protocol": "http",
            "bind": {f"[::]:{spec.https_port}": True},
            "useTls": True,
            "implicitTls": True,
        },
        "imaps": {
            "name": "imaps",
            "protocol": "imap",
            "bind": {"[::]:993": True},
            "useTls": True,
            "implicitTls": True,
        },
        "submissions": {
            "name": "submissions",
            "protocol": "smtp",
            "bind": {"[::]:465": True},
            "useTls": True,
            "implicitTls": True,
        },
    }


def _listener_key(obj: Mapping[str, Any]) -> str:
    return str(obj.get("name") or obj.get("id") or "")


def _find_matching_certificate_id(
    certificates: list[Mapping[str, Any]],
    cert_path: str,
    key_path: str,
) -> str | None:
    for cert in certificates:
        cert_obj = cert.get("certificate")
        key_obj = cert.get("privateKey")
        if not isinstance(cert_obj, Mapping) or not isinstance(key_obj, Mapping):
            continue
        if (
            cert_obj.get("@type") == "File"
            and cert_obj.get("filePath") == cert_path
            and key_obj.get("@type") == "File"
            and key_obj.get("filePath") == key_path
        ):
            cert_id = cert.get("id")
            if cert_id:
                return str(cert_id)
    return None


def _plan_listener_changes(
    existing_listeners: list[Mapping[str, Any]],
    spec: StalwartProvisionSpec,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    desired = _desired_listeners(spec)
    by_name: dict[str, Mapping[str, Any]] = {}
    destroy: list[str] = []

    for listener in existing_listeners:
        key = _listener_key(listener)
        listener_id = str(listener.get("id") or key)
        if key in UNWANTED_LISTENER_NAMES:
            destroy.append(listener_id)
            continue
        if key in desired:
            by_name[key] = listener

    create: dict[str, dict[str, Any]] = {}
    update: dict[str, dict[str, Any]] = {}
    for name, target in desired.items():
        current = by_name.get(name)
        if current is None:
            create[name] = target
            continue
        listener_id = str(current.get("id") or name)
        patch = {
            "protocol": target["protocol"],
            "bind": _build_bind_patch(current.get("bind"), target["bind"]),
            "useTls": target["useTls"],
            "implicitTls": target["implicitTls"],
        }
        update[listener_id] = patch
    return create, update, destroy


def _build_bind_patch(current_bind: Any, target_bind: Mapping[str, bool]) -> dict[str, bool | None]:
    # In JMAP/Stalwart map patches, returning the exact desired dict ensures clean bind state
    # while explicitly clearing stale entries via `null` if they were previously present.
    patch: dict[str, bool | None] = {}
    if isinstance(current_bind, Mapping):
        for addr in current_bind:
            if addr not in target_bind:
                patch[str(addr)] = None
    for addr, enabled in target_bind.items():
        patch[addr] = enabled
    return patch


def _find_domain_id(domains: list[Mapping[str, Any]], domain_name: str) -> str:
    for item in domains:
        if str(item.get("name") or "").lower() == domain_name.lower():
            domain_id = item.get("id")
            if domain_id:
                return str(domain_id)
    raise StalwartProvisionError(f"Domain {domain_name!r} not found in Stalwart")


def _plan_account_changes(
    existing_accounts: list[Mapping[str, Any]],
    domain_id: str,
    accounts: tuple[StalwartAccountSpec, ...],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str], list[str]]:
    by_name: dict[str, Mapping[str, Any]] = {}
    for acct in existing_accounts:
        acct_type = acct.get("@type")
        if acct_type is not None and str(acct_type) != "User":
            continue
        acct_domain = acct.get("domainId")
        if acct_domain is None or str(acct_domain) != domain_id:
            continue
        name = str(acct.get("name") or "").lower()
        if name:
            by_name[name] = acct

    seen_spec_names: set[str] = set()
    create: dict[str, dict[str, Any]] = {}
    update: dict[str, dict[str, Any]] = {}
    created_names: list[str] = []
    updated_names: list[str] = []

    for spec_acct in accounts:
        norm_key = spec_acct.name.lower()
        if norm_key in seen_spec_names:
            raise StalwartProvisionError(f"Duplicate account name in provision spec: {spec_acct.name!r}")
        seen_spec_names.add(norm_key)

        existing = by_name.get(norm_key)
        cred: dict[str, Any] = {"0": {"@type": "Password", "secret": spec_acct.password}}
        roles_obj = {"@type": spec_acct.roles} if spec_acct.roles else None
        if existing is None:
            create_obj: dict[str, Any] = {
                "@type": "User",
                "name": spec_acct.name,
                "domainId": domain_id,
                "description": spec_acct.description,
                "credentials": cred,
            }
            if roles_obj is not None:
                create_obj["roles"] = roles_obj
            create[spec_acct.name] = create_obj
            created_names.append(spec_acct.name)
            continue
        acct_id = str(existing.get("id") or "")
        if not acct_id:
            raise StalwartProvisionError(f"Existing account {spec_acct.name!r} is missing an id")
        # Clear any secondary credential slots when rotating/updating password.
        existing_creds = existing.get("credentials")
        if isinstance(existing_creds, Mapping):
            for key in existing_creds:
                if str(key) != "0":
                    cred[str(key)] = None
        patch: dict[str, Any] = {"credentials": cred}
        if spec_acct.description and existing.get("description") != spec_acct.description:
            patch["description"] = spec_acct.description
        if roles_obj is not None and existing.get("roles") != roles_obj:
            patch["roles"] = roles_obj
        update[acct_id] = patch
        updated_names.append(spec_acct.name)
    return create, update, created_names, updated_names


async def _ensure_certificate_id(
    http: httpx2.AsyncClient,
    endpoint: str,
    auth: httpx2.BasicAuth,
    existing_certs: list[Mapping[str, Any]],
    cert_path: str,
    key_path: str,
) -> tuple[str, bool]:
    existing_id = _find_matching_certificate_id(existing_certs, cert_path, key_path)
    if existing_id is not None:
        return existing_id, False

    cert_res = await _jmap_call(
        http,
        endpoint,
        auth,
        [
            [
                "x:Certificate/set",
                {
                    "create": {
                        "cert1": {
                            "certificate": {"@type": "File", "filePath": cert_path},
                            "privateKey": {"@type": "File", "filePath": key_path},
                        }
                    }
                },
                "c1",
            ]
        ],
    )
    if "c1" not in cert_res:
        raise StalwartProvisionError("x:Certificate/set did not return a response for call 'c1'")
    c1 = cert_res["c1"]
    _check_set_errors("x:Certificate/set", c1)
    created_map = c1.get("created")
    cert_entry = created_map.get("cert1") if isinstance(created_map, Mapping) else None
    cert_id = str(cert_entry.get("id") or "") if isinstance(cert_entry, Mapping) else ""
    if not cert_id:
        raise StalwartProvisionError("x:Certificate/set did not return created['cert1']['id']")
    return cert_id, True


async def configure_stalwart(
    url: str,
    admin_user: str,
    admin_pass: str,
    spec: StalwartProvisionSpec,
    *,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, Any]:
    """Run Phase 2 idempotent post-bootstrap configuration on Stalwart."""
    endpoint = _normalize_jmap_endpoint(url)
    auth = httpx2.BasicAuth(admin_user, admin_pass)

    async with _client_scope(client) as http:
        query_calls: list[list[Any]] = [
            ["x:Domain/get", {}, "domains"],
            ["x:NetworkListener/query", {}, "lq"],
            [
                "x:NetworkListener/get",
                {"#ids": {"resultOf": "lq", "name": "x:NetworkListener/query", "path": "/ids"}},
                "listeners",
            ],
            ["x:Account/get", {}, "accounts"],
        ]
        if spec.cert_path and spec.key_path:
            query_calls.append(["x:Certificate/get", {}, "certs"])

        initial = await _jmap_call(http, endpoint, auth, query_calls)
        domains = list(initial.get("domains", {}).get("list") or [])
        accounts = list(initial.get("accounts", {}).get("list") or [])
        existing_listeners = list(initial.get("listeners", {}).get("list") or [])
        certs = list(initial.get("certs", {}).get("list") or [])

        cert_id: str | None = None
        cert_created = False
        if spec.cert_path and spec.key_path:
            cert_id, cert_created = await _ensure_certificate_id(
                http, endpoint, auth, certs, spec.cert_path, spec.key_path
            )

        l_create, l_update, l_destroy = _plan_listener_changes(existing_listeners, spec)
        domain_id = _find_domain_id(domains, spec.domain)
        a_create, a_update, a_created_names, a_updated_names = _plan_account_changes(accounts, domain_id, spec.accounts)

        mutate_calls: list[list[Any]] = []
        expected_ids: list[tuple[str, str]] = []
        if cert_id is not None:
            mutate_calls.append(
                [
                    "x:SystemSettings/set",
                    {"update": {"singleton": {"defaultCertificateId": cert_id}}},
                    "ss",
                ]
            )
            expected_ids.append(("ss", "x:SystemSettings/set"))

        if l_create or l_update or l_destroy:
            l_args: dict[str, Any] = {}
            if l_create:
                l_args["create"] = l_create
            if l_update:
                l_args["update"] = l_update
            if l_destroy:
                l_args["destroy"] = l_destroy
            mutate_calls.append(["x:NetworkListener/set", l_args, "ls"])
            expected_ids.append(("ls", "x:NetworkListener/set"))

        if a_create or a_update:
            a_args: dict[str, Any] = {}
            if a_create:
                a_args["create"] = a_create
            if a_update:
                a_args["update"] = a_update
            mutate_calls.append(["x:Account/set", a_args, "as"])
            expected_ids.append(("as", "x:Account/set"))

        if mutate_calls:
            mutated = await _jmap_call(http, endpoint, auth, mutate_calls)
            for call_id, method_name in expected_ids:
                if call_id not in mutated:
                    raise StalwartProvisionError(f"{method_name} did not return a response for call {call_id!r}")
                _check_set_errors(method_name, mutated[call_id])

    return {
        "domain": spec.domain,
        "domain_id": domain_id,
        "certificate_id": cert_id,
        "certificate_created": cert_created,
        "listeners_created": sorted(l_create),
        "listeners_updated": sorted(l_update),
        "listeners_destroyed": sorted(l_destroy),
        "accounts_created": sorted(a_created_names),
        "accounts_updated": sorted(a_updated_names),
    }


async def raise_local_rate_limits(
    url: str,
    admin_user: str,
    admin_pass: str,
    *,
    count: int = 5000,
    period_ms: int = 3600000,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, Any]:
    """Raise built-in local rate-limit throttles that throttle private-server mail.

    Updates the default inbound ``senderDomain+rcpt`` throttle (25/hour) and any
    per-recipient-domain outbound throttle to a generous private-server limit.
    Returns counts of updated throttles per direction.
    """

    endpoint = _normalize_jmap_endpoint(url)
    auth = httpx2.BasicAuth(admin_user, admin_pass)
    targets = [
        ("inbound", "x:MtaInboundThrottle", {"senderDomain", "rcpt"}),
        ("outbound", "x:MtaOutboundThrottle", {"rcptDomain"}),
    ]
    updated: dict[str, int] = {}
    found: dict[str, int] = {}
    async with _client_scope(client) as http:
        for label, method_base, wanted_keys in targets:
            listed = await _jmap_call(http, endpoint, auth, [[f"{method_base}/get", {}, "lst"]])
            lst = listed.get("lst") or {}
            items = lst.get("list") or []
            found[label] = 0
            updated[label] = 0
            updates: dict[str, Any] = {}
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                key_obj = item.get("key") or {}
                if not isinstance(key_obj, Mapping):
                    continue
                present = {str(k) for k, v in key_obj.items() if v}
                if not wanted_keys.issubset(present):
                    continue
                found[label] += 1
                oid = str(item.get("id") or "")
                if not oid:
                    continue
                rate = item.get("rate") or {}
                if (
                    isinstance(rate, Mapping)
                    and int(rate.get("count") or 0) >= count
                    and int(rate.get("period") or 0) == period_ms
                ):
                    continue
                updates[oid] = {"rate": {"count": int(count), "period": int(period_ms)}}
                updated[label] += 1
            if updates:
                mutated = await _jmap_call(http, endpoint, auth, [[f"{method_base}/set", {"update": updates}, "upd"]])
                if "upd" not in mutated:
                    raise StalwartProvisionError(f"{method_base}/set did not return a response for call 'upd'")
                _check_set_errors(f"{method_base}/set", mutated["upd"])
    return {
        "inbound_found": found.get("inbound", 0),
        "inbound_updated": updated.get("inbound", 0),
        "outbound_found": found.get("outbound", 0),
        "outbound_updated": updated.get("outbound", 0),
        "count": int(count),
        "period_ms": int(period_ms),
    }


async def add_stalwart_accounts(
    url: str,
    admin_user: str,
    admin_pass: str,
    spec: StalwartProvisionSpec,
    *,
    allow_update: bool = False,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, Any]:
    """Surgically create (or optionally rotate) accounts in *spec* without touching listeners or certs."""
    if not spec.accounts:
        raise StalwartProvisionError("No accounts provided in provision spec")

    endpoint = _normalize_jmap_endpoint(url)
    auth = httpx2.BasicAuth(admin_user, admin_pass)

    async with _client_scope(client) as http:
        initial = await _jmap_call(
            http,
            endpoint,
            auth,
            [
                ["x:Domain/get", {}, "domains"],
                ["x:Account/get", {}, "accounts"],
            ],
        )
        domains = list(initial.get("domains", {}).get("list") or [])
        accounts = list(initial.get("accounts", {}).get("list") or [])

        domain_id = _find_domain_id(domains, spec.domain)
        a_create, a_update, a_created_names, a_updated_names = _plan_account_changes(accounts, domain_id, spec.accounts)
        if a_updated_names and not allow_update:
            existing_list = ", ".join(f"{name}@{spec.domain}" for name in sorted(a_updated_names))
            raise StalwartProvisionError(
                f"Account(s) already exist: {existing_list} (pass --reset-password to rotate an existing password)"
            )

        a_args: dict[str, Any] = {}
        if a_create:
            a_args["create"] = a_create
        if a_update:
            a_args["update"] = a_update
        if a_args:
            mutated = await _jmap_call(http, endpoint, auth, [["x:Account/set", a_args, "as"]])
            if "as" not in mutated:
                raise StalwartProvisionError("x:Account/set did not return a response for call 'as'")
            _check_set_errors("x:Account/set", mutated["as"])

    return {
        "domain": spec.domain,
        "domain_id": domain_id,
        "accounts_created": sorted(a_created_names),
        "accounts_updated": sorted(a_updated_names),
    }
