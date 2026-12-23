# Voice Input Design (Desktop TUI)

> **Status:** Future work / design notes (not yet scheduled for implementation).
> **Prerequisite landed:** Full multimodal input (`audio`, `video`, `file`) and `discovered_input_modalities()` in commit `05155051` (`v0.86.0`).
> **Note:** `quartz serve` (Web PWA) and the native Android companion APK were retired in `v0.92.0`; this design now targets the local/SSH Desktop TUI (`quartz.tui`) and shared `quartz.voice` engine.

## Core Principle

**Capture at the edge, transcribe in the core.**

The Desktop TUI captures audio natively on the host and delegates transcription to a single shared Voice Engine (`quartz.voice`). Configuring voice once on the host enables consistent, codebase-aware dictation without duplicating API keys or breaking when the active chat model changes.

---

## 1. Shared Voice Engine (`src/quartz/voice/`)

### Decoupled from the Active Chat Model
Even when the active chat model accepts audio (e.g. `meta/muse-ember`, `google/gemini-2.5-flash`), **voice-to-composer dictation** must remain decoupled from the chat model:
- Users want editable text in the composer before sending, with the ability to pause, edit, type `@file` references, and record additional chunks.
- Sending raw audio directly into the conversation consumes audio tokens and fails whenever the user switches to a text+image model (Claude, DeepSeek, GLM, etc.).
- Dictation-to-text is always the default; attaching a raw voice clip remains a separate optional action when the active model advertises `"audio"` via `discovered_input_modalities()`.

### Pluggable STT Backends
1. **Dedicated Cloud ASR (`POST /v1/audio/transcriptions`)**
   - OpenAI (`gpt-4o-mini-transcribe`, `gpt-4o-transcribe`, `whisper-1`), Groq (`whisper-large-v3-turbo`), Deepgram, or any OpenAI-compatible endpoint (`custom`).
   - Lowest latency, lowest cost, strongest punctuation, supports `prompt` vocabulary biasing.
2. **Multimodal Audio LLM Fallback (Zero Extra Credentials)**
   - Reuses Quartz's existing logged-in providers (e.g. OpenRouter, OpenCode Go) with an audio-capable model (`meta/muse-ember`, `google/gemini-2.5-flash`) via the existing `input_audio` path and a strict verbatim-transcription system prompt.
3. **Local Offline ASR**
   - `whisper.cpp` (`whisper-cli`), `mlx-whisper` (Apple Silicon), `faster-whisper`, or a local OpenAI-compatible Whisper HTTP server.
   - Zero API cost, offline, privacy-first.
4. **Future: Real-Time Streaming ASR (WebSocket)**
   - Deepgram / OpenAI Realtime / local streaming Whisper for live word-by-word insertion as the user speaks.

### Zero-Config Auto-Resolution Cascade
When no explicit `/voice` backend is configured in `~/.quartz/config.json`, resolve in priority order:
1. Explicit user config (`voice.backend`, `voice.provider`, `voice.model`).
2. Logged-in `openai` provider → `/v1/audio/transcriptions` (`gpt-4o-mini-transcribe`).
3. Active chat model if `discovered_input_modalities()` includes `"audio"`.
4. Logged-in provider with a known fast audio-capable model (e.g. OpenRouter → `google/gemini-2.5-flash` or `meta/muse-ember`).
5. Local ASR binary found on `PATH` (`whisper-cli`, `mlx_whisper`).
6. Otherwise prompt the user to configure `/voice`.

### Developer-Focused Polish
- **Codebase-aware vocabulary biasing:** Pass a compact hint of recent git-modified filenames, top-level directories, and active session symbols as the ASR `prompt` (or audio-LLM hint) so identifiers (`NativeDock`, `pytest`, `ruff`) transcribe accurately.
- **Dictation style mode (`verbatim` vs `clean`):**
  - `verbatim` (default): literal, fastest.
  - `clean`: strips filler words (*"um", "uh"*) and spoken self-corrections (*"rename foo—no wait, bar"* → *"rename bar"*) without altering intent.
- **Retry cache (never lose a recording):** If transcription fails due to a network blip, Tailscale hiccup, or rate limit, keep the last recorded audio clip cached so the user can retry with one key/tap instead of re-speaking.

---

## 2. Desktop Terminal UX (`src/quartz/tui/`)

### Trigger & Key-Release Reality
Standard VT100/ANSI terminals do not emit key-release events—only press and OS key-repeat.
- **Hybrid hotkey (target UX):**
  - When the terminal supports Kitty Keyboard Protocol `report-event-types` (Kitty, Ghostty, WezTerm, Alacritty, foot, iTerm2 — extending `src/quartz/tui/native_keys.py`): **hold (>300ms)** = push-to-talk (release to stop); **quick tap (<300ms)** = toggle mode (tap again to stop).
  - On standard terminals, tmux, or SSH without key-release: seamlessly fall back to **toggle mode** (press to start, press again to stop).
- **Multi-chunk composition with pauses:**
  - Each finished recording inserts text at the current cursor in `TextBuffer` with smart leading/trailing spacing.
  - Users can dictate, pause to think or edit manually / add `@file`, and trigger again to keep appending.
- **Non-blocking dock UI:**
  - Show `● REC 0:04` (plus optional level meter) → `⋯ transcribing...` in the dock without freezing input.
  - `Esc` cancels recording or in-flight transcription without disturbing existing composer text.

### Audio Capture (Lean Dependencies)
- **Default (zero new Python deps):** Subprocess capture auto-probing `pw-record` (PipeWire) → `parecord` / `arecord` (PulseAudio/ALSA) → `rec` (SoX) → `ffmpeg` (Linux/macOS/Windows), recording 16kHz mono WAV/Opus (~32 KB/s WAV, ~6 KB/s Opus).
- **Optional extra (`quartz-agent[voice]` with `sounddevice`):** Enables live RMS amplitude meters in the dock and optional silence detection (VAD auto-stop).

---

## 3. Phased Rollout Plan

1. **Phase 1 — Core Engine (`src/quartz/voice/`)**
   - OpenAI-compatible `/v1/audio/transcriptions`, audio-LLM fallback, auto-resolution cascade, codebase vocabulary hints, and retry cache.
2. **Phase 2 — Desktop Terminal UX (`src/quartz/tui/`)**
   - Zero-dep CLI audio capture (`pw-record` / `arecord` / `rec` / `ffmpeg`), `/voice` config command, and `NativeDock` hotkey + status indicator.
3. **Phase 3 — Optional Local Offline ASR**
   - `whisper.cpp` / `mlx-whisper` / `faster-whisper` backends and optional `sounddevice` VAD/level meter.
