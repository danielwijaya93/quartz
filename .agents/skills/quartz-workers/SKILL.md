---
name: quartz-workers
description: Parallel worker and git worktree orchestration workflow for Quartz. Load when delegating implementation subtasks to parallel quartz -p workers in git worktrees.
---

# Quartz Parallel Worker & Worktree Workflow

1. Create worktree: `git worktree add -b <branch> .worktrees/<branch> main`.
2. Write self-contained brief (start with `YOU ARE A WORKER. YOU IMPLEMENT. YOU DO NOT ORCHESTRATE.`, forbid sub-workers/polling) and launch via `launch_worker(prompt_file, cwd, session_id, provider=..., model=..., effort=...)` or `bash()` with direct venv Python (no `uv` rebuild, use absolute prompt path, never `.resolve()` the venv python symlink):
   `cd /abs/path/.worktrees/<branch> && PYTHONPATH=/abs/path/.worktrees/<branch>/src /abs/path/.venv/bin/python -m quartz -p "$(cat /abs/path/.worktrees/.worker-prompt-<name>.md)" --cwd . --provider google --model gemini-4-hydrogen --effort medium`
3. Do not poll; wait for `[bash-done]`. Workers stop at lint/typecheck/tests/build and **never** verify UI. Clean up with `git worktree remove .worktrees/<branch>`.
