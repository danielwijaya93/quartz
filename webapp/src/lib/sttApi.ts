import { authFetch } from "./authToken";
import { apiUrl } from "./serverUrl";

export interface SttModelItem {
  id: string;
  name: string;
  description?: string;
}

export interface SttModelsResponse {
  models: SttModelItem[];
  defaultModel: string;
  selectedModel: string;
  configured: boolean;
}

export interface SttTranscribeResponse {
  ok: boolean;
  text?: string;
  model?: string;
  error?: string;
}

export function blobToBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onloadend = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(new Error("Could not read recorded audio."));
    reader.readAsDataURL(blob);
  });
}

export async function fetchSttModels(refresh = false): Promise<SttModelsResponse> {
  const suffix = refresh ? "?refresh=true" : "";
  const resp = await authFetch(apiUrl(`/api/stt/models${suffix}`));
  if (!resp.ok) {
    throw new Error(`Could not load Speech-to-Text models (HTTP ${resp.status}).`);
  }
  return (await resp.json()) as SttModelsResponse;
}

export async function transcribeAudioBase64(
  audioBase64: string,
  mimeType: string,
  options?: { model?: string; language?: string },
): Promise<{ text: string; model: string }> {
  if (!audioBase64) {
    throw new Error("Audio recording is empty.");
  }
  const resp = await authFetch(apiUrl("/api/stt/transcribe"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      audioBase64,
      mimeType: mimeType || "audio/webm",
      ...(options?.model ? { model: options.model } : {}),
      ...(options?.language ? { language: options.language } : {}),
    }),
  });
  let body: SttTranscribeResponse | null = null;
  try {
    body = (await resp.json()) as SttTranscribeResponse;
  } catch {
    body = null;
  }
  if (!resp.ok || !body?.ok) {
    throw new Error(body?.error || `Transcription failed (HTTP ${resp.status}).`);
  }
  return {
    text: (body.text ?? "").trim(),
    model: body.model ?? "",
  };
}

export async function transcribeAudioBlob(
  blob: Blob,
  options?: { model?: string; language?: string },
): Promise<{ text: string; model: string }> {
  if (blob.size === 0) {
    throw new Error("Audio recording is empty.");
  }
  const audioBase64 = await blobToBase64(blob);
  return transcribeAudioBase64(audioBase64, blob.type || "audio/webm", options);
}
