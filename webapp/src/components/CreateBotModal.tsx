import * as React from "react";
import { createPortal } from "react-dom";
import { Bot, CheckCircle2, Lock, Sparkles, X } from "lucide-react";
import { draftBotFromCreator } from "@/lib/botsApi";
import type { BotCreatePayload, BotCreatorDraft, BotTriggerConfig } from "@/types/bots";

export interface CreateBotModalProps {
  open: boolean;
  defaultCwd?: string;
  onClose: () => void;
  onSubmit: (payload: BotCreatePayload) => void | Promise<void>;
}

export function CreateBotModal({
  open,
  defaultCwd = "",
  onClose,
  onSubmit,
}: CreateBotModalProps): React.ReactPortal | null {
  const [prompt, setPrompt] = React.useState("");
  const [name, setName] = React.useState("");
  const [telegramToken, setTelegramToken] = React.useState("");
  const [draft, setDraft] = React.useState<BotCreatorDraft | null>(null);
  const [drafting, setDrafting] = React.useState(false);
  const [submitting, setSubmitting] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setPrompt("");
    setName("");
    setTelegramToken("");
    setDraft(null);
    setDrafting(false);
    setSubmitting(false);
    setError(null);
  }, [open]);

  React.useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const handleDraft = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = prompt.trim();
    if (!cleaned) {
      setError("Describe what you want this bot to do.");
      return;
    }
    setError(null);
    setDrafting(true);
    try {
      const result = await draftBotFromCreator({
        prompt: cleaned,
        name: name.trim() || undefined,
        defaultCwd: defaultCwd.trim() || undefined,
      });
      setDraft(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to draft bot.");
    } finally {
      setDrafting(false);
    }
  };

  const handleConfirmCreate = async () => {
    if (!draft) return;
    setError(null);
    setSubmitting(true);
    try {
      const secrets: Record<string, string> = {};
      if (telegramToken.trim()) {
        secrets.telegram_token = telegramToken.trim();
      }
      const payload: BotCreatePayload = {
        id: draft.spec.id,
        name: draft.spec.name,
        enabled: draft.spec.enabled,
        identity: draft.spec.identity,
        model: draft.spec.model,
        wakeups: draft.spec.wakeups,
        tools: draft.spec.tools,
        workspace: draft.spec.workspace,
        permissions: draft.spec.permissions,
        ...(Object.keys(secrets).length > 0 ? { secrets } : {}),
      };
      await onSubmit(payload);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create bot.");
    } finally {
      setSubmitting(false);
    }
  };

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Bot Creator"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-[2px]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[90vh] w-full max-w-xl flex-col overflow-hidden rounded-xl border border-separator bg-surface shadow-2xl">
        <div className="flex items-center justify-between border-b border-separator px-4 py-3">
          <div className="flex items-center gap-2">
            <Sparkles aria-hidden="true" className="size-4 text-accent" />
            <h2 className="text-sm font-semibold text-foreground">
              {draft ? "Confirm New Bot" : "Bot Creator"}
            </h2>
            <span className="rounded bg-accent-soft/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-accent">
              Create-Only
            </span>
          </div>
          <button
            type="button"
            aria-label="Close Bot Creator"
            onClick={onClose}
            className="flex size-7 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-surface-secondary hover:text-foreground"
          >
            <X aria-hidden="true" className="size-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-4 py-4">
          {error ? (
            <p
              role="alert"
              className="mb-3 rounded-lg border border-danger/30 bg-danger-soft px-3 py-2 text-xs text-danger-soft-foreground"
            >
              {error}
            </p>
          ) : null}

          {!draft ? (
            <form id="bot-creator-prompt-form" onSubmit={handleDraft} className="space-y-3">
              <p className="text-xs leading-relaxed text-muted">
                Describe the autonomous bot you want to create. Bot Creator drafts a 5-part{" "}
                <code className="rounded bg-surface-secondary px-1 py-0.5 text-[11px]">BotSpec</code>{" "}
                for your confirmation. Existing bots can only be edited or paused from Bot Controls.
              </p>

              <div>
                <label
                  htmlFor="bot-creator-name"
                  className="mb-1 block text-[11px] font-medium text-foreground"
                >
                  Bot Name (optional)
                </label>
                <input
                  id="bot-creator-name"
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Morning CI Triage Bot"
                  className="w-full rounded-lg border border-separator bg-background px-3 py-2 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
                />
              </div>

              <div>
                <label
                  htmlFor="bot-creator-prompt"
                  className="mb-1 block text-[11px] font-medium text-foreground"
                >
                  What should this bot do?
                </label>
                <textarea
                  id="bot-creator-prompt"
                  rows={4}
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  placeholder="e.g. Check open GitHub issues every morning at 0 9 * * * and send a summary on Telegram."
                  className="w-full resize-y rounded-lg border border-separator bg-background px-3 py-2 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
                />
              </div>

              <div>
                <label
                  htmlFor="bot-creator-telegram-token"
                  className="mb-1 flex items-center gap-1 text-[11px] font-medium text-foreground"
                >
                  <Lock aria-hidden="true" className="size-3 text-muted" />
                  Telegram Bot Token (optional, stored in BotSecretStore)
                </label>
                <input
                  id="bot-creator-telegram-token"
                  type="password"
                  value={telegramToken}
                  onChange={(e) => setTelegramToken(e.target.value)}
                  placeholder="Never stored in BotSpec or snapshots"
                  autoComplete="off"
                  className="w-full rounded-lg border border-separator bg-background px-3 py-2 text-xs text-foreground placeholder:text-muted focus:border-accent focus:outline-none"
                />
              </div>
            </form>
          ) : (
            <div className="space-y-3" data-testid="bot-creator-preview">
              <div className="flex items-center gap-2 rounded-lg border border-emerald-500/25 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300">
                <CheckCircle2 aria-hidden="true" className="size-4 shrink-0" />
                <span>
                  Review the 5-part BotSpec below before creating{" "}
                  <strong>{draft.spec.name}</strong>.
                </span>
              </div>

              <div className="space-y-2 rounded-lg border border-separator bg-surface-secondary/25 p-3 text-xs">
                <div>
                  <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                    1. Identity
                  </h3>
                  <p className="mt-0.5 font-medium text-foreground">
                    {draft.spec.name}{" "}
                    <span className="font-mono text-[10px] text-muted">({draft.spec.id})</span>
                  </p>
                  <p className="mt-0.5 text-muted">{draft.spec.identity.goal}</p>
                </div>

                <div className="border-t border-separator/70 pt-2">
                  <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                    2. Wake-ups
                  </h3>
                  <p className="mt-0.5 text-foreground">
                    Channels: {draft.spec.wakeups.quartz.enabled ? "Quartz" : ""}
                    {draft.spec.wakeups.telegram.enabled ? " · Telegram" : ""}
                    {draft.spec.wakeups.quiet_runs ? " · Quiet NO_OP" : ""}
                  </p>
                  <p className="mt-0.5 text-muted">
                    Triggers:{" "}
                    {draft.spec.wakeups.triggers.length > 0
                      ? draft.spec.wakeups.triggers
                          .map((t: BotTriggerConfig) => `${t.type}${t.expression ? ` (${t.expression})` : ""}`)
                          .join(", ")
                      : "On-demand only"}
                  </p>
                </div>

                <div className="border-t border-separator/70 pt-2">
                  <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                    3. Tools
                  </h3>
                  <p className="mt-0.5 text-muted">
                    Skills:{" "}
                    {draft.spec.tools.allowed_skills.length > 0
                      ? draft.spec.tools.allowed_skills.join(", ")
                      : "None"}
                    {" · "}MCPs:{" "}
                    {draft.spec.tools.allowed_mcps.length > 0
                      ? draft.spec.tools.allowed_mcps.join(", ")
                      : "None"}
                  </p>
                </div>

                <div className="border-t border-separator/70 pt-2">
                  <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                    4. Workspace
                  </h3>
                  <p className="mt-0.5 text-muted">
                    Paths:{" "}
                    {draft.spec.workspace.allowed_paths.length > 0
                      ? draft.spec.workspace.allowed_paths.join(", ")
                      : "Default"}
                    {draft.spec.workspace.use_worktree ? " · Isolated Worktree" : ""}
                  </p>
                </div>

                <div className="border-t border-separator/70 pt-2">
                  <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                    5. Permissions &amp; Model
                  </h3>
                  <p className="mt-0.5 text-muted">
                    Require approval: {draft.spec.permissions.require_approval.join(", ") || "None"}
                  </p>
                  <p className="mt-0.5 text-muted">
                    Auto-allow: {draft.spec.permissions.auto_allow.join(", ") || "None"}
                  </p>
                </div>

                {telegramToken.trim() || draft.secretNames.length > 0 ? (
                  <div className="border-t border-separator/70 pt-2">
                    <h3 className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wide text-muted">
                      <Lock aria-hidden="true" className="size-3" />
                      Secrets (BotSecretStore)
                    </h3>
                    <p className="mt-0.5 text-muted">
                      {telegramToken.trim()
                        ? "telegram_token will be stored securely in BotSecretStore (not in BotSpec)."
                        : `Expected secrets: ${draft.secretNames.join(", ")}`}
                    </p>
                  </div>
                ) : null}
              </div>
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-separator px-4 py-3">
          {!draft ? (
            <>
              <button
                type="button"
                onClick={onClose}
                className="cursor-pointer rounded-lg border border-separator px-3 py-1.5 text-xs font-medium text-foreground hover:bg-surface-secondary"
              >
                Cancel
              </button>
              <button
                type="submit"
                form="bot-creator-prompt-form"
                disabled={drafting}
                className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg bg-accent px-3 py-1.5 text-xs font-semibold text-white transition-opacity hover:opacity-90 disabled:opacity-50"
              >
                <Bot aria-hidden="true" className="size-3.5" />
                {drafting ? "Drafting..." : "Draft Bot Preview"}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={() => setDraft(null)}
                disabled={submitting}
                className="cursor-pointer rounded-lg border border-separator px-3 py-1.5 text-xs font-medium text-foreground hover:bg-surface-secondary"
              >
                Back
              </button>
              <button
                type="button"
                onClick={() => void handleConfirmCreate()}
                disabled={submitting}
                className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg bg-accent px-3 py-1.5 text-xs font-semibold text-white transition-opacity hover:opacity-90 disabled:opacity-50"
              >
                <CheckCircle2 aria-hidden="true" className="size-3.5" />
                {submitting ? "Creating..." : "Confirm & Create Bot"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
