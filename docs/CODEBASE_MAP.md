# Codebase Map

Quick orientation guide for `quartz` so you can jump straight to the right file without broad searches.
For exact class/function line numbers, run `uv run python scripts/gen_index.py` and read `docs/SYMBOL_INDEX.md`.

## Top-Level Layout

| Path | Purpose |
| :--- | :--- |
| `src/quartz/core/` | Shared agent loop, `SessionController`, turns, compaction, slash commands |
| `src/quartz/tui/` | Terminal UI (inline `textual` dock, completion, rendering, modals, replay) |
| `src/quartz/cli/` | CLI entrypoint (`app.py`) and subcommands (`subcommands.py`) |
| `src/quartz/providers/` | LLM provider adapters (`openai.py`), catalog, registry, HTTP pool |
| `src/quartz/kernel/` | Stateless one-shot Python cell runner and host-managed bash jobs |
| `src/quartz/server/` | `quartz serve` PTY server, SSE notifications, file endpoints, and web terminal UI (`static/`) |
| `src/quartz/herdr.py` | Background subagent worker orchestration |
| `src/quartz/asyncbridge.py` | Background event-loop thread (`AsyncBridge`) that sync host code calls into |
| `src/quartz/mcp/` | MCP client and connection pool |
| `src/quartz/storage/` | Embedded SQLite WAL database engine and schema migrations |
| `src/quartz/auth/` | Thread-safe atomic `auth.json` credential storage |
| `android/` | Native Android WebView companion APK (`dev.quartz.mobile`) |
| `tests/` | Pytest suite mirroring `src/quartz/` (`auth/`, `core/`, `tui/`, `kernel/`, etc.) |
| `scripts/` | Dev utilities (`gen_index.py`, `bump_version.py`, `bench.py`) |

## Where Common Changes Go

| Task | Primary Files |
| :--- | :--- |
| Agent loop, turns, or prompts | `src/quartz/core/loop.py`, `turn.py`, `prompt.py`, `controller.py` |
| Slash commands | `src/quartz/core/commands/` (`registry.py`, `*_cmds.py`) |
| TUI rendering or keybindings | `src/quartz/tui/textual_dock.py`, `textual_widgets.py`, `textual_modals.py`, `completion.py`, `render.py`, `turn_view.py` |
| Model / provider config | `src/quartz/providers/registry.py`, `config.py`, `src/quartz/settings.py` |
| Cell runner | `src/quartz/kernel/worker.py`, `client.py`, `host_bash.py`, `helpers.py` |
| Remote/mobile server | `src/quartz/server/app.py`, `terminal.py`, `events.py`, `files.py`, `static/terminal.js` |
| Android companion app | `android/app/src/main/java/dev/quartz/mobile/` |

## Architecture Rules

- **Import DAG**: `core/` must not import `tui/` or `cli/`. Enforced by `tests/core/test_architecture.py`.
- **Focused modules**: Keep files under ~500 lines and functions under ~80 lines.

## Fast Verification Commands

- **Parallel all-in-one (REPL)**: `await verify(gen_index=True)` (defined in `.quartz/helpers.py`); scopes are `all` (default) and `fast`
- **Python lint & types**: `uv run ruff check src tests scripts` and `uv run ty check src/quartz`
  - Type checking is scoped to `src/quartz` on purpose. `tests/` are not type-checked: they reach into dynamic Rich and Textual internals where static types add noise rather than signal.
- **Scoped tests**: `uv run pytest tests/<area>/test_<name>.py -q --tb=short`
- **Full Python tests**: `uv run pytest -q --tb=short`
