import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { WatcherControl, watcherPillSummary } from "./WatcherControl";
import type { WatcherState } from "../protocol";

function makeWatcher(overrides: Partial<WatcherState> = {}): WatcherState {
  return {
    configured: true,
    provider: "google",
    model: "gemini-2.5-flash",
    mode: "goal",
    status: "idle",
    goal: "Finish PR 6",
    promptTemplate: "Continue",
    delaySeconds: 15,
    maxTurns: 5,
    turnCount: 2,
    nudgesUsed: 1,
    maxNudges: 5,
    paused: false,
    countdownRemaining: 0,
    lastReason: "",
    ...overrides,
  };
}

describe("WatcherControl", () => {
  it("formats pill summaries and hides when mode is off", () => {
    expect(watcherPillSummary(makeWatcher())).toBe("Goal 2/5");
    expect(watcherPillSummary(makeWatcher({ mode: "loop", turnCount: 1, maxTurns: 3 }))).toBe("Loop 1/3");
    expect(watcherPillSummary(makeWatcher({ mode: "auto", configured: false }))).toBe("Setup");

    const { container } = render(
      <WatcherControl watcher={makeWatcher({ mode: "off" })} onConfigure={vi.fn()} onAction={vi.fn()} />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("opens popover and dispatches Clear Goal and Apply actions", async () => {
    const user = userEvent.setup();
    const onConfigure = vi.fn();
    const onAction = vi.fn();
    render(<WatcherControl watcher={makeWatcher()} onConfigure={onConfigure} onAction={onAction} />);

    await user.click(screen.getByRole("button", { name: "Turn Watcher controls" }));
    expect(screen.getByRole("dialog", { name: "Session Turn Watcher Settings" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear Goal" }));
    expect(onAction).toHaveBeenCalledWith("clear");

    await user.click(screen.getByRole("button", { name: "Turn Watcher controls" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onConfigure).toHaveBeenCalledWith(
      expect.objectContaining({ mode: "goal", goal: "Finish PR 6", delaySeconds: 15, maxTurns: 5 }),
    );
  });
});
