# Project Status & Roadmap

**Last updated:** 2026-12-10

## Current Status: Cloud-First Gemini Live Runtime with a Verified Fifi Harness

Fifi runs on the Gemini Live cloud runtime. The local process handles microphone/speaker I/O,
screen capture, Windows UI automation, state tracking, memory, and safety. `main` contains no local
LLM/STT/TTS inference.

### What is built and working
- **Live runtime:** `GeminiLiveAgent` streams mic audio and viewport JPEGs, plays upsampled
  continuous audio, supports server/vocal barge-in, session resumption, and automatic model
  fallback (`gemini-4-live` -> `gemini-3.1-flash-live-preview` -> ...).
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
2. **World state phase 2:** WinEvent-driven updates, vision arbitration of ambiguous deltas, and
   continuous tab tracking.
3. **Planner phase 2:** drive multi-step tasks through `PlanExecutor` with per-step feedback instead
   of relying on the Live model plus the ledger alone.
4. **Vault UX:** CLI to add/list/remove entries and an explicit per-session unlock/consent flow.
5. **Voice identity:** optional speaker verification if the user wants Fifi to respond only to their
   voice.
6. **Guardrail policy:** optional NeMo Guardrails / Presidio layer around vault use and outbound
   text.

## Roadmap
- **Milestone 1-2:** Live voice I/O, overlay, basic Q&A. Done.
- **Milestone 3-6:** App/window control, UIA clicking/typing, browser automation. Done in the harness.
- **Milestone 7:** File exploration and delete-guarded actions.
- **Milestone 8:** CPU gestures (implemented, default off).
- **Next:** verified multi-step planning, event-driven state, and live regression sessions.

## Known limitations
- The Live model is still the planner; `PlanExecutor` is wired as primitives, not yet the main loop.
- World state is reconciled by polling rather than Windows event hooks.
- UIA/Chrome behavior is covered by unit tests, not yet by a fully green live session.
- The vault is not yet user-manageable from the CLI.
