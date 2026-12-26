"""Unprivileged WebAuthn approval web server & wake-up dispatcher (``quartz-sudo-web.service``).

Runs as ``sudobroker`` (Linux) or ``_www`` (macOS). Listens on a Unix domain
socket (``/run/quartz-sudo-web/web.sock`` or ``/var/run/quartz-sudo-web/web.sock``,
mode ``0600``) exposed exclusively to your tailnet via ``tailscale serve``.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import logging
import os
import secrets
import signal
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from quartz.sudo.notifier import send_wakeup
from quartz.sudo.protocol import CONFIG_FILE, CTRL_SOCK, NOTIFY_FILE, WEB_SOCK, ipc_call

log = logging.getLogger("quartz.sudo.web")

_BASE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #0f1115;
  --card: #181c24;
  --border: #2a3140;
  --text: #e8ecf2;
  --muted: #98a2b3;
  --accent: #22c55e;
  --accent-hover: #16a34a;
  --danger: #ef4444;
  --danger-hover: #dc2626;
  --warn-bg: #2e2412;
  --warn-border: #ca8a04;
  --code-bg: #101319;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f4f6f9;
    --card: #ffffff;
    --border: #d5dce6;
    --text: #111827;
    --muted: #526071;
    --warn-bg: #fefce8;
    --warn-border: #ca8a04;
    --code-bg: #f1f5f9;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 16px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}
.card {
  max-width: 640px;
  margin: 0 auto;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 20px;
}
h1 { margin: 0 0 6px; font-size: 1.25rem; }
.meta { color: var(--muted); font-size: 0.9rem; margin-bottom: 14px; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.78rem;
  font-weight: 600;
  background: var(--code-bg);
  border: 1px solid var(--border);
}
.warn {
  background: var(--warn-bg);
  border: 1px solid var(--warn-border);
  border-radius: 10px;
  padding: 10px 12px;
  margin: 12px 0;
  font-size: 0.92rem;
}
.section-label {
  font-size: 0.78rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
  margin: 14px 0 6px;
}
ol.argv {
  margin: 0;
  padding: 10px 12px 10px 30px;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 10px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.88rem;
  overflow-x: auto;
  word-break: break-all;
}
ol.argv li { padding: 2px 0; }
.files {
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.8rem;
  overflow-x: auto;
  word-break: break-all;
}
.actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-top: 20px;
}
button {
  appearance: none;
  border: 0;
  border-radius: 12px;
  padding: 15px 14px;
  font-size: 1rem;
  font-weight: 600;
  cursor: pointer;
  color: #fff;
}
button:disabled { opacity: 0.55; cursor: not-allowed; }
.btn-approve { background: var(--accent); }
.btn-approve:hover:not(:disabled) { background: var(--accent-hover); }
.btn-deny { background: var(--danger); }
.btn-deny:hover:not(:disabled) { background: var(--danger-hover); }
.btn-pause { background: #64748b; grid-column: 1 / -1; padding: 11px 14px; font-size: 0.9rem; }
.btn-pause:hover:not(:disabled) { background: #475569; }
.btn-full { grid-column: 1 / -1; }
#status {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--code-bg);
  border: 1px solid var(--border);
  font-size: 0.92rem;
  display: none;
}
#status.visible { display: block; }
.spinner {
  display: inline-block;
  width: 14px;
  height: 14px;
  border: 2px solid var(--muted);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
  vertical-align: middle;
  margin-right: 8px;
}
@keyframes spin { to { transform: rotate(360deg); } }
.badge-ok { background: #14532d; color: #bbf7d0; border-color: #16a34a; }
.badge-err { background: #7f1d1d; color: #fecaca; border-color: #ef4444; }
details.out-box { margin-top: 10px; }
details.out-box summary { cursor: pointer; color: var(--muted); font-size: 0.85rem; }
pre.out-pre {
  margin: 6px 0 0;
  padding: 10px;
  border-radius: 8px;
  background: var(--bg);
  border: 1px solid var(--border);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.8rem;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 320px;
}
.pending-list { list-style: none; padding: 0; margin: 12px 0 0; display: grid; gap: 10px; }
.pending-item {
  display: block;
  text-decoration: none;
  color: inherit;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
}
.pending-item:hover { border-color: var(--accent); }
.pending-reason { font-weight: 600; margin-bottom: 4px; }
.pending-sub { color: var(--muted); font-size: 0.82rem; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.nav-link { color: var(--muted); font-size: 0.85rem; text-decoration: none; float: right; }
.nav-link:hover { color: var(--text); }
"""

