import * as React from "react";

export interface ErrorBoundaryProps {
  children: React.ReactNode;
  /** Custom fallback node or render function receiving the caught error and a reset callback. */
  fallback?: React.ReactNode | ((error: Error, reset: () => void) => React.ReactNode);
  /** Changing this value clears a latched error (e.g. switching sessions or finishing a stream). */
  resetKey?: unknown;
  /** Short section label shown in the default recovery card. */
  label?: string;
  /** Include a full-page reload button (useful for the root boundary). */
  showReload?: boolean;
}

interface ErrorBoundaryState {
  error: Error | null;
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  override state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  override componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (this.state.error !== null && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  private readonly reset = (): void => {
    this.setState({ error: null });
  };

  override render(): React.ReactNode {
    const { error } = this.state;
    if (error === null) return this.props.children;

    const { fallback, label = "This view", showReload = false } = this.props;
    if (typeof fallback === "function") {
      return fallback(error, this.reset);
    }
    if (fallback !== undefined) {
      return fallback;
    }

    return (
      <div
        role="alert"
        className="m-4 flex flex-col items-start gap-2.5 rounded-xl border border-danger/40 bg-danger-soft/40 p-4 text-sm text-foreground"
      >
        <p className="font-semibold">{label} ran into an unexpected error.</p>
        <p className="break-words font-mono text-xs text-muted">{error.message || "Render failed"}</p>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={this.reset}
            className="cursor-pointer rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-medium text-foreground transition-colors hover:bg-surface-secondary focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
          >
            Try again
          </button>
          {showReload ? (
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="cursor-pointer rounded-lg bg-foreground px-3 py-1.5 text-xs font-medium text-background transition-opacity hover:opacity-90 focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
            >
              Reload page
            </button>
          ) : null}
        </div>
      </div>
    );
  }
}
