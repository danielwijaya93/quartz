import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CreateBotModal } from "./CreateBotModal";
import * as botsApi from "@/lib/botsApi";

describe("CreateBotModal (One-Time Bot Creator)", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("does not render when closed", () => {
    const { container } = render(
      <CreateBotModal open={false} onClose={vi.fn()} onSubmit={vi.fn()} />,
    );
    expect(container.innerHTML).toBe("");
  });

  it("drafts a bot from prompt and confirms creation", async () => {
    const draftSpy = vi.spyOn(botsApi, "draftBotFromCreator").mockResolvedValue({
      createOnly: true,
      secretNames: [],
      preview: {},
      spec: {
        id: "daily-standup",
        name: "Daily Standup",
        enabled: true,
        identity: { goal: "Summarize git commits", responsibility: "" },
        model: {},
        wakeups: {
          quartz: { enabled: true, allow_mentions: true },
          telegram: { enabled: false, allowed_user_ids: [], notify_chat_id: null },
          triggers: [],
          notify_target: "quartz",
          quiet_runs: true,
        },
        tools: { allowed_skills: ["summarize"], allowed_mcps: [] },
        workspace: { allowed_paths: [], use_worktree: false },
        permissions: { auto_allow: [], require_approval: ["git push"] },
      },
    });
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const onClose = vi.fn();

    render(<CreateBotModal open={true} onClose={onClose} onSubmit={onSubmit} />);

    fireEvent.change(screen.getByPlaceholderText(/Check open GitHub issues/i), {
      target: { value: "Summarize my git commits daily" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Draft Bot Preview/i }));

    await waitFor(() => expect(draftSpy).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByText(/Confirm & Create Bot/i)).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: /Confirm & Create Bot/i }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });
});
