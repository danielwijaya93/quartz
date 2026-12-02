import { getWebToken } from "@/lib/authToken";
import { apiUrl } from "@/lib/serverUrl";
import type { BotApproval, BotGroup, BotHubEvent, BotSpec, DmMessage, GroupMessage } from "./types";

async function reqJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = getWebToken();
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(apiUrl(path), { ...init, headers, credentials: "include" });
  const text = await resp.text();
  const data = text ? (JSON.parse(text) as Record<string, unknown>) : {};
  if (!resp.ok) {
    throw new Error(typeof data.error === "string" ? data.error : `Request failed (${resp.status})`);
  }
  return data as T;
}

export async function getAuthStatus(): Promise<{ required: boolean; authenticated: boolean }> {
  return reqJson("/api/auth/status");
}

export async function fetchBots(): Promise<BotSpec[]> {
  const data = await reqJson<{ bots: BotSpec[] }>("/api/bots");
  return data.bots;
}

export async function createBot(payload: Record<string, unknown>): Promise<BotSpec> {
  const data = await reqJson<{ bot: BotSpec }>("/api/bots", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  return data.bot;
}

export async function updateBot(botId: string, payload: Record<string, unknown>): Promise<BotSpec> {
  const data = await reqJson<{ bot: BotSpec }>(`/api/bots/${encodeURIComponent(botId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
  return data.bot;
}

export async function deleteBot(botId: string): Promise<void> {
  await reqJson(`/api/bots/${encodeURIComponent(botId)}`, { method: "DELETE" });
}

export async function draftBotFromPrompt(prompt: string): Promise<Record<string, unknown>> {
  return reqJson("/api/bots/creator/draft", {
    method: "POST",
    body: JSON.stringify({ prompt }),
  });
}

export async function fetchBotMemory(botId: string): Promise<string> {
  const data = await reqJson<{ memory_md: string }>(`/api/bots/${encodeURIComponent(botId)}/memory`);
  return data.memory_md ?? "";
}

export async function updateBotMemory(botId: string, memoryMd: string): Promise<void> {
  await reqJson(`/api/bots/${encodeURIComponent(botId)}/memory`, {
    method: "PUT",
    body: JSON.stringify({ memoryMd }),
  });
}

export async function runBotNow(botId: string): Promise<void> {
  await reqJson(`/api/bots/${encodeURIComponent(botId)}/run`, {
    method: "POST",
    body: JSON.stringify({}),
  });
}

export async function fetchDmMessages(botId: string): Promise<DmMessage[]> {
  const data = await reqJson<{ messages: DmMessage[] }>(`/api/bots/${encodeURIComponent(botId)}/messages`);
  return data.messages;
}

export async function sendDmMessage(botId: string, content: string): Promise<void> {
  await reqJson(`/api/bots/${encodeURIComponent(botId)}/messages`, {
    method: "POST",
    body: JSON.stringify({ content }),
  });
}

export async function fetchApprovals(): Promise<BotApproval[]> {
  const data = await reqJson<{ approvals: BotApproval[] }>("/api/bots/approvals?status=pending");
  return data.approvals;
}

export async function resolveApproval(
  requestId: string,
  decision: "allow_once" | "always_allow" | "deny",
): Promise<void> {
  await reqJson(`/api/bots/approvals/${encodeURIComponent(requestId)}/resolve`, {
    method: "POST",
    body: JSON.stringify({ decision, actor: "user" }),
  });
}

export async function fetchGroups(): Promise<BotGroup[]> {
  const data = await reqJson<{ groups: BotGroup[] }>("/api/groups");
  return data.groups;
}

export async function createGroup(name: string, botIds: string[], maxBotTurns = 4): Promise<BotGroup> {
  const data = await reqJson<{ group: BotGroup }>("/api/groups", {
    method: "POST",
    body: JSON.stringify({ name, bot_ids: botIds, max_bot_turns: maxBotTurns }),
  });
  return data.group;
}

export async function updateGroup(
  groupId: string,
  payload: { name?: string; bot_ids?: string[]; max_bot_turns?: number },
): Promise<BotGroup> {
  const data = await reqJson<{ group: BotGroup }>(`/api/groups/${encodeURIComponent(groupId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
  return data.group;
}

export async function deleteGroup(groupId: string): Promise<void> {
  await reqJson(`/api/groups/${encodeURIComponent(groupId)}`, { method: "DELETE" });
}

export async function fetchGroupMessages(groupId: string): Promise<{ group: BotGroup; messages: GroupMessage[] }> {
  return reqJson(`/api/groups/${encodeURIComponent(groupId)}/messages`);
}

export async function sendGroupMessage(groupId: string, content: string, replyToId?: number | null): Promise<void> {
  await reqJson(`/api/groups/${encodeURIComponent(groupId)}/messages`, {
    method: "POST",
    body: JSON.stringify({ content, reply_to_id: replyToId ?? null }),
  });
}

export async function pauseGroup(groupId: string): Promise<BotGroup> {
  const data = await reqJson<{ group: BotGroup }>(`/api/groups/${encodeURIComponent(groupId)}/pause`, {
    method: "POST",
    body: JSON.stringify({}),
  });
  return data.group;
}

export async function resumeGroup(groupId: string): Promise<BotGroup> {
  const data = await reqJson<{ group: BotGroup }>(`/api/groups/${encodeURIComponent(groupId)}/resume`, {
    method: "POST",
    body: JSON.stringify({}),
  });
  return data.group;
}

export function connectBotHub(onEvent: (event: BotHubEvent) => void): () => void {
  let closed = false;
  let ws: WebSocket | null = null;
  let timer: number | undefined;

  const open = (): void => {
    if (closed) return;
    const token = getWebToken();
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const target = `${proto}//${window.location.host}/ws/bot-hub` + (token ? `?token=${encodeURIComponent(token)}` : "");
    ws = new WebSocket(target);
    ws.onmessage = (ev) => {
      try {
        onEvent(JSON.parse(String(ev.data)) as BotHubEvent);
      } catch {
        // ignore malformed frames
      }
    };
    ws.onclose = () => {
      if (!closed) {
        timer = window.setTimeout(open, 2000);
      }
    };
  };

  open();
  return () => {
    closed = true;
    if (timer !== undefined) window.clearTimeout(timer);
    ws?.close();
  };
}
