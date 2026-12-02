import * as React from "react";
import { cn } from "@heroui/react";
import { Bot, CornerDownLeft, FileText } from "lucide-react";
import type { MentionableBot } from "@/lib/botMentions";

export function FileMentionMenu({
  query,
  filesLoading,
  workspaceFilesCount,
  mentionBots = [],
  mentionFiles,
  activeFile,
  fileListRef,
  onHoverIndex,
  onSelectMention,
}: {
  query: string | undefined;
  filesLoading: boolean;
  workspaceFilesCount: number;
  mentionBots?: readonly MentionableBot[];
  mentionFiles: readonly string[];
  activeFile: number;
  fileListRef: React.RefObject<HTMLUListElement | null>;
  onHoverIndex: (index: number) => void;
  onSelectMention: (target: string) => void;
}): React.ReactElement {
  const hasBots = mentionBots.length > 0;
  const hasFiles = mentionFiles.length > 0;
  const hasAny = hasBots || hasFiles;

  return (
    <div
      role="region"
      aria-label="Mentions"
      className="absolute right-0 bottom-full left-0 z-20 mb-2 overflow-hidden rounded-xl border border-border bg-surface shadow-lg"
    >
      <div className="flex items-center justify-between border-b border-separator px-3 py-2 text-xs text-muted">
        <span className="font-medium text-foreground">{hasBots ? "Bots & Files" : "Files"}</span>
        <span>↑↓ navigate · Tab/Enter insert · Esc close</span>
      </div>
      {!hasAny && filesLoading && workspaceFilesCount === 0 ? (
        <p className="px-3 py-4 text-center text-sm text-muted">Loading workspace files…</p>
      ) : !hasAny ? (
        <p className="px-3 py-4 text-center text-sm text-muted">
          No bot or file matches “@{query}”.
        </p>
      ) : (
        <ul
          ref={fileListRef}
          id="inline-file-list"
          role="listbox"
          aria-label="Matching bots and workspace files"
          className="max-h-64 space-y-0.5 overflow-y-auto p-1.5"
        >
          {mentionBots.map((bot, index) => {
            const selected = index === activeFile;
            return (
              <li
                key={`bot:${bot.id}`}
                role="option"
                aria-selected={selected}
                onMouseEnter={() => onHoverIndex(index)}
                onMouseDown={(event) => {
                  event.preventDefault();
                  onSelectMention(bot.id);
                }}
                className={cn(
                  "flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs transition-colors",
                  selected
                    ? "bg-accent-soft text-accent-soft-foreground"
                    : "text-foreground hover:bg-surface-secondary/70",
                )}
              >
                <Bot aria-hidden="true" className="size-3.5 shrink-0 text-accent" />
                <span className="font-mono font-medium">@{bot.id}</span>
                {bot.name && bot.name !== bot.id ? (
                  <span className="min-w-0 flex-1 truncate text-muted">{bot.name}</span>
                ) : (
                  <span className="min-w-0 flex-1" />
                )}
                <span className="shrink-0 rounded-full border border-accent/25 bg-accent/10 px-1.5 py-0.5 text-[10px] font-medium text-accent">
                  bot
                </span>
                {selected ? (
                  <CornerDownLeft aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                ) : null}
              </li>
            );
          })}
          {mentionFiles.map((filePath, fileIndex) => {
            const index = mentionBots.length + fileIndex;
            const selected = index === activeFile;
            return (
              <li
                key={filePath}
                role="option"
                aria-selected={selected}
                onMouseEnter={() => onHoverIndex(index)}
                onMouseDown={(event) => {
                  event.preventDefault();
                  onSelectMention(filePath);
                }}
                className={cn(
                  "flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs transition-colors",
                  selected
                    ? "bg-accent-soft text-accent-soft-foreground"
                    : "text-foreground hover:bg-surface-secondary/70",
                )}
              >
                <FileText aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                <span className="min-w-0 flex-1 truncate font-mono">{filePath}</span>
                {selected ? (
                  <CornerDownLeft aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
