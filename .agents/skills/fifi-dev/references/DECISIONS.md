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

## 10. Loop families, failure-aware replies, and owner-only voice (permissive default)

- **Decision (after `20261210_223523_389`):**
  1. **Generalized loop guard:** beyond exact-argument idempotency, the harness keys a coarse
     "action family" (tool + target, e.g. `window_control:switch:mspaint`, `click_screen:Recent`)
     and blocks a third attempt while the world fingerprint is unchanged. One bad turn can no
     longer cycle `switch Paint` / `alt+f` / `inspect_screen` indefinitely.
  2. **Failure-aware replies:** failed outcomes carry `[VERIFY]` and `response.error` back to the
     model; if the model still claims success without acknowledging the failure, the published
     reply is replaced with `"I couldn't complete that last step: ..."`.
  3. **Close target from the user's words:** an empty/`active` close resolves the app named in the
     prompt (`"just close the Paint"` -> `mspaint`) before falling back to the foreground process,
     so a save dialog owned by `explorer` can't retarget the close.
  4. **Typing safety:** when focus cannot be confirmed, a click that produced no visible change
     refuses the typing; after typing, a known focus conflict auto-undoes with `Ctrl+Z`.
  5. **Owner-only mic (`VoiceOwnerGate`):** when speaker verification is enabled, speech is
     buffered ~0.55 s, verified by the CPU speaker model, and only then forwarded to Gemini Live;
     non-owner audio becomes silence, with a bounded fail-open so a bad voiceprint can't deafen
     Fifi. **`speaker_verify_mode` defaults to `permissive`** (non-owner audio is logged but still
     forwarded) so Fifi never goes deaf due to a mismatched voiceprint; `always` and `off` modes
     are available via `config.yaml`. `min_similarity` lowered to 0.30. `enroll_from_recordings`
     seeds the voiceprint from past `user_*.wav` clips (none exist in the current logs, so it falls
     back to enrolling from live speech). `re_enroll_voice()` clears the saved voiceprint and
     re-enrolls from the next spoken chunk.
  6. **State questions:** the prompt requires re-checking `inspect_screen` / `list_open` before
     answering "is it open/closed?" instead of guessing.

- **Why:** These are the concrete failure modes from the latest debug run; each fix is covered by
  unit tests, and the live desktop/UIA behavior still needs a real session to confirm.

## 11. Tiered execution wired into the Live agent

- **Decision (2026-12-11):**
  1. **`TierOrchestrator` is now a constructor parameter of `GeminiLiveAgent`** (`src/fifi/live/gemini_live.py`).
     Voice-triggered actions route through `orchestrator.execute(user_input, screenshot)` which
     performs tier selection (CLI → Desktop CUA → Browser Playwright → Computer Use), automatic
     fallback, and confidence gating, instead of calling `harness.execute_tool()` directly.
  2. **Screenshot verification:** every tool execution captures a before/after screenshot and
     computes `jpegs_mean_diff`; actions producing no visible change (< 0.05) are marked
     unverified and reported as `ACTION FAILED OR UNVERIFIED` back to the model.
  3. **Confidence threshold:** routing confidence below `computer_use.confidence_threshold`
     (default 0.75) returns a clarification request instead of executing the wrong action.
  4. **Multi-turn Computer Use:** `GeminiComputerUseProvider.plan_action()` now continues an
     existing interaction via the `:continue` API, passing previous action context, so
     `execute_task_multi_turn()` can execute step-by-step vision-verified complex tasks.

- **Why:** Gemini Live transcribes reliably but was not converting speech to proper actions
  because it bypassed the tier router entirely. Wiring the orchestrator into the Live agent gives
  structured tier selection, automatic fallback, and visual verification on every action.

## 12. Task loop in Live, verifiable contracts, and the shared planner model

- **Decision (2026-12-11, completing roadmap phases 5-15):**
  1. **Planner shares the Live model.** `computer_use.model` defaults to `gemini-4-live`, so the
     Computer Use planner and the Live conversation use the same model for now. No architecture
     change: `ComputerUsePlanner` and `ChatCompletionsPlanner` stay behind the `Planner`
     protocol, and a dedicated Computer Use model can be configured later.
  2. **Background task tools.** `TaskManager` owns at most one `TaskLoop` on a daemon thread and
     the harness exposes `start_task`, `task_status`, `resume_task`, `cancel_task`. The Live
     session stays responsive; `TaskLoop.cancel()` is checked between steps so cancellation is
     prompt.
  3. **Machine-checkable postconditions.** `fifi/core/postconditions.py` maps each tool to a
     contract over a `WorldProbe` (foreground window, open windows, focused control, browser URL,
     pixel change) and reports `passed` / `failed` / `unverifiable`. Outcomes carry
     `[VERIFIED: ...]` or `[VERIFY: ...]` so the model and the task executor see the truth.
  4. **Event-driven world state.** `WinEventWatcher` subscribes to foreground/show/hide/name/
     state events on a dedicated message-loop thread and marks `WorldStateTracker` dirty
     (debounced). Polling remains the fallback; the harness drops element caches when dirty.
  5. **DOM refs first.** Playwright ARIA items are indexed into the world graph as
     `source="browser"` elements and `click_screen` tries `browser_click(target=ref)` before any
     pixel guess. UIA/coordinate grounding stays as fallback.
  6. **Planner memory.** Both planner adapters accept a `context_fn(goal)` that injects tier-1
     preferences, tier-2 episodes, and relevant skills into the planning prompt.
  7. **Vault UX.** `fifi vault list|add|remove|audit` manages the encrypted store; the app caches
     approvals per session (`SessionConsent`), asks with a native dialog off the audio thread,
     and locks the vault on exit.
  8. **Guardrails and redaction.** Untrusted tool text passes a policy chain (heuristic
     injection/exfiltration blocking, secret redaction, optional Presidio) before reaching the
     model. Session logs and JSONL telemetry are redacted at write time; `fifi redact` cleans
     old artifacts.
  9. **Replay/eval harness.** JSON scenarios run through the `StepExecutor` protocol against a
     simulated Paint desktop, reporting per-scenario and overall step pass rates (`fifi eval`).

- **Why:** The remaining risk was not routing but trust: actions without contracts, state that
  went stale between polls, browser controls grounded by guessed pixels, planners without memory,
  and secrets that could leak into logs. Each phase closes one of those gaps with tests, while
  keeping the cloud-first architecture and the single tool surface unchanged.

