import * as React from "react";
import { Button } from "@heroui/react";
import { Bot, ShieldAlert } from "lucide-react";
import type { BotApprovalDecision, PendingBotApproval } from "@/protocol";

export interface BotApprovalCardProps {
  approval: PendingBotApproval;
  onResolve: (requestId: string, decision: BotApprovalDecision) => void;
}

export function BotApprovalCard({
  approval,
  onResolve,
}: BotApprovalCardProps): React.ReactElement {
  return (
    <div
      role="region"
      aria-label={`Bot approval request for ${approval.botId}`}
      data-testid="bot-approval-card"
      className="mx-auto mb-2 w-full max-w-3xl shrink-0 px-3 sm:px-4"
    >
      <div className="rounded-xl border border-warning/40 bg-surface-secondary px-3.5 py-2.5 shadow-md">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <ShieldAlert aria-hidden="true" className="size-4 shrink-0 text-warning" />
            <span className="text-xs font-semibold text-foreground">
              Approval required
            </span>
            <span
              data-testid="bot-approval-badge"
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-accent/30 bg-accent-soft px-2 py-0.5 text-[10px] font-medium text-accent-soft-foreground"
            >
              <Bot aria-hidden="true" className="size-3 shrink-0" />@{approval.botId}
            </span>
            <span className="shrink-0 rounded-full border border-warning/30 bg-warning/10 px-2 py-0.5 text-[10px] font-medium text-warning">
              {approval.channel}
            </span>
          </div>
        </div>

        <div className="mt-2 rounded-lg border border-border/70 bg-surface">
          <code className="block whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-xs leading-relaxed text-foreground">
            {approval.action}
          </code>
        </div>

        <div className="mt-2.5 flex flex-wrap items-center justify-end gap-2">
          <Button
            size="sm"
            variant="danger-soft"
            onPress={() => onResolve(approval.requestId, "deny")}
          >
            Deny
          </Button>
          <Button
            size="sm"
            variant="secondary"
            onPress={() => onResolve(approval.requestId, "always_allow")}
          >
            Always Allow
          </Button>
          <Button
            size="sm"
            variant="primary"
            onPress={() => onResolve(approval.requestId, "allow_once")}
          >
            Approve Once
          </Button>
        </div>
      </div>
    </div>
  );
}
