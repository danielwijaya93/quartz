import * as React from "react";
import { Sparkles, Trash2, X } from "lucide-react";
import { AVATAR_OPTIONS, BotAvatar, COLOR_OPTIONS } from "./BotAvatar";
import { createBot, deleteBot, draftBotFromPrompt, fetchBotMemory, updateBot, updateBotMemory } from "./api";
import type { BotSpec } from "./types";

export interface BotProfileDrawerProps {
  open: boolean;
  bot: BotSpec | null;
  onClose: () => void;
  onSaved: (bot: BotSpec) => void;
  onDeleted: (botId: string) => void;
}

export function BotProfileDrawer({
  open,
  bot,
  onClose,
  onSaved,
  onDeleted,
}: BotProfileDrawerProps): React.ReactElement | null {
  const isNew = bot === null;
  const [draftPrompt, setDraftPrompt] = React.useState("");
  const [drafting, setDrafting] = React.useState(false);

  const [name, setName] = React.useState("");
  const [bio, setBio] = React.useState("");
  const [avatar, setAvatar] = React.useState("bot");
  const [color, setColor] = React.useState("#6366f1");
  const [goal, setGoal] = React.useState("");
  const [responsibility, setResponsibility] = React.useState("");
  const [enabled, setEnabled] = React.useState(true);
  const [tgEnabled, setTgEnabled] = React.useState(false);
  const [tgToken, setTgToken] = React.useState("");
  const [cronExpr, setCronExpr] = React.useState("");
  const [autoAllow, setAutoAllow] = React.useState("");
  const [requireApproval, setRequireApproval] = React.useState("git push, gh pr create");
  const [memoryMd, setMemoryMd] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setError(null);
    setDraftPrompt("");
    setTgToken("");
    if (bot) {
      setName(bot.name);
      setBio(bot.profile?.bio ?? "");
      setAvatar(bot.profile?.avatar ?? "bot");
      setColor(bot.profile?.color ?? "#6366f1");
      setGoal(bot.identity.goal);
      setResponsibility(bot.identity.responsibility ?? "");
      setEnabled(bot.enabled);
      setTgEnabled(bot.wakeups.telegram.enabled);
      const firstCron = bot.wakeups.triggers.find((t) => t.type === "cron");
      setCronExpr(firstCron?.expression ?? "");
      setAutoAllow(bot.permissions.auto_allow.join(", "));
      setRequireApproval(bot.permissions.require_approval.join(", "));
      void fetchBotMemory(bot.id)
        .then(setMemoryMd)
        .catch(() => setMemoryMd(""));
    } else {
      setName("");
      setBio("");
      setAvatar("bot");
      setColor("#6366f1");
      setGoal("");
      setResponsibility("");
      setEnabled(true);
      setTgEnabled(false);
      setCronExpr("");
      setAutoAllow("");
      setRequireApproval("git push, gh pr create");
      setMemoryMd("");
    }
  }, [open, bot]);

  if (!open) return null;

  const handleDraft = async (): Promise<void> => {
    if (!draftPrompt.trim()) return;
    setDrafting(true);
    setError(null);
    try {
      const res = await draftBotFromPrompt(draftPrompt.trim());
      const draft = (res.draft ?? res) as Record<string, unknown>;
      if (typeof draft.name === "string" && draft.name) setName(draft.name);
      const ident = draft.identity as Record<string, unknown> | undefined;
      if (ident && typeof ident.goal === "string") setGoal(ident.goal);
      if (ident && typeof ident.responsibility === "string") setResponsibility(ident.responsibility);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not draft bot");
    } finally {
      setDrafting(false);
    }
  };

  const handleSave = async (e: React.FormEvent): Promise<void> => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    const triggers = cronExpr.trim()
      ? [{ id: "schedule-1", type: "cron", expression: cronExpr.trim(), timezone: "UTC", instruction: goal.trim() }]
      : [];
    const splitCsv = (s: string): string[] =>
      s.split(",").map((x) => x.trim()).filter(Boolean);

    const payload: Record<string, unknown> = {
      name: name.trim(),
      enabled,
      profile: { avatar, color, bio: bio.trim() },
      identity: { goal: goal.trim(), responsibility: responsibility.trim() },
      wakeups: {
        quartz: { enabled: true, allow_mentions: true },
        telegram: {
          enabled: tgEnabled,
          allowed_user_ids: bot?.wakeups.telegram.allowed_user_ids ?? [],
          notify_chat_id: bot?.wakeups.telegram.notify_chat_id ?? null,
        },
        triggers,
        notify_target: bot?.wakeups.notify_target ?? "",
        quiet_runs: bot?.wakeups.quiet_runs ?? true,
      },
      permissions: {
        auto_allow: splitCsv(autoAllow),
        require_approval: splitCsv(requireApproval),
      },
    };
    if (tgToken.trim()) {
      payload.secrets = { telegram_bot_token: tgToken.trim() };
    }

    try {
      const saved = isNew ? await createBot(payload) : await updateBot(bot.id, payload);
      if (memoryMd !== undefined) {
        await updateBotMemory(saved.id, memoryMd);
      }
      onSaved(saved);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save bot");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (): Promise<void> => {
    if (!bot) return;
    setSaving(true);
    try {
      await deleteBot(bot.id);
      onDeleted(bot.id);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete bot");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-y-0 right-0 z-40 flex w-full max-w-md flex-col border-l border-border bg-white shadow-2xl dark:bg-zinc-950">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div className="flex items-center gap-2.5">
          <BotAvatar avatar={avatar} color={color} size="sm" />
          <h2 className="text-sm font-semibold">{isNew ? "New Bot" : `Profile: ${bot.name}`}</h2>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="rounded-lg p-1.5 text-muted-foreground hover:bg-surface-secondary hover:text-foreground"
        >
          <X className="size-4" />
        </button>
      </div>

      <form onSubmit={handleSave} className="flex-1 space-y-4 overflow-y-auto p-4 text-sm">
        {error && (
          <div className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-500">
            {error}
          </div>
        )}

        {isNew && (
          <div className="rounded-xl border border-border bg-surface-secondary/50 p-3 space-y-2">
            <label className="text-xs font-medium text-muted-foreground">Draft from prompt (optional)</label>
            <div className="flex gap-2">
              <input
                value={draftPrompt}
                onChange={(e) => setDraftPrompt(e.target.value)}
                placeholder="e.g. Research bot that checks HN daily"
                className="flex-1 rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs"
              />
              <button
                type="button"
                disabled={drafting || !draftPrompt.trim()}
                onClick={handleDraft}
                className="inline-flex items-center gap-1 rounded-lg bg-accent px-2.5 py-1.5 text-xs font-medium text-white disabled:opacity-50"
              >
                <Sparkles className="size-3.5" />
                {drafting ? "..." : "Draft"}
              </button>
            </div>
          </div>
        )}

        <div className="space-y-2">
          <label className="text-xs font-medium text-muted-foreground">Avatar & Color</label>
          <div className="flex flex-wrap gap-1.5">
            {AVATAR_OPTIONS.map((opt) => (
              <button
                key={opt.id}
                type="button"
                onClick={() => setAvatar(opt.id)}
                className={`rounded-lg border px-2 py-1 text-xs ${
                  avatar === opt.id ? "border-accent bg-accent/10 font-medium" : "border-border"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <div className="flex gap-2 pt-1">
            {COLOR_OPTIONS.map((c) => (
              <button
                key={c}
                type="button"
                onClick={() => setColor(c)}
                className={`size-6 rounded-full ${color === c ? "ring-2 ring-foreground ring-offset-2 ring-offset-background" : ""}`}
                style={{ backgroundColor: c }}
                aria-label={`Color ${c}`}
              />
            ))}
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3">
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Display Name</label>
            <input
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Mina"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Short Bio</label>
            <input
              value={bio}
              onChange={(e) => setBio(e.target.value)}
              placeholder="Morning briefing & research"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Goal / Instructions</label>
            <textarea
              required
              rows={3}
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="What should this bot do?"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Responsibility / Boundaries</label>
            <textarea
              rows={2}
              value={responsibility}
              onChange={(e) => setResponsibility(e.target.value)}
              placeholder="Optional constraints"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Schedule (Cron, e.g. 0 9 * * 1-5)</label>
            <input
              value={cronExpr}
              onChange={(e) => setCronExpr(e.target.value)}
              placeholder="Leave blank for chat-only"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5 font-mono text-xs"
            />
          </div>
          <div className="flex items-center justify-between rounded-lg border border-border px-3 py-2">
            <span className="text-xs font-medium">Bot Enabled</span>
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          </div>
          <div className="space-y-2 rounded-lg border border-border p-3">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium">Telegram Channel</span>
              <input type="checkbox" checked={tgEnabled} onChange={(e) => setTgEnabled(e.target.checked)} />
            </div>
            {tgEnabled && (
              <input
                type="password"
                value={tgToken}
                onChange={(e) => setTgToken(e.target.value)}
                placeholder={bot ? "Update Telegram bot token (optional)" : "Telegram bot token"}
                className="w-full rounded-lg border border-border bg-background px-2.5 py-1.5 text-xs"
              />
            )}
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Auto-allow commands (comma-separated)</label>
            <input
              value={autoAllow}
              onChange={(e) => setAutoAllow(e.target.value)}
              placeholder="git status, ls"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-xs"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Require approval (comma-separated)</label>
            <input
              value={requireApproval}
              onChange={(e) => setRequireApproval(e.target.value)}
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5 text-xs"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Memory Notes</label>
            <textarea
              rows={3}
              value={memoryMd}
              onChange={(e) => setMemoryMd(e.target.value)}
              placeholder="Editable markdown memory for this bot"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5 font-mono text-xs"
            />
          </div>
        </div>

        <div className="flex items-center justify-between border-t border-border pt-3">
          {!isNew ? (
            <button
              type="button"
              disabled={saving}
              onClick={handleDelete}
              className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium text-red-500 hover:bg-red-500/10"
            >
              <Trash2 className="size-3.5" />
              Delete
            </button>
          ) : (
            <span />
          )}
          <div className="flex gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-border px-3 py-1.5 text-xs font-medium"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-lg bg-accent px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
            >
              {saving ? "Saving..." : isNew ? "Create Bot" : "Save Changes"}
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}
