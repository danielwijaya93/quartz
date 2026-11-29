import * as React from "react";
import {
  Connection,
  resolveSocketUrl,
  type ConnectionStatus,
} from "./lib/connection";
import {
  addPendingSteering,
  addUserPrompt,
  clearBgFailed as clearBgFailedState,
  initialState,
  reduce,
  setRowFormState,
  type QueuedMessage,
  type TranscriptState,
} from "./lib/transcript";
import type {
  ImageAttachment,
  PermissionDecision,
  ServerMessage,
  WatcherAction,
  WatcherMode,
} from "./protocol";

export interface QuartzApi {
  state: TranscriptState;
  status: ConnectionStatus;
  queuedMessages: QueuedMessage[];
  prompt: (text: string, images: ImageAttachment[]) => void;
  steer: (text: string) => void;
  enqueuePrompt: (text: string, images: ImageAttachment[]) => void;
  removeQueuedMessage: (id: string) => void;
  clearQueuedMessages: () => void;
  sendQueuedNow: () => void;
  steerQueuedMessage: (id: string) => void;
  cancel: () => void;
  runCommand: (name: string, arg?: string) => void;
  /** Start a fresh session. `cwd` is the folder the sidebar picked, if any. */
  newSession: (cwd?: string) => void;
  /** Resume a session from the sidebar. Its directory comes from its own log. */
  loadSession: (sessionId: string) => void;
  /** Persist trust for the active session's folder and reload it. */
  trustProject: () => void;
  /** Toggle OS sandbox for the active session. */
  setSandbox: (enabled: boolean) => void;
  /** Toggle Rich UI for the active session. */
  setRichUi: (enabled: boolean, systemPromptAppend?: string) => void;
  /** Set or clear per-session progress_every (null inherits global). */
  setProgressEvery: (value: number | null) => void;
  /** Set or clear per-session background_check_every (null inherits global). */
  setBackgroundCheckEvery: (value: number | null) => void;
  respondPermission: (requestId: string, decision: PermissionDecision) => void;
  /** Persist an OpenUI surface's form state onto the row that rendered it. */
  setFormState: (id: string, formState: Record<string, unknown>) => void;
  /** Clear the failed background job badge once the user opens /jobs. */
  clearBgFailed: () => void;
  /** Dismiss a non-permission item from Active Sessions. */
  dismissActiveSession: (sessionId: string) => void;
  /** Clear all read non-permission items from Active Sessions. */
  clearReadActiveSessions: () => void;
  /** Tell other connected devices that notifications were read. */
  markNotificationsRead: () => void;
  /** Update per-session Turn Watcher mode, goal, prompt template, delay, or max turns. */
  configureWatcher: (config: {
    mode?: WatcherMode;
    goal?: string;
    promptTemplate?: string;
    delaySeconds?: number;
    maxTurns?: number;
  }) => void;
  /** Trigger an immediate Turn Watcher action (continue_now, cancel_countdown, pause, resume, clear). */
  watcherAction: (action: WatcherAction) => void;
}

/**
 * The single point where the transport meets the reducer.
 *
 * Everything below is pure: this hook owns the one `Connection`, folds its frames
 * into transcript state, and exposes intent-level actions. Components never see a
 * socket or a protocol message.
 */
export interface UseQuartzOptions {
  /** Bind this connection directly to a specific session on initial `hello`. */
  initialSessionId?: string | null;
  /** When set (including ""), start a fresh session in this cwd on first open instead of attaching to default. */
  createFreshCwd?: string;
}

