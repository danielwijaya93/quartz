import * as React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ErrorBoundary } from "./ErrorBoundary";

function Boom({ shouldThrow }: { shouldThrow: boolean }): React.ReactElement {
  if (shouldThrow) throw new Error("kaboom");
  return <p>Healthy content</p>;
}

describe("ErrorBoundary", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders fallback alert on crash and recovers when Try again is clicked", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const user = userEvent.setup();
    let shouldThrow = true;

    function DynamicBoom(): React.ReactElement {
      if (shouldThrow) throw new Error("kaboom");
      return <p>Healthy content</p>;
    }

    function Wrapper(): React.ReactElement {
      return (
        <ErrorBoundary label="Workspace">
          <DynamicBoom />
        </ErrorBoundary>
      );
    }

    render(<Wrapper />);
    expect(screen.getByRole("alert")).toHaveTextContent("Workspace ran into an unexpected error.");
    expect(screen.getByText("kaboom")).toBeInTheDocument();

    shouldThrow = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByText("Healthy content")).toBeInTheDocument();
  });

  it("auto-resets when resetKey changes", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { rerender } = render(
      <ErrorBoundary resetKey="s1" fallback={<p>Fallback UI</p>}>
        <Boom shouldThrow={true} />
      </ErrorBoundary>,
    );
    expect(screen.getByText("Fallback UI")).toBeInTheDocument();

    rerender(
      <ErrorBoundary resetKey="s2" fallback={<p>Fallback UI</p>}>
        <Boom shouldThrow={false} />
      </ErrorBoundary>,
    );
    expect(screen.getByText("Healthy content")).toBeInTheDocument();
  });
});
