package sudo

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const baseCSS = `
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
.btn-deny.armed { outline: 3px solid var(--danger); outline-offset: 2px; animation: armed-pulse 1.2s ease-in-out infinite; }
@keyframes armed-pulse { 0%,100% { filter: brightness(1); } 50% { filter: brightness(1.3); } }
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
`

const webAuthnHelpersJS = `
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
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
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
`

func safeJSJSON(v any) string {
	b, _ := json.Marshal(v)
	return strings.ReplaceAll(string(b), "</", `<\/`)
}

func renderApprovalPage(req map[string]any, nonce string, initialAction string) string {
	reqIDStr, _ := req["request_id"].(string)
	reqID := html.EscapeString(reqIDStr)
	status, _ := req["status"].(string)
	if status == "" {
		status = "pending"
	}
	// Deep-link intent from the mail progress card (?action=approve|deny).
	// UX hint only, never authorization: approve still requires a valid
	// WebAuthn assertion bound to command_hash. Ignore anything else, and
	// never auto-act on a request that is no longer pending.
	if status != "pending" || (initialAction != "approve" && initialAction != "deny") {
		initialAction = ""
	}
	reasonStr, _ := req["reason"].(string)
	reason := html.EscapeString(reasonStr)
	cwdStr, _ := req["cwd"].(string)
	if cwdStr == "" {
		cwdStr = DefaultExecCWD
	}
	cwd := html.EscapeString(cwdStr)
	cmdHashStr, _ := req["command_hash"].(string)
	cmdHash := html.EscapeString(cmdHashStr)
	expiresIn := 0
	if v, ok := asInt(req["expires_in"]); ok {
		expiresIn = v
	}
	callerUID := html.EscapeString(fmt.Sprint(req["caller_uid"]))

	var argvItems strings.Builder
	if argv, ok := req["argv"].([]any); ok {
		for _, a := range argv {
			jb, _ := json.Marshal(a)
			argvItems.WriteString("<li><code>")
			argvItems.WriteString(html.EscapeString(string(jb)))
			argvItems.WriteString("</code></li>\n")
		}
	}

	filesBlock := ""
	if snaps, ok := req["file_snapshots"].(map[string]any); ok && len(snaps) > 0 {
		var fb strings.Builder
		for arg, raw := range snaps {
			info, _ := raw.(map[string]any)
			sha, _ := info["sha256"].(string)
			sz, _ := asInt(info["size"])
			fb.WriteString(fmt.Sprintf("<div><strong>%s</strong><br>sha256: %s (%d B)</div>",
				html.EscapeString(arg), html.EscapeString(sha), sz))
		}
		filesBlock = `<div class="section-label">Non-root file arguments (hash-locked)</div><div class="files">` + fb.String() + `</div>`
	}

	disabled := ""
	statusBanner := ""
	if status != "pending" {
		disabled = " disabled"
		statusBanner = `<div class="warn">Request status: <strong>` + html.EscapeString(status) + `</strong></div>`
	}

	js := fmt.Sprintf(`
%s
const reqId = %s;
const cmdHash = %s;
const initialStatus = %s;
const initialAction = %s;
const expiresAt = Date.now() + (%d * 1000);
const timerEl = document.getElementById('timer');
const statusEl = document.getElementById('status');
const approveBtn = document.getElementById('approve-btn');
const denyBtn = document.getElementById('deny-btn');
const denyPauseBtn = document.getElementById('deny-pause-btn');

function setStatus(msg) {
  statusEl.textContent = msg;
  statusEl.classList.add('visible');
}
function setRunningStatus(msg) {
  statusEl.textContent = '';
  const sp = document.createElement('span');
  sp.className = 'spinner';
  statusEl.appendChild(sp);
  statusEl.appendChild(document.createTextNode(msg));
  statusEl.classList.add('visible');
}
function renderOutcome(st) {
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
  if (st.stdout_tail || st.stderr_tail) {
    const det = document.createElement('details');
    det.className = 'out-box';
    const sum = document.createElement('summary');
    sum.textContent = 'Output (stdout / stderr)';
    det.appendChild(sum);
    if (st.stdout_tail) {
      const pre = document.createElement('pre');
      pre.className = 'out-pre';
      pre.textContent = st.stdout_tail;
      det.appendChild(pre);
    }
    if (st.stderr_tail) {
      const preErr = document.createElement('pre');
      preErr.className = 'out-pre';
      preErr.textContent = '[stderr]\n' + st.stderr_tail;
      det.appendChild(preErr);
    }
    statusEl.appendChild(det);
  }
  statusEl.classList.add('visible');
}
function disableButtons() {
  approveBtn.disabled = true;
  denyBtn.disabled = true;
  if (denyPauseBtn) denyPauseBtn.disabled = true;
}
function enableButtons() {
  approveBtn.disabled = false;
  denyBtn.disabled = false;
  if (denyPauseBtn) denyPauseBtn.disabled = false;
}

let timerIv = null;
function updateTimer() {
  if (!timerEl || initialStatus !== 'pending') return;
  const left = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
  timerEl.textContent = left + 's';
  if (left === 0) {
    if (timerIv) { clearInterval(timerIv); timerIv = null; }
    disableButtons();
    setStatus('Request expired.');
  }
}
if (timerEl && initialStatus === 'pending' && %d > 0) {
  updateTimer();
  timerIv = setInterval(updateTimer, 1000);
  document.addEventListener('visibilitychange', updateTimer);
}

let polling = false;
async function pollStatus() {
  if (polling) return;
  polling = true;
  if (timerIv) { clearInterval(timerIv); timerIv = null; }
  setRunningStatus('Approved — executing command...');
  try {
    while (true) {
      const resp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/status');
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        setStatus('Status error: ' + (data.error || 'unknown'));
        break;
      }
      if (data.status !== 'running' && data.status !== 'pending') {
        renderOutcome(data);
        break;
      }
      await new Promise(r => setTimeout(r, 500));
    }
  } catch (err) {
    setStatus('Error polling status: ' + String(err));
  } finally {
    polling = false;
  }
}
if (initialStatus === 'running') {
  disableButtons();
  pollStatus();
}

let abortCtrl = new AbortController();
async function startApprove() {
  disableButtons();
  setStatus('Requesting biometric verification...');
  abortCtrl.abort();
  abortCtrl = new AbortController();
  try {
    const optResp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/options', { method: 'POST' });
    const optData = await optResp.json();
    if (!optResp.ok || !optData.ok) {
      setStatus('Error: ' + (optData.error || 'Could not start approval'));
      return;
    }
    const publicKey = parseRequestOpts(optData.options);
    const cred = await navigator.credentials.get({ publicKey, signal: abortCtrl.signal });
    if (!cred) {
      setStatus('No credential returned.');
      enableButtons();
      return;
    }
    const encoded = serializeAssertion(cred);
    setRunningStatus('Verifying signature...');
    const verResp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/approve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ assertion: encoded, command_hash: cmdHash }),
    });
    const verData = await verResp.json();
    if (verResp.ok && verData.ok) {
      if (verData.status === 'running') {
        pollStatus();
      } else {
        renderOutcome(verData);
      }
    } else if (verData.auth_ok) {
      renderOutcome(verData);
    } else {
      if (verResp.status === 404 && typeof PublicKeyCredential.signalUnknownCredential === 'function') {
        try {
          await PublicKeyCredential.signalUnknownCredential({
            rpId: publicKey.rpId,
            credentialId: encoded.id,
          });
        } catch (_) {}
      }
      setStatus('Verification failed: ' + (verData.error || 'unknown error'));
      if (verResp.status !== 429) {
        enableButtons();
      }
    }
  } catch (err) {
    if (err && err.name === 'NotAllowedError') {
      setStatus('Biometric prompt cancelled. Tap Approve with Biometrics to try again.');
    } else {
      setStatus('Error: ' + (err && err.message ? err.message : String(err)));
    }
    enableButtons();
  }
}
approveBtn.addEventListener('click', () => { void startApprove(); });

async function sendDeny(pause) {
  disableButtons();
  setStatus(pause ? 'Denying and pausing for 5m...' : 'Denying request...');
  try {
    const resp = await fetch('/api/r/' + encodeURIComponent(reqId) + '/deny', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pause: !!pause }),
    });
    const data = await resp.json();
    if (data.ok) {
      const cd = data.cooldown_s != null ? (' (' + data.cooldown_s + 's cooldown)') : '';
      setStatus('Denied' + cd + '.');
    } else {
      setStatus('Error: ' + (data.error || 'failed'));
    }
  } catch (err) {
    setStatus('Error: ' + String(err));
  }
}
denyBtn.addEventListener('click', () => sendDeny(false));
if (denyPauseBtn) denyPauseBtn.addEventListener('click', () => sendDeny(true));

// Deep-link intent from the mail progress card (?action=approve|deny).
// Approve auto-starts: the biometric ceremony itself confirms intent, and
// no approval is submitted without a valid assertion. Deny never auto-fires
// on a GET deep link (prefetchers/mis-taps must not irreversibly deny) —
// it only arms the Deny button for one explicit confirming tap here.
if (initialStatus === 'pending' && initialAction === 'approve') {
  void startApprove();
} else if (initialStatus === 'pending' && initialAction === 'deny') {
  denyBtn.classList.add('armed');
  setStatus('Tap Deny to confirm denying this request.');
}
`, webAuthnHelpersJS, safeJSJSON(reqIDStr), safeJSJSON(cmdHashStr), safeJSJSON(status), safeJSJSON(initialAction), expiresIn, expiresIn)

	return fmt.Sprintf(`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo Approval</title>
<style nonce="%s">%s</style>
</head>
<body>
<main class="card">
  <a class="nav-link" href="/pending">Pending Queue</a>
  <h1>Privileged Command Approval</h1>
  <div class="meta">
    ID: <span class="badge">%s</span>
    &middot; UID: <span class="badge">%s</span>
    &middot; CWD: <span class="badge">%s</span>
    &middot; Expires: <span class="badge" id="timer">%ds</span>
  </div>
  %s
  <div class="warn">
    <strong>Agent-supplied reason (unverified):</strong><br>%s
  </div>
  <div class="section-label">Exact command (no shell, JSON-encoded argv)</div>
  <ol class="argv">%s</ol>
  %s
  <div class="section-label">Signed payload SHA-256</div>
  <div class="files">%s</div>
  <div class="actions">
    <button id="approve-btn" class="btn-approve"%s>Approve with Biometrics</button>
    <button id="deny-btn" class="btn-deny"%s>Deny</button>
    <button id="deny-pause-btn" class="btn-pause"%s>Deny &amp; Pause 5m</button>
  </div>
  <div id="status" role="status" aria-live="polite"></div>
</main>
<script nonce="%s">%s</script>
</body>
</html>`, nonce, baseCSS, reqID, callerUID, cwd, expiresIn, statusBanner, reason, argvItems.String(), filesBlock, cmdHash, disabled, disabled, disabled, nonce, js)
}

