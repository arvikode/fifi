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
  4. **Multi-turn Computer Use:** `execute_task_multi_turn()` captures a fresh screenshot and
     calls `plan_action()` for each turn, passing prior action context to the shared
     `gemini-4-live` model through its Live WebSocket API.

- **Why:** Gemini Live transcribes reliably but was not converting speech to proper actions
  because it bypassed the tier router entirely. Wiring the orchestrator into the Live agent gives
  structured tier selection, automatic fallback, and visual verification on every action.

## 12. Task loop in Live, verifiable contracts, and the shared planner model

- **Decision (2026-12-11, completing roadmap phases 5-15):**
  1. **Planner shares the Live model.** `computer_use.model` defaults to `gemini-4-live`, so the
     Computer Use planner and the Live conversation use the same model for now. The planner uses
     Gemini Live's `BidiGenerateContent` WebSocket with a function call, not `generateContent`.
     `ComputerUsePlanner` and `ChatCompletionsPlanner` stay behind the `Planner` protocol, and a
     dedicated Computer Use model can be configured later.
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

## 13. Debug artifacts use a stable local data directory

- **Decision (2026-12-11):** Store the rolling session log at
  `%LOCALAPPDATA%\fifi\logs\fifi_session.log` and debug recordings under
  `%LOCALAPPDATA%\fifi\logs\recordings`, rather than paths relative to the process working
  directory. Log the session-log path at startup.
- **Why:** Launching the debug batch file from different checkouts made run artifacts difficult
  to locate. A stable per-user path makes logs and recordings discoverable without depending on
  which checkout launched Fifi, and follows the project storage constraint.

## 14. Debug target-grounding decisions as structured events
- **Decision (2026-12-11):** When debug recording is enabled, emit redacted `grounding_debug`
  events correlated by a per-attempt trace ID. Record the DOM and world-graph matches, UIA
  invocation result, coordinate-refinement methods/errors, actual screen coordinates, click
  return value, foreground change, pixel diff, and final verification result. UIA tree scans
  and Flash refinement report caught errors instead of making them indistinguishable from an
  ordinary “no match.”
- **Why:** The reproduced Gmail “Chat” click reached the correct application and had no visible
  effect, but prior telemetry did not establish whether semantic lookup failed, invocation failed,
  or a coordinate guess missed. These events identify the failed stage without logging full DOM
  or accessibility trees.

## 15. Live planner loop guard and console-safe diagnostics
- **Decision (2026-12-11):** Use the Live WebSocket for `gemini-4-live` planner turns. Log each
  planned action type and normalized click coordinates without logging typed text. Stop the task
  before executing an identical `click_screen` step when the preceding identical click succeeded;
  read-only screen inspections do not reset this check. Report that the target state is unconfirmed
  rather than claiming the task succeeded. Escape characters that the active Windows console
  encoding cannot represent while preserving the original UTF-8 session log.
- **Why:** The live Gmail “Chat” run reached the planner but exhausted its 24-step budget after
  repeatedly selecting the same sidebar control. World-graph matching and a UIA visible-change
  signal show the click was attempted, but pixel changes alone do not prove navigation. The same
  run's `UnicodeEncodeError` disconnected the voice session, so logging must not propagate console
  encoding failures into runtime control.

## 16. Enforce browser focus at action execution
- **Decision (2026-12-11):** Gmail planner actions other than explicit window-control steps carry
  the configured browser as a required foreground process. `HarnessStepExecutor` checks the
  foreground immediately before execution, asks the harness to open the browser if focus changed,
  and skips the planned action unless foreground ownership is confirmed.
- **Why:** Planner-time focus checks left a race between receiving a plan and executing its click;
  one direct run planned with Chrome active but observed GitHub foreground after the action. The
  guard and both refocus-success/refocus-failure paths have focused tests. End-to-end Gmail Chat
  navigation remains unconfirmed.
- **Validation note:** The guarded run at
  `%LOCALAPPDATA%\fifi\logs\recordings\planner-validation\20261211_222713_884` still did not reach
  Chat. The trace exposed a `Back from sign in` UIA control while Chrome was foreground and
  Playwright grounding was inactive. A later desktop capture showed Chrome's profile chooser with
  multiple profiles; the user must choose the intended account before Gmail automation continues.

## 17. Replan on ungrounded targets instead of guessing
- **Decision:** Normalize target and control text into meaningful tokens, reject incidental
  substring matches and tied candidates, and refuse coordinate fallback when the active window has
  accessible controls but none matches the requested target. Return the visible control names and
  current screenshot as failed evidence for replanning. The Computer Use prompt also requires
  reasoning from observed state, treating unexpected prerequisites as state to resolve or ask
  about, and verifying the requested result before completion.
- **Why:** The live trace showed the requested Gmail Chat target loosely matching the unrelated
  `Back from sign in` UIA control, after which coordinate fallback still clicked. Generic grounding
  and evidence feedback prevent that false match without encoding profile dialogs or navigation
  rules for individual apps.
- **Follow-up:** If the planner makes another ungrounded click request while the same accessible
  controls are still present, pause and ask the user instead of trying additional coordinates. The
  last live trace showed two refused targets followed by a Gemini timeout; this pause is unit-tested,
  but the timed-out run did not exercise it.
- **Browser attachment finding (2026-12-12):** Chrome is showing its profile chooser, but the
  existing process has no CDP port and the Playwright extension is not installed. Playwright MCP
  therefore starts/observes its separate managed profile (`about:blank`) rather than the visible
  user's browser. Do not treat that page context as the user's Chrome state. The user must choose
  one of the visible profiles; browser-extension installation also requires user approval.
- **Visible-choice handling (2026-12-12):** Supply a freshly refreshed foreground UIA/accessibility
  observation together with the desktop screenshot to the planner. Include Playwright state only
  when its session is already active, and explicitly distinguish it from the visible browser.
  Support a structured `ask_user` planner outcome with visible options for choices requiring user
  preference or authorization. The model must not choose an account/profile on the user's behalf.
- **Live check:** `gemini-4-live` observed the current desktop and returned `ask_user`, requesting
  the desired Chrome profile before navigating to Gmail Chat. It returned an open-ended question
  rather than enumerated profile options; no click or profile selection was performed.