_WEBAUTHN_HELPERS_JS = """
function b64uToBuf(str) {
  const pad = '='.repeat((4 - (str.length % 4)) % 4);
  const bin = atob(str.replace(/-/g, '+').replace(/_/g, '/') + pad);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out.buffer;
}
function bufToB64u(buf) {
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
}
function parseRequestOpts(json) {
  if (typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function') {
    return PublicKeyCredential.parseRequestOptionsFromJSON(json);
  }
  return {
    ...json,
    challenge: b64uToBuf(json.challenge),
    allowCredentials: (json.allowCredentials || []).map(c => ({ ...c, id: b64uToBuf(c.id) })),
  };
}
function parseCreationOpts(json) {
  if (typeof PublicKeyCredential.parseCreationOptionsFromJSON === 'function') {
    return PublicKeyCredential.parseCreationOptionsFromJSON(json);
  }
  return {
    ...json,
    challenge: b64uToBuf(json.challenge),
    user: { ...json.user, id: b64uToBuf(json.user.id) },
    excludeCredentials: (json.excludeCredentials || []).map(c => ({ ...c, id: b64uToBuf(c.id) })),
  };
}
function serializeAssertion(cred) {
  if (typeof cred.toJSON === 'function') return cred.toJSON();
  return {
    id: cred.id,
    rawId: bufToB64u(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64u(cred.response.clientDataJSON),
      authenticatorData: bufToB64u(cred.response.authenticatorData),
      signature: bufToB64u(cred.response.signature),
      userHandle: cred.response.userHandle ? bufToB64u(cred.response.userHandle) : null,
    },
  };
}
function serializeAttestation(cred) {
  if (typeof cred.toJSON === 'function') return cred.toJSON();
  return {
    id: cred.id,
    rawId: bufToB64u(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64u(cred.response.clientDataJSON),
      attestationObject: bufToB64u(cred.response.attestationObject),
      transports: typeof cred.response.getTransports === 'function' ? cred.response.getTransports() : ['internal'],
    },
  };
}
"""


def _safe_js_json(val: Any) -> str:
    return json.dumps(val).replace("</", "<\\/")


