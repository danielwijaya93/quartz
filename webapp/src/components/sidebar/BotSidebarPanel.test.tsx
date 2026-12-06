import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BotSidebarPanel } from "./BotSidebarPanel";

function makeBot(id: string, name: string, sessionId: string) {
  return {
    config: {
      id,
      name,
      provider: null,
      model: null,
      effort: null,
      richUi: true,
      pushNotifications: true,
      allowedMcps: null,
      allowedSkills: null,
      sessionId,
    },
    agentsMd: "# Rules",
    availableMcps: [],
    availableSkills: [],
    botDir: `/tmp/bots/${id}`,
    schedules: [],
  };
}

describe("BotSidebarPanel", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists multiple bots, creates a new bot, and deletes a bot", async () => {
    const user = userEvent.setup();
    const onSelectSession = vi.fn();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/bots") && (!init?.method || init.method === "GET")) {
        return new Response(
          JSON.stringify({ bots: [makeBot("default", "Imu", "sess-imu")] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/bots") && init?.method === "POST") {
        return new Response(JSON.stringify(makeBot("research", "Research", "sess-res")), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/api/bots/research") && init?.method === "DELETE") {
        return new Response(JSON.stringify({ ok: true, deletedId: "research" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/models")) {
        return new Response(JSON.stringify({ providers: [], current: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ schedules: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    render(
      <BotSidebarPanel
        currentSessionId="sess-imu"
        onSelectSession={onSelectSession}
        drawer={false}
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByText("Imu")).toBeInTheDocument();

    // Create a second bot
    await user.click(screen.getByRole("button", { name: "New bot" }));
    await user.type(await screen.findByLabelText(/Bot Name/i), "Research");
    await user.click(screen.getByRole("button", { name: "Create Bot" }));

    expect(await screen.findByText("Research")).toBeInTheDocument();
    expect(onSelectSession).toHaveBeenCalledWith("sess-res");

    // Delete the newly created bot
    await user.click(screen.getByRole("button", { name: "Configure Research" }));
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(screen.getByRole("button", { name: "Confirm Delete" }));

    expect(screen.queryByText("Research")).toBeNull();
    expect(screen.getByText("Imu")).toBeInTheDocument();
  });
});
