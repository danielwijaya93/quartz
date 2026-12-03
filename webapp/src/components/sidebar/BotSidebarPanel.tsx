import * as React from "react";
import { Button, cn } from "@heroui/react";
import { Bot, Settings } from "lucide-react";
import { fetchBotState, type BotStateResponse } from "@/lib/botApi";
import { BotConfigModal } from "../BotConfigModal";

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
  const [botState, setBotState] = React.useState<BotStateResponse | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [configOpen, setConfigOpen] = React.useState(false);

  const load = React.useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const next = await fetchBotState();
      setBotState(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load bot");
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    void load();
  }, [load]);

  const isCurrent = botState !== null && currentSessionId === botState.config.sessionId;

  return (
    <section aria-label="Bots">
      <div className="flex h-7 items-center gap-1.5 px-1.5">
        <Bot aria-hidden="true" className="size-3 shrink-0 text-muted" />
        <h2 className="min-w-0 flex-1 truncate text-[11px] font-semibold uppercase tracking-wider text-foreground/90">
          Bots
        </h2>
      </div>

      {loading && botState === null ? (
        <p className="px-2 py-4 text-center text-xs text-muted">Loading bot…</p>
      ) : error !== null && botState === null ? (
        <div className="px-2 py-3 text-center text-xs text-danger">
          <p>{error}</p>
          <Button size="sm" variant="ghost" className="mt-1 h-6 text-xs" onPress={() => void load()}>
            Retry
          </Button>
        </div>
      ) : botState !== null ? (
        <div className="mt-1 space-y-1 px-0.5">
          <div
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
              <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-accent/15 text-accent">
                <Bot aria-hidden="true" className="size-4" />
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
              onPress={() => setConfigOpen(true)}
              className="size-7 min-w-7 rounded-md text-muted hover:text-foreground"
            >
              <Settings aria-hidden="true" className="size-3.5" />
            </Button>
          </div>
        </div>
      ) : null}

      <BotConfigModal
        open={configOpen}
        botState={botState}
        onClose={() => setConfigOpen(false)}
        onUpdated={(next) => setBotState(next)}
        onSelectSession={(sid) => {
          onSelectSession(sid);
          if (drawer) onClose();
        }}
      />
    </section>
  );
}
