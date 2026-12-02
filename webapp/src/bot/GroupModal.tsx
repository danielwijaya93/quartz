import * as React from "react";
import { X } from "lucide-react";
import { BotAvatar } from "./BotAvatar";
import { createGroup, updateGroup } from "./api";
import type { BotGroup, BotSpec } from "./types";

export interface GroupModalProps {
  open: boolean;
  group: BotGroup | null;
  bots: BotSpec[];
  onClose: () => void;
  onSaved: (group: BotGroup) => void;
}

export function GroupModal({ open, group, bots, onClose, onSaved }: GroupModalProps): React.ReactElement | null {
  const [name, setName] = React.useState("");
  const [selectedIds, setSelectedIds] = React.useState<string[]>([]);
  const [maxTurns, setMaxTurns] = React.useState(4);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setError(null);
    if (group) {
      setName(group.name);
      setSelectedIds(group.bot_ids);
      setMaxTurns(group.max_bot_turns);
    } else {
      setName("");
      setSelectedIds(bots.slice(0, 2).map((b) => b.id));
      setMaxTurns(4);
    }
  }, [open, group, bots]);

  if (!open) return null;

  const toggleBot = (id: string): void => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : prev.length < 6 ? [...prev, id] : prev,
    );
  };

  const handleSubmit = async (e: React.FormEvent): Promise<void> => {
    e.preventDefault();
    if (selectedIds.length < 2) {
      setError("Pick at least 2 bots for a group chat.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const saved = group
        ? await updateGroup(group.group_id, { name: name.trim(), bot_ids: selectedIds, max_bot_turns: maxTurns })
        : await createGroup(name.trim(), selectedIds, maxTurns);
      onSaved(saved);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save group");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div className="w-full max-w-md rounded-2xl border border-border bg-white p-5 shadow-2xl dark:bg-zinc-950">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-sm font-semibold">{group ? "Edit Group Chat" : "New Group Chat"}</h2>
          <button type="button" onClick={onClose} className="rounded-lg p-1 text-muted-foreground hover:bg-surface-secondary">
            <X className="size-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4 text-sm">
          {error && (
            <div className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-500">
              {error}
            </div>
          )}

          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">Group Name</label>
            <input
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Launch Team"
              className="w-full rounded-lg border border-border bg-background px-3 py-1.5"
            />
          </div>

          <div>
            <label className="mb-1.5 block text-xs font-medium text-muted-foreground">
              Invite Bots (2–6) — {selectedIds.length} selected
            </label>
            <div className="max-h-48 space-y-1.5 overflow-y-auto rounded-xl border border-border p-2">
              {bots.map((b) => {
                const checked = selectedIds.includes(b.id);
                return (
                  <button
                    key={b.id}
                    type="button"
                    onClick={() => toggleBot(b.id)}
                    className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left transition ${
                      checked ? "bg-accent/10 ring-1 ring-accent" : "hover:bg-surface-secondary"
                    }`}
                  >
                    <div className="flex items-center gap-2.5">
                      <BotAvatar avatar={b.profile?.avatar} color={b.profile?.color} size="sm" />
                      <div>
                        <div className="text-xs font-medium">{b.name}</div>
                        <div className="text-[11px] text-muted-foreground">@{b.id}</div>
                      </div>
                    </div>
                    <span className="text-xs font-medium text-accent">{checked ? "Added" : "Add"}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <div>
            <label className="mb-1 block text-xs font-medium text-muted-foreground">
              Max Bot-to-Bot Turns Before Pausing
            </label>
            <input
              type="number"
              min={1}
              max={20}
              value={maxTurns}
              onChange={(e) => setMaxTurns(Number(e.target.value) || 4)}
              className="w-24 rounded-lg border border-border bg-background px-3 py-1.5 text-xs"
            />
          </div>

          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={onClose} className="rounded-lg border border-border px-3 py-1.5 text-xs">
              Cancel
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-lg bg-accent px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
            >
              {saving ? "Saving..." : group ? "Save Group" : "Create Group"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
