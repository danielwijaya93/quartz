import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { McpView, redactMcpUrl } from "./McpView";

describe("McpView", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists MCP servers, adds, toggles, removes, and returns via Back to chat", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/mcp") {
        return new Response(JSON.stringify({ configPath: "~/.quartz/mcp.json", servers: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === "/api/mcp/add") {
        return new Response(
          JSON.stringify({
            ok: true,
            configPath: "~/.quartz/mcp.json",
            servers: [
              {
                name: "fs",
                enabled: true,
                transport: "stdio",
                url: "",
                command: "npx",
                args: ["-y", "server"],
                cwd: "",
                headerKeys: [],
                envKeys: [],
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/mcp/toggle") {
        return new Response(
          JSON.stringify({
            ok: true,
            configPath: "~/.quartz/mcp.json",
            servers: [
              {
                name: "fs",
                enabled: false,
                transport: "stdio",
                url: "",
                command: "npx",
                args: ["-y", "server"],
                cwd: "",
                headerKeys: [],
                envKeys: [],
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({ ok: true, configPath: "~/.quartz/mcp.json", servers: [] }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    render(<McpView onBack={onBack} />);
    expect(await screen.findByText("No MCP servers configured yet.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add MCP Server" }));
    await user.type(screen.getByLabelText("MCP server name"), "fs");
    await user.type(screen.getByLabelText("MCP server command"), "npx -y server");
    await user.click(screen.getByRole("button", { name: "Save Server" }));

    expect(await screen.findByText("fs")).toBeInTheDocument();
    await user.click(screen.getByRole("switch", { name: "Toggle MCP server fs" }));
    expect(screen.getByRole("switch", { name: "Toggle MCP server fs" })).toHaveAttribute(
      "aria-checked",
      "false",
    );

    await user.click(screen.getByRole("button", { name: "Remove MCP server fs" }));
    expect(await screen.findByText("No MCP servers configured yet.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Back to chat" }));
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("redacts sensitive query parameters in URLs without leaking secrets", () => {
    expect(redactMcpUrl("https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-abc123cb1V")).toBe(
      "https://mcp.tavily.com/mcp/?tavilyApiKey=••••cb1V",
    );
    expect(
      redactMcpUrl("https://example.com/mcp?foo=bar&access_token=tok_secret9876&auth=abc#top"),
    ).toBe("https://example.com/mcp?foo=bar&access_token=••••9876&auth=••••#top");
    expect(redactMcpUrl("https://example.com/mcp?clientSecret=mySecretKey99")).toBe(
      "https://example.com/mcp?clientSecret=••••ey99",
    );
    expect(redactMcpUrl("https://example.com/mcp?mode=fast")).toBe(
      "https://example.com/mcp?mode=fast",
    );
    expect(redactMcpUrl("https://example.com/mcp")).toBe("https://example.com/mcp");
  });

  it("redacts API keys in rendered HTTP server rows, supports Edit, and toggles header button to Cancel", async () => {
    const user = userEvent.setup();
    const posted: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/mcp") {
        return new Response(
          JSON.stringify({
            configPath: "~/.quartz/mcp.json",
            servers: [
              {
                name: "tavily",
                enabled: true,
                transport: "http",
                url: "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-abc123cb1V",
                command: "",
                args: [],
                cwd: "",
                headerKeys: [],
                envKeys: [],
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/mcp/add") {
        posted.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
        return new Response(
          JSON.stringify({
            ok: true,
            configPath: "~/.quartz/mcp.json",
            servers: [
              {
                name: "tavily",
                enabled: true,
                transport: "http",
                url: "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-newkey9999",
                command: "",
                args: [],
                cwd: "",
                headerKeys: [],
                envKeys: [],
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ ok: true, servers: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    render(<McpView onBack={vi.fn()} />);

    const redactedUrl = "https://mcp.tavily.com/mcp/?tavilyApiKey=••••cb1V";
    const urlEl = await screen.findByText(redactedUrl);
    expect(urlEl).toHaveAttribute("title", redactedUrl);
    expect(screen.queryByText(/tvly-dev-abc123cb1V/)).not.toBeInTheDocument();

    // Header button toggles from Add MCP Server -> Cancel while form is open
    await user.click(screen.getByRole("button", { name: "Add MCP Server" }));
    expect(screen.queryByRole("button", { name: "Add MCP Server" })).not.toBeInTheDocument();
    const cancelButtons = screen.getAllByRole("button", { name: "Cancel" });
    expect(cancelButtons.length).toBeGreaterThanOrEqual(2);
    await user.click(cancelButtons[0]!);
    expect(screen.getByRole("button", { name: "Add MCP Server" })).toBeInTheDocument();

    // Edit existing server via pencil button
    await user.click(screen.getByRole("button", { name: "Edit MCP server tavily" }));
    expect(screen.getByLabelText("MCP server name")).toHaveValue("tavily");
    expect(screen.getByLabelText("MCP server name")).toBeDisabled();
    const urlInput = screen.getByLabelText("MCP server URL");
    expect(urlInput).toHaveValue("https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-abc123cb1V");

    await user.clear(urlInput);
    await user.type(urlInput, "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-newkey9999");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(posted).toContainEqual({
      name: "tavily",
      transport: "http",
      url: "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-dev-newkey9999",
    });
    expect(
      await screen.findByText("https://mcp.tavily.com/mcp/?tavilyApiKey=••••9999"),
    ).toBeInTheDocument();
  });
});
