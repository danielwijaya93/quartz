---
name: quartz-visual-verify
description: Mandatory browser visual verification workflow for Quartz webapp/ and user-facing web/API changes (Orchestrator only). Load before merging any UI or user-facing web feature/fix.
---

# Quartz Visual Verification (Orchestrator Only)

- Required for all features and user-facing fixes (`webapp/` or user-facing web/API flows). Passing tests, CI, or DOM text snapshots alone is never enough to declare a feature working or fixed.
- Build `webapp/dist` and run real `quartz web`, then drive the real user flow including empty/auth/error states.
- Use **`invisible_playwright_mcp`** (`browser_open`, `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_click_at`, `browser_type`, `browser_take_screenshot`, `browser_close`) directly (ask the user to toggle MCP/sandbox if blocked after 2 attempts).
- Use `browser_snapshot` for element targeting, and **always verify visually**: capture screenshots with `browser_take_screenshot`, inspect them directly (checking layout, clipping, overlap, contrast, and actual rendered state), and attach screenshots via `attach_file(...)` when saved to disk as proof.
- Never hand-roll headless Chrome/CDP `/tmp` harnesses. For phone review, serve on Tailscale and verify it is reachable there and refused on LAN/public internet.
