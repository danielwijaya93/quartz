import * as React from "react";
import { createPortal } from "react-dom";
import { cn } from "@heroui/react";
import { ExternalLink, History, RefreshCw, X } from "lucide-react";
import { fetchBotRuns } from "@/lib/botsApi";
import { QuartzSelect } from "./QuartzSelect";
import type { BotRunRecord, BotSpec } from "@/types/bots";

export interface BotsHistoryModalProps {
  open: boolean;
  bots: readonly BotSpec[];
  initialBotId?: string;
  onClose: () => void;
  onOpenSession: (sessionId: string) => void;
  onRestoreBot?: (id: string) => Promise<unknown>;
}

const STATUS_STYLES: Record<string, string> = {
  ok: "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400",
  running: "bg-sky-500/15 text-sky-600 dark:text-sky-400",
  waiting_permission: "bg-amber-500/15 text-amber-600 dark:text-amber-400",
  error: "bg-danger-soft text-danger-soft-foreground",
  cancelled: "bg-surface-secondary text-muted",
  quiet_noop: "bg-surface-secondary text-muted",
};

const STATUS_LABELS: Record<string, string> = {
  ok: "Success",
  running: "Running",
  waiting_permission: "Needs approval",
  error: "Error",
  cancelled: "Cancelled",
  quiet_noop: "Quiet (NO_OP)",
};

function formatDateTime(epochSeconds: number | null): string {
  if (!epochSeconds) return "—";
  try {
    return new Date(epochSeconds * 1000).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

function formatDuration(startSec: number, endSec: number | null): string {
  if (!endSec || endSec < startSec) return "—";
  const ms = Math.round((endSec - startSec) * 1000);
  if (ms < 1000) return `${ms}ms`;
  const secs = ms / 1000;
  if (secs < 60) return `${secs.toFixed(1)}s`;
  const mins = Math.floor(secs / 60);
  const rem = Math.round(secs % 60);
  return `${mins}m ${rem}s`;
}

export function BotsHistoryModal({
  open,
  bots,
  initialBotId,
  onClose,
  onOpenSession,
}: BotsHistoryModalProps): React.ReactPortal | null {
  const [selectedBotId, setSelectedBotId] = React.useState<string>(
    initialBotId ?? bots[0]?.id ?? "",
  );
  const [runs, setRuns] = React.useState<BotRunRecord[]>([]);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setSelectedBotId((prev) => initialBotId ?? (prev || bots[0]?.id || ""));
  }, [open, initialBotId, bots]);

  const loadRuns = React.useCallback(async () => {
    if (!selectedBotId) {
      setRuns([]);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const data = await fetchBotRuns(selectedBotId, 50);
      setRuns(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load bot runs");
    } finally {
      setLoading(false);
    }
  }, [selectedBotId]);

  React.useEffect(() => {
    if (!open) return;
    void loadRuns();
  }, [open, loadRuns]);

  React.useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const botOptions = bots.map((b) => ({ value: b.id, label: b.name || b.id }));
  const botNameById = new Map(bots.map((b) => [b.id, b.name || b.id]));

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="bots-history-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[85vh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-separator bg-surface shadow-2xl">
        <div className="flex items-center justify-between border-b border-separator px-5 py-3.5">
          <div className="flex items-center gap-2">
            <History className="h-4 w-4 text-accent" />
            <h2 id="bots-history-title" className="text-sm font-semibold text-foreground">
              Bot Wake-up History
            </h2>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void loadRuns()}
              disabled={loading}
              aria-label="Refresh history"
              className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted transition-colors hover:bg-surface-secondary hover:text-foreground disabled:opacity-50"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close"
              className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted transition-colors hover:bg-surface-secondary hover:text-foreground"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="flex items-center justify-between border-b border-separator/70 px-5 py-2.5">
          <div className="w-56">
            <QuartzSelect
              aria-label="Filter by bot"
              value={selectedBotId}
              options={botOptions}
              onChange={(val) => setSelectedBotId(val)}
            />
          </div>
          <span className="text-xs text-muted">{runs.length} wake-ups</span>
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-3">
          {error ? (
            <div className="rounded-lg bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground">
              {error}
            </div>
          ) : loading && runs.length === 0 ? (
            <p className="py-8 text-center text-xs text-muted">Loading wake-up runs…</p>
          ) : runs.length === 0 ? (
            <p className="py-8 text-center text-xs text-muted">No wake-up runs recorded yet.</p>
          ) : (
            <div className="space-y-2">
              {runs.map((run) => {
                const statusClass =
                  STATUS_STYLES[run.status] ?? "bg-surface-secondary text-muted";
                const statusLabel = STATUS_LABELS[run.status] ?? run.status;
                return (
                  <div
                    key={run.run_id}
                    className="rounded-lg border border-separator/70 bg-surface-secondary/30 px-3 py-2.5"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="truncate text-xs font-medium text-foreground">
                          {botNameById.get(run.bot_id) ?? run.bot_id}
                        </span>
                        <span
                          className={cn(
                            "rounded-full px-2 py-0.5 text-[10px] font-medium",
                            statusClass,
                          )}
                        >
                          {statusLabel}
                        </span>
                        <span className="text-[11px] text-muted">
                          {run.source} · {run.trust_level}
                        </span>
                      </div>
                      <div className="flex items-center gap-2 shrink-0">
                        <span className="text-[11px] text-muted">
                          {formatDuration(run.created_at, run.finished_at)}
                        </span>
                        {run.session_id ? (
                          <button
                            type="button"
                            onClick={() => {
                              onOpenSession(run.session_id!);
                              onClose();
                            }}
                            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-accent hover:bg-accent/10"
                          >
                            <ExternalLink className="h-3 w-3" />
                            Open
                          </button>
                        ) : null}
                      </div>
                    </div>
                    <p className="mt-1 text-[11px] text-muted">
                      {formatDateTime(run.created_at)}
                      {run.sender ? ` · from ${run.sender}` : ""}
                    </p>
                    {run.summary ? (
                      <p className="mt-1.5 text-xs text-foreground/90 whitespace-pre-wrap">
                        {run.summary}
                      </p>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
