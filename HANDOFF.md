# Fifi Session Handoff

Point a new agent session at this file first. It captures where we are, what is verified, what is blocked, and what to do next.

## Repo state

- Repo: `C:\Users\aravi\Documents\puppet`
- Branch: `main`
- Last checkpoint: `839c6e0` (checkpoint: element graph, task loop, CU planner adapters, and voice gate modes)
- Working tree: only three stale untracked reports (`CHANGES_TO_COMMIT.md`, `FIFI_STATUS.md`, `fifi_test_report.md`) that predate the current work; safe to delete after confirming.
- Python: `.\.venv\Scripts\python.exe`
- Verify command: `.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py`
- Last verified state: `ruff` clean, `mypy --strict` clean (45 files), `pytest -m "not integration"` **110 passed**.

## Project shape

Fifi is a **cloud-first** hands-free desktop voice agent for Windows.

- **Gemini Live** is the conversation front-end: intent, speech, barge-in.
- **Planner** (Computer Use or any OpenAI-compatible vision/text model) decides the next action.
- **Executor** (`TaskLoop` + `FifiHarness`) runs exactly one step, verifies it, and reports the truth.
- Backends: CUA/UIA bridge, Playwright MCP, Windows MCP, Computer Use provider.
- Side systems: `WorldStateTracker`, `ActionLedger`, 3-tier memory, `PiiVault`, `ScreenAwarenessEngine`, `VoiceOwnerGate`.

Full architecture: `ARCHITECTURE.md` at the repo root.

## Key files

| Area | File |
|---|---|
| Live agent / conversation | `src/fifi/live/gemini_live.py` |
| Action harness (single tool surface) | `src/fifi/tools/fifi_harness.py` |
| World state graph | `src/fifi/core/world_state.py` |
| Task loop / planner protocols | `src/fifi/core/task_loop.py` |
| Loop ledger / plan executor | `src/fifi/core/planner.py` |
| CU + chat planner adapters | `src/fifi/core/cu_planner.py` |
| Computer Use provider | `src/fifi/providers/computer_use_gemini.py` |
| Tier router / orchestrator | `src/fifi/core/tier_router.py`, `src/fifi/core/tier_orchestrator.py` |
| Memory tiers | `src/fifi/core/memory.py`, `src/fifi/core/episodic_memory.py` |
| PII vault | `src/fifi/core/vault.py` |
| Voice owner gate | `src/fifi/audio/voice_gate.py`, `src/fifi/audio/speaker.py` |
| App wiring | `src/fifi/core/app.py` |

## What is done

- Astra/Google branding removed; everything is Fifi-named (`FifiHarness`, `build_fifi_system_prompt`, ...).
- Cloud-first docs: local-model references removed from README/SKILL/REQUIREMENTS/AGENTS/DECISIONS/STATUS.
- World state graph: foreground/background windows, Chrome tabs, dialogs, focused control, indexed UIA elements with generation stamps, fingerprint, diff, planner context.
- Verified execution: exact-action ledger, action-family guard, element-first clicks (UIA invoke → cursor fallback), pixel/focus verification, `[VERIFY]` tool responses, honest reply correction, duplicate reply suppression.
- Task loop: `TaskLoop` with `Planner`/`StepExecutor` protocols, `run`/`resume`/`cancel`, step + re-plan budgets, `HarnessStepExecutor`.
- Planner adapters: `ComputerUsePlanner` (Gemini CU) and `ChatCompletionsPlanner` (OpenAI-compatible providers).
- Memory: preferences/rules (tier 1), SQLite episodic (tier 2), approval-gated self-curated (tier 3).
- Vault: DPAPI at rest, capability tokens, consent, redaction, no-value audit log, credential-like keys refused.
- Voice owner gate wired into the mic path, with enrollment from past `user_*.wav` when available.
- Removed the placeholder tier orchestrator from the Live tool path: Live now executes the exact tool requested.

## Known bugs fixed from debug runs