## 18. Visually ground browser clicks and verify completion claims
- **Decision (2026-12-12):** When a labeled click targets a browser page but no semantic page
  element matches, use the existing screenshot vision refiner to locate the target before clicking,
  even if the browser exposes no page controls through UIA. Keep refusing the click when the
  visual refiner cannot identify it. If a planner claims completion before any successful step,
  inspect a fresh screen before accepting the claim.
- **Why:** In Gmail, UIA exposed only Chrome frame controls (or no page controls), while Playwright
  was detached from the user's visible profile. Gemini Live also returned misplaced coordinates
  and once claimed Inbox was already open while the screenshot showed Chat. These changes let the
  harness ground a current visible target without embedding Gmail/profile-specific rules and
  prevent immediate completion claims from skipping screen verification.
- **Live validation:** After the user selected the Aravind profile, a `TaskLoop` run opened Gmail
  Chat from Inbox. The final screenshot showed Chat Home at `/mail/u/0/chat/home`; the artifact is
  `%LOCALAPPDATA%\fifi\logs\recordings\planner-validation\aravind-gmail-chat-final.jpg`.

## 19. Fail closed on unclear user intent
- **Decision (2026-12-14):** Every mutating Live tool call and task-planner action must include an
  understood-intent restatement and an integer confidence score from 0 to 100. A shared gate uses
  `computer_use.intent_confidence_threshold` (default 0.80); missing/invalid confidence or a score
  below threshold returns a clarification instead of executing. The Live path blocks subsequent
  tool calls until a new user utterance arrives. Read-only screen inspection and task-status calls
  remain available without this threshold.
- **Why:** Voice tool calls execute directly through `FifiHarness`; the existing tier-router
  confidence threshold does not protect that path. The task planner also previously accepted its
  first action without an explicit intent-confidence check. Enforce the gate at both actual action
  boundaries, rather than relying only on prompt instructions.
- **Limitation:** Model confidence is self-reported and not calibrated. The restatement and
  threshold create a fail-closed signal for declared uncertainty, not a guarantee of
  understanding. Existing screenshot/UIA grounding and post-action verification remain necessary.
- **Validation:** Added coverage for low/missing confidence, clarification lockout, and new-turn
  unlock in Live, Gemini planner, and chat-completions planner paths; `verify.py` passes.

## 20. Treat requested navigation as authorized
- **Decision (2026-12-14):** A clearly named, ordinary destination and the navigation needed to
  reach it are already authorized by the task. The planner must not ask again before opening or
  inspecting that destination. It still asks for missing account/profile choices, authentication,
  confirmation-required actions, or unclear intent.
- **Why:** A live Gmail Chat task paused to ask whether it should navigate to Gmail, although the
  task explicitly requested Gmail Chat. This added a redundant approval barrier after the user had
  already specified the destination.
- **Validation:** Planner prompt coverage verifies the authorization rule; the live Gmail Chat
  retry remains pending a fresh run against the user's selected profile.

## 21. Inspect after the final action before accepting completion
- **Decision (2026-12-14):** A planner completion is accepted only after the latest executor step
  is a successful `inspect_screen`. If the planner claims completion after any other step, the
  task loop performs a fresh inspection and replans before it can return `done`. Gmail Chat tasks
  also use the active Gmail window title as a semantic postcondition: an Inbox title triggers a
  grounded click on the visible Chat label, while another application triggers navigation to Gmail.
- **Why:** A live Gmail Chat retry reported `done` after browser actions while an independent
  screenshot still showed Gmail Inbox. The existing check required an inspection only before any
  successful step, so an earlier inspection could incorrectly authorize later completion. A later
  retry also reported `done` after one inspection while Gmail Inbox remained active, showing that
  model-only visual interpretation was insufficient for this explicit page transition.
- **Validation:** Regression tests cover post-action inspection, Gmail Inbox vs. Chat page titles,
  opening Gmail from another foreground window, and pauses for profile/auth screens.

## 22. Honor explicitly named account/profile choices
- **Decision (2026-12-14):** If the task or a user's answer names one of the visible account,
  profile, or identity options, the planner may select only that exact option. Ask for clarification
  only when the named option is absent or ambiguous; never infer a different choice. If the model
  asks only where that explicitly named option is, the planner attempts a normal grounded click;
  the harness still refuses the action when UIA/visual grounding cannot verify a target.
- **Why:** A live task explicitly named the previously user-selected Aravind Chrome profile, but
  Gemini still asked the user to select or confirm its location while the profile tile was visibly
  labeled, even after the prompt was clarified. The prompt's blanket rule to ask whenever multiple
  profiles appeared contradicted the user's already explicit selection, and model-only text
  recognition was not reliable enough to resume.
- **Validation:** Regression tests cover the exact named-option recovery and the unmatched-option
  fail-closed case. The live profile selection then opened Gmail Inbox, but the model next asked
  about opening a new tab with self-reported intent confidence 30/100. When an explicitly requested
  Gmail Chat task is already on Gmail Inbox, Fifi now grounds the visible Chat navigation directly
  through the existing harness before asking the model for another plan.

## 23. Use the visible Gmail Inbox state to route a direct Chat request
- **Decision (2026-12-14):** For an explicit Gmail Chat request, if the active window title confirms
  Gmail but not Chat, create a labeled `click_screen` step for `Chat` before invoking the planner.
  The existing harness must still ground the label through UIA or visual refinement and refuse the
  click if it cannot verify the target.
- **Why:** After the user-authorized profile was selected, Gmail Inbox opened successfully, but
  Gemini proposed opening a new tab and returned 30/100 intent confidence for the clear
  "Open Chat in Gmail" request. The planner's uncertainty gate correctly stopped that model
  action, but it should not prevent a deterministic, state-grounded route already explicit in the
  task and visible page.
- **Validation:** Added a regression test proving the Inbox state produces the grounded Chat step
  without accepting or executing the low-confidence model action. Live Chat navigation remains
  unconfirmed.

## 24. Distinguish Gmail Chat content from a generic Gmail window title
- **Decision (2026-12-14):** Do not infer Gmail Inbox from a generic Gmail browser title. Use the
  main accessible web document as a semantic Chat postcondition, and exclude whole `Document`
  controls from actionable CUA click matches. If the Chat page state is unknown, let the planner
  inspect the screen rather than forcing a sidebar click.
- **Why:** A live task was already on Gmail Chat Home, but the window title remained `Gmail -
  Google Chrome`. The planner treated that title as Inbox. CUA matched the actionable `Chat
  content` document before the sidebar hyperlink and clicked its center; the recorded screenshot
  diff was 0.0, so Fifi paused for a retry even though Chat was already open.
