import * as React from "react";
import { authFetch } from "./authToken";
import { apiUrl } from "./serverUrl";

export interface GlobalJobItem {
  pid: number | string;
  command: string;
  label: string;
  elapsed_s: number;
  kind?: "subagent" | "bash" | string;
  steerable?: boolean;
  steerCount?: number;
  lastSteer?: string | null;
  sessionId?: string;
  sessionTitle?: string;
}

function withSessionQuery(path: string, sessionId?: string): string {
  if (!sessionId) return apiUrl(path);
  const sep = path.includes("?") ? "&" : "?";
  return apiUrl(`${path}${sep}sessionId=${encodeURIComponent(sessionId)}`);
}

export async function fetchAllJobs(): Promise<GlobalJobItem[]> {
  try {
    const resp = await authFetch(apiUrl("/api/jobs?all=true"));
    if (!resp.ok) return [];
    const data = (await resp.json()) as { jobs?: GlobalJobItem[] };
    return Array.isArray(data.jobs) ? data.jobs : [];
  } catch {
    return [];
  }
}

export function useJobActions(onMutated?: () => void | Promise<void>, sessionId?: string) {
  const [tails, setTails] = React.useState<Record<string, string>>({});
  const [busyPid, setBusyPid] = React.useState<string | null>(null);
  const [killingPid, setKillingPid] = React.useState<string | null>(null);
  const [steeringPid, setSteeringPid] = React.useState<string | null>(null);
  const [steerNotice, setSteerNotice] = React.useState<Record<string, string>>({});
  const [error, setError] = React.useState<string | null>(null);

  const clearTails = React.useCallback(() => {
    setTails({});
    setSteerNotice({});
    setError(null);
  }, []);

  const fetchTail = React.useCallback(
    async (pid: string, silent = false): Promise<void> => {
      if (!silent) setBusyPid(pid);
      try {
        const resp = await authFetch(
          withSessionQuery(`/api/jobs/${encodeURIComponent(pid)}/tail`, sessionId),
        );
        if (!resp.ok) {
          setTails((prev) => ({ ...prev, [pid]: "(output tail unavailable)" }));
        } else {
          const data = (await resp.json()) as { tail?: string };
          const text = (data.tail ?? "").trim();
          setTails((prev) => ({ ...prev, [pid]: text || "(no output yet)" }));
        }
      } catch {
        setTails((prev) => ({ ...prev, [pid]: "(failed to load output tail)" }));
      } finally {
        if (!silent) setBusyPid(null);
      }
    },
    [sessionId],
  );

  const toggleTail = React.useCallback(
    async (pid: string): Promise<void> => {
      if (tails[pid] !== undefined) {
        setTails((prev) => {
          const next = { ...prev };
          delete next[pid];
          return next;
        });
        return;
      }
      await fetchTail(pid, false);
    },
    [tails, fetchTail],
  );

  const killJob = React.useCallback(
    async (pid: string): Promise<void> => {
      setBusyPid(pid);
      setKillingPid(pid);
      setError(null);
      try {
        const resp = await authFetch(
          withSessionQuery(`/api/jobs/${encodeURIComponent(pid)}/kill`, sessionId),
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}",
          },
        );
        if (!resp.ok) {
          let message = `Failed to kill job pid ${pid} (HTTP ${resp.status})`;
          try {
            const payload = (await resp.json()) as { error?: string };
            if (payload.error) message = payload.error;
          } catch {
            // Keep HTTP status fallback.
          }
          setError(message);
        }
        await onMutated?.();
      } catch {
        setError(`Failed to kill job pid ${pid}`);
      } finally {
        setKillingPid(null);
        setBusyPid(null);
      }
    },
    [onMutated, sessionId],
  );

  const steerJob = React.useCallback(
    async (pid: string, text: string): Promise<boolean> => {
      const cleaned = text.trim();
      if (!cleaned) return false;
      setBusyPid(pid);
      setSteeringPid(pid);
      setError(null);
      try {
        const resp = await authFetch(
          withSessionQuery(`/api/jobs/${encodeURIComponent(pid)}/steer`, sessionId),
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: cleaned }),
          },
        );
        if (!resp.ok) {
          let message = `Failed to steer job pid ${pid} (HTTP ${resp.status})`;
          try {
            const payload = (await resp.json()) as { error?: string };
            if (payload.error) message = payload.error;
          } catch {
            // Keep HTTP status fallback.
          }
          setError(message);
          return false;
        }
        setSteerNotice((prev) => ({ ...prev, [pid]: "Queued for next turn" }));
        await onMutated?.();
        return true;
      } catch {
        setError(`Failed to steer job pid ${pid}`);
        return false;
      } finally {
        setSteeringPid(null);
        setBusyPid(null);
      }
    },
    [onMutated, sessionId],
  );

  return {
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
  };
}
