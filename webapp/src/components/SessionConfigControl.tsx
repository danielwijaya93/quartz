import * as React from "react";
import { createPortal } from "react-dom";
import { cn } from "@heroui/react";
import { Activity, ChevronDown, ChevronUp, Clock, Eye, Shield, ShieldOff, SlidersHorizontal, Sparkles, X } from "lucide-react";
import { WatcherConfigForm, watcherPillSummary, type WatcherConfigUpdate } from "./WatcherControl";
import type { RichUiMode } from "@/lib/richUi";
import type { WatcherAction, WatcherState } from "@/protocol";

const PROGRESS_PRESETS: readonly { label: string; value: number }[] = [
  { label: "Off", value: 0 },
  { label: "3", value: 3 },
  { label: "5", value: 5 },
  { label: "10", value: 10 },
];

const BG_PRESETS: readonly { label: string; value: number }[] = [
  { label: "Off", value: 0 },
  { label: "1m", value: 60 },
  { label: "5m", value: 300 },
  { label: "15m", value: 900 },
];

function formatBgValue(seconds: number): string {
  if (seconds === 0) return "Off";
  if (seconds >= 60 && seconds % 60 === 0) return `${seconds / 60}m`;
  return `${seconds}s`;
}

function formatProgressValue(calls: number): string {
  return calls === 0 ? "Off" : `${calls}`;
}

function SwitchPill({ checked }: { checked: boolean }): React.ReactElement {
  return (
    <span
      aria-hidden="true"
      className={cn(
        "relative inline-flex h-4 w-7 shrink-0 items-center rounded-full border transition-colors duration-150",
        checked
          ? "border-foreground/30 bg-foreground/85"
          : "border-border bg-surface-secondary",
      )}
    >
      <span
        className={cn(
          "inline-block size-3 rounded-full transition-transform duration-150",
          checked ? "translate-x-3.5 bg-background" : "translate-x-0.5 bg-muted",
        )}
      />
    </span>
  );
}

interface CadenceRowProps {
  id: string;
  icon: React.ReactNode;
  label: string;
  effectiveValue: number;
  overrideValue: number | null;
  globalValue: number;
  presets: readonly { label: string; value: number }[];
  formatValue: (v: number) => string;
  min: number;
  max: number;
  unitHint: string;
  onChange?: (value: number | null) => void;
}

function CadenceRow({
  id,
  icon,
  label,
  effectiveValue,
  overrideValue,
  globalValue,
  presets,
  formatValue,
  min,
  max,
  unitHint,
  onChange,
}: CadenceRowProps): React.ReactElement {
  const isPreset = presets.some((p) => p.value === effectiveValue);
  const [customOpen, setCustomOpen] = React.useState(!isPreset);
  const [draft, setDraft] = React.useState(String(effectiveValue));

  React.useEffect(() => {
    setDraft(String(effectiveValue));
    setCustomOpen(!presets.some((p) => p.value === effectiveValue));
  }, [effectiveValue, presets]);

  const isOverridden = overrideValue !== null && overrideValue !== undefined;

  const commitCustom = (e: React.FormEvent) => {
    e.preventDefault();
    if (!onChange) return;
    const parsed = Number.parseInt(draft.trim(), 10);
    if (!Number.isFinite(parsed) || parsed < min || parsed > max) return;
    onChange(parsed);
    setCustomOpen(!presets.some((p) => p.value === parsed));
  };

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-foreground">
          {icon}
          <span>{label}</span>
        </span>
        <div className="flex items-center gap-1.5 text-[11px]">
          <span className={cn(isOverridden ? "font-medium text-accent" : "text-muted")}>
            {isOverridden ? `Custom (${formatValue(effectiveValue)})` : `Global (${formatValue(globalValue)})`}
          </span>
          {isOverridden && onChange ? (
            <button
              type="button"
              onClick={() => onChange(null)}
              aria-label={`Reset ${label} to global default`}
              className="rounded px-1 py-0.5 text-[10px] font-medium text-muted underline-offset-2 transition-colors hover:text-foreground hover:underline"
            >
              Reset
            </button>
          ) : null}
        </div>
      </div>

      <div
        role="group"
        aria-label={label}
        className="grid grid-cols-5 gap-0.5 rounded-lg bg-surface-secondary/75 p-0.5"
      >
        {presets.map((preset) => {
          const active = !customOpen && effectiveValue === preset.value;
          return (
            <button
              key={preset.value}
              type="button"
              disabled={!onChange}
              aria-pressed={active}
              onClick={() => {
                setCustomOpen(false);
                onChange?.(preset.value);
              }}
              className={cn(
                "rounded-md py-1 text-[11px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50",
                active
                  ? "bg-surface text-foreground shadow-xs"
                  : "text-muted hover:text-foreground",
              )}
            >
              {preset.label}
            </button>
          );
        })}
        <button
          type="button"
          disabled={!onChange}
          aria-pressed={customOpen}
          onClick={() => setCustomOpen((prev) => !prev)}
          className={cn(
            "rounded-md py-1 text-[11px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50",
            customOpen
              ? "bg-surface text-foreground shadow-xs"
              : "text-muted hover:text-foreground",
          )}
        >
          Custom
        </button>
      </div>

      {customOpen ? (
        <form onSubmit={commitCustom} className="flex items-center gap-1.5 pt-0.5">
          <input
            id={id}
            type="number"
            min={min}
            max={max}
            value={draft}
            aria-label={`${label} custom value`}
            onChange={(e) => setDraft(e.target.value)}
            className="h-7 w-24 rounded-lg border border-border bg-background px-2 text-xs text-foreground focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
          />
          <span className="flex-1 text-[11px] text-muted">{unitHint}</span>
          <button
            type="submit"
            className="h-7 rounded-lg bg-foreground px-2.5 text-[11px] font-medium text-background transition-opacity hover:opacity-90 focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
          >
            Apply
          </button>
        </form>
      ) : null}
    </div>
  );
}