- **Validation:** Regression tests distinguish the sidebar hyperlink from an invokable whole-page
  document and require a main-viewport `Chat content` document to confirm the active view. A live
  retry returned `DONE` with `semantic_chat_active=True` and no actions, confirming the existing
  Chat page without clicking again. A new live Inbox-to-Chat click has not been exercised.

## 25. Add a direct-to-planner debug overlay (`Fifi Planner Debug`)
- **Decision (2026-12-14):** Provide a dedicated floating overlay (`PlannerDebugWindow`, runnable
  standalone via `fifi planner-debug` / `launch_fifi_planner_debug.bat` or alongside Fifi via
  `fifi run --planner-debug` / tray toggle) that submits typed user instructions directly to
  `TaskManager.submit_input()` without microphone capture, STT, or TTS. Instrument `TaskLoop`,
  `TaskManager`, `ComputerUsePlanner`, `ChatCompletionsPlanner`, `GeminiComputerUseProvider`, and
  `HarnessStepExecutor` with `PlannerTraceEvent` telemetry, exposed through a `Short | Long` view
  toggle (including inline clickable input and post-action screenshot thumbnails) and a local IPC
  pipe (`fifi-planner-debug-trace`).
- **Why:** Separating Live voice I/O from the planner-harness boundary lets us inspect exact
  screenshots, prompts, model thinking/intent metadata, raw responses, and `[VERIFIED]`/`[VERIFY]`
  harness outcomes turn by turn, and allows external or human-driven planners to drive `FifiHarness`
  while observing live visual feedback. Unlike `OverlayWindow`, `PlannerDebugWindow` omits
  `WindowDoesNotAcceptFocus` so keyboard typing works directly, while retaining capture exclusion
  (`WDA_EXCLUDEFROMCAPTURE` + `register_own_hwnd`).
- **Validation:** Covered by `tests/test_planner_debug.py` (`verify.py` offscreen pytest + `ruff` +
  `mypy --strict`).

## 26. Harden planner-harness label contracts and Windows UIA/input verification
- **Decision (2026-12-14):** Fix eight planner-harness reliability gaps surfaced during direct
  Action Planner testing against `FifiHarness`:
  1. Add `target_label` to the Live `plan_action` schema, `ComputerUseResult`, `ComputerUsePlanner._to_step`
     (including `type_text`), and `ChatCompletionsPlanner` (`_ACTION_PROMPT` / `parse_planner_reply`)
     instead of forwarding prose `intent` sentences or omitting typing field labels.
  2. Check `SendInput` return counts in `send_unicode_text()` and `send_desktop_hotkey()`, add a UIA
     `ValuePattern` fallback/read-back guard on focused desktop controls in `type_text`, and warn on
     unverified no-coordinate empty-pixel typing.
  3. Scope the `ny < 105` top-bar filter in `_find_uia_target_norm_xy` and `CuaDriverBridge.find_element`
     to browser windows only, index `ToolBarControl` children in `_collect_uia_elements`, and allow
     visual/CUA grounding fallback in non-browser apps that expose only frame buttons.
  4. Retry `CuaDriverBridge.inspect_window_tree` unfiltered when a `query` returns empty markdown,
     and exclude `Cua.AgentCursorOverlay*` helper windows from `list_visible_windows` /
     `_default_list_windows`.
  5. Prefer `ExpandCollapsePattern.Expand()` for `MenuItemControl` / `ComboBoxControl` in
     `_activate_uia_control`, preserve apostrophes in `_control_name_variants`, pass foreground
     `hwnd` to `click_desktop_control`, and use regional diffs (`jpegs_region_diff`) when checking
     UIA-invoked clicks so unrelated background animation does not certify a missed click.
  6. Add `list_matching_windows` + `close_window_by_hwnd` fallback in `close_desktop_app` when
     `tasklist` misses/times out, add `os.startfile` / `shell:AppsFolder` fallback in
     `open_desktop_app`, and fix `F1`-`F12` + chord syntax in `send_desktop_hotkey`.
- **Why:** Direct step-by-step execution against Notepad and UIA/CUA paths showed `type_text`
  claiming `[VERIFIED]` on an empty editor, `window_control(close)` missing visible windows,
  `Don't Save` modal buttons failing apostrophe matching, `MenuItem` UIA invokes being
  certified by background pixels, and desktop menus above `ny=105` being filtered out.
- **Validation:** Covered by `tests/test_harness_fixes.py`, live Win32/UIA Notepad workflow,
  `fifi eval` replay, and `verify.py`.

## 27. Expose `FifiHarness` directly as a model-independent MCP server (`fifi mcp`)
- **Decision (2026-12-14):** Add `fifi.mcp_server.FifiHarnessMCPServer` (on `mcp.server.mcpserver.MCPServer`),
  CLI command `fifi mcp` (`stdio` and `streamable-http` transports, plus `--print-config`,
  `--no-playwright`, `--no-trace`), and a workspace plugin bundle at
  `.agents/plugins/fifi-harness/` (`plugin.json`, `mcp_config.json`, `skills/fifi-harness-mcp/`).
- **Why:** Fifi separates the planner (`ComputerUsePlanner`, `ChatCompletionsPlanner`, or any
  external AI coding/desktop agent) from the OS execution boundary (`FifiHarness`). Exposing
  `FifiHarness` directly over standard MCP returns both verified tool text and live JPEG
  `ImageContent` frames to any MCP client (and streams calls to `fifi-planner-debug-trace` via
  named pipe even without Qt in headless server mode) without duplicating tool schemas or touching
  voice I/O. Also fixed `SetCursorPos()` unchecked return values on Win32 mouse click/drag helpers
  and added `"mspaint"` -> `"paint"` Store query mapping in `apps.py`.
  Also added `.agents/plugins/fifi-harness/scripts/launch_mcp.cmd` invoked via `cmd.exe /d /c`
  in `mcp_config.json` because Antigravity spawns plugin MCP servers with `cwd = pluginRoot`,
  where relative `.venv\Scripts\python.exe` would otherwise fail to resolve.
- **Validation:** Covered by `tests/test_fifi_mcp.py` (including real `mcp.client.stdio` subprocess
  roundtrip returning `TextContent` + `ImageContent`, `streamable_http_app()`, CLI config output,
  plugin `cwd = pluginRoot` launcher verification, and `verify.py`).

