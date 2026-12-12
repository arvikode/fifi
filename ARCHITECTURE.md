# Fifi Architecture & Workflow

Fifi is a cloud-first hands-free desktop voice agent for Windows. Gemini Live handles voice,
vision, and conversation; the local process handles capture, UI automation, world state, memory,
and safety.

## 1. Roles

| Layer | Owns | Must not do |
|---|---|---|
| **Gemini Live** (conversation front-end) | Intent capture, speaking, barge-in, relaying Planner questions verbatim | Output coordinates, choose tools, claim success |
| **Planner** (Computer Use LLM) | Task session state, decomposition, tier/tool choice, evidence-based re-planning, asking the user | Touch the desktop directly, speak to the user |
| **Executor** (`PlanExecutor` + `FifiHarness`) | Deterministic execution, preconditions, postcondition verification, retries, loop guard | Invent success, ignore `[WARN]` |
| **Backends** | CUA/UIA bridge, Playwright MCP, Windows MCP, Computer Use provider | Decide intent |
| **World state** | What is on screen: windows, tabs, dialogs, focused control | Act |
| **Memory** | Preferences, episodes, self-curated facts | Store credentials |
| **PII vault** | Encrypted values + capability tokens | Reveal values to the model |

## 2. Architecture

```
                         ┌──────────────────────────────────────────┐
  user speech  ────────► │  GEMINI LIVE  (conversation front-end)    │
  user answers ◄──────── │  intent, tone, barge-in, relay           │
                         └───────┬───────────────────────▲──────────┘
                                 │ intent + context       │ question / result
                                 ▼                        │
                         ┌──────────────────────────────────────────┐
                         │  PLANNER  (Computer Use LLM)             │
                         │  task session, plan, tool/tier choice    │
                         │  verify evidence, re-plan, ask user      │
                         └───────┬───────────────────────▲──────────┘
                                 │ next step(s)           │ evidence
                                 ▼                        │
                         ┌──────────────────────────────────────────┐
                         │  EXECUTOR  (TaskLoop + FifiHarness)      │
                         │  preconditions, run, postconditions      │
                         │  idempotency ledger, step budget         │
                         └───┬──────────┬──────────┬──────────┬─────┘
                             ▼          ▼          ▼          ▼
                          CUA/UIA   Playwright   Windows    Computer Use
                          bridge      MCP          MCP        provider

  side systems: WorldStateTracker · WinEventWatcher · ActionLedger · Memory (3 tiers) · PII Vault
                ScreenAwarenessEngine · VoiceOwnerGate · SessionRecorder · TaskManager · Guardrail
```

## 3. Task lifecycle

```
IDLE
  │ start_task(intent, context)
  ▼
PLANNING ──► RUNNING ──► VERIFYING ──► (ok)  ──► next step / DONE
  ▲             ▲            │
  │             │            └─(fail)─► REPLANNING
  │             └──────────────────────────┘
  │
  ├── needs_user ──► WAITING_FOR_USER ──(answer)──► RUNNING
  ├── cancel (barge-in) ─────────────────────────► CANCELLED
  └── budget exhausted ──────────────────────────► FAILED
```

Implemented in `src/fifi/core/task_loop.py` as `TaskLoop` with `Planner` / `StepExecutor`
protocols, `max_steps`, `max_replans`, `resume(user_answer)`, and `cancel()`.

## 4. Data contracts

```python
ActionStep    = {tool, args, expect, max_attempts}
StepEvidence  = {step, ok, output, world_summary, attempts}
PlannerDecision = steps | needs_user | done | failed | cancelled
                  + {summary, question, options}
TaskEvent     = {task_id, state, summary, question, options, verified_steps}
```

`expect` is a machine-checkable postcondition (`"mspaint window gone"`, `"pixels changed near
(400,500)"`, `"focused control is Subject"`), not prose. The Executor verifies it; the Planner never
declares success on its own.

## 5. Workflows

### Draw a dog