def _render_approval_page(req: dict[str, Any], nonce: str) -> str:
    req_id = html.escape(str(req["request_id"]))
    status = str(req.get("status", "pending"))
    reason = html.escape(str(req.get("reason", "")))
    cwd = html.escape(str(req.get("cwd", "/root")))
    cmd_hash = html.escape(str(req.get("command_hash", "")))
    expires_in = int(req.get("expires_in", 0))
    caller_uid = html.escape(str(req.get("caller_uid", "")))

    argv_items = "\n".join(f"<li><code>{html.escape(json.dumps(arg))}</code></li>" for arg in req.get("argv", []))
    file_snaps: dict[str, Any] = req.get("file_snapshots") or {}
    if file_snaps:
        lines = [
            f"<div><strong>{html.escape(arg)}</strong><br>sha256: {html.escape(info['sha256'])} ({int(info['size'])} B)</div>"
            for arg, info in file_snaps.items()
        ]
        files_block = f'<div class="section-label">Non-root file arguments (hash-locked)</div><div class="files">{"".join(lines)}</div>'
    else:
        files_block = ""

    disabled = " disabled" if status != "pending" else ""
    status_banner = (
        "" if status == "pending" else f'<div class="warn">Request status: <strong>{html.escape(status)}</strong></div>'
    )

    js = f"""
{_WEBAUTHN_HELPERS_JS}
const reqId = {_safe_js_json(str(req["request_id"]))};
const cmdHash = {_safe_js_json(str(req.get("command_hash", "")))};
const initialStatus = {_safe_js_json(status)};
const expiresAt = Date.now() + ({expires_in} * 1000);
const timerEl = document.getElementById('timer');
const statusEl = document.getElementById('status');
const approveBtn = document.getElementById('approve-btn');
const denyBtn = document.getElementById('deny-btn');
const denyPauseBtn = document.getElementById('deny-pause-btn');

function setStatus(msg) {{
  statusEl.textContent = msg;
  statusEl.classList.add('visible');
}}
function setRunningStatus(msg) {{
  statusEl.textContent = '';
  const sp = document.createElement('span');
  sp.className = 'spinner';
  statusEl.appendChild(sp);
  statusEl.appendChild(document.createTextNode(msg));
  statusEl.classList.add('visible');
}}
function renderOutcome(st) {{
  statusEl.textContent = '';
  const ok = st.status === 'completed' && st.exit_code === 0;
  const badge = document.createElement('span');
  badge.className = 'badge ' + (ok ? 'badge-ok' : 'badge-err');
  badge.textContent = ok ? 'SUCCESS' : (st.status || 'FAILED').toUpperCase();
  statusEl.appendChild(badge);
  const dur = st.duration_ms != null ? (' in ' + (st.duration_ms / 1000).toFixed(2) + 's') : '';
  const ec = st.exit_code != null ? (' (exit ' + st.exit_code + ')') : '';
  const err = st.error ? (' — ' + st.error) : '';
  statusEl.appendChild(document.createTextNode(' ' + ec + dur + err));
  if (st.stdout_tail || st.stderr_tail) {{
    const det = document.createElement('details');
    det.className = 'out-box';
    const sum = document.createElement('summary');
    sum.textContent = 'Output (stdout / stderr)';
    det.appendChild(sum);
    if (st.stdout_tail) {{
      const pre = document.createElement('pre');
      pre.className = 'out-pre';
      pre.textContent = st.stdout_tail;
      det.appendChild(pre);
    }}
    if (st.stderr_tail) {{
      const preErr = document.createElement('pre');
      preErr.className = 'out-pre';
      preErr.textContent = '[stderr]\\n' + st.stderr_tail;
      det.appendChild(preErr);
    }}
    statusEl.appendChild(det);
  }}
  statusEl.classList.add('visible');
}}
function disableButtons() {{
  approveBtn.disabled = true;
  denyBtn.disabled = true;
  if (denyPauseBtn) denyPauseBtn.disabled = true;
}}
function enableButtons() {{
  approveBtn.disabled = false;
  denyBtn.disabled = false;
  if (denyPauseBtn) denyPauseBtn.disabled = false;
}}

let timerIv = null;
function updateTimer() {{
  if (!timerEl || initialStatus !== 'pending') return;
  const left = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
  timerEl.textContent = left + 's';
  if (left === 0) {{
    if (timerIv) {{ clearInterval(timerIv); timerIv = null; }}
    disableButtons();
    setStatus('Request expired.');
  }}
}}
if (timerEl && initialStatus === 'pending' && {expires_in} > 0) {{
  updateTimer();
  timerIv = setInterval(updateTimer, 1000);
  document.addEventListener('visibilitychange', updateTimer);
}}

let polling = false;
async function pollStatus() {{
  if (polling) return;
  polling = true;
  if (timerIv) {{ clearInterval(timerIv); timerIv = null; }}
  setRunningStatus('Approved — executing command...');
  try {{
    while (true) {{
      const resp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/status');
      const data = await resp.json();
      if (!resp.ok || !data.ok) {{
        setStatus('Status error: ' + (data.error || 'unknown'));
        break;
      }}
      if (data.status !== 'running' && data.status !== 'pending') {{
        renderOutcome(data);
        break;
      }}
      await new Promise(r => setTimeout(r, 500));
    }}
  }} catch (err) {{
    setStatus('Error polling status: ' + String(err));
  }} finally {{
    polling = false;
  }}
}}
if (initialStatus === 'running') {{
  disableButtons();
  pollStatus();
}}

let abortCtrl = new AbortController();
approveBtn.addEventListener('click', async () => {{
  disableButtons();
  setStatus('Requesting biometric verification...');
  abortCtrl.abort();
  abortCtrl = new AbortController();
  try {{
    const optResp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/options', {{ method: 'POST' }});
    const optData = await optResp.json();
    if (!optResp.ok || !optData.ok) {{
      setStatus('Error: ' + (optData.error || 'Could not start approval'));
      return;
    }}
    const publicKey = parseRequestOpts(optData.options);
    const cred = await navigator.credentials.get({{ publicKey, signal: abortCtrl.signal }});
    if (!cred) {{
      setStatus('No credential returned.');
      enableButtons();
      return;
    }}
    const encoded = serializeAssertion(cred);
    setRunningStatus('Verifying signature...');
    const verResp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/approve', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ assertion: encoded, command_hash: cmdHash }}),
    }});
    const verData = await verResp.json();
    if (verResp.ok && verData.ok) {{
      if (verData.status === 'running') {{
        pollStatus();
      }} else {{
        renderOutcome(verData);
      }}
    }} else if (verData.auth_ok) {{
      renderOutcome(verData);
    }} else {{
      if (verResp.status === 404 && typeof PublicKeyCredential.signalUnknownCredential === 'function') {{
        try {{
          await PublicKeyCredential.signalUnknownCredential({{
            rpId: publicKey.rpId,
            credentialId: encoded.id,
          }});
        }} catch (_) {{}}
      }}
      setStatus('Verification failed: ' + (verData.error || 'unknown error'));
      if (verResp.status !== 429) {{
        enableButtons();
      }}
    }}
  }} catch (err) {{
    if (err && err.name === 'NotAllowedError') {{
      setStatus('Biometric prompt cancelled.');
    }} else {{
      setStatus('Error: ' + (err && err.message ? err.message : String(err)));
    }}
    enableButtons();
  }}
}});

async function sendDeny(pause) {{
  disableButtons();
  setStatus(pause ? 'Denying and pausing for 5m...' : 'Denying request...');
  try {{
    const resp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/deny', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ pause: !!pause }}),
    }});
    const data = await resp.json();
    if (data.ok) {{
      const cd = data.cooldown_s != null ? (' (' + data.cooldown_s + 's cooldown)') : '';
      setStatus('Denied' + cd + '.');
    }} else {{
      setStatus('Error: ' + (data.error || 'failed'));
    }}
  }} catch (err) {{
    setStatus('Error: ' + String(err));
  }}
}}
denyBtn.addEventListener('click', () => sendDeny(false));
if (denyPauseBtn) denyPauseBtn.addEventListener('click', () => sendDeny(true));
"""

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo Approval</title>
<style nonce="{nonce}">{_BASE_CSS}</style>
</head>
<body>
<main class="card">
  <a class="nav-link" href="/pending">Pending Queue</a>
  <h1>Privileged Command Approval</h1>
  <div class="meta">
    ID: <span class="badge">{req_id}</span>
    &middot; UID: <span class="badge">{caller_uid}</span>
    &middot; CWD: <span class="badge">{cwd}</span>
    &middot; Expires: <span class="badge" id="timer">{expires_in}s</span>
  </div>
  {status_banner}
  <div class="warn">
    <strong>Agent-supplied reason (unverified):</strong><br>{reason}
  </div>
  <div class="section-label">Exact command (no shell, JSON-encoded argv)</div>
  <ol class="argv">{argv_items}</ol>
  {files_block}
  <div class="section-label">Signed payload SHA-256</div>
  <div class="files">{cmd_hash}</div>
  <div class="actions">
    <button id="approve-btn" class="btn-approve"{disabled}>Approve with Biometrics</button>
    <button id="deny-btn" class="btn-deny"{disabled}>Deny</button>
    <button id="deny-pause-btn" class="btn-pause"{disabled}>Deny &amp; Pause 5m</button>
  </div>
  <div id="status" role="status" aria-live="polite"></div>
