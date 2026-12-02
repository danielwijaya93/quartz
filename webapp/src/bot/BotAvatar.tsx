import * as React from "react";
import { Bot, Brain, Compass, Shield, Sparkles, Terminal, Zap } from "lucide-react";

export const AVATAR_OPTIONS = [
  { id: "bot", label: "Bot" },
  { id: "sparkles", label: "Sparkles" },
  { id: "terminal", label: "Coder" },
  { id: "brain", label: "Brain" },
  { id: "compass", label: "Research" },
  { id: "shield", label: "Guard" },
  { id: "zap", label: "Fast" },
] as const;

export const COLOR_OPTIONS = [
  "#6366f1",
  "#10b981",
  "#3b82f6",
  "#f59e0b",
  "#ec4899",
  "#8b5cf6",
  "#14b8a6",
] as const;

function renderIcon(avatar: string, className: string): React.ReactElement {
  switch (avatar) {
    case "sparkles":
      return <Sparkles className={className} />;
    case "terminal":
      return <Terminal className={className} />;
    case "brain":
      return <Brain className={className} />;
    case "compass":
      return <Compass className={className} />;
    case "shield":
      return <Shield className={className} />;
    case "zap":
      return <Zap className={className} />;
    default:
      return <Bot className={className} />;
  }
}

export interface BotAvatarProps {
  avatar?: string;
  color?: string;
  size?: "sm" | "md" | "lg";
  status?: "online" | "writing" | "approval" | "paused";
}

export function BotAvatar({
  avatar = "bot",
  color = "#6366f1",
  size = "md",
  status,
}: BotAvatarProps): React.ReactElement {
  const boxCls = size === "sm" ? "size-7" : size === "lg" ? "size-11" : "size-9";
  const iconCls = size === "sm" ? "size-3.5" : size === "lg" ? "size-5" : "size-4";
  const dotCls =
    status === "writing"
      ? "bg-blue-500 animate-pulse"
      : status === "approval"
        ? "bg-amber-500"
        : status === "paused"
          ? "bg-zinc-400"
          : "bg-emerald-500";

  return (
    <div className="relative inline-flex shrink-0">
      <div
        className={`${boxCls} flex items-center justify-center rounded-full text-white shadow-xs`}
        style={{ backgroundColor: color || "#6366f1" }}
      >
        {renderIcon(avatar, iconCls)}
      </div>
      {status && (
        <span
          className={`absolute -bottom-0.5 -right-0.5 size-2.5 rounded-full ring-2 ring-background ${dotCls}`}
        />
      )}
    </div>
  );
}
