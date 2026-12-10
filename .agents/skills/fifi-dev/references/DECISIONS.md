# Architectural Decisions

Fifi is **cloud-first**: the Gemini Live runtime handles voice, vision, and reasoning; the local
process only handles capture, UI automation, state, memory, and safety. Decisions that belonged to
the former local-inference pipeline are preserved on the `local-and-cloud` branch and in git
history.

## 1. Gemini Live as the single voice + vision runtime
- **Decision:** Use `BidiGenerateContent` over WSS with `realtimeInput.audio` / `realtimeInput.video`
  and `toolResponse` function calls (`src/fifi/live/gemini_live.py`). No local LLM/STT/TTS models run
  on `main`.
- **Why:** Sub-second conversational turns, native interruption, and end-to-end visual grounding
  without a multi-second local pipeline. `gemini-4-live` is primary with automatic fallback to
  `gemini-3.1-flash-live-preview`, `gemini-2.5-flash-native-audio-latest`, and `gemini-3.8-live`.
- **Mic conditioning:** `<85 Hz` high-pass plus causal soft AGC before sending, and a speaker-bleed
  echo gate driven by `CallbackAudioPlayer.has_queued_audio` / `_audio_tail_at`.
- **Output:** `24 -> 48 kHz` stateful cubic upsampling, tanh soft limiting, and WASAPI-aware
  playback.

## 2. One Fifi tool harness, with CUA and MCP as execution backends
- **Decision:** `FifiHarness` (`src/fifi/tools/fifi_harness.py`) is the single tool surface
  (`inspect_screen`, `click_screen`, `drag_screen`, `scroll_screen`, `type_text`, `press_hotkey`,
  `media_control`, `browser_action`, `window_control`, `calculator_math`, `web_research`,
  `memory_or_notes`, `fill_from_vault`). It delegates to `CuaDriverBridge` (native Rust UIA),
  `MCPToolBridge` (Playwright + Windows MCP), or Win32 helpers.
- **Why:** The model should choose intent, not care which backend executes it. Backends stay
  swappable and testable, and every action returns fresh screenshot + viewport context.

## 3. World state + verified action loop
- **Decision:** Maintain `WorldStateTracker` (foreground window, background windows, Chrome tabs,
  dialogs, focused control) with a stable fingerprint. `ActionLedger` blocks repeating the same
  tool + arguments against unchanged state; `PlanExecutor` adds verification, retry caps, and
  re-planning. Failed outcomes carry `[VERIFY: ...]` into the model's tool response, and duplicate
  or evidence-free replies are suppressed.
- **Why:** The observed failure modes were not "wrong tier" but no state, no verification, no
  idempotency, and premature success claims. This fixes those without giving up fast deterministic
  paths.
- **Next:** WinEvent-driven updates, vision arbitration of ambiguous deltas, and a model-driven plan
  loop.

## 4. Tiered memory with a hard no-secrets rule
1. **Preferences / hard rules:** `UserMemoryStore` (`memory.json`), approval-gated for critical
   domains.
2. **Episodic:** `EpisodicMemoryStore` (SQLite), compact task records, credential-sanitized,
   bounded, keyword-ranked into context.
3. **Self-curated:** `memory_or_notes` lets the model propose what to remember; sensitive updates
   require user approval.
- **Why:** Small context windows and long sessions need durable, relevant recall without replaying
  transcripts or storing credentials.

## 5. PII vault instead of putting secrets in the model context
- **Decision:** `PiiVault` stores personal data encrypted at rest (DPAPI on Windows). The model only
  sees capability tokens (`vault:email`); the local executor resolves the value immediately before
  typing (`fill_from_vault`). Sensitive values require confirmation or consent, credential-like keys
  are refused, tool output is redacted, and the audit log records key/action but never the value.
- **Why:** Gemini Live is a cloud model, so any PII in context leaves the machine. Guardrail
  libraries (NeMo Guardrails, Presidio) can add policy, but the security boundary is local
  resolution + encryption + consent.

## 6. Skills and structured notes instead of fine-tuning
- **Decision:** Inject concise Markdown playbooks (`src/fifi/skills/*.md`, user skills under
  `%LOCALAPPDATA%\fifi\skills`) selected by app/URL/trigger relevance. `NoteManager` keeps
  structured pointers in `active_note.json` and syncs them to Notepad.
- **Why:** Small, editable domain knowledge beats per-model fine-tuning and transfers across
  providers.

## 7. Screen awareness and browser context
- **Decision:** `ScreenAwarenessEngine` polls foreground window/UIA and, when Playwright owns
  Chrome, pulls a compact ARIA snapshot through `MCPToolBridge.capture_browser_context`. The same
  engine feeds the tier router (`ScreenSnapshot`) and the world state graph.
- **Why:** One source of truth for "what is on screen" prevents the router, harness, and prompt from
  disagreeing.

## 8. Qt overlay and CPU gestures
- **Decision:** `PySide6-Essentials` overlay with `WS_EX_NOACTIVATE` and
  `WDA_EXCLUDEFROMCAPTURE`, so it never steals focus or appears in screenshots. MediaPipe gestures
  run CPU-only and are **off by default**, toggled from the HUD.
- **Why:** Low overhead, no GPU requirement, and predictable focus behavior.

## 9. Safety, privacy, and verification
- **Decision:** Secrets come only from `.env` / environment at runtime; nothing is hardcoded.
  Destructive actions require explicit confirmation, force-close needs user consent, and CAPTCHA
  gates stop automation. `verify.py` (`ruff`, `mypy --strict`, offscreen `pytest`) must pass before
  any checkpoint.
- **Why:** Keeps `main` runnable, auditable, and safe to hand to a user.