</main>
<script nonce="{nonce}">{js}</script>
</body>
</html>"""


def _render_enroll_page(token: str, label: str, nonce: str) -> str:
    js = f"""
{_WEBAUTHN_HELPERS_JS}
const token = {_safe_js_json(token)};
const btn = document.getElementById('enroll-btn');
const statusEl = document.getElementById('status');
function setStatus(msg) {{
  statusEl.textContent = msg;
  statusEl.classList.add('visible');
}}
btn.addEventListener('click', async () => {{
  btn.disabled = true;
  setStatus('Preparing passkey registration...');
  try {{
    const optResp = await fetch('/api/enroll/' + encodeURIComponent(token) + '/options', {{ method: 'POST' }});
    const optData = await optResp.json();
    if (!optResp.ok || !optData.ok) {{
      setStatus('Error: ' + (optData.error || 'invalid or expired enrollment token'));
      return;
    }}
    const publicKey = parseCreationOpts(optData.options);
    let cred;
    try {{
      cred = await navigator.credentials.create({{ publicKey }});
    }} catch (err) {{
      if (err && err.name === 'InvalidStateError') {{
        setStatus('A passkey for this device is already enrolled.');
      }} else if (err && err.name === 'NotAllowedError') {{
        setStatus('Registration cancelled.');
        btn.disabled = false;
      }} else {{
        setStatus('WebAuthn error: ' + (err && err.message ? err.message : String(err)));
        btn.disabled = false;
      }}
      return;
    }}
    const encoded = serializeAttestation(cred);
    setStatus('Verifying passkey with broker...');
    try {{
      const doneResp = await fetch('/api/enroll/' + encodeURIComponent(token) + '/complete', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ response: encoded }}),
      }});
      const doneData = await doneResp.json();
      if (doneResp.ok && doneData.ok) {{
        setStatus('Passkey enrolled! You can close this tab.');
      }} else {{
        if (typeof PublicKeyCredential.signalUnknownCredential === 'function') {{
          try {{
            await PublicKeyCredential.signalUnknownCredential({{
              rpId: publicKey.rp.id,
              credentialId: encoded.id,
            }});
          }} catch (_) {{}}
        }}
        setStatus('Enrollment failed: ' + (doneData.error || 'unknown error'));
        btn.disabled = false;
      }}
    }} catch (netErr) {{
      if (typeof PublicKeyCredential.signalUnknownCredential === 'function') {{
        try {{
          await PublicKeyCredential.signalUnknownCredential({{
            rpId: publicKey.rp.id,
            credentialId: encoded.id,
          }});
        }} catch (_) {{}}
      }}
      setStatus('Network error during verification: ' + String(netErr));
      btn.disabled = false;
    }}
  }} catch (err) {{
    setStatus('Error: ' + String(err));
    btn.disabled = false;
  }}
}});
"""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo — Enroll Passkey</title>
<style nonce="{nonce}">{_BASE_CSS}</style>
</head>
<body>
<main class="card">
  <h1>Enroll Phone Passkey</h1>
  <div class="meta">Label: <span class="badge">{html.escape(label)}</span></div>
  <p>Tap below to register this phone's biometrics as a Quartz Sudo approver. This link is single-use.</p>
  <div class="actions">
    <button id="enroll-btn" class="btn-approve btn-full">Register Passkey with Biometrics</button>
  </div>
  <div id="status" role="status" aria-live="polite"></div>
</main>
<script nonce="{nonce}">{js}</script>
</body>
</html>"""


