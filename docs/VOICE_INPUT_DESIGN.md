# Voice Input Design (Desktop TUI, Web & Android)

> **Status:** Future work / design notes (not yet scheduled for implementation).
> **Prerequisite landed:** Full multimodal input (`audio`, `video`, `file`) and `discovered_input_modalities()` in commit `05155051` (`v0.86.0`).

## Core Principle

**Capture at the edge, transcribe in the core.**

Every client (Desktop TUI, Web UI, Android) captures audio natively on its device and delegates transcription to a single shared Voice Engine (`quartz.voice`) running on the Quartz host. Configuring voice once on the host automatically enables consistent, codebase-aware dictation across Desktop, Web, and Android—without duplicating API keys or breaking when the active chat model changes.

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

## 3. Server API & Web UI (`src/quartz/server/`)

- Add `POST /api/voice/transcribe` to `src/quartz/server/app.py`, reusing the existing auth & Tailscale transport.
- Accepts multipart audio (`opus`/`webm`/`m4a`/`wav`) + optional `session_id` / `cwd` (for codebase vocabulary hints), invokes `quartz.voice`, and returns `{ "text": "..." }`.
- Web UI (`src/quartz/server/static/terminal.js`) adds a Mic button using browser `MediaRecorder` (`audio/webm;codecs=opus`) → `POST /api/voice/transcribe` → injects transcript into the active PTY via bracketed paste (`\x1b[200~...\x1b[201~`).

---

## 4. Quartz Android UX (`android/app/src/main/java/dev/quartz/mobile/`)

- **Dedicated Mic button on `TerminalAccessoryBar.kt`** (always one thumb away, no keyboard switching):
  - **Hold to talk** → haptic tick + live waveform/timer pill → release to transcribe & paste into the composer.
  - **Slide up to lock** for longer hands-free prompts (walking, Bluetooth earbuds) → tap Stop when done.
  - **Slide left to cancel** → discards cleanly with haptic feedback.
  - **Tap again to append** → pause, scroll terminal output to inspect a line number or stack trace, then keep dictating.
- **Transport & resilience:**
  - Records native 16kHz Opus/M4A (~4–8 KB/s; ~150–250 KB for a 30s prompt).
  - Uploads to `POST /api/voice/transcribe` (reusing the auth/Tailscale client in `QuartzApiClient.kt` / `ShareUploadHelper.kt`) and pastes into the terminal via bracketed paste.
  - Local retry cache if Tailscale/network drops mid-upload.
- **Optional Android fallback setting:** Switch between **Quartz Server STT** (default: codebase-aware, synced config) and **Android on-device `SpeechRecognizer`** (instant, zero bandwidth).

---

## 5. Phased Rollout Plan

1. **Phase 1 — Core Engine + Desktop TUI**
   - `src/quartz/voice/` (OpenAI-compatible `/audio/transcriptions`, audio-LLM fallback, auto-resolution cascade, codebase hints, retry cache).
   - Zero-dep CLI audio capture (`pw-record` / `arecord` / `rec` / `ffmpeg`).
   - `/voice` config command & `NativeDock` hotkey + status indicator.
2. **Phase 2 — Server Endpoint + Web UI**
   - `POST /api/voice/transcribe` in `src/quartz/server/app.py`.
   - Mic button + `MediaRecorder` in `src/quartz/server/static/terminal.js`.
3. **Phase 3 — Android Native Voice UX**
   - Hold-to-talk / slide-to-lock / slide-to-cancel mic button in `TerminalAccessoryBar.kt`, Opus recording, haptics, retry cache, and optional on-device `SpeechRecognizer` toggle.
