---
name: fifi-dev
description: >-
  Single source of truth for building, testing, and maintaining Fifi.
  Activate at the start of any coding or planning session.
---

# Fifi Development Skill

## Branches

| Branch | Contents |
|---|---|
| `main` | **Gemini Live only.** Requires a free Google AI Studio key. No local models. |
| `local-and-cloud` | Full build: Gemini Live **+** Whisper STT + Ollama LLM + Kokoro TTS + Silero VAD. |

Default for new users is `main`. Point anyone who wants offline/local to `local-and-cloud`.

## New contributor setup (3 steps)

1. Copy `.env.example` â†’ `.env` and set `GEMINI_API_KEY=<your key>`.
   Get a free key at https://aistudio.google.com/app/apikey
2. `uv sync --extra dev`
3. `uv run fifi run`

That's it. No model downloads. No GPU needed.

## Agent session onboarding

Read these reference docs before designing or editing:

- [Requirements](./references/REQUIREMENTS.md)
- [Decisions & Benchmarks](./references/DECISIONS.md)
- [Status & Roadmap](./references/STATUS_AND_ROADMAP.md)

Check the self-improvement queue when resuming to fix bugs:
`.\.venv\Scripts\python.exe -m fifi feedback`

Run verification before and after every change:
`.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py`

## What is NOT in main (local-and-cloud branch only)

- `providers/llm_openai.py` â€” Ollama / OpenAI-compatible LLM adapter
- `providers/stt_whisper.py` â€” faster-whisper STT
- `providers/tts_kokoro.py`, `tts.py` â€” Kokoro / Piper / SAPI TTS
- `providers/wake_phrase.py` â€” SileroVAD wake-phrase gate
- `audio/pipeline.py` â€” VoicePipeline (local STT/VAD loop)
- `core/responder.py` â€” FifiResponder (local LLM turn handler)
- `tools/browser.py` â€” legacy Playwright BrowserController

## Architecture (main â€” Gemini Live only)

```
audio/capture.py         MicStream + wake chime
audio/noise.py           High-pass rumble filter
audio/speaker.py         CAM++ speaker verification (CPU)
  â””â”€â–º live/gemini_live.py         GeminiLiveAgent WebSocket
        providers/tts_common.py   CallbackAudioPlayer (48 kHz WASAPI)
        tools/astra_harness.py    12 desktop/browser tools
          tools/cua_bridge.py       CUA-driver UIA
          tools/desktop_harness.py  Win32 / uiautomation
          tools/mcp_bridge.py       @playwright/mcp + windows-mcp
          tools/screen.py           Screen awareness
          tools/apps.py             App open/close
          tools/web_research.py     Background search
ui/overlay.py            Apple-style always-on-top HUD (PySide6)
vision/gestures.py       CPU 2-hand MediaPipe gestures (off by default)
```

## Hard rules

- All models and caches go under `%LOCALAPPDATA%\fifi\`. Never hardcode user paths.
- No secrets in source. `GEMINI_API_KEY` lives in `.env` only.
- Gemini Live uses 0% GPU. Keep it that way.
- Never run or display the overlay from an agent subshell (`WinSta0\exebox-*`).
  Tell the user to run `launch_fifi.bat` on their own desktop (`WinSta0\Default`).

## Checkpoint protocol

1. Branch off `main`: `git checkout -b <name>`
2. `verify.py` â€” ruff + mypy + pytest must all pass
3. Update `STATUS_AND_ROADMAP.md` and `DECISIONS.md`
4. Merge back into `main` only when green
