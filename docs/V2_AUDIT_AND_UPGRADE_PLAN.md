# Quartz Go v2.x — Comprehensive Audit & One-Shot Upgrade Plan

Generated: 2026-12-30  
Sources: 5 independent read-only review passes across all 15 Go packages (`cmd/quartz/`, `internal/*`), `scripts/`, `Makefile`, `Dockerfile`, `.github/workflows/`, and all 4 embedded docs (`README.md`, `docs/{CHANNEL_MAINTENANCE,STALWART_SETUP,SECURITY_MODEL}.md`).

---

## Executive Summary & Architectural Direction

The Go v2.x rewrite achieved its resource-efficiency goals (~145 MB fleet RSS across Linux + ~20–30 MB per daemon on Mac Mini, fast native binaries on Linux/macOS/Termux), and `go vet ./...` + all unit & parity tests currently pass. However, two deep review passes uncovered **10 P0 critical integration bugs**, **28 P1 high-impact bugs/races/security flaws/doc drifts**, and **18 P2 polish items** — many rooted in blindly mirroring Python Quartz's long-lived async IPython kernel inside Go's ephemeral subprocess architecture.

### Recommended Go-Native Architecture (**Option A**)
Instead of spawning a fresh `python3` subprocess for every `ls`/`read`/`rg`/`edit` and pretending it is an async Python 3.14 IPython REPL:
- **Promote core operations to first-class native Go tools (`internal/tools/`)**: `read`, `edit`, `write`, `ls`, `find`, `rg`, `bash` (with `internal/background` detach/jobs/wait/kill), `update_todo`, `attach_file`, `view_image`, and `mcp__<server>__<tool>`.
- **Parallel read-only tool execution in `AgentLoop`**: execute consecutive read-only tool calls concurrently with goroutines while preserving deterministic result order.
- **Keep `python` as a lean, stateless computation/scripting escape hatch** (0 MB idle RAM, with `pycheck`/`outline` guarded or embedded so standalone `.py` edits never crash).
- **Result:** <1 ms tool latency, zero Python dependency for 90% of coding/ops turns, no `SyntaxError` on `await`, true single-binary portability across Linux/macOS/Termux/containers, and strictly faster/cleaner than original Python Quartz.

---

## Workstream 1 (`tools-core`): Go-Native Tools, Core Agent Loop, Compaction & Kernel

### P0
1. **Prompt-vs-Runtime Contract Mismatch & Crashing Python Helpers**
   - `internal/core/prompt.go:31,40,147-220,683-687`, `internal/core/loop.go:29-75`, `internal/kernel/helpers_embed.go:167-292`, `internal/kernel/helpers_py/{fs,todo,media}.py`
   - Prompt promises *"one tool: `ipython`, Python 3.14 REPL"* with `await bash(...)`, `await mcp.*`, `cron(...)`, `update_todo(...)`, `view_media(...)`, and `~/.quartz/helpers.py`. Go actually exposes `python` + `bash` + `mcp__*` with synchronous `exec()` (`await` -> `SyntaxError`), unbound `update_todo` (`RuntimeError`), missing `pycheck.py`/`outline.py`/`quartz.media` (`ModuleNotFoundError` on every `.py` `edit()`/`write()` on standalone installs), and unloaded custom helpers.
   - **Fix:** Implement Option A (`internal/tools/` native Go tools: `read`, `edit`, `write`, `ls`, `find`, `rg`, `bash` + background detach, `update_todo`, `attach_file`, `view_image`, `python` escape hatch), guard/remove broken `quartz.*` imports in `helpers_py/`, and rewrite `internal/core/prompt.go` to accurately document the Go-native tool surface (and `quartz sudo req` / `quartz sudo status` instead of `sudo-req`).
2. **`view_image()` Output Discarded Before Reaching the LLM**
   - `internal/core/loop.go:253-258`, `internal/cli/adapters.go:159-171`
   - `AgentLoop` appends only `res.FormatForModel()` text and drops `res.Images`.
   - **Fix:** When `len(res.Images) > 0`, follow the tool result(s) with a multimodal `RoleUser` message carrying `image_url` `data:<mime>;base64,...` `ContentPart`s.
