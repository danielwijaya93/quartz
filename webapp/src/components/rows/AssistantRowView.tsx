import * as React from "react";
import { Bot } from "lucide-react";
import { ErrorBoundary } from "../ErrorBoundary";
import { Markdown } from "../Markdown";
import { hasOpenUILangSyntax, stripOpenUIFences } from "@/lib/openui/lang-helpers";
import type { AssistantRow } from "@/lib/transcript";

/**
 * The renderer, in its own chunk.
 *
 * `@openuidev/react-lang` plus the whole component library is by far the largest
 * dependency in this app, and a reader who never turns Rich UI on should not pay
 * for it. `React.lazy` keeps it out of the initial bundle; the toggle is the only
 * thing that ever loads it.
 */
const OpenUISurface = React.lazy(() =>
  import("../OpenUISurface").then((module) => ({ default: module.OpenUISurface })),
);

export interface AssistantRowViewProps {
  row: AssistantRow;
  streaming: boolean;
  /** Draw openui-lang replies as surfaces instead of prose. */
  richUi: boolean;
  /** Send a message into the session (an OpenUI form submit lands here). */
  onPrompt: (text: string) => void;
  /** Persist a surface's form state onto the row. */
  onFormState: (id: string, state: Record<string, unknown>) => void;
  /**
   * Draw the `Quartz` speaker label above the text.
   *
   * Off inside a turn's tray: the answer carries the one label a turn gets, and a
   * label on every interim narration line would reintroduce the clutter the tray
   * exists to remove.
   */
  showSpeaker?: boolean;
}

/**
 * The answer: full reading width, no card, no gutter - just prose or a surface.
 *
 * Two renderers, one decision: if Rich UI is on *and* the text is an openui-lang
 * program, it is drawn with OpenUI; otherwise it is markdown, exactly as before.
 * The syntax check runs on fence-stripped text, because a model that wraps its
 * program in ```openui-lang has still produced a surface.
 */
export const AssistantRowView = React.memo(function AssistantRowView({
  row,
  streaming,
  richUi: _richUi,
  onPrompt,
  onFormState,
  showSpeaker = true,
}: AssistantRowViewProps): React.ReactElement {
  const cleaned = React.useMemo(
    () => stripOpenUIFences(row.text, streaming),
    [row.text, streaming],
  );
  const hasOpenUI = React.useMemo(() => hasOpenUILangSyntax(row.text), [row.text]);
  const [showSource, setShowSource] = React.useState(false);
  const isOpenUILang = hasOpenUI && !showSource;

  const handleContinue = React.useCallback(
    (message: string) => {
      if (message.trim() === "") return;
      onPrompt(message);
    },
    [onPrompt],
  );

  const handleOpenUrl = React.useCallback((url: string) => {
    if (url === "") return;
    window.open(url, "_blank", "noopener,noreferrer");
  }, []);

  const handleStateUpdate = React.useCallback(
    (state: Record<string, unknown>) => {
      onFormState(row.id, state);
    },
    [onFormState, row.id],
  );

  const rawFallback = (
    <pre className="whitespace-pre-wrap break-words rounded-lg border border-border bg-surface-secondary/50 p-3 font-mono text-xs text-foreground">
      {row.text}
    </pre>
  );
  const markdown = (
    <ErrorBoundary fallback={rawFallback} resetKey={streaming ? "streaming" : row.text}>
      <Markdown streaming={streaming}>{row.text}</Markdown>
    </ErrorBoundary>
  );

  const hasBotBadge = Boolean(showSpeaker && (row.botId || row.botName));

  return (
    <article className="group/assistant relative flex flex-col gap-1.5">
      {hasBotBadge ? (
        <div className="flex items-center gap-1.5">
          <span
            data-testid="bot-reply-badge"
            className="inline-flex items-center gap-1 rounded-full border border-accent/30 bg-accent-soft px-2 py-0.5 text-[11px] font-medium text-accent-soft-foreground"
          >
            <Bot aria-hidden="true" className="size-3 shrink-0" />
            <span>{row.botName || row.botId}</span>
            {row.botId && row.botName && row.botName !== row.botId ? (
              <span className="font-mono text-[10px] opacity-75">@{row.botId}</span>
            ) : null}
          </span>
        </div>
      ) : null}
      {showSpeaker && hasOpenUI && !streaming ? (
        <div className="flex justify-end">
          <button
            type="button"
            onClick={() => setShowSource((prev) => !prev)}
            className="cursor-pointer rounded px-1.5 py-0.5 text-[11px] font-normal text-meta opacity-0 transition-opacity group-hover/assistant:opacity-100 group-focus-within/assistant:opacity-100 focus-visible:opacity-100 hover:bg-surface-secondary hover:text-foreground focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
          >
            {showSource ? "View UI" : "View source"}
          </button>
        </div>
      ) : null}
      {isOpenUILang ? (
        <ErrorBoundary fallback={markdown} resetKey={streaming ? "streaming" : cleaned}>
          <React.Suspense fallback={<SurfacePending />}>
            <OpenUISurface
              response={cleaned}
              isStreaming={streaming}
              initialState={row.formState ?? undefined}
              onContinueConversation={handleContinue}
              onOpenUrl={handleOpenUrl}
              onStateUpdate={handleStateUpdate}
            />
          </React.Suspense>
        </ErrorBoundary>
      ) : (
        markdown
      )}
    </article>
  );
});

/** The renderer chunk is arriving. Text, not a spinner: it resolves in one frame. */
function SurfacePending(): React.ReactElement {
  return (
    <p role="status" aria-busy="true" className="text-sm text-muted">
      Drawing interface…
    </p>
  );
}
