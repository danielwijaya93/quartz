import * as React from "react";
import { Button } from "@heroui/react";
import { FileText, RotateCcw, Save } from "lucide-react";
import { apiUrl } from "../lib/serverUrl";
import { authFetch } from "../lib/authToken";

interface GlobalAgentsResponse {
  content: string;
  path: string;
  exists: boolean;
  refreshedSessions?: number;
  error?: string;
}

export function GlobalAgentsCard(): React.ReactElement {
  const [savedContent, setSavedContent] = React.useState("");
  const [draft, setDraft] = React.useState("");
  const [filePath, setFilePath] = React.useState("~/.quartz/AGENTS.md");
  const [exists, setExists] = React.useState(true);
  const [loading, setLoading] = React.useState(true);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);

  const isDirty = draft !== savedContent;

  const load = React.useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await authFetch(apiUrl("/api/settings/agents-md"));
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const payload = (await res.json()) as Partial<GlobalAgentsResponse>;
      const content = typeof payload.content === "string" ? payload.content : "";
      setSavedContent(content);
      setDraft(content);
      if (typeof payload.path === "string" && payload.path) {
        setFilePath(payload.path);
      }
      setExists(payload.exists ?? Boolean(content));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load global AGENTS.md");
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    void load();
  }, [load]);

  const handleSave = React.useCallback(async () => {
    if (saving || !isDirty) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const res = await authFetch(apiUrl("/api/settings/agents-md"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: draft }),
      });
      const payload = (await res.json()) as Partial<GlobalAgentsResponse>;
      if (!res.ok) {
        throw new Error(payload.error || `HTTP ${res.status}`);
      }
      const nextContent = typeof payload.content === "string" ? payload.content : draft;
      setSavedContent(nextContent);
      setDraft(nextContent);
      if (typeof payload.path === "string" && payload.path) {
        setFilePath(payload.path);
      }
      setExists(true);
      const refreshed = payload.refreshedSessions ?? 0;
      setNotice(
        refreshed > 0
          ? `Saved and refreshed ${refreshed} active ${refreshed === 1 ? "session" : "sessions"}.`
          : "Saved global AGENTS.md.",
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save global AGENTS.md");
    } finally {
      setSaving(false);
    }
  }, [draft, isDirty, saving]);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      void handleSave();
    }
  };

  return (
    <section
      aria-label="Global AGENTS.md"
      className="rounded-xl border border-border bg-surface/50 px-4 py-3"
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
        <div className="flex items-center gap-1.5">
          <FileText aria-hidden="true" className="size-3.5 text-muted" />
          <h2 className="text-xs font-semibold uppercase tracking-wide text-muted">
            Global AGENTS.md
          </h2>
          {isDirty ? (
            <span className="rounded-full bg-warning/15 px-2 py-0.5 text-[11px] font-medium text-warning">
              Unsaved changes
            </span>
          ) : null}
        </div>
        <span className="truncate font-mono text-[11px] text-muted" title={filePath}>
          {filePath}
        </span>
      </div>

      <p className="mb-3 text-xs text-muted">
        Global instructions applied across all sessions and projects. Saving refreshes open sessions for your next message.
        {!loading && !exists ? " File does not exist yet — saving will create it." : ""}
      </p>

      {error ? (
        <div
          role="alert"
          className="mb-3 rounded-lg border border-danger/30 bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground"
        >
          {error}
        </div>
      ) : null}

      {notice ? (
        <div
          role="status"
          className="mb-3 rounded-lg border border-success/30 bg-success-soft px-3 py-2 text-xs text-success-soft-foreground"
        >
          {notice}
        </div>
      ) : null}

      <textarea
        aria-label="Global AGENTS.md content"
        value={draft}
        onChange={(e) => {
          setDraft(e.target.value);
          if (notice) setNotice(null);
        }}
        onKeyDown={handleKeyDown}
        disabled={loading || saving}
        rows={12}
        placeholder={loading ? "Loading global AGENTS.md…" : "Add your global instructions for Quartz…"}
        className="w-full resize-y rounded-lg border border-border bg-surface-secondary/70 p-3 font-mono text-xs leading-relaxed text-foreground placeholder:text-muted/70 focus:border-accent focus:outline-none disabled:opacity-60"
      />

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <span className="text-[11px] text-muted">
          {draft.length.toLocaleString()} chars · Ctrl/Cmd+S to save
        </span>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            isDisabled={loading || saving || !isDirty}
            onPress={() => {
              setDraft(savedContent);
              setError(null);
              setNotice(null);
            }}
          >
            <RotateCcw aria-hidden="true" className="size-3.5" />
            Revert
          </Button>
          <Button
            type="button"
            size="sm"
            variant="primary"
            isDisabled={loading || saving || !isDirty}
            onPress={() => void handleSave()}
          >
            <Save aria-hidden="true" className="size-3.5" />
            {saving ? "Saving…" : "Save AGENTS.md"}
          </Button>
        </div>
      </div>
    </section>
  );
}
