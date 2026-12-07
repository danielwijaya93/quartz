import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BotConfigModal } from "./BotConfigModal";
import type { BotStateResponse } from "@/lib/botApi";
import type { ModelsPayload } from "@/lib/modelsApi";

const fetchModelsMock = vi.fn<(sessionId?: string) => Promise<ModelsPayload>>();

vi.mock("@/lib/modelsApi", () => ({
  fetchModels: (sessionId?: string) => fetchModelsMock(sessionId),
}));

const modelsPayload: ModelsPayload = {
  current: { provider: "opencode", model: "minimax-m4", effort: "high" },
  providers: [
    {
      id: "opencode",
      label: "OpenCode Go (API Key)",
      ready: true,
      status: "logged in",
      models: ["minimax-m3", "minimax-m4"],
      efforts: ["low", "medium", "high"],
      modelEfforts: { "minimax-m4": ["low", "medium", "high", "xhigh", "max"] },
      defaultModel: "minimax-m4",
      defaultEffort: "high",
    },
  ],
};

const botState: BotStateResponse = {
  config: {
    id: "bot-1",
    name: "Chief of Staff",
    provider: "opencode",
    model: "minimax-m4",
    effort: "high",
    richUi: true,
    pushNotifications: true,
    allowedMcps: null,
    allowedSkills: null,
    sessionId: "s-1",
  },
  agentsMd: "# Bot",
  availableMcps: [],
  availableSkills: [],
  botDir: "/bots/chief",
  schedules: [],
};

function renderModal(): void {
  render(
    <BotConfigModal
      open={true}
      botState={botState}
      onClose={vi.fn()}
      onUpdated={vi.fn()}
      onSelectSession={vi.fn()}
    />,
  );
}

async function effortOptionValues(): Promise<string[]> {
  const select = (await screen.findByLabelText("Effort")) as HTMLSelectElement;
  return [...select.options].map((o) => o.value);
}

describe("BotConfigModal effort selector", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchModelsMock.mockResolvedValue(modelsPayload);
  });

  it("lists the levels the provider reports for the selected model", async () => {
    renderModal();
    await waitFor(async () => {
      expect(await effortOptionValues()).toEqual(["", "low", "medium", "high", "xhigh", "max"]);
    });
  });

  it("falls back to the provider levels when a model has no per-model list", async () => {
    const user = userEvent.setup();
    renderModal();
    await waitFor(async () => {
      expect(await effortOptionValues()).toEqual(["", "low", "medium", "high", "xhigh", "max"]);
    });
    await user.selectOptions(screen.getByLabelText("Model"), "minimax-m3");
    await waitFor(async () => {
      expect(await effortOptionValues()).toEqual(["", "low", "medium", "high"]);
    });
  });

  it("keeps a saved level selectable when the catalog no longer lists it", async () => {
    fetchModelsMock.mockResolvedValue({
      ...modelsPayload,
      providers: [{ ...modelsPayload.providers[0]!, modelEfforts: {} }],
    });
    renderModal();
    await waitFor(async () => {
      expect(await effortOptionValues()).toContain("high");
    });
  });

  it("offers only Default before the catalog loads", async () => {
    fetchModelsMock.mockReturnValue(new Promise(() => {}));
    renderModal();
    expect(await effortOptionValues()).toEqual([""]);
  });
});
