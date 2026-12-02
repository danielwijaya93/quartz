import * as React from "react";
import { Button, Tooltip, cn } from "@heroui/react";
import {
  ArchiveRestore,
  Bot,
  Folder,
  MessageSquare,
  Plug,
  Settings,
  SquarePen,
} from "lucide-react";
import { ThemeToggle } from "../ThemeToggle";
import { directoryLabel, type SidebarSession } from "@/lib/sidebar";
import type { ActiveSessionItem } from "@/protocol";

export type SidebarSection = "workspaces" | "chats" | "bots";

export interface SideDockProps {
  activeSection: SidebarSection | null;
  onSelectSection: (section: SidebarSection) => void;
  onNewChat?: () => void;
  activeSessions: readonly ActiveSessionItem[];
  currentSessionId: string;
  sessionById: ReadonlyMap<string, SidebarSession>;
  renames: Readonly<Record<string, string>>;
  onSelectSession: (sessionId: string) => void;
  workspaceCount: number;
  chatCount: number;
  botCount: number;
  drawer: boolean;
  onClose: () => void;
  onOpenArchive: () => void;
  onOpenMcp?: () => void;
  onOpenSettings?: () => void;
}

const MAX_DOCK_LIVE_SESSIONS = 5;

function statusDotClass(kind: ActiveSessionItem["kind"]): string {
  if (kind === "permission" || kind === "error") return "bg-orange-500";
  if (kind === "working") return "bg-blue-500 motion-safe:animate-pulse";
  if (kind === "waiting") return "bg-amber-500";
  return "bg-emerald-500";
}

function statusText(kind: ActiveSessionItem["kind"]): string {
  if (kind === "permission" || kind === "error") return "Needs you";
  if (kind === "working") return "Working";
  if (kind === "waiting") return "Waiting";
  return "Done";
}

