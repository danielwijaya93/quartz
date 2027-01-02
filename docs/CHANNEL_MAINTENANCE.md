# Quartz Email Channel — Maintenance & Troubleshooting Guide

Operational reference for running **Quartz JMAP Email Channel** backed by a private **Stalwart (`v1.3+`)** server over **Tailscale**, paired with **Thunderbird (Android / Desktop)**.

For initial installation, see [STALWART_SETUP.md](STALWART_SETUP.md). For system architecture, see [quartz-architecture.html](quartz-architecture.html).

---

## 1. Quick Reference Commands

### Check Health (All Components)

```bash
# 1. Stalwart mail server
sudo systemctl status stalwart --no-pager -n 15

# 2. Quartz email channel daemon (user service — no sudo)
systemctl --user status quartz-channel-email.service --no-pager -n 15

# 3. Listening ports (expect: 993 IMAPS, 465 SMTPS, 127.0.0.1:8080 HTTP, 8444 HTTPS; NO port 25)
ss -tlnp | grep -E ':(25|443|465|993|995|4190|8080|8444)\b'

# 4. Tailscale Serve routes (expect /jmap and /.well-known/jmap)
tailscale serve status

# 5. Recorded Quartz email threads
quartz channel status
```

### Live Logs

```bash
# Quartz email gateway logs (live stream)
journalctl --user -u quartz-channel-email.service -f

# Stalwart systemd logs
sudo journalctl -u stalwart -n 40 --no-pager

# Stalwart application logs (works in both bash and fish — avoids non-root glob expansion)
sudo sh -c 'tail -n 30 /var/log/stalwart/stalwart.log*'
sudo sh -c 'grep -i "auth" /var/log/stalwart/stalwart.log* | tail -n 20'
```

### Restart Services

```bash
# Restart Stalwart (requires sudo)
sudo systemctl restart stalwart

# Restart Quartz email gateway (no sudo)
systemctl --user restart quartz-channel-email.service
```

### End-to-End Smoke Test

```bash
# 1. Verify JMAP discovery redirect (expect HTTP 307 -> /jmap/session)
curl -sSI https://<host>.<tailnet>.ts.net/.well-known/jmap | head -n 10

# 2. Verify IMAPS (993) and SMTPS (465) Let's Encrypt TLS certs (expect Verify return code: 0 (ok))
echo | openssl s_client -connect <host>.<tailnet>.ts.net:993 -servername <host>.<tailnet>.ts.net 2>/dev/null | grep -E 'subject=|issuer=|Verify return code'
echo | openssl s_client -connect <host>.<tailnet>.ts.net:465 -servername <host>.<tailnet>.ts.net 2>/dev/null | grep -E 'subject=|issuer=|Verify return code'

# 3. Send a live Stage 3 proactive test email to Thunderbird
# Secure-proxy installs talk to the local proxy and need no password file:
quartz channel send \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --to user@example.internal \
  --subject "Quartz health check" \
  --body "Smoke test from quartz@example.internal"
# Legacy direct-JMAP installs: replace the transport lines with
# --transport jmap --jmap-url https://<host>.<tailnet>.ts.net --password-file ~/.quartz/channels/jmap.password
```

---

## 2. Routine Maintenance

### A. TLS Certificate Renewal (Every ~90 Days)

`tailscale cert` issues Let's Encrypt certificates valid for 90 days. Stalwart uses `/etc/stalwart/certs/<host>.crt` and `.key` for **IMAPS (`993`)** and **SMTPS (`465`)** (Tailscale Serve automatically renews HTTPS on port `443`).

Add a monthly root cron job (`sudo crontab -e`) to renew certs cleanly inside Stalwart's systemd sandbox (`ProtectSystem=strict`, `ReadWritePaths=/etc/stalwart`):

