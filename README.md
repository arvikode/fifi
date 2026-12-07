# Fifi

**Local-first, model-independent hands-free desktop voice agent for Windows.**

Fifi listens continuously via a lightweight, zero-GPU Silero VAD + `"Hey Fifi"` wake gate, transcribes speech locally with `faster-whisper`, displays real-time voice waveform animations and transcriptions inside an always-on-top non-focus-stealing desktop overlay, and routes commands through a model-agnostic agent harness.

---

## Architecture

```text
Microphone (16 kHz)
  └─► [CPU Silero VAD + "Hey Fifi" Gate]  (0% GPU while idle; optional custom .onnx openWakeWord)
        └─► [Local STT Burst]             (faster-whisper int8)
              └─► [Fifi Desktop Overlay]  (PySide6 always-on-top HUD, WS_EX_NOACTIVATE)
                    └─► [Model-Independent Agent Harness]  (OpenAI-compatible / Ollama)
                          ├─► TTS Confirmation (Milestone 2)
                          ├─► App & UI Automation (Milestones 3–5)
                          ├─► Browser Control & Pagination (Milestone 6)
                          └─► Local File Actions + Delete Guard Toggle (Milestone 7)
```

### Hardware-Aware Defaults
Designed to stay fast and thermally cool on laptops (32 GB RAM + 4 GB VRAM):
- **0% GPU while idle:** Continuous listening uses CPU ONNX Silero VAD (`phrase_vad`) or custom `.onnx` `openWakeWord`; Whisper STT only runs on detected speech bursts.
- **Model-independent LLM adapter:** `OpenAICompatibleLLMProvider` works with Ollama, `llama.cpp`, `LM Studio`, `vLLM`, or cloud endpoints, with both native tool calling and JSON fallback parsing.
- **Context & VRAM caps:** `num_ctx=4096`, `keep_alive=5m`, and `think=false` defaults prevent VRAM spillover and thermal throttling.

---

## Quickstart (Milestone 1: "Hey Fifi" Wake + Animated Overlay + Live STT)

### 1. Install dependencies
```powershell
uv sync --extra dev
```

### 2. Check microphones & environment
```powershell
uv run fifi devices
uv run fifi doctor
```

### 3. Launch the always-on-top Fifi overlay
```powershell
# Default wake-word mode ("Hey Fifi" / "Fifi" or Ctrl+Shift+Space)
uv run fifi run
# Or double-click launch_fifi.bat on Windows

# Or hands-free continuous VAD mode (transcribes whenever you speak)
uv run fifi run --mode continuous
```

---

## Roadmap

- [x] **Milestone 1:** Model-independent harness foundation, `"Hey Fifi"` / `"Fifi"` VAD wake gate, local `faster-whisper` STT, and Apple-inspired Dynamic Island desktop overlay (`WS_EX_NOACTIVATE`).
- [x] **Milestone 2:** Local neural TTS (`piper-tts` + Windows SAPI fallback) and model-independent question answering (`qwen3.5:4b` via Ollama + grounded clock/date tools).
- [ ] **Milestone 3:** Open and close desktop applications with safety confirmations.
- [ ] **Milestone 4:** Focus, switch, click, and scroll inside desktop apps via Windows UI Automation.
- [ ] **Milestone 5:** Hands-free dictation and filling inputs inside active apps.
- [ ] **Milestone 6:** Browser navigation, pagination ("power through pages"), scrolling, and item search via Playwright.
- [ ] **Milestone 7:** Local file exploration, summarization, and file actions with an explicit **Delete Protection Toggle**.

---

## Development

```powershell
# Or run the all-in-one check script:
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py

uv run ruff check src tests
uv run mypy src
uv run pytest -m "not integration"
```

For cross-session continuity and architectural context, see [AGENTS.md](AGENTS.md) and [`.agents/skills/fifi-dev/SKILL.md`](.agents/skills/fifi-dev/SKILL.md).

## License

MIT — see [LICENSE](LICENSE).
