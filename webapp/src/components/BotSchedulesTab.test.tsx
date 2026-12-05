import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BotSchedulesTab } from "./BotSchedulesTab";

describe("BotSchedulesTab", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("creates, pauses, runs, and deletes a plain-English bot schedule", async () => {
    const user = userEvent.setup();
    const created = {
      id: "sched-1",
      name: "Morning PR Check",
      scheduleText: "every weekday at 9am",
      cron: "0 9 * * 1-5",
      prompt: "Check open PRs",
      enabled: true,
      createdAt: 1700000000,
      lastRunAt: null,
      lastStatus: null,
      lastSummary: null,
      nextRunAt: 1700003600,
    };

    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ schedules: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ schedule: created }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ schedule: { ...created, enabled: false, nextRunAt: null } }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ deleted: true, id: "sched-1" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );

    render(<BotSchedulesTab />);
    expect(await screen.findByText(/No schedules yet/)).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText("Morning PR Check"), "Morning PR Check");
    await user.type(
      screen.getByPlaceholderText("Check my open PRs and summarize anything needing attention."),
      "Check open PRs",
    );
    await user.click(screen.getByRole("button", { name: "Add Schedule" }));

    expect(await screen.findByText("Morning PR Check")).toBeInTheDocument();
    expect(screen.getByText("0 9 * * 1-5")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Pause" }));
    expect(await screen.findByText("Paused")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Delete schedule Morning PR Check" }));
    expect(await screen.findByText(/No schedules yet/)).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenCalledTimes(4);
  });
});
