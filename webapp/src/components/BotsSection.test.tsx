import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BotsSection } from "./BotsSection";
import type { BotSpec } from "@/types/bots";

function makeBot(overrides: Partial<BotSpec> = {}): BotSpec {
  return {
    id: "inbox-triage",
    name: "Inbox Triage",
    enabled: true,
    identity: { goal: "Triage urgent messages", responsibility: "Summarize only" },
    model: { provider: "google", model: "gemini-2.5-flash", effort: "medium" },
    wakeups: {
      quartz: { enabled: true, allow_mentions: true },
      telegram: { enabled: false, allowed_user_ids: [], notify_chat_id: null },
      triggers: [{ id: "morning", type: "cron", instruction: "Run", expression: "0 9 * * *", timezone: "UTC", secret_name: "", event_filter: "", poll_url: "", interval_seconds: 300 }],
      notify_target: "quartz",
      quiet_runs: true,
    },
    tools: { allowed_skills: ["summarize"], allowed_mcps: ["gmail"] },
    workspace: { allowed_paths: ["~/notes"], use_worktree: false },
    permissions: { auto_allow: ["read_email"], require_approval: ["send_email"] },
    ...overrides,
  };
}

describe("BotsSection", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders empty state with New Bot button", () => {
    const onCreateBot = vi.fn();
    render(
      <BotsSection
        bots={[]}
        onCreateBot={onCreateBot}
        onToggleBot={vi.fn()}
        onDeleteBot={vi.fn()}
      />,
    );
    expect(screen.getByText(/No bots configured/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Create Bot/i }));
    expect(onCreateBot).toHaveBeenCalledTimes(1);
  });

  it("renders bot actions (pause, run, delete)", () => {
    const bot = makeBot();
    const onToggleBot = vi.fn();
    const onRunBot = vi.fn();
    const onDeleteBot = vi.fn();

    render(
      <BotsSection
        bots={[bot]}
        onCreateBot={vi.fn()}
        onToggleBot={onToggleBot}
        onRunBot={onRunBot}
        onDeleteBot={onDeleteBot}
      />,
    );

    expect(screen.getByText("Inbox Triage")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Pause Inbox Triage/i }));
    expect(onToggleBot).toHaveBeenCalledWith("inbox-triage", false);

    fireEvent.click(screen.getByRole("button", { name: /Run Inbox Triage now/i }));
    expect(onRunBot).toHaveBeenCalledWith("inbox-triage");

    fireEvent.click(screen.getByRole("button", { name: /Delete Inbox Triage/i }));
    expect(onDeleteBot).toHaveBeenCalledWith("inbox-triage");
  });
});
