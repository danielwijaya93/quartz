import * as React from "react";
import { Clock, CornerDownRight, Pencil, Send, Trash2, X } from "lucide-react";
import type { QueuedMessage } from "@/lib/transcript";

export function QueuedTray({
  items,
  turnRunning,
  onEdit,
  onRemove,
  onClear,
  onSendNow,
  onSteerNow,
}: {
  items: readonly QueuedMessage[];
  turnRunning: boolean;
  onEdit: (item: QueuedMessage) => void;
  onRemove: (id: string) => void;
  onClear?: () => void;
  onSendNow?: () => void;
  onSteerNow?: (id: string) => void;
}): React.ReactElement | null {
  if (items.length === 0) return null;

  return (
    <div
      className="rounded-xl border border-border/70 bg-surface-secondary/60 px-3 py-2 text-xs shadow-xs"
      aria-label="Queued messages"
    >
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-foreground">
          <Clock aria-hidden="true" className="size-3.5 text-accent" />
          <span>
            {turnRunning
              ? items.length === 1
                ? "Queued for next turn"
                : `Queued for next turn (${items.length} — will send together)`
              : items.length === 1
                ? "Queued message (paused)"
                : `Queued messages (${items.length} — paused)`}
          </span>
        </div>
        <div className="flex items-center gap-1.5">
          {!turnRunning && onSendNow ? (
            <button
              type="button"
              onClick={onSendNow}
              className="inline-flex cursor-pointer items-center gap-1 rounded-md bg-accent px-2 py-0.5 font-medium text-accent-foreground transition-opacity hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
            >
              <Send aria-hidden="true" className="size-3" />
              <span>Send now</span>
            </button>
          ) : null}
          {items.length > 1 && onClear ? (
            <button
              type="button"
              onClick={onClear}
              aria-label="Clear all queued messages"
              className="inline-flex cursor-pointer items-center gap-1 rounded-md px-1.5 py-0.5 text-muted transition-colors hover:bg-surface hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
            >
              <Trash2 aria-hidden="true" className="size-3" />
              <span>Clear</span>
            </button>
          ) : null}
        </div>
      </div>

      <ul className="space-y-1">
        {items.map((item) => (
          <li
            key={item.id}
            className="flex items-center justify-between gap-2 rounded-lg border border-border/50 bg-surface/80 px-2.5 py-1.5"
          >
            <div className="min-w-0 flex-1">
              <p className="truncate text-xs text-foreground">
                {item.text || "(image attachment)"}
              </p>
              {item.images.length > 0 ? (
                <span className="text-[11px] text-muted">
                  {item.images.length} {item.images.length === 1 ? "image" : "images"}
                </span>
              ) : null}
            </div>
            <div className="flex shrink-0 items-center gap-1">
              {turnRunning && onSteerNow && item.text.trim() !== "" ? (
                <button
                  type="button"
                  onClick={() => onSteerNow(item.id)}
                  title="Send now as steer"
                  aria-label="Send now as steer"
                  className="inline-flex cursor-pointer items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
                >
                  <CornerDownRight aria-hidden="true" className="size-3" />
                  <span>Steer</span>
                </button>
              ) : null}
              <button
                type="button"
                onClick={() => onEdit(item)}
                title="Edit in composer"
                aria-label="Edit queued message"
                className="inline-flex size-6 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
              >
                <Pencil aria-hidden="true" className="size-3" />
              </button>
              <button
                type="button"
                onClick={() => onRemove(item.id)}
                title="Remove from queue"
                aria-label="Remove queued message"
                className="inline-flex size-6 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-danger-soft hover:text-danger-soft-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
              >
                <X aria-hidden="true" className="size-3" />
              </button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
