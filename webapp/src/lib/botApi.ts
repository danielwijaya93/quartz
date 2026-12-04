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

export interface BotStateResponse {
  config: BotConfigData;
  agentsMd: string;
  availableMcps: string[];
  availableSkills: string[];
  botDir: string;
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
