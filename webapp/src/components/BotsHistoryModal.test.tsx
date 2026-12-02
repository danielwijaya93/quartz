import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BotsHistoryModal } from "./BotsHistoryModal";
import * as botsApi from "@/lib/botsApi";
import type { BotSpec } from "@/types/bots";

const TEST_BOT: BotSpec = {
  id: "alpha",
  name: "Alpha Bot",
  enabled: true,
  identity: { goal: "Help", responsibility: "" },
  model: {},
  wakeups: {
    quartz: { enabled: true, allow_mentions: true },
    telegram: { enabled: false, allowed_user_ids: [], notify_chat_id: null },
    triggers: [],
    notify_target: "quartz",
    quiet_runs: true,
  },
  tools: { allowed_skills: [], allowed_mcps: [] },
  workspace: { allowed_paths: [], use_worktree: false },
  permissions: { auto_allow: [], require_approval: [] },
};

describe("BotsHistoryModal", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("loads and renders bot wakeup runs", async () => {
    vi.spyOn(botsApi, "fetchBotRuns").mockResolvedValue([
      {
        run_id: "r1",
        bot_id: "alpha",
        source: "telegram",
        sender: "123",
        trust_level: "owner",
        status: "ok",
        summary: "Sent summary",
        created_at: 1000,
        finished_at: 1001,
      },
    ]);

    render(
      <BotsHistoryModal
        open={true}
        bots={[TEST_BOT]}
        onClose={vi.fn()}
        onOpenSession={vi.fn()}
      />,
    );

    await waitFor(() => expect(screen.getByText(/Sent summary/i)).toBeTruthy());
  });
});
