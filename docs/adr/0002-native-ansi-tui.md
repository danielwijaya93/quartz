# ADR 0002: Native ANSI Scrollback TUI Instead of Textual

- **Status**: Accepted

## Context

Quartz's interactive CLI originally used an inline Textual dock. Full-framework TUI ownership created friction for a terminal-first coding agent:
- **Scrollback & selection**: terminal-native scrollback, copy/paste, and mobile/web terminal emulators (`quartz serve`) behave best when completed output is emitted directly to normal scrollback rather than trapped inside a framework viewport.
- **Startup & dependency weight**: Textual adds a large widget/CSS/message-pump layer and slower startup for a CLI tool that only needs a bottom input dock, completion popup, and lightweight modals.
- **Rendering control**: preventing flicker during streaming turns requires direct control over VT100 synchronized output (`\x1b[?2026h` / `\x1b[?2026l`) and cursor placement.

## Decision

Remove the Textual dependency and implement a scrollback-native interactive dock directly on `asyncio` + `rich` + VT100 ANSI escapes:
- `src/quartz/tui/native_dock.py` owns raw stdin, event scheduling, and the bottom input region.
- `src/quartz/tui/native_renderer.py` renders Rich objects offscreen to ANSI, emits completed output above the dock into real terminal scrollback, and repaints the bottom dock inside synchronized-update frames.
- `src/quartz/tui/native_terminal.py` manages cross-platform raw-mode lifecycle (POSIX + Windows VT100) and bracketed paste.
- `src/quartz/tui/native_modals.py`, `native_screens.py`, and `native_pickers.py` provide inline modals and pickers without switching away from the native dock architecture.

## Consequences

- **Native terminal ergonomics**: scrollback, mouse selection, and `quartz serve` / Android WebView terminal streams work naturally without alternate-screen capture.
- **Leaner dependency tree**: `rich` is the sole UI rendering dependency in `pyproject.toml`, keeping startup fast and keeping `core/` completely decoupled from terminal code (enforced by `tests/core/test_architecture.py`).
- **Trade-off**: Quartz maintains its own key decoder (`native_keys.py`), text buffer (`native_editor.py`), and ANSI region diffing instead of delegating to a widget framework.
