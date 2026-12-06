import * as React from "react";
import { Button, cn } from "@heroui/react";
import { ArrowUp, ChevronDown, Clock, CornerDownRight, Loader2, Mic, Plus, Square, X } from "lucide-react";
import { formatElapsedTime, type VoiceRecorderStatus } from "@/lib/useVoiceRecorder";
import { prefetchModels } from "@/lib/modelsApi";
import { ContextRing } from "./ContextRing";
import { formatEffortLabel } from "./composerHelpers";

export function ComposerToolbar({
  fileRef,
  disabled,
  canSend,
  turnRunning,
  sendMode = "steer",
  onChangeSendMode,
  bgCount,
  bgFailed,
  model,
  effort,
  contextPct,
  maxContextTokens,
  cacheHitPct,
  totalCostUsd,
  onAddFiles,
  onOpenJobs,
  onOpenModelPicker,
  voiceStatus = "idle",
  voiceElapsedSec = 0,
  onStartVoice,
  onStopVoice,
  onCancelVoice,
  onCancel,
  onSubmit,
}: {
  fileRef: React.RefObject<HTMLInputElement | null>;
  disabled: boolean;
  canSend: boolean;
  turnRunning: boolean;
  sendMode?: "steer" | "queue";
  onChangeSendMode?: (mode: "steer" | "queue") => void;
  bgCount: number;
  bgFailed: number;
  model?: string;
  effort?: string;
  contextPct?: number;
  maxContextTokens?: number;
  cacheHitPct?: number;
  totalCostUsd?: number;
  onAddFiles: (files: FileList | null) => void;
  onOpenJobs?: () => void;
  onOpenModelPicker?: () => void;
  voiceStatus?: VoiceRecorderStatus;
  voiceElapsedSec?: number;
  onStartVoice?: () => void;
  onStopVoice?: () => void;
  onCancelVoice?: () => void;
  onCancel: () => void;
  onSubmit: () => void;
}): React.ReactElement {
  return (
    <div className="mt-1 flex items-center gap-1 sm:gap-1.5">
      <input
        ref={fileRef}
        type="file"
        multiple
        className="sr-only"
        aria-label="File upload"
        onChange={(event) => {
          onAddFiles(event.target.files);
          event.target.value = "";
        }}
      />
      <Button
        size="sm"
        variant="ghost"
        isIconOnly
        isDisabled={disabled}
        onPress={() => fileRef.current?.click()}
        aria-label="Attach files"
        className="size-7 shrink-0 rounded-lg text-muted hover:bg-surface-secondary hover:text-foreground"
      >
        <Plus aria-hidden="true" className="size-4" />
      </Button>

      <div className="ml-auto flex min-w-0 flex-1 items-center justify-end gap-1 sm:gap-1.5">
        {bgCount > 0 || bgFailed > 0 ? (
          <button
            type="button"
            onClick={onOpenJobs}
            aria-label={
              bgFailed > 0
                ? `Background jobs: ${bgCount} running, ${bgFailed} failed. Click to inspect.`
                : `Background jobs running: ${bgCount}. Click to inspect.`
            }
            title="Click to open /jobs"
            className={cn(
              "inline-flex h-7 shrink-0 cursor-pointer items-center gap-1.5 whitespace-nowrap rounded-lg border px-2 font-mono text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus",
              bgFailed > 0
                ? "border-danger/40 bg-danger-soft text-danger-soft-foreground hover:bg-danger-soft/80"
                : "border-success/40 bg-success-soft text-success hover:bg-success-soft/80",
            )}
          >
            <span
              className={cn(
                "size-1.5 shrink-0 rounded-full",
                bgFailed > 0 ? "bg-danger" : "animate-pulse bg-success",
              )}
              aria-hidden="true"
            />
            <span className="sm:hidden">
              {bgFailed > 0 ? `${bgFailed} failed` : `bg × ${bgCount}`}
            </span>
            <span className="hidden sm:inline">
              {bgFailed > 0
                ? bgCount > 0
                  ? `bg × ${bgCount} · ${bgFailed} failed`
                  : `bg × ${bgFailed} failed`
                : `bg × ${bgCount}`}
            </span>
          </button>
        ) : null}
        {onOpenModelPicker ? (
          <button
            type="button"
            onClick={onOpenModelPicker}
            onMouseEnter={() => prefetchModels()}
            onFocus={() => prefetchModels()}
            aria-label={
              model
                ? `Switch model (current: ${model}${effort ? ` ${formatEffortLabel(effort)}` : ""})`
                : "Choose a model"
            }
            className="inline-flex h-7 min-w-0 max-w-[16rem] cursor-pointer items-center gap-1 overflow-hidden rounded-lg px-1.5 text-xs text-muted transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus sm:px-2"
          >
            <span className="truncate font-medium">{model || "Model"}</span>
            {effort ? (
              <span className="shrink-0 text-muted/80">{formatEffortLabel(effort)}</span>
            ) : null}
            <ChevronDown aria-hidden="true" className="size-3 shrink-0 text-muted/70" />
          </button>
        ) : null}
        {contextPct !== undefined ? (
          <ContextRing
            pct={contextPct}
            maxTokens={maxContextTokens}
            cacheHitPct={cacheHitPct}
            totalCostUsd={totalCostUsd}
          />
        ) : null}
        {turnRunning && onChangeSendMode ? (
          <div
            role="group"
            aria-label="Send mode while turn is running"
            className="inline-flex h-7 shrink-0 items-center rounded-lg border border-border/60 bg-surface-secondary/50 p-0.5 text-xs"
          >
            <button
              type="button"
              onClick={() => onChangeSendMode("steer")}
              aria-label="Steer"
              aria-pressed={sendMode === "steer"}
              title="Steer"
              className={cn(
                "inline-flex h-6 cursor-pointer items-center gap-1 rounded-md px-1.5 font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus sm:px-2",
                sendMode === "steer"
                  ? "bg-surface text-foreground shadow-xs"
                  : "text-muted hover:text-foreground",
              )}
            >
              <CornerDownRight aria-hidden="true" className="size-3" />
              <span className="hidden sm:inline">Steer</span>
            </button>
            <button
              type="button"
              onClick={() => onChangeSendMode("queue")}
              aria-label="Queue"
              aria-pressed={sendMode === "queue"}
              title="Queue"
              className={cn(
                "inline-flex h-6 cursor-pointer items-center gap-1 rounded-md px-1.5 font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus sm:px-2",
                sendMode === "queue"
                  ? "bg-surface text-foreground shadow-xs"
                  : "text-muted hover:text-foreground",
              )}
            >
              <Clock aria-hidden="true" className="size-3" />
              <span className="hidden sm:inline">Queue</span>
            </button>
          </div>
        ) : null}
        {voiceStatus === "recording" ? (
          <div
            role="group"
            aria-label="Voice recording controls"
            className="inline-flex h-8 shrink-0 items-center gap-1 rounded-full border border-danger/40 bg-danger-soft/70 pl-2.5 pr-1 text-xs text-danger-soft-foreground"
          >
            <span className="size-2 shrink-0 animate-pulse rounded-full bg-danger" aria-hidden="true" />
            <span className="font-mono text-xs font-medium tabular-nums">
              {formatElapsedTime(voiceElapsedSec)}
            </span>
            <Button
              size="sm"
              isIconOnly
              variant="ghost"
              onPress={onCancelVoice}
              aria-label="Cancel voice recording"
              className="size-6 shrink-0 rounded-full text-danger-soft-foreground hover:bg-danger/15"
            >
              <X aria-hidden="true" className="size-3.5" />
            </Button>
            <Button
              size="sm"
              isIconOnly
              variant="secondary"
              onPress={onStopVoice}
              aria-label="Stop recording and transcribe"
              className="size-6 shrink-0 rounded-full bg-danger text-white hover:bg-danger/90"
            >
              <Square aria-hidden="true" className="size-2.5 fill-current" />
            </Button>
          </div>
        ) : onStartVoice ? (
          <Button
            size="sm"
            isIconOnly
            variant="ghost"
            isDisabled={disabled || voiceStatus === "transcribing"}
            onPress={onStartVoice}
            aria-label={voiceStatus === "transcribing" ? "Transcribing audio" : "Start voice input"}
            className="size-8 shrink-0 rounded-full text-muted hover:bg-surface-secondary hover:text-foreground"
          >
            {voiceStatus === "transcribing" ? (
              <Loader2 aria-hidden="true" className="size-4 animate-spin" />
            ) : (
              <Mic aria-hidden="true" className="size-4" />
            )}
          </Button>
        ) : null}
        {turnRunning ? (
          <Button
            size="sm"
            isIconOnly
            variant="outline"
            onPress={onCancel}
            aria-label="Cancel the running turn"
            className="size-8 shrink-0 rounded-full"
          >
            <Square aria-hidden="true" className="size-3.5" />
          </Button>
        ) : null}
        <Button
          size="sm"
          isIconOnly
          variant={canSend ? "secondary" : "ghost"}
          isDisabled={!canSend}
          onPress={onSubmit}
          aria-label={
            turnRunning
              ? sendMode === "queue"
                ? "Queue for next turn"
                : "Steer the running turn"
              : "Send prompt"
          }
          className={cn(
            "size-8 shrink-0 rounded-full transition-all duration-150",
            canSend
              ? "bg-foreground/85 text-background shadow-xs hover:bg-foreground"
              : "border border-border/50 bg-surface-secondary/40 text-muted opacity-40",
          )}
        >
          {turnRunning ? (
            sendMode === "queue" ? (
              <Clock aria-hidden="true" className="size-4" />
            ) : (
              <CornerDownRight aria-hidden="true" className="size-4" />
            )
          ) : (
            <ArrowUp aria-hidden="true" className="size-4" />
          )}
        </Button>
      </div>
    </div>
  );
}
