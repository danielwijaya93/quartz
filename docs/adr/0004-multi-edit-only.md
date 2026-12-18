# ADR 0004: Multi-Edit-Only `edit()` File Helper

- **Status**: Accepted

## Context

File editing helpers often expose either a single-replacement `edit(path, old, new)` signature or two separate tools (`edit` and `multi_edit`). Both patterns have downsides for coding agents:
- **Single-edit APIs** force either multiple sequential calls (risking partial writes if a later edit fails) or sprawling single replacements that span large unchanged regions.
- **Dual APIs** duplicate tool surface area, prompt guidance, and validation logic while forcing the model to choose between two overlapping helpers.

## Decision

Expose a single `edit(path, edits)` helper in `src/quartz/kernel/helpers/fs.py` that always takes a non-empty list of `(old, new)` pairs—even for a single replacement (`edit(path, [(old, new)])`):
- **Matched against original text**: every `old` string is matched against the original file contents (not incrementally), must match uniquely (with a unique trailing-whitespace-insensitive fallback and CRLF/LF adaptation), and must not overlap any other edit's span.
- **All-or-nothing atomic write**: if any edit fails validation or overlaps, `ValueError` is raised with line-number / closest-match hints before touching disk; otherwise all spans are spliced in one pass and written via `_atomic_write()` (same-directory temp file, permission preservation, `fsync`, `os.replace`).
- **Immediate feedback**: returns a compact unified diff and runs `_check_python_source()` automatically on `.py` files.

## Consequences

- **One canonical editing contract**: eliminates tool-choice ambiguity and encourages batching all edits to a file into a single atomic call.
- **Safer failure mode**: partial/corrupted files cannot result from a mid-batch mismatch or overlap, and matching against the original file avoids order-dependent surprises.
- **Trade-off**: single-hunk edits require wrapping the pair in a 1-element list (`[(old, new)]`); passing a bare `(old, new)` tuple is explicitly rejected with a clear `TypeError` showing the expected form.
