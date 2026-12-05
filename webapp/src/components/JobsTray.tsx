import * as React from "react";
import { authFetch } from "../lib/authToken";
import { useJobActions, type GlobalJobItem } from "../lib/jobsApi";
import { apiUrl } from "../lib/serverUrl";
import { Button } from "@heroui/react";
import { Bot, Eye, MessageSquarePlus, RefreshCw, Send, Square, Terminal, X } from "lucide-react";

type JobItem = GlobalJobItem;

function formatElapsed(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
}

export function JobsTray({
  open,
  onClose,
  sessionId,
  bgCount,
}: {
  open: boolean;
  onClose: () => void;
  sessionId?: string;
  bgCount?: number;
}): React.ReactElement | null {
  const [jobs, setJobs] = React.useState<JobItem[]>([]);
  const [fetchedAt, setFetchedAt] = React.useState<number>(() => Date.now());
  const [now, setNow] = React.useState<number>(() => Date.now());
  const [loading, setLoading] = React.useState(false);
  const [steerOpenPid, setSteerOpenPid] = React.useState<string | null>(null);
  const [steerDrafts, setSteerDrafts] = React.useState<Record<string, string>>({});

  const load = React.useCallback(async () => {
    setLoading(true);
    try {
      const jobsPath = sessionId
        ? `/api/jobs?sessionId=${encodeURIComponent(sessionId)}`
        : "/api/jobs";
      const resp = await authFetch(apiUrl(jobsPath));
      if (!resp.ok) throw new Error("Failed to load jobs");
      const data = (await resp.json()) as { jobs?: JobItem[] };
      const ts = Date.now();
      setJobs(Array.isArray(data.jobs) ? data.jobs : []);
      setFetchedAt(ts);
      setNow(ts);
    } catch {
      setJobs([]);
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  const {
    tails,
    busyPid,
    killingPid,
    steeringPid,
    steerNotice,
    error,
    clearTails,
    fetchTail,
    toggleTail,
    killJob,
    steerJob,
  } = useJobActions(load, sessionId);

  React.useEffect(() => {
    if (open) {
      clearTails();
      setSteerOpenPid(null);
      void load();
    }
  }, [open, load, clearTails]);

  const prevBgCountRef = React.useRef(bgCount);
  React.useEffect(() => {
    if (prevBgCountRef.current === bgCount) return;
    prevBgCountRef.current = bgCount;
    if (open) {
      void load();
    }
  }, [open, bgCount, load]);

  React.useEffect(() => {
    if (!open || jobs.length === 0) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [open, jobs.length]);

  const openTailPids = React.useMemo(() => Object.keys(tails), [tails]);
  React.useEffect(() => {
    if (!open || openTailPids.length === 0) return;
    const id = window.setInterval(() => {
      for (const pid of openTailPids) {
        void fetchTail(pid, true);
      }
    }, 2500);
    return () => window.clearInterval(id);
  }, [open, openTailPids, fetchTail]);

  const sortedJobs = React.useMemo(() => {
    return [...jobs].sort((a, b) => {
      const aSub = a.kind === "subagent" ? 0 : 1;
      const bSub = b.kind === "subagent" ? 0 : 1;
      return aSub - bSub;
    });
  }, [jobs]);

  const subagentCount = React.useMemo(
    () => jobs.filter((j) => j.kind === "subagent").length,
    [jobs],
  );
  const shellCount = jobs.length - subagentCount;

  const submitSteer = React.useCallback(
    async (pid: string) => {
      const draft = (steerDrafts[pid] ?? "").trim();
      if (!draft) return;
      const ok = await steerJob(pid, draft);
      if (ok) {
        setSteerDrafts((prev) => ({ ...prev, [pid]: "" }));
        setSteerOpenPid(null);
      }
    },
    [steerDrafts, steerJob],
  );

  if (!open) return null;

  return (
    <div className="shrink-0 px-4 pb-1">
      <section
        role="region"
        aria-label="Background Jobs"
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.stopPropagation();
            if (steerOpenPid !== null) {
              setSteerOpenPid(null);
            } else {
              onClose();
            }
          }
        }}
        className="mx-auto w-full max-w-3xl overflow-hidden rounded-xl border border-border bg-surface shadow-lg"
      >
        <div className="flex items-center justify-between border-b border-separator px-3 py-2">
          <div className="flex items-center gap-2">
            <h2 className="text-xs font-semibold tracking-wide text-foreground">
              Subagents &amp; Jobs
            </h2>
            {subagentCount > 0 ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-accent/15 px-2 py-0.5 text-[10px] font-medium text-accent">
                <Bot aria-hidden="true" className="size-3" />
                {subagentCount} {subagentCount === 1 ? "subagent" : "subagents"}
              </span>
            ) : null}
            {shellCount > 0 ? (
              <span className="inline-flex items-center gap-1 rounded-full bg-default px-2 py-0.5 text-[10px] font-medium text-muted">
                <Terminal aria-hidden="true" className="size-3" />
                {shellCount} {shellCount === 1 ? "job" : "jobs"}
              </span>
            ) : null}
          </div>
          <div className="flex items-center gap-1">
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="Refresh background jobs"
              isDisabled={loading}
              onPress={() => void load()}
              className="size-6 min-w-6 text-muted hover:text-foreground"
            >
              <RefreshCw aria-hidden="true" className="size-3.5" />
            </Button>
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="Close background jobs"
              onPress={onClose}
              className="size-6 min-w-6 text-muted hover:text-foreground"
            >
              <X aria-hidden="true" className="size-3.5" />
            </Button>
          </div>
        </div>

        <div className="max-h-80 overflow-y-auto p-2.5">
          {error ? (
            <p
              role="alert"
              className="mb-2 rounded-md border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-xs text-danger"
            >
              {error}
            </p>
          ) : null}
          {loading && sortedJobs.length === 0 ? (
            <p className="px-1 py-2 text-xs text-muted">Loading jobs…</p>
          ) : sortedJobs.length === 0 ? (
            <p className="px-1 py-2 text-xs text-muted">No subagents or background jobs running.</p>
          ) : (
            <ul className="divide-y divide-separator rounded-lg border border-border">
              {sortedJobs.map((job) => {
                const pid = String(job.pid);
                const isSubagent = job.kind === "subagent";
                const tail = tails[pid];
                const showingTail = tail !== undefined;
                const showingSteer = steerOpenPid === pid;
                const draft = steerDrafts[pid] ?? "";
                const notice = steerNotice[pid];
                const steerCount = job.steerCount ?? 0;
                return (
                  <li key={pid} className="space-y-2 px-3 py-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span
                            className={
                              isSubagent
                                ? "inline-flex items-center gap-1 rounded-full bg-accent/15 px-1.5 py-0.5 text-[10px] font-semibold text-accent"
                                : "inline-flex items-center gap-1 rounded-full bg-default px-1.5 py-0.5 text-[10px] font-medium text-muted"
                            }
                          >
                            {isSubagent ? (
                              <Bot aria-hidden="true" className="size-2.5" />
                            ) : (
                              <Terminal aria-hidden="true" className="size-2.5" />
                            )}
                            {isSubagent ? "Subagent" : "Shell"}
                          </span>
                          <p className="text-xs font-medium tabular-nums text-foreground">
                            pid {pid} · {job.label} ·{" "}
                            {formatElapsed(job.elapsed_s + Math.max(0, (now - fetchedAt) / 1000))}
                          </p>
                          {steerCount > 0 ? (
                            <span className="rounded-full bg-success/15 px-1.5 py-0.5 text-[10px] font-medium text-success">
                              Steered ×{steerCount}
                            </span>
                          ) : null}
                        </div>
                        <p className="mt-0.5 truncate font-mono text-[11px] text-muted">
                          {job.command}
                        </p>
                        {job.lastSteer ? (
                          <p className="mt-0.5 truncate text-[11px] text-muted">
                            Last steer: <span className="text-foreground">{job.lastSteer}</span>
                          </p>
                        ) : null}
                        {notice ? (
                          <p className="mt-0.5 text-[11px] text-success">{notice}</p>
                        ) : null}
                      </div>
                      <div className="flex shrink-0 items-center gap-1.5">
                        {job.steerable ? (
                          <Button
                            size="sm"
                            variant={showingSteer ? "primary" : "outline"}
                            isDisabled={busyPid === pid}
                            onPress={() => setSteerOpenPid(showingSteer ? null : pid)}
                            className="h-7 text-xs"
                          >
                            <MessageSquarePlus aria-hidden="true" className="size-3" />
                            Steer
                          </Button>
                        ) : null}
                        <Button
                          size="sm"
                          variant="outline"
                          isDisabled={busyPid === pid}
                          onPress={() => void toggleTail(pid)}
                          className="h-7 text-xs"
                        >
                          <Eye aria-hidden="true" className="size-3" />
                          {showingTail ? "Hide Tail" : "View Tail"}
                        </Button>
                        <Button
                          size="sm"
                          variant="danger-soft"
                          isDisabled={busyPid === pid}
                          onPress={() => void killJob(pid)}
                          className="h-7 text-xs"
                        >
                          <Square aria-hidden="true" className="size-3" />
                          {killingPid === pid ? "Killing…" : "Kill"}
                        </Button>
                      </div>
                    </div>
                    {showingSteer ? (
                      <form
                        onSubmit={(event) => {
                          event.preventDefault();
                          void submitSteer(pid);
                        }}
                        className="flex items-center gap-1.5 rounded-lg border border-border bg-background p-1.5"
                      >
                        <input
                          type="text"
                          value={draft}
                          onChange={(event) =>
                            setSteerDrafts((prev) => ({ ...prev, [pid]: event.target.value }))
                          }
                          placeholder="Steer this subagent on its next turn…"
                          aria-label={`Steer subagent pid ${pid}`}
                          autoFocus
                          disabled={steeringPid === pid}
                          className="min-w-0 flex-1 bg-transparent px-2 py-1 text-xs text-foreground placeholder:text-muted focus:outline-none"
                        />
                        <Button
                          type="submit"
                          size="sm"
                          variant="primary"
                          isDisabled={steeringPid === pid || !draft.trim()}
                          className="h-7 text-xs"
                        >
                          <Send aria-hidden="true" className="size-3" />
                          {steeringPid === pid ? "Sending…" : "Send"}
                        </Button>
                      </form>
                    ) : null}
                    {showingTail ? (
                      <pre className="max-h-44 overflow-auto rounded-md border border-border bg-background p-2 font-mono text-xs whitespace-pre-wrap text-foreground">
                        {tail}
                      </pre>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </section>
    </div>
  );
}