## 28. Delegate coding slices and architecture reviews to OpenCode free max-reasoning models
- **Decision (2026-12-14):** Add repo-level `opencode.json` (`fifi-harness` MCP configured with
  `"protocol": "2026-07-28"` for `mcp` SDK 2.3.0 / OpenCode v2.5.1 compatibility), `--client
  opencode` on `fifi mcp --print-config`, and `.agents/skills/opencode-delegate/` (`SKILL.md` +
  `scripts/delegate.py`) routing bounded coding (`--mode build --auto`) and read-only architecture
  reviews (`--mode plan`) through OpenCode's free max-reasoning chain
  (`opencode/muse-ember-1.1-free#max` -> `opencode/deepseek-v4.1-flash-free#max` ->
  `opencode/nemotron-3.5-super-vl-free#xhigh` -> `opencode/subq-savant-1.4-free#max`).
- **Why:** Keeps planning, invariant ownership, diff review, and `verify.py` verification cleanly in
  Antigravity while offloading bulk implementation and second-opinion design critiques to zero-cost
  OpenCode models; also exposes all 13 `fifi-harness` tools directly to OpenCode Desktop on the
  live desktop session. Passing empty `stdin` (`DEVNULL`) and `--standalone --archived` avoids
  Windows CLI hangs and keeps interactive session history clean.
- **Validation:** Verified `opencode-cli.exe mcp list` (`fifi-harness  connected` with 13 tools),
  `tests/test_fifi_mcp.py` (`--client opencode`), live `delegate.py` architecture review on
  `opencode/muse-ember-1.1-free#max`, `ruff`/`mypy` on `delegate.py`, and `verify.py`.

## 29. Fix live Paint/canvas grounding, focus-lock, and postcondition poisoning
- **Decision (2026-12-14):** Address four gaps surfaced while driving MS Paint live via MCP:
  1. Strip appended harness metadata (`WORLD STATE:`, `RELEVANT PAST EPISODES:`, etc.) in
     `postconditions.strip_harness_context()` before scanning `_HARD_FAILURE_MARKERS` in both
     `check_postcondition()` and `_looks_like_failure()` so historical `[failed]` episodes do not
     self-poison subsequent `inspect_screen` outcomes.
  2. Scope `WorldStateTracker.resolve_element()` strictly to foreground `hwnd` elements when a
     foreground window is tracked so background IDE/desktop elements cannot hijack UIA resolution.
  3. Add optional `app_name` foreground-lock validation (`_ensure_foreground_target` using
     `_APP_ALIASES` + `focus_window_reliable`) across `click_screen`, `drag_screen`,
     `scroll_screen`, `type_text`, and `press_hotkey`, and add `coordinate_only` support on
     `click_screen` (plus Paint canvas keyword passthrough and local `jpegs_region_diff` checks)
     so canvas tools/fills work without false UIA refusals or stale-action blocks.
  4. Increase `drag_screen` batch limit (`_MAX_DRAG_SEGMENTS = 36`) with accurate truncation
     reporting, scale `_perform_win32_mouse_drag()` steps by pixel distance, and include normalized
     `@norm(x, y)` coordinates in `inspect_screen(query=...)` `QUERY MATCHES:`.
- **Why:** Direct MS Paint sketching + filling via `fifi-harness` revealed focus drift between LLM
  turns onto Antigravity, UIA semantic gating rejecting Paint canvas clicks, `inspect_screen`
  reporting `[VERIFY: postcondition failed]` from `RELEVANT PAST EPISODES`, and silent `[:12]`
  stroke clipping in `drag_screen`.
- **Validation:** Covered by `tests/test_harness_fixes.py` (5 new tests drafted via
  `opencode-delegate`), live MS Paint dog sketching via `fifi-harness`, and `verify.py`.

## 30. Unify Voice/Planner `.env` model selection and planner-harness parity
- **Decision (2026-12-14):** Add simple `.env` overrides in `FifiConfig.load()` (`VOICE_MODEL`,
  `VOICE_VISION_MODEL`, `VOICE_NAME`, `PLANNER_PROVIDER`, `PLANNER_MODEL`, `PLANNER_BASE_URL`,
  `PLANNER_API_KEY`, reusing `_parse_dotenv()` / `_read_env_setting()` with provider prefix
  auto-inference for `opencode/` and `ollama/` and strict non-Gemini key isolation so `GEMINI_API_KEY`
  is never sent to non-Gemini endpoints), fix `_init_computer_use()` + `_build_task_manager()` in
  `app.py` to honor configured `model`, `base_url`, and keyless local/OpenCode endpoints, and bring
  full `FifiHarness` parity (`path`, `coordinate_only`, `app_name` focus-lock, `inspect`,
  `window_control`, shared `PLANNER_HARNESS_INSTRUCTIONS`, and `_VisualPlannerBase` Gmail/completion
  guards) to BOTH `GeminiComputerUseProvider`/`ComputerUsePlanner` and `ChatCompletionsPlanner`.
- **Why:** Earlier, only direct `GeminiLiveAgent` / `fifi mcp` callers could pass `drag_screen(path)`,
  `coordinate_only`, `app_name`, `inspect_screen(query)`, or `window_control`, while `_build_task_manager`
  hardcoded preset models, dropped `base_url`/`opencode`/`ollama` setups when `api_key` was empty,
  and skipped `ComputerUsePlanner` policy guards in `ChatCompletionsPlanner`.
- **Validation:** Covered by `tests/test_unified_planner.py` and `verify.py`.

## 31. Paint canvas grounding, Win32 absolute mouse precision, and focus cleanup
- **Decision (2026-12-14):** Harden MS Paint canvas and Ribbon interactions in `fifi_harness.py`,
  `world_state.py`, `cu_planner.py`, `task_loop.py`, `computer_use_gemini.py`, and
  `src/fifi/skills/paint.md`:
  1. Index Paint's UIA `GroupControl` (`AutomationId=="image"`) as `role="canvas"`, expose
     `PAINT CANVAS BOUNDS (norm [0..1000])`, prioritize non-chrome tools/swatches (`<= 36`
     elements with `@norm(nx, ny)` viewport coordinates and `color`/`colour` spelling synonyms),
     and surface `QUERY MATCHES:` immediately after `VIEWPORT RIGHT NOW:`.
  2. Parse chained `->`/`;` polylines safely via `_opt_coord`, track `_visual_epoch` across
     `ActionLedger` to permit repeated tool/color switches (`Fill -> Pencil -> Fill`), allow
     distinct `coordinate_only` canvas clicks in `TaskLoop._repeats_successful_click()`, auto-promote
     canvas clicks (`190 <= y <= 945`) while protecting Paint's top Ribbon band (`y < 230`),
     detect active Paint toggles/swatches cleanly via `_uia_control_is_active()` + `45`-norm diff,
     use `MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` in Win32 mouse drag
     and click helpers, and re-focus Paint's HWND before canvas clicks to clear Ribbon
     `Pop-upHost` focus.
