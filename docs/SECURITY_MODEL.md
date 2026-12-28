# Security Model — Email Channel and Mailbox Proxy

## Trust boundaries

| Domain | Runs as | Holds | Can do |
|---|---|---|---|
| Human mailbox (`you@<domain>`) | `quartzmail` service account (Quartz Mail BFF only) | Human mailbox password in `/etc/quartz-mail/webmail.password` | Read/send as the human via Quartz Mail |
| Agent mailbox (`quartz@…`, `agy@…`) | One proxy service account per mailbox (`quartzsvc`, `agysvc`, …) | That mailbox's password in `/etc/quartz-channels/<slug>.password` | JMAP poll/send for that mailbox only |
| Agent worker | Your normal user account | No mailbox passwords | Drive proxies over peer-UID-checked Unix sockets; normal project/config access |
| Sudo notifier | `sudobroker` service account | Read ACL on the Quartz credential file (legacy direct send) | Send approval wake-up email as `quartz@…` |
| Stalwart administration | `admin@<domain>` principal | Password only in root-only `/etc/stalwart-admin/` files | Server administration via the Admin UI/API |

The worker-to-proxy socket is mode `0666` for connectability across UIDs; the
actual authorization is the kernel peer credential (`SO_PEERCRED`) checked
against the proxy's `--allowed-uid` list. A process running as a different
UID cannot use the socket productively, and no proxy exists for the human
mailbox, so agent tool calls cannot impersonate the human account.

## Why this shape

The previous layout kept every mailbox password in `~/.quartz/channels/`
readable by any agent tool call running as the same OS user. A prompt-injected
or curious agent could read the human password and sign in as the human.
Secure-proxy installs remove that entire class: credentials are generated
root-side by the apply script, live only in service-owned `/etc` files, and
the home staging copies are shredded during apply.

## Applying it

- Fresh Linux installs: `quartz channel setup --secure-proxy --reset …`, then
  `sudo ~/.quartz/channels/apply-stalwart.sh`.
- Existing installs: `quartz channel setup --secure-proxy …`, then
  `sudo ~/.quartz/channels/apply-secure-proxy.sh`.
- Admin repair + password rotation:
  `quartz channel setup --repair-admin-rotate …`, then
  `sudo ~/.quartz/channels/apply-admin-repair-rotate.sh`.
- Verify any state with `quartz channel doctor` (proxy transport is detected
  from the worker unit and checked through the socket).

## Limitations (current release)

- Secure-proxy setup supports Linux/systemd hosts and macOS remote nodes. Docker installs still use the legacy direct-JMAP flow until its secure variant lands.
  still use the legacy direct-JMAP flow; their secure variants are planned.
- Remote-node machines still use direct JMAP with a home password file until
  remote-node secure proxy support lands.
- Rate limits are provisioned generously for private tailnet servers
  (5000/hour on the built-in local throttles); public-facing deployments
  should revisit them.
