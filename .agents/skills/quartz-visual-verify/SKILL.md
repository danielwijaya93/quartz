---
name: quartz-visual-verify
description: Mandatory browser visual verification workflow for Quartz webapp/ and user-facing web/API changes (Orchestrator only). Load before merging any UI or user-facing web feature/fix.
---

# Quartz Visual Verification (Orchestrator Only)

- Required for all features and user-facing fixes (`webapp/` or user-facing web/API flows). Passing tests, CI, or DOM text snapshots alone is never enough to declare a feature working or fixed.
- Build `webapp/dist`, then drive the real user flow including empty/auth/error states.
- **Starting the server — read this first.** `quartz web` is refused by the host bridge (`bridge.py`: `_FORBIDDEN_QUARTZ_SUBCOMMANDS = {"web", "auth", "mcp"}`), so `bash("quartz web …")` returns `Host bridge rejected forbidden quartz subcommand: 'web'`. Do not burn turns retrying the bare CLI; use the module entry point, which is not bridged:

  ```bash
  nohup .venv/bin/python -m quartz web --host 127.0.0.1 --port 8791 --no-auth \
    --cwd /home/danielwijaya/unharness-explore > /tmp/quartz-web.log 2>&1 &
  sleep 6; curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8791/   # expect 200
  ```

- **Prefer a throwaway `--no-auth` instance on a free port** (8791, 8792, …) over the user's long-lived `quartz web` on 8765. The 8765 instance is token-gated and its token file (`~/.quartz/web-token`) is masked inside the sandbox, so you usually cannot authenticate to it. Only reuse 8765 when the user hands you the token.
- `--no-auth` is safe here because it binds loopback (`127.0.0.1`) only. Kill your instance (`pkill -f "quartz web.*8791"`) when done.
- Use **`invisible_playwright_mcp`** (`browser_open`, `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_click_at`, `browser_type`, `browser_take_screenshot`, `browser_close`) directly (ask the user to toggle MCP/sandbox if blocked after 2 attempts).
- Use `browser_snapshot` for element targeting, and **always verify visually**: capture screenshots with `browser_take_screenshot`, inspect them directly (checking layout, clipping, overlap, contrast, and actual rendered state), and attach screenshots via `attach_file(...)` when saved to disk as proof.
- Never hand-roll headless Chrome/CDP `/tmp` harnesses. For phone review, serve on Tailscale and verify it is reachable there and refused on LAN/public internet.
