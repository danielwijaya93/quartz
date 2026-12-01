import * as React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { SessionView } from "./SessionView";
import { initialState } from "@/lib/transcript";
import type { QuartzApi } from "@/useQuartz";

function makeQuartzApi(overrides: Partial<QuartzApi> = {}): QuartzApi {
  return {
    state: {
      ...initialState,
      session: {
        ...initialState.session,
        sessionId: "sess-1",
        cwd: "/repo",
        model: "gpt-4o",
        effort: "medium",
      },
    },
    status: "connected",
    queuedMessages: [],
    prompt: vi.fn(),
    steer: vi.fn(),
    enqueuePrompt: vi.fn(),
    removeQueuedMessage: vi.fn(),
    clearQueuedMessages: vi.fn(),
    sendQueuedNow: vi.fn(),
    steerQueuedMessage: vi.fn(),
    cancel: vi.fn(),
    runCommand: vi.fn(),
    newSession: vi.fn(),
    loadSession: vi.fn(),
    trustProject: vi.fn(),
    setSandbox: vi.fn(),
    setRichUi: vi.fn(),
    setProgressEvery: vi.fn(),
    setBackgroundCheckEvery: vi.fn(),
    respondPermission: vi.fn(),
    setFormState: vi.fn(),
    clearBgFailed: vi.fn(),
    dismissActiveSession: vi.fn(),
    clearReadActiveSessions: vi.fn(),
    markNotificationsRead: vi.fn(),
    configureWatcher: vi.fn(),
    watcherAction: vi.fn(),
    ...overrides,
  };
}

describe("SessionView", () => {
  it("renders the single-pane workspace and connects composerRef", () => {
    const composerRef = React.createRef<HTMLTextAreaElement>();
    render(
      <SessionView
        quartz={makeQuartzApi()}
        richUi={false}
        bots={[]}
        botRuns={[]}
        runningBotIds={new Set()}
        sharedText={null}
        onSharedTextConsumed={vi.fn()}
        composerRef={composerRef}
        jobsOpen={false}
        onJobsOpenChange={vi.fn()}
        modelPickerOpen={false}
        onModelPickerOpenChange={vi.fn()}
        onRunCommand={vi.fn()}
        onOpenPalette={vi.fn()}
        onOpenBotHistory={vi.fn()}
        onEditBot={vi.fn()}
        onRerunBot={vi.fn()}
      />,
    );

    expect(screen.getByRole("region", { name: "Session workspace" })).toBeInTheDocument();
    expect(composerRef.current).toBeInstanceOf(HTMLTextAreaElement);
  });

  it("renders PermissionPromptCard when a permission request is pending", () => {
    const quartz = makeQuartzApi({
      state: {
        ...initialState,
        session: {
          ...initialState.session,
          sessionId: "sess-1",
          cwd: "/repo",
          pendingPermission: {
            requestId: "req-1",
            tool: "git",
            command: "git push origin main",
            cwd: "/repo",
            scope: "git_remote",
          },
        },
      },
    });
    render(
      <SessionView
        quartz={quartz}
        richUi={false}
        bots={[]}
        botRuns={[]}
        runningBotIds={new Set()}
        sharedText={null}
        onSharedTextConsumed={vi.fn()}
        composerRef={React.createRef<HTMLTextAreaElement>()}
        jobsOpen={false}
        onJobsOpenChange={vi.fn()}
        modelPickerOpen={false}
        onModelPickerOpenChange={vi.fn()}
        onRunCommand={vi.fn()}
        onOpenPalette={vi.fn()}
        onOpenBotHistory={vi.fn()}
        onEditBot={vi.fn()}
        onRerunBot={vi.fn()}
      />,
    );

    expect(screen.getByText(/git push origin main/)).toBeInTheDocument();
  });
});
