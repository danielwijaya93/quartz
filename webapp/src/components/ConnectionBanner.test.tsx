import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { ConnectionBanner } from "./ConnectionBanner";

describe("ConnectionBanner", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("stays hidden when connected and reveals connecting banner after delay", () => {
    vi.useFakeTimers();
    const { rerender } = render(<ConnectionBanner status="connected" delayMs={500} />);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    rerender(<ConnectionBanner status="connecting" delayMs={500} />);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(screen.getByRole("status")).toHaveTextContent("Reconnecting to Quartz");

    rerender(<ConnectionBanner status="connected" delayMs={500} />);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("shows disconnected copy immediately when delayMs is 0", () => {
    render(<ConnectionBanner status="disconnected" delayMs={0} />);
    expect(screen.getByRole("status")).toHaveTextContent("Disconnected from Quartz");
  });
});
