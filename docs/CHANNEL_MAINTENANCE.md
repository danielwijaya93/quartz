# Quartz Email Channel — Maintenance & Troubleshooting Guide

Operational reference for running the **Quartz Go v2.1.0** email channel backed by a private **Stalwart (`v1.3+`)** server over **Tailscale**, paired with **Thunderbird (Android / Desktop)** or **Quartz Mail**.

For initial setup, run `quartz docs STALWART_SETUP` (or see [STALWART_SETUP.md](STALWART_SETUP.md)). For trust boundaries, run `quartz docs SECURITY_MODEL` (or see [SECURITY_MODEL.md](SECURITY_MODEL.md)).

---

## 1. Quick Reference Commands

### Check Health (Linux / systemd)

```bash
# 1. Stalwart mail server
sudo systemctl status stalwart --no-pager -n 15

# 2. Mailbox proxy (system service, if using secure-proxy transport)
sudo systemctl status quartz-proxy-quartz.service --no-pager -n 15

# 3. Quartz email channel daemon (user service — no sudo)
systemctl --user status quartz-channel-email.service --no-pager -n 15

# 4. Listening ports (expect: 993 IMAPS, 465 SMTPS, 127.0.0.1:8080 HTTP, 8444 HTTPS; NO port 25)
ss -tlnp | grep -E ':(25|443|465|993|995|4190|8080|8444)\b'

# 5. Tailscale Serve routes (expect /jmap and /.well-known/jmap)
tailscale serve status

# 6. Recorded Quartz email threads
quartz channel status

# 7. Automated transport & state.db diagnostics
quartz channel doctor \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal
```

For direct-JMAP installs, replace the `quartz channel doctor` flags with:

```bash
quartz channel doctor \
  --transport jmap \
  --jmap-url https://<host>.<tailnet>.ts.net \
  --inbox quartz@example.internal \
  --password-file ~/.quartz/channels/jmap.password
```

### Live Logs

```bash
# Quartz email gateway logs (Linux user service)
journalctl --user -u quartz-channel-email.service -f

# Mailbox proxy logs (Linux system service)
sudo journalctl -u quartz-proxy-quartz.service -f

# Stalwart systemd logs
sudo journalctl -u stalwart -n 40 --no-pager

# Stalwart application logs (works in both bash and fish — avoids non-root glob expansion)
sudo sh -c 'tail -n 30 /var/log/stalwart/stalwart.log*'
sudo sh -c 'grep -i "auth" /var/log/stalwart/stalwart.log* | tail -n 20'
```

### Restart Services

```bash
# Linux
sudo systemctl restart stalwart
sudo systemctl restart quartz-proxy-quartz.service
systemctl --user restart quartz-channel-email.service

# macOS (Mac Mini agent channel)
launchctl kickstart -k "gui/$(id -u)/com.quartz.channel.macmini"

# Mobile sudo broker + web (Linux systemd or macOS launchd; recreates /var/run dirs on macOS)
sudo quartz sudo restart
```

### End-to-End Smoke Test

```bash
# 1. Verify JMAP discovery redirect (expect HTTP 307 -> /jmap/session)
curl -sSI https://<host>.<tailnet>.ts.net/.well-known/jmap | head -n 10

# 2. Verify IMAPS (993) and SMTPS (465) Let's Encrypt TLS certs (expect Verify return code: 0 (ok))
echo | openssl s_client -connect <host>.<tailnet>.ts.net:993 -servername <host>.<tailnet>.ts.net 2>/dev/null | grep -E 'subject=|issuer=|Verify return code'
echo | openssl s_client -connect <host>.<tailnet>.ts.net:465 -servername <host>.<tailnet>.ts.net 2>/dev/null | grep -E 'subject=|issuer=|Verify return code'

# 3. Send a proactive test email via mailbox-proxy
quartz channel send \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --to user@example.internal \
  --subject "Quartz health check" \
  --body "Smoke test from quartz@example.internal"

# Direct-JMAP installs: use --transport jmap --jmap-url https://<host>.<tailnet>.ts.net
# --password-file ~/.quartz/channels/jmap.password instead of --proxy-socket.
```

---

## 2. Routine Maintenance

