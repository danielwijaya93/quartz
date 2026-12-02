import * as React from "react";
import { Button, Chip, cn } from "@heroui/react";
import { GitBranch, PanelLeft, RefreshCw } from "lucide-react";
import { SessionConfigControl } from "./SessionConfigControl";
import { WatcherControl, type WatcherConfigUpdate } from "./WatcherControl";
import type { ConnectionStatus } from "@/lib/connection";
import type { RichUiMode } from "@/lib/richUi";
import type { SessionMeta } from "@/lib/transcript";
import type { WatcherAction, WatcherState } from "@/protocol";

const STATUS_COPY: Record<
  ConnectionStatus,
  { label: string; color: "success" | "warning" | "danger" }
> = {
  connected: { label: "Connected", color: "success" },
  connecting: { label: "Connecting", color: "warning" },
  disconnected: { label: "Disconnected", color: "danger" },
};

/**
 * The app bar.
 */
export const HeaderBar = React.memo(function HeaderBar({
  session,
  status,
  richUiMode,
  onRichUiModeChange,
  onToggleSandbox,
  onSetProgressEvery,
  onSetBackgroundCheckEvery,
  turnRunning = false,
  sidebarOpen,
  onToggleSidebar,
  watcher,
  onConfigureWatcher,
  onWatcherAction,
  onOpenSettings,
  isGlobalView = false,
  onReconnect,
}: {
  session: SessionMeta;
  status: ConnectionStatus;
  richUiMode: RichUiMode;
  onRichUiModeChange: (mode: RichUiMode) => void;
  /** Toggles the OS sandbox for the current session. */
  onToggleSandbox?: () => void;
  /** Set or clear per-session progress_every (null inherits global). */
  onSetProgressEvery?: (value: number | null) => void;
  /** Set or clear per-session background_check_every (null inherits global). */
  onSetBackgroundCheckEvery?: (value: number | null) => void;
  /** Whether a turn is currently running (disables sandbox toggling). */
  turnRunning?: boolean;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
  watcher?: WatcherState | null;
  onConfigureWatcher?: (config: WatcherConfigUpdate) => void;
  onWatcherAction?: (action: WatcherAction) => void;
  onOpenSettings?: () => void;
  /** Hide session-specific controls when viewing global Settings or MCP Servers. */
  isGlobalView?: boolean;
  /** Trigger an immediate manual reconnect when disconnected. */
  onReconnect?: () => void;
}): React.ReactElement {
  const copy = STATUS_COPY[status];

  const dotClass =
    status === "connected"
      ? "bg-success/80"
      : status === "connecting"
        ? "bg-warning motion-safe:animate-pulse"
        : "bg-danger";

  return (
    <header className="relative z-30 shrink-0 border-b border-separator/70 bg-background/85 backdrop-blur">
      <div className="mx-auto flex w-full max-w-3xl items-center gap-1.5 px-2.5 py-2 sm:gap-2 sm:px-5">
        <Button
          isIconOnly
          size="sm"
          variant="ghost"
          aria-label={sidebarOpen ? "Hide the session sidebar" : "Show the session sidebar"}
          aria-expanded={sidebarOpen}
          onPress={onToggleSidebar}
        >
          <PanelLeft aria-hidden="true" className="size-4" />
        </Button>

        <div className="flex shrink-0 items-center gap-2">
          <span
            aria-hidden="true"
            title={copy.label}
            className={cn("size-2 rounded-full", dotClass)}
          />
          <span className="hidden text-sm font-semibold tracking-tight text-foreground sm:inline">
            Quartz
          </span>
        </div>

        <ul className="flex min-w-0 flex-1 items-center gap-1 overflow-hidden sm:gap-1.5">
          {!isGlobalView && session.gitBranch ? (
            <li className="flex min-w-0 shrink overflow-hidden sm:shrink-0">
              <Chip
                size="sm"
                variant="soft"
                color="default"
                title={`Git branch: ${session.gitBranch}`}
                aria-label={`Git branch ${session.gitBranch}`}
                className="max-w-full overflow-hidden bg-surface-secondary/50 sm:max-w-36"
              >
                <GitBranch aria-hidden="true" className="mr-1 size-3 shrink-0 text-muted" />
                <span className="truncate font-mono text-[11px] font-medium text-foreground/85">
                  {session.gitBranch}
                </span>
              </Chip>
            </li>
          ) : null}
        </ul>

        <div className="ml-auto flex shrink-0 items-center justify-end gap-2">
          <span role="status" aria-label={`Connection ${copy.label}`}>
            {status === "connected" ? (
              <span className="sr-only">{copy.label}</span>
            ) : status === "disconnected" && onReconnect ? (
              <button
                type="button"
                onClick={onReconnect}
                aria-label="Reconnect to Quartz"
                title="Click to reconnect"
                className="inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-full bg-danger/15 px-2.5 text-xs font-medium text-danger transition-colors hover:bg-danger/25 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
              >
                <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
                <span className="hidden md:inline">{copy.label}</span>
                <RefreshCw aria-hidden="true" className="size-3 shrink-0" />
              </button>
            ) : (
              <Chip size="sm" variant="soft" color={copy.color} className="h-7 text-xs font-medium">
                <span className="flex items-center gap-1.5">
                  <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
                  <span className="hidden md:inline">{copy.label}</span>
                </span>
              </Chip>
            )}
          </span>
          {!isGlobalView && watcher && onConfigureWatcher && onWatcherAction ? (
            <WatcherControl
              watcher={watcher}
              onConfigure={onConfigureWatcher}
              onAction={onWatcherAction}
              onOpenSettings={onOpenSettings}
            />
          ) : null}
          {!isGlobalView ? (
            <SessionConfigControl
              sandboxed={Boolean(session.sandboxed)}
              onToggleSandbox={onToggleSandbox}
              turnRunning={turnRunning}
              richUiMode={richUiMode}
              onRichUiModeChange={onRichUiModeChange}
              progressEvery={session.progressEvery ?? session.globalProgressEvery ?? 5}
              progressEveryOverride={session.progressEveryOverride ?? null}
              globalProgressEvery={session.globalProgressEvery ?? 5}
              onSetProgressEvery={onSetProgressEvery}
              backgroundCheckEvery={session.backgroundCheckEvery ?? session.globalBackgroundCheckEvery ?? 300}
              backgroundCheckEveryOverride={session.backgroundCheckEveryOverride ?? null}
              globalBackgroundCheckEvery={session.globalBackgroundCheckEvery ?? 300}
              onSetBackgroundCheckEvery={onSetBackgroundCheckEvery}
              watcher={watcher}
              onConfigureWatcher={onConfigureWatcher}
              onWatcherAction={onWatcherAction}
              onOpenSettings={onOpenSettings}
            />
          ) : null}
        </div>
      </div>
    </header>
  );
});
