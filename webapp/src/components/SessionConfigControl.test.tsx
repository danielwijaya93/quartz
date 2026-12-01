import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SessionConfigControl } from "./SessionConfigControl";

describe("SessionConfigControl", () => {
  it("opens popover and toggles OS Sandbox and Rich UI", async () => {
    const user = userEvent.setup();
    const onToggleSandbox = vi.fn();
    const onRichUiModeChange = vi.fn();

    render(
      <SessionConfigControl
        sandboxed={true}
        onToggleSandbox={onToggleSandbox}
        turnRunning={false}
        richUiMode="markdown"
        onRichUiModeChange={onRichUiModeChange}
        progressEvery={5}
        progressEveryOverride={null}
        globalProgressEvery={5}
        backgroundCheckEvery={300}
        backgroundCheckEveryOverride={null}
        globalBackgroundCheckEvery={300}
      />,
    );

    const trigger = screen.getByRole("button");
    await user.click(trigger);

    const sandboxSwitch = screen.getByRole("switch", { name: "OS Sandbox" });
    expect(sandboxSwitch).toHaveAttribute("aria-checked", "true");
    await user.click(sandboxSwitch);
    expect(onToggleSandbox).toHaveBeenCalledTimes(1);

    const richUiSwitch = screen.getByRole("switch", { name: "Rich UI" });
    expect(richUiSwitch).toHaveAttribute("aria-checked", "false");
    await user.click(richUiSwitch);
    expect(onRichUiModeChange).toHaveBeenCalledWith("rich");
  });

  it("disables OS Sandbox switch while a turn is running", async () => {
    const user = userEvent.setup();
    render(
      <SessionConfigControl
        sandboxed={true}
        onToggleSandbox={vi.fn()}
        turnRunning={true}
        richUiMode="rich"
        onRichUiModeChange={vi.fn()}
        progressEvery={5}
        progressEveryOverride={null}
        globalProgressEvery={5}
        backgroundCheckEvery={300}
        backgroundCheckEveryOverride={null}
        globalBackgroundCheckEvery={300}
      />,
    );

    await user.click(screen.getByRole("button"));
    expect(screen.getByRole("switch", { name: "OS Sandbox" })).toBeDisabled();
  });
});
