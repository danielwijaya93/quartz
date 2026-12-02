import * as React from "react";
import { BotRunBanner } from "./BotRunBanner";
import { Transcript } from "./Transcript";
import { StatusLine } from "./StatusLine";
import { JobsTray } from "./JobsTray";
import { BotApprovalCard } from "./BotApprovalCard";
import { PermissionPromptCard } from "./PermissionPromptCard";
import { Composer } from "./Composer";
import { TrustFolderDialog } from "./TrustFolderDialog";
import { ModelPickerDialog } from "./ModelPickerDialog";
import type { QuartzApi } from "@/useQuartz";
import type { ImageAttachment } from "@/protocol";
import type { BotConfig, BotRunRecord } from "@/types/bots";

export interface SessionViewProps {
  quartz: QuartzApi;
  richUi: boolean;
  bots: readonly BotConfig[];
  botRuns: readonly BotRunRecord[];
  runningBotIds: ReadonlySet<string>;
  sharedText: string | null;
  onSharedTextConsumed: () => void;
  composerRef: React.RefObject<HTMLTextAreaElement | null>;
  jobsOpen: boolean;
  onJobsOpenChange: (open: boolean) => void;
  modelPickerOpen: boolean;
  onModelPickerOpenChange: (open: boolean) => void;
  onRunCommand: (name: string, arg?: string) => void;
  onOpenPalette: () => void;
  onOpenBotHistory: (botId: string) => void;
  onEditBot: (bot: BotConfig) => void;
  onRerunBot: (botId: string) => void;
}