3. **System Prompt Stuffed into `msgs[0]` Gets Summarized Away by Compaction**
   - `cmd/quartz/tui_run.go:224-226,565`, `cmd/quartz/wiring.go:363-372,418`, `internal/core/loop.go:135-172`, `internal/core/compact.go:223-270`
   - Passing `SystemPrompt: ""` and storing system prompt in `msgs[0]` causes `sysTokens = 0`, compacts away `msgs[0]` into a user summary, freezes stale prompts in resumed sessions, and loses the prompt on `/reset`.
   - **Fix:** Never persist `RoleSystem` into `msgs` (strip leading `RoleSystem` on load); always pass the freshly assembled prompt via `LoopConfig.SystemPrompt`.

### P1
4. **Parallel Read-Only Tool Execution & Pre-Exec `OnToolCall`**
   - `internal/core/loop.go:219-235`
   - `AgentLoop` runs tool calls sequentially, fires `obs.toolCall` *after* execution finishes, and passes raw `tc.ID` instead of tool name.
   - **Fix:** Fire `OnToolCall` *before* execution with tool name + input summary; execute consecutive read-only calls concurrently (bounded semaphore) preserving deterministic `msgs` order.
5. **Compaction Deadlock When Provider `InputTokens` > Threshold but Local Char/4 Estimate <= Budget**
   - `internal/core/loop.go:165-187`, `internal/core/compact.go:240-243`
   - **Fix:** When `AgentLoop` triggers compaction from provider `InputTokens`, scale `budget` (or pass `0` to force summarization when clearing tool outputs isn't enough).
6. **Mid-Run Compaction Not Persisted with `compacted=true`**
   - `internal/core/loop.go:96-102,175-186`, `internal/cli/headless.go:383-387`, `cmd/quartz/{tui_run,wiring}.go`
   - **Fix:** Add `Compacted bool` to `core.LoopResult` and pass `res.Compacted` to `session.SaveMessages(res.Messages, res.Compacted)`.
7. **`RepairDanglingToolCalls` Retains Orphan `RoleTool` Messages**
   - `internal/core/session.go:650-690`
   - **Fix:** Drop standalone `RoleTool` messages outside a matching `RoleAssistant` tool-call group and filter out unknown `ToolCallID`s.
8. **`scanSessionMetas` Ignores `meta_patch` Records (Renamed Sessions Can't Resume by Name)**
   - `internal/core/session_resolve.go:22-77`
   - **Fix:** Apply `meta_patch` records (including `null` clearing `Name`), raise scanner buffer to 64 MiB, and call `expandHomePath(sessionsDir)`.
9. **Kernel Subprocess Timeout Deadlock on `setsid` Grandchild + Termux `TMPDIR` Failure + Sidecar Overflow**
   - `internal/kernel/runner.go:138,175-184,199-208,283-310`, `internal/kernel/helpers_embed.go:255`
   - **Fix:** Use `exec.CommandContext` + `cmd.WaitDelay = 2*time.Second` + custom `cmd.Cancel`; resolve Termux `$PREFIX/tmp` / `/data/data/com.termux/files/usr/tmp` when `TMPDIR` unset; cap `_bridge_view_image` size (10–20 MiB) and check `scanner.Err()`.

### P2
10. `resolveToolTimeout` NaN/`+Inf`/overflow (`internal/core/loop.go:349-357`).
11. `CompactMessages` UTF-8 byte slicing & empty LLM summary guard (`internal/core/compact.go:187-192,263-270`).
12. `EnsureHelpersDir` permanent error caching & redundant cold-start writes + UTF-8 `tailBuffer` slicing + env secret stripping (`internal/kernel/{helpers_embed,runner}.go`).

---

## Workstream 2 (`tui-cli`): TUI, Headless Mode, Slash Commands & Session Wiring

### P0
13. **Headless `quartz -p` Sends ZERO System Prompt, No MCP Tools, No ScratchDir, Wrong Context Window**
    - `internal/cli/headless.go:356-387`
    - **Fix:** Build system prompt with `Channel: "headless"`, pass `LoopConfig.SystemPrompt`, wire `MaxContextTokens`, per-session `~/.quartz/scratch/<sid>`, `mcp.Pool`, and `--no-meter`.
14. **`/<skill-name>` in TUI Is Unreachable Dead Code**
    - `internal/tui/app.go:1204-1226`, `internal/cli/slash.go:154-155`
    - **Fix:** Return `handled = false` from `HandleSlashCommand` for unknown commands so `ExpandSkillPrompt` runs; clear `CommandOutputWindow` before starting the skill turn.
15. **TUI Sets `ScratchDir: cwd` (Pollutes Git Repo) & `/reset` Overwrites Previous Session JSONL**
    - `cmd/quartz/tui_run.go:228,246-267,535-539,612`, `internal/cli/slash.go:649-656`
    - **Fix:** Use `~/.quartz/scratch/<session-id>` for `ScratchDir`; wire `sctx.OnReset` to unlock/clear `sess = nil`, reset `lastPromptTokens = 0`, and preserve clean system prompt.

### P1
16. **TUI Drops Turn Completion When `uiCh` Fills & Never Streams Text/Thinking Live**
    - `internal/tui/app.go:240-245,1395-1455`
    - **Fix:** Add blocking `postUIBlocking` for lifecycle transitions (`turnRunning = false`) and wire `OnTextDelta` / `OnThinkingDelta` live streaming in TUI.
17. **TUI Session Locking & `RunTurn` Data Race + Abort/Error Rollback**
    - `cmd/quartz/tui_run.go:167-223,246-267,506-614`, `internal/cli/headless.go:220-264`
    - **Fix:** Acquire/release `sess.Lock()` in TUI (including `OnSelectSession`); lock before `LoadSession` (or re-read after lock) in headless; guard shared `msgs`/`sess`/`usage` with a mutex and snapshot `msgs` into `AgentLoop` so aborts/errors never leave dangling user messages.
18. **`ClipCells` Corrupts ANSI Escapes in `CommandOutputWindow` & `JobsScreen`**
    - `internal/tui/palette.go:356-371`, `internal/tui/renderer.go:346-378`, `internal/tui/screens.go:636`
    - **Fix:** Make `ClipCells` ANSI-aware (skip CSI/OSC sequences with 0 cell cost, append `\x1b[0m` when clipped).
19. **Modal / InlineScreen Hardware Cursor Misplaced into Editor Box Below Modal**
    - `internal/tui/app.go:539-553`, `internal/tui/renderer.go:240-253`
    - **Fix:** Add `CursorInModal` / modal cursor offset handling in `ComposeDockFrame`.
20. **`/session` Hijacked by Sessions Picker; `/model` Splits OpenRouter IDs on `/`; `/attach` Unwired; `sessions logout` Typo**
    - `internal/tui/app.go:1129-1134`, `internal/cli/slash.go:233,389,735-754`, `internal/cli/commands.go:223,445,518`
    - **Fix:** Remove `"/session"` from `openSessionsPicker()` case; only split `/model` on `/` when prefix matches a known provider; wire `sctx.OnAttach` in `tui_run.go`; remove `"logout"` alias from `runSessionsCmd`; update `config` usage text (`show|get|set`) and `/effort` help text (`xhigh`).
21. **Unify Duplicated `providerAdapter` / `kernelAdapter` / `acpAdapter`**
    - `cmd/quartz/wiring.go` vs `internal/cli/adapters.go`
    - **Fix:** Extract one shared adapter package so `CostUSD`, `Reasoning`, `ReasoningDetails`, `Images`, `Attachments`, and `req.Stream` behave identically across TUI, headless, and email channel.

### P2
22. First-run onboarding: auto-open `LoginScreen` when no credentials exist instead of exiting with code 1 (`cmd/quartz/tui_run.go:154-158`).
23. Modal row width clipping & `CellWidth` alignment (`internal/tui/modals.go:229,258,273`); `SIGWINCH` shrink ghost lines (`renderer.go:420-439`); `wrapANSI` indentation/SGR preservation (`markdown.go:286-304`); unify `runeWidth` tables & rune-safe `firstLine`/`renderReplayText`; stop double-styling `statusLine`.
24. Gate `Home`/`End` on `editor.Text() == "" && MaxOffset() > 0` (`app.go:714-720`); run `DiscoverModels` async in goroutine (`app.go:625-628`); bounded `!cmd` output + timeout + pgid kill (`app.go:1344-1370`); wire `sctx.LLM` in `OnModelChange`, `CompactReserveTokens`/`KeepRecentTokens`, `os.UserHomeDir()` in `/helpers`, `os.MkdirAll` in `saveConfiguredTheme`, meta-only fast `ListSessionPickerOptions`, and headless multi-turn newline separation.

---

## Workstream 3 (`net-channels-acp-mcp`): Email Gateway, JMAP, MailboxProxy, ACP, MCP, Providers & Auth

### P0
25. **ACP Email Gateway Cross-Contaminates New Threads via Shared `"__default__"` Key**
    - `internal/acp/manager.go:313-329`, `cmd/quartz/wiring.go:464`
    - **Fix:** Generate a unique ephemeral key (or key by Quartz `sess.ID`) when `sessionID == ""`, then re-key once `res.SessionID` returns.

### P1
26. **Graceful Shutdown Permanently Drops In-Flight & Queued Emails (`status = 'error'`)**
    - `internal/channels/gateway.go:303-325,401-410`
    - **Fix:** Check `ctx.Err() != nil` before dequeuing in `runThreadWorker`; on `context.Canceled`, keep `inbound_messages.status = 'queued'` (resetting only `threads.status = 'idle'`).
27. **Duplicate Email Reply Window Between `SendReply` and `store.MarkProcessed`**
    - `internal/channels/gateway.go:437-455`
    - **Fix:** Commit `store.MarkProcessed` + `RecordOutbound` immediately after `SendReply` succeeds, before best-effort `transport.MarkProcessed` JMAP call.
28. **Mid-Turn `"stop"`/`"cancel"` (`ClassifyMidTurn`) Unused + `g.threads` Leak + Post-Download Size Check + Scratch Dir**
    - `internal/channels/gateway.go:108,292-360,506,650-662`
    - **Fix:** Store per-thread cancel func and call `ClassifyMidTurn` on inbound mail; evict idle `g.threads` entries; stat downloaded attachments against `MaxAttachmentBytes`; store scratch under `~/.quartz/scratch/` rather than `cfg.Cwd/.quartz_inbound/`.
29. **JMAP SSE Missing Idle Read Timeout + `VerifyTLS` Fail-Open Zero Value + Redirect/RFC6570/Body-Limit Bugs**
    - `internal/jmap/client.go:222-223,442,483,1138-1208,1699-1751`, `internal/jmap/parse.go:126-153`
    - **Fix:** Add idle read deadline (`2 * SSEPingSeconds`) on SSE stream; invert `VerifyTLS` to `InsecureSkipVerify` (or default `VerifyTLS` safely in `NewClient`); return error on >5 redirects; avoid double-encoding `{?type}`; bound `io.ReadAll` with `io.LimitReader`.
30. **MailboxProxy Data Races**
    - `internal/mailboxproxy/client.go:195-204`, `internal/mailboxproxy/server.go:260-275`
    - **Fix:** Guard `c.conn` under `c.mu` in `onEvent("closed")`; serialize `restoreFilterBridges` with `s.opMu`.
31. **MCP `ServerConfig.Cwd` Never Applied + Serial `ListAllTools` + Stdio `ctx.Done()` Deadlock & Reconnect Race**
    - `internal/mcp/client.go:196-238,297-318,539-560`, `internal/mcp/pool.go:108-151`, `cmd/quartz/{tui_run,wiring}.go`
    - **Fix:** Set `cmd.Dir = c.cfg.Cwd`; parallelize & cache `ListAllTools` (with mtime/TTL + `~/.quartz/mcp_cache.json`); avoid blocking `<-resCh` under `c.mu` on `ctx.Done()`; reset dead stdio state and retry once on EOF/`client is closed`; don't hold `c.mu` across HTTP `Do()`; handle legacy `"sse"` clearly.
32. **ACP Races & Subprocess Reaping**
    - `internal/acp/client.go:258-281,431-438,473-516,793-813`, `internal/acp/manager.go:314-322,434-452,861-880,933`
    - **Fix:** Guard `answerPermission` so `Cancel()` cannot cause double JSON-RPC reply; don't swallow `context.DeadlineExceeded` as success; add monotonic `idleGen` for idle timer; acquire `sessionLock` in `EnsureSession` and copy `Warnings` under `stateMu`; reap unexpected subprocess exits in waiter goroutine.
33. **Providers: Parallel Tool-Call Streaming Corruption, `o3`/`o4-mini` `max_completion_tokens`, SSE Idle Timeout, `DefaultProvider` Fallback**
    - `internal/providers/openai.go:73-75,164-195,322-415,568,591`, `internal/providers/registry.go:274-295`
    - **Fix:** Allocate new builder slot when `delta.ToolCall.ID` changes on same `index`; add `max_completion_tokens` fallback and `coerceErrorStatus` in `Complete()`; add `ResponseHeaderTimeout` + SSE idle read timeout + `ListModels` `LimitReader`; fall back to `r.settings.DefaultProvider` in `ResolveEffort`/`ResolveContextTokens`.
34. **`auth.json` Silently Wiped on Corruption + `LoadAll` TOCTOU Race**
    - `internal/auth/store.go:58-72,220-231`
    - **Fix:** Return unmarshal errors from `readRawLocked` (fail closed); re-read and re-scrub under `s.mu.Lock()` in `LoadAll`.

---

## Workstream 4 (`sudo-ops-pkg`): Sudo Broker/WebAuthn, Ops, Background, Install Script & Packaging

### P0
35. **`quartz channel systemd` Generates Broken Unit Files**
    - `internal/ops/systemd.go:85-88,132`
    - **Fix:** Emit `channel mailbox-proxy --allowed-uid ...` (not `channel proxy --name ...`), and pass `--transport mailbox-proxy` when `o.ProxySocket != ""`.

### P1
36. **Sudo Broker: `ctrl.sock` 30s Deadline Breaks `wait_enroll` + `req.sock` `0660` with Empty `ReqGroup` + `connSem` Starvation**
    - `internal/sudo/broker.go:73,1129-1140,1303,1341-1357,1376-1430`
    - **Fix:** Clear `SetReadDeadline` after `RecvJSONLine` on `ctrl.sock`; use `0o666` when `ReqGroup == ""` (peer UID still enforced via `PEERCRED`); separate `connSem` for `req.sock` vs `ctrl.sock`; add 2s grace timer on `<-pipesDone` after `SIGKILL`; don't overwrite `HOME` with `/` when `ExecCWD == "/"`.
37. **Sudo `SnapshotFileArguments` TOCTOU Hardening + `sendSMTP` Deadline + WebAuthn CBOR/RSA Bounds**
    - `internal/sudo/protocol.go:271-323`, `internal/sudo/notifier.go:424-468`, `internal/sudo/webauthn.go:113-124,259-270`
    - **Fix:** Reject or record "absent" sentinel for non-existent/broken-symlink non-root paths and parse `key=/path` args; set `conn.SetDeadline(30s)` in `sendSMTP`; reject CBOR uint64->int64 wraps and enforce `n.BitLen() <= 8192` & `e <= math.MaxInt32`.
38. **`internal/background` `Close()` Deadlock on `setsid` Grandchild + `sh` Fallback + Pruning**
    - `internal/background/manager.go:73-84,140-194,216,352-364`
    - **Fix:** Signal both `-pgid` and `pid` on `SIGKILL`, set `cmd.WaitDelay = 2*time.Second`, fall back from `bash` to `sh`, check `ctx.Err()` before spawn, prune completed jobs beyond cap, and fix UTF-8 tail slicing.
39. **`channel_doctor.go` SQLite `file:` URI + Transport Auto-Detect Precedence**
    - `internal/ops/channel_doctor.go:68-82,142-146`
    - **Fix:** Use `file:` URI with `url.PathEscape` / `_pragma=query_only(ON)`; check explicit `QUARTZ_CHANNEL_TRANSPORT` before inferring from `jmapURL`.
40. **`scripts/install-go.sh` Non-Atomic `ETXTBSY` & Termux SSH Detection**
    - `scripts/install-go.sh:17-28,77,97`
    - **Fix:** Stage to `.quartz.new.$$` + atomic `mv -f`; detect `/data/data/com.termux/files/usr/bin` even when env vars are stripped; guard `grep || true`.

### P2
41. `sudo_restart.go` Android guard, Linux socket-activated/broker-only handling, macOS `ctrl.sock` readiness poll (`internal/ops/sudo_restart.go`).
42. Multi-stage Go `Dockerfile` replacing Python 3.14 + `uv`; `Makefile` `LDFLAGS` version injection; `.github/workflows/release-go.yml` `workflow_dispatch` version fix; `.github/workflows/ci.yml` add `linux/arm64` smoke check.

---

## Workstream 5 (`docs-tests`): Embedded Docs Rewrite & Drift-Proof Verification

### P0 / P1
43. **Rewrite All 4 Embedded Docs for Go v2.x**
    - `README.md`, `docs/CHANNEL_MAINTENANCE.md`, `docs/STALWART_SETUP.md`, `docs/SECURITY_MODEL.md`
    - Remove all stale `uv`/`pip`/PyPI/`Python 3.14+`/`src/quartz`/`httpx`/`mcp-auth.json` references and non-existent commands (`quartz setup`, `quartz channel setup`, `quartz channel add-account`, `quartz sudo setup/enroll/uninstall`, `sudo-req`, `--send-test`, `--bind-current-session`).
    - Fix garbled duplicated lines & self-contradiction in `docs/SECURITY_MODEL.md:42-46`.
    - Document Go v2.x accurately: `scripts/install-go.sh`, GitHub Releases (`linux-amd64`, `linux-arm64`, `darwin-arm64`, `android-arm64`), `quartz docs`, `quartz config`, `quartz sessions`, `quartz mcp show`, `quartz acp doctor`, `quartz sudo restart`, and Go-native tools + `python` escape hatch.
44. **Update Parity & Automated Drift Tests**
    - Update `tests/parity/test_system_prompt_parity.py` (align with Go-native Option A prompt where intentionally upgraded above Python, while keeping strict regression locks on `AGENTS.md`/`CLAUDE.md` ancestor walk, compact `## Skills`, `## MCP Servers`, KV-cache-safe `## Environment`, `## Channel Mode`, `## Quartz Docs`, and `## Session`).
    - Add a Go unit test asserting that CLI subcommands referenced in embedded docs actually exist in `cmd/quartz`.
    - Run full `go vet ./...`, `go test -race ./...`, `uv run ruff check tests/parity`, and `make parity-test`.

---

## Execution Strategy (One-Shot `/swarm`)

The 5 workstreams above have **strictly disjoint file ownership** and can execute in parallel via 5 swarm workers (or 4 parallel workers + 1 final integration/docs/verification worker):
1. **`tools-core`**: `internal/tools/` (new), `internal/core/`, `internal/kernel/`
2. **`tui-cli`**: `internal/tui/`, `internal/cli/`, `cmd/quartz/{main,tui_run}.go`
3. **`net-channels`**: `internal/{channels,jmap,mailboxproxy,acp,mcp,providers,auth}/`, `cmd/quartz/wiring.go`
4. **`sudo-ops`**: `internal/{sudo,ops,background}/`, `scripts/install-go.sh`, `Makefile`, `Dockerfile`, `.github/workflows/`
5. **`docs-verify`**: `README.md`, `docs/{CHANNEL_MAINTENANCE,STALWART_SETUP,SECURITY_MODEL}.md`, `tests/parity/` (runs after or alongside, then full `go test -race ./...` + `make parity-test` + `v2.1.0` release).
