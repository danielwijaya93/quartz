import { authFetch } from "./authToken";
import { apiUrl } from "./serverUrl";
import type {
  BotApprovalRecord,
  BotCreatorDraftResponse,
  BotFormValues,
  BotRunRecord,
  BotSnapshotRecord,
  BotSpec,
} from "@/types/bots";

const JSON_HEADERS = { "Content-Type": "application/json" } as const;

export class BotsApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "BotsApiError";
    this.status = status;
  }
}

async function readErrorMessage(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (typeof body === "object" && body !== null) {
      const msg =
        (body as { error?: unknown; detail?: unknown }).error ??
        (body as { detail?: unknown }).detail;
      if (typeof msg === "string" && msg !== "") return msg;
    }
  } catch {
    // Non-JSON error body; fall back to HTTP status.
  }
  return `${response.status} ${response.statusText}`.trim();
}

export async function fetchBots(signal?: AbortSignal): Promise<BotSpec[]> {
  let response: Response;
  try {
    response = await authFetch(apiUrl("/api/bots"), signal ? { signal } : undefined);
  } catch {
    return [];
  }
  if (response.status === 404 || response.status === 501) {
    return [];
  }
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body: unknown = await response.json();
  if (Array.isArray(body)) return body as BotSpec[];
  if (typeof body === "object" && body !== null && Array.isArray((body as { bots?: unknown }).bots)) {
    return (body as { bots: BotSpec[] }).bots;
  }
  return [];
}

export async function createBot(payload: BotFormValues): Promise<BotSpec> {
  const response = await authFetch(apiUrl("/api/bots"), {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body: unknown = await response.json();
  if (typeof body === "object" && body !== null && "bot" in body) {
    return (body as { bot: BotSpec }).bot;
  }
  return body as BotSpec;
}

export async function updateBot(id: string, payload: Partial<BotFormValues>): Promise<BotSpec> {
  const response = await authFetch(apiUrl(`/api/bots/${encodeURIComponent(id)}`), {
    method: "PATCH",
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body: unknown = await response.json();
  if (typeof body === "object" && body !== null && "bot" in body) {
    return (body as { bot: BotSpec }).bot;
  }
  return body as BotSpec;
}

export async function toggleBot(id: string, enabled: boolean): Promise<BotSpec> {
  return updateBot(id, { enabled, reason: enabled ? "enable bot" : "disable bot" });
}

export async function runBotNow(
  id: string,
): Promise<{ ok: boolean; queued: boolean; eventId: string }> {
  const response = await authFetch(apiUrl(`/api/bots/${encodeURIComponent(id)}/run`), {
    method: "POST",
    headers: JSON_HEADERS,
    body: "{}",
  });
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  return (await response.json()) as { ok: boolean; queued: boolean; eventId: string };
}

export async function deleteBot(id: string): Promise<void> {
  const response = await authFetch(apiUrl(`/api/bots/${encodeURIComponent(id)}`), {
    method: "DELETE",
  });
  if (!response.ok && response.status !== 404) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
}

export async function fetchBotRuns(
  botId: string,
  limit = 50,
  signal?: AbortSignal,
): Promise<BotRunRecord[]> {
  const qs = new URLSearchParams({ limit: String(limit) }).toString();
  const response = await authFetch(
    apiUrl(`/api/bots/${encodeURIComponent(botId)}/runs?${qs}`),
    signal ? { signal } : undefined,
  );
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { runs?: unknown };
  return Array.isArray(body.runs) ? (body.runs as BotRunRecord[]) : [];
}

export async function fetchBotSnapshots(
  botId: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<BotSnapshotRecord[]> {
  const qs = new URLSearchParams({ limit: String(limit) }).toString();
  const response = await authFetch(
    apiUrl(`/api/bots/${encodeURIComponent(botId)}/snapshots?${qs}`),
    signal ? { signal } : undefined,
  );
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { snapshots?: unknown };
  return Array.isArray(body.snapshots) ? (body.snapshots as BotSnapshotRecord[]) : [];
}

export async function rollbackBotSnapshot(botId: string, snapshotId: number): Promise<BotSpec> {
  const response = await authFetch(
    apiUrl(`/api/bots/${encodeURIComponent(botId)}/rollback/${snapshotId}`),
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: "{}",
    },
  );
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { bot: BotSpec };
  return body.bot;
}

export async function fetchBotMemory(botId: string, signal?: AbortSignal): Promise<string> {
  const response = await authFetch(
    apiUrl(`/api/bots/${encodeURIComponent(botId)}/memory`),
    signal ? { signal } : undefined,
  );
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { memoryMd?: string };
  return typeof body.memoryMd === "string" ? body.memoryMd : "";
}

export async function updateBotMemory(
  botId: string,
  memoryMd: string,
  reason = "user memory update",
): Promise<string> {
  const response = await authFetch(apiUrl(`/api/bots/${encodeURIComponent(botId)}/memory`), {
    method: "PUT",
    headers: JSON_HEADERS,
    body: JSON.stringify({ memoryMd, reason }),
  });
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { memoryMd?: string };
  return typeof body.memoryMd === "string" ? body.memoryMd : memoryMd;
}

export async function draftBotFromPrompt(payload: {
  prompt: string;
  name?: string;
  id?: string;
  defaultCwd?: string;
}): Promise<BotCreatorDraftResponse> {
  const response = await authFetch(apiUrl("/api/bots/creator/draft"), {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  return (await response.json()) as BotCreatorDraftResponse;
}

export async function fetchBotApprovals(
  botId?: string,
  signal?: AbortSignal,
): Promise<BotApprovalRecord[]> {
  const path = botId
    ? `/api/bots/approvals?bot_id=${encodeURIComponent(botId)}`
    : "/api/bots/approvals";
  const response = await authFetch(apiUrl(path), signal ? { signal } : undefined);
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  const body = (await response.json()) as { approvals?: unknown };
  return Array.isArray(body.approvals) ? (body.approvals as BotApprovalRecord[]) : [];
}

export async function resolveBotApproval(
  requestId: string,
  decision: "allow" | "deny" | "always_allow",
  actor = "user",
): Promise<{ ok: boolean; resolved: boolean; request: BotApprovalRecord }> {
  const response = await authFetch(
    apiUrl(`/api/bots/approvals/${encodeURIComponent(requestId)}/resolve`),
    {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ decision, actor }),
    },
  );
  if (!response.ok) {
    throw new BotsApiError(await readErrorMessage(response), response.status);
  }
  return (await response.json()) as { ok: boolean; resolved: boolean; request: BotApprovalRecord };
}

export const draftBotFromCreator = draftBotFromPrompt;
