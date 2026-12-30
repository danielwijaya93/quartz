# Codebase Map

Quick orientation guide for `quartz` so you can jump straight to the right file without broad searches.
For exact class/function line numbers, run `uv run python scripts/gen_index.py` and read `docs/SYMBOL_INDEX.md`.

## Top-Level Layout

| Path | Purpose |
| :--- | :--- |
| `src/quartz/core/` | Shared agent loop, `AgentRuntime`, `Session`, turns, compaction, slash commands |
| `src/quartz/tui/` | Terminal UI (native ANSI dock, completion, rendering, modals, replay) |
| `src/quartz/cli/` | CLI entrypoint (`app.py`) and subcommands (`subcommands.py`) |
| `src/quartz/providers/` | LLM provider adapters (`openai.py`), catalog, registry, HTTP pool |
| `src/quartz/kernel/` | Stateless one-shot Python cell runner and host-managed bash jobs |
| `src/quartz/channels/` | Email channel gateway (`ChannelGateway`, JMAP adapter, setup/doctor, proactive outbound threads, CLI, SQLite store) |
| `src/quartz/sudo/` | Privilege-separated mobile sudo broker (offline root executor + Tailscale HTTPS WebAuthn Passkey UI + wake-up notifier) |
| `src/quartz/herdr.py` | Background subagent worker orchestration and OSC 7501 / `herdr-core` integration |
| `src/quartz/asyncbridge.py` | Background event-loop thread (`AsyncBridge`) that sync host code calls into |
| `src/quartz/mcp/` | MCP client and connection pool |
| `src/quartz/acp/` | ACP (Agent Client Protocol) client for external coding agents, session manager, and direct-loop bridge config |
| `src/quartz/storage/` | Embedded SQLite WAL database engine and schema migrations |
| `src/quartz/auth/` | Thread-safe atomic `auth.json` credential storage |
| `cmd/quartz/` | Standalone Go companion daemon entrypoint (`quartz-go`) and ACP email wiring |
| `internal/` | Go companion daemon packages (`acp/`, `channels/`, `jmap/`, `mailboxproxy/`, `ops/`, `sudo/`) |
| `tests/` | Pytest suite mirroring `src/quartz/` (`auth/`, `channels/`, `core/`, `tui/`, `kernel/`, etc.) |
| `scripts/` | Dev & install utilities (`gen_index.py`, `bump_version.py`, `install-go.sh`) |

## Where Common Changes Go

| Task | Primary Files |
| :--- | :--- |
| Agent loop, turns, or prompts | `src/quartz/core/loop.py`, `turn.py`, `prompt.py`, `runtime.py`, `session.py` |
| Slash commands | `src/quartz/core/commands/` (`registry.py`, `*_cmds.py`) |
| TUI rendering or keybindings | `src/quartz/tui/native_dock.py`, `native_renderer.py`, `native_screens.py`, `native_modals.py`, `completion.py`, `render.py`, `turn_view.py` |
| Model / provider config | `src/quartz/providers/registry.py`, `config.py`, `src/quartz/settings.py` |
| Cell runner | `src/quartz/kernel/worker.py`, `client.py`, `host_bash.py`, `helpers/` |
| Email channels (JMAP / Stalwart / setup / doctor / outbound) | `src/quartz/channels/gateway.py`, `jmap.py`, `setup.py`, `setup_units.py`, `setup_webmail.py`, `doctor.py`, `outbound.py`, `cli.py`, `store.py`, `guard.py` |
| Direct-agent email mode (ACP forwarding, session binding, skill) | `src/quartz/core/acp_loop.py`, `src/quartz/acp/client.py`, `src/quartz/acp/manager.py`, `src/quartz/acp/config.py`, `src/quartz/channels/cli.py` (`--acp-direct`), `src/quartz/channels/setup_acp_skill.py` |
| Mobile biometric sudo (`quartz sudo` / `sudo-req`) | `src/quartz/sudo/broker.py`, `web.py`, `webauthn.py`, `protocol.py`, `notifier.py`, `setup.py`, `cli.py` |

## Architecture Rules

- **Import DAG**: Subpackage dependencies form a strict acyclic DAG (`core/` must not import `tui/`, `cli/`, or `rich`; `tui/` must not import `cli/`, `kernel/`, etc.). Enforced by `tests/core/test_architecture.py`.
- **Complexity & modularity**: Control-flow nesting depth is capped at 6 levels per function (enforced by `tests/core/test_architecture.py`). Line-count caps are retired; split modules and functions when coupling or clarity demands it rather than targeting strict line counts.
- **Architectural Decisions**: See [`docs/adr/`](adr/README.md) for concise records of key design choices, [`docs/quartz-architecture.html`](quartz-architecture.html) for the interactive end-to-end architecture diagram, [`docs/STALWART_SETUP.md`](STALWART_SETUP.md) for private Stalwart mail setup, and [`docs/CHANNEL_MAINTENANCE.md`](CHANNEL_MAINTENANCE.md) for day-2 operations and troubleshooting.

## Fast Verification Commands

- **Python lint & types**: `uv run ruff check src tests scripts` and `uv run ty check src/quartz`
  - Type checking is scoped to `src/quartz` on purpose. `tests/` are not type-checked: they reach into dynamic Rich and test-double internals where static types add noise rather than signal.
- **Scoped tests**: `uv run pytest tests/<area>/test_<name>.py -q --tb=short`
- **Full Python tests**: `uv run pytest -q --tb=short`
- **Go companion daemons**: `go vet ./... && go test -race ./...`
