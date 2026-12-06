import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { SttSettingsCard } from "./SttSettingsCard";
import * as sttApi from "../lib/sttApi";

describe("SttSettingsCard", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("loads OpenRouter STT models and displays configured status", async () => {
    vi.spyOn(sttApi, "fetchSttModels").mockResolvedValue({
      models: [
        { id: "microsoft/mai-transcribe-2.5", name: "Microsoft AI: MAI-Transcribe 2.5" },
        { id: "deepgram/nova-3", name: "Deepgram: Nova-3" },
      ],
      defaultModel: "microsoft/mai-transcribe-2.5",
      selectedModel: "microsoft/mai-transcribe-2.5",
      configured: true,
    });

    const onSelect = vi.fn();
    render(
      <SttSettingsCard
        selectedModel="microsoft/mai-transcribe-2.5"
        onSelectModel={onSelect}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("OpenRouter ready")).toBeInTheDocument();
    });
    expect(screen.getByLabelText("Filter Speech-to-Text models")).toBeInTheDocument();
    expect(screen.getByLabelText("Speech-to-Text model")).toBeInTheDocument();
  });

  it("shows OpenRouter key warning when unconfigured", async () => {
    vi.spyOn(sttApi, "fetchSttModels").mockResolvedValue({
      models: [{ id: "microsoft/mai-transcribe-2.5", name: "Microsoft AI: MAI-Transcribe 2.5" }],
      defaultModel: "microsoft/mai-transcribe-2.5",
      selectedModel: "microsoft/mai-transcribe-2.5",
      configured: false,
    });

    render(
      <SttSettingsCard
        selectedModel="microsoft/mai-transcribe-2.5"
        onSelectModel={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("OpenRouter key required")).toBeInTheDocument();
    });
  });
});
