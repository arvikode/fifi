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
- `pytest -m "not integration"` (offscreen, 90 tests)

`verify.py` is the gate for every checkpoint; `main` only holds green checkpoints.

## Active handoff / next steps
1. **Live validation:** run `launch_fifi_debug.bat` and review the newest
   `logs/recordings/<session>` for loop-guard, close-guard, tab reuse, and form-fill behavior.
   Verify that voice transcription now reaches actions (permissive mode).
2. **World state phase 2:** WinEvent-driven updates, vision arbitration of ambiguous deltas, and
   continuous tab tracking.
3. **Planner phase 2:** drive multi-step tasks through `PlanExecutor` with per-step feedback instead
   of relying on the Live model plus the ledger alone.
4. **Vault UX:** CLI to add/list/remove entries and an explicit per-session unlock/consent flow.
5. **Guardrail policy:** optional NeMo Guardrails / Presidio layer around vault use and outbound
   text.

## Roadmap
- **Milestone 1-2:** Live voice I/O, overlay, basic Q&A. Done.
- **Milestone 3-6:** App/window control, UIA clicking/typing, browser automation. Done in the harness.
- **Milestone 7:** File exploration and delete-guarded actions.
- **Milestone 8:** CPU gestures (implemented, default off).
- **Milestone 9 (current):** Tiered action reliability — orchestrator wired into Live agent,
  screenshot verification, confidence gate, multi-turn Computer Use, permissive voice gate,
  tier routing order fixed (Desktop before Vision so "Open Paint" uses CUA not Computer Use).
- **Next:** verified multi-step planning, event-driven state, and live regression sessions.

## Known limitations
- The Live model is still the planner; `PlanExecutor` is wired as primitives, not yet the main loop.
- World state is reconciled by polling rather than Windows event hooks.
- UIA/Chrome behavior is covered by unit tests, not yet by a fully green live session.
- The vault is not yet user-manageable from the CLI.
- Voice lock default is `permissive` (audio always forwarded); switch to `always` in config.yaml
  for owner-only enforcement once the voiceprint is well enrolled.
