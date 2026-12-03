import { authFetch } from "./authToken";
import { apiUrl } from "./serverUrl";

export interface ModelProvider {
  id: string;
  label: string;
  ready: boolean;
  status: string;
  models: string[];
  efforts: string[];
  modelEfforts?: Record<string, string[]>;
  defaultModel: string;
  defaultEffort: string;
}

export interface ModelsPayload {
  current: {
    provider: string;
    model: string;
    effort: string;
  };
  providers: ModelProvider[];
}

const MODELS_FRESH_MS = 60_000;
const MODELS_CACHE_TTL_MS = 5 * 60_000;

let cachedModels: { payload: ModelsPayload; fetchedAt: number } | null = null;
let inflightFetch: Promise<ModelsPayload> | null = null;

/** Return cached model catalog if still within TTL (for instant dialog open). */
export function getCachedModels(): ModelsPayload | null {
  if (!cachedModels) return null;
  if (Date.now() - cachedModels.fetchedAt > MODELS_CACHE_TTL_MS) return null;
  return cachedModels.payload;
}

/** True when the cached model catalog is fresh enough to skip background revalidation. */
export function isModelsCacheFresh(): boolean {
  if (!cachedModels) return false;
  return Date.now() - cachedModels.fetchedAt <= MODELS_FRESH_MS;
}

/** Update the cached current model/effort immediately after a switch. */
export function updateCachedCurrentModel(provider: string, model: string, effort: string): void {
  if (!cachedModels) return;
  cachedModels = {
    fetchedAt: cachedModels.fetchedAt,
    payload: {
      ...cachedModels.payload,
      current: { provider, model, effort },
    },
  };
}

/** Clear cached model catalog (used in tests and explicit reloads). */
export function clearModelsCache(): void {
  cachedModels = null;
  inflightFetch = null;
}

export async function fetchModels(
  sessionId?: string,
  options?: { force?: boolean },
): Promise<ModelsPayload> {
  if (!options?.force && inflightFetch) {
    return inflightFetch;
  }
  const path = sessionId
    ? `/api/models?sessionId=${encodeURIComponent(sessionId)}`
    : "/api/models";
  const req = (async () => {
    const res = await authFetch(apiUrl(path));
    if (!res.ok) throw new Error(`Failed to fetch models (${res.status})`);
    const payload = (await res.json()) as ModelsPayload;
    cachedModels = { payload, fetchedAt: Date.now() };
    return payload;
  })();
  inflightFetch = req;
  try {
    return await req;
  } finally {
    if (inflightFetch === req) {
      inflightFetch = null;
    }
  }
}

/** Quietly warm the model catalog cache (e.g. on model-button hover/focus). */
export function prefetchModels(sessionId?: string): void {
  if (getCachedModels() !== null || inflightFetch !== null) return;
  void fetchModels(sessionId).catch(() => {
    /* Best-effort warmup; dialog open will surface any real error. */
  });
}

export async function selectModel(
  provider: string,
  model?: string,
  effort?: string,
  sessionId?: string,
): Promise<{ ok: boolean; message?: string; error?: string }> {
  const res = await authFetch(apiUrl("/api/models/select"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ provider, model, effort, ...(sessionId ? { sessionId } : {}) }),
  });
  return res.json() as Promise<{ ok: boolean; message?: string; error?: string }>;
}
