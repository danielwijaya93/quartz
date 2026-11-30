import * as React from "react";
import { cn } from "@heroui/react";
import { ArrowUpDown, Columns2, X } from "lucide-react";
import type { ThreeTileOrientation, TileDescriptor } from "@/lib/tiling";

/**
 * Desktop 3-pane orientation toggle for HeaderBar (shown only when 3 panes are open).
 */
export function TileLayoutSwitcher({
  tiles,
  threeOrientation,
  onFlipThree,
}: {
  tiles: readonly TileDescriptor[];
  threeOrientation: ThreeTileOrientation;
  onFlipThree: () => void;
}): React.ReactElement | null {
  if (tiles.length !== 3) return null;

  return (
    <button
      type="button"
      onClick={onFlipThree}
      aria-label="Flip 3-tile horizontal pane position"
      title={
        threeOrientation === "top"
          ? "Move wide pane to bottom"
          : "Move wide pane to top"
      }
      className="inline-flex h-7 cursor-pointer items-center gap-1 rounded-md border border-border/80 bg-surface-secondary/40 px-2 text-[11px] font-medium text-muted transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:ring-1 focus-visible:ring-focus focus-visible:outline-none"
    >
      <ArrowUpDown aria-hidden="true" className="size-3" />
      <span className="hidden lg:inline">Flip</span>
    </button>
  );
}

/**
 * Dedicated secondary strip shown below HeaderBar on narrow/mobile viewports
 * whenever 2-4 tiles are open. Keeps the primary top bar spacious and uncluttered.
 */
export function MobileTileBar({
  tiles,
  focusedTileId,
  focusedTitle,
  canAdd,
  onFocusTile,
  onAddTile,
  onCloseTile,
}: {
  tiles: readonly TileDescriptor[];
  focusedTileId: string;
  focusedTitle: string;
  canAdd: boolean;
  onFocusTile: (tileId: string) => void;
  onAddTile: () => void;
  onCloseTile: (tileId: string) => void;
}): React.ReactElement | null {
  if (tiles.length <= 1) return null;

  return (
    <div
      role="region"
      aria-label="Mobile tile switcher"
      className="flex h-9 shrink-0 items-center gap-2 border-b border-separator/70 bg-surface/60 px-2.5"
    >
      <div
        role="group"
        aria-label="Open tiles"
        className="inline-flex shrink-0 items-center gap-0.5 rounded-lg border border-border bg-surface-secondary/60 p-0.5"
      >
        {tiles.map((tile, idx) => {
          const active = tile.id === focusedTileId;
          return (
            <button
              key={tile.id}
              type="button"
              onClick={() => onFocusTile(tile.id)}
              aria-pressed={active}
              aria-label={`Switch to tile ${idx + 1}`}
              className={cn(
                "inline-flex h-6 min-w-6 cursor-pointer items-center justify-center rounded-md px-1.5 text-[11px] font-semibold tabular-nums transition-colors focus-visible:ring-1 focus-visible:ring-focus focus-visible:outline-none",
                active
                  ? "bg-accent text-accent-foreground shadow-xs"
                  : "text-muted hover:text-foreground",
              )}
            >
              {idx + 1}
            </button>
          );
        })}
        {canAdd ? (
          <button
            type="button"
            onClick={onAddTile}
            aria-label="Open another tile"
            title="Open another tile (max 4)"
            className="inline-flex h-6 w-6 cursor-pointer items-center justify-center rounded-md text-muted hover:bg-surface hover:text-foreground"
          >
            <Columns2 aria-hidden="true" className="size-3" />
          </button>
        ) : null}
      </div>

      <span className="min-w-0 flex-1 truncate text-xs font-medium text-foreground/90" title={focusedTitle}>
        {focusedTitle}
      </span>

      <button
        type="button"
        onClick={() => onCloseTile(focusedTileId)}
        aria-label="Close active tile"
        title="Close this tile"
        className="inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted hover:bg-surface-secondary hover:text-foreground"
      >
        <X aria-hidden="true" className="size-3.5" />
      </button>
    </div>
  );
}
