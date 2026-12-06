import * as React from "react";
import { NativePlugin } from "./nativeBridge";
import { isNativeCapacitor } from "./serverUrl";
import { transcribeAudioBase64, transcribeAudioBlob } from "./sttApi";

export type VoiceRecorderStatus = "idle" | "recording" | "transcribing";

export interface VoiceRecorderController {
  status: VoiceRecorderStatus;
  elapsedSec: number;
  supported: boolean;
  startRecording: () => Promise<void>;
  stopRecording: () => void;
  cancelRecording: () => void;
}

const PREFERRED_MIME_TYPES = [
  "audio/webm;codecs=opus",
  "audio/webm",
  "audio/ogg;codecs=opus",
  "audio/mp4",
] as const;

function pickMimeType(): string {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }
  for (const candidate of PREFERRED_MIME_TYPES) {
    if (MediaRecorder.isTypeSupported(candidate)) {
      return candidate;
    }
  }
  return "";
}

function isWebVoiceSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof MediaRecorder !== "undefined" &&
    typeof navigator !== "undefined" &&
    typeof navigator.mediaDevices?.getUserMedia === "function"
  );
}

function describeMicError(err: unknown): string {
  if (err instanceof DOMException) {
    if (err.name === "NotAllowedError" || err.name === "PermissionDeniedError") {
      return "Microphone permission denied. Allow microphone access in your browser or app settings.";
    }
    if (err.name === "NotFoundError" || err.name === "DevicesNotFoundError") {
      return "No microphone was found on this device.";
    }
    if (err.name === "NotReadableError") {
      return "Microphone is busy or unavailable.";
    }
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  if (typeof err === "object" && err !== null && "message" in err) {
    const msg = (err as { message?: unknown }).message;
    if (typeof msg === "string" && msg.trim()) return msg;
  }
  return "Could not access the microphone.";
}

export function formatElapsedTime(seconds: number): string {
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function useVoiceRecorder({
  onTranscript,
  onError,
}: {
  onTranscript: (text: string) => void;
  onError: (message: string) => void;
}): VoiceRecorderController {
  const [status, setStatus] = React.useState<VoiceRecorderStatus>("idle");
  const [elapsedSec, setElapsedSec] = React.useState(0);

  const native = React.useMemo(() => isNativeCapacitor(), []);
  const supported = React.useMemo(() => native || isWebVoiceSupported(), [native]);
  const recorderRef = React.useRef<MediaRecorder | null>(null);
  const streamRef = React.useRef<MediaStream | null>(null);
  const chunksRef = React.useRef<Blob[]>([]);
  const cancelledRef = React.useRef(false);
  const nativeRecordingRef = React.useRef(false);
  const mountedRef = React.useRef(true);
  const onTranscriptRef = React.useRef(onTranscript);
  const onErrorRef = React.useRef(onError);
  onTranscriptRef.current = onTranscript;
  onErrorRef.current = onError;

  const stopTracks = React.useCallback(() => {
    const stream = streamRef.current;
    if (stream) {
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore track stop errors on teardown.
        }
      }
      streamRef.current = null;
    }
  }, []);

  React.useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      cancelledRef.current = true;
      if (nativeRecordingRef.current) {
        nativeRecordingRef.current = false;
        void NativePlugin.cancelAudioRecording().catch(() => undefined);
      }
      const rec = recorderRef.current;
      if (rec && rec.state !== "inactive") {
        try {
          rec.stop();
        } catch {
          // Ignore stop errors on unmount.
        }
      }
      recorderRef.current = null;
      stopTracks();
    };
  }, [stopTracks]);

  React.useEffect(() => {
    if (status !== "recording") {
      setElapsedSec(0);
      return;
    }
    const startedAt = Date.now();
    const id = window.setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - startedAt) / 1000));
    }, 250);
    return () => window.clearInterval(id);
  }, [status]);

  const startRecording = React.useCallback(async () => {
    if (status !== "idle") return;
    if (!supported) {
      onErrorRef.current(
        "Voice recording is unavailable here (requires HTTPS or localhost with microphone support).",
      );
      return;
    }

    if (native) {
      try {
        await NativePlugin.startAudioRecording();
        if (!mountedRef.current) {
          void NativePlugin.cancelAudioRecording().catch(() => undefined);
          return;
        }
        nativeRecordingRef.current = true;
        setStatus("recording");
      } catch (err) {
        nativeRecordingRef.current = false;
        if (mountedRef.current) {
          setStatus("idle");
          onErrorRef.current(describeMicError(err));
        }
      }
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!mountedRef.current) {
        for (const track of stream.getTracks()) track.stop();
        return;
      }
      streamRef.current = stream;
      chunksRef.current = [];
      cancelledRef.current = false;

      const mimeType = pickMimeType();
      const recorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream);
      recorderRef.current = recorder;

      recorder.ondataavailable = (event: BlobEvent) => {
        if (event.data && event.data.size > 0) {
          chunksRef.current.push(event.data);
        }
      };

      recorder.onerror = () => {
        stopTracks();
        recorderRef.current = null;
        if (mountedRef.current) {
          setStatus("idle");
          onErrorRef.current("Audio recording failed.");
        }
      };

      recorder.onstop = () => {
        const wasCancelled = cancelledRef.current;
        const chunks = chunksRef.current;
        const resolvedType = recorder.mimeType || mimeType || "audio/webm";
        chunksRef.current = [];
        recorderRef.current = null;
        stopTracks();

        if (wasCancelled || !mountedRef.current) {
          if (mountedRef.current) setStatus("idle");
          return;
        }

        const blob = new Blob(chunks, { type: resolvedType });
        if (blob.size === 0) {
          setStatus("idle");
          onErrorRef.current("No audio was captured. Try speaking a bit longer.");
          return;
        }

        setStatus("transcribing");
        void transcribeAudioBlob(blob)
          .then(({ text }) => {
            if (!mountedRef.current) return;
            setStatus("idle");
            if (!text) {
              onErrorRef.current("No speech was detected in the recording.");
              return;
            }
            onTranscriptRef.current(text);
          })
          .catch((err: unknown) => {
            if (!mountedRef.current) return;
            setStatus("idle");
            onErrorRef.current(
              err instanceof Error && err.message ? err.message : "Transcription failed.",
            );
          });
      };

      recorder.start();
      setStatus("recording");
    } catch (err) {
      stopTracks();
      recorderRef.current = null;
      if (mountedRef.current) {
        setStatus("idle");
        onErrorRef.current(describeMicError(err));
      }
    }
  }, [native, status, supported, stopTracks]);

  const stopRecording = React.useCallback(() => {
    if (native) {
      if (!nativeRecordingRef.current) return;
      nativeRecordingRef.current = false;
      setStatus("transcribing");
      void NativePlugin.stopAudioRecording()
        .then(({ audioBase64, mimeType }) => transcribeAudioBase64(audioBase64, mimeType))
        .then(({ text }) => {
          if (!mountedRef.current) return;
          setStatus("idle");
          if (!text) {
            onErrorRef.current("No speech was detected in the recording.");
            return;
          }
          onTranscriptRef.current(text);
        })
        .catch((err: unknown) => {
          if (!mountedRef.current) return;
          setStatus("idle");
          onErrorRef.current(describeMicError(err));
        });
      return;
    }

    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      cancelledRef.current = false;
      rec.stop();
    }
  }, [native]);

  const cancelRecording = React.useCallback(() => {
    if (native) {
      nativeRecordingRef.current = false;
      setStatus("idle");
      void NativePlugin.cancelAudioRecording().catch(() => undefined);
      return;
    }

    cancelledRef.current = true;
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") {
      rec.stop();
    } else {
      stopTracks();
      setStatus("idle");
    }
  }, [native, stopTracks]);

  return {
    status,
    elapsedSec,
    supported,
    startRecording,
    stopRecording,
    cancelRecording,
  };
}
