import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HeaderBar } from "./HeaderBar";
import { EMPTY_SESSION, type SessionMeta } from "@/lib/transcript";


const SESSION: SessionMeta = {
  ...EMPTY_SESSION,
  sessionId: "01J8ZQ8K4M9V2X3Y5W7T6R0PAB",
  cwd: "/home/daniel/unharness-explore/.worktrees/fix-web-sidebar-first-run",
  model: "claude-sonnet-4-5",
  effort: "high",
};

function renderHeader(overrides: Partial<React.ComponentProps<typeof HeaderBar>> = {}): {
  props: React.ComponentProps<typeof HeaderBar>;
} {
  const props: React.ComponentProps<typeof HeaderBar> = {
    session: SESSION,
    status: "connected",
    richUiMode: "markdown",
    onRichUiModeChange: vi.fn(),
    sidebarOpen: true,
    onToggleSidebar: vi.fn(),
    ...overrides,
  };
  render(<HeaderBar {...props} />);
  return { props };
}

describe("HeaderBar", () => {
  it("omits folder selector, new session button, session id, model/effort, and theme toggle", () => {
    renderHeader();
    expect(screen.queryByText("fix-web-sidebar-first-run")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Switch folder/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start a new session" })).not.toBeInTheDocument();
    expect(screen.queryByText(SESSION.sessionId.slice(-8))).not.toBeInTheDocument();
    expect(screen.queryByText(/claude-sonnet-4-5/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Theme:/ })).not.toBeInTheDocument();
  });

  it("keeps the sidebar toggle labelled", async () => {
    const user = userEvent.setup();
    const { props } = renderHeader({ sidebarOpen: false });

    await user.click(screen.getByRole("button", { name: "Show the session sidebar" }));
    expect(props.onToggleSidebar).toHaveBeenCalled();
  });

  it("renders the git branch chip and session config trigger", () => {
    renderHeader({
      session: { ...SESSION, gitBranch: "feat/p0-ui", sandboxed: true },
      onToggleSandbox: vi.fn(),
    });
    const branchChip = screen.getByLabelText("Git branch feat/p0-ui");
    expect(branchChip).toBeInTheDocument();
    expect(branchChip.closest("li")).not.toHaveClass("hidden");
    expect(screen.getByText("feat/p0-ui")).toBeInTheDocument();

    const sessionBtn = screen.getByRole("button", { name: "Session configuration" });
    expect(sessionBtn).toBeInTheDocument();
    expect(screen.getByText("Session")).toHaveClass("hidden", "sm:inline");
  });

  it("shows Sandbox Off on trigger when sandbox is off and toggles inside session popover", async () => {
    const user = userEvent.setup();
    const onToggleSandbox = vi.fn();
    renderHeader({ session: { ...SESSION, sandboxed: false }, onToggleSandbox });

    const trigger = screen.getByRole("button", { name: "Session configuration" });
    expect(trigger).toHaveTextContent("Sandbox Off");
    expect(trigger).toHaveClass("text-danger");

    await user.click(trigger);
    const sandboxSwitch = screen.getByRole("switch", { name: "OS Sandbox" });
    expect(sandboxSwitch).toHaveAttribute("aria-checked", "false");

    await user.click(sandboxSwitch);
    expect(onToggleSandbox).toHaveBeenCalledTimes(1);
  });

  it("disables OS Sandbox switch inside session popover while a turn is running", async () => {
    const user = userEvent.setup();
    const onToggleSandbox = vi.fn();
    renderHeader({
      session: { ...SESSION, sandboxed: true },
      onToggleSandbox,
      turnRunning: true,
    });

    await user.click(screen.getByRole("button", { name: "Session configuration" }));
    const sandboxSwitch = screen.getByRole("switch", { name: "OS Sandbox" });
    expect(sandboxSwitch).toHaveAttribute("aria-checked", "true");
    expect(sandboxSwitch).toBeDisabled();
  });

  it("supports Rich UI and progress_every presets and reset inside session popover", async () => {
    const user = userEvent.setup();
    const onRichUiModeChange = vi.fn();
    const onSetProgressEvery = vi.fn();
    renderHeader({
      session: {
        ...SESSION,
        sandboxed: true,
        progressEvery: 3,
        progressEveryOverride: 3,
        globalProgressEvery: 5,
      },
      richUiMode: "markdown",
      onRichUiModeChange,
      onSetProgressEvery,
    });

    await user.click(screen.getByRole("button", { name: "Session configuration" }));
    expect(screen.getByRole("dialog", { name: "Session configuration" })).toBeInTheDocument();

    await user.click(screen.getByRole("switch", { name: "Rich UI" }));
    expect(onRichUiModeChange).toHaveBeenCalledWith("rich");

    expect(screen.getByText("Custom (3)")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Reset Progress updates to global default" }));
    expect(onSetProgressEvery).toHaveBeenCalledWith(null);
  });

  it("hides session-specific controls when isGlobalView is true", () => {
    renderHeader({
      session: { ...SESSION, gitBranch: "feat/global-scope", sandboxed: true },
      isGlobalView: true,
    });

    expect(screen.queryByLabelText("Git branch feat/global-scope")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Session configuration" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide the session sidebar" })).toBeInTheDocument();
  });

  it("renders a clickable Reconnect pill when disconnected and onReconnect is provided", async () => {
    const user = userEvent.setup();
    const onReconnect = vi.fn();
    renderHeader({ status: "disconnected", onReconnect });

    const reconnectBtn = screen.getByRole("button", { name: "Reconnect to Quartz" });
    expect(reconnectBtn).toHaveTextContent("Disconnected");
    await user.click(reconnectBtn);
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("elevates header stacking context above main transcript and OpenUI cards", () => {
    renderHeader();
    const header = document.querySelector("header");
    expect(header).toHaveClass("relative", "z-30");
  });
});
