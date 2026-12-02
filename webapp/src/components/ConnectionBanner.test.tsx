import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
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

  it("renders a clickable Reconnect button when disconnected and triggers reconnect", () => {
    const onReconnect = vi.fn();
    render(<ConnectionBanner status="disconnected" delayMs={0} onReconnect={onReconnect} />);

    const btn = screen.getByRole("button", { name: "Reconnect to Quartz" });
    fireEvent.click(btn);
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("dispatches online event on Reconnect click when onReconnect is omitted, and hides button while connecting", () => {
    const onlineSpy = vi.fn();
    window.addEventListener("online", onlineSpy);
    try {
      const { rerender } = render(<ConnectionBanner status="disconnected" delayMs={0} />);
      fireEvent.click(screen.getByRole("button", { name: "Reconnect to Quartz" }));
      expect(onlineSpy).toHaveBeenCalledTimes(1);

      rerender(<ConnectionBanner status="connecting" delayMs={0} />);
      expect(screen.queryByRole("button", { name: "Reconnect to Quartz" })).not.toBeInTheDocument();
    } finally {
      window.removeEventListener("online", onlineSpy);
    }
  });
});
