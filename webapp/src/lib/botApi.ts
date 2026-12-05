import { authFetch } from "@/lib/authToken";
import { apiUrl } from "@/lib/serverUrl";
import type { BotUpdateRequest } from "@/protocol.generated";

export interface BotConfigData {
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

export async function fetchBotState(): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bot"));
  if (!res.ok) {
    throw new Error(`Failed to load bot config (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function updateBotState(payload: BotUpdateRequest): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bot"), {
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

export async function resetBotAgents(): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bot/reset-agents"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  if (!res.ok) {
    throw new Error(`Failed to reset AGENTS.md (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function resetBotChat(): Promise<BotStateResponse> {
  const res = await authFetch(apiUrl("/api/bot/reset"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  if (!res.ok) {
    throw new Error(`Failed to reset bot chat (${res.status})`);
  }
  return (await res.json()) as BotStateResponse;
}

export async function fetchBotSchedules(): Promise<BotScheduleItem[]> {
  const res = await authFetch(apiUrl("/api/bot/schedules"));
  if (!res.ok) {
    throw new Error(`Failed to load schedules (${res.status})`);
  }
  const data = (await res.json()) as { schedules?: BotScheduleItem[] };
  return Array.isArray(data.schedules) ? data.schedules : [];
}

export async function createBotSchedule(payload: {
  name: string;
  scheduleText: string;
  prompt: string;
  enabled?: boolean;
}): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl("/api/bot/schedules"), {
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
  payload: { name?: string; scheduleText?: string; prompt?: string; enabled?: boolean },
): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl(`/api/bot/schedules/${encodeURIComponent(id)}`), {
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

export async function deleteBotSchedule(id: string): Promise<void> {
  const res = await authFetch(apiUrl(`/api/bot/schedules/${encodeURIComponent(id)}`), {
    method: "DELETE",
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error || `Failed to delete schedule (${res.status})`);
  }
}

export async function runBotScheduleNow(id: string): Promise<BotScheduleItem> {
  const res = await authFetch(apiUrl(`/api/bot/schedules/${encodeURIComponent(id)}/run`), {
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