export function useQuartz(
  url?: string,
  systemPromptAppend = "",
  onServerMessage?: (message: ServerMessage) => void,
  onAuthError?: () => void,
  options?: UseQuartzOptions,
): QuartzApi {
  const [state, setState] = React.useState<TranscriptState>(initialState);
  const [status, setStatus] = React.useState<ConnectionStatus>("disconnected");
  const [queuedMessages, setQueuedMessages] = React.useState<QueuedMessage[]>([]);

  const queuedRef = React.useRef<QueuedMessage[]>(queuedMessages);
  queuedRef.current = queuedMessages;
  const activeSessionIdRef = React.useRef<string>("");
  const nextQueueIdRef = React.useRef<number>(1);
  const connectionRef = React.useRef<Connection | null>(null);
  // Read by the connection effect so a re-created connection (url change, remount)
  // inherits the current append instead of starting from an empty one.
  const appendRef = React.useRef(systemPromptAppend);
  const onMessageRef = React.useRef(onServerMessage);
  onMessageRef.current = onServerMessage;
  const onAuthErrorRef = React.useRef(onAuthError);
  onAuthErrorRef.current = onAuthError;
  const initialSessionIdRef = React.useRef(options?.initialSessionId ?? undefined);
  const createFreshCwdRef = React.useRef(options?.createFreshCwd);

  React.useEffect(() => {
    const target = url ?? resolveSocketUrl(window.location);
    const initialSessionId = initialSessionIdRef.current || undefined;
    const connection = new Connection(target, initialSessionId ? { initialSessionId } : undefined);
    connection.setSystemPromptAppend(appendRef.current);
    connectionRef.current = connection;

    let createdFresh = false;
    const offOpen = connection.on("open", () => {
      if (!createdFresh && !initialSessionId && createFreshCwdRef.current !== undefined) {
        createdFresh = true;
        connection.sendNewSession(createFreshCwdRef.current || undefined);
      }
    });
    // Coalesce rapid streaming deltas per animation frame so high-frequency
    // token streams render at display refresh rate instead of re-rendering per
    // WebSocket packet. Non-delta messages flush queued deltas first so ordering
    // is strictly preserved.
    let pendingDeltas: ServerMessage[] = [];
    let deltaFrame: number | null = null;

    const flushPendingDeltas = (): void => {
      if (deltaFrame !== null && typeof window !== "undefined") {
        window.cancelAnimationFrame(deltaFrame);
      }
      deltaFrame = null;
      if (pendingDeltas.length === 0) return;
      const batch = pendingDeltas;
      pendingDeltas = [];
      setState((prev) => {
        let next = prev;
        for (const frame of batch) {
          next = reduce(next, frame);
        }
        return next;
      });
    };

    const offMessage = connection.on("message", (message) => {
      if (
        (message.type === "text_delta" || message.type === "thinking_delta") &&
        typeof window !== "undefined" &&
        typeof window.requestAnimationFrame === "function"
      ) {
        pendingDeltas.push(message);
        if (deltaFrame === null) {
          deltaFrame = window.requestAnimationFrame(flushPendingDeltas);
        }
        onMessageRef.current?.(message);
        return;
      }
      if (pendingDeltas.length > 0) {
        flushPendingDeltas();
      }
      if (message.type === "session_state") {
        const nextId = message.sessionId;
        if (activeSessionIdRef.current && activeSessionIdRef.current !== nextId) {
          queuedRef.current = [];
          setQueuedMessages([]);
        }
        activeSessionIdRef.current = nextId;
      }
      setState((prev) => reduce(prev, message));
      if (
        message.type === "turn_end" &&
        message.status !== "aborted" &&
        message.status !== "error" &&
        queuedRef.current.length > 0
      ) {
        const batch = queuedRef.current;
        queuedRef.current = [];
        setQueuedMessages([]);
        const combinedText = batch.map((m) => m.text).filter(Boolean).join("\n\n");
        const combinedImages = batch.flatMap((m) => m.images);
        if (combinedText || combinedImages.length > 0) {
          setState((prev) => addUserPrompt(prev, combinedText, combinedImages));
          connection.sendPrompt(combinedText, combinedImages);
        }
      }
      onMessageRef.current?.(message);
    });
    const offStatus = connection.on("status", setStatus);
    const offAuthError = connection.on("authError", () => {
      onAuthErrorRef.current?.();
    });

    connection.connect();

    return () => {
      if (deltaFrame !== null && typeof window !== "undefined") {
        window.cancelAnimationFrame(deltaFrame);
        deltaFrame = null;
      }
      pendingDeltas = [];
      offOpen();
      offMessage();
      offStatus();
      offAuthError();
      connection.close();
      connectionRef.current = null;
    };
  }, [url]);

  /**
   * Hand the session's system-prompt append to the connection.
   *
   * The value is stored on the connection even when the socket is not open yet, so
   * the very first `hello` -- the one that builds the runtime -- already carries
   * it. A later change re-sends `hello`, which the server applies to the live
   * session, so toggling Rich UI takes effect on the next turn.
   */
  React.useEffect(() => {
    appendRef.current = systemPromptAppend;
    connectionRef.current?.setSystemPromptAppend(systemPromptAppend);
  }, [systemPromptAppend]);

  const prompt = React.useCallback((text: string, images: ImageAttachment[]) => {
    // Echo first: the wire has no `user_message` frame, so the transcript would
    // otherwise not show what was asked until the page reloaded.
    setState((prev) => addUserPrompt(prev, text, images));
    connectionRef.current?.sendPrompt(text, images);
  }, []);

  const steer = React.useCallback((text: string) => {
    setState((prev) => addPendingSteering(prev, text));
    connectionRef.current?.sendSteer(text);
  }, []);

  const enqueuePrompt = React.useCallback((text: string, images: ImageAttachment[]) => {
    const trimmed = text.trim();
    if (!trimmed && images.length === 0) return;
    const id = `q-${nextQueueIdRef.current++}`;
    const next = [...queuedRef.current, { id, text: trimmed, images }];
    queuedRef.current = next;
    setQueuedMessages(next);
  }, []);

  const removeQueuedMessage = React.useCallback((id: string) => {
    const next = queuedRef.current.filter((m) => m.id !== id);
    queuedRef.current = next;
    setQueuedMessages(next);
  }, []);

  const clearQueuedMessages = React.useCallback(() => {
    queuedRef.current = [];
    setQueuedMessages([]);
  }, []);

  const sendQueuedNow = React.useCallback(() => {
    const batch = queuedRef.current;
    if (batch.length === 0) return;
    queuedRef.current = [];
    setQueuedMessages([]);
    const combinedText = batch.map((m) => m.text).filter(Boolean).join("\n\n");
    const combinedImages = batch.flatMap((m) => m.images);
    if (combinedText || combinedImages.length > 0) {
      prompt(combinedText, combinedImages);
    }
  }, [prompt]);

  const steerQueuedMessage = React.useCallback(
    (id: string) => {
      const target = queuedRef.current.find((m) => m.id === id);
      if (!target || !target.text.trim()) return;
      const next = queuedRef.current.filter((m) => m.id !== id);
      queuedRef.current = next;
      setQueuedMessages(next);
      steer(target.text);
    },
    [steer],
  );

  const cancel = React.useCallback(() => {
    connectionRef.current?.sendCancel();
  }, []);

  const runCommand = React.useCallback((name: string, arg?: string) => {
    connectionRef.current?.sendCommand(name, arg);
  }, []);

  const newSession = React.useCallback((cwd?: string) => {
    queuedRef.current = [];
    setQueuedMessages([]);
    setState((prev) => ({
      ...initialState,
      session: prev.session,
      ...(prev.activeSessions !== undefined ? { activeSessions: prev.activeSessions } : {}),
    }));
    connectionRef.current?.sendNewSession(cwd);
  }, []);

  const loadSession = React.useCallback((sessionId: string) => {
    // No local reset here: the reducer retires the old transcript when
    // `session_state` arrives for a different session id, which also covers a
    // session switched from somewhere else.
    connectionRef.current?.sendLoadSession(sessionId);
  }, []);

  const trustProject = React.useCallback(() => {
    connectionRef.current?.sendTrustProject();
  }, []);

  const setSandbox = React.useCallback((enabled: boolean) => {
    connectionRef.current?.sendSetSandbox(enabled);
  }, []);

  const setRichUi = React.useCallback((enabled: boolean, systemPromptAppend = "") => {
    connectionRef.current?.sendSetRichUi(enabled, systemPromptAppend);
  }, []);

  const setProgressEvery = React.useCallback((value: number | null) => {
    connectionRef.current?.sendSetProgressEvery(value);
  }, []);

  const setBackgroundCheckEvery = React.useCallback((value: number | null) => {
    connectionRef.current?.sendSetBackgroundCheckEvery(value);
  }, []);

  const respondPermission = React.useCallback(
    (requestId: string, decision: PermissionDecision) => {
      connectionRef.current?.sendPermissionResponse(requestId, decision);
    },
    [],
  );

  const setFormState = React.useCallback(
    (id: string, formState: Record<string, unknown>) => {
      setState((prev) => setRowFormState(prev, id, formState));
    },
    [],
  );

  const clearBgFailed = React.useCallback(() => {
    setState((prev) => clearBgFailedState(prev));
  }, []);

  const dismissActiveSession = React.useCallback((sessionId: string) => {
    connectionRef.current?.sendActiveSessionDismiss(sessionId);
  }, []);

  const clearReadActiveSessions = React.useCallback(() => {
    connectionRef.current?.sendActiveSessionsClearRead();
  }, []);

  const markNotificationsRead = React.useCallback(() => {
    connectionRef.current?.sendNotificationsRead();
  }, []);

  const configureWatcher = React.useCallback(
    (config: {
      mode?: WatcherMode;
      goal?: string;
      promptTemplate?: string;
      delaySeconds?: number;
      maxTurns?: number;
    }) => {
      connectionRef.current?.sendWatcherConfigure(config);
    },
    [],
  );

  const watcherAction = React.useCallback((action: WatcherAction) => {
    connectionRef.current?.sendWatcherAction(action);
  }, []);

  return React.useMemo(
    () => ({
      state,
      status,
      queuedMessages,
      prompt,
      steer,
      enqueuePrompt,
      removeQueuedMessage,
      clearQueuedMessages,
      sendQueuedNow,
      steerQueuedMessage,
      cancel,
      runCommand,
      newSession,
      loadSession,
      trustProject,
      setSandbox,
      setRichUi,
      setProgressEvery,
      setBackgroundCheckEvery,
      respondPermission,
      setFormState,
      clearBgFailed,
      dismissActiveSession,
      clearReadActiveSessions,
      markNotificationsRead,
      configureWatcher,
      watcherAction,
    }),
    [
      state,
      status,
      queuedMessages,
      prompt,
      steer,
      enqueuePrompt,
      removeQueuedMessage,
      clearQueuedMessages,
      sendQueuedNow,
      steerQueuedMessage,
      cancel,
      runCommand,
      newSession,
      loadSession,
      trustProject,
      setSandbox,
      setRichUi,
      setProgressEvery,
      setBackgroundCheckEvery,
      respondPermission,
      setFormState,
      clearBgFailed,
      dismissActiveSession,
      clearReadActiveSessions,
      markNotificationsRead,
      configureWatcher,
      watcherAction,
    ],
  );
}