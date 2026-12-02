import * as React from "react";
import { cn } from "@heroui/react";
import { HeaderBar } from "./components/HeaderBar";
import { CommandPalette } from "./components/CommandPalette";
import { FolderSidebar } from "./components/FolderSidebar";
import { SidebarDrawer } from "./components/SidebarDrawer";
import { AuthGate } from "./components/AuthGate";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { SessionView } from "./components/SessionView";

const BotsHistoryModal = React.lazy(() =>
  import("./components/BotsHistoryModal").then((m) => ({ default: m.BotsHistoryModal })),
);
const CreateBotModal = React.lazy(() =>
  import("./components/CreateBotModal").then((m) => ({ default: m.CreateBotModal })),
);
const FolderPicker = React.lazy(() =>
  import("./components/FolderPicker").then((m) => ({ default: m.FolderPicker })),
);
const SessionArchiveDialog = React.lazy(() =>
  import("./components/SessionArchiveDialog").then((m) => ({ default: m.SessionArchiveDialog })),
);
const SettingsView = React.lazy(() =>
  import("./components/SettingsView").then((m) => ({ default: m.SettingsView })),
);
const McpView = React.lazy(() =>
  import("./components/McpView").then((m) => ({ default: m.McpView })),
);
import { useQuartz } from "./useQuartz";
import { authFetch } from "./lib/authToken";
import { apiUrl } from "./lib/serverUrl";
import { useCommandPalette } from "./lib/useCommandPalette";
import { useNotifications } from "./lib/useNotifications";
import { useSidebar } from "./lib/useSidebar";
import { useBots } from "./lib/useBots";
import { type SessionActivity } from "./lib/sidebar";
import { useMediaQuery } from "./lib/useMediaQuery";
import { useOpenUIThemeMirror } from "./lib/theme";
import { useNativeShell } from "./lib/useNativeShell";
import { useOpenUISystemPrompt } from "./lib/useRichUi";
import type { RichUiMode } from "./lib/richUi";
import type { ActiveSessionItem, ServerMessage } from "./protocol";
import type { BotConfig } from "./types/bots";

/** What the folder picker is being opened for. */
type PickerMode = "session" | "workspace";

const LAST_SESSION_STORAGE_KEY = "quartz:last-session-id";
const LEGACY_TILING_STORAGE_KEY = "quartz:tiling:v1";

function triggerManualReconnect(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new Event("online"));
  }
}

function readInitialSessionId(): string | null {
  try {
    if (typeof window === "undefined") return null;
    const saved = window.localStorage.getItem(LAST_SESSION_STORAGE_KEY)?.trim();
    if (saved) return saved;
    // One-time fallback from removed multi-tile storage so existing users resume seamlessly.
    const legacyRaw = window.localStorage.getItem(LEGACY_TILING_STORAGE_KEY);
    if (!legacyRaw) return null;
    const parsed = JSON.parse(legacyRaw) as { tiles?: Array<{ sessionId?: unknown }> };
    const firstId = parsed?.tiles?.[0]?.sessionId;
    return typeof firstId === "string" && firstId.trim() ? firstId.trim() : null;
  } catch {
    return null;
  }
}

function writeLastSessionId(sessionId: string): void {
  try {
    if (typeof window === "undefined") return;
    if (sessionId) {
      window.localStorage.setItem(LAST_SESSION_STORAGE_KEY, sessionId);
    }
  } catch {
    /* Storage full or unavailable. */
  }
}

function sameActiveSessions(
  a: readonly ActiveSessionItem[],
  b: readonly ActiveSessionItem[],
): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const x = a[i]!;
    const y = b[i]!;
    if (
      x.sessionId !== y.sessionId ||
      x.kind !== y.kind ||
      x.read !== y.read ||
      x.title !== y.title ||
      x.preview !== y.preview ||
      x.isBot !== y.isBot
    ) {
      return false;
    }
  }
  return true;
}

