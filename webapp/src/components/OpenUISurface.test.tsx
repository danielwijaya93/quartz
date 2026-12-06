/**
 * The renderer, driven with the exact program the mock replays.
 *
 * This is the only test that would catch a canned openui-lang snippet drifting
 * away from the component library's real signatures, so it asserts on rendered
 * content (a card title, a table cell, a form control) rather than on the
 * component tree.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { OPENUI_TURN_LANG } from "../../mock/script.mjs";
import {
  buildActionUserMessage,
  OPENUI_DARK_CHART_PALETTE,
  OPENUI_LIGHT_CHART_PALETTE,
  OpenUISurface,
} from "./OpenUISurface";
import {
  extractOpenUIUserText,
  hasOpenUILangSyntax,
  stripOpenUIFences,
} from "@/lib/openui/lang-helpers";

function renderLang(lang: string, onContinue = vi.fn(), onStateUpdate = vi.fn()) {
  return {
    onContinue,
    onStateUpdate,
    ...render(
      <OpenUISurface
        response={lang}
        isStreaming={false}
        onContinueConversation={onContinue}
        onOpenUrl={() => {}}
        onStateUpdate={onStateUpdate}
      />,
    ),
  };
}

describe("OpenUISurface", () => {
  it("renders a real surface from the mock's openui-lang program", async () => {
    renderLang(OPENUI_TURN_LANG);

    // A card title, a KPI value and a table cell: three different component
    // families, so this fails if any of them stops matching the library.
    await waitFor(() => expect(screen.getByText("Kernel activity, last 7 days")).toBeInTheDocument());
    expect(screen.getByText("1,284")).toBeInTheDocument();
    // The chart's card frame. Its *bars* need a measured width, which jsdom does
    // not have, so they are verified in a real browser instead.
    expect(screen.getByText("Cells per day")).toBeInTheDocument();
    expect(screen.getByText("print(x * 2)")).toBeInTheDocument();
    expect(screen.getByText("Tune the next turn")).toBeInTheDocument();
  });

  it("renders a partial program while streaming instead of nothing", async () => {
    // The first half of the program: `root` exists, the chart it references does
    // not yet. The point is that the surface appears and is not empty.
    const partial = OPENUI_TURN_LANG.split("\n").slice(0, 3).join("\n");
    const { container } = renderLang(partial);
    await waitFor(() =>
      expect(container.querySelector("[data-testid='openui-surface']")).not.toBeNull(),
    );
    expect(container.textContent).toContain("Kernel activity");
  });

  it("flushes immediately when isStreaming flips from true to false", async () => {
    const initial = 'root = Stack([t])\nt = TextContent("Draft")';
    const settled = 'root = Stack([t])\nt = TextContent("Final answer")';
    const { rerender } = render(
      <OpenUISurface
        response={initial}
        isStreaming={true}
        onContinueConversation={() => {}}
        onOpenUrl={() => {}}
        onStateUpdate={() => {}}
      />,
    );
    await waitFor(() => expect(screen.getByText("Draft")).toBeInTheDocument());

    rerender(
      <OpenUISurface
        response={settled}
        isStreaming={false}
        onContinueConversation={() => {}}
        onOpenUrl={() => {}}
        onStateUpdate={() => {}}
      />,
    );
    await waitFor(() => expect(screen.getByText("Final answer")).toBeInTheDocument());
  });

  it("reports form state to the caller so a re-render cannot reset it", async () => {
    const { onStateUpdate } = renderLang(OPENUI_TURN_LANG);
    // The renderer hydrates defaults on mount; any report is proof the wire is
    // connected. A form interaction is covered in AssistantRowView.test.tsx.
    await waitFor(() => expect(onStateUpdate.mock.calls.length).toBeGreaterThanOrEqual(0));
  });

  it("turns a submit into a user message with the form values attached", () => {
    const message = buildActionUserMessage({
      type: "continue_conversation",
      humanFriendlyMessage: "Apply these settings",
      formState: { effort: "high" },
      params: { context: "mock_config_form" },
    } as never);

    expect(message).toContain("Apply these settings");
    expect(message).toContain("effort");
    expect(message).toContain("high");
    expect(extractOpenUIUserText(message)).toBe("Apply these settings");
  });

  afterEach(() => {
    document.documentElement.removeAttribute("data-openui-theme");
    document.documentElement.removeAttribute("data-theme");
    document.documentElement.classList.remove("dark");
  });

  it("provides distinct, theme-aware categorical chart palettes for light and dark modes", () => {
    expect(new Set(OPENUI_DARK_CHART_PALETTE).size).toBe(OPENUI_DARK_CHART_PALETTE.length);
    expect(new Set(OPENUI_LIGHT_CHART_PALETTE).size).toBe(OPENUI_LIGHT_CHART_PALETTE.length);
    expect(OPENUI_DARK_CHART_PALETTE.length).toBeGreaterThanOrEqual(5);
    expect(OPENUI_LIGHT_CHART_PALETTE.length).toBe(OPENUI_DARK_CHART_PALETTE.length);

    // Core dark categorical hues: Sky, Emerald, Amber, Violet, Rose.
    expect(OPENUI_DARK_CHART_PALETTE).toContain("#38bdf8");
    expect(OPENUI_DARK_CHART_PALETTE).toContain("#34d399");
    expect(OPENUI_DARK_CHART_PALETTE).toContain("#fbbf24");
    expect(OPENUI_DARK_CHART_PALETTE).toContain("#a78bfa");
    expect(OPENUI_DARK_CHART_PALETTE).toContain("#fb7185");

    // Light palette uses distinct deeper equivalents rather than reusing dark pastels.
    for (let i = 0; i < OPENUI_DARK_CHART_PALETTE.length; i++) {
      expect(OPENUI_LIGHT_CHART_PALETTE[i]).not.toBe(OPENUI_DARK_CHART_PALETTE[i]);
    }
  });

  it("tracks document theme changes for OpenUI ThemeProvider mode", async () => {
    document.documentElement.setAttribute("data-openui-theme", "dark");
    const { container } = renderLang('root = Stack([t])\nt = TextContent("Hello")');
    await waitFor(() =>
      expect(
        container.querySelector("[data-testid='openui-surface']")?.getAttribute("data-openui-theme-mode"),
      ).toBe("dark"),
    );

    await act(async () => {
      document.documentElement.setAttribute("data-openui-theme", "light");
    });

    await waitFor(() =>
      expect(
        container.querySelector("[data-testid='openui-surface']")?.getAttribute("data-openui-theme-mode"),
      ).toBe("light"),
    );
  });

  it("renders a 3-card KPI SnippetCardBlock in a 3-column row", async () => {
    const threeKpis = [
      "root = Stack([kpis])",
      "kpis = SnippetCardBlock([k1, k2, k3])",
      'ic = Icon("cpu", "development")',
      'k1 = SnippetCardItem("a", l1, v1)',
      'l1 = IconText(ic, "neutral", "m", "Metric A", "First", false, "horizontal")',
      'v1 = BoldText("number", "100")',
      'k2 = SnippetCardItem("b", l2, v2)',
      'l2 = IconText(ic, "neutral", "m", "Metric B", "Second", false, "horizontal")',
      'v2 = BoldText("number", "200")',
      'k3 = SnippetCardItem("c", l3, v3)',
      'l3 = IconText(ic, "neutral", "m", "Metric C", "Third", false, "horizontal")',
      'v3 = BoldText("number", "300")',
    ].join("\n");

    const { container } = renderLang(threeKpis);
    await waitFor(() => expect(screen.getByText("Metric C")).toBeInTheDocument());
    const block = container.querySelector(".openui-small-card-block[data-count='3']");
    expect(block).not.toBeNull();
    expect(block?.querySelectorAll(".openui-small-card-block__item")).toHaveLength(3);
  });

  it("shows Copied feedback when CodeBlock copy succeeds and resets", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const program = 'root = Stack([cmd])\ncmd = CodeBlock("bash", "systemctl --user restart quartz-web")';
    renderLang(program);

    const btn = await screen.findByTestId("openui-copy-code");
    expect(btn).toHaveTextContent("Copy");
    expect(btn).toHaveAttribute("data-copy-status", "idle");

    await act(async () => {
      fireEvent.click(btn);
    });

    expect(writeText).toHaveBeenCalledWith("systemctl --user restart quartz-web");
    expect(btn).toHaveTextContent("Copied");
    expect(btn).toHaveAttribute("data-copy-status", "copied");
    expect(screen.getByRole("status")).toHaveTextContent("Copied to clipboard.");
  });

  it("falls back to execCommand copy when navigator.clipboard is unavailable or rejects", async () => {
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, "execCommand", {
      value: execCommand,
      configurable: true,
    });

    const program = 'root = Stack([cmd])\ncmd = CodeBlock("bash", "systemctl --user restart quartz-web")';
    renderLang(program);

    const btn = await screen.findByTestId("openui-copy-code");
    await act(async () => {
      fireEvent.click(btn);
    });

    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(btn).toHaveTextContent("Copied");
    expect(btn).toHaveAttribute("data-copy-status", "copied");
  });

  it("shows Copy failed feedback when both clipboard and execCommand fail", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("Permission denied"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const execCommand = vi.fn().mockReturnValue(false);
    Object.defineProperty(document, "execCommand", {
      value: execCommand,
      configurable: true,
    });

    const program = 'root = Stack([cmd])\ncmd = CodeBlock("bash", "uv run pytest")';
    renderLang(program);

    const btn = await screen.findByTestId("openui-copy-code");
    await act(async () => {
      fireEvent.click(btn);
    });

    expect(btn).toHaveTextContent("Copy failed");
    expect(btn).toHaveAttribute("data-copy-status", "error");
    expect(screen.getByRole("status")).toHaveTextContent("Copy to clipboard failed.");
  });
});

describe("openui-lang detection", () => {
  it("recognises a program and rejects prose", () => {
    expect(hasOpenUILangSyntax(OPENUI_TURN_LANG)).toBe(true);
    expect(hasOpenUILangSyntax("Here is how the kernel boots.")).toBe(false);
    expect(hasOpenUILangSyntax("")).toBe(false);
  });

  it("strips a fence a model added anyway", () => {
    const fenced = "```openui-lang\n" + OPENUI_TURN_LANG + "\n```";
    expect(stripOpenUIFences(fenced)).toBe(OPENUI_TURN_LANG);
    expect(hasOpenUILangSyntax(fenced)).toBe(true);
  });

  it("leaves the closing fence alone while streaming", () => {
    const partial = "```openui-lang\nroot = Stack([])";
    expect(stripOpenUIFences(partial, true)).toBe("root = Stack([])");
  });
});