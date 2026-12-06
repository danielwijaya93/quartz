import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { GlobalAgentsCard } from "./GlobalAgentsCard";

describe("GlobalAgentsCard", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("loads global AGENTS.md, edits, reverts, and saves via PUT", async () => {
    const user = userEvent.setup();
    const puts: Array<{ content: string }> = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/settings/agents-md") && init?.method === "PUT") {
        const body = JSON.parse(String(init.body)) as { content: string };
        puts.push(body);
        return new Response(
          JSON.stringify({
            ok: true,
            content: body.content,
            path: "/home/user/.quartz/AGENTS.md",
            exists: true,
            refreshedSessions: 2,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          content: "Be concise.",
          path: "/home/user/.quartz/AGENTS.md",
          exists: true,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<GlobalAgentsCard />);

    const textarea = await screen.findByLabelText("Global AGENTS.md content");
    expect(textarea).toHaveValue("Be concise.");
    expect(screen.getByText("/home/user/.quartz/AGENTS.md")).toBeInTheDocument();

    const saveBtn = screen.getByRole("button", { name: "Save AGENTS.md" });
    const revertBtn = screen.getByRole("button", { name: "Revert" });
    expect(saveBtn).toBeDisabled();
    expect(revertBtn).toBeDisabled();

    await user.clear(textarea);
    await user.type(textarea, "Always use bullet points.");
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    expect(saveBtn).toBeEnabled();

    await user.click(revertBtn);
    expect(textarea).toHaveValue("Be concise.");
    expect(saveBtn).toBeDisabled();

    await user.type(textarea, " Stay focused.");
    await user.click(saveBtn);

    expect(puts).toEqual([{ content: "Be concise. Stay focused." }]);
    expect(await screen.findByText("Saved and refreshed 2 active sessions.")).toBeInTheDocument();
    expect(saveBtn).toBeDisabled();
  });

  it("displays an error alert when save fails and preserves draft", async () => {
    const user = userEvent.setup();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (_input, init) => {
      if (init?.method === "PUT") {
        return new Response(JSON.stringify({ error: "AGENTS.md exceeds maximum size (128 KB)" }), {
          status: 413,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(
        JSON.stringify({ content: "Initial", path: "/home/user/.quartz/AGENTS.md", exists: false }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<GlobalAgentsCard />);
    const textarea = await screen.findByLabelText("Global AGENTS.md content");
    await user.type(textarea, " updated");
    await user.click(screen.getByRole("button", { name: "Save AGENTS.md" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("AGENTS.md exceeds maximum size (128 KB)");
    expect(textarea).toHaveValue("Initial updated");
  });
});