def _render_pending_page(requests: list[dict[str, Any]], nonce: str) -> str:
    if not requests:
        body = '<p class="meta">No pending approval requests right now.</p>'
    else:
        items: list[str] = []
        for req in requests:
            rid = html.escape(str(req.get("request_id", "")))
            reason = html.escape(str(req.get("reason", "")))
            binary = html.escape(str(req.get("resolved_binary", "")))
            status = html.escape(str(req.get("status", "pending")))
            expires = int(req.get("expires_in", 0))
            items.append(
                f'<li><a class="pending-item" href="/r/{rid}">'
                f'<div class="pending-reason">{reason}</div>'
                f'<div class="pending-sub">{binary} &middot; '
                f'<span class="badge">{status}</span> &middot; {expires}s left</div>'
                f"</a></li>"
            )
        body = f'<ul class="pending-list">{"".join(items)}</ul>'
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo — Pending Queue</title>
<style nonce="{nonce}">{_BASE_CSS}</style>
</head>
<body>
<main class="card">
  <h1>Pending Approval Requests</h1>
  {body}
</main>
</body>
</html>"""


def _render_simple_page(title: str, message: str, nonce: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style nonce="{nonce}">{_BASE_CSS}</style>
</head>
<body>
<main class="card">
  <h1>{html.escape(title)}</h1>
  <p>{html.escape(message)}</p>
</main>
</body>
</html>"""