export const SessionView = React.memo(function SessionView({
  quartz,
  richUi,
  bots,
  botRuns,
  runningBotIds,
  sharedText,
  onSharedTextConsumed,
  composerRef,
  jobsOpen,
  onJobsOpenChange,
  modelPickerOpen,
  onModelPickerOpenChange,
  onRunCommand,
  onOpenPalette,
  onOpenBotHistory,
  onEditBot,
  onRerunBot,
}: SessionViewProps): React.ReactElement {
  const [dismissedTrustCwds, setDismissedTrustCwds] = React.useState<ReadonlySet<string>>(
    () => new Set(),
  );

  const {
    state: qState,
    status: qStatus,
    prompt: qPrompt,
    steer: qSteer,
    cancel: qCancel,
    trustProject: qTrustProject,
    respondPermission: qRespondPermission,
    respondBotApproval: qRespondBotApproval,
    setFormState: qSetFormState,
    clearBgFailed: qClearBgFailed,
  } = quartz;

  const sessionId = qState.session.sessionId;
  const bgCount = qState.session.bgCount ?? 0;

  const activeBotRun = React.useMemo(
    () => (sessionId ? botRuns.find((r) => r.session_id === sessionId) : undefined),
    [botRuns, sessionId],
  );
  const activeBotConfig = React.useMemo(
    () => (activeBotRun ? bots.find((b) => b.id === activeBotRun.bot_id) : undefined),
    [activeBotRun, bots],
  );

  const projectTrust = qState.session.projectTrust;
  const trustPromptOpen = Boolean(
    projectTrust?.needsTrust && !dismissedTrustCwds.has(projectTrust.cwd),
  );

  const onSubmit = React.useCallback(
    (text: string, images: ImageAttachment[]) => {
      qPrompt(text, images);
    },
    [qPrompt],
  );

  const onPrompt = React.useCallback(
    (text: string) => {
      qPrompt(text, []);
    },
    [qPrompt],
  );

  const handleToggleJobs = React.useCallback(() => {
    qClearBgFailed();
    onJobsOpenChange(!jobsOpen);
  }, [qClearBgFailed, onJobsOpenChange, jobsOpen]);

  const handleCloseJobs = React.useCallback(() => {
    onJobsOpenChange(false);
  }, [onJobsOpenChange]);

  const handleOpenModelPicker = React.useCallback(() => {
    onModelPickerOpenChange(true);
  }, [onModelPickerOpenChange]);

  const handleTrustProject = React.useCallback(() => {
    qTrustProject();
  }, [qTrustProject]);

  const isEmptySession = qState.rows.length === 0;

  return (
    <section
      aria-label="Session workspace"
      className="flex h-full min-h-0 flex-1 flex-col overflow-hidden bg-background"
    >
      {activeBotRun ? (
        <BotRunBanner
          run={activeBotRun}
          bot={activeBotConfig}
          isRunning={runningBotIds.has(activeBotRun.bot_id)}
          onOpenHistory={onOpenBotHistory}
          onEditBot={onEditBot}
          onRerun={onRerunBot}
        />
      ) : null}

      <div
        data-testid="session-stage"
        data-empty={isEmptySession ? "true" : "false"}
        className={
          isEmptySession
            ? "flex min-h-0 flex-1 flex-col justify-center gap-7 overflow-y-auto py-6"
            : "flex min-h-0 flex-1 flex-col overflow-hidden"
        }
      >
        <Transcript
          rows={qState.rows}
          turnRunning={qState.turnRunning}
          cwd={qState.session.cwd}
          richUi={richUi}
          centered={isEmptySession}
          onPrompt={onPrompt}
          onFormState={qSetFormState}
          onRunCommand={onRunCommand}
        />

        <StatusLine label={qState.status} status={qStatus} turnRunning={qState.turnRunning} />

        <JobsTray
          open={jobsOpen}
          sessionId={sessionId || undefined}
          bgCount={bgCount}
          onClose={handleCloseJobs}
        />

        {qState.session.pendingPermission ? (
          <PermissionPromptCard
            permission={qState.session.pendingPermission}
            onRespond={qRespondPermission}
          />
        ) : null}

        {(qState.session.pendingBotApprovals ?? []).map((approval) => (
          <BotApprovalCard
            key={approval.requestId}
            approval={approval}
            onResolve={qRespondBotApproval}
          />
        ))}

        <Composer
          connection={qStatus}
          cwd={qState.session.cwd}
          turnRunning={qState.turnRunning}
          fatalError={qState.fatalError}
          commands={qState.session.commands}
          bots={bots}
          model={qState.session.model}
          effort={qState.session.effort}
          contextPct={qState.session.contextPct}
          maxContextTokens={qState.session.maxContextTokens}
          cacheHitPct={qState.session.cacheHitPct}
          totalCostUsd={qState.session.totalCostUsd}
          bgCount={qState.session.bgCount}
          bgFailed={qState.session.bgFailed}
          onOpenJobs={handleToggleJobs}
          onOpenModelPicker={handleOpenModelPicker}
          queuedMessages={quartz.queuedMessages}
          onSubmit={onSubmit}
          onSteer={qSteer}
          onEnqueue={quartz.enqueuePrompt}
          onRemoveQueued={quartz.removeQueuedMessage}
          onClearQueued={quartz.clearQueuedMessages}
          onSendQueuedNow={quartz.sendQueuedNow}
          onSteerQueued={quartz.steerQueuedMessage}
          onCancel={qCancel}
          onRunCommand={onRunCommand}
          onOpenPalette={onOpenPalette}
          sharedText={sharedText}
          onSharedTextConsumed={onSharedTextConsumed}
          textareaRef={composerRef}
          centered={isEmptySession}
        />
      </div>

      <TrustFolderDialog
        open={trustPromptOpen}
        cwd={projectTrust?.cwd ?? ""}
        files={projectTrust?.files ?? []}
        onTrust={handleTrustProject}
        onDismiss={() => {
          if (!projectTrust) return;
          setDismissedTrustCwds((prev) => new Set(prev).add(projectTrust.cwd));
        }}
      />

      <ModelPickerDialog
        open={modelPickerOpen}
        onOpenChange={onModelPickerOpenChange}
        sessionId={sessionId || undefined}
        currentModel={qState.session.model}
        currentEffort={qState.session.effort}
      />
    </section>
  );
});
