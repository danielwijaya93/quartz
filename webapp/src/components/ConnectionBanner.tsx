import * as React from "react";
import { Alert } from "@heroui/react";
import { RefreshCw } from "lucide-react";
import type { ConnectionStatus } from "@/lib/connection";

const DEFAULT_BANNER_DELAY_MS = 1500;

/** Non-blocking: streaming output stays readable while the socket recovers. */
export function ConnectionBanner({
  status,
  delayMs = DEFAULT_BANNER_DELAY_MS,
  onReconnect,
}: {
  status: ConnectionStatus;
  delayMs?: number;
  /** Trigger an immediate manual reconnect when disconnected. */
  onReconnect?: () => void;
}): React.ReactElement | null {
  const [visible, setVisible] = React.useState(false);

  React.useEffect(() => {
    if (status === "connected") {
      setVisible(false);
      return;
    }
    if (delayMs <= 0) {
      setVisible(true);
      return;
    }
    const timer = setTimeout(() => setVisible(true), delayMs);
    return () => clearTimeout(timer);
  }, [status, delayMs]);

  if (status === "connected" || !visible) return null;

  const reconnecting = status === "connecting";
  const handleReconnect = (): void => {
    if (onReconnect) {
      onReconnect();
      return;
    }
    if (typeof window !== "undefined") {
      window.dispatchEvent(new Event("online"));
    }
  };

  return (
    <div className="px-4 py-2 sm:px-6" role="status" aria-live="polite">
      <div className="mx-auto w-full max-w-3xl">
        <Alert status={reconnecting ? "warning" : "danger"}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>
              {reconnecting ? "Reconnecting to Quartz…" : "Disconnected from Quartz"}
            </Alert.Title>
            <Alert.Description>
              {reconnecting
                ? "Output stays readable while the connection recovers."
                : "Retrying automatically. Nothing you sent has been lost."}
            </Alert.Description>
          </Alert.Content>
          {!reconnecting ? (
            <button
              type="button"
              onClick={handleReconnect}
              aria-label="Reconnect to Quartz"
              className="ml-auto inline-flex h-7 shrink-0 cursor-pointer items-center gap-1.5 self-center rounded-full border border-danger/30 bg-danger/10 px-2.5 text-xs font-medium text-danger transition-colors hover:bg-danger/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
            >
              <RefreshCw aria-hidden="true" className="size-3 shrink-0" />
              Reconnect
            </button>
          ) : null}
        </Alert>
      </div>
    </div>
  );
}