func renderEnrollPage(token, label, nonce string) string {
	js := fmt.Sprintf(`
%s
const token = %s;
const btn = document.getElementById('enroll-btn');
const statusEl = document.getElementById('status');
function setStatus(msg) {
  statusEl.textContent = msg;
  statusEl.classList.add('visible');
}
btn.addEventListener('click', async () => {
  btn.disabled = true;
  setStatus('Preparing passkey registration...');
  try {
    const optResp = await fetch('/api/enroll/' + encodeURIComponent(token) + '/options', { method: 'POST' });
    const optData = await optResp.json();
    if (!optResp.ok || !optData.ok) {
      setStatus('Error: ' + (optData.error || 'invalid or expired enrollment token'));
      return;
    }
    const publicKey = parseCreationOpts(optData.options);
    let cred;
    try {
      cred = await navigator.credentials.create({ publicKey });
    } catch (err) {
      if (err && err.name === 'InvalidStateError') {
        setStatus('A passkey for this device is already enrolled.');
      } else if (err && err.name === 'NotAllowedError') {
        setStatus('Registration cancelled.');
        btn.disabled = false;
      } else {
        setStatus('WebAuthn error: ' + (err && err.message ? err.message : String(err)));
        btn.disabled = false;
      }
      return;
    }
    const encoded = serializeAttestation(cred);
    setStatus('Verifying passkey with broker...');
    try {
      const doneResp = await fetch('/api/enroll/' + encodeURIComponent(token) + '/complete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ response: encoded }),
      });
      const doneData = await doneResp.json();
      if (doneResp.ok && doneData.ok) {
        setStatus('Passkey enrolled! You can close this tab.');
      } else {
        if (typeof PublicKeyCredential.signalUnknownCredential === 'function') {
          try {
            await PublicKeyCredential.signalUnknownCredential({
              rpId: publicKey.rp.id,
              credentialId: encoded.id,
            });
          } catch (_) {}
        }
        setStatus('Enrollment failed: ' + (doneData.error || 'unknown error'));
        btn.disabled = false;
      }
    } catch (netErr) {
      if (typeof PublicKeyCredential.signalUnknownCredential === 'function') {
        try {
          await PublicKeyCredential.signalUnknownCredential({
            rpId: publicKey.rp.id,
            credentialId: encoded.id,
          });
        } catch (_) {}
      }
      setStatus('Network error during verification: ' + String(netErr));
      btn.disabled = false;
    }
  } catch (err) {
    setStatus('Error: ' + String(err));
    btn.disabled = false;
  }
});
`, webAuthnHelpersJS, safeJSJSON(token))

	return fmt.Sprintf(`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo — Enroll Passkey</title>
<style nonce="%s">%s</style>
</head>
<body>
<main class="card">
  <h1>Enroll Phone Passkey</h1>
  <div class="meta">Label: <span class="badge">%s</span></div>
  <p>Tap below to register this phone's biometrics as a Quartz Sudo approver. This link is single-use.</p>
  <div class="actions">
    <button id="enroll-btn" class="btn-approve btn-full">Register Passkey with Biometrics</button>
  </div>
  <div id="status" role="status" aria-live="polite"></div>
</main>
<script nonce="%s">%s</script>
</body>
</html>`, nonce, baseCSS, html.EscapeString(label), nonce, js)
}

