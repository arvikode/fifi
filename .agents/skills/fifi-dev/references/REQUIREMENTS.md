# User Requirements & Constraints

## Core Product Vision ("Fifi")
Build **Fifi**, a local-first, model-independent, hands-free desktop voice assistant for Windows—Publishable at GitHub repository quality.

- **Agent & Wake Name:** `"Fifi"` / `"Hey Fifi"` (like Google Assistant / GPT Astra).
- **Zero-Touch Hands-Free Goal:** Control the laptop completely by voice without touching, typing, or manually scrolling.
- **Model-Independent Harness:** Clean provider interfaces (`LLMProvider`, `STTProvider`, `TTSProvider`, `WakeWordProvider`, `VADGate`) so any local or OpenAI-compatible model can be swapped via config without changing the agent harness.
- **Open-Source & Local-First:** Voice pipeline, speech recognition, text-to-speech, and LLMs run locally using open-source models.
- **GitHub Repository Quality:** Strict typing (`mypy --strict`), linting (`ruff`), offscreen/mocked CI tests (`.github/workflows/ci.yml`), clean docs, `LICENSE` (MIT), `.env.example`, `config.example.yaml`.

## UI & UX Requirements
- **Always-on-top overlay:** Floating across all desktop apps without stealing keyboard focus (`WS_EX_NOACTIVATE`).
- **Modern Apple-inspired design:** Sleek Dynamic Island / Siri aesthetic (frosted obsidian capsule, organic fluid orb & layered harmonic waves, borderless micro-controls, expandable conversation drawer).
- **Live feedback:** Visual animations when listening/thinking/speaking + gentle wake chime + showing transcribed speech and Fifi's replies.

## Hardware & Thermal Guardrails
- **Storage:** Keep all models and caches under `%LOCALAPPDATA%\fifi\` on `C:\`. Never hardcode absolute user paths.
- **Target Hardware Profile (designed and benchmarked on):**
  - RAM: 32 GB
  - GPU: 4 GB VRAM (NVIDIA Quadro T2000 Max-Q) — all benchmarks and VRAM budgets in DECISIONS.md use this as the reference ceiling.
  - CPU: Intel 10th-Gen (12 logical cores)
- **Thermal/Crash Protection:**
  - Do not overload VRAM or burn laptop thermals.
  - Keep idle GPU usage at **0%** (CPU VAD/wake gate triggers STT/LLM only on spoken bursts).
  - Cap context window (`num_ctx <= 4096`) and set Ollama `keep_alive`.

## Incremental Build Roadmap (Bit-by-Bit)
1. **Milestone 1:** `"Hey Fifi"` wake + continuous listening + local STT + always-on-top animated desktop overlay.
2. **Milestone 2:** Local TTS voice confirmation + answering basic questions (e.g., `"What is the time?"`, general Q&A) using the local model.
3. **Milestone 3:** Open and close desktop applications by voice (with safety guardrails).
4. **Milestone 4:** Click on UI controls and move around/scroll inside desktop apps (Windows UI Automation).
5. **Milestone 5:** Dictation and filling text fields inside desktop apps.
6. **Milestone 6:** Browser automation—navigate, power through paginated pages, scroll, search/find requested items, and fill web forms.
7. **Milestone 7:** Explore desktop/local files, explain contents, and act on user's behalf—**with an explicit toggle controlling whether Fifi is allowed to delete files** (OFF/protected by default).

## Secondary Input & Domain Knowledge (Resolved)
- **No webcam video needed** (privacy/heat savings).
- **Screen Vision (`qwen3.5:4b`)** will be used strictly as an optional fallback in later milestones if an app/canvas hides UI elements from Windows UI Automation or Browser DOM.
- **Skill / Playbook Knowledge Preloading (`src/fifi/skills/` & `%LOCALAPPDATA%\fifi\skills\`):** Impart practical UI/app knowledge (e.g., YouTube Skip Ad countdown waiting, Notepad note-taking workflow, app/tab switching habits, user workspace context) via lightweight markdown skill files instead of expensive fine-tuning.
- **Structured Ideation Note-Taking (Notepad Flow):** `"Take notes"` opens/resumes Windows Notepad with summarized structured pointers (never verbatim transcripts), supports revisiting earlier pointers to add sub-items, periodically checks readability and rearranges notes, and preserves active note context across switches to YouTube or other apps.
- **Seamless App, Browser, & Tab Switching + YouTube Controls:** Switch cleanly between desktop apps (`Notepad`, `Calculator`, `VS Code`), browsers (`Chrome`, `Edge`), and existing Chrome tabs without duplicating tabs, and press YouTube `Skip` / `Skip Ad` (waiting briefly if the countdown is still finishing).