export function App(): React.ReactElement {
  // Optimistically mount the workspace so WebSocket + sidebar requests start
  // immediately instead of waiting a full RTT on /api/auth/status; both the
  // parallel auth check and WS_AUTH_CLOSE_CODE flip cleanly to AuthGate if needed.
  const [authState, setAuthState] = React.useState<"required" | "ok">("ok");

  const checkAuth = React.useCallback(async () => {
    try {
      const resp = await authFetch(apiUrl("/api/auth/status"), { credentials: "include" });
      if (resp.status === 404 || !resp.ok) {
        setAuthState("ok");
        return;
      }
      const data = (await resp.json()) as { authEnabled?: unknown; authenticated?: unknown };
      if (data.authEnabled === true && data.authenticated !== true) {
        setAuthState("required");
        return;
      }
      setAuthState("ok");
    } catch {
      // Older server / mock without /api/auth/status, or offline: fall through to WS.
      setAuthState("ok");
    }
  }, []);

  React.useEffect(() => {
    void checkAuth();
    const onChangeServer = (): void => {
      void checkAuth();
    };
    window.addEventListener("quartz:change-server", onChangeServer);
    return () => window.removeEventListener("quartz:change-server", onChangeServer);
  }, [checkAuth]);

  if (authState === "required") {
    return <AuthGate onAuthenticated={() => setAuthState("ok")} />;
  }
  return <AuthenticatedApp onAuthError={() => setAuthState("required")} />;
}

