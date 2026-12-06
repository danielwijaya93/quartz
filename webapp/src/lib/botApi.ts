import { authFetch } from "@/lib/authToken";
import { apiUrl } from "@/lib/serverUrl";
import type { BotCreateRequest, BotUpdateRequest } from "@/protocol.generated";

export interface BotConfigData {
  id: string;
  name: string;
  provider: string | null;
  model: string | null;
  effort: string | null;
  richUi: boolean;
  pushNotifications: boolean;
  allowedMcps: string[] | null;
  allowedSkills: string[] | null;
  sessionId: string;
}

export interface BotScheduleItem {
  id: string;
  name: string;
  scheduleText: string;
  cron: string;
  prompt: string;
  script?: string;
  enabled: boolean;
  createdAt: number;
  lastRunAt: number | null;
  lastStatus: string | null;
  lastSummary: string | null;
  nextRunAt: number | null;
}

export interface BotStateResponse {
  config: BotConfigData;
  agentsMd: string;
  availableMcps: string[];
  availableSkills: string[];
  botDir: string;
  schedules?: BotScheduleItem[];
}

export async function fetchBots(): Promise<BotStateResponse[]> {
  const res = await authFetch(apiUrl("/api/bots"));
  if (!res.ok) {
    throw new Error(`Failed to load bots (${res.status})`);
  }
  const data = (await res.json()) as { bots?: BotStateResponse[] };
  return Array.isArray(data.bots) ? data.bots : [];
}

export async function fetchBotState(): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bot"));
  if (!res.ok) {
    throw new Error(`Failed to load bot config (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function createBot(payload: BotCreateRequest): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bots"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to create bot (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function updateBotState(
  payload: BotUpdateRequest,
  botId?: string,
): Promise<BotStateResponse> {
  const path = botId ? `/api/bots/${encodeURIComponent(botId)}` : "/api/bot";
  const res = await authFetch(apiUrl(path), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to save bot config (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function deleteBot(botId: string): Promise<void> {
  const res = await authFetch(apiUrl(`/api/bots/${encodeURIComponent(botId)}`), {
    method: "DELETE",
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to delete bot (${res.status})`);
  }
}

export async function resetBotAgents(botId?: string): Promise<BotStateResponse> {
  const path = botId ? `/api/bots/${encodeURIComponent(botId)}/reset-agents` : "/api/bot/reset-agents";
  const res = await authFetch(apiUrl(path), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  if (!res.ok) {
    throw new Error(`Failed to reset AGENTS.md (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function resetBotChat(botId?: string): Promise<BotStateResponse> {
  const path = botId ? `/api/bots/${encodeURIComponent(botId)}/reset` : "/api/bot/reset";
  const res = await authFetch(apiUrl(path), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  if (!res.ok) {
    throw new Error(`Failed to reset bot chat (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

function schedulesBasePath(botId?: string): string {
  return botId ? `/api/bots/${encodeURIComponent(botId)}/schedules` : "/api/bot/schedules";
}

export async function fetchBotSchedules(botId?: string): Promise<BotScheduleItem[]> {
  const res = await authFetch(apiUrl(schedulesBasePath(botId)));
  if (!res.ok) {
    throw new Error(`Failed to load schedules (${res.status})`);
  }
  const data = (await res.json()) as { schedules?: BotScheduleItem[] };
  return Array.isArray(data.schedules) ? data.schedules : [];
}

export async function createBotSchedule(
  payload: {
    name: string;
    scheduleText: string;
    prompt?: string;
    script?: string;
    enabled?: boolean;
  },
  botId?: string,
): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl(schedulesBasePath(botId)), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to create schedule (${res.status})`);
  }
  const data = (await res.json()) as { schedule: BotScheduleItem };
  return data.schedule;
}

export async function updateBotSchedule(
  id: string,
  payload: {
    name?: string;
    scheduleText?: string;
    prompt?: string;
    script?: string;
    enabled?: boolean;
  },
  botId?: string,
): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl(`${schedulesBasePath(botId)}/${encodeURIComponent(id)}`), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to update schedule (${res.status})`);
  }
  const data = (await res.json()) as { schedule: BotScheduleItem };
  return data.schedule;
}

export async function deleteBotSchedule(id: string, botId?: string): Promise<void> {
  const res = await authFetch(apiUrl(`${schedulesBasePath(botId)}/${encodeURIComponent(id)}`), {
    method: "DELETE",
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to delete schedule (${res.status})`);
  }
}

export async function runBotScheduleNow(id: string, botId?: string): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl(`${schedulesBasePath(botId)}/${encodeURIComponent(id)}/run`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to run schedule (${res.status})`);
  }
  const data = (await res.json()) as { schedule: BotScheduleItem };
  return data.schedule;
}