- **Why:** Live MS Paint runs with `gemini-4-live` uncovered coordinate overshoot from Windows
  pointer acceleration, canvas clicks blocked as UIA/duplicate misses, raw pixel leaks instead of
  `@norm`, UIA swatch invokes leaving `Pop-upHost` focused so the next Fill click missed, and
  stateless prompt clipping.
- **Validation:** Verified Fill-click isolation (`probe_paint_fill.py`: solid Red fill on click #1
  with zero `[WARN]`), `tests/test_unified_planner.py`, `tests/test_harness_fixes.py`, and
  `verify.py`.

## 32. Stateful task planner memory and OpenCode CLI `--session` bridge (over LangGraph)
- **Decision (2026-12-14):** Keep `TaskLoop` / `TaskManager` as Fifi's deterministic state machine
  rather than adding `langgraph`/`langchain-core`, and solve stateless planner amnesia directly
  inside `cu_planner.py` and `app.py`:
  1. Add deterministic `TRACKED STATE` extraction (`_summarize_tracked_state` tracking active Paint
     tool/color, drag segments, fills, and a Fill-before-drag warning), full chronological
     `PREVIOUS STEPS` summaries beyond 5 turns, and a model-maintained `"plan"` scratchpad
     (`PLANNER SCRATCHPAD`).
  2. Add rolling multi-turn `messages` history (`_conversation_turns`, text digests + prior raw
     assistant JSON, keeping only the live screenshot as base64 image) and raise OpenAI-compatible
     `max_tokens` from `2048` to `8192` so high-reasoning endpoints do not truncate thinking.
  3. Add `find_opencode_cli()`, `OpenCodeSessionCompleter`, and `build_opencode_complete_fn()`
     (wired in `app.py` when `provider == "opencode"` without custom `base_url`), driving
     `opencode-cli.exe run --standalone --archived -m <model> --format json --thinking --session`
     with `-f <frame>` stored temporarily under `%LOCALAPPDATA%\fifi\cache\opencode_planner\`
     and external MCP servers disabled via `OPENCODE_CONFIG_CONTENT`. Set `.env` default planner
     to `PLANNER_PROVIDER=opencode`, `PLANNER_MODEL=opencode/muse-ember-1.1-free#max` (keeping
     `VOICE_MODEL=gemini-4-live`).
- **Why:** Probing OpenCode Zen raw `httpx` endpoints hit `429 FreeUsageLimitError` on free
  models, while `opencode-cli.exe` executes free high-reasoning vision models with persistent
  `--session` memory and zero token cost. `TaskLoop` already provides verification, budgets, and
  human-in-the-loop state transitions without external graph framework overhead.
- **Validation:** Covered by `tests/test_unified_planner.py` (stateful history, `OpenCodeSessionCompleter`,
  and `OPEN_CODE`/`NVIDIA`/`OPEN_ROUTER` key aliases), live MS Paint E2E (`opencode/muse-ember-1.1-free#max`
  completing a full colored dog in `25` turns / `23/24` verified steps), `fifi doctor`, and `verify.py`.

