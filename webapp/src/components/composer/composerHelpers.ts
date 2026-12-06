import type { ImageAttachment } from "@/protocol";

export const MAX_TEXTAREA_PX = 200;
export const MAX_FRAME_BYTES = 16 * 1024 * 1024;
export const IMAGE_COMPRESS_THRESHOLD_BYTES = 512 * 1024;
export const MAX_IMAGE_DIMENSION = 2048;
const IMAGE_COMPRESS_QUALITY = 0.85;
const SKIP_COMPRESS_TYPES = new Set(["image/gif", "image/svg+xml"]);

export interface AttachedFile {
  name: string;
  content: string;
}

const EFFORT_LABELS: Record<string, string> = {
  none: "Off",
  minimal: "Min",
  low: "Low",
  medium: "Med",
  high: "High",
  max: "Max",
};

export function formatEffortLabel(effort: string): string {
  const key = effort.trim().toLowerCase();
  if (!key) return "";
  return EFFORT_LABELS[key] ?? `${key.charAt(0).toUpperCase()}${key.slice(1)}`;
}

export function formatTokenWindow(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1_000) return `${Math.round(tokens / 1_000)}k`;
  return String(tokens);
}

export function formatCostUsd(costUsd: number): string {
  if (costUsd <= 0) return "$0.00";
  if (costUsd < 0.01) return `$${costUsd.toFixed(4)}`;
  if (costUsd < 1) return `$${costUsd.toFixed(3)}`;
  return `$${costUsd.toFixed(2)}`;
}

async function compressImageIfNeeded(file: File): Promise<ImageAttachment | null> {
  if (
    file.size <= IMAGE_COMPRESS_THRESHOLD_BYTES ||
    SKIP_COMPRESS_TYPES.has(file.type) ||
    typeof createImageBitmap !== "function" ||
    typeof document === "undefined"
  ) {
    return null;
  }
  let bitmap: ImageBitmap | null = null;
  try {
    bitmap = await createImageBitmap(file);
    const scale = Math.min(1, MAX_IMAGE_DIMENSION / Math.max(bitmap.width, bitmap.height));
    const width = Math.max(1, Math.round(bitmap.width * scale));
    const height = Math.max(1, Math.round(bitmap.height * scale));
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.drawImage(bitmap, 0, 0, width, height);

    // Prefer WebP (smaller and preserves transparency); fall back to JPEG when unsupported.
    let mimeType = "image/webp";
    let dataUrl = canvas.toDataURL(mimeType, IMAGE_COMPRESS_QUALITY);
    if (!dataUrl.startsWith("data:image/webp;base64,")) {
      mimeType = "image/jpeg";
      dataUrl = canvas.toDataURL(mimeType, IMAGE_COMPRESS_QUALITY);
      if (!dataUrl.startsWith("data:image/jpeg;base64,")) return null;
    }

    const comma = dataUrl.indexOf(",");
    const data = comma === -1 ? dataUrl : dataUrl.slice(comma + 1);
    const rawB64Bytes = Math.ceil(file.size / 3) * 4;
    if (data.length >= rawB64Bytes) return null;
    return { mimeType, data };
  } catch {
    return null;
  } finally {
    bitmap?.close();
  }
}

/** Read an image File as base64 without the `data:` prefix, compressing large raster images. */
export async function readAsAttachment(file: File): Promise<ImageAttachment> {
  const compressed = await compressImageIfNeeded(file);
  if (compressed !== null) return compressed;
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error("read failed"));
    reader.readAsDataURL(file);
  });
  const comma = dataUrl.indexOf(",");
  return {
    mimeType: file.type || "image/png",
    data: comma === -1 ? dataUrl : dataUrl.slice(comma + 1),
  };
}

export function isCoarsePointer(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(pointer: coarse)").matches
  );
}

/** Read a non-image File as UTF-8 text. */
export async function readAsTextFile(file: File): Promise<AttachedFile> {
  const content = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("read failed"));
    reader.readAsText(file);
  });
  return { name: file.name, content };
}
