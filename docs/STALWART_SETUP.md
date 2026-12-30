# Private Stalwart Mail Server Setup (JMAP over Tailscale)

This runbook sets up a **private-only** [Stalwart Mail Server](https://stalw.art/) so Quartz Go v2.1.0 instances and Thunderbird communicate over Tailscale using JMAP (RFC 8620 / 8621), IMAP IDLE, and SMTP submission — with **port 25 disabled** (no public MX exposure).

For day-2 operations and troubleshooting, run `quartz docs CHANNEL_MAINTENANCE` (or see [CHANNEL_MAINTENANCE.md](CHANNEL_MAINTENANCE.md)). For the privilege-separation model, run `quartz docs SECURITY_MODEL` (or see [SECURITY_MODEL.md](SECURITY_MODEL.md)).

---

## Target Topology

Only **3 explicit accounts** exist (no catch-all):

| Account | Role | Connects via |
| :--- | :--- | :--- |
| `user@example.internal` | Your personal inbox | Thunderbird (Android / Desktop) or optional [Quartz Mail](https://github.com/danielwijaya93/quartz-mail) over Tailscale |
| `quartz@example.internal` | Linux laptop Quartz daemon | `quartz channel mailbox-proxy` over `/run/quartz-mail-quartz/quartz.sock` (or loopback `http://127.0.0.1:8080`) |
| `macmini@example.internal` | Mac Mini Quartz daemon | `https://<laptop>.<tailnet>.ts.net` over Tailscale |

Replace `<laptop>.<tailnet>.ts.net` with your host's Tailscale MagicDNS FQDN (`tailscale status`).

---

## 1. Install Stalwart on the Primary Host

Use Stalwart's official installer, which downloads the single Rust binary, creates the `stalwart` user, and registers `stalwart.service`:

```bash
curl --proto '=https' --tlsv1.2 -sSf https://get.stalw.art/install.sh -o /tmp/stalwart-install.sh
sudo sh /tmp/stalwart-install.sh
```

Save the generated temporary admin password printed at the end, then verify the service:

```bash
sudo systemctl status stalwart
sudo journalctl -u stalwart -n 30 --no-pager
```

### Keep It Private-Only

Configure listeners so Stalwart is **never** exposed to public SMTP:

1. **Disable SMTP inbound port 25** (no public mail reception / open relay risk).
2. Bind listeners to `127.0.0.1` and/or your Tailscale interface IP (`tailscale ip -4`):
   - **HTTP (local JMAP/Admin):** `127.0.0.1:8080`
   - **HTTPS (JMAP fallback if port 443 is owned by Tailscale Serve):** `[::]:8444`
   - **IMAP:** `993` (implicit TLS, supports IMAP IDLE push)
   - **SMTP Submission:** `465` (implicit TLS) or `587` (STARTTLS)
3. Mount only the JMAP paths on `tailscale serve` (if another app uses `/`):
   ```bash
   sudo tailscale serve --bg --set-path /jmap http://127.0.0.1:8080/jmap
   sudo tailscale serve --bg --set-path /.well-known/jmap http://127.0.0.1:8080/.well-known/jmap
   ```
4. If using a firewall (`ufw`), only allow `443`, `993`, and `465`/`587` on `tailscale0`:
   ```bash
   sudo ufw allow in on tailscale0 to any port 443 proto tcp
   sudo ufw allow in on tailscale0 to any port 993 proto tcp
   sudo ufw allow in on tailscale0 to any port 465 proto tcp
   sudo ufw allow in on tailscale0 to any port 587 proto tcp
   ```

---

## 2. TLS with `tailscale cert`

`tailscale cert` issues a Let's Encrypt certificate for your `.ts.net` hostname so Thunderbird and Go's standard `crypto/tls` client trust it with **zero** self-signed warnings.

```bash
TS_HOST="$(tailscale status --json | jq -r '.Self.DNSName | rtrimstr(".")')"
echo "$TS_HOST"

sudo mkdir -p /etc/stalwart/certs
sudo tailscale cert \
  --cert-file "/etc/stalwart/certs/${TS_HOST}.crt" \
  --key-file  "/etc/stalwart/certs/${TS_HOST}.key" \
  "$TS_HOST"

sudo chown -R stalwart:stalwart /etc/stalwart/certs
sudo chmod 600 "/etc/stalwart/certs/${TS_HOST}.key"
```

In Stalwart Admin UI (**Settings → Security → Certificates**), register the certificate and private key paths above as the default certificate for `${TS_HOST}` and reload settings.

### Renewal

Tailscale certs expire every ~90 days. Add a monthly root cron job (`sudo crontab -e`):

```cron
17 4 1 * * TS_HOST="<laptop>.<tailnet>.ts.net" && tailscale cert --cert-file "/etc/stalwart/certs/${TS_HOST}.crt" --key-file "/etc/stalwart/certs/${TS_HOST}.key" "$TS_HOST" && chown -R stalwart:stalwart /etc/stalwart/certs && chmod 600 "/etc/stalwart/certs/${TS_HOST}.key" && systemctl restart stalwart
```

---

## 3. Create Domain `example.internal` and Accounts

Install `stalwart-cli` (or use the Web Admin UI at `https://<host>.<tailnet>.ts.net/admin/`):

```bash
cd "$(mktemp -d)"
curl --proto '=https' --tlsv1.2 -fsSLO https://github.com/stalwartlabs/cli/releases/latest/download/stalwart-cli-x86_64-unknown-linux-gnu.tar.xz
curl --proto '=https' --tlsv1.2 -fsSLO https://github.com/stalwartlabs/cli/releases/latest/download/stalwart-cli-x86_64-unknown-linux-gnu.tar.xz.sha256
sha256sum -c stalwart-cli-x86_64-unknown-linux-gnu.tar.xz.sha256
tar -xf stalwart-cli-x86_64-unknown-linux-gnu.tar.xz
mkdir -p ~/.local/bin
install -m 0755 stalwart-cli-x86_64-unknown-linux-gnu/stalwart-cli ~/.local/bin/stalwart-cli
```

On macOS, verify with `shasum -a 256 -c <file>.sha256`.

Create the domain and explicit accounts with strong unique passwords:

```bash
export STALWART_URL="http://127.0.0.1:8080"

stalwart-cli create domain \
  --field name=example.internal \
  --field enable=true \
  --field description="Private Quartz mail domain" \
  --field 'certificateManagement={"@type":"Manual"}' \
  --field 'dkimManagement={"@type":"Manual"}' \
  --field 'dnsManagement={"@type":"Manual"}'

stalwart-cli query Domain
DOMAIN_ID="<DOMAIN-ID-FROM-ABOVE>"

stalwart-cli create Account/User \
  --field name=user \
  --field domainId="$DOMAIN_ID" \
  --field description="User personal inbox" \
  --field 'credentials={"0":{"@type":"Password","secret":"<STRONG_USER_PASSWORD>"}}'

stalwart-cli create Account/User \
  --field name=quartz \
  --field domainId="$DOMAIN_ID" \
  --field description="Linux laptop Quartz daemon" \
  --field 'credentials={"0":{"@type":"Password","secret":"<STRONG_QUARTZ_PASSWORD>"}}'

stalwart-cli create Account/User \
  --field name=macmini \
  --field domainId="$DOMAIN_ID" \
  --field description="Mac Mini Quartz daemon" \
  --field 'credentials={"0":{"@type":"Password","secret":"<STRONG_MACMINI_PASSWORD>"}}'

stalwart-cli create Action/ReloadSettings
```

Do **not** configure a catch-all address.

---

## 4. Configure `quartz channel` Services

### Recommended: Secure Mailbox Proxy (Linux / systemd)

Run a dedicated `quartz channel mailbox-proxy` service account per agent mailbox so the worker process never holds mailbox passwords:

```bash
# 1. Create service account and root-managed password file
sudo useradd --system --no-create-home --shell /usr/sbin/nologin quartzsvc
sudo install -d -o quartzsvc -g quartzsvc -m 0700 /etc/quartz-channels
sudo sh -c 'printf "%s\n" "<STRONG_QUARTZ_PASSWORD>" > /etc/quartz-channels/quartz.password'
sudo chown quartzsvc:quartzsvc /etc/quartz-channels/quartz.password
sudo chmod 0600 /etc/quartz-channels/quartz.password

# 2. Generate proxy and worker unit files
quartz channel systemd \
  --kind channel-proxy \
  --binary /usr/local/bin/quartz \
  --name quartz \
  --user quartzsvc \
  --group quartzsvc \
  --inbox quartz@example.internal \
  --jmap-url https://<laptop>.<tailnet>.ts.net \
  --password-file /etc/quartz-channels/quartz.password

quartz channel systemd \
  --kind channel-email \
  --binary /usr/local/bin/quartz \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --allow user@example.internal
```

Or run the proxy directly in a unit with explicit `--allowed-uid`:

```bash
/usr/local/bin/quartz channel mailbox-proxy \
  --socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal \
  --jmap-url https://<laptop>.<tailnet>.ts.net \
  --password-file /etc/quartz-channels/quartz.password \
  --allowed-uid "$(id -u <worker-user>)"
```

Verify both the proxy socket and `state.db`:

```bash
quartz channel doctor \
  --transport mailbox-proxy \
  --proxy-socket /run/quartz-mail-quartz/quartz.sock \
  --inbox quartz@example.internal
```

### Direct-JMAP Mode (Docker / Fastmail / Termux)

If you cannot run a separate proxy service account, store the password in `~/.quartz/channels/jmap.password` (`0600`) and run `quartz channel email` directly:

```bash
mkdir -p ~/.quartz/channels
printf '%s\n' '<STRONG_QUARTZ_PASSWORD>' > ~/.quartz/channels/jmap.password
chmod 600 ~/.quartz/channels/jmap.password

quartz channel email \
  --transport jmap \
  --inbox quartz@example.internal \
  --jmap-url http://127.0.0.1:8080 \
  --password-file ~/.quartz/channels/jmap.password \
  --allow user@example.internal
```

### macOS Secondary Node (`com.quartz.channel.macmini`)

On a Mac Mini, save `~/Library/LaunchAgents/com.quartz.channel.macmini.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.quartz.channel.macmini</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/local/bin/quartz</string>
    <string>channel</string>
    <string>email</string>
    <string>--transport</string>
    <string>mailbox-proxy</string>
    <string>--proxy-socket</string>
    <string>/var/run/quartz-mail-macmini/macmini.sock</string>
    <string>--inbox</string>
    <string>macmini@example.internal</string>
    <string>--allow</string>
    <string>user@example.internal</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/<user></string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/Users/<user>/.quartz/channels/macmini.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/<user>/.quartz/channels/macmini.err.log</string>
</dict>
</plist>
```

Load or restart it:

```bash
launchctl load -w ~/Library/LaunchAgents/com.quartz.channel.macmini.plist
# Restart later:
launchctl kickstart -k "gui/$(id -u)/com.quartz.channel.macmini"
```

---

## 5. Configure Thunderbird on Android

Ensure Tailscale is connected on your phone, then add `user@example.internal` manually:

- **Incoming (IMAP):** `<laptop>.<tailnet>.ts.net`, port `993`, `SSL/TLS`, Normal password, username `user@example.internal`
- **Outgoing (SMTP):** `<laptop>.<tailnet>.ts.net`, port `465` (`SSL/TLS`) or `587` (`STARTTLS`), Normal password, username `user@example.internal`

For reliable push notifications:

1. In Thunderbird → **Fetching mail**, enable **Push (IMAP IDLE)** for Inbox.
2. Set Android battery usage to **Unrestricted** for both **Thunderbird** and **Tailscale**.

---

## 6. Operational Notes

- **No CLI model pinning:** Omit `--provider`, `--model`, and `--effort` in service units so changes to `~/.quartz/config.json` and `~/.quartz/mcp.json` apply on the next thread without restarting services.
- **Direct ACP gateway:** Pass `--acp-direct` (with its own inbox and `acp-state.db`) to forward email threads directly to `agy acp`. Probe first with `quartz acp doctor`.
- **Attachments:** Default JMAP attachment limit is 50 MB (inbound and outbound). Override with `--max-attachment-mb <N>`.
- **TLS safety:** Never use `--insecure-tls` in persistent service units; it is strictly for local dev testing.
- **Health check:** Run `quartz channel doctor` after any change, and `quartz channel status` to inspect recorded thread bindings.
