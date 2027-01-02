# Sudo approval runbook

For privileged commands while away from the keyboard (mobile biometric approval via `sudo-req`).

## Default: synchronous client, detached

Run the *synchronous* call as a detached bash job and end the turn:

```python
spawn("sudo-req --reason '...' -- <abs-root-cmd>", timeout=600, detach=True)
```

- Tell the user approval is pending (window ~240s), then end your turn.
- The detached supervisor owns the blocking client; `[bash-done]` wakes the agent with exit code and output tail. No model-managed poll loop.
- Why sync-in-detached: the sync client blocks on the broker (240s approval + 120s exec; 420s IPC ceiling), so `timeout=600` is required — the 120s default would kill the approval wait.

## Rules

- Do not use `--async` + `--status` polling by default. Reserve it for when the agent must surface the `request_id`/URL itself.
- Do not block the turn awaiting a foreground sync call.
- Never spawn a second request in one turn — a missed window expires silently and the user gets no reply until it times out.
- Foreground sync `sudo-req` is allowed only when the user is present and waiting; then set timeouts in the order cell timeout > bash timeout > 420s.

## Verify

- `quartz sudo doctor` (broker/client health); `quartz-go sudo doctor` when sudo services restarted.