export interface SessionConfigControlProps {
  sandboxed: boolean;
  onToggleSandbox?: () => void;
  turnRunning?: boolean;
  richUiMode: RichUiMode;
  onRichUiModeChange: (mode: RichUiMode) => void;
  progressEvery: number;
  progressEveryOverride: number | null;
  globalProgressEvery: number;
  onSetProgressEvery?: (value: number | null) => void;
  backgroundCheckEvery: number;
  backgroundCheckEveryOverride: number | null;
  globalBackgroundCheckEvery: number;
  onSetBackgroundCheckEvery?: (value: number | null) => void;
  watcher?: WatcherState | null;
  onConfigureWatcher?: (config: WatcherConfigUpdate) => void;
  onWatcherAction?: (action: WatcherAction) => void;
  onOpenSettings?: () => void;
}

export function SessionConfigControl({
  sandboxed,
  onToggleSandbox,
  turnRunning = false,
  richUiMode,
  onRichUiModeChange,
  progressEvery,
  progressEveryOverride,
  globalProgressEvery,
  onSetProgressEvery,
  backgroundCheckEvery,
  backgroundCheckEveryOverride,
  globalBackgroundCheckEvery,
  onSetBackgroundCheckEvery,
  watcher,
  onConfigureWatcher,
  onWatcherAction,
  onOpenSettings,
}: SessionConfigControlProps): React.ReactElement {
  const [open, setOpen] = React.useState(false);
  const [watcherExpanded, setWatcherExpanded] = React.useState(false);
  const containerRef = React.useRef<HTMLDivElement>(null);
  const dialogRef = React.useRef<HTMLDivElement>(null);

  React.useEffect(() => {
    if (!open) {
      setWatcherExpanded(false);
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node;
      if (
        !containerRef.current?.contains(target) &&
        !dialogRef.current?.contains(target) &&
        !(target instanceof Element && target.closest('[role="listbox"]'))
      ) {
        setOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [open]);

  const isRich = richUiMode === "rich";
  const hasOverride =
    isRich ||
    progressEveryOverride !== null ||
    backgroundCheckEveryOverride !== null;

  return (
    <div ref={containerRef} className="relative flex shrink-0 items-center">
      <button
        type="button"
        aria-label="Session configuration"
        aria-expanded={open}
        title={
          sandboxed
            ? "Session config (Sandbox on)"
            : "Session config — OS sandbox is OFF"
        }
        onClick={() => setOpen((v) => !v)}
        className={cn(
          "inline-flex h-7 cursor-pointer items-center gap-1.5 rounded-full border px-2.5 text-[11px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none",
          !sandboxed
            ? "border-danger/40 bg-danger/10 text-danger hover:bg-danger/15"
            : "border-border bg-surface-secondary/60 text-foreground/85 hover:border-accent/50 hover:bg-surface-secondary",
        )}
      >
        {!sandboxed ? (
          <ShieldOff aria-hidden="true" className="size-3 shrink-0 text-danger" />
        ) : (
          <SlidersHorizontal aria-hidden="true" className="size-3 shrink-0 text-muted" />
        )}
        <span className="hidden sm:inline">
          {!sandboxed ? "Sandbox Off" : "Session"}
        </span>
        {sandboxed && hasOverride ? (
          <span
            aria-hidden="true"
            className="size-1.5 rounded-full bg-accent"
          />
        ) : null}
      </button>

      {open
        ? createPortal(
            <div
              ref={dialogRef}
              role="dialog"
              aria-label="Session configuration"
              className={cn(
                "fixed inset-x-2 top-[calc(3.25rem+env(safe-area-inset-top))] z-50 rounded-xl border border-border bg-surface p-3.5 shadow-xl sm:left-auto sm:right-4",
                watcherExpanded ? "sm:w-96" : "sm:w-80",
              )}
            >
              <div className="mb-3 flex items-center justify-between">
                <span className="text-xs font-semibold text-foreground">
                  Session Config
                </span>
                <div className="flex items-center gap-2">
                  {onOpenSettings ? (
                    <button
                      type="button"
                      onClick={() => {
                        setOpen(false);
                        onOpenSettings();
                      }}
                      className="text-[11px] font-medium text-accent underline-offset-2 hover:underline"
                    >
                      Global Settings
                    </button>
                  ) : null}
                  <button
                    type="button"
                    aria-label="Close session configuration"
                    onClick={() => setOpen(false)}
                    className="rounded p-0.5 text-muted hover:text-foreground"
                  >
                    <X className="size-3.5" />
                  </button>
                </div>
              </div>

              <div className="space-y-2.5">
                <button
                  type="button"
                  role="switch"
                  aria-checked={sandboxed}
                  aria-label="OS Sandbox"
                  disabled={!onToggleSandbox || turnRunning}
                  title={
                    turnRunning
                      ? "Cannot toggle sandbox while a turn is running"
                      : sandboxed
                        ? "Kernel runs inside OS sandbox"
                        : "OS sandbox is disabled"
                  }
                  onClick={() => onToggleSandbox?.()}
                  className="flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-1.5 py-1 text-left transition-colors hover:bg-surface-secondary/60 focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-60"
                >
                  <div className="flex items-center gap-2">
                    {sandboxed ? (
                      <Shield aria-hidden="true" className="size-3.5 shrink-0 text-success" />
                    ) : (
                      <ShieldOff aria-hidden="true" className="size-3.5 shrink-0 text-danger" />
                    )}
                    <div>
                      <div className={cn("text-xs font-medium", sandboxed ? "text-foreground" : "text-danger")}>
                        OS Sandbox
                      </div>
                      <div className="text-[11px] text-muted">
                        {turnRunning ? "Locked while turn runs" : "Isolate kernel filesystem & network"}
                      </div>
                    </div>
                  </div>
                  <SwitchPill checked={sandboxed} />
                </button>

                <button
                  type="button"
                  role="switch"
                  aria-checked={isRich}
                  aria-label="Rich UI"
                  onClick={() => onRichUiModeChange(isRich ? "markdown" : "rich")}
                  className="flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-1.5 py-1 text-left transition-colors hover:bg-surface-secondary/60 focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
                >
                  <div className="flex items-center gap-2">
                    <Sparkles aria-hidden="true" className={cn("size-3.5 shrink-0", isRich ? "text-accent" : "text-muted")} />
                    <div>
                      <div className="text-xs font-medium text-foreground">Rich UI</div>
                      <div className="text-[11px] text-muted">Charts, tables & interactive forms</div>
                    </div>
                  </div>
                  <SwitchPill checked={isRich} />
                </button>
              </div>

              <div className="my-3 border-t border-separator/70" />

              <div className="space-y-3.5">
                <CadenceRow
                  id="session-progress-every"
                  icon={<Activity aria-hidden="true" className="size-3.5 text-muted" />}
                  label="Progress updates"
                  effectiveValue={progressEvery}
                  overrideValue={progressEveryOverride}
                  globalValue={globalProgressEvery}
                  presets={PROGRESS_PRESETS}
                  formatValue={formatProgressValue}
                  min={0}
                  max={1000}
                  unitHint="ipython calls (0 = off)"
                  onChange={onSetProgressEvery}
                />

                <CadenceRow
                  id="session-bg-check-every"
                  icon={<Clock aria-hidden="true" className="size-3.5 text-muted" />}
                  label="Background check"
                  effectiveValue={backgroundCheckEvery}
                  overrideValue={backgroundCheckEveryOverride}
                  globalValue={globalBackgroundCheckEvery}
                  presets={BG_PRESETS}
                  formatValue={formatBgValue}
                  min={0}
                  max={86400}
                  unitHint="seconds (0 = off)"
                  onChange={onSetBackgroundCheckEvery}
                />
              </div>

              {watcher && onConfigureWatcher && onWatcherAction ? (
                <>
                  <div className="my-3 border-t border-separator/70" />
                  <div>
                    <button
                      type="button"
                      aria-expanded={watcherExpanded}
                      aria-label="Turn Watcher settings"
                      onClick={() => setWatcherExpanded((v) => !v)}
                      className="flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-1.5 py-1 text-left transition-colors hover:bg-surface-secondary/60 focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
                    >
                      <span className="flex items-center gap-2 text-xs font-medium text-foreground">
                        <Eye aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                        <span>Turn Watcher</span>
                      </span>
                      <span className="flex items-center gap-1.5 text-[11px] text-muted">
                        <span className={cn(watcher.mode !== "off" && "font-medium text-accent")}>
                          {watcher.mode === "off" ? "Off" : watcherPillSummary(watcher)}
                        </span>
                        {watcherExpanded ? (
                          <ChevronUp aria-hidden="true" className="size-3.5" />
                        ) : (
                          <ChevronDown aria-hidden="true" className="size-3.5" />
                        )}
                      </span>
                    </button>

                    {watcherExpanded ? (
                      <div className="mt-2.5 rounded-lg border border-border/70 bg-surface-secondary/30 p-2.5">
                        <WatcherConfigForm
                          watcher={watcher}
                          onConfigure={onConfigureWatcher}
                          onAction={onWatcherAction}
                          onOpenSettings={onOpenSettings}
                          onDone={() => setWatcherExpanded(false)}
                          active={watcherExpanded}
                        />
                      </div>
                    ) : null}
                  </div>
                </>
              ) : null}
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
