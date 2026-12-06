import * as React from "react";
import { Button, Input } from "@heroui/react";
import { Mic, RefreshCw } from "lucide-react";
import { fetchSttModels, type SttModelItem } from "../lib/sttApi";
import { QuartzSelect, type QuartzSelectOption } from "./QuartzSelect";

export function SttSettingsCard({
  selectedModel,
  defaultModel = "microsoft/mai-transcribe-2.5",
  saving = false,
  onSelectModel,
}: {
  selectedModel: string;
  defaultModel?: string;
  saving?: boolean;
  onSelectModel: (modelId: string) => void;
}): React.ReactElement {
  const [models, setModels] = React.useState<SttModelItem[]>([]);
  const [configured, setConfigured] = React.useState<boolean | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [filter, setFilter] = React.useState("");

  const load = React.useCallback(async (refresh = false) => {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchSttModels(refresh);
      setModels(Array.isArray(data?.models) ? data.models : []);
      setConfigured(typeof data?.configured === "boolean" ? data.configured : null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load OpenRouter STT models.");
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    void load(false);
  }, [load]);

  const currentModel = selectedModel || defaultModel;

  const options = React.useMemo<QuartzSelectOption[]>(() => {
    const q = filter.trim().toLowerCase();
    const filtered = q
      ? models.filter(
          (m) => m.id.toLowerCase().includes(q) || m.name.toLowerCase().includes(q),
        )
      : models;
    const list: QuartzSelectOption[] = filtered.map((m) => ({
      value: m.id,
      label: m.name && m.name !== m.id ? `${m.name} (${m.id})` : m.id,
    }));
    // Always keep the currently selected model selectable even if filtered out or offline.
    if (currentModel && !list.some((o) => o.value === currentModel)) {
      list.unshift({ value: currentModel, label: currentModel });
    }
    return list;
  }, [models, filter, currentModel]);

  return (
    <section
      aria-label="Speech-to-Text"
      className="rounded-xl border border-border bg-surface/50 px-4 py-3"
    >
      <div className="mb-3 flex items-center justify-between gap-2 border-b border-separator pb-2">
        <div className="flex items-center gap-1.5">
          <Mic aria-hidden="true" className="size-3.5 text-muted" />
          <h2 className="text-xs font-semibold uppercase tracking-wide text-muted">
            Speech-to-Text (OpenRouter)
          </h2>
        </div>
        {configured !== null ? (
          <span
            className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
              configured
                ? "bg-success-soft text-success"
                : "bg-warning-soft text-warning"
            }`}
          >
            {configured ? "OpenRouter ready" : "OpenRouter key required"}
          </span>
        ) : null}
      </div>

      <div className="space-y-3">
        <div>
          <p className="text-sm font-medium text-foreground">Transcription model</p>
          <p className="mt-0.5 text-xs text-muted">
            Used when you record voice input in the chat composer. Powered by your OpenRouter API key.
          </p>
        </div>

        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <Input
            aria-label="Filter Speech-to-Text models"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder={`Filter ${models.length > 0 ? `${models.length} ` : ""}OpenRouter STT models…`}
            className="w-full rounded-lg text-xs sm:w-56"
          />
          <div className="flex min-w-0 flex-1 items-center gap-1.5">
            <QuartzSelect
              aria-label="Speech-to-Text model"
              value={currentModel}
              options={options}
              disabled={saving || (loading && options.length === 0)}
              onChange={(val) => {
                if (val && val !== currentModel) {
                  onSelectModel(val);
                }
              }}
              className="flex-1"
            />
            <Button
              size="sm"
              variant="outline"
              isIconOnly
              isDisabled={loading}
              onPress={() => void load(true)}
              aria-label="Refresh OpenRouter Speech-to-Text models"
              className="size-9 shrink-0 rounded-lg"
            >
              <RefreshCw
                aria-hidden="true"
                className={`size-3.5 ${loading ? "animate-spin" : ""}`}
              />
            </Button>
          </div>
        </div>

        {error ? <p className="text-xs text-danger">{error}</p> : null}
        {configured === false ? (
          <p className="text-xs text-muted">
            Add your OpenRouter API key in Auth settings (or run <code>/login openrouter</code>) to enable voice transcription.
          </p>
        ) : null}
      </div>
    </section>
  );
}