func renderPendingPage(requests []any, nonce string) string {
	body := `<p class="meta">No pending approval requests right now.</p>`
	if len(requests) > 0 {
		var sb strings.Builder
		sb.WriteString(`<ul class="pending-list">`)
		for _, item := range requests {
			req, _ := item.(map[string]any)
			if req == nil {
				continue
			}
			rid := html.EscapeString(fmt.Sprint(req["request_id"]))
			reason := html.EscapeString(fmt.Sprint(req["reason"]))
			binary := html.EscapeString(fmt.Sprint(req["resolved_binary"]))
			st := html.EscapeString(fmt.Sprint(req["status"]))
			expires := 0
			if v, ok := asInt(req["expires_in"]); ok {
				expires = v
			}
			sb.WriteString(fmt.Sprintf(
				`<li><a class="pending-item" href="/r/%s"><div class="pending-reason">%s</div><div class="pending-sub">%s &middot; <span class="badge">%s</span> &middot; %ds left</div></a></li>`,
				rid, reason, binary, st, expires,
			))
		}
		sb.WriteString(`</ul>`)
		body = sb.String()
	}
	return fmt.Sprintf(`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Quartz Sudo — Pending Queue</title>
<style nonce="%s">%s</style>
</head>
<body>
<main class="card">
  <h1>Pending Approval Requests</h1>
  %s
</main>
</body>
</html>`, nonce, baseCSS, body)
}

