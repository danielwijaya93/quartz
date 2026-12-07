import * as React from "react";
import { createPortal } from "react-dom";
import { Button, cn } from "@heroui/react";
import { Bot, RotateCcw, Trash2, X } from "lucide-react";
import {
  createBot,
  deleteBot,
  resetBotAgents,
  resetBotChat,
  updateBotState,
  type BotStateResponse,
} from "@/lib/botApi";
import { BotSchedulesTab } from "@/components/BotSchedulesTab";
import { fetchModels, type ModelsPayload } from "@/lib/modelsApi";

type TabId = "general" | "schedules" | "agents" | "tools";

const DEFAULT_NEW_AGENTS_MD = `# Bot Identity & Rules

- You are a personal AI assistant running inside Quartz.
- Be concise, practical, and proactive in helping the user.
`;

/** Stable identity for the optional list props so the init effect runs only on open. */
const EMPTY_LIST: string[] = [];

export interface BotConfigModalProps {
  open: boolean;
  createMode?: boolean;
  botState: BotStateResponse | null;
  availableMcps?: string[];
  availableSkills?: string[];
  onClose: () => void;
  onUpdated: (next: BotStateResponse) => void;
  onDeleted?: (botId: string) => void;
  onSelectSession: (sessionId: string) => void;
}