class _UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_handler(ctrl_sock: Path) -> type[BaseHTTPRequestHandler]:
    class SudoWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15.0

        def address_string(self) -> str:
            if isinstance(self.client_address, tuple):
                return str(self.client_address[0])
            return "unix"

        def _check_same_origin_post(self) -> bool:
            """Reject cross-site POSTs using Fetch Metadata (Sec-Fetch-Site) when present."""
            sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            return not (sfs and sfs not in ("same-origin", "none"))

        def log_message(self, format: str, *args: Any) -> None:
            log.info("%s", format % args)

        def _send_security_headers(self, nonce: str | None = None) -> None:
            if nonce:
                csp = (
                    f"default-src 'none'; script-src 'nonce-{nonce}' 'strict-dynamic'; "
                    f"style-src 'nonce-{nonce}'; connect-src 'self'; "
                    f"object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                )
            else:
                csp = "default-src 'none'; frame-ancestors 'none'"
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")

        def _send_html(self, status: int, body: str, nonce: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self._send_security_headers(nonce)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > 65_536:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            nonce = secrets.token_urlsafe(18)

            if path == "/healthz":
                self._send_json(200, {"ok": True, "service": "quartz-sudo-web"})
                return

            if path == "/pending":
                try:
                    res = ipc_call(ctrl_sock, {"action": "list_pending"})
                except (OSError, EOFError, ValueError) as exc:
                    self._send_html(
                        503, _render_simple_page("Broker Unavailable", f"Could not reach broker: {exc}", nonce), nonce
                    )
                    return
                raw_reqs = res.get("requests")
                reqs: list[dict[str, Any]] = raw_reqs if isinstance(raw_reqs, list) else []
                self._send_html(200, _render_pending_page(reqs, nonce), nonce)
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "r" and parts[3] == "status":
                req_id = parts[2]
                try:
                    res = ipc_call(ctrl_sock, {"action": "get_status", "request_id": req_id})
                except (OSError, EOFError, ValueError) as exc:
                    self._send_json(503, {"ok": False, "error": f"Broker unavailable: {exc}"})
                    return
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path.startswith("/r/"):
                req_id = path[len("/r/") :].strip("/")
                if not req_id or "/" in req_id:
                    self._send_html(404, _render_simple_page("Not Found", "Invalid request URL.", nonce), nonce)
                    return
                try:
                    res = ipc_call(ctrl_sock, {"action": "get_request", "request_id": req_id})
                except (OSError, EOFError, ValueError) as exc:
                    self._send_html(
                        503, _render_simple_page("Broker Unavailable", f"Could not reach broker: {exc}", nonce), nonce
                    )
                    return
                if not res.get("ok"):
                    self._send_html(
                        404,
                        _render_simple_page(
                            "Request Unavailable", str(res.get("error", "Not found or expired.")), nonce
                        ),
                        nonce,
                    )
                    return
                req_obj = res["request"]
                if req_obj.get("status") not in ("pending", "running"):
                    st = str(req_obj.get("status", "finished"))
                    err = (req_obj.get("result") or {}).get("error")
                    msg = f"Request {req_id} is {st}." + (f" ({err})" if err else "")
                    self._send_html(200, _render_simple_page("Request Finished", msg, nonce), nonce)
                    return
                self._send_html(200, _render_approval_page(req_obj, nonce), nonce)
                return

            if path.startswith("/enroll/"):
                token = path[len("/enroll/") :].strip("/")
                if not token or "/" in token:
                    self._send_html(404, _render_simple_page("Not Found", "Invalid enrollment URL.", nonce), nonce)
                    return
                try:
                    res = ipc_call(ctrl_sock, {"action": "get_enroll_options", "token": token})
                except (OSError, EOFError, ValueError) as exc:
                    self._send_html(
                        503, _render_simple_page("Broker Unavailable", f"Could not reach broker: {exc}", nonce), nonce
                    )
                    return
                if not res.get("ok"):
                    self._send_html(
                        404,
                        _render_simple_page(
                            "Enrollment Expired", str(res.get("error", "Invalid or expired token.")), nonce
                        ),
                        nonce,
                    )
                    return
                self._send_html(200, _render_enroll_page(token, str(res.get("label", "Phone Passkey")), nonce), nonce)
                return

            self._send_html(
                200,
                _render_simple_page("Quartz Sudo Broker", "Open an approval link from your wake-up email.", nonce),
                nonce,
            )

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._check_same_origin_post():
                self._send_json(403, {"ok": False, "error": "Cross-site POST forbidden"})
                return
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            parts = [p for p in path.split("/") if p]
            try:
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "r":
                    req_id, verb = parts[2], parts[3]
                    if verb == "options":
                        res = ipc_call(ctrl_sock, {"action": "get_auth_options", "request_id": req_id})
                        self._send_json(200 if res.get("ok") else 404, res)
                        return
                    if verb == "approve":
                        res = ipc_call(
                            ctrl_sock,
                            {
                                "action": "submit_assertion",
                                "request_id": req_id,
                                "assertion": body.get("assertion", {}),
                                "command_hash": body.get("command_hash"),
                            },
                            timeout=30.0,
                        )
                        code = 200 if (res.get("ok") or res.get("auth_ok")) else int(res.get("status", 400))
                        self._send_json(code, res)
                        return
                    if verb == "deny":
                        res = ipc_call(
                            ctrl_sock,
                            {"action": "deny_request", "request_id": req_id, "pause": bool(body.get("pause", False))},
                        )
                        self._send_json(200 if res.get("ok") else 404, res)
                        return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "enroll":
                    token, verb = parts[2], parts[3]
                    if verb == "options":
                        res = ipc_call(ctrl_sock, {"action": "get_enroll_options", "token": token})
                        self._send_json(200 if res.get("ok") else 404, res)
                        return
                    if verb == "complete":
                        res = ipc_call(
                            ctrl_sock,
                            {"action": "complete_enroll", "token": token, "response": body.get("response", {})},
                        )
                        self._send_json(200 if res.get("ok") else 400, res)
                        return
            except (OSError, EOFError, ValueError) as exc:
                self._send_json(503, {"ok": False, "error": f"Broker unavailable: {exc}"})
                return

            self._send_json(404, {"ok": False, "error": "Unknown endpoint"})

    return SudoWebHandler


def _notify_worker(ctrl_sock: Path, notify_file: Path, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            res = ipc_call(ctrl_sock, {"action": "wait_notify", "timeout_s": 20.0}, timeout=25.0)
            event = res.get("event")
            if event:
                notify_cfg = (
                    json.loads(notify_file.read_text(encoding="utf-8")) if notify_file.exists() else {"type": "none"}
                )
                send_wakeup(notify_cfg, event)
        except Exception as exc:
            if not stop_event.is_set():
                log.warning("Notify worker error: %s", exc)
                stop_event.wait(timeout=2.0)


def serve_web(
    *,
    ctrl_sock: Path = CTRL_SOCK,
    web_sock: Path | None = WEB_SOCK,
    tcp_bind: tuple[str, int] | None = None,
    notify_file: Path = NOTIFY_FILE,
    stop_event: threading.Event | None = None,
) -> None:
    stop_ev = stop_event if stop_event is not None else threading.Event()
    handler_cls = _make_handler(ctrl_sock)

    if tcp_bind is not None:
        server: Any = ThreadingHTTPServer(tcp_bind, handler_cls)
        listen_desc = f"http://{tcp_bind[0]}:{tcp_bind[1]}"
    else:
        assert web_sock is not None
        web_sock.parent.mkdir(parents=True, exist_ok=True)
        if web_sock.exists():
            web_sock.unlink()
        old_umask = os.umask(0o077)
        try:
            server = _UnixThreadingHTTPServer(str(web_sock), handler_cls)
        finally:
            os.umask(old_umask)
        os.chmod(web_sock, 0o600)
        listen_desc = f"unix:{web_sock}"

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_ev.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    def _watch_stop() -> None:
        stop_ev.wait()
        with contextlib.suppress(Exception):
            server.shutdown()

    threading.Thread(target=_watch_stop, daemon=True).start()

    t_notify = threading.Thread(
        target=_notify_worker,
        args=(ctrl_sock, notify_file, stop_ev),
        daemon=True,
    )
    t_notify.start()
    log.info("quartz-sudo-web listening on %s (ctrl=%s)", listen_desc, ctrl_sock)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        stop_ev.set()
        with contextlib.suppress(Exception):
            server.server_close()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Quartz sudo WebAuthn approval web server")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="Path to config.json")
    parser.add_argument("--notify-config", type=Path, default=NOTIFY_FILE, help="Path to notify.json")
    parser.add_argument("--tcp", help="Optional host:port for local testing instead of Unix socket")
    args = parser.parse_args(argv)

    cfg = json.loads(args.config.read_text(encoding="utf-8")) if args.config.exists() else {}
    ctrl_sock = Path(cfg.get("ctrl_sock", CTRL_SOCK))
    web_sock = Path(cfg.get("web_sock", WEB_SOCK))
    tcp_bind: tuple[str, int] | None = None
    if args.tcp:
        host, port_s = args.tcp.rsplit(":", 1)
        tcp_bind = (host, int(port_s))

    serve_web(ctrl_sock=ctrl_sock, web_sock=web_sock, tcp_bind=tcp_bind, notify_file=args.notify_config)


if __name__ == "__main__":
    main(sys.argv[1:])