- Placeholder tier orchestrator returned `"Browser action executed (placeholder)"` for real tool calls (Paint never opened, drags never happened). Fixed by direct harness execution.
- Unsaved-close force-kill without consent. Fixed with a pending-confirmation gate.
- Repeated tool calls against an unchanged screen. Fixed with ledger + action families.
- Success claims after `[WARN]`/failure. Fixed with `[VERIFY]`/`error` and reply correction.
- Duplicate/paraphrased replies. Mitigated by suppression rules.
- `0x0` screenshot telemetry. Fixed.
- Startup `TypeError: SkillKnowledgeStore(custom_dir=...)`. Fixed (`user_dir=`).
- `ScreenAwarenessEngine.capture` type error. Fixed (`latest()` + `ScreenSnapshot` routing).

## Provider status (as of 2026-12-11)

Keys live in `.env` under `VOICE_API_KEY`, `COMPUTER_USE_API_KEY`, `GROQ`, `NVIDIA`, `OPEN_ROUTER`, `OPEN_CODE`. Never print key values.

| Provider | Status |
|---|---|
| Gemini | Models exist (50), including `gemini-2.5-computer-use-preview-10-2025`, `gemini-4-hydrogen/neon/argon/carbon`. CU calls hit **429 quota** / **503 high demand**. |
| NVIDIA | Key valid (33 models). VL/omni models return **503 content safety screening unavailable**. `nemotron-3.5-lightning` is text-only. |
| OpenRouter | Key valid, `$10` limit, `$0` usage, **no purchased credits** (paid models 402). Free vision models were **503/429/empty** when tested. |
| OpenCode | Endpoint works (117 models), balance empty (402); free vision model hit **429 free usage limit**. |
| Groq | Key valid (10 models), **no GUI vision model**; useful for text/STT only. |

Best CU model when quota is available: `gemini-2.5-computer-use-preview-10-2025`. UI-TARS (`bytedance/ui-tars-1.5-7b`) is a GUI-specialized OpenRouter option once credits exist.

## Pending phases

| # | Phase | Status |
|---|---|---|
| 5 | Live task integration (`start_task`, `task_status`, `resume_task`, `cancel_task`) | pending |
| 6 | Postcondition contracts per tool | pending |
| 7 | WinEvent-driven world state freshness | pending |
| 8 | Grounding unification (browser DOM refs first) | partial |
| 9 | Memory retrieval in the planner | pending |
| 10 | Vault CLI + per-session unlock/consent UX | pending |
| 11 | Guardrail policy layer (NeMo Guardrails / Presidio) | pending |
| 12 | Log/artifact redaction | pending |
| 13 | Adversarial security tests (prompt injection, exfiltration) | pending |
| 14 | Live voice-lock validation | pending (no WAVs on disk) |
| 15 | Replay/eval harness with per-scenario pass rate | pending |

## Suggested next steps

1. Add `include_image=False` to `ChatCompletionsPlanner` and feed it `WorldStateTracker.planner_context()`, so a **text-only thinking model** can plan window/tab/form/file tasks when no vision CU model is available.
2. Wire `TaskLoop` into `GeminiLiveAgent` with task tools and a registry (phase 5).
3. Add machine-checkable postconditions (phase 6): window exists/gone, URL, focused control, pixel region, file exists.
4. Add the vault CLI and a real consent prompt (phase 10).
5. Grow the simulated Paint E2E into the replay harness (phase 15).

## Rules for the next session

- Read `AGENTS.md`, `.agents/skills/fifi-dev/SKILL.md`, `DECISIONS.md`, and `STATUS_AND_ROADMAP.md` before coding.
- Never print or commit API keys. Never hardcode secrets.
- Treat uncommitted changes you did not make as user work; inspect before overwriting.
- One change at a time, keep `verify.py` green, and don't let placeholder code sit in the live path.
- A real desktop E2E takes over the user's mouse/keyboard; only run it with explicit consent.