func renderSimplePage(title, message, nonce string) string {
	return fmt.Sprintf(`<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s</title>
<style nonce="%s">%s</style>
</head>
<body>
<main class="card">
  <h1>%s</h1>
  <p>%s</p>
</main>
</body>
</html>`, html.EscapeString(title), nonce, baseCSS, html.EscapeString(title), html.EscapeString(message))
}

func setSecurityHeaders(h http.Header, nonce string) {
	csp := "default-src 'none'; frame-ancestors 'none'"
	if nonce != "" {
		csp = fmt.Sprintf(
			"default-src 'none'; script-src 'nonce-%s' 'strict-dynamic'; style-src 'nonce-%s'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
			nonce, nonce,
		)
	}
	h.Set("Content-Security-Policy", csp)
	h.Set("X-Frame-Options", "DENY")
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("Cross-Origin-Opener-Policy", "same-origin")
	h.Set("Cross-Origin-Resource-Policy", "same-origin")
	h.Set("Cache-Control", "no-store")
}

func writeHTML(w http.ResponseWriter, status int, body, nonce string) {
	setSecurityHeaders(w.Header(), nonce)
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func writeJSON(w http.ResponseWriter, status int, payload map[string]any) {
	raw, _ := json.Marshal(payload)
	setSecurityHeaders(w.Header(), "")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

func readJSONBody(r *http.Request) (map[string]any, error) {
	if r.Body == nil {
		return map[string]any{}, nil
	}
	defer r.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(r.Body, 65_537))
	if err != nil {
		return nil, err
	}
	if len(raw) > 65_536 {
		return nil, errors.New("Request body too large")
	}
	if len(bytes.TrimSpace(raw)) == 0 {
		return map[string]any{}, nil
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		return nil, err
	}
	if data == nil {
		return nil, errors.New("JSON body must be an object")
	}
	return data, nil
}

func checkSameOriginPOST(r *http.Request) bool {
	sfs := strings.ToLower(strings.TrimSpace(r.Header.Get("Sec-Fetch-Site")))
	return sfs == "" || sfs == "same-origin" || sfs == "none"
}

func splitPath(p string) []string {
	var out []string
	for _, seg := range strings.Split(p, "/") {
		if seg != "" {
			out = append(out, seg)
		}
	}
	return out
}

// NewWebHandler builds the HTTP handler for the approval & enrollment web UI.
func NewWebHandler(ctrlSock string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path

		switch r.Method {
		case http.MethodGet:
			if path == "/healthz" {
				writeJSON(w, http.StatusOK, map[string]any{"ok": true, "service": "quartz-sudo-web"})
				return
			}
			parts := splitPath(path)
			if len(parts) == 4 && parts[0] == "api" && parts[1] == "r" && parts[3] == "status" {
				res, err := IPCCall(ctrlSock, map[string]any{"action": "get_status", "request_id": parts[2]}, 30*time.Second)
				if err != nil {
					writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
					return
				}
				code := http.StatusNotFound
				if ok, _ := res["ok"].(bool); ok {
					code = http.StatusOK
				}
				writeJSON(w, code, res)
				return
			}
			nonce := randomB64URL(18)
			if path == "/pending" {
				res, err := IPCCall(ctrlSock, map[string]any{"action": "list_pending"}, 30*time.Second)
				if err != nil {
					writeHTML(w, http.StatusServiceUnavailable,
						renderSimplePage("Broker Unavailable", fmt.Sprintf("Could not reach broker: %v", err), nonce), nonce)
					return
				}
				reqs, _ := res["requests"].([]any)
				writeHTML(w, http.StatusOK, renderPendingPage(reqs, nonce), nonce)
				return
			}
			if strings.HasPrefix(path, "/r/") {
				reqID := strings.Trim(strings.TrimPrefix(path, "/r/"), "/")
				if reqID == "" || strings.Contains(reqID, "/") {
					writeHTML(w, http.StatusNotFound, renderSimplePage("Not Found", "Invalid request URL.", nonce), nonce)
					return
				}
				res, err := IPCCall(ctrlSock, map[string]any{"action": "get_request", "request_id": reqID}, 30*time.Second)
				if err != nil {
					writeHTML(w, http.StatusServiceUnavailable,
						renderSimplePage("Broker Unavailable", fmt.Sprintf("Could not reach broker: %v", err), nonce), nonce)
					return
				}
				if ok, _ := res["ok"].(bool); !ok {
					errMsg, _ := res["error"].(string)
					if errMsg == "" {
						errMsg = "Not found or expired."
					}
					writeHTML(w, http.StatusNotFound, renderSimplePage("Request Unavailable", errMsg, nonce), nonce)
					return
				}
				reqObj, _ := res["request"].(map[string]any)
				st, _ := reqObj["status"].(string)
				if st != "pending" && st != "running" {
					msg := fmt.Sprintf("Request %s is %s.", reqID, st)
					if rmap, ok := reqObj["result"].(map[string]any); ok {
						if e, ok := rmap["error"].(string); ok && e != "" {
							msg += fmt.Sprintf(" (%s)", e)
						}
					}
					writeHTML(w, http.StatusOK, renderSimplePage("Request Finished", msg, nonce), nonce)
					return
				}
				writeHTML(w, http.StatusOK, renderApprovalPage(reqObj, nonce, r.URL.Query().Get("action")), nonce)
				return
			}
			if strings.HasPrefix(path, "/enroll/") {
				tok := strings.Trim(strings.TrimPrefix(path, "/enroll/"), "/")
				if tok == "" || strings.Contains(tok, "/") {
					writeHTML(w, http.StatusNotFound, renderSimplePage("Not Found", "Invalid enrollment URL.", nonce), nonce)
					return
				}
				res, err := IPCCall(ctrlSock, map[string]any{"action": "get_enroll_options", "token": tok}, 30*time.Second)
				if err != nil {
					writeHTML(w, http.StatusServiceUnavailable,
						renderSimplePage("Broker Unavailable", fmt.Sprintf("Could not reach broker: %v", err), nonce), nonce)
					return
				}
				if ok, _ := res["ok"].(bool); !ok {
					errMsg, _ := res["error"].(string)
					if errMsg == "" {
						errMsg = "Invalid or expired token."
					}
					writeHTML(w, http.StatusNotFound, renderSimplePage("Enrollment Expired", errMsg, nonce), nonce)
					return
				}
				label, _ := res["label"].(string)
				if label == "" {
					label = "Phone Passkey"
				}
				writeHTML(w, http.StatusOK, renderEnrollPage(tok, label, nonce), nonce)
				return
			}
			writeHTML(w, http.StatusOK, renderSimplePage("Quartz Sudo Broker", "Open an approval link from your wake-up email.", nonce), nonce)

		case http.MethodPost:
			if !checkSameOriginPOST(r) {
				writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "Cross-site POST forbidden"})
				return
			}
			body, err := readJSONBody(r)
			if err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
				return
			}
			parts := splitPath(path)
			if len(parts) == 4 && parts[0] == "api" && parts[1] == "r" {
				reqID, verb := parts[2], parts[3]
				switch verb {
				case "options":
					res, err := IPCCall(ctrlSock, map[string]any{"action": "get_auth_options", "request_id": reqID}, 30*time.Second)
					if err != nil {
						writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
						return
					}
					code := http.StatusNotFound
					if ok, _ := res["ok"].(bool); ok {
						code = http.StatusOK
					}
					writeJSON(w, code, res)
					return
				case "approve":
					res, err := IPCCall(ctrlSock, map[string]any{
						"action":       "submit_assertion",
						"request_id":   reqID,
						"assertion":    body["assertion"],
						"command_hash": body["command_hash"],
					}, 30*time.Second)
					if err != nil {
						writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
						return
					}
					okFlag, _ := res["ok"].(bool)
					authOK, _ := res["auth_ok"].(bool)
					code := http.StatusBadRequest
					if okFlag || authOK {
						code = http.StatusOK
					} else if st, ok := asInt(res["status"]); ok {
						code = st
					}
					writeJSON(w, code, res)
					return
				case "deny":
					pause, _ := body["pause"].(bool)
					res, err := IPCCall(ctrlSock, map[string]any{
						"action":     "deny_request",
						"request_id": reqID,
						"pause":      pause,
					}, 30*time.Second)
					if err != nil {
						writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
						return
					}
					code := http.StatusNotFound
					if ok, _ := res["ok"].(bool); ok {
						code = http.StatusOK
					}
					writeJSON(w, code, res)
					return
				}
			}
			if len(parts) == 4 && parts[0] == "api" && parts[1] == "enroll" {
				tok, verb := parts[2], parts[3]
				switch verb {
				case "options":
					res, err := IPCCall(ctrlSock, map[string]any{"action": "get_enroll_options", "token": tok}, 30*time.Second)
					if err != nil {
						writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
						return
					}
					code := http.StatusNotFound
					if ok, _ := res["ok"].(bool); ok {
						code = http.StatusOK
					}
					writeJSON(w, code, res)
					return
				case "complete":
					res, err := IPCCall(ctrlSock, map[string]any{
						"action":   "complete_enroll",
						"token":    tok,
						"response": body["response"],
					}, 30*time.Second)
					if err != nil {
						writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": fmt.Sprintf("Broker unavailable: %v", err)})
						return
					}
					code := http.StatusBadRequest
					if ok, _ := res["ok"].(bool); ok {
						code = http.StatusOK
					}
					writeJSON(w, code, res)
					return
				}
			}
			writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "Unknown endpoint"})

		default:
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "Method not allowed"})
		}
	})
}

