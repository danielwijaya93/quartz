---
name: quartz-visual-verify
description: Mandatory browser visual verification workflow for Quartz webapp/ and user-facing web/API changes (Orchestrator only). Load before merging any UI or user-facing web feature/fix.
---

# Quartz Visual Verification (Orchestrator Only)

- Required for all features and user-facing fixes (`webapp/` or user-facing web/API flows). Passing tests, CI, or DOM text snapshots alone is never enough to declare a feature working or fixed.
- Build `webapp/dist` and run real `quartz web`, then drive the real user flow including empty/auth/error states.
- Prefer **`obscura`** (`browser_navigate`, `browser_snapshot`, `browser_interactive_elements`, `browser_click`, `browser_fill`, `browser_type`, `browser_screenshot`) due to lightweight resource consumption; use **`invisible_playwright_mcp`** for more complex interactions (e.g., WebSocket flows or HeroUI pointer events) or if `obscura` is flaky/blocked after 2 attempts (ask the user to toggle MCP/sandbox if needed).
- Use `browser_interactive_elements` / `browser_snapshot` for element targeting, but **always verify visually**: capture screenshots, inspect them directly with `view_image(...)` (checking layout, clipping, overlap, contrast, and actual rendered state), and attach the screenshots via `attach_file(...)` as proof.
- Never hand-roll headless Chrome/CDP `/tmp` harnesses. For phone review, serve on Tailscale and verify it is reachable there and refused on LAN/public internet.
