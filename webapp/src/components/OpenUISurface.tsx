// The library's own stylesheet rides with this module instead of `index.css`, so a
// Markdown-only reader neither downloads ~700 kB of component CSS nor pays for it
// on the first paint. Vite emits it as a dependency of this lazy chunk.
import "@openuidev/react-ui/styles/index.css";

import * as React from "react";
import {
  BuiltinActionType,
  Renderer,
  buildMessage,
  createLibrary,
  defineComponent,
  type ActionEvent,
} from "@openuidev/react-lang";
import { CodeBlock as OpenUICodeBlock, ThemeProvider, type Theme } from "@openuidev/react-ui";
import { openuiLibrary } from "@openuidev/react-ui/genui-lib";
import { AlertCircle, Check, Copy } from "lucide-react";

/**
 * Curated categorical palettes for OpenUI charts, replacing the library's
 * monochromatic blue ramp. Ordered so OpenUI's midpoint-outward distributor
 * picks Sky for single-series charts and distinct hues (Sky, Emerald, Amber,
 * Violet, Rose, ...) for multi-series / multi-category charts.
 */
export const OPENUI_DARK_CHART_PALETTE: readonly string[] = [
  "#818cf8", // Indigo
  "#2dd4bf", // Teal
  "#fb7185", // Rose
  "#34d399", // Emerald
  "#38bdf8", // Sky (midpoint: primary 1-series color)
  "#fbbf24", // Amber
  "#a78bfa", // Violet
  "#fb923c", // Orange
];

export const OPENUI_LIGHT_CHART_PALETTE: readonly string[] = [
  "#4f46e5", // Indigo
  "#0d9488", // Teal
  "#e11d48", // Rose
  "#059669", // Emerald
  "#0284c7", // Sky (midpoint: primary 1-series color)
  "#d97706", // Amber
  "#7c3aed", // Violet
  "#ea580c", // Orange
];

const OPENUI_LIGHT_THEME: Theme = {
  defaultChartPalette: [...OPENUI_LIGHT_CHART_PALETTE],
};

const OPENUI_DARK_THEME: Theme = {
  defaultChartPalette: [...OPENUI_DARK_CHART_PALETTE],
};

function readDocumentOpenUITheme(): "light" | "dark" {
  if (typeof document === "undefined") return "light";
  const root = document.documentElement;
  if (
    root.getAttribute("data-openui-theme") === "dark" ||
    root.getAttribute("data-theme") === "dark" ||
    root.classList.contains("dark")
  ) {
    return "dark";
  }
  return "light";
}

function useOpenUIThemeMode(): "light" | "dark" {
  const [mode, setMode] = React.useState<"light" | "dark">(readDocumentOpenUITheme);

  React.useEffect(() => {
    setMode(readDocumentOpenUITheme());
    if (typeof MutationObserver === "undefined") return;
    const root = document.documentElement;
    const observer = new MutationObserver(() => {
      setMode(readDocumentOpenUITheme());
    });
    observer.observe(root, {
      attributes: true,
      attributeFilter: ["data-openui-theme", "data-theme", "class"],
    });
    return () => observer.disconnect();
  }, []);

  return mode;
}

/**
 * Draws one openui-lang program as a live surface.
 *
 * This module is the only place the OpenUI renderer, its component library and
 * its action vocabulary appear, and it is loaded on demand (see
 * `AssistantRowView`): a Markdown-only reader never downloads the renderer, and
 * the dependency stays swappable behind one file.
 *
 * Everything here is a *port* of the proven Antigravity integration minus its ACP
 * plumbing. Nothing outside needs to know what an `ActionEvent` is: the two
 * built-in action kinds are translated into plain callbacks here, so the caller
 * deals in "a message to send" and "a URL to open".
 *
 * The two behaviours worth naming:
 *
 *   - `@ToAssistant(...)` on a form button arrives as `ContinueConversation`. It
 *     becomes the text of a normal user prompt, so the model continues the same
 *     quartz session instead of starting a new one.
 *   - `onStateUpdate` fires on every field change. The caller persists it and
 *     hands it back as `initialState`, so a re-render -- a toggle, a resize, a
 *     delta elsewhere in the transcript -- does not wipe what the user typed.
 */