```cron
17 4 1 * * TS_HOST="<host>.<tailnet>.ts.net" && tailscale cert --cert-file "/etc/stalwart/certs/${TS_HOST}.crt" --key-file "/etc/stalwart/certs/${TS_HOST}.key" "$TS_HOST" && chown -R stalwart:stalwart /etc/stalwart/certs && chmod 600 "/etc/stalwart/certs/${TS_HOST}.key" && systemctl restart stalwart
```

Check certificate expiry anytime:

```bash
echo | openssl s_client -connect <host>.<tailnet>.ts.net:993 -servername <host>.<tailnet>.ts.net 2>/dev/null | openssl x509 -noout -dates
```

### B. Opening the Stalwart Admin WebUI Later

Stalwart `1.3+` binds its Admin WebUI OAuth client strictly to `https://<host>.<tailnet>.ts.net/admin/` (port `443`). If another local app owns `/` on `tailscale serve`:

```bash
# 1. Temporarily point / to Stalwart
sudo tailscale serve --bg http://127.0.0.1:8080

# 2. Open https://<host>.<tailnet>.ts.net/admin/ in your browser and make changes

# 3. Restore your original / app (e.g. :8501) while keeping /jmap routes intact
sudo tailscale serve --bg http://localhost:8501
```

### C. Adding Remote Machine Accounts & Rotating Passwords

To add a new remote machine mailbox later without touching existing accounts or opening the WebUI, run on the Stalwart host:

```bash
quartz channel add-account macmini@example.internal
sudo ~/.quartz/channels/add-account-macmini.sh   # omit sudo for Docker setups
```

Legacy installs append the new credentials and a ready-to-run `quartz channel setup --mode remote-node ...` command to `~/.quartz/channels/stalwart-credentials.txt` (`0600`). On secure-proxy installs the credentials summary lives root-only at `/etc/stalwart-admin/stalwart-credentials.txt` — read it with `sudo cat` in your own terminal, never through chat. Pass `--reset-password` to rotate an existing account's password via the same flow, or use the Admin WebUI:

**Secure-proxy installs — rotate with the repair script, not by hand:**

```bash
quartz channel setup --repair-admin-rotate --yes \
  --domain example.internal --user-email user@example.internal \
  --inbox quartz@example.internal --extra-inbox agy@example.internal --acp-direct \
  --hostname <host>.<tailnet>.ts.net
sudo ~/.quartz/channels/apply-admin-repair-rotate.sh
```

That script generates new passwords root-side, applies them via Stalwart recovery mode, installs them into the existing `/etc` credential files, and restarts the proxies/webmail. Do not echo passwords into `/etc` files as your normal user.

Legacy/manual rotation:

1. Open Stalwart Admin WebUI → **Accounts** → select the account (`quartz@example.internal`, `macmini@example.internal`, or `user@example.internal`) → update password → **Save**.
2. Update the local `0600` password file on the matching Quartz machine (use **single quotes** in both bash and fish so `$` / `!` are never expanded):
   ```bash
   printf '%s\n' 'NEW_PASSWORD' > ~/.quartz/channels/jmap.password && chmod 600 ~/.quartz/channels/jmap.password
   ```
3. Restart the Quartz daemon: `systemctl --user restart quartz-channel-email.service` (or `launchctl` on macOS).
4. For `user@example.internal`, update the incoming IMAP and outgoing SMTP password in Thunderbird.

### D. Live Config Changes (No Restart Needed)