export function SideDock({
  activeSection,
  onSelectSection,
  onNewChat,
  activeSessions,
  currentSessionId,
  sessionById,
  renames,
  onSelectSession,
  workspaceCount,
  chatCount,
  botCount,
  drawer,
  onClose,
  onOpenArchive,
  onOpenMcp,
  onOpenSettings,
}: SideDockProps): React.ReactElement {
  const sections: readonly {
    id: SidebarSection;
    label: string;
    icon: React.ReactElement;
    count: number;
  }[] = [
    {
      id: "workspaces",
      label: "Workspaces",
      icon: <Folder aria-hidden="true" className="size-4" />,
      count: workspaceCount,
    },
    {
      id: "chats",
      label: "Chats",
      icon: <MessageSquare aria-hidden="true" className="size-4" />,
      count: chatCount,
    },
    {
      id: "bots",
      label: "Bots",
      icon: <Bot aria-hidden="true" className="size-4" />,
      count: botCount,
    },
  ];

  const visibleLive = activeSessions.slice(0, MAX_DOCK_LIVE_SESSIONS);

  return (
    <div
      data-testid="side-dock"
      className="flex h-full w-[52px] shrink-0 flex-col items-center justify-between border-r border-separator/80 bg-surface-secondary/35 py-2"
    >
      <div className="flex w-full flex-col items-center gap-1.5">
        {onNewChat ? (
          <>
            <Tooltip delay={250}>
              <Button
                isIconOnly
                size="sm"
                variant="secondary"
                aria-label="New chat"
                onPress={() => {
                  onNewChat();
                  if (drawer) onClose();
                }}
                className="size-9 min-w-9 rounded-lg text-foreground"
              >
                <SquarePen aria-hidden="true" className="size-4" />
              </Button>
              <Tooltip.Content>New chat</Tooltip.Content>
            </Tooltip>
            <div className="my-0.5 h-px w-6 bg-separator/80" aria-hidden="true" />
          </>
        ) : null}

        {visibleLive.length > 0 ? (
          <>
            <span className="text-[9px] font-semibold uppercase tracking-wider text-muted">
              Live
            </span>
            <div className="flex flex-col items-center gap-1" aria-label="Live active sessions">
              {visibleLive.map((item, idx) => {
                const session = sessionById.get(item.sessionId);
                const title =
                  renames[item.sessionId] ?? session?.title ?? item.title ?? "New session";
                const cwd = session?.cwd || item.cwd || "";
                const workspace = cwd ? directoryLabel(cwd) : "";
                const status = statusText(item.kind);
                const tooltipTitle = workspace
                  ? `${title} · ${workspace} · ${status}`
                  : `${title} · ${status}`;
                const isCurrent = item.sessionId === currentSessionId;
                return (
                  <Tooltip key={item.sessionId} delay={200}>
                    <button
                      type="button"
                      title={tooltipTitle}
                      aria-label={`${title} (${status})`}
                      aria-current={isCurrent ? "true" : undefined}
                      onClick={() => {
                        onSelectSession(item.sessionId);
                        if (drawer) onClose();
                      }}
                      className={cn(
                        "relative flex h-7 w-9 cursor-pointer items-center justify-center gap-1 rounded-lg border text-[10px] font-semibold tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-focus",
                        isCurrent
                          ? "border-accent/50 bg-accent-soft text-accent"
                          : "border-border/60 bg-background/70 text-foreground/90 hover:bg-surface-secondary",
                      )}
                    >
                      <span
                        aria-hidden="true"
                        className={cn("size-2 shrink-0 rounded-full", statusDotClass(item.kind))}
                      />
                      <span>{idx + 1}</span>
                    </button>
                    <Tooltip.Content>
                      <div className="flex flex-col gap-0.5 text-left">
                        <span className="font-medium text-foreground">{title}</span>
                        <span className="text-[11px] text-muted">
                          {workspace ? `${workspace} · ${status}` : status}
                        </span>
                      </div>
                    </Tooltip.Content>
                  </Tooltip>
                );
              })}
            </div>
            <div className="my-0.5 h-px w-6 bg-separator/80" aria-hidden="true" />
          </>
        ) : null}

        <div className="flex flex-col items-center gap-1" role="group" aria-label="Sidebar sections">
          {sections.map((section) => {
            const active = activeSection === section.id;
            return (
              <Tooltip key={section.id} delay={250}>
                <div className="relative">
                  <Button
                    isIconOnly
                    size="sm"
                    variant={active ? "secondary" : "ghost"}
                    aria-label={section.label}
                    aria-pressed={active}
                    onPress={() => onSelectSection(section.id)}
                    className={cn(
                      "size-9 min-w-9 rounded-lg transition-colors",
                      active
                        ? "border border-accent/40 bg-accent-soft text-accent"
                        : "text-muted hover:text-foreground",
                    )}
                  >
                    {section.icon}
                  </Button>
                  {section.count > 0 && !active ? (
                    <span
                      aria-hidden="true"
                      className="pointer-events-none absolute -right-1 -top-1 rounded-full border border-border/70 bg-surface-secondary px-1 text-[9px] font-semibold leading-3.5 tabular-nums text-foreground/85"
                    >
                      {section.count > 99 ? "99+" : section.count}
                    </span>
                  ) : null}
                </div>
                <Tooltip.Content>{section.label}</Tooltip.Content>
              </Tooltip>
            );
          })}
        </div>
      </div>

      <div className="flex w-full flex-col items-center gap-1">
        <ThemeToggle />
        <Tooltip delay={250}>
          <Button
            isIconOnly
            size="sm"
            variant="ghost"
            aria-label="Open the session archive"
            onPress={() => {
              onOpenArchive();
              if (drawer) onClose();
            }}
            className="size-8 min-w-8 text-muted hover:text-foreground"
          >
            <ArchiveRestore aria-hidden="true" className="size-4" />
          </Button>
          <Tooltip.Content>Import / restore session</Tooltip.Content>
        </Tooltip>
        {onOpenMcp ? (
          <Tooltip delay={250}>
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="Open MCP servers"
              onPress={() => {
                onOpenMcp();
                if (drawer) onClose();
              }}
              className="size-8 min-w-8 text-muted hover:text-foreground"
            >
              <Plug aria-hidden="true" className="size-4" />
            </Button>
            <Tooltip.Content>MCP servers</Tooltip.Content>
          </Tooltip>
        ) : null}
        {onOpenSettings ? (
          <Tooltip delay={250}>
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label="Open settings"
              onPress={() => {
                onOpenSettings();
                if (drawer) onClose();
              }}
              className="size-8 min-w-8 text-muted hover:text-foreground"
            >
              <Settings aria-hidden="true" className="size-4" />
            </Button>
            <Tooltip.Content>Settings</Tooltip.Content>
          </Tooltip>
        ) : null}
      </div>
    </div>
  );
}
