# Security Model — Email Channel and Mailbox Proxy

## Trust Boundaries

| Domain | Runs as | Holds | Can do |
| --- | --- | --- | --- |
| Human mailbox (`you@<domain>`) | `quartzmail` service account (Quartz Mail BFF only) | Human mailbox password in `/etc/quartz-mail/webmail.password` | Read/send as the human via Quartz Mail |
| Agent mailbox (`quartz@…`, `agy@…`) | One proxy service account per mailbox (`quartzsvc`, `agysvc`, …) | That mailbox's password in `/etc/quartz-channels/<slug>.password` | JMAP poll/send for that mailbox only via `quartz channel mailbox-proxy` |
| Agent worker | Your normal user account | No mailbox passwords | Drive proxies over peer-UID-checked Unix sockets; normal project/config access |
| Sudo broker | `root` (`quartz sudo broker`) | Root execution privileges; no network listener | Execute approved `execve` commands with exact `argv` and SHA-256 file-argument checks |
| Sudo web UI | `sudobroker` (Linux) / `_www` (macOS) (`quartz sudo web`) | Read-only `/etc/quartz-sudo` config and WebAuthn credentials | Serve passkey approval UI over a Unix socket exposed via `tailscale serve` |
| Stalwart administration | `admin@<domain>` principal | Password only in root-only `/etc/stalwart-admin/` files | Server administration via the Admin UI/API |

The worker-to-proxy Unix socket is connectable across UIDs; actual
authorization is enforced using the kernel peer credential (`SO_PEERCRED` on
Linux, `LOCAL_PEERCRED` on macOS) checked against the proxy's `--allowed-uid`
list. A process running as a different UID cannot use the socket, and no proxy
exists for the human mailbox, so agent tool calls cannot impersonate the human
account.

## Why This Shape

Keeping mailbox passwords in `~/.quartz/channels/` makes them readable by any
agent tool call running as the same OS user. A prompt-injected or curious tool
call could read the human password and sign in as the human.

The `quartz channel mailbox-proxy` split removes that exposure class:

- Each agent mailbox password lives in a service-owned file under `/etc/quartz-channels/<slug>.password` (`0600`).
- Each worker process connects only to its own Unix socket (e.g. `/run/quartz-mail-quartz/quartz.sock`).
- API keys (`~/.quartz/auth.json`) and MCP OAuth tokens (`~/.quartz/mcp_auth.json`) remain user-owned `0600` files managed locally via `quartz auth` and `quartz mcp` — never sent over email.

## Verification & Operations

- Check mailbox-proxy/JMAP connectivity and `state.db`:
  ```bash
  quartz channel doctor --transport mailbox-proxy --proxy-socket /run/quartz-mail-quartz/quartz.sock --inbox quartz@example.internal
  ```
- Generate hardened systemd unit files for proxies, workers, and sudo daemons:
  ```bash
  quartz channel systemd --kind channel-proxy ...
  quartz channel systemd --kind channel-email ...
  quartz sudo systemd --kind sudo-broker ...
  quartz sudo systemd --kind sudo-web ...
  ```
- Check mobile sudo runtime, sockets, and passkey configuration:
  ```bash
  quartz sudo doctor
  ```
- Recreate runtime directories and restart mobile sudo daemons (Linux `systemd` or macOS `launchd`):
  ```bash
  sudo quartz sudo restart
  ```

## Limitations (v2.1.0)

- Secure `mailbox-proxy` isolation works on Linux (`systemd`) and macOS (`launchd`) hosts where dedicated service accounts are available. Docker single-user containers and Termux/Android installs typically use direct JMAP with a `0600` password file.
- `quartz sudo` runs on Linux (`systemd`) and macOS (`launchd`); Android/Termux does not run the root sudo broker.
- Rate limits on private tailnet deployments should be reviewed before exposing any service beyond a private Tailscale network.
