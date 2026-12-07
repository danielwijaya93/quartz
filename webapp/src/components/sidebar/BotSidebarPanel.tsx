import * as React from "react";
import { Button, cn } from "@heroui/react";
import { Plus, Settings } from "lucide-react";
import { fetchBots, type BotStateResponse } from "@/lib/botApi";
const BotConfigModal = React.lazy(() =>
  import("../BotConfigModal").then((m) => ({ default: m.BotConfigModal })),
);

/** Stable identity so the modal's init effect does not re-run on every panel render. */
const EMPTY_LIST: string[] = [];

export interface BotSidebarPanelProps {
  currentSessionId: string;
  onSelectSession: (sessionId: string) => void;
  drawer: boolean;
  onClose: () => void;
}

export function BotSidebarPanel({
  currentSessionId,
  onSelectSession,
  drawer,
  onClose,
}: BotSidebarPanelProps): React.ReactElement {
  const [bots, setBots] = React.useState<BotStateResponse[]>([]);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [editingBot, setEditingBot] = React.useState<BotStateResponse | null>(null);
  const [createOpen, setCreateOpen] = React.useState(false);

  const load = React.useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const next = await fetchBots();
      setBots(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load bots");
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    void load();
  }, [load]);

  const handleUpdated = (next: BotStateResponse) => {
    setBots((prev) => {
      const idx = prev.findIndex((b) => b.config.id === next.config.id);
      if (idx >= 0) {
        const copy = [...prev];
        copy[idx] = next;
        return copy;
      }
      return [...prev, next];
    });
  };

  const handleDeleted = (botId: string) => {
    setBots((prev) => prev.filter((b) => b.config.id !== botId));
  };

  const sampleTools = bots[0];

  return (
    <section aria-label="Bots">
      <div className="flex h-7 items-center px-1.5">
        <h2 className="min-w-0 flex-1 truncate text-[11px] font-semibold uppercase tracking-wider text-foreground/90">
          Bots
        </h2>
        <Button
          isIconOnly
          size="sm"
          variant="ghost"
          aria-label="New bot"
          onPress={() => {
            setEditingBot(null);
            setCreateOpen(true);
          }}
          className="size-6 min-w-6 rounded-md text-muted hover:text-foreground"
        >
          <Plus aria-hidden="true" className="size-3.5" />
        </Button>
      </div>

      {loading && bots.length === 0 ? (
        <p className="px-2 py-4 text-center text-xs text-muted">Loading bots…</p>
      ) : error !== null && bots.length === 0 ? (
        <div className="px-2 py-3 text-center text-xs text-danger">
          <p>{error}</p>
          <Button size="sm" variant="ghost" className="mt-1 h-6 text-xs" onPress={() => void load()}>
            Retry
          </Button>
        </div>
      ) : bots.length === 0 ? (
        <div className="px-2 py-4 text-center text-xs text-muted">
          <p>No bots yet.</p>
          <Button
            size="sm"
            variant="ghost"
            className="mt-1 h-6 text-xs"
            onPress={() => {
              setEditingBot(null);
              setCreateOpen(true);
            }}
          >
            Create a bot
          </Button>
        </div>
      ) : (
        <div className="mt-1 space-y-1 px-0.5">
          {bots.map((botState) => {
            const isCurrent = currentSessionId === botState.config.sessionId;
            return (
              <div
                key={botState.config.id}
                className={cn(
                  "group flex items-center gap-1.5 rounded-lg border px-2 py-1.5 transition-colors",
                  isCurrent
                    ? "border-accent/40 bg-accent-soft text-accent"
                    : "border-transparent hover:bg-surface-secondary/70",
                )}
              >
                <button
                  type="button"
                  onClick={() => {
                    onSelectSession(botState.config.sessionId);
                    if (drawer) onClose();
                  }}
                  className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 text-left"
                >
                  <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-accent/15 text-xs font-semibold text-accent">
                    {botState.config.name.slice(0, 1).toUpperCase() || "B"}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-xs font-semibold text-foreground">
                      {botState.config.name}
                    </span>
                    <span className="block truncate text-[10px] text-muted">
                      @{botState.config.name} · Long-term chat
                    </span>
                  </span>
                </button>

                <Button
                  isIconOnly
                  size="sm"
                  variant="ghost"
                  aria-label={`Configure ${botState.config.name}`}
                  onPress={() => {
                    setCreateOpen(false);
                    setEditingBot(botState);
                  }}
                  className="size-7 min-w-7 rounded-md text-muted hover:text-foreground"
                >
                  <Settings aria-hidden="true" className="size-3.5" />
                </Button>
              </div>
            );
          })}
        </div>
      )}

      {createOpen || editingBot !== null ? (
        <React.Suspense fallback={null}>
          <BotConfigModal
            open={true}
            createMode={createOpen}
            botState={editingBot}
            availableMcps={sampleTools?.availableMcps ?? EMPTY_LIST}
            availableSkills={sampleTools?.availableSkills ?? EMPTY_LIST}
            onClose={() => {
              setCreateOpen(false);
              setEditingBot(null);
            }}
            onUpdated={handleUpdated}
            onDeleted={handleDeleted}
            onSelectSession={(sid) => {
              onSelectSession(sid);
              if (drawer) onClose();
            }}
          />
        </React.Suspense>
      ) : null}
    </section>
  );
}