```
Live: intent "draw a dog" ──► Planner
Planner: [focus Paint, clear canvas, draw body, draw head, draw legs]
Executor: draw body (one multi-stroke drag_screen path) → capture → pixel diff
Planner: sees diff → "body ok, head too low" → new step for head
...
Planner: done ──► Live: "Dog drawn and verified."
```

### Close Paint

```
Live: intent "close Paint" ──► Planner
Planner: [close(mspaint)]
Executor: close → verify no mspaint window → fail: save dialog
Planner: needs_user "Save, discard, or cancel?"
Live: speaks it ──► user: "discard"
Planner: [click Don't save, close(mspaint)]
Executor: verify gone ──► done
```

## 6. World state and loop safety

- `WorldStateTracker` (`src/fifi/core/world_state.py`) keeps the foreground window, background
  windows, Chrome tabs, dialogs, focused control, and an indexed graph of actionable UIA elements
  (role, name, automation id, bounds, invokable) with a generation stamp per window and a stable
  `fingerprint()`.
- `planner_context()` renders that graph for the Computer Use planner, so a planner can reference
  an element by name instead of guessing coordinates.
- `click_screen` resolves the label in the element graph first and uses the element's real bounds;
  UIA invoke is preferred, cursor coordinates are the fallback.
- `ActionLedger` blocks an identical tool + arguments against unchanged state.
- The action-family guard blocks a third attempt of the same tool + target with unchanged state.
- `click_screen` is element-first: it tries a UIA invoke by label (no cursor) and verifies the
  screen changed. Cursor coordinates are the fallback, used immediately after two unverified
  invokes for that label.
- Failed outcomes carry `[VERIFY]` and `error` back to the model; success-claiming replies are
  corrected to an honest failure.
- A pending force-close requires explicit user confirmation.

## 7. Current implementation status

| Piece | Status |
|---|---|
| Live conversational front-end | Implemented (`GeminiLiveAgent`) |
| Direct harness execution | Implemented (the placeholder tier orchestrator no longer intercepts calls) |
| World state graph | Implemented, with WinEvent invalidation and polling fallback |
| Action ledger / family guard | Implemented |
| Element-first clicks (UIA invoke -> cursor fallback) | Implemented |
| Indexed element graph (UIA nodes, generation stamps, lookup) | Implemented |
| `TaskLoop` state machine | Implemented and tested (`src/fifi/core/task_loop.py`) |
| `HarnessStepExecutor` | Implemented (`src/fifi/tools/fifi_harness.py`) |
| CU Planner adapter | Implemented (`ComputerUsePlanner` / `ChatCompletionsPlanner`) |
| Live `start_task` / `resume_task` tools | Implemented (`TaskManager` + harness task tools) |
| WinEvent-driven world state | Implemented (`src/fifi/core/winevent.py`) |
| Postcondition contracts | Implemented (`src/fifi/core/postconditions.py`) |
| Guardrails / log redaction | Implemented (`guardrails.py`, `redaction.py`) |
| Vault CLI / session consent | Implemented (`fifi vault ...`, `SessionConsent`) |
| Replay/eval harness | Implemented (`fifi eval`, `evals/scenarios/`) |

## 8. Testing

`verify.py` runs `ruff`, `mypy --strict`, and offscreen `pytest`.

- `tests/test_task_loop.py` includes a simulated end-to-end Paint task: open → clear → draw two
  dog components → save → close (save prompt) → `needs_user` → resume `"discard"` → reopen. It
  asserts the final state and that a failed step is never repeated with identical arguments.
- A real desktop end-to-end run requires driving the live Windows desktop and API budget. Use
  `launch_fifi_debug.bat` and review
  `%LOCALAPPDATA%\fifi\logs\recordings\<session>\events.jsonl`. For labeled clicks, filter
  `grounding_debug` entries and group by `trace_id` to see DOM/UIA/world-graph lookup results,
  coordinate selection/refinement, click coordinates, and post-click state verification.
