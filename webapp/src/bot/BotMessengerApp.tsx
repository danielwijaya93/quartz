import * as React from "react";
import {
  Check,
  ExternalLink,
  PauseCircle,
  Play,
  PlayCircle,
  Plus,
  Reply,
  Search,
  Send,
  Settings,
  ShieldAlert,
  Users,
  X,
} from "lucide-react";
import { Markdown } from "@/components/Markdown";
import { BotAvatar } from "./BotAvatar";
import { BotProfileDrawer } from "./BotProfileDrawer";
import { GroupModal } from "./GroupModal";
import {
  connectBotHub,
  fetchApprovals,
  fetchBots,
  fetchDmMessages,
  fetchGroupMessages,
  fetchGroups,
  pauseGroup,
  resolveApproval,
  resumeGroup,
  runBotNow,
  sendDmMessage,
  sendGroupMessage,
} from "./api";
import type { BotApproval, BotGroup, BotHubEvent, BotSpec, DmMessage, GroupMessage } from "./types";

type ActiveSelection = { kind: "bot"; id: string } | { kind: "group"; id: string } | null;

export function BotMessengerApp(): React.ReactElement {
  const [bots, setBots] = React.useState<BotSpec[]>([]);
  const [groups, setGroups] = React.useState<BotGroup[]>([]);
  const [approvals, setApprovals] = React.useState<BotApproval[]>([]);
  const [selection, setSelection] = React.useState<ActiveSelection>(null);
  const [search, setSearch] = React.useState("");

  const [dmMessages, setDmMessages] = React.useState<DmMessage[]>([]);
  const [groupMessages, setGroupMessages] = React.useState<GroupMessage[]>([]);
  const [typingBots, setTypingBots] = React.useState<Record<string, boolean>>({});
  const [replyTo, setReplyTo] = React.useState<GroupMessage | null>(null);
  const [draft, setDraft] = React.useState("");
  const [sending, setSending] = React.useState(false);

  const [drawerOpen, setDrawerOpen] = React.useState(false);
  const [drawerBot, setDrawerBot] = React.useState<BotSpec | null>(null);
  const [groupModalOpen, setGroupModalOpen] = React.useState(false);
  const [editingGroup, setEditingGroup] = React.useState<BotGroup | null>(null);
  const [mentionQuery, setMentionQuery] = React.useState<string | null>(null);

  const threadEndRef = React.useRef<HTMLDivElement | null>(null);

  const botMap = React.useMemo(() => {
    const map = new Map<string, BotSpec>();
    for (const b of bots) map.set(b.id, b);
    return map;
  }, [bots]);

  const loadAll = React.useCallback(async () => {
    const [bList, gList, aList] = await Promise.all([fetchBots(), fetchGroups(), fetchApprovals()]);
    setBots(bList);
    setGroups(gList);
    setApprovals(aList);
    setSelection((prev) => {
      if (prev) return prev;
      const firstBot = bList[0];
      if (firstBot) return { kind: "bot", id: firstBot.id };
      const firstGroup = gList[0];
      if (firstGroup) return { kind: "group", id: firstGroup.group_id };
      return null;
    });
  }, []);

  React.useEffect(() => {
    void loadAll();
  }, [loadAll]);

  React.useEffect(() => {
    if (!selection) return;
    setReplyTo(null);
    if (selection.kind === "bot") {
      void fetchDmMessages(selection.id).then(setDmMessages).catch(() => setDmMessages([]));
    } else {
      void fetchGroupMessages(selection.id)
        .then((res) => {
          setGroupMessages(res.messages);
          setGroups((prev) => prev.map((g) => (g.group_id === res.group.group_id ? res.group : g)));
        })
        .catch(() => setGroupMessages([]));
    }
  }, [selection]);

  React.useEffect(() => {
    return connectBotHub((ev: BotHubEvent) => {
      if (ev.type === "bot_typing") {
        const key = ev.groupId ? `${ev.groupId}:${ev.botId}` : ev.botId;
        setTypingBots((prev) => ({ ...prev, [key]: ev.status === "writing" }));
      } else if (ev.type === "bot_message") {
        setSelection((cur) => {
          if (cur?.kind === "bot" && cur.id === ev.botId) {
            setDmMessages((prev) => [...prev, ev.message]);
          }
          return cur;
        });
      } else if (ev.type === "group_message") {
        setSelection((cur) => {
          if (cur?.kind === "group" && cur.id === ev.groupId) {
            setGroupMessages((prev) => (prev.some((m) => m.id === ev.message.id) ? prev : [...prev, ev.message]));
          }
          return cur;
        });
      } else if (ev.type === "group_status") {
        setGroups((prev) =>
          prev.map((g) =>
            g.group_id === ev.groupId
              ? { ...g, paused: ev.paused, consecutive_bot_turns: ev.consecutiveBotTurns }
              : g,
          ),
        );
      } else if (ev.type === "approval_requested") {
        setApprovals((prev) =>
          prev.some((a) => a.request_id === ev.request.request_id) ? prev : [ev.request, ...prev],
        );
      } else if (ev.type === "approval_resolved") {
        setApprovals((prev) => prev.filter((a) => a.request_id !== ev.request.request_id));
      }
    });
  }, []);

  React.useEffect(() => {
    threadEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [dmMessages.length, groupMessages.length, approvals.length]);

  const activeBot = selection?.kind === "bot" ? botMap.get(selection.id) ?? null : null;
  const activeGroup =
    selection?.kind === "group" ? groups.find((g) => g.group_id === selection.id) ?? null : null;

  const activeApprovals = React.useMemo(() => {
    if (activeBot) return approvals.filter((a) => a.bot_id === activeBot.id);
    if (activeGroup) return approvals.filter((a) => activeGroup.bot_ids.includes(a.bot_id));
    return [];
  }, [approvals, activeBot, activeGroup]);

  const filteredBots = bots.filter(
    (b) =>
      b.name.toLowerCase().includes(search.toLowerCase()) ||
      b.id.toLowerCase().includes(search.toLowerCase()),
  );
  const filteredGroups = groups.filter((g) => g.name.toLowerCase().includes(search.toLowerCase()));

  const mentionCandidates = React.useMemo(() => {
    if (!activeGroup || mentionQuery === null) return [];
    const q = mentionQuery.toLowerCase();
    return activeGroup.bot_ids
      .map((id) => botMap.get(id))
      .filter((b): b is BotSpec => Boolean(b))
      .filter((b) => b.id.toLowerCase().includes(q) || b.name.toLowerCase().includes(q));
  }, [activeGroup, mentionQuery, botMap]);

  const handleDraftChange = (value: string): void => {
    setDraft(value);
    if (activeGroup) {
      const m = value.match(/(?:^|\s)@([a-zA-Z0-9_-]*)$/);
      setMentionQuery(m ? m[1] ?? "" : null);
    } else {
      setMentionQuery(null);
    }
  };

  const insertMention = (botId: string): void => {
    setDraft((prev) => prev.replace(/(?:^|\s)@([a-zA-Z0-9_-]*)$/, (full) => (full.startsWith(" ") ? ` @${botId} ` : `@${botId} `)));
    setMentionQuery(null);
  };

  const handleSend = async (e?: React.FormEvent): Promise<void> => {
    e?.preventDefault();
    const text = draft.trim();
    if (!text || !selection || sending) return;
    setSending(true);
    setDraft("");
    setMentionQuery(null);
    try {
      if (selection.kind === "bot") {
        await sendDmMessage(selection.id, text);
      } else {
        await sendGroupMessage(selection.id, text, replyTo?.id ?? null);
        setReplyTo(null);
      }
    } finally {
      setSending(false);
    }
  };

  const handleResolveApproval = async (
    requestId: string,
    decision: "allow_once" | "always_allow" | "deny",
  ): Promise<void> => {
    await resolveApproval(requestId, decision);
    setApprovals((prev) => prev.filter((a) => a.request_id !== requestId));
  };

  return (
    <div className="flex h-dvh w-full overflow-hidden bg-background text-foreground">
      {/* Left Sidebar */}
      <aside className="flex w-80 shrink-0 flex-col border-r border-border bg-surface/60">
        <div className="border-b border-border p-3 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="truncate text-sm font-semibold tracking-tight">Quartz Bot</span>
            <div className="flex shrink-0 gap-1">
              <button
                type="button"
                onClick={() => {
                  setDrawerBot(null);
                  setDrawerOpen(true);
                }}
                className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-lg bg-accent px-2 py-1 text-xs font-medium text-white"
                title="New Bot"
              >
                <Plus className="size-3.5" />
                Bot
              </button>
              <button
                type="button"
                disabled={bots.length < 2}
                onClick={() => {
                  setEditingGroup(null);
                  setGroupModalOpen(true);
                }}
                className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-lg border border-border px-2 py-1 text-xs font-medium disabled:opacity-40"
                title="New Group Chat"
              >
                <Users className="size-3.5" />
                Group
              </button>
            </div>
          </div>

          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-2 size-3.5 text-muted-foreground" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search bots & groups..."
              className="w-full rounded-lg border border-border bg-background py-1.5 pl-8 pr-2.5 text-xs"
            />
          </div>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-2">
          {/* 1-on-1 Bots */}
          <div>
            <div className="px-2 pb-1 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
              Bots ({filteredBots.length})
            </div>
            <div className="space-y-0.5">
              {filteredBots.map((b) => {
                const pendingCount = approvals.filter((a) => a.bot_id === b.id).length;
                const isWriting = Boolean(typingBots[b.id]);
                const active = selection?.kind === "bot" && selection.id === b.id;
                return (
                  <button
                    key={b.id}
                    type="button"
                    onClick={() => setSelection({ kind: "bot", id: b.id })}
                    className={`flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition ${
                      active ? "bg-accent/12 text-foreground" : "hover:bg-surface-secondary"
                    }`}
                  >
                    <BotAvatar
                      avatar={b.profile?.avatar}
                      color={b.profile?.color}
                      size="sm"
                      status={
                        pendingCount > 0 ? "approval" : isWriting ? "writing" : b.enabled ? "online" : "paused"
                      }
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-medium">{b.name}</div>
                      <div className="truncate text-[11px] text-muted-foreground">
                        {isWriting ? "Typing..." : b.profile?.bio || b.identity.goal}
                      </div>
                    </div>
                    {pendingCount > 0 && (
                      <span className="rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-600">
                        {pendingCount}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Group Chats */}
          <div>
            <div className="px-2 pb-1 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
              Group Chats ({filteredGroups.length})
            </div>
            <div className="space-y-0.5">
              {filteredGroups.map((g) => {
                const active = selection?.kind === "group" && selection.id === g.group_id;
                return (
                  <button
                    key={g.group_id}
                    type="button"
                    onClick={() => setSelection({ kind: "group", id: g.group_id })}
                    className={`flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition ${
                      active ? "bg-accent/12 text-foreground" : "hover:bg-surface-secondary"
                    }`}
                  >
                    <div className="flex size-7 shrink-0 items-center justify-center rounded-full bg-surface-secondary text-muted-foreground">
                      <Users className="size-3.5" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-medium">{g.name}</div>
                      <div className="truncate text-[11px] text-muted-foreground">
                        {g.bot_ids.length} bots {g.paused ? "· Paused" : ""}
                      </div>
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="border-t border-border p-2.5">
          <a
            href="http://127.0.0.1:8765"
            target="_blank"
            rel="noreferrer"
            className="flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs text-muted-foreground hover:bg-surface-secondary hover:text-foreground"
          >
            <span>Open Quartz Web (8765)</span>
            <ExternalLink className="size-3.5" />
          </a>
        </div>
      </aside>

      {/* Center Messenger Area */}
      <main className="flex min-w-0 flex-1 flex-col">
        {!selection ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
            <BotAvatar size="lg" />
            <h1 className="text-base font-semibold">Welcome to Quartz Bot</h1>
            <p className="max-w-sm text-xs text-muted-foreground">
              Create your first bot to chat 1-on-1, or invite 2–6 bots into a group chat.
            </p>
            <button
              type="button"
              onClick={() => {
                setDrawerBot(null);
                setDrawerOpen(true);
              }}
              className="inline-flex items-center gap-1.5 rounded-xl bg-accent px-4 py-2 text-xs font-medium text-white"
            >
              <Plus className="size-4" />
              Create First Bot
            </button>
          </div>
        ) : (
          <>
            {/* Top Bar */}
            <header className="flex items-center justify-between border-b border-border px-4 py-2.5">
              {activeBot ? (
                <button
                  type="button"
                  onClick={() => {
                    setDrawerBot(activeBot);
                    setDrawerOpen(true);
                  }}
                  className="flex items-center gap-3 text-left hover:opacity-80"
                >
                  <BotAvatar
                    avatar={activeBot.profile?.avatar}
                    color={activeBot.profile?.color}
                    status={typingBots[activeBot.id] ? "writing" : activeBot.enabled ? "online" : "paused"}
                  />
                  <div>
                    <div className="text-sm font-semibold">{activeBot.name}</div>
                    <div className="text-xs text-muted-foreground">
                      {typingBots[activeBot.id] ? "Typing..." : activeBot.profile?.bio || activeBot.identity.goal}
                    </div>
                  </div>
                </button>
              ) : activeGroup ? (
                <div className="flex flex-wrap items-center gap-3">
                  <div>
                    <div className="text-sm font-semibold">{activeGroup.name}</div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                      {activeGroup.bot_ids.map((bid) => {
                        const member = botMap.get(bid);
                        const writing = Boolean(typingBots[`${activeGroup.group_id}:${bid}`]);
                        return (
                          <button
                            key={bid}
                            type="button"
                            onClick={() => {
                              if (member) {
                                setDrawerBot(member);
                                setDrawerOpen(true);
                              }
                            }}
                            className="inline-flex shrink-0 items-center gap-2 whitespace-nowrap rounded-full border border-border bg-white/80 py-1 pl-1.5 pr-3 text-[11px] hover:bg-surface-secondary dark:bg-zinc-900/80"
                          >
                            <BotAvatar
                              avatar={member?.profile?.avatar}
                              color={member?.profile?.color}
                              size="sm"
                              status={writing ? "writing" : activeGroup.paused ? "paused" : "online"}
                            />
                            <span>{member?.name ?? bid}</span>
                            {writing && <span className="text-blue-500">Writing</span>}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </div>
              ) : null}

              <div className="flex items-center gap-2">
                {activeBot && (
                  <>
                    <button
                      type="button"
                      onClick={() => void runBotNow(activeBot.id)}
                      className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-lg border border-border px-2.5 py-1.5 text-xs hover:bg-surface-secondary"
                    >
                      <Play className="size-3.5" />
                      Run Now
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setDrawerBot(activeBot);
                        setDrawerOpen(true);
                      }}
                      className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-lg border border-border px-2.5 py-1.5 text-xs hover:bg-surface-secondary"
                    >
                      <Settings className="size-3.5" />
                      Profile
                    </button>
                  </>
                )}
                {activeGroup && (
                  <>
                    <button
                      type="button"
                      onClick={() =>
                        void (activeGroup.paused
                          ? resumeGroup(activeGroup.group_id)
                          : pauseGroup(activeGroup.group_id)
                        ).then((updated) =>
                          setGroups((prev) => prev.map((g) => (g.group_id === updated.group_id ? updated : g))),
                        )
                      }
                      className={`inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-lg border px-2.5 py-1.5 text-xs font-medium ${
                        activeGroup.paused
                          ? "border-emerald-500/40 text-emerald-600"
                          : "border-amber-500/40 text-amber-600"
                      }`}
                    >
                      {activeGroup.paused ? <PlayCircle className="size-3.5" /> : <PauseCircle className="size-3.5" />}
                      {activeGroup.paused ? "Resume Bots" : "Pause Bots"}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setEditingGroup(activeGroup);
                        setGroupModalOpen(true);
                      }}
                      className="inline-flex items-center gap-1 rounded-lg border border-border px-2.5 py-1.5 text-xs hover:bg-surface-secondary"
                    >
                      <Settings className="size-3.5" />
                      Edit
                    </button>
                  </>
                )}
              </div>
            </header>

            {/* Transcript */}
            <div className="flex-1 space-y-3 overflow-y-auto px-4 py-4">
              {activeBot &&
                dmMessages.map((m) => (
                  <div key={m.id} className={`flex gap-2.5 ${m.role === "user" ? "justify-end" : "justify-start"}`}>
                    {m.role === "assistant" && (
                      <BotAvatar avatar={activeBot.profile?.avatar} color={activeBot.profile?.color} size="sm" />
                    )}
                    <div
                      className={`max-w-2xl rounded-2xl px-3.5 py-2.5 text-sm ${
                        m.role === "user" ? "bg-accent text-white" : "border border-border bg-surface"
                      }`}
                    >
                      {m.role === "user" ? (
                        <div className="whitespace-pre-wrap">{m.content}</div>
                      ) : (
                        <Markdown>{m.content}</Markdown>
                      )}
                      {m.tools && m.tools.length > 0 && (
                        <div className="mt-1.5 flex flex-wrap gap-1">
                          {m.tools.map((t, idx) => (
                            <span
                              key={`${m.id}-t-${idx}`}
                              className="rounded-full bg-surface-secondary px-2 py-0.5 text-[10px] text-muted-foreground"
                            >
                              Used {t}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                ))}

              {activeGroup &&
                groupMessages.map((m) => {
                  const senderBot = m.sender_type === "bot" ? botMap.get(m.sender_id) : undefined;
                  const isUser = m.sender_type === "user";
                  return (
                    <div key={m.id} className={`group flex gap-2.5 ${isUser ? "justify-end" : "justify-start"}`}>
                      {!isUser && (
                        <button
                          type="button"
                          onClick={() => {
                            if (senderBot) {
                              setDrawerBot(senderBot);
                              setDrawerOpen(true);
                            }
                          }}
                        >
                          <BotAvatar
                            avatar={senderBot?.profile?.avatar}
                            color={senderBot?.profile?.color}
                            size="sm"
                          />
                        </button>
                      )}
                      <div className="max-w-2xl space-y-1">
                        {!isUser && (
                          <div className="flex items-center gap-2 px-1 text-[11px] font-medium text-muted-foreground">
                            <span>{senderBot?.name ?? m.sender_id}</span>
                            <button
                              type="button"
                              onClick={() => setReplyTo(m)}
                              className="opacity-0 transition group-hover:opacity-100 hover:text-foreground"
                              title="Reply to this bot"
                            >
                              <Reply className="size-3" />
                            </button>
                          </div>
                        )}
                        <div
                          className={`rounded-2xl px-3.5 py-2.5 text-sm ${
                            isUser ? "bg-accent text-white" : "border border-border bg-surface"
                          }`}
                        >
                          {isUser ? <div className="whitespace-pre-wrap">{m.content}</div> : <Markdown>{m.content}</Markdown>}
                        </div>
                      </div>
                    </div>
                  );
                })}

              {/* Inline Approval Cards */}
              {activeApprovals.map((apr) => {
                const b = botMap.get(apr.bot_id);
                return (
                  <div
                    key={apr.request_id}
                    className="mx-auto max-w-xl rounded-2xl border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs"
                  >
                    <div className="flex items-center gap-2 font-semibold text-amber-600">
                      <ShieldAlert className="size-4" />
                      <span>{b?.name ?? apr.bot_id} needs approval</span>
                    </div>
                    <pre className="mt-2 overflow-x-auto rounded-lg bg-background/80 p-2 font-mono text-[11px]">
                      {apr.action}
                    </pre>
                    <div className="mt-2.5 flex flex-wrap gap-2">
                      <button
                        type="button"
                        onClick={() => void handleResolveApproval(apr.request_id, "allow_once")}
                        className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-2.5 py-1 font-medium text-white"
                      >
                        <Check className="size-3.5" />
                        Approve Once
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleResolveApproval(apr.request_id, "always_allow")}
                        className="rounded-lg border border-emerald-600/40 px-2.5 py-1 font-medium text-emerald-600"
                      >
                        Always Allow
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleResolveApproval(apr.request_id, "deny")}
                        className="inline-flex items-center gap-1 rounded-lg border border-red-500/40 px-2.5 py-1 font-medium text-red-500"
                      >
                        <X className="size-3.5" />
                        Reject
                      </button>
                    </div>
                  </div>
                );
              })}

              <div ref={threadEndRef} />
            </div>

            {/* Composer */}
            <form onSubmit={handleSend} className="relative border-t border-border p-3">
              {mentionCandidates.length > 0 && (
                <div className="absolute bottom-full left-3 mb-2 w-64 rounded-xl border border-border bg-white p-1 shadow-lg dark:bg-zinc-900">
                  {mentionCandidates.map((b) => (
                    <button
                      key={b.id}
                      type="button"
                      onClick={() => insertMention(b.id)}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-surface-secondary"
                    >
                      <BotAvatar avatar={b.profile?.avatar} color={b.profile?.color} size="sm" />
                      <span className="font-medium">{b.name}</span>
                      <span className="text-muted-foreground">@{b.id}</span>
                    </button>
                  ))}
                </div>
              )}

              {replyTo && (
                <div className="mb-2 flex items-center justify-between rounded-lg bg-surface-secondary px-3 py-1 text-xs">
                  <span className="truncate">
                    Replying to <strong>{botMap.get(replyTo.sender_id)?.name ?? replyTo.sender_id}</strong>:{" "}
                    {replyTo.content.slice(0, 60)}
                  </span>
                  <button type="button" onClick={() => setReplyTo(null)}>
                    <X className="size-3.5" />
                  </button>
                </div>
              )}

              <div className="flex items-end gap-2">
                <textarea
                  rows={1}
                  value={draft}
                  onChange={(e) => handleDraftChange(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      void handleSend();
                    }
                  }}
                  placeholder={
                    activeGroup
                      ? "Message group (type @ to mention a bot)..."
                      : `Message ${activeBot?.name ?? "bot"}...`
                  }
                  className="max-h-36 flex-1 resize-none rounded-xl border border-border bg-surface px-3.5 py-2.5 text-sm focus:outline-none focus:ring-1 focus:ring-accent"
                />
                <button
                  type="submit"
                  disabled={!draft.trim() || sending}
                  className="inline-flex size-10 items-center justify-center rounded-xl bg-accent text-white disabled:opacity-40"
                >
                  <Send className="size-4" />
                </button>
              </div>
            </form>
          </>
        )}
      </main>

      {/* Right Slide-Over Profile Drawer */}
      <BotProfileDrawer
        open={drawerOpen}
        bot={drawerBot}
        onClose={() => setDrawerOpen(false)}
        onSaved={(saved) => {
          setBots((prev) => {
            const exists = prev.some((b) => b.id === saved.id);
            return exists ? prev.map((b) => (b.id === saved.id ? saved : b)) : [...prev, saved];
          });
          setSelection({ kind: "bot", id: saved.id });
        }}
        onDeleted={(botId) => {
          setBots((prev) => prev.filter((b) => b.id !== botId));
          setSelection((cur) => (cur?.kind === "bot" && cur.id === botId ? null : cur));
        }}
      />

      <GroupModal
        open={groupModalOpen}
        group={editingGroup}
        bots={bots}
        onClose={() => setGroupModalOpen(false)}
        onSaved={(saved) => {
          setGroups((prev) => {
            const exists = prev.some((g) => g.group_id === saved.group_id);
            return exists ? prev.map((g) => (g.group_id === saved.group_id ? saved : g)) : [saved, ...prev];
          });
          setSelection({ kind: "group", id: saved.group_id });
        }}
      />
    </div>
  );
}
