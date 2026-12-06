import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { handOffPrompt } from "@/lib/commandText";
import { Composer } from "./Composer";

function setup(overrides: Partial<React.ComponentProps<typeof Composer>> = {}) {
  const onSubmit = vi.fn();
  const onSteer = vi.fn();
  const onCancel = vi.fn();
  const onOpenPalette = vi.fn();
  render(
    <Composer
      connection="connected"
      turnRunning={false}
      fatalError={null}
      onSubmit={onSubmit}
      onSteer={onSteer}
      onCancel={onCancel}
      onOpenPalette={onOpenPalette}
      {...overrides}
    />,
  );
  return { onSubmit, onSteer, onCancel, onOpenPalette };
}

describe("Composer", () => {
  it("submits on Enter and clears the draft", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("hello{Enter}");
    expect(onSubmit).toHaveBeenCalledWith("hello", []);
    expect(textarea).toHaveValue("");
  });

  it("inserts a newline on Shift+Enter instead of submitting", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("line one{Shift>}{Enter}{/Shift}line two");
    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("line one\nline two");
  });

  it("inserts a newline on Enter on coarse-pointer (mobile) devices instead of submitting", async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query === "(pointer: coarse)",
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    try {
      const user = userEvent.setup();
      const { onSubmit } = setup();
      const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
      expect(textarea).toHaveAttribute("enterkeyhint", "enter");
      await user.click(textarea);
      await user.keyboard("line one{Enter}line two");
      expect(onSubmit).not.toHaveBeenCalled();
      expect(textarea).toHaveValue("line one\nline two");

      await user.click(screen.getByRole("button", { name: "Send prompt" }));
      expect(onSubmit).toHaveBeenCalledWith("line one\nline two", []);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it("steers instead of prompting while a turn runs", async () => {
    const user = userEvent.setup();
    const { onSubmit, onSteer } = setup({ turnRunning: true });
    const textarea = screen.getByRole("textbox", { name: "Steer the running turn" });
    await user.click(textarea);
    await user.keyboard("turn left{Enter}");
    expect(onSteer).toHaveBeenCalledWith("turn left");
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("labels the button Steer while a turn runs", () => {
    setup({ turnRunning: true });
    expect(screen.getByRole("button", { name: "Steer the running turn" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel the running turn" })).toBeInTheDocument();
  });

  it("cancels the running turn on Escape", async () => {
    const user = userEvent.setup();
    const { onCancel } = setup({ turnRunning: true });
    const textarea = screen.getByRole("textbox", { name: "Steer the running turn" });
    await user.click(textarea);
    await user.keyboard("{Escape}");
    expect(onCancel).toHaveBeenCalled();
  });

  it("clears the draft on Escape when idle", async () => {
    const user = userEvent.setup();
    setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("draft{Escape}");
    expect(textarea).toHaveValue("");
  });

  it("opens the palette when / is typed into an empty draft", async () => {
    const user = userEvent.setup();
    const { onOpenPalette } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/");
    expect(onOpenPalette).toHaveBeenCalled();
    expect(textarea).toHaveValue("");
  });

  it("recalls the previous prompt on ArrowUp", async () => {
    const user = userEvent.setup();
    setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("first{Enter}");
    await user.keyboard("{ArrowUp}");
    expect(textarea).toHaveValue("first");
  });

  it("is disabled and explains why when disconnected", () => {
    setup({ connection: "disconnected" });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    expect(textarea).toBeDisabled();
    expect(textarea).toHaveAttribute("placeholder", expect.stringContaining("Disconnected"));
  });

  it("blocks input after a fatal error", () => {
    setup({ fatalError: "auth failed" });
    expect(screen.getByRole("textbox")).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("auth failed");
  });

  it("attaches an image and sends it with the prompt", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const file = new File([new Uint8Array([137, 80, 78, 71])], "x.png", { type: "image/png" });
    const input = screen.getByLabelText("File upload");
    await user.upload(input, file);
    expect(await screen.findByAltText("Pending attachment 1")).toBeInTheDocument();

    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("look{Enter}");
    expect(onSubmit).toHaveBeenCalledTimes(1);
    const [text, images] = onSubmit.mock.calls[0] as [string, { mimeType: string; data: string }[]];
    expect(text).toBe("look");
    expect(images).toHaveLength(1);
    expect(images[0]?.mimeType).toBe("image/png");
    // Base64 payload, no `data:` prefix: what the protocol asks for.
    expect(images[0]?.data).not.toContain("data:");
  });

  it("takes a slash draft back from the palette, caret at the end", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);

    // The palette decides this text was never a command and hands it back whole.
    handOffPrompt("etc/");

    await waitFor(() => expect(textarea).toHaveValue("/etc/"));
    expect(textarea).toHaveFocus();
    expect((textarea as HTMLTextAreaElement).selectionStart).toBe(5);

    await user.keyboard("hosts says what?{Enter}");
    expect(onSubmit).toHaveBeenCalledWith("/etc/hosts says what?", []);
  });

  it("appends the handed-back text to a draft that already spans lines", async () => {
    const user = userEvent.setup();
    setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("first{Shift>}{Enter}{/Shift}");

    handOffPrompt("etc/");

    await waitFor(() => expect(textarea).toHaveValue("first\n/etc/"));
  });

  it("never opens the palette when a pasted draft starts with a slash", async () => {
    const user = userEvent.setup();
    const { onOpenPalette } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });

    await user.click(textarea);
    await user.paste("/etc/hosts says what?");

    expect(textarea).toHaveValue("/etc/hosts says what?");
    expect(onOpenPalette).not.toHaveBeenCalled();
  });

  it("opens the palette again for a slash typed after Escape", async () => {
    const user = userEvent.setup();
    const { onOpenPalette } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);

    await user.keyboard("/");
    expect(onOpenPalette).toHaveBeenCalledTimes(1);

    await user.keyboard("{Escape}");
    await user.keyboard("/");
    // Nothing was left behind in the field, so the affordance still works.
    expect(onOpenPalette).toHaveBeenCalledTimes(2);
  });

  it("does not open the palette for a slash inside a draft", async () => {
    const user = userEvent.setup();
    const { onOpenPalette } = setup();
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);

    await user.keyboard("a / b");
    expect(textarea).toHaveValue("a / b");
    expect(onOpenPalette).not.toHaveBeenCalled();
  });

  it("shows inline slash commands when commands are provided and runs the selected command", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    setup({
      commands: [
        { name: "help", description: "Show available commands" },
        { name: "compact", description: "Summarize older messages", usage: "[focus]" },
      ],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/");

    expect(screen.getByRole("listbox", { name: "Available commands" })).toBeInTheDocument();
    expect(screen.getByText("/help")).toBeInTheDocument();
    expect(screen.getByText("/compact")).toBeInTheDocument();

    await user.keyboard("he{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith("help", undefined);
    expect(textarea).toHaveValue("");
  });

  it("omits the slash button and Enter/Shift+Enter hints", () => {
    setup();
    expect(screen.queryByRole("button", { name: "Slash commands" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Shift\+Enter/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/to send/i)).not.toBeInTheDocument();
  });

  it("attaches a non-image file like csv and sends its contents with the prompt", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const csv = new File(["a,b\n1,2"], "data.csv", { type: "text/csv" });
    const input = screen.getByLabelText("File upload");
    await user.upload(input, csv);
    expect(await screen.findByText("data.csv")).toBeInTheDocument();

    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("summarize{Enter}");
    expect(onSubmit).toHaveBeenCalledTimes(1);
    const [text, images] = onSubmit.mock.calls[0] as [string, unknown[]];
    expect(text).toContain("summarize");
    expect(text).toContain("[Attached file: data.csv]");
    expect(text).toContain("a,b");
    expect(images).toEqual([]);
  });

  it("shows model and short effort label and opens model picker on click", async () => {
    const user = userEvent.setup();
    const onOpenModelPicker = vi.fn();
    setup({
      model: "gemini-4-hydrogen",
      effort: "medium",
      onOpenModelPicker,
    });
    const btn = screen.getByRole("button", {
      name: "Switch model (current: gemini-4-hydrogen Med)",
    });
    expect(btn).toHaveTextContent("gemini-4-hydrogen");
    expect(btn).toHaveTextContent("Med");
    await user.click(btn);
    expect(onOpenModelPicker).toHaveBeenCalledTimes(1);
  });

  it("renders the context usage ring and reveals context, cache hit, and total cost details on tap", async () => {
    const user = userEvent.setup();
    setup({
      model: "gemini-4-hydrogen",
      effort: "medium",
      contextPct: 23.5,
      maxContextTokens: 1_000_000,
      cacheHitPct: 82.5,
      totalCostUsd: 0.0424,
      onOpenModelPicker: vi.fn(),
    });
    const trigger = screen.getByRole("button", {
      name: "Context: 23.5% of 1.0M · Cache hit: 82.5% · Total cost: $0.042",
    });
    expect(trigger).toBeInTheDocument();

    await user.click(trigger);
    expect(screen.getByText("23.5% of 1.0M")).toBeInTheDocument();
    expect(screen.getByText("Cache hit")).toBeInTheDocument();
    expect(screen.getByText("82.5%")).toBeInTheDocument();
    expect(screen.getByText("Total cost")).toBeInTheDocument();
    expect(screen.getByText("$0.042")).toBeInTheDocument();
  });

  it("displays $0.00 in the context usage ring when total cost is zero", async () => {
    const user = userEvent.setup();
    setup({
      contextPct: 0,
      maxContextTokens: 128_000,
      cacheHitPct: 0,
      totalCostUsd: 0,
    });
    const trigger = screen.getByRole("button", {
      name: "Context: 0.0% of 128k · Cache hit: 0.0% · Total cost: $0.00",
    });
    await user.click(trigger);
    expect(screen.getByText("Total cost")).toBeInTheDocument();
    expect(screen.getByText("$0.00")).toBeInTheDocument();
  });

  it("runs /reset via onRunCommand", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    const { onSubmit } = setup({
      commands: [
        { name: "help", description: "Show available commands" },
        { name: "reset", description: "Reset the kernel to a clean namespace" },
      ],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/reset{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith("reset", undefined);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("");
  });

  it("runs a known command with arguments via onRunCommand", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    const { onSubmit } = setup({
      commands: [{ name: "compact", description: "Compact the conversation now", usage: "[tokens]" }],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/compact 4000{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith("compact", "4000");
    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("");
  });

  it("sends unknown /command prompts as text instead of misrouting to onRunCommand", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    const { onSubmit } = setup({
      commands: [
        { name: "help", description: "Show available commands" },
        { name: "reset", description: "Reset the kernel" },
      ],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/unknownword{Enter}");
    expect(onRunCommand).not.toHaveBeenCalled();
    expect(onSubmit).toHaveBeenCalledWith("/unknownword", []);
    expect(textarea).toHaveValue("");
  });

  it("steers unknown /command prompts when a turn is running", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    const { onSteer } = setup({
      turnRunning: true,
      commands: [{ name: "help", description: "Show available commands" }],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Steer the running turn" });
    await user.click(textarea);
    await user.keyboard("/unknownword{Enter}");
    expect(onRunCommand).not.toHaveBeenCalled();
    expect(onSteer).toHaveBeenCalledWith("/unknownword");
    expect(textarea).toHaveValue("");
  });

  it("preserves typed arguments when another command matches the full query", async () => {
    const user = userEvent.setup();
    const onRunCommand = vi.fn();
    const { onSubmit } = setup({
      commands: [
        { name: "reset", description: "Clear the kernel namespace" },
        { name: "image", description: "Attach an image file", usage: "<path|clear>" },
        { name: "expand", description: "Show full output", usage: "[n]" },
      ],
      onRunCommand,
    });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("/image clear{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith("image", "clear");
    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("");
  });

  it("blocks oversized payloads exceeding MAX_FRAME_BYTES without clearing draft or attachments", async () => {
    const user = userEvent.setup();
    const { onSubmit } = setup();
    const bigBytes = new Uint8Array(13 * 1024 * 1024);
    const file = new File([bigBytes], "huge.png", { type: "image/png" });
    const input = screen.getByLabelText("File upload");
    await user.upload(input, file);
    expect(await screen.findByAltText("Pending attachment 1")).toBeInTheDocument();

    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("keep me{Enter}");

    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("16 MiB");
    expect(textarea).toHaveValue("keep me");
    expect(screen.getByAltText("Pending attachment 1")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove attachment 1" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("opens @file autocomplete on @, filters files, and inserts @path on Tab without submitting", async () => {
    const user = userEvent.setup();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            cwd: "/repo",
            files: ["README.md", "src/components/Composer.tsx", "src/App.tsx"],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    const { onSubmit } = setup({ cwd: "/repo" });
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    await user.click(textarea);
    await user.keyboard("check @comp");

    const listbox = await screen.findByRole("listbox", { name: "Matching workspace files" });
    expect(listbox).toBeInTheDocument();
    expect(screen.getByText("src/components/Composer.tsx")).toBeInTheDocument();

    await user.keyboard("{Tab}");
    expect(textarea).toHaveValue("check @src/components/Composer.tsx ");
    expect(onSubmit).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("scrolls the active command and file option into view on ArrowDown/ArrowUp", async () => {
    const user = userEvent.setup();
    const scrollSpy = vi.fn();
    const originalScrollIntoView = HTMLElement.prototype.scrollIntoView;
    HTMLElement.prototype.scrollIntoView = scrollSpy;

    try {
      const commands = Array.from({ length: 15 }, (_, i) => ({
        name: `cmd${i}`,
        description: `Command ${i}`,
      }));
      const files = Array.from({ length: 15 }, (_, i) => `src/file${i}.ts`);
      const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(
        async () =>
          new Response(JSON.stringify({ cwd: "/repo", files }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      );

      setup({ cwd: "/repo", commands });
      const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
      await user.click(textarea);

      // Slash command keyboard scroll
      await user.keyboard("/");
      await user.keyboard("{ArrowDown}{ArrowDown}");
      expect(scrollSpy).toHaveBeenCalledWith({ block: "nearest" });

      scrollSpy.mockClear();
      await user.keyboard("{Escape}");
      await user.clear(textarea);

      // @file mention keyboard scroll
      await user.keyboard("@file");
      await screen.findByRole("listbox", { name: "Matching workspace files" });
      await user.keyboard("{ArrowDown}{ArrowDown}");
      expect(scrollSpy).toHaveBeenCalledWith({ block: "nearest" });

      fetchSpy.mockRestore();
    } finally {
      HTMLElement.prototype.scrollIntoView = originalScrollIntoView;
    }
  });

  it("does not auto-focus the textarea on mount or when turnRunning changes", () => {
    const props: React.ComponentProps<typeof Composer> = {
      connection: "connected",
      turnRunning: false,
      fatalError: null,
      onSubmit: vi.fn(),
      onSteer: vi.fn(),
      onCancel: vi.fn(),
      onOpenPalette: vi.fn(),
    };
    const { rerender } = render(<Composer {...props} />);
    const textarea = screen.getByRole("textbox", { name: "Prompt quartz" });
    expect(textarea).not.toHaveFocus();

    rerender(<Composer {...props} turnRunning={true} />);
    expect(screen.getByRole("textbox", { name: "Steer the running turn" })).not.toHaveFocus();

    rerender(<Composer {...props} turnRunning={false} />);
    expect(screen.getByRole("textbox", { name: "Prompt quartz" })).not.toHaveFocus();
  });

  it("keeps the bg chip single-line, model picker truncatable, and Stop icon-only", () => {
    setup({
      turnRunning: true,
      bgCount: 1,
      bgFailed: 1,
      model: "gemini-4-hydrogen",
      effort: "medium",
      contextPct: 12,
      onOpenJobs: vi.fn(),
      onOpenModelPicker: vi.fn(),
    });

    const bgBtn = screen.getByRole("button", {
      name: "Background jobs: 1 running, 1 failed. Click to inspect.",
    });
    expect(bgBtn.className).toContain("whitespace-nowrap");
    expect(bgBtn.className).toContain("shrink-0");
    expect(bgBtn).toHaveTextContent("1 failed");
    expect(bgBtn).toHaveTextContent("bg × 1 · 1 failed");

    const modelBtn = screen.getByRole("button", {
      name: "Switch model (current: gemini-4-hydrogen Med)",
    });
    expect(modelBtn.className).toContain("min-w-0");
    expect(modelBtn.className).toContain("overflow-hidden");

    const stopBtn = screen.getByRole("button", { name: "Cancel the running turn" });
    expect(stopBtn.textContent).toBe("");
    expect(stopBtn.className).toContain("shrink-0");
  });

  it("toggles between Steer and Queue mode while a turn is running", async () => {
    const user = userEvent.setup();
    const onSteer = vi.fn();
    const onEnqueue = vi.fn();
    setup({ turnRunning: true, onSteer, onEnqueue });

    expect(screen.getByText("Steer").className).toContain("hidden sm:inline");
    expect(screen.getByText("Queue").className).toContain("hidden sm:inline");

    await user.click(screen.getByRole("button", { name: "Queue" }));
    const textarea = screen.getByRole("textbox", { name: "Queue for after this turn" });
    await user.type(textarea, "next step{Enter}");

    expect(onEnqueue).toHaveBeenCalledWith("next step", []);
    expect(onSteer).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Steer" }));
    await user.type(screen.getByRole("textbox", { name: "Steer the running turn" }), "urgent{Enter}");
    expect(onSteer).toHaveBeenCalledWith("urgent");
  });

  it("renders QueuedTray with Edit, Steer, and Remove actions", async () => {
    const user = userEvent.setup();
    const onRemoveQueued = vi.fn();
    const onSteerQueued = vi.fn();
    setup({
      turnRunning: true,
      onEnqueue: vi.fn(),
      onRemoveQueued,
      onSteerQueued,
      queuedMessages: [
        { id: "q-1", text: "first follow up", images: [] },
        { id: "q-2", text: "second follow up", images: [] },
      ],
    });

    expect(screen.getByText("Queued for next turn (2 — will send together)")).toBeInTheDocument();
    await user.click(screen.getAllByRole("button", { name: "Send now as steer" })[0]!);
    expect(onSteerQueued).toHaveBeenCalledWith("q-1");

    await user.click(screen.getAllByRole("button", { name: "Edit queued message" })[1]!);
    expect(onRemoveQueued).toHaveBeenCalledWith("q-2");
    expect(screen.getByRole("textbox", { name: "Steer the running turn" })).toHaveValue("second follow up");
  });

  it("renders two-column SlashMenu rows with command+usage and description columns", async () => {
    const user = userEvent.setup();
    setup({
      commands: [
        { name: "model", usage: "<name>", description: "Switch active model" },
        { name: "help", description: "Show available commands" },
      ],
    });

    await user.type(screen.getByRole("textbox", { name: "Prompt quartz" }), "/");
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(2);
    const modelOption = options.find((opt) => opt.textContent?.includes("/model"));
    expect(modelOption).toBeDefined();
    expect(modelOption!.className).toContain("grid");
    expect(modelOption).toHaveTextContent("<name>");
    expect(modelOption).toHaveTextContent("Switch active model");
  });

  it("dismisses and disables ContextRing tooltip when the composer disconnects", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <Composer
        connection="connected"
        turnRunning={false}
        fatalError={null}
        contextPct={42.0}
        maxContextTokens={200_000}
        onSubmit={vi.fn()}
        onSteer={vi.fn()}
        onCancel={vi.fn()}
        onOpenPalette={vi.fn()}
      />,
    );

    const trigger = screen.getByRole("button", { name: /Context: 42\.0%/ });
    await user.click(trigger);
    const status = screen.getByRole("status");
    expect(status.className).toContain("bottom-full");
    expect(status.className).toContain("mb-3");

    rerender(
      <Composer
        connection="connecting"
        turnRunning={false}
        fatalError={null}
        contextPct={42.0}
        maxContextTokens={200_000}
        onSubmit={vi.fn()}
        onSteer={vi.fn()}
        onCancel={vi.fn()}
        onOpenPalette={vi.fn()}
      />,
    );

    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByRole("button", { name: /Context: 42\.0%/ })).toBeDisabled();
  });
});
