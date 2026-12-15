"""Model-facing per-step harness meter (step, context, tokens, cost)."""

from __future__ import annotations

from quartz.core.pricing import format_cost_usd

__all__ = [
    "METER_PREFIX",
    "METER_PROMPT_NOTE",
    "format_meter",
    "is_meter_text",
    "meter_message",
]

METER_PREFIX = "[harness] "

METER_PROMPT_NOTE = (
    "After each tool step the harness appends one `[harness]` line with the step number, "
    "current context size, and cumulative tokens and cost so far."
)


def is_meter_text(text: str) -> bool:
    """Return True if *text* is a harness-generated meter footer."""
    return text.startswith(METER_PREFIX)


def format_meter(
    *,
    step: int,
    context_tokens: int,
    max_context_tokens: int,
    total_input_tokens: int,
    total_cached_tokens: int,
    total_output_tokens: int,
    total_cost_usd: float | None,
) -> str:
    """Format the one-line model-facing status footer.

    Omits the USD cost segment when ``total_cost_usd`` is ``None`` (unknown model
    pricing and no provider-reported cost) so the model never sees a fabricated cost.
    """
    parts = [f"[harness] step {max(1, int(step))}"]
    ctx = max(0, int(context_tokens))
    if max_context_tokens > 0:
        parts.append(f"context {ctx:,} / {int(max_context_tokens):,} tokens")
    else:
        parts.append(f"context {ctx:,} tokens")
    parts.append(
        f"total in {max(0, int(total_input_tokens)):,} "
        f"(cached {max(0, int(total_cached_tokens)):,}) "
        f"out {max(0, int(total_output_tokens)):,}"
    )
    if total_cost_usd is not None:
        parts.append(format_cost_usd(total_cost_usd))
    return " | ".join(parts)


def meter_message(
    *,
    step: int,
    context_tokens: int,
    max_context_tokens: int,
    total_input_tokens: int,
    total_cached_tokens: int,
    total_output_tokens: int,
    total_cost_usd: float | None,
) -> dict[str, str]:
    """Build the user-role message carrying the per-step harness meter."""
    return {
        "role": "user",
        "content": format_meter(
            step=step,
            context_tokens=context_tokens,
            max_context_tokens=max_context_tokens,
            total_input_tokens=total_input_tokens,
            total_cached_tokens=total_cached_tokens,
            total_output_tokens=total_output_tokens,
            total_cost_usd=total_cost_usd,
        ),
    }
