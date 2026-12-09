# Fifi

**Hands-free voice agent for Windows — say "Hey Fifi" and control your desktop by voice.**

Fifi listens continuously with a zero-GPU wake gate, understands commands through Gemini Live (or a fully local Whisper + Ollama fallback), and automates your desktop, browser, and apps — all without touching the keyboard.

---

## What it does

- **Wake on voice** — "Hey Fifi" or "Fifi" triggers the agent; everything else is ignored.
- **Gemini Live mode (default)** — sub-second Google AI Studio responses over a live WebSocket; screen-aware via periodic JPEG viewport streaming.
- **Fully local fallback** — `fifi run --local` uses `faster-whisper` STT + Ollama LLM + Kokoro TTS entirely offline, no API key needed.
- **Desktop & browser automation** — open/close apps, click UI controls, fill forms, switch tabs, search YouTube, compose Gmail, control media playback.
- **Always-on HUD** — floating Apple-style Dynamic Island overlay that never steals keyboard focus.
- **Hand gestures (optional)** — CPU-only MediaPipe 2-hand tracking; click, scroll, and control windows without touching anything.

---

## Requirements

| Requirement | Notes |
|---|---|
| Windows 10/11 64-bit | Tested on Windows 11 |
| Python 3.11 or 3.12 | Via `uv` (recommended) or system Python |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Fast package manager; `pip install uv` or `winget install astral-sh.uv` |
| Microphone | Any Windows-recognized input device |
| Google AI Studio key | Free at [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey) — **only needed for Gemini Live mode** |
| Ollama (optional) | Only for `--local` mode; install from [ollama.com](https://ollama.com) |

**Hardware notes:** Fifi is optimized for 4 GB VRAM laptops. Gemini Live mode uses 0% GPU at idle. Local mode targets `gemma4:e2b` on Ollama (fits entirely on 4 GB VRAM).

---

## Quickstart

### 1. Clone and install

```powershell
git clone https://github.com/your-username/fifi.git
cd fifi
uv sync --extra dev
```

### 2. Add your API key

```powershell
copy .env.example .env
# Open .env and set GEMINI_API_KEY=<your key from aistudio.google.com>
```

### 3. Run

```powershell
# Double-click launch_fifi.bat, or:
uv run fifi run

# Debug mode — saves .wav clips and screenshots for each turn:
uv run fifi run --debug

# Fully local mode — no API key needed; requires Ollama running locally:
uv run fifi run --local
```

Say **"Hey Fifi"** to wake her up, then give a command.

---

## Configuration

Copy `config.example.yaml` to `config.yaml` to customize any setting. The file is gitignored so your local config is never committed.

```powershell
copy config.example.yaml config.yaml
```

Key settings to know:

| Setting | Default | What it does |
|---|---|---|
| `audio.activation_mode` | `continuous` | `continuous` = always listening; `wake_word` = "Hey Fifi" only |
| `audio.wake_phrases` | `["hey fifi", "fifi"]` | Phrases that trigger the agent |
| `llm.model` | `gemma4:e2b` | Local LLM for `--local` mode |
| `stt.model_size` | `small.en` | Whisper model for `--local` STT |
| `gestures.enabled` | `false` | Toggle hand gesture control |
| `mcp.playwright_enabled` | `true` | Use `@playwright/mcp` for browser automation |

All models and caches go to `%LOCALAPPDATA%\fifi\` on `C:\`. Nothing is stored on other drives.

---

## Local mode setup (optional)

If you prefer fully offline operation:

```powershell
# Install Ollama from https://ollama.com, then pull the model:
ollama pull gemma4:e2b

# Run Fifi in local mode:
uv run fifi run --local
```

Fifi will auto-download Whisper and Kokoro TTS models on first run.

---

## Useful commands

```powershell
uv run fifi devices        # List microphone devices
uv run fifi doctor         # Check environment (Ollama, audio, Python)
uv run fifi feedback       # View self-improvement queue logged during sessions
uv run fifi run --debug    # Debug mode with .wav + screenshot flight recorder
```

---

## Skills — teaching Fifi your workflow

Skills are short Markdown files in `src/fifi/skills/` that give Fifi context about how you work. They are loaded at runtime and injected into prompts — no fine-tuning needed.

**Edit `src/fifi/skills/user_context.md`** to describe your environment (which apps you use, habits, preferences). The defaults are generic examples.

You can also teach Fifi at runtime:

> *"Hey Fifi, remember that I always want Chrome opened maximized."*
> *"Hey Fifi, teach a skill: when I say 'open my notes', open Notepad."*

User-taught skills are saved to `%LOCALAPPDATA%\fifi\skills\` and persist across sessions.

---

## Architecture

```
Microphone (16 kHz)
  └─► [CPU Silero VAD + "Hey Fifi" gate]    (0% GPU at idle)
        └─► [Gemini Live WebSocket]          (default — requires API key)
              └─► [AstraHarness tools]       (desktop, browser, screen)
        └─► [Whisper STT + Ollama LLM]       (--local fallback, 0% cloud)
              └─► [FifiResponder tools]      (same desktop/browser tools)
        └─► [PySide6 Overlay HUD]            (always-on-top, non-focus-stealing)
```

The LLM harness, STT, TTS, and wake-word engine are all behind clean provider interfaces (`src/fifi/providers/base.py`), so you can swap any component via `config.yaml`.

---

## Development

```powershell
# All-in-one: lint + type-check + tests
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py

# Individually:
uv run ruff check src tests
uv run mypy src
uv run pytest -m "not integration"
```

CI runs automatically on every push to `main` via `.github/workflows/ci.yml` (Ubuntu, offscreen Qt, mocked providers).

For architecture decisions, benchmark results, and the milestone roadmap, see `.agents/skills/fifi-dev/references/`.

---

## License

MIT — see [LICENSE](LICENSE).
