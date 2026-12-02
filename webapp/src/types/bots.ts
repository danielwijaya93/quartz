export type BotTriggerType = "cron" | "webhook" | "poll";

export interface BotIdentity {
  goal: string;
  responsibility: string;
}

export interface BotProfile {
  avatar: string;
  color: string;
  bio: string;
}

export interface BotModelConfig {
  provider?: string | null;
  model?: string | null;
  effort?: string | null;
}

export interface BotQuartzChannelConfig {
  enabled: boolean;
  allow_mentions: boolean;
}

export interface BotTelegramChannelConfig {
  enabled: boolean;
  allowed_user_ids: number[];
  notify_chat_id?: number | null;
}

export interface BotTriggerConfig {
  id: string;
  type: BotTriggerType;
  instruction: string;
  expression: string;
  timezone: string;
  secret_name: string;
  event_filter: string;
  poll_url: string;
  interval_seconds: number;
}

export interface BotWakeUpsConfig {
  quartz: BotQuartzChannelConfig;
  telegram: BotTelegramChannelConfig;
  triggers: BotTriggerConfig[];
  notify_target: "quartz" | "telegram";
  quiet_runs: boolean;
}

export interface BotToolsConfig {
  allowed_skills: string[];
  allowed_mcps: string[];
}

export interface BotWorkspaceConfig {
  allowed_paths: string[];
  use_worktree: boolean;
}

export interface BotPermissionPolicy {
  auto_allow: string[];
  require_approval: string[];
}

export interface BotSpec {
  id: string;
  name: string;
  enabled: boolean;
  identity: BotIdentity;
  profile?: BotProfile;
  model: BotModelConfig;
  wakeups: BotWakeUpsConfig;
  tools: BotToolsConfig;
  workspace: BotWorkspaceConfig;
  permissions: BotPermissionPolicy;
  created_at?: number;
  updated_at?: number;
  secretNames?: string[];
}

export interface BotFormValues {
  id?: string;
  name: string;
  enabled: boolean;
  identity: BotIdentity;
  model: BotModelConfig;
  wakeups: BotWakeUpsConfig;
  tools: BotToolsConfig;
  workspace: BotWorkspaceConfig;
  permissions: BotPermissionPolicy;
  secrets?: Record<string, string>;
  memory_md?: string;
  reason?: string;
}

export type BotRunStatus = "running" | "ok" | "waiting_permission" | "error" | "cancelled";

export interface BotRunRecord {
  run_id: string;
  bot_id: string;
  source: string;
  sender: string;
  trust_level: string;
  status: BotRunStatus | string;
  summary: string;
  created_at: number;
  finished_at: number | null;
  session_id?: string | null;
}

export interface BotSnapshotRecord {
  id: number;
  bot_id: string;
  spec: BotSpec;
  memory_md: string;
  reason: string;
  actor: string;
  created_at: number;
}

export interface BotApprovalRecord {
  request_id: string;
  bot_id: string;
  channel: string;
  thread_key: string;
  action: string;
  status: string;
  decision: string | null;
  actor: string | null;
  expires_at: number;
  created_at: number;
  resolved_at: number | null;
}

export interface BotCreatorDraftResponse {
  createOnly: boolean;
  spec: BotSpec;
  secretNames: string[];
  preview: Record<string, unknown>;
  systemPrompt?: string;
}

export type BotSnapshot = BotSnapshotRecord;
export type BotWakeupRun = BotRunRecord;
export type BotPatchPayload = Partial<BotFormValues>;
export type BotCreatePayload = BotFormValues;
export type BotCreatorDraft = BotCreatorDraftResponse;

export type BotConfig = BotSpec;
export interface DeletedBotRecord {
  bot_id: string;
  deleted_at: number;
  name?: string;
}
