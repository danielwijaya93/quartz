# Private Stalwart Mail Server Setup (JMAP over Tailscale)

This runbook sets up a **private-only** [Stalwart Mail Server](https://stalw.art/) so Quartz instances and Thunderbird communicate over Tailscale using JMAP (RFC 8620 / 8621), IMAP IDLE, and SMTP submission — with **port 25 disabled** (no public MX exposure).

## Fast Path: Automated Setup (`quartz channel setup` + `quartz channel doctor`)

You do **not** need to click through Stalwart's WebUI wizard. Run the guided CLI setup:

```bash
# On the primary Stalwart host (interactive — defaults to Linux native + secure mailbox-proxy):
quartz channel setup

# Or non-interactive:
quartz channel setup --yes \
  --domain example.internal \
  --user-email user@example.internal \
  --inbox quartz@example.internal \
  --extra-inbox agy@example.internal \
  --webmail

# Then run the 1 generated sudo script and verify end-to-end (it starts the
# mailbox proxies, worker services, and Quartz Mail for you):
sudo ~/.quartz/channels/apply-stalwart.sh
quartz channel doctor
quartz channel doctor --unit-path ~/.config/systemd/user/quartz-channel-agy.service   # if you added a local agy gateway
quartz channel doctor --send-test
```

When `--webmail` is enabled (or selected interactively), setup downloads the standalone [quartz-mail](https://github.com/danielwijaya93/quartz-mail) binary and exposes it over Tailscale Serve at `https://<host>.<tailnet>.ts.net/mail/` (default port `8505`, override with `--webmail-port`). On secure-proxy installs the human mailbox password lives only in `/etc/quartz-mail/webmail.password` (owned by the dedicated `quartzmail` service account), the apply script installs `quartz-mail.service` as a system service, and the home staging copy is shredded during apply. Legacy installs keep the password at `~/.quartz/channels/webmail.password` (`0600`) and a user service.

For secondary machines added later (like Mac Mini), create the mailbox on the Stalwart host first, then link the remote machine:

```bash
# 1. On the Stalwart host (native Linux or Docker — leaves existing accounts untouched):
quartz channel add-account macmini@example.internal
sudo ~/.quartz/channels/add-account-macmini.sh

# 2. On the secondary machine (secure installs: read the password on the host with sudo cat /etc/stalwart-admin/stalwart-credentials.txt; legacy installs keep it in ~/.quartz/channels/stalwart-credentials.txt):
quartz channel setup --mode remote-node
quartz channel doctor --send-test
```

For day-2 operations and troubleshooting, see [CHANNEL_MAINTENANCE.md](CHANNEL_MAINTENANCE.md).

---

## Manual Setup Reference

### Target Topology

Start by hosting Stalwart on this **Linux laptop**. You can move it to an always-on host later with a URL change.

Replace `<laptop>.<tailnet>.ts.net` with your laptop's MagicDNS hostname (`tailscale status`).

Only **3 explicit accounts** exist (no catch-all, no `debian@` yet):

| Account | Role | Connects via |
| :--- | :--- | :--- |
| `user@example.internal` | Your personal inbox | Thunderbird (Android / Desktop) or optional [Quartz Mail](https://github.com/danielwijaya93/quartz-mail) (`/mail/`) over Tailscale |
| `quartz@example.internal` | Linux laptop Quartz daemon | `http://127.0.0.1:8080` or `https://<laptop>.<tailnet>.ts.net` |
| `macmini@example.internal` | Mac Mini Quartz daemon | `https://<laptop>.<tailnet>.ts.net` over Tailscale |

---

## 1. Install Stalwart on the Linux Laptop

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

### Keep it private-only

Open the Web Admin UI at `https://<host>.<tailnet>.ts.net/admin/` (or install `stalwart-cli` below) and configure listeners so Stalwart is **never** exposed to public SMTP:

1. **Disable SMTP inbound port 25** (no public mail reception / open relay risk).
2. Bind listeners to `127.0.0.1` and/or your Tailscale interface IP (`tailscale ip -4`):
   - **JMAP / HTTPS**: `443` (implicit TLS) — or `127.0.0.1:8080` (plain HTTP for local-only use)
   - **IMAP**: `993` (implicit TLS, supports IMAP IDLE push)
   - **SMTP Submission**: `465` (implicit TLS) or `587` (STARTTLS)
3. Keep outbound relaying disabled; all mail stays local to `example.internal`.
4. If using a firewall (`ufw`), only allow `443`, `993`, and `465`/`587` on `tailscale0`:

```bash
sudo ufw allow in on tailscale0 to any port 443 proto tcp
sudo ufw allow in on tailscale0 to any port 993 proto tcp
sudo ufw allow in on tailscale0 to any port 465 proto tcp
sudo ufw allow in on tailscale0 to any port 587 proto tcp
```

---

## 2. TLS with `tailscale cert`

`tailscale cert` issues a real Let's Encrypt certificate for your `.ts.net` hostname so Thunderbird on Android and `httpx` trust it with **zero** self-signed warnings.

```bash
TS_HOST="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo "$TS_HOST"

sudo mkdir -p /etc/stalwart/certs
sudo tailscale cert \
  --cert-file "/etc/stalwart/certs/${TS_HOST}.crt" \
  --key-file  "/etc/stalwart/certs/${TS_HOST}.key" \
  "$TS_HOST"

sudo chown -R stalwart:stalwart /etc/stalwart/certs
sudo chmod 600 "/etc/stalwart/certs/${TS_HOST}.key"
```

In Stalwart Admin UI (**Settings > Security > Certificates**), register the certificate and private key paths above as the default certificate for `${TS_HOST}` and reload settings.

### Renewal

Tailscale certs expire every ~90 days. Add a monthly systemd timer or root cron job to renew and restart Stalwart:

```bash
# Example root crontab entry (sudo crontab -e)
17 4 1 * * tailscale cert --cert-file /etc/stalwart/certs/<laptop>.<tailnet>.ts.net.crt --key-file /etc/stalwart/certs/<laptop>.<tailnet>.ts.net.key <laptop>.<tailnet>.ts.net && chown stalwart:stalwart /etc/stalwart/certs/<laptop>.<tailnet>.ts.net.* && chmod 600 /etc/stalwart/certs/<laptop>.<tailnet>.ts.net.key && systemctl restart stalwart
```

---

## 3. Create Domain `example.internal` and the 3 Accounts

Install `stalwart-cli` (or use the Web Admin UI at `https://<host>.<tailnet>.ts.net/admin/`):

```bash
# Verified install (do not pipe the installer script to sh unverified):
# download the release tarball plus its .sha256 sidecar, verify, then install.
cd "$(mktemp -d)"
curl --proto '=https' --tlsv1.2 -fsSLO https://github.com/stalwartlabs/cli/releases/latest/download/stalwart-cli-x86_64-unknown-linux-gnu.tar.xz
curl --proto '=https' --tlsv1.2 -fsSLO https://github.com/stalwartlabs/cli/releases/latest/download/stalwart-cli-x86_64-unknown-linux-gnu.tar.xz.sha256
sha256sum -c stalwart-cli-x86_64-unknown-linux-gnu.tar.xz.sha256
tar -xf stalwart-cli-x86_64-unknown-linux-gnu.tar.xz
mkdir -p ~/.local/bin
install -m 0755 stalwart-cli-x86_64-unknown-linux-gnu/stalwart-cli ~/.local/bin/stalwart-cli
```

Pick the `stalwart-cli-<arch>-<os>` asset matching your machine (other tarballs ship their own `.sha256` too); on macOS use `shasum -a 256 -c <file>.sha256` instead of `sha256sum -c`.

Point `stalwart-cli` at your local server and create the domain + 3 accounts with strong unique passwords:

```bash
export STALWART_URL="http://127.0.0.1:8080"
# Authenticate with the admin password printed during install (see `stalwart-cli --help`).

stalwart-cli create domain \
  --field name=example.internal \
  --field enable=true \
  --field description="Private Quartz mail domain" \
  --field 'certificateManagement={"@type":"Manual"}' \
  --field 'dkimManagement={"@type":"Manual"}' \
  --field 'dnsManagement={"@type":"Manual"}'

# Look up the created domain ID:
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

Do **not** configure a catch-all address. Only these three explicit accounts should exist.

---

## 4. Store Password Files & Launch Quartz

**Secure-proxy installs:** do not create password files in your home directory. Each mailbox proxy service account owns its credential under `/etc/quartz-channels/<slug>.password`, and the worker talks to the proxy over `/run/quartz-mail-<slug>/<slug>.sock`. The manual steps below describe the legacy direct-JMAP layout only.

Quartz reads the JMAP password from `~/.quartz/channels/jmap.password` (mode `0600`) or `QUARTZ_JMAP_PASSWORD`. `--jmap-username` defaults to `--inbox`.

### Linux laptop (`quartz@example.internal`)

```bash
mkdir -p ~/.quartz/channels
printf '%s\n' '<STRONG_QUARTZ_PASSWORD>' > ~/.quartz/channels/jmap.password
chmod 600 ~/.quartz/channels/jmap.password

# Foreground smoke test (local loopback):
quartz channel email \
  --transport jmap \
  --inbox quartz@example.internal \
  --jmap-url http://127.0.0.1:8080 \
  --password-file ~/.quartz/channels/jmap.password \
  --allow user@example.internal
```

Install as a systemd user service (no secrets embedded in the unit file):

```bash
quartz channel systemd \
  --transport jmap \
  --inbox quartz@example.internal \
  --jmap-url http://127.0.0.1:8080 \
  --password-file ~/.quartz/channels/jmap.password \
  --allow user@example.internal \
  --install

systemctl --user daemon-reload
systemctl --user enable --now quartz-channel-email.service
journalctl --user -u quartz-channel-email.service -f
```

*(If connecting via Tailscale HTTPS instead of loopback, replace `--jmap-url` with `https://<laptop>.<tailnet>.ts.net`.)*

### Mac Mini (`macmini@example.internal`)

Create the password file on the Mac Mini:

```bash
mkdir -p ~/.quartz/channels
printf '%s\n' '<STRONG_MACMINI_PASSWORD>' > ~/.quartz/channels/jmap.password
chmod 600 ~/.quartz/channels/jmap.password
```

Save `~/Library/LaunchAgents/com.quartz.channel.email.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.quartz.channel.email</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/<user>/.local/bin/quartz</string>
    <string>channel</string>
    <string>email</string>
    <string>--transport</string>
    <string>jmap</string>
    <string>--inbox</string>
    <string>macmini@example.internal</string>
    <string>--jmap-url</string>
    <string>https://<laptop>.<tailnet>.ts.net</string>
    <string>--password-file</string>
    <string>/Users/<user>/.quartz/channels/jmap.password</string>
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
  <string>/Users/<user>/.quartz/channels/email.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/<user>/.quartz/channels/email.err.log</string>
</dict>
</plist>
```

Load it:

```bash
launchctl load -w ~/Library/LaunchAgents/com.quartz.channel.email.plist
```

---

## 5. Configure Thunderbird on Android

Ensure Tailscale is connected on your phone, then add account `user@example.internal` manually:

- **Incoming (IMAP)**
  - Server: `<laptop>.<tailnet>.ts.net`
  - Port: `993`
  - Security: `SSL/TLS`
  - Authentication: `Normal password`
  - Username: `user@example.internal`
- **Outgoing (SMTP)**
  - Server: `<laptop>.<tailnet>.ts.net`
  - Port: `465` (SSL/TLS) — or `587` (STARTTLS)
  - Authentication: `Normal password`
  - Username: `user@example.internal`

For **instant push notifications**:
1. In Thunderbird account settings under **Fetching mail**, enable **Push (IMAP IDLE)** for Inbox.
2. In Android **Settings > Apps > Thunderbird > Battery**, set battery usage to **Unrestricted** so Android does not kill the IDLE socket.
3. Also exclude **Tailscale** from aggressive battery optimization so the tunnel stays up when the screen sleeps.

---

## 6. Operational Notes

- **LLM-driven configuration (no CLI pinning):** Do **not** pass `--provider`, `--model`, or `--effort` in the systemd unit or `launchd` plist. Leaving them unset allows `config.json` and `mcp.json` changes to hot-reload live without editing or restarting service definitions.
- **Attachments:** Default JMAP attachment limit is 50 MB (inbound and outbound). Override with `--max-attachment-mb <N>` if needed.
- **Secrets, OAuth, and recovery:** Keep SSH access from Termux over Tailscale available for rotating password files, completing interactive OAuth flows, or recovering services without touching email.
- **TLS warning:** Never use `--insecure-tls` in systemd/`launchd` units; it exists strictly for local dev testing.

---

## 7. Moving Stalwart to an Always-On Host Later

1. Install Stalwart on the new host, copy `/opt/stalwart/data` (or recreate `example.internal` and the 3 accounts), and run `tailscale cert` for the new `.ts.net` hostname.
2. Update `--jmap-url https://<new-host>.<tailnet>.ts.net` on each Quartz machine (`quartz channel systemd ... --install && systemctl --user daemon-reload && systemctl --user restart quartz-channel-email.service`).
3. Update the incoming/outgoing server hostname in Thunderbird.