function AuthenticatedApp({ onAuthError }: { onAuthError: () => void }): React.ReactElement {
  const initialSessionId = React.useMemo(readInitialSessionId, []);
  const markNotificationsReadRef = React.useRef<() => void>(() => undefined);
  const notifications = useNotifications({
    onNotificationsRead: () => markNotificationsReadRef.current(),
  });

  const [serverActiveSessions, setServerActiveSessions] = React.useState<
    readonly ActiveSessionItem[]
  >([]);
  const [richUi, setRichUi] = React.useState(false);
  const systemPromptAppend = useOpenUISystemPrompt(richUi ? "rich" : "markdown");

  const notificationsRef = React.useRef(notifications);
  notificationsRef.current = notifications;
  const sidebarReloadRef = React.useRef<() => void>(() => {});

  const handleGlobalServerMessage = React.useCallback((message: ServerMessage) => {
    if (message.type === "sidebar_updated") {
      sidebarReloadRef.current();
      return;
    }
    if (message.type === "active_sessions_state") {
      setServerActiveSessions((prev) =>
        sameActiveSessions(prev, message.items) ? prev : message.items,
      );
    }
    if (message.type === "settings_state") {
      void notificationsRef.current.applySyncedEnabled(message.notifications, {
        turn: message.notifyTurn,
        approval: message.notifyApproval,
        background: message.notifyBackground,
        error: message.notifyError,
      });
      return;
    }
    if (message.type === "session_state" && message.settings) {
      void notificationsRef.current.applySyncedEnabled(message.settings.notifications, {
        turn: message.settings.notifyTurn,
        approval: message.settings.notifyApproval,
        background: message.settings.notifyBackground,
        error: message.settings.notifyError,
      });
    }
    notificationsRef.current.notifyFromFrame(message);
  }, []);

  const quartz = useQuartz(
    undefined,
    systemPromptAppend,
    handleGlobalServerMessage,
    onAuthError,
    { initialSessionId },
  );

  const {
    state: qState,
    status: activeStatus,
    loadSession: qLoadSession,
    newSession: qNewSession,
    setSandbox: qSetSandbox,
    setRichUi: qSetRichUi,
    setProgressEvery: qSetProgressEvery,
    setBackgroundCheckEvery: qSetBackgroundCheckEvery,
    runCommand: qRunCommand,
    clearBgFailed: qClearBgFailed,
    dismissActiveSession: qDismissActiveSession,
    clearReadActiveSessions: qClearReadActiveSessions,
    markNotificationsRead: qMarkNotificationsRead,
    configureWatcher: qConfigureWatcher,
    watcherAction: qWatcherAction,
  } = quartz;

  const activeSession = qState.session;
  const turnRunning = qState.turnRunning;
  const sessionId = activeSession.sessionId;

  markNotificationsReadRef.current = qMarkNotificationsRead;

  React.useEffect(() => {
    if (typeof activeSession.richUi === "boolean") {
      setRichUi(activeSession.richUi);
    }
  }, [activeSession.richUi]);

  const sidebar = useSidebar();
  sidebarReloadRef.current = sidebar.reload;
  const bots = useBots();

  React.useEffect(() => {
    if (sessionId) {
      writeLastSessionId(sessionId);
      sidebar.reload();
    }
  }, [sessionId, sidebar.reload]);

  const wasRunningRef = React.useRef(false);
  React.useEffect(() => {
    if (wasRunningRef.current !== turnRunning) {
      sidebar.reload();
    }
    wasRunningRef.current = turnRunning;
  }, [turnRunning, sidebar.reload]);

  const [bannerHistoryBotId, setBannerHistoryBotId] = React.useState<string | null>(null);
  const [bannerEditBot, setBannerEditBot] = React.useState<BotConfig | null>(null);
  const [picker, setPicker] = React.useState<PickerMode | null>(null);
  const [archiveOpen, setArchiveOpen] = React.useState(false);
  const [settingsOpen, setSettingsOpen] = React.useState(false);
  const [mcpOpen, setMcpOpen] = React.useState(false);
  const [jobsOpen, setJobsOpen] = React.useState(false);
  const [modelPickerOpen, setModelPickerOpen] = React.useState(false);
  const [sharedText, setSharedText] = React.useState<string | null>(null);

  const composerAnchorRef = React.useRef<HTMLTextAreaElement | null>(null);
  const palette = useCommandPalette(composerAnchorRef);

  const narrow = useMediaQuery("(max-width: 1023px)", false);
  const [sidebarOpen, setSidebarOpen] = React.useState(!narrow);
  React.useEffect(() => {
    setSidebarOpen(!narrow);
  }, [narrow]);
  const closeSidebar = React.useCallback(() => setSidebarOpen(false), []);

  useOpenUIThemeMirror();

  const rawActiveSessions =
    serverActiveSessions.length > 0
      ? serverActiveSessions
      : (qState.activeSessions ?? serverActiveSessions);

  // Only refresh bot run history when bot-tagged active sessions change, instead
  // of re-fetching /api/bots/history on every unrelated session switch.
  const botActiveSignature = React.useMemo(
    () =>
      rawActiveSessions
        .filter((item) => item.isBot || item.title?.startsWith("[Bot]"))
        .map((item) => `${item.sessionId}:${item.kind}`)
        .join("|"),
    [rawActiveSessions],
  );
  const lastBotSigRef = React.useRef<string>("");
  React.useEffect(() => {
    if (botActiveSignature === lastBotSigRef.current) return;
    lastBotSigRef.current = botActiveSignature;
    void bots.reloadRuns();
  }, [botActiveSignature, bots.reloadRuns]);

  const mergedActiveSessions = React.useMemo<readonly ActiveSessionItem[]>(() => {
    if (!turnRunning || !sessionId || rawActiveSessions.some((item) => item.sessionId === sessionId)) {
      return rawActiveSessions;
    }
    return [
      ...rawActiveSessions,
      {
        sessionId,
        cwd: activeSession.cwd,
        kind: "working",
        read: false,
        updatedAt: new Date().toISOString(),
      },
    ];
  }, [rawActiveSessions, turnRunning, sessionId, activeSession.cwd]);

  const mergedSessionActivity = React.useMemo<Readonly<Record<string, SessionActivity>>>(() => {
    const next: Record<string, SessionActivity> = {};
    for (const item of mergedActiveSessions) {
      next[item.sessionId] = {
        status: item.kind === "working" ? "running" : item.kind,
        unread: item.kind === "permission" ? true : !item.read,
      };
    }
    return next;
  }, [mergedActiveSessions]);

  const handleAndroidBack = React.useCallback((): boolean => {
    if (palette.open) {
      palette.onOpenChange(false);
      return true;
    }
    if (picker !== null) {
      setPicker(null);
      return true;
    }
    if (archiveOpen) {
      setArchiveOpen(false);
      return true;
    }
    if (settingsOpen) {
      setSettingsOpen(false);
      return true;
    }
    if (mcpOpen) {
      setMcpOpen(false);
      return true;
    }
    if (narrow && sidebarOpen) {
      setSidebarOpen(false);
      return true;
    }
    return false;
  }, [palette, picker, archiveOpen, settingsOpen, mcpOpen, narrow, sidebarOpen]);

  useNativeShell({
    turnRunning,
    notificationsEnabled: notifications.enabled,
    onBack: handleAndroidBack,
    onSharedText: setSharedText,
  });

  const archiveOpener = React.useRef<HTMLElement | null>(null);
  const openArchive = React.useCallback(() => {
    const active = document.activeElement;
    archiveOpener.current = active instanceof HTMLElement ? active : null;
    setArchiveOpen(true);
  }, []);

  const selectSession = React.useCallback(
    (id: string) => {
      setSettingsOpen(false);
      setMcpOpen(false);
      if (id !== sessionId) {
        qLoadSession(id);
      }
      if (narrow) closeSidebar();
    },
    [sessionId, qLoadSession, narrow, closeSidebar],
  );

  const newSessionIn = React.useCallback(
    (cwd: string) => {
      setSettingsOpen(false);
      setMcpOpen(false);
      qNewSession(cwd);
      if (narrow) closeSidebar();
    },
    [qNewSession, narrow, closeSidebar],
  );

  const openSettings = React.useCallback(() => {
    setMcpOpen(false);
    setSettingsOpen(true);
  }, []);

  const openMcp = React.useCallback(() => {
    setSettingsOpen(false);
    setMcpOpen(true);
  }, []);

  const openWorkspacePicker = React.useCallback(() => setPicker("workspace"), []);
  const openSessionPicker = React.useCallback(() => setPicker("session"), []);
  const toggleSidebar = React.useCallback(() => setSidebarOpen((open) => !open), []);
  const consumeSharedText = React.useCallback(() => setSharedText(null), []);
  const openBotHistory = React.useCallback((botId: string) => setBannerHistoryBotId(botId), []);
  const editBannerBot = React.useCallback((bot: BotConfig) => setBannerEditBot(bot), []);
  const rerunBannerBot = React.useCallback(
    (botId: string) => {
      void bots.runNow(botId);
    },
    [bots.runNow],
  );

  const handleRunCommand = React.useCallback(
    (name: string, arg?: string) => {
      const cleaned = name.trim().toLowerCase();
      if (cleaned === "model" && (!arg || arg.trim() === "")) {
        setModelPickerOpen(true);
        return;
      }
      if (cleaned === "settings" && (!arg || arg.trim() === "")) {
        openSettings();
        return;
      }
      if (cleaned === "mcp" && (!arg || arg.trim() === "")) {
        openMcp();
        return;
      }
      if (cleaned === "jobs" && (!arg || arg.trim() === "")) {
        qClearBgFailed();
        setJobsOpen(true);
        return;
      }
      qRunCommand(name, arg);
    },
    [qClearBgFailed, qRunCommand, openSettings, openMcp],
  );

  const handleToggleSandbox = React.useCallback(() => {
    qSetSandbox(!activeSession.sandboxed);
  }, [qSetSandbox, activeSession.sandboxed]);

  const handleRichUiModeChange = React.useCallback(
    (mode: RichUiMode) => {
      const enabled = mode === "rich";
      setRichUi(enabled);
      if (!enabled) {
        qSetRichUi(false, "");
        return;
      }
      void import("./lib/openui/prompt")
        .then((module) => {
          qSetRichUi(true, module.getOpenUISystemPrompt());
        })
        .catch(() => {
          qSetRichUi(true, "");
        });
    },
    [qSetRichUi],
  );

  const sidebarProps = {
    data: sidebar.data,
    loading: sidebar.loading,
    error: sidebar.error,
    actionError: sidebar.actionError,
    currentSessionId: sessionId,
    currentCwd: activeSession.cwd,
    onClose: closeSidebar,
    onReload: sidebar.reload,
    onSelectSession: selectSession,
    onNewSession: newSessionIn,
    onNewFolder: openWorkspacePicker,
    onRemoveFolder: sidebar.removeWorkspace,
    onOpenFolder: openSessionPicker,
    onRename: sidebar.rename,
    onHide: sidebar.hide,
    onRestore: sidebar.restore,
    onOpenArchive: openArchive,
    onOpenSettings: openSettings,
    onOpenMcp: openMcp,
    sessionActivity: mergedSessionActivity,
    activeSessions: mergedActiveSessions,
    onDismissActiveSession: qDismissActiveSession,
    onClearReadActiveSessions: qClearReadActiveSessions,
    bots: bots.bots,
    botRuns: bots.runs,
    togglingBotIds: bots.togglingIds,
    runningBotIds: bots.runningIds,
    botToggleError: bots.toggleError,
    onCreateBot: bots.create,
    onUpdateBot: bots.update,
    onToggleBot: bots.toggle,
    onRunBot: bots.runNow,
    onDeleteBot: bots.remove,
    onRestoreBot: bots.restore,
  };

  return (
    <div className="flex h-full min-h-0 bg-background text-foreground">
      {sidebarOpen && !narrow ? <FolderSidebar {...sidebarProps} variant="rail" /> : null}
      {sidebarOpen && narrow ? (
        <SidebarDrawer onClose={closeSidebar}>
          <FolderSidebar {...sidebarProps} variant="drawer" />
        </SidebarDrawer>
      ) : null}

      <div className="flex min-w-0 flex-1 flex-col">
        <HeaderBar
          session={activeSession}
          status={activeStatus}
          richUiMode={richUi ? "rich" : "markdown"}
          onRichUiModeChange={handleRichUiModeChange}
          onToggleSandbox={handleToggleSandbox}
          onSetProgressEvery={qSetProgressEvery}
          onSetBackgroundCheckEvery={qSetBackgroundCheckEvery}
          turnRunning={turnRunning}
          sidebarOpen={sidebarOpen}
          onToggleSidebar={toggleSidebar}
          watcher={activeSession.watcher}
          onConfigureWatcher={qConfigureWatcher}
          onWatcherAction={qWatcherAction}
          onOpenSettings={openSettings}
          isGlobalView={settingsOpen || mcpOpen}
          onReconnect={triggerManualReconnect}
        />

        {settingsOpen || mcpOpen ? (
          <ErrorBoundary
            label={settingsOpen ? "Settings" : "MCP Servers"}
            resetKey={settingsOpen ? "settings" : "mcp"}
          >
            <React.Suspense fallback={null}>
              {settingsOpen ? (
                <SettingsView
                  onBack={() => setSettingsOpen(false)}
                  notifications={notifications}
                />
              ) : (
                <McpView onBack={() => setMcpOpen(false)} />
              )}
            </React.Suspense>
          </ErrorBoundary>
        ) : null}

        {/* Keep SessionView mounted while Settings/MCP overlays are open so WebSocket and scroll never reset. */}
        <div
          className={cn(
            "flex min-h-0 flex-1 flex-col",
            (settingsOpen || mcpOpen) && "hidden",
          )}
        >
          <ErrorBoundary label="Chat workspace" resetKey={sessionId}>
            <SessionView
            quartz={quartz}
            richUi={richUi}
            bots={bots.bots}
            botRuns={bots.runs}
            runningBotIds={bots.runningIds}
            sharedText={sharedText}
            onSharedTextConsumed={consumeSharedText}
            composerRef={composerAnchorRef}
            jobsOpen={jobsOpen}
            onJobsOpenChange={setJobsOpen}
            modelPickerOpen={modelPickerOpen}
            onModelPickerOpenChange={setModelPickerOpen}
            onRunCommand={handleRunCommand}
            onOpenPalette={palette.openPalette}
            onOpenBotHistory={openBotHistory}
            onEditBot={editBannerBot}
            onRerunBot={rerunBannerBot}
          />
          </ErrorBoundary>
        </div>
      </div>

      <CommandPalette
        open={palette.open}
        commands={activeSession.commands}
        onOpenChange={palette.onOpenChange}
        onRun={handleRunCommand}
      />

      <React.Suspense fallback={null}>
        {picker !== null ? (
          <FolderPicker
            open={true}
            onOpenChange={(open) => {
              if (!open) setPicker(null);
            }}
            title={picker === "workspace" ? "Add a folder" : "New session"}
            chooseLabel={picker === "workspace" ? "Add to sidebar" : "Start session"}
            onChoose={(path) => {
              if (picker === "workspace") void sidebar.addWorkspace(path);
              else newSessionIn(path);
            }}
          />
        ) : null}

        {bannerEditBot !== null ? (
          <CreateBotModal
            open={true}
            initialBot={bannerEditBot}
            defaultCwd={activeSession.cwd}
            onClose={() => setBannerEditBot(null)}
            onSubmit={async (payload) => {
              if (bannerEditBot) await bots.update(bannerEditBot.id, payload);
            }}
          />
        ) : null}

        {bannerHistoryBotId !== null ? (
          <BotsHistoryModal
            open={true}
            bots={bots.bots}
            initialBotId={bannerHistoryBotId}
            onClose={() => setBannerHistoryBotId(null)}
            onOpenSession={selectSession}
            onRestoreBot={bots.restore}
          />
        ) : null}

        {archiveOpen ? (
          <SessionArchiveDialog
            open={true}
            onOpenChange={setArchiveOpen}
            data={sidebar.data}
            loading={sidebar.loading}
            error={sidebar.error}
            actionError={sidebar.actionError}
            onReload={sidebar.reload}
            onImport={sidebar.importSession}
            onRestore={sidebar.restore}
            returnFocusTo={archiveOpener}
          />
        ) : null}
      </React.Suspense>
    </div>
  );
}
