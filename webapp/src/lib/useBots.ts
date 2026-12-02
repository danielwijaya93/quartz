import * as React from "react";
import {
  createBot,
  deleteBot,
  fetchBotRuns,
  fetchBots,
  rollbackBotSnapshot,
  runBotNow,
  toggleBot,
  updateBot,
} from "./botsApi";
import type { BotFormValues, BotRunRecord, BotSpec } from "@/types/bots";

export interface UseBotsResult {
  bots: BotSpec[];
  runs: BotRunRecord[];
  loading: boolean;
  togglingIds: ReadonlySet<string>;
  runningIds: ReadonlySet<string>;
  toggleError: string | null;
  reload: () => Promise<void>;
  reloadRuns: () => Promise<void>;
  create: (payload: BotFormValues) => Promise<void>;
  update: (id: string, payload: Partial<BotFormValues>) => Promise<void>;
  toggle: (id: string, enabled: boolean) => Promise<void>;
  runNow: (id: string) => Promise<void>;
  remove: (id: string) => Promise<void>;
  rollback: (botId: string, snapshotId: number) => Promise<BotSpec>;
}

async function loadRunsForBots(
  botList: readonly BotSpec[],
  signal?: AbortSignal,
): Promise<BotRunRecord[]> {
  if (botList.length === 0) return [];
  const perBot = await Promise.all(
    botList.map((b) => fetchBotRuns(b.id, 20, signal).catch(() => [])),
  );
  return perBot.flat().sort((a, b) => b.created_at - a.created_at);
}

export function useBots(): UseBotsResult {
  const [bots, setBots] = React.useState<BotSpec[]>([]);
  const [runs, setRuns] = React.useState<BotRunRecord[]>([]);
  const [loading, setLoading] = React.useState(true);
  const [togglingIds, setTogglingIds] = React.useState<Set<string>>(() => new Set());
  const [runningIds, setRunningIds] = React.useState<Set<string>>(() => new Set());
  const [toggleError, setToggleError] = React.useState<string | null>(null);
  const botsRef = React.useRef<BotSpec[]>([]);
  botsRef.current = bots;

  const reloadRuns = React.useCallback(async () => {
    try {
      const merged = await loadRunsForBots(botsRef.current);
      setRuns((prev) => {
        if (
          prev.length === merged.length &&
          prev.every(
            (r, i) =>
              r.run_id === merged[i]?.run_id &&
              r.status === merged[i]?.status &&
              r.finished_at === merged[i]?.finished_at,
          )
        ) {
          return prev;
        }
        return merged;
      });
    } catch {
      // Safe fallback if runs endpoint is unavailable.
    }
  }, []);

  const reload = React.useCallback(async () => {
    setLoading(true);
    try {
      const list = await fetchBots();
      setBots(list);
      const merged = await loadRunsForBots(list);
      setRuns(merged);
    } catch {
      setBots([]);
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    const controller = new AbortController();
    fetchBots(controller.signal)
      .then(async (list) => {
        if (controller.signal.aborted) return;
        setBots(list);
        const merged = await loadRunsForBots(list, controller.signal);
        if (!controller.signal.aborted) setRuns(merged);
      })
      .catch(() => {
        if (!controller.signal.aborted) setBots([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, []);

  const create = React.useCallback(async (payload: BotFormValues) => {
    const created = await createBot(payload);
    setBots((prev) => [...prev, created]);
  }, []);

  const update = React.useCallback(async (id: string, payload: Partial<BotFormValues>) => {
    const updated = await updateBot(id, payload);
    setBots((prev) => prev.map((b) => (b.id === id ? updated : b)));
  }, []);

  const toggle = React.useCallback(async (id: string, enabled: boolean) => {
    setToggleError(null);
    setTogglingIds((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
    try {
      const updated = await toggleBot(id, enabled);
      setBots((prev) => prev.map((b) => (b.id === id ? updated : b)));
    } catch (err) {
      setToggleError(err instanceof Error ? err.message : "Failed to toggle bot.");
    } finally {
      setTogglingIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
    }
  }, []);

  const runNow = React.useCallback(async (id: string) => {
    setToggleError(null);
    setRunningIds((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
    try {
      await runBotNow(id);
    } catch (err) {
      setToggleError(err instanceof Error ? err.message : "Failed to run bot.");
    } finally {
      setRunningIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
    }
  }, []);

  const remove = React.useCallback(async (id: string) => {
    await deleteBot(id);
    setBots((prev) => prev.filter((b) => b.id !== id));
    setRuns((prev) => prev.filter((r) => r.bot_id !== id));
  }, []);

  const rollback = React.useCallback(async (botId: string, snapshotId: number) => {
    const restored = await rollbackBotSnapshot(botId, snapshotId);
    setBots((prev) => prev.map((b) => (b.id === botId ? restored : b)));
    return restored;
  }, []);

  return React.useMemo(
    () => ({
      bots,
      runs,
      loading,
      togglingIds,
      runningIds,
      toggleError,
      reload,
      reloadRuns,
      create,
      update,
      toggle,
      runNow,
      remove,
      rollback,
    }),
    [
      bots,
      runs,
      loading,
      togglingIds,
      runningIds,
      toggleError,
      reload,
      reloadRuns,
      create,
      update,
      toggle,
      runNow,
      remove,
      rollback,
    ],
  );
}
