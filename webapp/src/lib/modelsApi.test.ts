import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearModelsCache,
  fetchModels,
  getCachedModels,
  isModelsCacheFresh,
  prefetchModels,
  updateCachedCurrentModel,
  type ModelsPayload,
} from "./modelsApi";

const samplePayload: ModelsPayload = {
  current: { provider: "google", model: "gemini-2.5-pro", effort: "medium" },
  providers: [
    {
      id: "google",
      label: "Google Antigravity",
      ready: true,
      status: "logged in",
      models: ["gemini-2.5-pro", "gemini-2.5-flash"],
      efforts: ["low", "medium", "high"],
      defaultModel: "gemini-2.5-pro",
      defaultEffort: "medium",
    },
  ],
};

describe("modelsApi cache & prefetch", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearModelsCache();
  });

  afterEach(() => {
    clearModelsCache();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("caches fetched models, tracks freshness vs stale TTL, and updates current selection", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify(samplePayload), { status: 200 }),
    );

    expect(getCachedModels()).toBeNull();
    expect(isModelsCacheFresh()).toBe(false);

    const payload = await fetchModels("s-1");
    expect(payload.current.model).toBe("gemini-2.5-pro");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(getCachedModels()).toEqual(samplePayload);
    expect(isModelsCacheFresh()).toBe(true);

    updateCachedCurrentModel("google", "gemini-2.5-flash", "high");
    expect(getCachedModels()?.current).toEqual({
      provider: "google",
      model: "gemini-2.5-flash",
      effort: "high",
    });

    // After 61s, cache is still usable (SWR) but no longer fresh.
    vi.advanceTimersByTime(61_000);
    expect(getCachedModels()).not.toBeNull();
    expect(isModelsCacheFresh()).toBe(false);

    // After 5m+, cache expires.
    vi.advanceTimersByTime(5 * 60_000);
    expect(getCachedModels()).toBeNull();
  });

  it("deduplicates concurrent fetches and skips prefetch when warm", async () => {
    let resolveResp!: (r: Response) => void;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(
      () => new Promise<Response>((resolve) => { resolveResp = resolve; }),
    );

    const p1 = fetchModels("s-1");
    const p2 = fetchModels("s-1");
    prefetchModels("s-1");
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    resolveResp(new Response(JSON.stringify(samplePayload), { status: 200 }));
    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1).toEqual(samplePayload);
    expect(r2).toEqual(samplePayload);

    // Warm cache skips prefetch.
    prefetchModels("s-1");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });
});
