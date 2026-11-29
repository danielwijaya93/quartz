import * as React from "react";
import { CornerDownRight } from "lucide-react";
import { extractOpenUIUserText } from "@/lib/openui/lang-helpers";
import type { SteeringRow } from "@/lib/transcript";

/**
 * The user interrupted a running turn with guidance.
 *
 * A quoted, left-ruled block: it must never be mistaken for assistant prose, and
 * a blockquote is exactly the shape that says "someone other than the assistant
 * said this".
 */
export function SteeringRowView({ row }: { row: SteeringRow }): React.ReactElement {
  const isPending = row.status === "pending";
  const isUndelivered = row.status === "undelivered";
  const label = isPending
    ? "Steering — waiting for current step…"
    : isUndelivered
      ? "Steering not delivered (turn ended)"
      : "You steered the turn";
  return (
    <figure
      className={
        isUndelivered
          ? "flex items-start gap-2 rounded-r-lg border-l-3 border-border bg-surface-secondary/70 px-3 py-2 opacity-75"
          : "flex items-start gap-2 rounded-r-lg border-l-3 border-accent bg-accent-soft px-3 py-2"
      }
    >
      <CornerDownRight
        aria-hidden="true"
        className={
          isUndelivered
            ? "mt-0.5 size-3.5 shrink-0 text-muted"
            : isPending
              ? "mt-0.5 size-3.5 shrink-0 animate-pulse text-accent"
              : "mt-0.5 size-3.5 shrink-0 text-accent"
        }
      />
      <blockquote className="min-w-0">
        <figcaption
          className={
            isUndelivered
              ? "text-xs font-medium text-muted"
              : "flex items-center gap-1.5 text-xs font-medium text-accent-soft-foreground"
          }
        >
          {isPending ? (
            <span className="size-1.5 shrink-0 animate-pulse rounded-full bg-accent" aria-hidden="true" />
          ) : null}
          <span>{label}</span>
        </figcaption>
        <p
          className={
            isUndelivered
              ? "mt-0.5 whitespace-pre-wrap text-sm text-muted"
              : "mt-0.5 whitespace-pre-wrap text-sm text-accent-soft-foreground"
          }
        >
          {extractOpenUIUserText(row.text)}
        </p>
      </blockquote>
    </figure>
  );
}