### A. TLS Certificate Renewal (Every ~90 Days)

`tailscale cert` issues Let's Encrypt certificates valid for 90 days. Stalwart uses `/etc/stalwart/certs/<host>.crt` and `.key` for **IMAPS (`993`)** and **SMTPS (`465`)** (Tailscale Serve automatically renews HTTPS on port `443`).

Add a monthly root cron job (`sudo crontab -e`) to renew certs cleanly:

```cron
17 4 1 * * TS_HOST="<host>.<tailnet>.ts.net" && tailscale cert --cert-file "/etc/stalwart/certs/${TS_HOST}.crt" --key-file "/etc/stalwart/certs/${TS_HOST}.key" "$TS_HOST" && chown -R stalwart:stalwart /etc/stalwart/certs && chmod 600 "/etc/stalwart/certs/${TS_HOST}.key" && systemctl restart stalwart
```

Check certificate expiry anytime:

```bash
echo | openssl s_client -connect <host>.<tailnet>.ts.net:993 -servername <host>.<tailnet>.ts.net 2>/dev/null | openssl x509 -noout -dates
```

### B. Opening the Stalwart Admin WebUI

Stalwart `1.3+` binds its Admin WebUI OAuth client strictly to `https://<host>.<tailnet>.ts.net/admin/` (port `443`). If another local app owns `/` on `tailscale serve`:

```bash
# 1. Temporarily point / to Stalwart
sudo tailscale serve --bg http://127.0.0.1:8080

# 2. Open https://<host>.<tailnet>.ts.net/admin/ in your browser

# 3. Restore your original / app while keeping /jmap routes intact
sudo tailscale serve --bg http://localhost:8501
```

### C. Rotating Passwords

1. Update the account password in Stalwart Admin WebUI (**Accounts** → select account → save new password) or with `stalwart-cli`.
2. Update the credential file used by the matching service:
   - **Mailbox-proxy installs (Linux):** update `/etc/quartz-channels/<slug>.password` (owned by the proxy service account, mode `0600`) as root and restart `quartz-proxy-<slug>.service`.
   - **Direct-JMAP installs:** update `~/.quartz/channels/jmap.password` (mode `0600`) using **single quotes** so `$` / `!` are not expanded:
     ```bash
     printf '%s\n' 'NEW_PASSWORD' > ~/.quartz/channels/jmap.password && chmod 600 ~/.quartz/channels/jmap.password
     ```
     Then restart the worker (`systemctl --user restart quartz-channel-email.service` or `launchctl kickstart -k "gui/$(id -u)/com.quartz.channel.macmini"`).
3. For `user@example.internal`, update the incoming IMAP and outgoing SMTP password in Thunderbird (or `/etc/quartz-mail/webmail.password` if using Quartz Mail).

### D. Live Config Changes (No Restart Needed)

When `quartz channel email` is started **without** `--provider`, `--model`, or `--effort` CLI flags:

- **Default provider / model / effort (`~/.quartz/config.json`)**: read fresh on every new email thread.
- **MCP servers (`~/.quartz/mcp.json`)**: reloaded dynamically when changed; manage from the terminal with `quartz mcp <list|show|add|remove|enable|disable|logout>`.
- **Secrets & OAuth (`~/.quartz/auth.json`, `~/.quartz/mcp_auth.json`)**: never send raw API keys over email — update via local terminal or SSH over Tailscale.

### E. Regenerating systemd Units

Use `quartz channel systemd` to render fresh unit templates pointing at your Go `quartz` binary:

```bash
# Worker unit (user service)
quartz channel systemd \
  --kind channel-email \
  --binary /usr/local/bin/quartz \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --allow user@example.internal

# Mailbox proxy unit (system service, optionally with --socket)
quartz channel systemd \
  --kind channel-proxy \
  --binary /usr/local/bin/quartz \
  --name quartz \
  --user quartzsvc \
  --group quartzsvc \
  --inbox quartz@example.internal \
  --jmap-url https://<host>.<tailnet>.ts.net \
  --password-file /etc/quartz-channels/quartz.password
```

### F. Backups & Storage Hygiene

