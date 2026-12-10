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
- **Server (`quartz serve`):**
  - By default, `quartz serve` binds to `127.0.0.1` (localhost only) and requires a 256-bit random bearer token stored in `~/.quartz/server.json` (`0600` permissions).
  - For mobile/remote access, use `quartz serve --tailscale` (binds only to your private Tailscale interface) or place `quartz serve` behind a TLS reverse proxy.
  - **Never** expose `quartz serve` directly on a public internet interface over plain HTTP or with `--no-auth`.
- **Android APK:** The mobile app allows cleartext HTTP solely for local/Tailscale connections (`http://127.0.0.1:8765` or `http://100.x.y.z:8765`). Always use Tailscale/VPN or HTTPS when connecting off-device.