## 33. MS Paint dog drawing E2E test (offline smoke + live integration)
- **Decision (2026-12-14):** Add `tests/test_paint_dog_e2e.py` containing two complementary E2E
  checks using shared Pillow `_canvas_pixel_stats()` outline and chromatic pixel verification:
  1. `test_paint_dog_e2e_workflow_offline` (default suite): drives `TaskManager` ->
     `ChatCompletionsPlanner` (`OpenCodeSessionCompleter`) -> `HarnessStepExecutor` ->
     `FifiHarness` -> Paint UIA/canvas mocks through a complete multi-step dog draw-and-fill run
     on every `verify.py` execution.
  2. `test_live_paint_dog_drawing_e2e` (`@pytest.mark.integration`, Windows-only): launches
     `_build_core_runtime(init_planner=True)` with the configured `.env` planner (overridable via
     `FIFI_E2E_PLANNER_PROVIDER` / `FIFI_E2E_PLANNER_MODEL`), clears any stale `mspaint.exe`, runs
     `"Open Paint and draw a cute colored dog"` end-to-end, saves turn screenshots under
     `%LOCALAPPDATA%\fifi\cache\paint_dog_e2e\`, and asserts `TaskState.DONE`, verified `drag_screen`
     + `>= 2` verified `coordinate_only` Fill steps, dark outlines (`>= 150`), and chromatic fills
     (`>= 1500`).
- **Why:** Keeps `verify.py` (`pytest -m "not integration"`) fast and desktop-safe while giving a
  repeatable one-command live E2E acceptance test (`pytest -m integration tests/test_paint_dog_e2e.py -s`).
- **Validation:** Offline smoke + `pytest -m integration tests/test_paint_dog_e2e.py -s` (`state=done`,
  `steps=23/23`, `dark_outline=4332`, `chromatic=8995`) and `verify.py`.

## 34. Skydive-inspired voice delegation, Chrome/game grounding, vision speed, & takeover HUD
- **Decision (2026-12-15):** Implement five runtime reliability upgrades surfaced by the
  `2026-12-15` live voice log (`Open 2048` / `Play 2048`) and OpenAI Skydive's desktop architecture:
  1. **Voice → Muse (`start_task`) Delegation & Push Narration** (`gemini_live.py`, `app.py`):
     Update `build_fifi_system_prompt()` so `gemini-4-live` keeps 1-step reflexes while delegating
     multi-step/game/drawing/form workflows immediately to `start_task`, track active voice tasks,
     and push `[BACKGROUND TASK UPDATE]` `clientContent` events automatically when `TaskManager`
     finishes or asks for clarification.
  2. **Fix Generic-Verb UIA Hijacks & Chrome Toolbar Blocking** (`world_state.py`,
     `fifi_harness.py`): Reject multi-word matches when overlap only touches `_GENERIC_UI_PREFIXES`
     (`"New Game"` can no longer hijack Chrome `"New tab"`), pass `(x, y)` proximity hints into
     `WorldStateTracker.resolve_element()`, and allow Chrome web-page visual/coord fallback when
     UIA only exposes top-bar controls (`chrome_bar_only`).
  3. **Game-Safe Repeatable Keys, Multi-Key Sequences, & Faster Vision** (`desktop_harness.py`,
     `fifi_harness.py`, `config.py`, `gemini_live.py`): Support `;`-separated key batches (up to
     12 steps in `send_desktop_hotkey`), exempt repeatable navigation/undo hotkeys from `ActionLedger`
     duplicate blocks, check center-crop diff for subtle UI updates (`min_diff = 0.015` on nav
     keys), raise default `stream_vision_fps` to `2.0` (`max 5.0`), remove the `2.2s` post-reply
     and speech-time vision freeze in `_vision_pump()`.
  4. **Skydive HUD & Human Takeover Guard** (`overlay.py`, `task_loop.py`, `task_manager.py`,
     `app.py`): Add click-through capture-excluded `TargetIndicatorOverlay` (`set_target_highlight_callback`)
     and pause `TaskLoop` into `WAITING_FOR_USER` when physical `GetCursorPos()` moves `>= 110px`
     away from Fifi's last automated cursor position.
- **Validation:** Offline `tests/test_skydive_e2e.py` (UIA guard, arrows/sequences, overlay ring,
  cursor takeover, Voice->Muse push handshake), live integration runs `test_live_skydive_2048_game_e2e`
  (`score=60`, `moves=12`, `new_game_clicks=1`), `test_live_skydive_compose_draft_e2e`, live Paint
  re-verification (`steps=20/21`, `chromatic=12515`), and `verify.py`.

## ADR #35: Win32 Extended-Key Scan Codes, Repeatable Stepper Guard, and Full Skydive E2E Benchmark Suite (2026-12-15)
- **Context:** Probing Fifi against the live public `https://play2048.co` site and building E2Es across
  all showcase scenarios from OpenAI Skydive (`2048`, live `play2048.co`, video timeline scrubbing,
  email haiku compose, PowerShell RSS workflow automation, and MS Paint clock + dog drawing) exposed
  four subtle execution gaps:
  1. **Chromium/React Arrow-Key Drop (`src/fifi/tools/screen.py`, `src/fifi/tools/desktop_harness.py`):**
     `send_hotkey` (and `touchpoint` `SendInput`) dispatched extended navigation virtual keys (`VK_LEFT`,
     `VK_UP`, `VK_RIGHT`, `VK_DOWN`, `Home`/`End`/`PgUp`/`PgDn`/`Insert`/`Delete`) with `wScan=0`
     and `dwFlags=0`. Chromium ignores arrow `SendInput` events lacking `MapVirtualKeyW(vk, 0)` scan
     codes and `KEYEVENTF_EXTENDEDKEY` (`0x0001`). Dispatching `_parts_to_vk_codes()` first via
     `send_hotkey` with extended-key scan codes fixed both localhost `/2048` and real `play2048.co`.
  2. **Chrome UIA `switch_tab` Same-Session Execution (`src/fifi/tools/fifi_harness.py`):**
     Opening `UIAutomationInitializerInThread()` inside `_collect_chrome_tab_controls()` and calling
     `.Select()` outside its `with` block left tab-switching vulnerable to cross-scope COM teardown;
     matching active foreground tab aliases immediately and executing `SelectionItemPattern.Select()`
     inside the active COM initializer block makes `switch_tab` reliable.
  3. **Double-Tap `Esc` Emergency Abort (`src/fifi/tools/fifi_harness.py`, `src/fifi/core/app.py`):**
     Added `get_escape_pressed()`, `esc_pressed_fn` hook, automated `Esc` suppression window
     (`_last_auto_esc_at`), `check_user_escape_abort()` (double-tap `Esc` within 1.2 s), and
     unified `check_user_interrupt()` wired into `_build_task_manager()`.
  4. **Repeatable Stepper Control Guard (`src/fifi/core/task_loop.py`, `src/fifi/tools/fifi_harness.py`):**
     Clicking a repeatable playback/pagination/seek button such as `'Forward 5s'` on consecutive
     turns previously halted via `TaskLoop._repeats_successful_click` and skipped `_visual_epoch`
     advancement on `is_repeated_call`. Added `is_repeatable_click_label()` so stepper/seek/pagination
     controls remain repeatable while visual pixels advance, while still halting immediately on stall
     warnings (`no visual change`) or guard `[STOP:]`.
- **Decision:** Keep all four fixes inside `screen.py`, `desktop_harness.py`, `fifi_harness.py`,
  `task_loop.py`, and `app.py` with clean dependency direction (`fifi_harness` imports
  `is_repeatable_click_label` from `task_loop`), backed by offline regression unit tests and the
  7-test live integration benchmark (`tests/test_skydive_e2e.py` + `tests/test_paint_dog_e2e.py`).
- **Validation:** Live `pytest -m integration tests/test_skydive_e2e.py tests/test_paint_dog_e2e.py`
  passed 7/7 (`skydive_2048` score=24/moves=8, real `play2048.co` SCORE=32 after fresh New Game reset
  `board_diff=9.069`, `video_scrub` stopped at `t=00:35` `has_sunglasses=True`, `compose` haiku draft,
  PowerShell `rss_workflow` -> `digest.md`, Paint analog 3 o'clock `clock` `dark_outline=9502`, Paint
  `dog` `chromatic=9668`), offline unit tests (`task_loop`, `unified_planner`, `skydive_e2e`) + `verify.py`.

## ADR #36: Asynchronous Gemini Live Observer-Supervisor & Nudge Feedback Channel (2026-12-15)
- **Context:** While `opencode/muse-ember-1.1-free#max` executes `TaskLoop` reliably via static
  per-turn captures and Windows UIA, Gemini 4 Live already receives a continuous desktop video
  stream (`realtimeInput.video`). Blocking every planner step to synchronously ask Gemini Live for a
  verbal verdict would double turn latency and force unwanted audio speech on an `AUDIO`-modality
  WebSocket, while dropping `_vision_pump` cadence to 3.5 s during quiet execution left Live blind to
  mid-task UI transitions, and 2-minute video+audio sessions risked cutoff without compression.