func notifyWorker(ctx context.Context, ctrlSock, notifyFile string) {
	for ctx.Err() == nil {
		res, err := ipcCallContext(ctx, ctrlSock, map[string]any{"action": "wait_notify", "timeout_s": 20.0}, 25*time.Second)
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			log.Printf("Notify worker error: %v", err)
			select {
			case <-ctx.Done():
				return
			case <-time.After(2 * time.Second):
			}
			continue
		}
		ev, ok := res["event"].(map[string]any)
		if !ok || ev == nil {
			continue
		}
		notifyCfg := map[string]any{"type": "none"}
		if notifyFile != "" {
			if raw, err := os.ReadFile(notifyFile); err == nil {
				var parsed map[string]any
				if err := json.Unmarshal(raw, &parsed); err == nil && parsed != nil {
					notifyCfg = parsed
				}
			}
		}
		if err := SendWakeup(notifyCfg, ev); err != nil {
			log.Printf("Notify worker send error: %v", err)
		}
	}
}

// WebOptions configures ServeWeb.
type WebOptions struct {
	CtrlSock    string
	WebSock     string
	TCPBind     string
	NotifyFile  string
	IdleTimeout time.Duration
	SkipNotify  bool
}

// ServeWeb runs the approval web server (with systemd socket activation support
// and optional idle auto-exit).
func ServeWeb(ctx context.Context, opts WebOptions) error {
	if opts.CtrlSock == "" {
		opts.CtrlSock = DefaultCtrlSock
	}
	if opts.WebSock == "" {
		opts.WebSock = DefaultWebSock
	}
	if opts.NotifyFile == "" {
		opts.NotifyFile = DefaultNotifyFile
	}

	var ln net.Listener
	var listenDesc string
	var err error

	sdListeners, activated, err := SystemdListeners()
	if err != nil {
		return err
	}
	if activated {
		ln = sdListeners["web"]
		if ln == nil {
			for _, candidate := range sdListeners {
				ln = candidate
				break
			}
		}
		for _, candidate := range sdListeners {
			if candidate != ln {
				_ = candidate.Close()
			}
		}
		if ln == nil {
			return errors.New("systemd activation provided no listener for quartz-sudo-web")
		}
		listenDesc = "systemd:" + ln.Addr().String()
	} else if opts.TCPBind != "" {
		ln, err = net.Listen("tcp", opts.TCPBind)
		if err != nil {
			return err
		}
		listenDesc = "http://" + ln.Addr().String()
	} else {
		if err := os.MkdirAll(filepath.Dir(opts.WebSock), 0o755); err != nil {
			return err
		}
		_ = os.Remove(opts.WebSock)
		old := syscall.Umask(0o077)
		ln, err = net.Listen("unix", opts.WebSock)
		syscall.Umask(old)
		if err != nil {
			return err
		}
		if err := os.Chmod(opts.WebSock, 0o600); err != nil {
			_ = ln.Close()
			return err
		}
		listenDesc = "unix:" + opts.WebSock
	}
	defer ln.Close()

	var lastActivity atomic.Int64
	lastActivity.Store(time.Now().UnixNano())
	var activeReqs atomic.Int64

	baseHandler := NewWebHandler(opts.CtrlSock)
	wrapped := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		lastActivity.Store(time.Now().UnixNano())
		activeReqs.Add(1)
		defer func() {
			lastActivity.Store(time.Now().UnixNano())
			activeReqs.Add(-1)
		}()
		baseHandler.ServeHTTP(w, r)
	})

	srv := &http.Server{
		Handler:           wrapped,
		ReadHeaderTimeout: 15 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
	}

	srvCtx, cancel := context.WithCancel(ctx)
	var notifyWG sync.WaitGroup
	defer func() {
		cancel()
		notifyWG.Wait()
	}()

	if !opts.SkipNotify {
		notifyWG.Add(1)
		go func() {
			defer notifyWG.Done()
			notifyWorker(srvCtx, opts.CtrlSock, opts.NotifyFile)
		}()
	}

	errCh := make(chan error, 1)
	go func() {
		log.Printf("quartz-sudo-web listening on %s (ctrl=%s, idle_timeout=%s)", listenDesc, opts.CtrlSock, opts.IdleTimeout)
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
			return
		}
		errCh <- nil
	}()

	if opts.IdleTimeout > 0 {
		poll := opts.IdleTimeout / 4
		if poll > time.Second {
			poll = time.Second
		}
		if poll < 20*time.Millisecond {
			poll = 20 * time.Millisecond
		}
		ticker := time.NewTicker(poll)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				cancel()
				shCtx, shCancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer shCancel()
				_ = srv.Shutdown(shCtx)
				return <-errCh
			case err := <-errCh:
				cancel()
				return err
			case <-ticker.C:
				if activeReqs.Load() == 0 {
					idle := time.Since(time.Unix(0, lastActivity.Load()))
					if idle >= opts.IdleTimeout {
						// Check broker for any pending requests before exiting.
						if res, err := IPCCall(opts.CtrlSock, map[string]any{"action": "list_pending"}, 2*time.Second); err == nil {
							if reqs, ok := res["requests"].([]any); ok && len(reqs) > 0 {
								lastActivity.Store(time.Now().UnixNano())
								continue
							}
						}
						log.Printf("quartz-sudo-web idle for %s; exiting cleanly", idle.Truncate(time.Millisecond))
						cancel()
						shCtx, shCancel := context.WithTimeout(context.Background(), 5*time.Second)
						defer shCancel()
						_ = srv.Shutdown(shCtx)
						return <-errCh
					}
				}
			}
		}
	}

	select {
	case <-ctx.Done():
		cancel()
		shCtx, shCancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer shCancel()
		_ = srv.Shutdown(shCtx)
		return <-errCh
	case err := <-errCh:
		cancel()
		return err
	}
}
