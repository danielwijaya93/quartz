import type { BotApprovalRecord as BotApproval, BotSpec } from "@/types/bots";

export interface DmMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  tools?: string[];
}

export interface BotGroup {
  group_id: string;
  name: string;
  bot_ids: string[];
  paused: boolean;
  max_bot_turns: number;
  consecutive_bot_turns: number;
  created_at: number;
  updated_at: number;
}

export interface GroupMessage {
  id: number;
  group_id: string;
  sender_type: "user" | "bot" | "system";
  sender_id: string;
  content: string;
  reply_to_id?: number | null;
  mentions: string[];
  created_at: number;
}

export type BotHubEvent =
  | { type: "hello"; ok: boolean }
  | { type: "bot_message"; botId: string; sessionId?: string; message: DmMessage }
  | { type: "bot_typing"; botId: string; groupId?: string; status: "writing" | "ready" }
  | { type: "group_message"; groupId: string; message: GroupMessage }
  | { type: "group_status"; groupId: string; paused: boolean; limitReached?: boolean; consecutiveBotTurns: number }
  | { type: "approval_requested"; botId: string; request: BotApproval }
  | { type: "approval_resolved"; request: BotApproval };

export type { BotApproval, BotSpec };
