import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { JobsTray } from "./JobsTray";

describe("JobsTray", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders nothing when closed", () => {
    const { container } = render(<JobsTray open={false} onClose={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders non-blocking region with jobs, toggles tail, and closes on button click", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [{ pid: 42, command: "pytest -q", label: "tests", elapsed_s: 65 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ tail: "20 passed" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );

    render(<JobsTray open onClose={onClose} />);
    expect(await screen.findByText(/pid 42 · tests · 1m 5s/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();

    await user.click(screen.getByRole("button", { name: "View Tail" }));
    expect(await screen.findByText("20 passed")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close background jobs" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("ticks elapsed time every second automatically while open", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00.000Z"));

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          jobs: [{ pid: 99, command: "sleep 30", label: "sleep", elapsed_s: 58 }],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    render(<JobsTray open onClose={vi.fn()} />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText(/pid 99 · sleep · 58s/)).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(screen.getByText(/pid 99 · sleep · 1m 1s/)).toBeInTheDocument();

    vi.useRealTimers();
  });

  it("shows Killing… while in flight, refreshes on completion, and surfaces errors", async () => {
    const user = userEvent.setup();
    let resolveKill!: (resp: Response) => void;
    const killPromise = new Promise<Response>((resolve) => {
      resolveKill = resolve;
    });

    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [{ pid: 77, command: "sleep 60", label: "sleep", elapsed_s: 12 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockReturnValueOnce(killPromise)
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ jobs: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );

    render(<JobsTray open onClose={vi.fn()} bgCount={1} />);
    expect(await screen.findByText(/pid 77 · sleep/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Kill" }));
    expect(screen.getByRole("button", { name: "Killing…" })).toBeDisabled();
    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      "/api/jobs/77/kill",
      expect.objectContaining({
        method: "POST",
        headers: expect.objectContaining({ "Content-Type": "application/json" }),
        body: "{}",
      }),
    );

    await act(async () => {
      resolveKill(
        new Response(JSON.stringify({ pid: 77, killed: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });

    expect(await screen.findByText("No subagents or background jobs running.")).toBeInTheDocument();
  });

  it("shows an error alert when killing a job fails and reloads when bgCount changes", async () => {
    const user = userEvent.setup();
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [{ pid: 88, command: "sleep 60", label: "sleep", elapsed_s: 5 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ error: "No active runtime" }), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [{ pid: 88, command: "sleep 60", label: "sleep", elapsed_s: 6 }],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ jobs: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );

    const { rerender } = render(<JobsTray open onClose={vi.fn()} bgCount={1} />);
    expect(await screen.findByText(/pid 88 · sleep/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Kill" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("No active runtime");

    rerender(<JobsTray open onClose={vi.fn()} bgCount={0} />);
    expect(await screen.findByText("No subagents or background jobs running.")).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenCalledTimes(4);
  });

  it("renders subagent badges and lets users queue a mid-run steering message", async () => {
    const user = userEvent.setup();
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [
              {
                pid: 501,
                command: 'quartz -p "build API" --cwd .',
                label: "quartz worker",
                elapsed_s: 25,
                kind: "subagent",
                steerable: true,
                steerCount: 0,
                lastSteer: null,
              },
              {
                pid: 502,
                command: "pytest -q",
                label: "tests",
                elapsed_s: 10,
                kind: "bash",
                steerable: false,
                steerCount: 0,
                lastSteer: null,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ pid: 501, queued: true, text: "Prioritize auth tests", steerCount: 1 }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            jobs: [
              {
                pid: 501,
                command: 'quartz -p "build API" --cwd .',
                label: "quartz worker",
                elapsed_s: 27,
                kind: "subagent",
                steerable: true,
                steerCount: 1,
                lastSteer: "Prioritize auth tests",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );

    render(<JobsTray open onClose={vi.fn()} sessionId="sess-1" bgCount={2} />);
    expect(await screen.findByText("1 subagent")).toBeInTheDocument();
    expect(screen.getByText("1 job")).toBeInTheDocument();

    const steerBtn = screen.getByRole("button", { name: "Steer" });
    await user.click(steerBtn);
    const input = screen.getByLabelText("Steer subagent pid 501");
    await user.type(input, "Prioritize auth tests");
    await user.click(screen.getByRole("button", { name: "Send" }));

    expect(fetchSpy).toHaveBeenNthCalledWith(
      2,
      "/api/jobs/501/steer?sessionId=sess-1",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ text: "Prioritize auth tests" }),
      }),
    );
    expect(await screen.findByText("Steered ×1")).toBeInTheDocument();
    expect(screen.getByText("Prioritize auth tests")).toBeInTheDocument();
  });
});
