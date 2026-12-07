import * as React from "react";
import { Button } from "@heroui/react";
import { FolderOpen } from "lucide-react";

/**
 * The whole-sidebar empty state.
 */
export function EmptySidebar({
  onOpenFolder,
}: {
  onOpenFolder: () => void;
}): React.ReactElement {
  return (
    <div className="rounded-xl border border-dashed border-border p-3 text-center">
      <p className="text-sm font-medium text-foreground">No sessions yet</p>
      <p className="mt-1 text-xs text-muted">
        Open a folder to start a session.
      </p>
      <div className="mt-3 flex flex-col gap-1.5">
        <Button size="sm" variant="outline" onPress={onOpenFolder}>
          <FolderOpen aria-hidden="true" className="size-3.5" />
          Open a folder
        </Button>
      </div>
    </div>
  );
}