When `quartz-channel-email.service` is started **without** `--provider`, `--model`, or `--effort` CLI flags:
- **Default provider / model / effort (`~/.quartz/config.json`)**: read fresh on every new email thread. You can ask Quartz in plain English via email to change defaults.
- **MCP servers (`~/.quartz/mcp.json`)**: `SharedHostMCPPool` watches `(st_ino, st_mtime_ns, st_size)` and automatically hot-reloads on the next tool call while draining any in-flight calls safely.
- **Background wakes (cron fires, background/detached bash completions)**: Python persists cron jobs per session (`~/.quartz/cron/<session>.json`, reload/re-armed on session load; overdue jobs fire on load) and maintains a wake file per session (`~/.quartz/wakes/<session>.json` with `pending`/`next_due`; override dirs with `QUARTZ_CRON_DIR`/`QUARTZ_WAKE_DIR`). The ACP server pushes an immediate `quartz_bg_wake` when the helper process is alive, and the Go gateway also scans wake files every 10s as a safety net (missed push, helper idle-killed, gateway restart), starting a normal turn on the mapped email thread whose reply is emailed as usual. Empty/stale wakes short-circuit in Python (`NO_REPLY`, no model call, no email) and duplicate wakes coalesce per thread. Limits: tracked (non-detached) `spawn()` jobs live in the helper process — use `detach=True` for work that must survive its death; a detached job finishing while everything is down surfaces on the next load of that session.
- **Secrets & OAuth (`~/.quartz/auth.json`, `~/.quartz/mcp-auth.json`)**: never send raw API keys over email — update via local TUI or SSH.

### E. Backups & Storage Hygiene

- **Stalwart data**: `/var/lib/stalwart/` (RocksDB) and `/etc/stalwart/` (bootstrap config + certs). Export cleanly with:
  ```bash
  sudo systemctl stop stalwart
  sudo /usr/local/bin/stalwart --config=/etc/stalwart/config.json --export /tmp/stalwart-backup
  sudo systemctl start stalwart
  ```
- **Quartz state**: `~/.quartz/sessions/*.jsonl` (lossless transcripts), `~/.quartz/quartz.db` (SQLite FTS5 index), and `~/.quartz/channels/state.db` (`thread_id ↔ session_id` bindings).
- **RocksDB RAM usage on a laptop**: Keep `Block cache size` at `64–128 MB` and `Write buffer size` at `32–64 MB` in Stalwart Storage settings so RocksDB doesn't claim gigabytes of RAM over time.

### F. Moving Stalwart to an Always-On Host Later

Because Quartz talks to Stalwart purely over HTTPS JMAP:
1. Install Stalwart on the new host (`macmini` or `debian`) and import your backup (or recreate the explicit accounts).
2. Re-run `quartz channel systemd --transport jmap --jmap-url https://<new-host>.<tailnet>.ts.net ... --install` on each Quartz machine and restart.
3. Update the IMAP/SMTP server hostname in Thunderbird Android.

---

## 3. Troubleshooting Playbook

### 1. WebUI shows *"The application is not registered with this server"*
- **Symptom:** Visiting `http://127.0.0.1:8080/admin` or `https://<host>:8444/admin` redirects to `/login` and displays *"The application is not registered with this server"*.
- **Cause:** Stalwart `1.3+` strictly matches OAuth `client_id` against `https://<server.hostname>/admin/oauth-client.json` (HTTPS port `443`, no port suffix).
- **Fix:** Access the admin UI via `https://<host>.<tailnet>.ts.net/admin/` (see **Section 2B** if another app occupies `/` on `tailscale serve`). On secure installs the apply script installs that `/admin` route and saves the bootstrap admin credential to `/etc/stalwart-admin/bootstrap-admin.json` (read it with `sudo cat` in your own terminal).

### 2. `Invalid server hostname` during Stalwart setup
- **Cause:** Stalwart requires a valid FQDN with at least one dot (bare names like `quartz` are rejected).
- **Fix:** Use your Tailscale MagicDNS FQDN (e.g. `laptop.tail999.ts.net`, no trailing dot), and turn **Automatically Obtain TLS Certificate** OFF (use `tailscale cert` instead).

### 3. `401 Unauthorized` on JMAP or `AUTHENTICATIONFAILED` on IMAP
- **Causes & Fixes:**
  1. **No password set on account:** Stalwart `1.3+` creates accounts without a password until you open the account page and save a password.
  2. **Password mismatch:** On secure-proxy installs the credential lives only in `/etc/quartz-channels/quartz.password` (owned by `quartzsvc`, read by the proxy service) — rotate it with the repair script in **Section 2C**, never by echoing a password into `/etc` as your normal user. On legacy installs the file is `~/.quartz/channels/jmap.password` and must contain the exact password set for `quartz@example.internal` in Stalwart; rewrite it with **single quotes** so fish/bash doesn't expand `$` or `!`.
  3. **Wrong username:** Stalwart uses full email usernames (`quartz@example.internal`, `user@example.internal`).