- **Stalwart data**: `/var/lib/stalwart/` (RocksDB) and `/etc/stalwart/` (bootstrap config + certs). Export cleanly with:
  ```bash
  sudo systemctl stop stalwart
  sudo /usr/local/bin/stalwart --config=/etc/stalwart/config.json --export /tmp/stalwart-backup
  sudo systemctl start stalwart
  ```
- **Quartz state**: `~/.quartz/sessions/*.jsonl` (lossless transcripts), `~/.quartz/channels/state.db` (`thread_id <-> session_id` bindings), and `~/.quartz/channels/acp-state.db` (when running `--acp-direct`).
- **RocksDB RAM usage**: keep `Block cache size` at `64–128 MB` and `Write buffer size` at `32–64 MB` in Stalwart Storage settings so RocksDB stays bounded.

---

## 3. Troubleshooting Playbook

### 1. WebUI shows *"The application is not registered with this server"*
- **Cause:** Stalwart `1.3+` matches OAuth `client_id` against `https://<server.hostname>/admin/oauth-client.json` (HTTPS port `443`, no port suffix).
- **Fix:** Access the admin UI via `https://<host>.<tailnet>.ts.net/admin/` (see **Section 2B** if another app owns `/`).

### 2. `401 Unauthorized` on JMAP or `AUTHENTICATIONFAILED` on IMAP
- **Causes & Fixes:**
  1. **No password set on account:** open the account in Stalwart and save a password.
  2. **Password mismatch:** verify `/etc/quartz-channels/<slug>.password` (mailbox-proxy) or `~/.quartz/channels/jmap.password` (direct-JMAP). Use single quotes when writing the file so shell characters are not expanded.
  3. **Wrong username:** Stalwart uses full email usernames (`quartz@example.internal`, `user@example.internal`).

### 3. `tailscale serve` already uses port `443`
- **Fix:**
  1. Bind Stalwart `http` to `127.0.0.1:8080` and `https` to `[::]:8444`.
  2. Mount only the JMAP paths on `tailscale serve`:
     ```bash
     sudo tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap
     sudo tailscale serve --bg --set-path /.well-known/jmap http://127.0.0.1:8080/.well-known/jmap
     ```

### 4. Thunderbird Android connects, but replies arrive slowly
- Set Thunderbird and Tailscale battery usage to **Unrestricted** on Android.
- In Thunderbird: **Account Settings → Fetching mail → Push folders = Only 1st Class folders (Inbox)**.

### 5. Thunderbird says *"Cannot verify certificate"*
- Check expiry with `openssl s_client` (Section 2A), renew via `tailscale cert`, ensure `chown -R stalwart:stalwart /etc/stalwart/certs && chmod 600 /etc/stalwart/certs/*.key`, and restart Stalwart.

### 6. Fish shell: `No matches for wildcard '/var/log/stalwart/stalwart.log*'`
- Always quote the glob inside `sudo sh -c '...'`:
  ```bash
  sudo sh -c 'tail -n 30 /var/log/stalwart/stalwart.log*'
  ```

### 7. Stuck / runaway turn on an email thread
- Reply to that email thread with **`/stop`** (or `stop` / `abort`). `InboundGuard` intercepts it immediately and cancels the active turn.

### 8. Session lock conflict (*session is currently active in a terminal*)
- Close the local TUI session (`/exit`) and reply to the email thread to retry.

### 9. Mailbox proxy socket permission or peer-UID errors
- Verify `quartz-proxy-<slug>.service` is running and that `--allowed-uid` includes the worker's numeric UID (`id -u`).
- Inspect logs with `sudo journalctl -u quartz-proxy-<slug>.service -n 30` and re-run `quartz channel doctor`.

### 10. MCP changes didn't take effect after editing `~/.quartz/mcp.json`
- Verify the config with `quartz mcp list` or `quartz mcp show <name>`, and check `journalctl --user -u quartz-channel-email.service -n 30` for JSON parse warnings. Invalid JSON is ignored to keep active sessions running.

### 11. Upgrading Quartz binaries in place
- Use `scripts/install-go.sh` to atomically replace the binary, then restart the channel services (and `sudo quartz sudo restart` if mobile sudo is installed).
