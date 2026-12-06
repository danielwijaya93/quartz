import { afterEach, describe, expect, it, vi } from "vitest";
import {
  IMAGE_COMPRESS_THRESHOLD_BYTES,
  MAX_FRAME_BYTES,
  MAX_IMAGE_DIMENSION,
  readAsAttachment,
} from "./composerHelpers";

function mockCanvasAndBitmap(opts: {
  width: number;
  height: number;
  toDataURL: (type?: string, quality?: number) => string;
}) {
  const close = vi.fn();
  const drawImage = vi.fn();
  const canvas = {
    width: 0,
    height: 0,
    getContext: vi.fn(() => ({ drawImage })),
    toDataURL: vi.fn(opts.toDataURL),
  };
  const createBitmap = vi.fn(async () => ({
    width: opts.width,
    height: opts.height,
    close,
  }));
  vi.stubGlobal("createImageBitmap", createBitmap);
  const origCreateElement = document.createElement.bind(document);
  const createElSpy = vi.spyOn(document, "createElement").mockImplementation(((tag: string) => {
    if (tag === "canvas") return canvas as unknown as HTMLCanvasElement;
    return origCreateElement(tag);
  }) as typeof document.createElement);
  return { canvas, close, drawImage, createBitmap, createElSpy };
}

describe("composerHelpers image attachment compression", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("raises MAX_FRAME_BYTES to 16 MiB", () => {
    expect(MAX_FRAME_BYTES).toBe(16 * 1024 * 1024);
  });

  it("downscales and compresses large PNG screenshots to WebP", async () => {
    const { canvas, close, drawImage } = mockCanvasAndBitmap({
      width: 4096,
      height: 2048,
      toDataURL: (type) => (type === "image/webp" ? "data:image/webp;base64,U01BTEw=" : ""),
    });
    const big = new File([new Uint8Array(IMAGE_COMPRESS_THRESHOLD_BYTES + 1024)], "screen.png", {
      type: "image/png",
    });

    const result = await readAsAttachment(big);
    expect(result).toEqual({ mimeType: "image/webp", data: "U01BTEw=" });
    expect(canvas.width).toBe(MAX_IMAGE_DIMENSION);
    expect(canvas.height).toBe(1024);
    expect(drawImage).toHaveBeenCalledWith(expect.anything(), 0, 0, MAX_IMAGE_DIMENSION, 1024);
    expect(close).toHaveBeenCalledOnce();
  });

  it("falls back to JPEG when browser canvas does not support WebP encoding", async () => {
    mockCanvasAndBitmap({
      width: 1920,
      height: 1080,
      toDataURL: (type) =>
        type === "image/webp"
          ? "data:image/png;base64,AAAA"
          : "data:image/jpeg;base64,SlBFRw==",
    });
    const big = new File([new Uint8Array(IMAGE_COMPRESS_THRESHOLD_BYTES + 1024)], "photo.png", {
      type: "image/png",
    });

    const result = await readAsAttachment(big);
    expect(result).toEqual({ mimeType: "image/jpeg", data: "SlBFRw==" });
  });

  it("skips compression for small images and animated/vector types", async () => {
    const { createBitmap } = mockCanvasAndBitmap({
      width: 100,
      height: 100,
      toDataURL: () => "data:image/webp;base64,QQ==",
    });

    const small = new File([new Uint8Array(128)], "tiny.png", { type: "image/png" });
    const smallResult = await readAsAttachment(small);
    expect(smallResult.mimeType).toBe("image/png");

    const gif = new File([new Uint8Array(IMAGE_COMPRESS_THRESHOLD_BYTES + 1024)], "anim.gif", {
      type: "image/gif",
    });
    const gifResult = await readAsAttachment(gif);
    expect(gifResult.mimeType).toBe("image/gif");

    expect(createBitmap).not.toHaveBeenCalled();
  });

  it("keeps original file bytes when compressed output is not smaller", async () => {
    const size = IMAGE_COMPRESS_THRESHOLD_BYTES + 100;
    const hugeB64 = "A".repeat(Math.ceil(size / 3) * 4 + 16);
    mockCanvasAndBitmap({
      width: 1000,
      height: 1000,
      toDataURL: () => `data:image/webp;base64,${hugeB64}`,
    });
    const file = new File([new Uint8Array(size)], "already-compact.jpg", { type: "image/jpeg" });

    const result = await readAsAttachment(file);
    expect(result.mimeType).toBe("image/jpeg");
    expect(result.data.length).toBeLessThan(hugeB64.length);
  });

  it("falls back to raw FileReader when createImageBitmap throws", async () => {
    vi.stubGlobal(
      "createImageBitmap",
      vi.fn(async () => {
        throw new Error("decode failed");
      }),
    );
    const file = new File([new Uint8Array(IMAGE_COMPRESS_THRESHOLD_BYTES + 100)], "bad.png", {
      type: "image/png",
    });

    const result = await readAsAttachment(file);
    expect(result.mimeType).toBe("image/png");
    expect(result.data.length).toBeGreaterThan(0);
  });
});
