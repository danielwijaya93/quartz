import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BotRunBanner } from "./BotRunBanner";
import type { BotRunRecord, BotSpec } from "@/types/bots";

describe("BotRunBanner", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders bot run status and actions", () => {
    const bot: BotSpec = {
      id: "alpha",
      name: "Alpha Bot",
      enabled: true,
      identity: { goal: "Run checks", responsibility: "" },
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
    const run: BotRunRecord = {
      run_id: "run-1",
      bot_id: "alpha",
      source: "cron",
      sender: "cron",
      trust_level: "owner",
      status: "ok",
      summary: "All good",
      created_at: 1000,
      finished_at: 1002,
      session_id: "sess-1",
    };
    const onEditBot = vi.fn();

    render(
      <BotRunBanner
        run={run}
        bot={bot}
        isRunning={false}
        onOpenHistory={vi.fn()}
        onEditBot={onEditBot}
        onRerun={vi.fn()}
      />,
    );

    expect(screen.getByText(/Alpha Bot/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Edit/i }));
    expect(onEditBot).toHaveBeenCalledWith(bot);
  });
});
