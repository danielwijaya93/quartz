import * as React from "react";
import { cn } from "@heroui/react";
import { CornerDownLeft } from "lucide-react";
import { isTerminalOnly } from "../CommandPalette";
import type { Command } from "@/protocol";

export function SlashMenu({
  slashQuery,
  inlineCommands,
  activeCmd,
  cmdListRef,
  onHoverIndex,
  onRunCommand,
}: {
  slashQuery: string | null;
  inlineCommands: readonly Command[];
  activeCmd: number;
  cmdListRef: React.RefObject<HTMLUListElement | null>;
  onHoverIndex: (index: number) => void;
  onRunCommand: (name: string) => void;
}): React.ReactElement {
  const [hasMoreBelow, setHasMoreBelow] = React.useState(false);

  const syncScrollFade = React.useCallback(() => {
    const node = cmdListRef.current;
    if (!node) {
      setHasMoreBelow(false);
      return;
    }
    setHasMoreBelow(node.scrollHeight - node.scrollTop - node.clientHeight > 2);
  }, [cmdListRef]);

  React.useEffect(() => {
    syncScrollFade();
  }, [inlineCommands.length, syncScrollFade]);

  return (
    <div
      role="region"
      aria-label="Slash commands"
      className="absolute right-0 bottom-full left-0 z-20 mb-2 overflow-hidden rounded-xl border border-border bg-surface shadow-lg"
    >
      <div className="flex items-center justify-between border-b border-separator px-3 py-2 text-xs text-muted">
        <span className="font-medium text-foreground">Commands</span>
        <span>↑↓ navigate · Tab complete · Enter run · Esc close</span>
      </div>
      {inlineCommands.length === 0 ? (
        <p className="px-3 py-4 text-center text-sm text-muted">
          No command matches “/{slashQuery}”. Press Enter to send as text or Esc to close.
        </p>
      ) : (
        <div className="relative">
          <ul
            ref={cmdListRef}
            id="inline-command-list"
            role="listbox"
            aria-label="Available commands"
            onScroll={syncScrollFade}
            className="max-h-64 space-y-0.5 overflow-y-auto p-1.5"
          >
            {inlineCommands.map((command, index) => {
              const selected = index === activeCmd;
              const terminalOnly = isTerminalOnly(command);
              return (
                <li
                  key={command.name}
                  id={`inline-command-${command.name}`}
                  role="option"
                  aria-selected={selected}
                  data-selected={selected}
                  onMouseEnter={() => onHoverIndex(index)}
                  onMouseDown={(event) => {
                    event.preventDefault();
                    onRunCommand(command.name);
                  }}
                  className={cn(
                    "grid min-h-9 cursor-pointer grid-cols-[minmax(9.5rem,12rem)_minmax(0,1fr)_auto] items-center gap-3 rounded-lg px-2.5 py-1.5 text-sm",
                    selected
                      ? "bg-accent-soft text-accent-soft-foreground"
                      : "text-foreground hover:bg-surface-secondary",
                    terminalOnly && "opacity-60",
                  )}
                >
                  <span
                    className="flex min-w-0 items-baseline gap-1.5 overflow-hidden"
                    title={command.usage ? `/${command.name} ${command.usage}` : `/${command.name}`}
                  >
                    <span className="shrink-0 font-mono text-xs font-semibold">
                      /{command.name}
                    </span>
                    {command.usage ? (
                      <span className="min-w-0 truncate font-mono text-[11px] text-muted">
                        {command.usage}
                      </span>
                    ) : null}
                  </span>
                  <span className="min-w-0 truncate text-xs text-muted">
                    {command.description}
                  </span>
                  <span className="flex shrink-0 items-center justify-end">
                    {terminalOnly ? (
                      <span className="rounded bg-surface-secondary px-1.5 py-0.5 text-[10px] font-medium text-muted">
                        Terminal
                      </span>
                    ) : selected ? (
                      <CornerDownLeft aria-hidden="true" className="size-3.5 text-muted" />
                    ) : null}
                  </span>
                </li>
              );
            })}
          </ul>
          {hasMoreBelow ? (
            <div
              aria-hidden="true"
              data-testid="slash-menu-scroll-fade"
              className="pointer-events-none absolute right-0 bottom-0 left-0 h-6 bg-gradient-to-t from-surface to-transparent"
            />
          ) : null}
        </div>
      )}
    </div>
  );
}