export interface OpenUISurfaceProps {
  /** The openui-lang program, fences already stripped. */
  response: string;
  /** True while deltas are still arriving; partial trees render, not a blank. */
  isStreaming: boolean;
  /** Previously persisted form state, if any. */
  initialState?: Record<string, unknown> | undefined;
  /** A `@ToAssistant` submit: send this as the next user turn. */
  onContinueConversation: (message: string) => void;
  /** An `OpenUrl` action: open this link. */
  onOpenUrl: (url: string) => void;
  /** Form state changed; persist it so it survives a re-render. */
  onStateUpdate: (state: Record<string, unknown>) => void;
}

/**
 * Turn a renderer action into the user message sent back to the model.
 *
 * The message carries the human-readable summary the button stated, plus the form
 * values and any action context as JSON -- which is what the model needs to answer
 * "what did they submit, and what was on screen when they did it". A button with
 * no label still needs a message, so the empty summary line is dropped rather than
 * sent as whitespace.
 */
export function buildActionUserMessage(event: ActionEvent): string {
  const messageCtx: unknown[] = [`User clicked: ${event.humanFriendlyMessage}`];
  const actionContext = event.params?.["context"];
  if (event.formState || actionContext !== undefined) {
    messageCtx.push(event.formState ?? {});
  }
  if (actionContext !== undefined) {
    messageCtx.push(actionContext);
  }
  const built = buildMessage({ content: event.humanFriendlyMessage, context: messageCtx });
  return event.humanFriendlyMessage ? built : built.slice(built.indexOf("\n") + 1);
}

const COPY_SUCCESS_MS = 1600;
const COPY_ERROR_MS = 2200;

type CopyStatus = "idle" | "copied" | "error";

/**
 * Copy text using navigator.clipboard when available (HTTPS / localhost), and
 * fall back to a hidden textarea + document.execCommand("copy") for non-secure
 * HTTP origins such as Tailscale IPs or Android WebView.
 */
async function copyTextWithFallback(text: string): Promise<boolean> {
  const clipboard = typeof navigator === "undefined" ? undefined : navigator.clipboard;
  if (clipboard && typeof clipboard.writeText === "function") {
    try {
      await clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback.
    }
  }
  if (typeof document === "undefined" || typeof document.execCommand !== "function") {
    return false;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "0";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  textarea.setSelectionRange(0, text.length);
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  } finally {
    document.body.removeChild(textarea);
  }
  return ok;
}

/**
 * OpenUI's stock CodeBlock renders an opacity-0 secondary IconButton whose dark
 * text blends into vscDarkPlus and ignores clipboard errors. Wrap it with an
 * always-visible, high-contrast copy pill that reports Copied / Copy failed.
 */
function QuartzCodeBlock({
  language,
  codeString,
}: {
  language: string;
  codeString: string;
}): React.ReactElement {
  const [status, setStatus] = React.useState<CopyStatus>("idle");
  const timerRef = React.useRef<number | null>(null);

  React.useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  const scheduleReset = React.useCallback((delayMs: number) => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setStatus("idle");
    }, delayMs);
  }, []);

  const handleCopy = React.useCallback(async () => {
    const copied = await copyTextWithFallback(codeString);
    if (copied) {
      setStatus("copied");
      scheduleReset(COPY_SUCCESS_MS);
    } else {
      setStatus("error");
      scheduleReset(COPY_ERROR_MS);
    }
  }, [codeString, scheduleReset]);

  const buttonToneClass =
    status === "copied"
      ? "border-emerald-400/50 bg-emerald-950/95 text-emerald-200"
      : status === "error"
        ? "border-rose-400/50 bg-rose-950/95 text-rose-200"
        : "border-white/20 bg-zinc-800/90 text-zinc-100 hover:border-white/35 hover:bg-zinc-700 hover:text-white";

  const label = status === "copied" ? "Copied" : status === "error" ? "Copy failed" : "Copy";

  return (
    <div className="quartz-openui-code-block relative">
      <OpenUICodeBlock language={language} codeString={codeString} />
      <button
        type="button"
        onClick={handleCopy}
        data-testid="openui-copy-code"
        data-copy-status={status}
        className={`absolute right-2 top-2 z-10 flex cursor-pointer items-center gap-1 rounded-md border px-2 py-1 text-[0.6875rem] font-medium shadow-sm backdrop-blur-xs transition-colors duration-[var(--duration-feedback)] focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-sky-400 ${buttonToneClass}`}
      >
        {status === "copied" ? (
          <Check aria-hidden="true" className="size-3 shrink-0" />
        ) : status === "error" ? (
          <AlertCircle aria-hidden="true" className="size-3 shrink-0" />
        ) : (
          <Copy aria-hidden="true" className="size-3 shrink-0" />
        )}
        <span>{label}</span>
        <span className="sr-only"> code</span>
      </button>
      <span role="status" aria-live="polite" className="sr-only">
        {status === "copied"
          ? "Copied to clipboard."
          : status === "error"
            ? "Copy to clipboard failed."
            : ""}
      </span>
    </div>
  );
}

