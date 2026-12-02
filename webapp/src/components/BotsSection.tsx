import * as React from "react";
import { cn } from "@heroui/react";
import {
  Bot,
  ChevronDown,
  ChevronRight,
  History,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Save,
  SlidersHorizontal,
  Trash2,
} from "lucide-react";
import { fetchBotSnapshots, rollbackBotSnapshot } from "@/lib/botsApi";
import type { BotPatchPayload, BotSnapshot, BotSpec, BotWakeupRun } from "@/types/bots";

export interface BotsSectionProps {
  bots: readonly BotSpec[];
  runs?: readonly BotWakeupRun[];
  togglingIds?: ReadonlySet<string>;
  runningIds?: ReadonlySet<string>;
  toggleError?: string | null;
  onCreateBot: () => void;
  onOpenHistory?: () => void;
  onToggleBot: (id: string, enabled: boolean) => void;
  onPatchBot?: (id: string, payload: BotPatchPayload) => void | Promise<unknown>;
  onRunBot?: (id: string) => void;
  onDeleteBot: (id: string) => void;
  onLoadSnapshots?: (id: string) => Promise<BotSnapshot[]>;
  onRollbackSnapshot?: (id: string, snapshotId: number) => Promise<unknown>;
}

function parseCsvList(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseIntCsvList(raw: string): number[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isInteger(n));
}

function formatBotSubtitle(bot: BotSpec): string {
  const parts: string[] = [];
  const first = bot.wakeups.triggers[0];
  if (first) {
    if (first.type === "cron" && first.expression) {
      parts.push(`Cron · ${first.expression}`);
    } else {
      parts.push(first.type);
    }
  } else if (bot.wakeups.telegram.enabled) {
    parts.push("Telegram");
  } else {
    parts.push("Quartz");
  }
  if (bot.model.model) {
    parts.push(bot.model.model);
  }
  return parts.join(" · ");
}

function formatRelativeTime(epochSeconds: number): string {
  if (!epochSeconds) return "";
  const delta = Math.max(0, Math.floor(Date.now() / 1000 - epochSeconds));
  if (delta < 60) return "now";
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
  return `${Math.floor(delta / 86400)}d ago`;
}

interface BotControlsPanelProps {
  bot: BotSpec;
  onPatchBot?: (id: string, payload: BotPatchPayload) => void | Promise<unknown>;
  onLoadSnapshots?: (id: string) => Promise<BotSnapshot[]>;
  onRollbackSnapshot?: (id: string, snapshotId: number) => Promise<unknown>;
}

