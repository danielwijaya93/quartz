# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in Quartz, please do **not** open a public GitHub issue.

Instead, report it privately via [GitHub Security Advisories](https://github.com/danielwijaya93/quartz/security/advisories/new) or email `37643906+danielwijaya93@users.noreply.github.com` with:

- A description of the vulnerability and its potential impact
- Steps to reproduce or a minimal proof of concept
- Any suggested remediation if known

We will acknowledge receipt promptly and coordinate a fix before public disclosure.

## Security Model & Best Practices

- **Credentials:** Provider API keys and OAuth tokens are stored locally in `~/.quartz/auth.json` (`0600` permissions). Quartz intentionally does **not** load provider API keys from `.env` files to avoid accidental leaks from project repositories.
- **Email Channel (`quartz channel`):**
  - Channel credentials (`~/.quartz/channels/jmap.password`, `~/.quartz/channels/agentmail.key`) are stored with `0600` permissions and never embedded into systemd/launchd unit files or setup scripts.
  - `InboundGuard` enforces an explicit sender allowlist (`--allow`), loop/auto-reply suppression, `Authentication-Results` validation, per-thread outbound rate limiting, and immediate `/stop` turn abortion.
  - For self-hosted Stalwart deployments, keep public SMTP port `25` disabled and connect over private Tailscale TLS (`tailscale cert` / `tailscale serve`).
  - Never send raw API keys or passwords over email; perform secret and OAuth logins via a local terminal or SSH over Tailscale.