const origCodeBlock = openuiLibrary.components.CodeBlock;
const QuartzCodeBlockComponent = origCodeBlock
  ? (defineComponent({
      name: origCodeBlock.name,
      props: origCodeBlock.props,
      description: origCodeBlock.description,
      component: ({ props }) => (
        <QuartzCodeBlock
          language={String((props as Record<string, unknown>).language ?? "")}
          codeString={String((props as Record<string, unknown>).codeString ?? "")}
        />
      ),
    }) as unknown as typeof origCodeBlock)
  : undefined;

const quartzOpenuiLibrary = createLibrary({
  root: openuiLibrary.root,
  componentGroups: openuiLibrary.componentGroups,
  functions: Object.values(openuiLibrary.functions),
  actions: Object.values(openuiLibrary.actions) as Parameters<typeof createLibrary>[0]["actions"],
  components: Object.values(openuiLibrary.components).map((comp) =>
    comp.name === "CodeBlock" && QuartzCodeBlockComponent ? QuartzCodeBlockComponent : comp,
  ),
});

/** Minimum interval between OpenUI full-program re-parses while tokens stream. */
const STREAM_THROTTLE_MS = 80;

export const OpenUISurface = React.memo(function OpenUISurface({
  response,
  isStreaming,
  initialState,
  onContinueConversation,
  onOpenUrl,
  onStateUpdate,
}: OpenUISurfaceProps): React.ReactElement {
  const [renderedResponse, setRenderedResponse] = React.useState(response);
  const lastFlushRef = React.useRef<number>(Date.now());
  const timerRef = React.useRef<ReturnType<typeof setTimeout> | null>(null);

  React.useEffect(() => {
    if (!isStreaming) {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      lastFlushRef.current = Date.now();
      setRenderedResponse(response);
      return;
    }

    const elapsed = Date.now() - lastFlushRef.current;
    if (elapsed >= STREAM_THROTTLE_MS) {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
      lastFlushRef.current = Date.now();
      setRenderedResponse(response);
      return;
    }

    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
    }
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      lastFlushRef.current = Date.now();
      setRenderedResponse(response);
    }, STREAM_THROTTLE_MS - elapsed);

    return () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, [response, isStreaming]);

  const effectiveResponse = isStreaming ? renderedResponse : response;
  const themeMode = useOpenUIThemeMode();

  const handleAction = React.useCallback(
    (event: ActionEvent) => {
      if (event.type === BuiltinActionType.ContinueConversation) {
        onContinueConversation(buildActionUserMessage(event));
      } else if (event.type === BuiltinActionType.OpenUrl) {
        onOpenUrl(String(event.params?.["url"] ?? ""));
      }
    },
    [onContinueConversation, onOpenUrl],
  );

  return (
    <ThemeProvider
      mode={themeMode}
      lightTheme={OPENUI_LIGHT_THEME}
      darkTheme={OPENUI_DARK_THEME}
      cssSelector=".openui-surface"
    >
      <div
        className="openui-surface"
        data-testid="openui-surface"
        data-openui-theme-mode={themeMode}
      >
        <Renderer
          response={effectiveResponse}
          library={quartzOpenuiLibrary}
          isStreaming={isStreaming}
          onAction={handleAction}
          onStateUpdate={onStateUpdate}
          initialState={initialState}
        />
      </div>
    </ThemeProvider>
  );
});