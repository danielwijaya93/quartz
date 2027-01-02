# ADR 0001: Stateless One-Shot Python Cells with Host-Managed Bash

- **Status**: Accepted

## Context

Coding agents frequently combine file inspection, targeted edits, and shell commands in a single tool call. A persistent stateful IPython kernel carries three costs:
- **Memory & drift**: long-lived kernels accumulate idle RAM, leaked globals, stale imports, and hard-to-reproduce state across turns and session resumes.
- **Heavy dependencies**: IPython/Jupyter kernels add startup latency and dependency weight.
- **Process lifecycle coupling**: killing or restarting a wedged Python cell also destroys any background shell jobs owned by that kernel process.

## Decision

Run each Python cell in a fresh, stateless CPython subprocess (`src/quartz/kernel/client.py`, `src/quartz/kernel/worker.py`) with a clean `__main__` namespace, stdlib auto-imports, built-in REPL helpers (`src/quartz/kernel/helpers/`), and `PyCF_ALLOW_TOP_LEVEL_AWAIT`.

Keep long-lived resources on the host process and expose them to cells over newline-delimited JSON RPC (`src/quartz/kernel/host_channel.py`, `host_rpc.py`):
- **Background shell jobs**: `HostBashManager` (`src/quartz/kernel/host_bash.py`) and `DetachedJobRegistry` (`detached_jobs.py`) own `spawn()` jobs (and back blocking `bash()` calls) so background work survives cell exit and session restarts.
- **MCP connections & cron**: `HostMCPProxy` and `HostCronManager` stay alive on the host rather than reconnecting per cell.
- **Low spawn latency**: Linux uses a fork-zygote (`src/quartz/kernel/zygote.py`, `SCM_RIGHTS` FD passing) for ~1-2 ms isolated cells; other platforms fall back to a single-slot `WarmWorkerPool` (`warm_pool.py`) with an idle TTL.

## Consequences

- **Zero idle kernel RAM** and deterministic, reproducible cells with no namespace drift or serialization/snapshot machinery.
- **Clean isolation**: interrupting or timing out a cell kills its process group without losing host-managed background `spawn()` jobs or MCP connections.
- **Trade-off**: Python variables do not persist across cells; callers persist cross-cell artifacts via files (e.g., the session scratch directory `QUARTZ_SCRATCH_DIR`) rather than in-memory globals.