### 4. `tailscale serve` already uses port `443`
- **Symptom:** Stalwart fails to bind `[::]:443`, or JMAP `apiUrl` points to `https://<host>/jmap/` which hits another app on `:443`.
- **Fix:**
  1. In Stalwart **Network → Listeners**, bind `http` to `127.0.0.1:8080` and `https` to `[::]:8444` (delete `[::]:8080` and `[::]:443` — note that adding an address in Stalwart's UI **appends** rather than replaces!).
  2. Mount only the JMAP paths on `tailscale serve` (leaving `/`, `/report`, `/monitor` untouched):
     ```bash
     sudo tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap
     sudo tailscale serve --bg --set-path /.well-known/jmap http://127.0.0.1:8080/.well-known/jmap
     ```

### 5. Thunderbird Android connects, but replies arrive slowly (no instant push)
- **Cause:** Android Doze kills background IMAP IDLE sockets, or Tailscale disconnected in the background.
- **Fix:**
  1. Android **Settings → Apps → Thunderbird → Battery → Unrestricted**.
  2. Android **Settings → Apps → Tailscale → Battery → Unrestricted** (and enable **Always-on VPN** if desired).
  3. In Thunderbird: **Account Settings → Fetching mail → Push folders = Only 1st Class folders (Inbox)**.

### 6. Thunderbird says *"Cannot verify certificate"*
- **Cause:** Expired `tailscale cert` (>90 days) or Stalwart failed to read `/etc/stalwart/certs/` due to ownership/permissions.
- **Fix:** Renew cert, ensure `chown -R stalwart:stalwart /etc/stalwart/certs && chmod 600 /etc/stalwart/certs/*.key`, restart Stalwart, and confirm `Verify return code: 0 (ok)` with `openssl s_client` (Section 1).

### 7. Fish shell: `No matches for wildcard '/var/log/stalwart/stalwart.log*'`
- **Cause:** Fish expands `*` as your non-root user before invoking `sudo`, and `/var/log/stalwart/` is `0700 stalwart:stalwart`.
- **Fix:** Always quote the command inside `sudo sh -c '...'`:
  ```bash
  sudo sh -c 'tail -n 30 /var/log/stalwart/stalwart.log*'
  ```

### 8. Stuck / runaway agent turn on an email thread
- **Fix:** Reply to that email thread with **`/stop`** (or `stop` / `abort`). `InboundGuard` intercepts it immediately before the LLM loop and triggers `AbortSignal`.

### 9. *"Session is currently active in a terminal"* (`SessionLockedError`)
- **Cause:** The same Quartz session ID is open in a local TUI terminal while an email reply tries to resume it.
- **Fix:** Close the TUI session (`/exit`) and reply to the email thread to retry.

### 10. MCP changes didn't take effect after editing `~/.quartz/mcp.json`
- **Cause:** Invalid/truncated JSON in `mcp.json`. `SharedHostMCPPool` intentionally preserves the last healthy `MCPManager` rather than crashing active sessions on malformed JSON.
- **Fix:** Check `journalctl --user -u quartz-channel-email.service -n 30` for the JSON warning, validate with `python3 -m json.tool ~/.quartz/mcp.json`, and fix the syntax. The next tool call reloads automatically.

### 11. Quartz stopped responding after migrating from AgentMail to JMAP
- **Check:** Verify `quartz channel status` and `journalctl --user -u quartz-channel-email.service -n 30`.
- **Note:** First-run initialization in `state.db` is scoped per inbox (`email:quartz@example.internal`), so pre-existing unread emails in Stalwart are safely seeded as `skipped_history` rather than executed. Only new emails arriving after startup trigger turns (unless `--process-backlog` is explicitly passed).
