# Fifi

**Hands-free voice agent for Windows â€” say "Hey Fifi" and control your desktop by voice.**

Fifi connects to Gemini Live and lets you open apps, browse the web, compose emails,
control media, take notes, and automate your desktop â€” without touching your keyboard.

> **This is the Gemini Live (cloud) edition.**
> It needs only a free Google AI Studio API key â€” no local models, no GPU required.
>
> Want fully offline mode with Whisper + Ollama? Switch to the
> [`local-and-cloud`](../../tree/local-and-cloud) branch and run `fifi run --local`.

---

## Quickstart

```powershell
# 1. Clone
git clone https://github.com/arvikode/fifi.git
cd fifi

# 2. Install
uv sync --extra dev

# 3. Add your API key
copy .env.example .env
# Open .env and set GEMINI_API_KEY=<your key>
# Free key at https://aistudio.google.com/app/apikey

# 4. Run
uv run fifi run
```

Say **"Hey Fifi"** â€” the HUD appears and Gemini Live connects.

---

## Requirements

| | |
|---|---|
| OS | Windows 10 or 11 (64-bit) |
| Python | 3.11 or 3.12 |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | `winget install astral-sh.uv` |
| Microphone | Any Windows-recognised input device |
| Gemini API key | Free at [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey) |

No GPU required. No model downloads. Fifi uses 0% GPU at idle.

---

## Commands

```powershell
uv run fifi run            # Launch (default: continuous listening)
uv run fifi run --debug    # Save .wav clips + screenshots per turn
uv run fifi devices        # List microphone devices
uv run fifi doctor         # Check API key and audio setup
uv run fifi monitor        # Tail the latest session event log
uv run fifi feedback       # View self-improvement queue
```

---

## Configuration

Copy `config.example.yaml` â†’ `config.yaml` to change any setting.
`config.yaml` is gitignored so it never gets committed.

Key settings:

| Setting | Default | What it does |
|---|---|---|
| `live.voice_name` | `Aoede` | Gemini voice: Aoede, Charon, Fenrir, Kore, Puck |
| `audio.activation_mode` | `continuous` | `continuous` = always on; `wake_word` = "Hey Fifi" only |
| `gestures.enabled` | `false` | Enable CPU hand gesture control |
| `mcp.playwright_enabled` | `true` | Chrome automation via `@playwright/mcp` |
| `debug` | `false` | Record audio clips and screenshots per turn |

---

## Skills â€” teaching Fifi your workflow

Edit `src/fifi/skills/user_context.md` to describe your environment. Fifi injects
these into every session at startup â€” no retraining needed.

You can also teach Fifi at runtime:

> *"Hey Fifi, remember that I always want Chrome opened maximised."*
> *"Hey Fifi, teach a skill: when I say open my notes, open Notepad."*

User-taught skills are saved to `%LOCALAPPDATA%\fifi\skills\` and persist across sessions.

---

## Architecture

```
Microphone (16 kHz)
  â””â”€â–º Speaker verification     CPU CAM++, 0% GPU
        â””â”€â–º Gemini Live         WebSocket BidiGenerateContent
              â”œâ”€â–º Audio out     48 kHz WASAPI callback player
              â”œâ”€â–º Viewport in   JPEG screenshots ~1 fps
              â””â”€â–º Tool harness  12 desktop + browser tools
                    â”œâ”€ Desktop  open/close apps, click, type, hotkeys
                    â”œâ”€ Browser  @playwright/mcp â€” tabs, YouTube, Gmail
                    â”œâ”€ Windows  windows-mcp â€” UIA snapshots, window control
                    â””â”€ Web      silent background search
  â””â”€â–º PySide6 HUD overlay      always-on-top, non-focus-stealing
  â””â”€â–º MediaPipe gestures        optional, CPU, 0% GPU
```

For architecture decisions and the milestone roadmap, see
`.agents/skills/fifi-dev/references/`.

---

## Offline / local model mode

Switch to the [`local-and-cloud`](../../tree/local-and-cloud) branch for the full
dual-mode build: Gemini Live **plus** Whisper STT, Ollama LLM, and Kokoro TTS.

```powershell
git checkout local-and-cloud
uv sync --extra dev
uv run fifi run --local   # force offline mode
```

---

## Development

```powershell
# All-in-one: lint + type-check + tests
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py

uv run ruff check src tests
uv run mypy src
uv run pytest -m "not integration"
```

---

## License

MIT â€” see [LICENSE](LICENSE).
