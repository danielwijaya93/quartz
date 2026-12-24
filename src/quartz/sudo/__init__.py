"""Privileged command broker with Tailscale HTTPS + WebAuthn (Passkey) approval.

This package provides a privilege-separated sudo broker designed for mobile
approval using phone biometrics (WebAuthn/Passkeys) over Tailscale HTTPS:

- ``broker.py``: Root-only daemon (``PrivateNetwork=yes``) that validates
  requests, hashes non-root file arguments against TOCTOU swaps, verifies
  WebAuthn assertions bound to the exact command hash, executes approved
  commands without a shell, and writes a JSONL audit log.
- ``web.py``: Unprivileged, sandboxed HTTP frontend listening on a Unix domain
  socket exposed via ``tailscale serve`` on a dedicated origin port.
- ``notifier.py``: Outbound-only wake-up notifier (JMAP, SMTP, or webhook).
- ``cli.py`` / ``setup.py``: ``quartz sudo`` CLI (``req``, ``status``,
  ``setup``, ``enroll``, ``doctor``, ``uninstall``).
"""

from __future__ import annotations

__all__ = ["_handle_sudo_cli"]

from quartz.sudo.cli import _handle_sudo_cli