function BotControlsPanel({
  bot,
  onPatchBot,
  onLoadSnapshots,
  onRollbackSnapshot,
}: BotControlsPanelProps): React.ReactElement {
  const [skills, setSkills] = React.useState(() => bot.tools.allowed_skills.join(", "));
  const [mcps, setMcps] = React.useState(() => bot.tools.allowed_mcps.join(", "));
  const [telegramUsers, setTelegramUsers] = React.useState(() =>
    bot.wakeups.telegram.allowed_user_ids.join(", "),
  );
  const [allowedPaths, setAllowedPaths] = React.useState(() =>
    bot.workspace.allowed_paths.join(", "),
  );
  const [useWorktree, setUseWorktree] = React.useState(bot.workspace.use_worktree);
  const [autoAllow, setAutoAllow] = React.useState(() => bot.permissions.auto_allow.join(", "));
  const [requireApproval, setRequireApproval] = React.useState(() =>
    bot.permissions.require_approval.join(", "),
  );
  const [provider, setProvider] = React.useState(bot.model.provider ?? "");
  const [model, setModel] = React.useState(bot.model.model ?? "");
  const [effort, setEffort] = React.useState(bot.model.effort ?? "");
  const [saving, setSaving] = React.useState(false);
  const [statusMsg, setStatusMsg] = React.useState<string | null>(null);
  const [snapshots, setSnapshots] = React.useState<BotSnapshot[]>([]);
  const [loadingSnaps, setLoadingSnaps] = React.useState(false);
  const [rollingBackId, setRollingBackId] = React.useState<number | null>(null);

  React.useEffect(() => {
    setSkills(bot.tools.allowed_skills.join(", "));
    setMcps(bot.tools.allowed_mcps.join(", "));
    setTelegramUsers(bot.wakeups.telegram.allowed_user_ids.join(", "));
    setAllowedPaths(bot.workspace.allowed_paths.join(", "));
    setUseWorktree(bot.workspace.use_worktree);
    setAutoAllow(bot.permissions.auto_allow.join(", "));
    setRequireApproval(bot.permissions.require_approval.join(", "));
    setProvider(bot.model.provider ?? "");
    setModel(bot.model.model ?? "");
    setEffort(bot.model.effort ?? "");
  }, [bot]);

  const refreshSnapshots = React.useCallback(async () => {
    setLoadingSnaps(true);
    try {
      const loader = onLoadSnapshots ?? fetchBotSnapshots;
      const list = await loader(bot.id);
      setSnapshots(list);
    } catch {
      setSnapshots([]);
    } finally {
      setLoadingSnaps(false);
    }
  }, [bot.id, onLoadSnapshots]);

  React.useEffect(() => {
    void refreshSnapshots();
  }, [refreshSnapshots]);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!onPatchBot) return;
    setSaving(true);
    setStatusMsg(null);
    try {
      await onPatchBot(bot.id, {
        tools: {
          allowed_skills: parseCsvList(skills),
          allowed_mcps: parseCsvList(mcps),
        },
        wakeups: {
          ...bot.wakeups,
          telegram: {
            ...bot.wakeups.telegram,
            allowed_user_ids: parseIntCsvList(telegramUsers),
          },
        },
        workspace: {
          allowed_paths: parseCsvList(allowedPaths),
          use_worktree: useWorktree,
        },
        permissions: {
          auto_allow: parseCsvList(autoAllow),
          require_approval: parseCsvList(requireApproval),
        },
        model: {
          provider: provider.trim() || null,
          model: model.trim() || null,
          effort: effort.trim() || null,
        },
        reason: "user controls update",
      });
      setStatusMsg("Saved controls.");
      await refreshSnapshots();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Failed to save controls.");
    } finally {
      setSaving(false);
    }
  };

  const handleRollback = async (snapshotId: number) => {
    setRollingBackId(snapshotId);
    setStatusMsg(null);
    try {
      const rb = onRollbackSnapshot ?? rollbackBotSnapshot;
      await rb(bot.id, snapshotId);
      setStatusMsg(`Rolled back to snapshot #${snapshotId}.`);
      await refreshSnapshots();
    } catch (err) {
      setStatusMsg(err instanceof Error ? err.message : "Rollback failed.");
    } finally {
      setRollingBackId(null);
    }
  };

  return (
    <div
      data-testid={`bot-controls-${bot.id}`}
      className="mt-2 space-y-2.5 border-t border-separator/70 pt-2 text-[11px]"
    >
      <form onSubmit={handleSave} className="space-y-2">
        <div className="grid grid-cols-1 gap-1.5">
          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              Skills
            </span>
            <input
              type="text"
              aria-label={`Skills for ${bot.name}`}
              value={skills}
              onChange={(e) => setSkills(e.target.value)}
              placeholder="e.g. repo-audit, lint-fix"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              MCPs
            </span>
            <input
              type="text"
              aria-label={`MCPs for ${bot.name}`}
              value={mcps}
              onChange={(e) => setMcps(e.target.value)}
              placeholder="e.g. exa, github"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              Telegram Allowlist (User IDs)
            </span>
            <input
              type="text"
              aria-label={`Telegram allowlist for ${bot.name}`}
              value={telegramUsers}
              onChange={(e) => setTelegramUsers(e.target.value)}
              placeholder="e.g. 123456, 789012"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              Workspace Allowed Paths
            </span>
            <input
              type="text"
              aria-label={`Allowed paths for ${bot.name}`}
              value={allowedPaths}
              onChange={(e) => setAllowedPaths(e.target.value)}
              placeholder="/path/to/repo"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <label className="flex items-center gap-1.5 text-[11px] text-foreground">
            <input
              type="checkbox"
              aria-label={`Use worktree for ${bot.name}`}
              checked={useWorktree}
              onChange={(e) => setUseWorktree(e.target.checked)}
            />
            Use isolated git worktree
          </label>

          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              Auto-Allow Commands
            </span>
            <input
              type="text"
              aria-label={`Auto-allow for ${bot.name}`}
              value={autoAllow}
              onChange={(e) => setAutoAllow(e.target.value)}
              placeholder="git status, pytest"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <label className="block">
            <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
              Require Approval
            </span>
            <input
              type="text"
              aria-label={`Require approval for ${bot.name}`}
              value={requireApproval}
              onChange={(e) => setRequireApproval(e.target.value)}
              placeholder="git push, gh pr create"
              className="mt-0.5 w-full rounded border border-separator bg-background px-2 py-1 text-[11px] text-foreground"
            />
          </label>

          <div className="grid grid-cols-3 gap-1">
            <label className="block">
              <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
                Provider
              </span>
              <input
                type="text"
                aria-label={`Provider for ${bot.name}`}
                value={provider}
                onChange={(e) => setProvider(e.target.value)}
                placeholder="auto"
                className="mt-0.5 w-full rounded border border-separator bg-background px-1.5 py-1 text-[11px] text-foreground"
              />
            </label>
            <label className="block">
              <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
                Model
              </span>
              <input
                type="text"
                aria-label={`Model for ${bot.name}`}
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder="default"
                className="mt-0.5 w-full rounded border border-separator bg-background px-1.5 py-1 text-[11px] text-foreground"
              />
            </label>
            <label className="block">
              <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
                Effort
              </span>
              <input
                type="text"
                aria-label={`Effort for ${bot.name}`}
                value={effort}
                onChange={(e) => setEffort(e.target.value)}
                placeholder="medium"
                className="mt-0.5 w-full rounded border border-separator bg-background px-1.5 py-1 text-[11px] text-foreground"
              />
            </label>
          </div>
        </div>

        <div className="flex items-center justify-between gap-2 pt-1">
          {statusMsg ? <span className="truncate text-[10px] text-muted">{statusMsg}</span> : <span />}
          <button
            type="submit"
            disabled={saving || !onPatchBot}
            className="inline-flex cursor-pointer items-center gap-1 rounded bg-accent px-2 py-1 text-[11px] font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          >
            <Save aria-hidden="true" className="size-3" />
            {saving ? "Saving..." : "Save Controls"}
          </button>
        </div>
      </form>

      <div className="border-t border-separator/70 pt-2">
        <div className="mb-1 flex items-center justify-between">
          <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">
            Snapshots &amp; Rollback
          </span>
          {loadingSnaps ? <span className="text-[10px] text-muted">Loading...</span> : null}
        </div>
        {snapshots.length === 0 ? (
          <p className="text-[10px] text-muted">No snapshots recorded yet.</p>
        ) : (
          <ul className="space-y-1">
            {snapshots.slice(0, 5).map((snap) => (
              <li
                key={snap.id}
                className="flex items-center justify-between gap-2 rounded bg-background/60 px-1.5 py-1"
              >
                <div className="min-w-0 flex-1">
                  <span className="block truncate text-[10.5px] font-medium text-foreground">
                    #{snap.id} · {snap.reason}
                  </span>
                  <span className="block truncate text-[10px] text-muted">
                    by {snap.actor}
                  </span>
                </div>
                <button
                  type="button"
                  disabled={rollingBackId === snap.id}
                  onClick={() => void handleRollback(snap.id)}
                  aria-label={`Rollback ${bot.name} to snapshot #${snap.id}`}
                  className="inline-flex shrink-0 cursor-pointer items-center gap-1 rounded border border-separator px-1.5 py-0.5 text-[10px] font-medium text-foreground hover:bg-surface-secondary disabled:opacity-50"
                >
                  <RotateCcw aria-hidden="true" className="size-2.5" />
                  Rollback
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

export function BotsSection({
  bots,
  runs = [],
  togglingIds,
  runningIds,
  toggleError,
  onCreateBot,
  onOpenHistory,
  onToggleBot,
  onPatchBot,
  onRunBot,
  onDeleteBot,
  onLoadSnapshots,
  onRollbackSnapshot,
}: BotsSectionProps): React.ReactElement {
  const [openControlsId, setOpenControlsId] = React.useState<string | null>(null);
  const [expandedRuns, setExpandedRuns] = React.useState<Record<string, boolean>>({});

  const runsByBot = React.useMemo(() => {
    const map = new Map<string, BotWakeupRun[]>();
    for (const run of runs) {
      const list = map.get(run.bot_id) ?? [];
      list.push(run);
      map.set(run.bot_id, list);
    }
    return map;
  }, [runs]);

  return (
    <section aria-label="Bots" className="pb-2">
      <div className="flex h-7 items-center justify-between gap-2 px-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <Bot aria-hidden="true" className="size-3 shrink-0 text-muted" />
          <h2 className="min-w-0 truncate text-[11px] font-semibold uppercase tracking-wider text-foreground/90">
            Bots
          </h2>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {onOpenHistory ? (
            <button
              type="button"
              onClick={onOpenHistory}
              aria-label="Bots history"
              title="Bots history"
              className="inline-flex cursor-pointer items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-muted transition-colors hover:bg-surface-secondary hover:text-foreground"
            >
              <History aria-hidden="true" className="size-3" />
              History
            </button>
          ) : null}
          <button
            type="button"
            onClick={onCreateBot}
            className="inline-flex cursor-pointer items-center gap-1 rounded-md bg-accent-soft/45 px-2 py-1 text-[11px] font-medium text-accent transition-colors hover:bg-accent-soft/80"
          >
            <Plus aria-hidden="true" className="size-3" />
            Create Bot
          </button>
        </div>
      </div>

      {toggleError ? (
        <p role="alert" className="mt-1 px-2 text-[11px] text-danger-soft-foreground">
          {toggleError}
        </p>
      ) : null}

      {bots.length === 0 ? (
        <div className="mx-1 mt-2 flex flex-col items-center rounded-lg border border-dashed border-separator/80 bg-surface-secondary/25 px-3 py-6 text-center">
          <div className="mb-2 flex size-8 items-center justify-center rounded-full bg-surface-secondary text-muted">
            <Bot aria-hidden="true" className="size-4" />
          </div>
          <p className="text-xs font-medium text-foreground/90">No bots configured</p>
          <p className="mt-1 text-[11px] leading-relaxed text-muted">
            Launch Bot Creator to draft a scoped autonomous bot.
          </p>
        </div>
      ) : (
        <ul aria-label="Bots list" className="mt-1 space-y-1">
          {bots.map((bot) => {
            const isToggling = Boolean(togglingIds?.has(bot.id));
            const isRunning = Boolean(runningIds?.has(bot.id));
            const botRuns = runsByBot.get(bot.id) ?? [];
            const latestRun = botRuns[0];
            const controlsOpen = openControlsId === bot.id;
            const runsOpen = Boolean(expandedRuns[bot.id]);
            const subtitle = formatBotSubtitle(bot);
            const dotClass = !bot.enabled
              ? "bg-muted/50"
              : latestRun?.status === "error"
                ? "bg-danger"
                : latestRun?.status === "waiting_permission"
                  ? "bg-amber-500"
                  : latestRun?.status === "running" || isRunning
                    ? "bg-sky-500 motion-safe:animate-pulse"
                    : "bg-emerald-500";

            return (
              <li
                key={bot.id}
                className="rounded-md border border-separator/70 bg-surface-secondary/30 px-2 py-1.5 transition-colors hover:bg-surface-secondary/50"
              >
                <div className="group flex items-center gap-1.5">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1">
                      <span
                        aria-hidden="true"
                        className={cn("size-1.5 shrink-0 rounded-full", dotClass)}
                      />
                      {botRuns.length > 0 ? (
                        <button
                          type="button"
                          aria-expanded={runsOpen}
                          aria-label={`Toggle runs for ${bot.name}`}
                          onClick={() =>
                            setExpandedRuns((prev) => ({ ...prev, [bot.id]: !prev[bot.id] }))
                          }
                          className="flex min-w-0 flex-1 cursor-pointer items-center gap-1 rounded text-left"
                        >
                          {runsOpen ? (
                            <ChevronDown aria-hidden="true" className="size-3 shrink-0 text-muted" />
                          ) : (
                            <ChevronRight aria-hidden="true" className="size-3 shrink-0 text-muted" />
                          )}
                          <span className="min-w-0 truncate text-[12px] font-medium text-foreground">
                            {bot.name}
                          </span>
                        </button>
                      ) : (
                        <span className="min-w-0 truncate pl-0.5 text-[12px] font-medium text-foreground">
                          {bot.name}
                        </span>
                      )}
                      {latestRun ? (
                        <span className="shrink-0 text-[10px] tabular-nums text-meta">
                          {formatRelativeTime(latestRun.created_at)}
                        </span>
                      ) : null}
                    </div>
                    <span title={subtitle} className="block truncate pl-3 text-[10px] text-meta">
                      {subtitle}
                    </span>
                  </div>

                  <div className="flex shrink-0 items-center gap-0.5">
                    {onRunBot ? (
                      <button
                        type="button"
                        aria-label={`Run ${bot.name} now`}
                        title="Run bot now"
                        disabled={isRunning}
                        onClick={() => onRunBot(bot.id)}
                        className="flex size-5 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-surface-secondary hover:text-foreground disabled:opacity-50"
                      >
                        <Play aria-hidden="true" className="size-3" />
                      </button>
                    ) : null}

                    <button
                      type="button"
                      aria-label={bot.enabled ? `Pause ${bot.name}` : `Resume ${bot.name}`}
                      title={bot.enabled ? "Pause bot" : "Resume bot"}
                      disabled={isToggling}
                      onClick={() => onToggleBot(bot.id, !bot.enabled)}
                      className="flex size-5 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-surface-secondary hover:text-foreground disabled:opacity-50"
                    >
                      {bot.enabled ? (
                        <Pause aria-hidden="true" className="size-3" />
                      ) : (
                        <Play aria-hidden="true" className="size-3 text-emerald-500" />
                      )}
                    </button>

                    <button
                      type="button"
                      aria-label={`Controls for ${bot.name}`}
                      aria-expanded={controlsOpen}
                      title="Bot controls"
                      onClick={() => setOpenControlsId(controlsOpen ? null : bot.id)}
                      className={cn(
                        "flex size-5 cursor-pointer items-center justify-center rounded transition-colors hover:bg-surface-secondary hover:text-foreground",
                        controlsOpen ? "bg-accent-soft/50 text-accent" : "text-muted",
                      )}
                    >
                      <SlidersHorizontal aria-hidden="true" className="size-3" />
                    </button>

                    <button
                      type="button"
                      aria-label={`Delete ${bot.name}`}
                      title="Delete bot"
                      onClick={() => onDeleteBot(bot.id)}
                      className="flex size-5 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-danger-soft hover:text-danger-soft-foreground"
                    >
                      <Trash2 aria-hidden="true" className="size-3" />
                    </button>
                  </div>
                </div>

                {runsOpen && botRuns.length > 0 ? (
                  <ul className="mt-1.5 space-y-1 border-t border-separator/50 pt-1.5 pl-3">
                    {botRuns.slice(0, 5).map((run) => (
                      <li
                        key={run.run_id}
                        className="flex items-center justify-between gap-2 text-[10.5px] text-muted"
                      >
                        <span className="truncate">
                          [{run.status}] {run.summary || run.source}
                        </span>
                        <span className="shrink-0 tabular-nums">
                          {formatRelativeTime(run.created_at)}
                        </span>
                      </li>
                    ))}
                  </ul>
                ) : null}

                {controlsOpen ? (
                  <BotControlsPanel
                    bot={bot}
                    onPatchBot={onPatchBot}
                    onLoadSnapshots={onLoadSnapshots}
                    onRollbackSnapshot={onRollbackSnapshot}
                  />
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
