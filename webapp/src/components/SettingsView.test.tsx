import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SettingsView } from "./SettingsView";

describe("SettingsView", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders 4 tabs, navigates to Session & Context, and returns via Back to chat", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/health")) {
        return new Response(JSON.stringify({ status: "ok", version: "0.1.0" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          values: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          defaults: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          configPath: "~/.quartz/config.json",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SettingsView onBack={onBack} />);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText("MCP Servers")).toBeNull();
    expect(await screen.findByText("Stored in ~/.quartz/config.json")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Session & Context" }));
    expect(await screen.findByLabelText("Reserve tokens")).toHaveValue("16384");

    await user.click(screen.getByRole("button", { name: "Back to chat" }));
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("shows App notifications instead of Browser notifications inside Capacitor", async () => {
    const serverUrl = await import("../lib/serverUrl");
    vi.spyOn(serverUrl, "isNativeCapacitor").mockReturnValue(true);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/health")) {
        return new Response(JSON.stringify({ status: "ok", version: "0.1.1" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          values: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          defaults: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          configPath: "~/.quartz/config.json",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SettingsView onBack={vi.fn()} />);
    expect(await screen.findByText("App notifications")).toBeInTheDocument();
    expect(screen.queryByText("Browser notifications")).toBeNull();
  });

  it("renders dedicated Notifications section with toggle-able categories", async () => {
    const user = userEvent.setup();
    const posted: Array<{ key: string; value: string }> = [];
    const serverUrl = await import("../lib/serverUrl");
    vi.spyOn(serverUrl, "isNativeCapacitor").mockReturnValue(true);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/health")) {
        return new Response(JSON.stringify({ status: "ok", version: "0.1.1" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/settings") && init?.method === "POST") {
        posted.push(JSON.parse(String(init.body)) as { key: string; value: string });
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          values: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          defaults: { reserve: 16384, keep: 32768, progress: 5, bg: 30 },
          configPath: "~/.quartz/config.json",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SettingsView onBack={vi.fn()} />);
    expect(await screen.findByRole("region", { name: "Notifications" })).toBeInTheDocument();

    const bgSwitch = screen.getByRole("switch", { name: "Background jobs" });
    expect(bgSwitch).toHaveAttribute("aria-checked", "true");
    await user.click(bgSwitch);
    expect(bgSwitch).toHaveAttribute("aria-checked", "false");
    expect(posted).toContainEqual({ key: "notifyBackground", value: "off" });
  });

  it("renders Bots defaults + unified save bar, and Advanced settings", async () => {
    const user = userEvent.setup();
    const posted: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/health")) {
        return new Response(JSON.stringify({ status: "ok", version: "0.21.0" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        posted.push(body);
        return new Response(
          JSON.stringify({
            ok: true,
            message: "Saved.",
            values: {
              reserve: 16384,
              keep: 32000,
              progress: 5,
              bg: 300,
              idle: 2,
              sandboxEnvPassthrough: "MY_APP_ENV",
              botMaxConsecutiveErrors: 7,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          values: {
            reserve: 16384,
            keep: 32000,
            progress: 5,
            bg: 300,
            idle: 2,
            sandboxEnvPassthrough: "MY_APP_ENV",
            botMaxConsecutiveErrors: 5,
          },
          defaults: {
            reserve: 16384,
            keep: 32000,
            progress: 5,
            bg: 300,
            idle: 2,
            sandboxEnvPassthrough: "",
            botMaxConsecutiveErrors: 5,
          },
          recentModels: [{ provider: "google", model: "gemini-4-hydrogen" }],
          configPath: "~/.quartz/config.json",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SettingsView onBack={vi.fn()} />);

    // Bots tab
    await user.click(await screen.findByRole("tab", { name: "Bots" }));
    const errorsInput = await screen.findByLabelText("Default max consecutive errors");
    expect(errorsInput).toHaveValue("5");
    await user.clear(errorsInput);
    await user.type(errorsInput, "7");

    // Unified save bar appears and submits batch updates
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(posted.some((p) => typeof p.updates === "object" && p.updates !== null)).toBe(true);

    // Advanced tab
    await user.click(screen.getByRole("tab", { name: "Advanced" }));
    expect(await screen.findByLabelText("Sandbox env passthrough")).toHaveValue("MY_APP_ENV");
  });

  it("uses tactile pill toggle switches (no On/Off text) and compact tabular numeric inputs with units", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/health")) {
        return new Response(JSON.stringify({ status: "ok", version: "0.21.0" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({
          values: { reserve: 16384, keep: 32000, progress: 5, bg: 300, idle: 2, autoRenameEnabled: true },
          defaults: { reserve: 16384, keep: 32000, progress: 5, bg: 300, idle: 2, autoRenameEnabled: true },
          configPath: "~/.quartz/config.json",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<SettingsView onBack={vi.fn()} />);
    await screen.findByRole("region", { name: "Notifications" });

    // Notification switches use tactile track/thumb primitive, not On/Off text labels
    const turnSwitch = screen.getByRole("switch", { name: "Turn updates" });
    expect(turnSwitch).toHaveAttribute("aria-checked", "true");
    expect(turnSwitch.textContent).toBe("");
    expect(turnSwitch.querySelector("span > span")).not.toBeNull();

    // Session & Context tab: tactile Auto-rename switch + compact tabular-nums inputs with units
    await user.click(screen.getByRole("tab", { name: "Session & Context" }));
    const autoRenameSwitch = await screen.findByRole("switch", { name: "Auto-rename web sessions" });
    expect(autoRenameSwitch).toHaveAttribute("aria-checked", "true");
    expect(autoRenameSwitch.textContent).toBe("");

    const reserveInput = screen.getByLabelText("Reserve tokens");
    expect(reserveInput).toHaveClass("rounded-lg", "w-28", "text-right", "tabular-nums");

    const bgInput = screen.getByLabelText("Background job check (seconds)");
    expect(bgInput).toHaveClass("rounded-lg", "w-24", "text-right", "tabular-nums");

    expect(screen.getAllByText("tokens")).toHaveLength(2);
    expect(screen.getByText("calls")).toBeInTheDocument();
    expect(screen.getByText("s")).toBeInTheDocument();
    expect(screen.getByText("h")).toBeInTheDocument();
  });
});