export function BotConfigModal({
  open,
  createMode = false,
  botState,
  availableMcps = EMPTY_LIST,
  availableSkills = EMPTY_LIST,
  onClose,
  onUpdated,
  onDeleted,
  onSelectSession,
}: BotConfigModalProps): React.ReactElement | null {
  const isCreating = createMode || botState === null;
  const [tab, setTab] = React.useState<TabId>("general");
  const [name, setName] = React.useState("");
  const [provider, setProvider] = React.useState("");
  const [model, setModel] = React.useState("");
  const [effort, setEffort] = React.useState("");
  const [richUi, setRichUi] = React.useState(true);
  const [pushNotifications, setPushNotifications] = React.useState(true);
  const [agentsMd, setAgentsMd] = React.useState("");
  const [allMcps, setAllMcps] = React.useState(true);
  const [selectedMcps, setSelectedMcps] = React.useState<string[]>([]);
  const [allSkills, setAllSkills] = React.useState(true);
  const [selectedSkills, setSelectedSkills] = React.useState<string[]>([]);
  const [saving, setSaving] = React.useState(false);
  const [resetting, setResetting] = React.useState(false);
  const [resettingAgents, setResettingAgents] = React.useState(false);
  const [confirmDelete, setConfirmDelete] = React.useState(false);
  const [deleting, setDeleting] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [modelsData, setModelsData] = React.useState<ModelsPayload | null>(null);

  const effectiveMcps = botState?.availableMcps ?? availableMcps;
  const effectiveSkills = botState?.availableSkills ?? availableSkills;

  React.useEffect(() => {
    if (!open) return;
    setTab("general");
    setConfirmDelete(false);
    setError(null);
    if (isCreating || !botState) {
      setName("");
      setProvider("");
      setModel("");
      setEffort("");
      setRichUi(true);
      setPushNotifications(true);
      setAgentsMd(DEFAULT_NEW_AGENTS_MD);
      setAllMcps(true);
      setSelectedMcps(availableMcps);
      setAllSkills(true);
      setSelectedSkills(availableSkills);
    } else {
      setName(botState.config.name);
      setProvider(botState.config.provider ?? "");
      setModel(botState.config.model ?? "");
      setEffort(botState.config.effort ?? "");
      setRichUi(botState.config.richUi);
      setPushNotifications(botState.config.pushNotifications);
      setAgentsMd(botState.agentsMd);
      if (botState.config.allowedMcps === null) {
        setAllMcps(true);
        setSelectedMcps(botState.availableMcps);
      } else {
        setAllMcps(false);
        setSelectedMcps(botState.config.allowedMcps);
      }
      if (botState.config.allowedSkills === null) {
        setAllSkills(true);
        setSelectedSkills(botState.availableSkills);
      } else {
        setAllSkills(false);
        setSelectedSkills(botState.config.allowedSkills);
      }
    }
    let cancelled = false;
    void fetchModels(botState?.config.sessionId)
      .then((payload) => {
        if (!cancelled) setModelsData(payload);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [open, isCreating, botState, availableMcps, availableSkills]);

  React.useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  // Effort levels come from the live model catalog, never a fixed list: providers
  // expose different levels per model (e.g. xhigh/max only on some models).
  const effortOptions = React.useMemo(() => {
    if (!modelsData) return [];
    const activeProvider = modelsData.providers.find(
      (p) => p.id === (provider || modelsData.current?.provider),
    );
    if (!activeProvider) return [];
    const perModel = model ? activeProvider.modelEfforts?.[model] : undefined;
    const levels = [...(perModel && perModel.length > 0 ? perModel : activeProvider.efforts)];
    // Keep an already-saved level selectable even if the catalog no longer lists it.
    return effort && !levels.includes(effort) ? [...levels, effort] : levels;
  }, [modelsData, provider, model, effort]);

  if (!open) return null;

  const toggleItem = (list: string[], setList: (v: string[]) => void, item: string) => {
    setList(list.includes(item) ? list.filter((x) => x !== item) : [...list, item]);
  };

  const handleSave = async () => {
    const cleanedName = name.trim().replace(/^@+/, "");
    if (!cleanedName) {
      setError("Bot name cannot be empty.");
      setTab("general");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      if (isCreating || !botState) {
        const created = await createBot({
          name: cleanedName,
          provider: provider.trim() || null,
          model: model.trim() || null,
          effort: effort.trim() || null,
          richUi,
          pushNotifications,
          allowedMcps: allMcps ? null : selectedMcps,
          allowedSkills: allSkills ? null : selectedSkills,
          agentsMd,
        });
        onUpdated(created);
        onSelectSession(created.config.sessionId);
        onClose();
      } else {
        const next = await updateBotState(
          {
            name: cleanedName,
            provider: provider.trim() || null,
            model: model.trim() || null,
            effort: effort.trim() || null,
            richUi,
            pushNotifications,
            allowedMcps: allMcps ? null : selectedMcps,
            allowedSkills: allSkills ? null : selectedSkills,
            agentsMd,
          },
          botState.config.id,
        );
        onUpdated(next);
        onClose();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save bot config");
    } finally {
      setSaving(false);
    }
  };

  const handleResetAgents = async () => {
    if (isCreating || !botState) {
      setAgentsMd(DEFAULT_NEW_AGENTS_MD);
      return;
    }
    setResettingAgents(true);
    setError(null);
    try {
      const next = await resetBotAgents(botState.config.id);
      setAgentsMd(next.agentsMd);
      onUpdated(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reset AGENTS.md");
    } finally {
      setResettingAgents(false);
    }
  };

  const handleResetChat = async () => {
    if (!botState) return;
    setResetting(true);
    setError(null);
    try {
      const next = await resetBotChat(botState.config.id);
      onUpdated(next);
      onSelectSession(next.config.sessionId);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to reset bot chat");
    } finally {
      setResetting(false);
    }
  };

  const handleDelete = async () => {
    if (!botState) return;
    setDeleting(true);
    setError(null);
    try {
      await deleteBot(botState.config.id);
      onDeleted?.(botState.config.id);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete bot");
    } finally {
      setDeleting(false);
    }
  };

  const tabs: { id: TabId; label: string }[] = isCreating
    ? [
        { id: "general", label: "General" },
        { id: "agents", label: "AGENTS.md" },
        { id: "tools", label: "Tools" },
      ]
    : [
        { id: "general", label: "General" },
        { id: "schedules", label: "Schedules" },
        { id: "agents", label: "AGENTS.md" },
        { id: "tools", label: "Tools" },
      ];

  return createPortal(
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-black/55 p-3 backdrop-blur-xs"
      role="dialog"
      aria-modal="true"
      aria-label="Bot Configuration"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex h-[min(85dvh,560px)] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-border bg-background shadow-2xl">
        <div className="flex shrink-0 items-center justify-between border-b border-separator px-4 py-3">
          <div className="flex items-center gap-2">
            <Bot aria-hidden="true" className="size-4 text-accent" />
            <h2 className="text-sm font-semibold text-foreground">
              {isCreating ? "New Bot" : `${botState.config.name} Config`}
            </h2>
          </div>
          <Button
            isIconOnly
            size="sm"
            variant="ghost"
            aria-label="Close bot config"
            onPress={onClose}
          >
            <X className="size-4" />
          </Button>
        </div>

        <div className="flex shrink-0 gap-1 border-b border-separator px-3 py-2" role="tablist">
          {tabs.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              onClick={() => setTab(t.id)}
              className={cn(
                "cursor-pointer rounded-lg px-2.5 py-1 text-xs font-medium transition-colors",
                tab === t.id
                  ? "bg-accent-soft text-accent"
                  : "text-muted hover:bg-surface-secondary hover:text-foreground",
              )}
            >
              {t.label}
            </button>
          ))}
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {error ? (
            <div role="alert" className="mb-3 rounded-lg border border-danger/40 bg-danger-soft px-3 py-2 text-xs text-danger">
              {error}
            </div>
          ) : null}

          {tab === "general" ? (
            <div className="space-y-3.5 text-xs">
              <div>
                <label className="mb-1 block font-medium text-foreground" htmlFor="bot-name-input">
                  Bot Name (used for @{name.trim() || "BotName"})
                </label>
                <input
                  id="bot-name-input"
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Research, Reviewer, Imu"
                  className="h-8 w-full rounded-lg border border-border bg-background px-2.5 text-sm text-foreground focus:border-focus focus:outline-none"
                />
              </div>

              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block font-medium text-foreground" htmlFor="bot-provider-input">
                    Provider
                  </label>
                  <select
                    id="bot-provider-input"
                    value={provider}
                    onChange={(e) => {
                      const nextProv = e.target.value;
                      setProvider(nextProv);
                      setModel("");
                    }}
                    className="h-8 w-full rounded-lg border border-border bg-background px-2 text-xs text-foreground focus:border-focus focus:outline-none"
                  >
                    <option value="">Default</option>
                    {(modelsData?.providers ?? []).map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.label || p.id}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block font-medium text-foreground" htmlFor="bot-model-input">
                    Model
                  </label>
                  <select
                    id="bot-model-input"
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    className="h-8 w-full rounded-lg border border-border bg-background px-2 text-xs text-foreground focus:border-focus focus:outline-none"
                  >
                    <option value="">Default</option>
                    {(
                      modelsData?.providers.find(
                        (p) => p.id === (provider || modelsData.current?.provider),
                      )?.models ?? []
                    ).map((m) => (
                      <option key={m} value={m}>
                        {m}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block font-medium text-foreground" htmlFor="bot-effort-input">
                    Effort
                  </label>
                  <select
                    id="bot-effort-input"
                    value={effort}
                    onChange={(e) => setEffort(e.target.value)}
                    className="h-8 w-full rounded-lg border border-border bg-background px-2 text-xs text-foreground focus:border-focus focus:outline-none"
                  >
                    <option value="">Default</option>
                    {effortOptions.map((level) => (
                      <option key={level} value={level}>
                        {level}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="flex items-center justify-between rounded-xl border border-border/70 bg-surface-secondary/40 px-3 py-2.5">
                <div>
                  <div className="font-medium text-foreground">Generative UI (Rich UI)</div>
                  <div className="text-[11px] text-muted">Render interactive cards, charts &amp; forms</div>
                </div>
                <input
                  type="checkbox"
                  checked={richUi}
                  onChange={(e) => setRichUi(e.target.checked)}
                  aria-label="Generative UI"
                  className="size-4 cursor-pointer accent-accent"
                />
              </div>

              <div className="flex items-center justify-between rounded-xl border border-border/70 bg-surface-secondary/40 px-3 py-2.5">
                <div>
                  <div className="font-medium text-foreground">Push Notifications</div>
                  <div className="text-[11px] text-muted">Notify your phone when bot replies</div>
                </div>
                <input
                  type="checkbox"
                  checked={pushNotifications}
                  onChange={(e) => setPushNotifications(e.target.checked)}
                  aria-label="Push Notifications"
                  className="size-4 cursor-pointer accent-accent"
                />
              </div>

              {!isCreating && botState ? (
                <>
                  <div className="flex items-center justify-between rounded-xl border border-border/70 bg-surface-secondary/40 px-3 py-2.5">
                    <div>
                      <div className="font-medium text-foreground">Long-Term Bot Chat</div>
                      <div className="text-[11px] text-muted">Start a fresh thread (keeps AGENTS.md &amp; history)</div>
                    </div>
                    <Button
                      size="sm"
                      variant="secondary"
                      isDisabled={resetting}
                      onPress={handleResetChat}
                      className="h-7 gap-1 text-xs"
                    >
                      <RotateCcw className="size-3" />
                      {resetting ? "Resetting…" : "Reset Chat"}
                    </Button>
                  </div>

                  <div className="flex items-center justify-between gap-2 rounded-xl border border-danger/30 bg-danger-soft/30 px-3 py-2.5">
                    <div>
                      <div className="font-medium text-danger">Delete Bot</div>
                      <div className="text-[11px] text-muted">
                        Removes bot config &amp; schedules; past chat stays in your archive.
                      </div>
                    </div>
                    {confirmDelete ? (
                      <div className="flex shrink-0 items-center gap-1.5">
                        <Button
                          size="sm"
                          variant="ghost"
                          isDisabled={deleting}
                          onPress={() => setConfirmDelete(false)}
                          className="h-7 text-xs"
                        >
                          Cancel
                        </Button>
                        <Button
                          size="sm"
                          variant="danger"
                          isDisabled={deleting}
                          onPress={handleDelete}
                          className="h-7 text-xs"
                        >
                          {deleting ? "Deleting…" : "Confirm Delete"}
                        </Button>
                      </div>
                    ) : (
                      <Button
                        size="sm"
                        variant="ghost"
                        onPress={() => setConfirmDelete(true)}
                        className="h-7 shrink-0 gap-1 text-xs text-danger hover:bg-danger-soft"
                      >
                        <Trash2 className="size-3" />
                        Delete
                      </Button>
                    )}
                  </div>
                </>
              ) : null}
            </div>
          ) : null}

          {tab === "schedules" && !isCreating && botState ? (
            <BotSchedulesTab
              botId={botState.config.id}
              initialSchedules={botState.schedules}
            />
          ) : null}

          {tab === "agents" ? (
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <p className="text-xs text-muted">
                  Identity, goals, and rules for {name.trim() || "your bot"}.
                </p>
                <Button
                  size="sm"
                  variant="secondary"
                  isDisabled={resettingAgents}
                  onPress={handleResetAgents}
                  className="h-7 shrink-0 gap-1 text-xs"
                >
                  <RotateCcw className="size-3" />
                  {resettingAgents ? "Resetting…" : "Reset to Default"}
                </Button>
              </div>
              <textarea
                value={agentsMd}
                onChange={(e) => setAgentsMd(e.target.value)}
                rows={12}
                aria-label="AGENTS.md"
                className="w-full rounded-xl border border-border bg-background p-3 font-mono text-xs text-foreground focus:border-focus focus:outline-none"
              />
            </div>
          ) : null}

          {tab === "tools" ? (
            <div className="space-y-4 text-xs">
              <div>
                <div className="mb-1.5 flex items-center justify-between">
                  <span className="font-medium text-foreground">Allowed MCP Servers</span>
                  <label className="flex cursor-pointer items-center gap-1.5 text-muted">
                    <input
                      type="checkbox"
                      checked={allMcps}
                      onChange={(e) => setAllMcps(e.target.checked)}
                    />
                    Allow all
                  </label>
                </div>
                {!allMcps ? (
                  <div className="grid grid-cols-2 gap-1.5 rounded-xl border border-border/70 p-2.5">
                    {effectiveMcps.length === 0 ? (
                      <span className="col-span-2 text-muted">No MCP servers configured.</span>
                    ) : (
                      effectiveMcps.map((mcp) => (
                        <label key={mcp} className="flex cursor-pointer items-center gap-1.5">
                          <input
                            type="checkbox"
                            checked={selectedMcps.includes(mcp)}
                            onChange={() => toggleItem(selectedMcps, setSelectedMcps, mcp)}
                          />
                          <span className="truncate">{mcp}</span>
                        </label>
                      ))
                    )}
                  </div>
                ) : null}
              </div>

              <div>
                <div className="mb-1.5 flex items-center justify-between">
                  <span className="font-medium text-foreground">Allowed Skills</span>
                  <label className="flex cursor-pointer items-center gap-1.5 text-muted">
                    <input
                      type="checkbox"
                      checked={allSkills}
                      onChange={(e) => setAllSkills(e.target.checked)}
                    />
                    Allow all
                  </label>
                </div>
                {!allSkills ? (
                  <div className="grid grid-cols-2 gap-1.5 rounded-xl border border-border/70 p-2.5">
                    {effectiveSkills.length === 0 ? (
                      <span className="col-span-2 text-muted">No skills found.</span>
                    ) : (
                      effectiveSkills.map((skill) => (
                        <label key={skill} className="flex cursor-pointer items-center gap-1.5">
                          <input
                            type="checkbox"
                            checked={selectedSkills.includes(skill)}
                            onChange={() => toggleItem(selectedSkills, setSelectedSkills, skill)}
                          />
                          <span className="truncate">{skill}</span>
                        </label>
                      ))
                    )}
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>

        <div className="flex shrink-0 items-center justify-end gap-2 border-t border-separator px-4 py-3">
          <Button size="sm" variant="ghost" onPress={onClose}>
            Cancel
          </Button>
          <Button size="sm" variant="primary" isDisabled={saving} onPress={handleSave}>
            {saving ? "Saving…" : isCreating ? "Create Bot" : "Save"}
          </Button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
