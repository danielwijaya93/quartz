import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import type { ServerMessage } from "./protocol";

type Listener = (payload: unknown) => void;

const { FakeConnection, state: mockConnState } = vi.hoisted(() => {
  class FakeConnectionImpl {
    private listeners = new Map<string, Set<Listener>>();
    on(event: string, listener: Listener): () => void {
      let set = this.listeners.get(event);
      if (!set) {
        set = new Set();
        this.listeners.set(event, set);
      }
      set.add(listener);
      return () => set?.delete(listener);
    }
    emit(event: string, payload: unknown): void {
      for (const listener of this.listeners.get(event) ?? []) listener(payload);
    }
    setSystemPromptAppend(): void {}
    sendPrompt(): boolean {
      return true;
    }
    sendSteer(): boolean {
      return true;
    }
    sendPermissionResponse(): boolean {
      return true;
    }
    connect(): void {}
    close(): void {}
  }

  return {
    FakeConnection: FakeConnectionImpl,
    state: { latest: null as FakeConnectionImpl | null },
  };
});

vi.mock("./lib/connection", () => ({
  Connection: class extends FakeConnection {
    constructor() {
      super();
      mockConnState.latest = this;
    }
  },
  resolveSocketUrl: () => "ws://localhost/ws",
}));

import { useQuartz } from "./useQuartz";

describe("useQuartz streaming delta coalescing", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    mockConnState.latest = null;
  });

  it("coalesces multiple text_delta frames into one render per animation frame and flushes before turn_end", () => {
    const rafCallbacks: FrameRequestCallback[] = [];
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      rafCallbacks.push(cb);
      return rafCallbacks.length;
    });
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});

    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return useQuartz();
    });

    const emit = (msg: ServerMessage) => mockConnState.latest!.emit("message", msg);

    act(() => {
      emit({ type: "turn_start", turnId: "t1" });
    });
    const rendersAfterStart = renders;

    // Fire 10 rapid text_delta packets in the same animation frame.
    act(() => {
      for (let i = 0; i < 10; i += 1) {
        emit({ type: "text_delta", text: `tok${i} ` });
      }
    });

    // Should not have re-rendered 10 times before rAF fires.
    expect(renders).toBe(rendersAfterStart);
    expect(rafCallbacks).toHaveLength(1);

    // Flushing the animation frame applies all 10 tokens in one render.
    act(() => {
      rafCallbacks.shift()!(16);
    });
    expect(renders).toBe(rendersAfterStart + 1);
    expect(result.current.state.rows[0]).toMatchObject({
      kind: "assistant",
      text: "tok0 tok1 tok2 tok3 tok4 tok5 tok6 tok7 tok8 tok9 ",
    });

    // Queued deltas arriving right before turn_end must flush BEFORE turn_end so ordering stays intact.
    act(() => {
      emit({ type: "text_delta", text: "final." });
      emit({ type: "turn_end", status: "ok", tokens: 42, elapsedMs: 120 });
    });
    expect(result.current.state.rows[0]).toMatchObject({
      kind: "assistant",
      text: "tok0 tok1 tok2 tok3 tok4 tok5 tok6 tok7 tok8 tok9 final.",
    });
    expect(result.current.state.rows[1]).toMatchObject({ kind: "turn_end", status: "ok" });
    expect(result.current.state.turnRunning).toBe(false);
  });

  it("combines queued messages and sends them as one prompt on normal turn_end", () => {
    const { result } = renderHook(() => useQuartz("ws://test"));
    const emit = (msg: ServerMessage) => mockConnState.latest!.emit("message", msg);
    const sendPrompt = vi.spyOn(mockConnState.latest!, "sendPrompt");

    act(() => {
      emit({ type: "turn_start", turnId: "t1" });
      result.current.enqueuePrompt("first part", []);
      result.current.enqueuePrompt("second part", []);
    });

    expect(result.current.queuedMessages).toHaveLength(2);
    expect(sendPrompt).not.toHaveBeenCalled();

    act(() => {
      emit({ type: "turn_end", status: "ok", tokens: 10, elapsedMs: 100 });
    });

    expect(result.current.queuedMessages).toHaveLength(0);
    expect(sendPrompt).toHaveBeenCalledWith("first part\n\nsecond part", []);
  });

  it("keeps queued messages if the running turn was aborted", () => {
    const { result } = renderHook(() => useQuartz("ws://test"));
    const emit = (msg: ServerMessage) => mockConnState.latest!.emit("message", msg);
    const sendPrompt = vi.spyOn(mockConnState.latest!, "sendPrompt");

    act(() => {
      emit({ type: "turn_start", turnId: "t1" });
      result.current.enqueuePrompt("hold on", []);
      emit({ type: "turn_end", status: "aborted", tokens: 5, elapsedMs: 50 });
    });

    expect(result.current.queuedMessages).toHaveLength(1);
    expect(sendPrompt).not.toHaveBeenCalled();
  });

  it("queues prompt instead of dropping it when sendPrompt returns false and flushes on reconnect", () => {
    const { result } = renderHook(() => useQuartz("ws://test"));
    const emit = (msg: ServerMessage) => mockConnState.latest!.emit("message", msg);
    const sendPrompt = vi
      .spyOn(mockConnState.latest!, "sendPrompt")
      .mockReturnValueOnce(false)
      .mockReturnValueOnce(true);

    act(() => {
      result.current.prompt("offline message", []);
    });

    // Must not falsely echo as sent; instead queued for delivery on reconnect.
    expect(result.current.state.rows).toHaveLength(0);
    expect(result.current.queuedMessages).toHaveLength(1);
    expect(result.current.queuedMessages[0]?.text).toBe("offline message");

    act(() => {
      emit({
        type: "session_state",
        sessionId: "s1",
        cwd: "/repo",
        model: "gpt-4o",
        effort: "medium",
        messages: [],
        turnRunning: false,
        commands: [],
      });
    });

    expect(sendPrompt).toHaveBeenCalledTimes(2);
    expect(result.current.queuedMessages).toHaveLength(0);
    expect(result.current.state.rows).toContainEqual(
      expect.objectContaining({ kind: "user", text: "offline message" }),
    );
  });

  it("surfaces a non-fatal error when steer or permission response fails while disconnected", () => {
    const { result } = renderHook(() => useQuartz("ws://test"));
    vi.spyOn(mockConnState.latest!, "sendSteer").mockReturnValue(false);
    vi.spyOn(mockConnState.latest!, "sendPermissionResponse").mockReturnValue(false);

    act(() => {
      result.current.steer("turn left");
      result.current.respondPermission("req-1", "allow_once");
    });

    const errors = result.current.state.rows.filter((r) => r.kind === "error");
    expect(errors).toHaveLength(2);
    expect(errors[0]).toMatchObject({ fatal: false, message: expect.stringContaining("steering") });
    expect(errors[1]).toMatchObject({ fatal: false, message: expect.stringContaining("permission") });
  });
});