- **Decision:** Keep Muse Ember fast and synchronous for step execution, and wire Gemini 4 Live as
  an asynchronous, wait-free **"Watch & Nudge" supervisor**:
  1. **Long-Session Compression & Continuous Watching (`src/fifi/live/gemini_live.py`):** Enabled
     `"contextWindowCompression": {"slidingWindow": {}}` on `BidiGenerateContent` setup and kept
     `_vision_pump` ticking at ~1 FPS on visual diffs (`jpegs_mean_diff >= 0.45`) throughout active
     `start_task` execution (`_voice_task_active`).
  2. **Silent Context Progress vs Anomaly Checkpoints (`src/fifi/core/app.py`, `src/fifi/live/gemini_live.py`):**
     Added `encode_client_content_text(..., turn_complete=False)` via
     `GeminiLiveAgent.notify_background_context(...)` and `create_voice_task_trace_listener(...)` so
     routine steps update Live's session context silently with zero audio chatter, while errors or
     `[WARN:`/`[STOP:` warnings emit rate-limited watch checkpoints (`turn_complete=True`). At `DONE`,
     Live is prompted to sanity-check its live stream before confirming.
  3. **Mid-Task Feedback Injection (`src/fifi/core/task_loop.py`, `src/fifi/core/task_manager.py`,
     `src/fifi/tools/fifi_harness.py`, `src/fifi/core/cu_planner.py`):** Added `nudge_task(feedback=...)`
     (exempt from user-intent blocking), `TaskManager.nudge()`, `TaskLoop.inject_nudge()`, immediate
     batch break on pending nudges, and shared `_format_user_or_observer_note()` rendering
     `LIVE SCREEN OBSERVER FEEDBACK` across both Gemini and OpenCode planners.
- **Validation:** Offline `test_task_loop_inject_nudge_interrupts_batch_and_forwards_feedback`,
  `test_live_observer_supervisor_nudge_and_silent_progress_offline`, full-stack live
  `test_live_gemini_supervisor_and_planner_compose_e2e` (`gemini-4-live` -> `start_task` -> Chrome
  `/compose` via Muse -> draft saved, `live_frame=True`), plus full live suite + `verify.py`.

## ADR #37: Debug-Run Reliability Hardening, Chrome Omnibox & DOM Click Fixes, and Faster OpenCode Vision Selection (2026-12-15)
- **Context:** Inspecting live `fifi run --planner-debug` logs (`fifi_session.log` and OpenCode
  SQLite sessions) and benchmarking alternate free OpenCode vision models exposed seven
  reliability and latency issues in real desktop/browser sessions:
  1. **Web Navigation & Key Batching (`src/fifi/providers/computer_use_gemini.py`):** Models clicked
     the Chrome address bar or typed `ctrl+l` repeatedly across turns (failing to reach Excalidraw)
     and played 2048 one arrow per turn at `#max` (~21s/turn). Added explicit `WEB NAVIGATION`
     (`action="navigate"`, `url="https://..."`) and `BROWSER GAMES & KEYBOARD SEQUENCES` (`4-8`
     `;`-separated moves per turn) guidance.
  2. **Hung OpenCode Child Process Trees (`src/fifi/core/cu_planner.py`):** `subprocess.run` on
     Windows left orphaned child pipe handles hanging after timeout (`opencode/hy4-flash-free`).
     `OpenCodeSessionCompleter` now runs unpatched invocations via `subprocess.Popen` in a new
     process group and executes `taskkill /F /T /PID` on timeout (`_ORIG_SUBPROCESS_RUN` kept
     intact for test monkeypatches).
  3. **Premature Warmup Nudges & Takeover Resets (`src/fifi/core/task_manager.py`,
     `src/fifi/core/app.py`, `src/fifi/live/gemini_live.py`, `src/fifi/tools/fifi_harness.py`):**
     Turn-1 `[WARN:]` watch checkpoints triggered early Live interrupts/nudges, pre-task cursor
     positions triggered false `check_user_mouse_takeover()` pauses (`110 px`), and
     `coordinate_only` board/canvas focus clicks emitted misleading `[WARN: Screen pixels look
     unchanged]`. Added a `15.0s` `TaskManager.nudge()` cooldown, suppressed Turn-1 warnings in
     `create_voice_task_trace_listener()`, reset `_last_auto_cursor` via `on_task_reset` on
     `start()`/`resume()`, raised takeover threshold to `140 px`, and suppressed unchanged-pixel
     warnings on focus surfaces (`board`/`canvas`/`focus`/`grid`/`game`/`area`).
  4. **DOM `coordinate_only` Escalation (`src/fifi/core/task_loop.py`):** Refused ungrounded
     clicks on Chrome DOM buttons (e.g., `/flowchart` `'Add Node'` not in shallow UIA) previously
     triggered `WAITING_FOR_USER` even when the planner escalated on the next step to explicit
     `coordinate_only=True`. `_repeats_ungrounded_click()` now exempts `coordinate_only=True`.
  5. **YouTube & Chrome Omnibox Navigation (`src/fifi/tools/screen.py`,
     `src/fifi/tools/fifi_harness.py`):** Autocomplete suggestions on YouTube could change pixels
     without leaving the homepage, and `0.06s` after `ctrl+l` dropped `"http"` (`file:///s://...`)
     under browser load. Added `0.06s` delay before `VK_RETURN` in `send_unicode_text()`, shared
     `_read_chrome_address_bar()` + `_chrome_has_search_url()` verification on real Chrome HWNDs,
     and increased `ctrl+l` + `ctrl+a` + `BackSpace` settle with automatic `file:///` scheme-drop
     retry.
  6. **Self-Voice Echo Suppression, Clean WS Shutdown & `.env` BOM Resilience
     (`src/fifi/live/gemini_live.py`, `src/fifi/config.py`, `src/fifi/tools/fifi_harness.py`):**
     Added `_is_self_echo()` 90 s transcript filter (`>= 4` words, `>= 85%` overlap or substring
     match returning `error="self_echo"`), widened post-TTS mic zeroing (`0.65s`), tightened
     Rule 1 tool-before-speech ordering, bounded `_receiver()` `ws.recv()` with `timeout=0.25` so
     `GeminiLiveAgent.stop()` tears down WebSockets promptly instead of leaking connections until
     server `1008` timeout, recorded `_record_auto_cursor()` after `scroll_screen`, and parsed
     `.env` with `utf-8-sig` + `\ufeff` key stripping so PowerShell BOM headers never blank
     `VOICE_API_KEY`.
  7. **Model Selection Benchmark (`.env`):** Empirical timing showed
     `opencode/muse-ember-1.1-free#medium` at `7.61s` (2048), `9.97s` (Paint), `7.88s` (URL
     navigation) — ~2x faster than `#max` (`20.59s`), with zero timeouts, whereas `#medium` variants
     for `hy4-flash-free`, `mimo-v2.6-flash-free`, and `subq-savant-1.4-free` returned `Variant
     unavailable`, `deepseek-v4.1-flash-free` timed out on Paint (`35–45s`), and bare
     `hy4-flash-free` hung stdout past timeout. Switched default `.env` `PLANNER_MODEL` to
     `opencode/muse-ember-1.1-free#medium`.
