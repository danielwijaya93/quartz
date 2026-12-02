import * as React from "react";
import { createRoot } from "react-dom/client";
import "../index.css";
import { AuthGate } from "@/components/AuthGate";
import { BotMessengerApp } from "./BotMessengerApp";
import { getAuthStatus } from "./api";

function Boot(): React.ReactElement {
  const [ready, setReady] = React.useState<boolean | null>(null);

  const check = React.useCallback(() => {
    void getAuthStatus()
      .then((s) => setReady(!s.required || s.authenticated))
      .catch(() => setReady(false));
  }, []);

  React.useEffect(() => {
    check();
  }, [check]);

  if (ready === null) {
    return <div className="flex min-h-dvh items-center justify-center text-xs text-muted-foreground">Loading...</div>;
  }
  if (!ready) {
    return <AuthGate onAuthenticated={() => setReady(true)} />;
  }
  return <BotMessengerApp />;
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Boot />
  </React.StrictMode>,
);
