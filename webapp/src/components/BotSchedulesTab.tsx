import * as React from "react";
import { Button } from "@heroui/react";
import { Clock, Code2, Pause, Play, Plus, Trash2 } from "lucide-react";
import {
  createBotSchedule,
  deleteBotSchedule,
  fetchBotSchedules,
  runBotScheduleNow,
  updateBotSchedule,
  type BotScheduleItem,
} from "@/lib/botApi";

const SCHEDULE_PRESETS = [
  { label: "Every 30m", value: "every 30 minutes" },
  { label: "Hourly", value: "every hour" },
  { label: "Weekdays 9am", value: "every weekday at 9am" },
  { label: "Daily 9am", value: "daily at 9am" },
];

function formatTimestamp(ts: number | null): string {
  if (!ts) return "—";
  try {
    return new Date(ts * 1000).toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "—";
  }
}

export function BotSchedulesTab({
  botId,
  initialSchedules,
}: {
  botId?: string;
  initialSchedules?: BotScheduleItem[];
}): React.ReactElement {
  const [schedules, setSchedules] = React.useState<BotScheduleItem[]>(initialSchedules ?? []);
  const [loading, setLoading] = React.useState(!initialSchedules);
  const [name, setName] = React.useState("");
  const [scheduleText, setScheduleText] = React.useState("every weekday at 9am");
  const [prompt, setPrompt] = React.useState("");
  const [script, setScript] = React.useState("");
  const [creating, setCreating] = React.useState(false);
  const [busyId, setBusyId] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);

  const reload = React.useCallback(async () => {
    try {
      const items = await fetchBotSchedules(botId);
      setSchedules(items);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load schedules");
    } finally {
      setLoading(false);
    }
  }, [botId]);

  React.useEffect(() => {
    void reload();
  }, [reload]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !scheduleText.trim() || (!prompt.trim() && !script.trim())) return;
    setCreating(true);
    setError(null);
    setNotice(null);
    try {
      const created = await createBotSchedule(
        {
          name: name.trim(),
          scheduleText: scheduleText.trim(),
          prompt: prompt.trim(),
          script: script.trim(),
        },
        botId,
      );
      setSchedules((prev) => [...prev, created]);
      setName("");
      setPrompt("");
      setScript("");
      setNotice(`Scheduled "${created.name}" (${created.cron}).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create schedule");
    } finally {
      setCreating(false);
    }
  };

  const handleToggle = async (item: BotScheduleItem) => {
    setBusyId(item.id);
    setError(null);
    try {
      const updated = await updateBotSchedule(item.id, { enabled: !item.enabled }, botId);
      setSchedules((prev) => prev.map((s) => (s.id === item.id ? updated : s)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update schedule");
    } finally {
      setBusyId(null);
    }
  };

  const handleRunNow = async (item: BotScheduleItem) => {
    setBusyId(item.id);
    setError(null);
    setNotice(null);
    try {
      const updated = await runBotScheduleNow(item.id, botId);
      setSchedules((prev) => prev.map((s) => (s.id === item.id ? updated : s)));
      setNotice(
        updated.lastStatus === "skipped"
          ? `Check passed for "${item.name}" (0 tokens spent).`
          : `Started "${item.name}". A summary notification will be sent when done.`,
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run schedule");
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (item: BotScheduleItem) => {
    setBusyId(item.id);
    setError(null);
    try {
      await deleteBotSchedule(item.id, botId);
      setSchedules((prev) => prev.filter((s) => s.id !== item.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete schedule");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="space-y-4">
      <p className="text-xs text-muted">
        Schedule recurring checks or heartbeats in plain English. After each run, Quartz sends a
        short summary push notification when notifications are enabled.
      </p>

      {error ? (
        <div
          role="alert"
          className="rounded-lg border border-danger/40 bg-danger-soft px-3 py-2 text-xs text-danger"
        >
          {error}
        </div>
      ) : null}
      {notice ? (
        <div className="rounded-lg border border-success/40 bg-success-soft px-3 py-2 text-xs text-success">
          {notice}
        </div>
      ) : null}

      <form onSubmit={handleCreate} className="space-y-2.5 rounded-xl border border-border bg-surface p-3">
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <label className="block space-y-1">
            <span className="text-[11px] font-medium text-muted">Name</span>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Morning PR Check"
              className="w-full rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
            />
          </label>
          <label className="block space-y-1">
            <span className="text-[11px] font-medium text-muted">When (plain English or cron)</span>
            <input
              type="text"
              value={scheduleText}
              onChange={(e) => setScheduleText(e.target.value)}
              placeholder="every weekday at 9am"
              className="w-full rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
            />
          </label>
        </div>

        <div className="flex flex-wrap gap-1.5">
          {SCHEDULE_PRESETS.map((preset) => (
            <button
              key={preset.value}
              type="button"
              onClick={() => setScheduleText(preset.value)}
              className="cursor-pointer rounded-full border border-border bg-background px-2 py-0.5 text-[10px] font-medium text-muted hover:border-accent hover:text-foreground"
            >
              {preset.label}
            </button>
          ))}
        </div>

        <label className="block space-y-1">
          <span className="text-[11px] font-medium text-muted">
            Prompt <span className="font-normal">(optional if using a check script)</span>
          </span>
          <textarea
            rows={2}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="Check my open PRs and summarize anything needing attention."
            className="w-full resize-none rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
          />
        </label>

        <label className="block space-y-1">
          <span className="text-[11px] font-medium text-muted">
            Python Check Script{" "}
            <span className="font-normal">
              (optional — 0 tokens unless <code className="font-mono">trigger(...)</code> is called)
            </span>
          </span>
          <textarea
            rows={3}
            value={script}
            onChange={(e) => setScript(e.target.value)}
            placeholder={
              'res = run("gh run list --limit 1 --json conclusion")\nif "failure" in res.stdout:\n    trigger("CI failed — inspect logs and summarize.")'
            }
            spellCheck={false}
            className="w-full resize-y rounded-lg border border-border bg-background px-2.5 py-1.5 font-mono text-[11px] text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
          />
        </label>

        <div className="flex justify-end">
          <Button
            type="submit"
            size="sm"
            variant="primary"
            isDisabled={
              creating ||
              !name.trim() ||
              !scheduleText.trim() ||
              (!prompt.trim() && !script.trim())
            }
            className="h-7 text-xs"
          >
            <Plus aria-hidden="true" className="size-3.5" />
            {creating ? "Adding…" : "Add Schedule"}
          </Button>
        </div>
      </form>

      <div className="space-y-2">
        <h3 className="text-xs font-semibold text-foreground">
          Active &amp; Paused Schedules ({schedules.length})
        </h3>
        {loading ? (
          <p className="text-xs text-muted">Loading schedules…</p>
        ) : schedules.length === 0 ? (
          <p className="rounded-xl border border-dashed border-border p-3 text-center text-xs text-muted">
            No schedules yet. Add one above or ask your bot in chat.
          </p>
        ) : (
          <ul className="space-y-2">
            {schedules.map((item) => {
              const busy = busyId === item.id;
              return (
                <li
                  key={item.id}
                  className="space-y-1.5 rounded-xl border border-border bg-surface p-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs font-semibold text-foreground">{item.name}</span>
                        <span className="inline-flex items-center gap-1 rounded-full bg-accent/15 px-2 py-0.5 text-[10px] font-medium text-accent">
                          <Clock aria-hidden="true" className="size-2.5" />
                          {item.scheduleText}
                        </span>
                        <span className="font-mono text-[10px] text-muted">{item.cron}</span>
                        {item.script?.trim() ? (
                          <span className="inline-flex items-center gap-1 rounded-full bg-success/15 px-2 py-0.5 text-[10px] font-medium text-success">
                            <Code2 aria-hidden="true" className="size-2.5" />
                            0-token script
                          </span>
                        ) : null}
                        {item.lastStatus === "skipped" ? (
                          <span className="rounded-full bg-default px-1.5 py-0.5 text-[10px] font-medium text-muted">
                            Skipped · 0 tokens
                          </span>
                        ) : null}
                        {!item.enabled ? (
                          <span className="rounded-full bg-default px-1.5 py-0.5 text-[10px] text-muted">
                            Paused
                          </span>
                        ) : null}
                      </div>
                      {item.prompt ? <p className="mt-1 text-xs text-muted">{item.prompt}</p> : null}
                      {item.script?.trim() ? (
                        <pre className="mt-1 max-h-20 overflow-auto rounded-md border border-border/70 bg-background px-2 py-1 font-mono text-[10px] text-muted">
                          {item.script}
                        </pre>
                      ) : null}
                      <p className="mt-1 text-[11px] text-muted">
                        Next: <span className="text-foreground">{formatTimestamp(item.nextRunAt)}</span>
                        {item.lastRunAt ? (
                          <>
                            {" · "}Last:{" "}
                            <span className="text-foreground">
                              {formatTimestamp(item.lastRunAt)} ({item.lastStatus ?? "done"})
                            </span>
                          </>
                        ) : null}
                      </p>
                      {item.lastSummary ? (
                        <p className="mt-0.5 truncate text-[11px] text-muted">
                          Summary: <span className="text-foreground">{item.lastSummary}</span>
                        </p>
                      ) : null}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        size="sm"
                        variant="outline"
                        isDisabled={busy}
                        onPress={() => void handleRunNow(item)}
                        className="h-7 text-xs"
                      >
                        <Play aria-hidden="true" className="size-3" />
                        Run
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        isDisabled={busy}
                        onPress={() => void handleToggle(item)}
                        className="h-7 text-xs"
                      >
                        {item.enabled ? (
                          <>
                            <Pause aria-hidden="true" className="size-3" />
                            Pause
                          </>
                        ) : (
                          <>
                            <Play aria-hidden="true" className="size-3" />
                            Resume
                          </>
                        )}
                      </Button>
                      <Button
                        isIconOnly
                        size="sm"
                        variant="danger-soft"
                        aria-label={`Delete schedule ${item.name}`}
                        isDisabled={busy}
                        onPress={() => void handleDelete(item)}
                        className="size-7 min-w-7"
                      >
                        <Trash2 aria-hidden="true" className="size-3.5" />
                      </Button>
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </div>
  );
}