- **Decision:** Keep `opencode/muse-ember-1.1-free#medium` as the default `PLANNER_MODEL` in
  `.env`, enforce all six reliability guards across `cu_planner.py`, `task_loop.py`,
  `task_manager.py`, `fifi_harness.py`, `gemini_live.py`, and `config.py`, and expand
  `tests/test_skydive_e2e.py`, `tests/test_task_loop.py`, and `tests/test_fifi_live.py` with
  debug-mirrored offline and live integration coverage (`/flowchart`, YouTube search + Voice->2048).
- **Validation:** Verified `verify.py` (`ruff`, `mypy --strict` across 55 files, `250 passed` in
  `45.53s`) and full 10-test live integration E2E suite (`10 passed in 918.92s` cleanly:
  `skydive_2048` Score=20/Moves=6, `real_play2048` `44.2s` SCORE=24, `video_scrub` `t=00:35`
  `has_sunglasses=True`, `compose_draft`, `rss_workflow` 4 titles, `paint_clock` `18/18`
  `dark_outline=10252` `chromatic=12448`, `gemini_supervisor_and_planner_compose` with autonomous
  `nudge_task`, `debug_run_navigation_from_other_tab_flowchart` `78.6s` `Nodes=2/Arrows=1`,
  `debug_run_voice_youtube_search_and_2048_speed` `dua lipa - youtube - google chrome` + Voice->2048
  `40.0s` Score=20/Moves=8 with autonomous `nudge_task`, and `paint_dog_drawing` `25/25`
  `dark_outline=9948` `chromatic=8629`).

## ADR #38: External Voice-to-Agent Planner Bridge (`PLANNER_PROVIDER=external`) (2026-12-15)
- **Context:** When pairing Gemini 4 Live voice/vision (`fifi run`) with an external MCP agent
  planner such as Antigravity (executing steps directly via `fifi-harness` MCP), Fifi previously
  only supported in-process Python planners (`gemini`, `opencode`, OpenAI-compatible HTTP) and had
  no IPC handoff from `start_task` / `nudge_task` / `resume_task` / `cancel_task` to an external
  planner, while `TaskManager`'s local cursor takeover check (`_last_auto_cursor`) could conflict
  with clicks originating from the separate MCP server process.
- **Decision:** Add `src/fifi/core/external_bridge.py` (`ExternalBridgePlanner`) and CLI bridge
  commands (`external-wait`, `external-reply`, `external-status` in `src/fifi/cli.py`):
  1. **Atomic File + Kernel-Event IPC:** Under `%LOCALAPPDATA%\fifi\cache\external_bridge\`,
     `ExternalBridgePlanner` publishes monotonic `seq` + `session_id` payloads in `request.json`,
     forwards mid-task `nudge_task` feedback and `cancel_task` immediately via `TaskLoop` hooks
     (`notify_nudge`, `notify_cancel`), and waits cleanly via Windows `FindFirstChangeNotificationW`
     + manual-reset event `WaitForMultipleObjects` (0% CPU, zero busy-polling).
  2. **Bi-Directional Live Voice Integration:** `external-reply` writes `progress` / `done` /
     `needs_user` / `failed` / `cancelled` into `reply.json` and returns latest `nudges` and
     `cancelled` flags; `progress` emits `PlannerTraceEvent` silent context into `GeminiLiveAgent`,
     `needs_user` pauses for voice answers and wakes `external-wait --after-seq` on `resume_task`,
     and `done` triggers Gemini Live's visual verification + spoken reply.
  3. **Safe External Cursor Handling (`src/fifi/core/app.py`, `src/fifi/config.py`):** Enabled
     `PLANNER_PROVIDER=external` (inferred automatically for `PLANNER_MODEL` in
     `{"external", "antigravity", "agent"}`) and switched takeover checks to double-tap `Esc` only
     so MCP cursor movements never trigger false human takeover pauses.
- **Validation:** Verified offline unit + CLI roundtrip suite `tests/test_external_bridge.py`
  (`5 passed`) and full `verify.py` (`ruff`, `mypy --strict`, offscreen `pytest`).

## ADR #39: Single-Source `.env` Model Resolution Across Working Directories (2026-12-15)
- **Context:** Running Fifi from any working directory other than the repo root caused
  `_parse_dotenv(Path(".env"))` to miss the project's `.env`, falling back to `ComputerUseConfig`
  hardcoded defaults (`gemini` / `gemini-4-live`). In addition, editing only `PLANNER_MODEL` in
  `.env` while a stale `PLANNER_PROVIDER` remained caused provider/model mismatches.
- **Decision:** Add `_resolve_dotenv_path()` and `_infer_planner_provider()` in
  `src/fifi/config.py`:
  1. Resolve `.env` cleanly from CWD, then `config_path.parent`, then the repository root (outside
     pytest runs so isolated `tmp_path` tests remain clean).
  2. Automatically infer the matching provider from unambiguous `PLANNER_MODEL` prefixes
     (`opencode/`, `ollama/`, `external`/`antigravity`/`agent`, `nvidia/`, `openrouter/`, `gpt-*`,
     `gemini*`) even when a stale `PLANNER_PROVIDER` remains, and clear the hardcoded default model
     when only `PLANNER_PROVIDER` is specified without YAML/env `PLANNER_MODEL`.
- **Validation:** Verified via `tests/test_config.py` (`test_dotenv_is_single_source_of_truth_for_models`),
  `tests/test_unified_planner.py`, and full `verify.py`.

