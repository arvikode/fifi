# Project Status & Roadmap

**Last updated:** 2026-12-11

## Current Status: Cloud-First Gemini Live Runtime with Tiered Action Reliability

Fifi runs on the Gemini Live cloud runtime. The local process handles microphone/speaker I/O,
screen capture, Windows UI automation, state tracking, memory, and safety. `main` contains no local
LLM/STT/TTS inference.

### What is built and working
- **Live runtime:** `GeminiLiveAgent` streams mic audio and viewport JPEGs, plays upsampled
  continuous audio, supports server/vocal barge-in, session resumption, and automatic model
  fallback (`gemini-4-live` -> `gemini-3.1-flash-live-preview` -> ...).
- **Tiered action routing:** `TierOrchestrator` is now wired into `GeminiLiveAgent` so every
  voice-triggered action goes through tier routing (CLI → Desktop CUA → Browser Playwright →
  Computer Use) with automatic fallback, instead of bypassing the router and calling harness
  tools directly.
- **Action verification:** every GUI action captures a before/after screenshot and computes a
  pixel diff; actions that produce no visible state change are marked unverified and trigger
  fallback tier or clarification.
- **Confidence gate:** `TierOrchestrator` refuses to auto-execute when routing confidence is
  below threshold (default 0.75 from `computer_use.confidence_threshold`), returning a
  clarification request instead of guessing.
- **Multi-turn Computer Use:** `GeminiComputerUseProvider.execute_task_multi_turn` is implemented
  via the interactions `:continue` API, enabling step-by-step vision-verified complex tasks
  (e.g., "draw a circle in Paint").
- **Voice gate permissive mode:** `speaker_verify_mode` defaults to `permissive` (logs
  non-owner detections but still forwards audio), so Fifi never goes deaf due to a mismatched
  voiceprint. `always` and `off` modes are available; threshold lowered to 0.30.
- **Voice re-enroll:** `re_enroll_voice()` clears the saved voiceprint and re-enrolls from the
  next spoken chunk.
- **Fifi harness:** one tool surface for desktop, browser, media, calculator, research, memory, and
  vault operations, backed by `CuaDriverBridge`, `MCPToolBridge` (Playwright + Windows MCP), and
  Win32 helpers.
- **World state:** foreground/background windows, Chrome tabs, dialogs, focused control, stable
  fingerprint, diff, and a budgeted prompt summary.
- **Verified action loop:** idempotency ledger, plan executor with verification/re-planning,
  failure-aware `[VERIFY]` tool responses, duplicate-reply suppression.
- **Memory:** tier 1 preferences/rules (`UserMemoryStore`), tier 2 episodes (SQLite), tier 3
  self-curated `memory_or_notes` with approval gates.
- **PII vault:** DPAPI-encrypted at rest, capability tokens resolved locally, consent for sensitive
  fields, redacted output, no-value audit log, credential-like keys refused.
- **Voice lock:** owner-only mic gate backed by CPU speaker verification, seeded from past
  `user_*.wav` recordings when available and otherwise enrolled from live speech.
- **Skills and notes:** relevance-ranked Markdown playbooks and structured `NoteManager` pointers
  synced to Notepad.
- **Screen awareness:** `ScreenAwarenessEngine` with UIA + browser ARIA context, shared by the
  router, harness, and world state.
- **UI:** `PySide6-Essentials` overlay (`WS_EX_NOACTIVATE`, excluded from capture) plus tray, and
  optional CPU-only MediaPipe gestures (off by default).

### Verification
- `ruff check src tests`
- `mypy --strict src`
- `pytest -m "not integration"` (offscreen, 172 tests)

`verify.py` is the gate for every checkpoint; `main` only holds green checkpoints.

### This checkpoint (2026-12-11): validation & safety phases
All remaining roadmap phases are implemented and unit-tested:
- **Phase 5 — Live task integration:** `TaskManager` runs `TaskLoop` on a daemon
  thread and `FifiHarness` exposes `start_task`, `task_status`, `resume_task`,
  `cancel_task`. `TaskLoop.cancel()` is checked between steps.
- **Phase 6 — Postconditions:** `fifi/core/postconditions.py` contracts for
  `window_control`, `browser_action`, `type_text`, and pixel tools, appended to
  tool outcomes as `[VERIFIED: ...]` / `[VERIFY: ...]`.
- **Phase 7 — WinEvent freshness:** `WinEventWatcher` marks `WorldStateTracker`
  dirty; the harness drops stale element caches on the next refresh.
- **Phase 8 — Grounding unification:** browser DOM refs are indexed into the world
  graph and clicked through Playwright before pixel fallback.
- **Phase 9 — Memory in the planner:** `ComputerUsePlanner`/`ChatCompletionsPlanner`
  accept a memory-context callable fed by preferences, episodes, and skills.
- **Phase 10 — Vault UX:** `fifi vault list|add|remove|audit`, per-session
  `SessionConsent` caching, native consent dialog, vault locked on exit.
- **Phase 11/12/13 — Guardrails, redaction, adversarial tests:** injection
  blocking, secret redaction in tool output/logs/JSONL, optional Presidio layer.
- **Phase 14 — Voice-lock validation:** `fifi voice-check` scores past clips;
  it honestly reports "skipped" when no WAVs exist.
- **Phase 15 — Replay harness:** `fifi eval` runs JSON scenarios against a
  simulated Paint executor with per-scenario pass rates.

The planner (Computer Use / task loop) now shares `gemini-4-live` via
`computer_use.model`; a dedicated Computer Use model can be configured later
without an architecture change.

## Active handoff / next steps
1. **Live validation:** run `launch_fifi_debug.bat` with desktop consent and
   exercise `start_task` → `task_status` → `resume_task` end to end. CU calls have
   historically hit 429 quota / 503 high demand, so confirm the shared
   `gemini-4-live` planner responds.
2. **WinEvent live check:** confirm the hook thread reports foreground/dialog
   changes and the element cache is invalidated in a real session.
3. **Voice-lock validation with data:** record real `user_*.wav` clips, then run
   `fifi voice-check` for an owner-match rate; add impostor clips for a real
   accuracy number.
4. **Replay growth:** add scenarios per supported workflow and run `fifi eval`
   before every checkpoint.

## Roadmap
- **Milestone 1-2:** Live voice I/O, overlay, basic Q&A. Done.
- **Milestone 3-6:** App/window control, UIA clicking/typing, browser automation. Done in the harness.
- **Milestone 7:** File exploration and delete-guarded actions.
- **Milestone 8:** CPU gestures (implemented, default off).
- **Milestone 9 (current):** Tiered action reliability plus the validation and safety phases:
  background task loop exposed to Live, per-tool postconditions, WinEvent freshness, DOM-first
  browser grounding, planner memory retrieval, vault CLI/consent, guardrails, log redaction,
  adversarial tests, voice-lock validation, and the replay/eval harness.
- **Next:** live-session validation of the task loop and shared `gemini-4-live` planner.

## Known limitations
- The shared `gemini-4-live` planner has not been validated against a live CU-capable endpoint
  (quota/availability permitting).
- WinEvent hooks are exercised by unit tests; a live desktop session is still needed to confirm
  hook delivery.
- UIA/Chrome behavior is covered by unit tests, not yet by a fully green live session.
- Voice lock validation needs real recorded clips; `fifi voice-check` currently reports "skipped".
- Voice lock default is `permissive` (audio always forwarded); switch to `always` in config.yaml
  for owner-only enforcement once the voiceprint is well enrolled.
