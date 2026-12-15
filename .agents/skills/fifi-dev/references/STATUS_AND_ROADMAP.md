# Project Status & Roadmap

**Last updated:** 2026-12-15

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
- **Multi-turn Computer Use:** `GeminiComputerUseProvider.execute_task_multi_turn` obtains a fresh
  screenshot and calls the shared Gemini Live WebSocket planner on each turn, passing prior action
  context (e.g., for "draw a circle in Paint").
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
- **Completion check:** a planner completion received before any successful step triggers a
  fresh screen inspection before the task can be marked done.
- **Intent gate:** mutating Live tool calls and task-planner actions require an explicit
  understood-intent restatement and model confidence at or above the configurable threshold
  (`computer_use.intent_confidence_threshold`, default 0.80). Missing/low confidence pauses for
  clarification; Live blocks further tool calls until a new user utterance arrives.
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
- **Debug artifacts:** Session logs and debug recordings now default to
  `%LOCALAPPDATA%\fifi\logs\`, independent of the launch working directory; the startup log
  prints the session-log path. Debug recordings also include redacted `grounding_debug` events
  for DOM/UIA/world-graph lookup, coordinate refinement, actual click coordinates, and visible
  post-click changes, correlated by a per-attempt trace ID.
- **UI:** `PySide6-Essentials` overlay (`WS_EX_NOACTIVATE`, excluded from capture) plus tray,
  `Fifi Planner Debug` focusable overlay (`fifi planner-debug` / `--planner-debug`, excluded from
  capture) with `Short | Long` output toggle, inline clickable screenshots, and local trace pipe
  (`fifi-planner-debug-trace`), and optional CPU-only MediaPipe gestures (off by default).

### Verification
- `ruff check src tests`
- `mypy --strict src`
- `pytest -m "not integration"` (offscreen; count reflects the last completed verification run)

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
`computer_use.model` and uses the Live WebSocket function-call interface rather than
`generateContent`. A dedicated Computer Use model can be configured later without an
architecture change.

### Live planner test (2026-12-11)
The planner connected successfully using Gemini Live WebSocket and reached the Gmail “Chat”
sidebar control, but the task failed after the 24-step budget. The recording shows repeated
clicks on the same target; world-graph matching and UIA visible-change results confirm attempted
interaction, not that Gmail Chat became the active view. The reported “23 verified steps” were
steps without a recognized failure, not semantic task verification; click postconditions only
confirm a pixel change. The task loop now stops before an identical repeat click after a
successful attempt and reports the target as unconfirmed. Planned action types and coordinates
are logged for the next run. A Windows console `UnicodeEncodeError` also ended the Live voice
session; console output now escapes unsupported characters while retaining the UTF-8 file log.

### Planner focus race follow-up (2026-12-11)
Later direct planner runs exposed a race: Chrome could be foreground while the model planned a
Gmail action, then another app could become foreground before the click executed. Gmail planner
actions now carry a required-browser foreground condition. The executor rechecks focus immediately
before the action, attempts to reopen the configured browser if focus changed, and refuses the
planned action unless foreground ownership is confirmed. This is covered by focused tests; a live
Gmail Chat navigation is still not confirmed.

The recorded run (`%LOCALAPPDATA%\fifi\logs\recordings\planner-validation\20261211_222713_884`)
failed after 24 steps. Chrome was foreground during the attempted Chat click, but UIA matched a
`Back from sign in` control, Playwright DOM grounding was inactive, and the click changed foreground
back to GitHub. A later direct desktop capture showed Chrome's “Who's using Chrome?” profile chooser
with multiple profiles. This confirms that an account/profile choice is required before Gmail can
be reached; Fifi must not infer which profile to open.

The shared grounding path now tokenizes semantic targets instead of matching incidental substrings,
rejects ambiguous matches, and refuses coordinate fallback when accessible controls exist but none
matches the requested target. That failure, along with the available control labels, is returned to
the planner so it can reassess the live screen rather than treating an unrelated click as progress.
Planner instructions now require reasoning from observed screen/evidence and verifying the requested
result before declaring completion; these rules are app-agnostic. Repeated ungrounded clicks now
pause for user input when the observed controls remain unchanged.

The bounded rerun at
`%LOCALAPPDATA%\fifi\logs\recordings\planner-validation\20261211_223529_868` did not reach Chat.
The first two requested clicks had no semantic target match and were not executed; Playwright DOM
grounding was inactive, with UIA exposing Chrome frame controls rather than Gmail controls. The
planner then timed out, so the new repeated-target pause was validated by unit tests but not by
this live run.

Playwright MCP's default managed profile produced an empty `about:blank` snapshot. The existing
Chrome process has no CDP endpoint, and the Playwright browser extension is not installed, so
Playwright cannot observe the visible Chrome profile chooser or its signed-in account. A fresh
desktop capture confirms three profiles are offered. End-to-end navigation is blocked pending the
user's explicit profile choice; no profile was selected.

The task planner now receives a refreshed foreground UIA observation alongside the screenshot;
browser-managed context is only included when that Playwright session is already active. The model
can return a structured `ask_user` decision with choices when the screen requires a profile,
account, identity, or other user-owned decision. At that checkpoint, selecting a profile remained
blocked until the user answered.

A planner-only live check using `gemini-4-live` against the current desktop returned `ask_user` and
asked which Chrome profile to use for Gmail; no action was executed. The model did not provide a
closed list of options, so the user can answer with the profile name shown on screen. This verifies
that the planner recognizes the account-choice prerequisite and requests user intent; profile
selection and Gmail Chat navigation were still pending at that point.

## Live Gmail Chat confirmation (2026-12-12)
The user explicitly selected the Aravind Chrome profile. The visible profile tile opened the
Aravind Gmail account. A subsequent live task-loop run exposed two remaining issues: Gemini can
return a wrong click coordinate for a visibly labeled Gmail control, and it can claim a requested
page is already open when it is not. Chrome UIA did not expose Gmail page controls, and Playwright
was not attached to the visible profile.

The harness now uses its screenshot vision refiner for labeled browser targets when no accessible
page element matches, even when Chrome exposes no page controls at all. It refuses the click if
that independent visual lookup cannot locate the target. The planner also requests a fresh screen
inspection before accepting a completion claim made without any successful step.

After these changes, the live `TaskLoop` navigated from Gmail Inbox to Chat in the selected Aravind
profile. The final screenshot showed Gmail Chat Home and the address `/mail/u/0/chat/home`.
The screenshot is saved at
`%LOCALAPPDATA%\fifi\logs\recordings\planner-validation\aravind-gmail-chat-final.jpg`.

## Gmail Chat follow-up (2026-12-14)
A direct live retry initially ran without a verified Gmail window and paused at Chrome's profile
chooser. The user had already specified the Aravind profile; local Chrome metadata maps it to the
existing `Default` profile. After opening that profile, the planner still asked permission to
navigate to Gmail despite the task explicitly requesting Gmail Chat. The task prompt now treats
ordinary navigation to an explicitly named destination as authorized, while retaining pauses for
authentication and unspecified profile choices. A fresh live navigation attempt is still needed to
confirm the change end to end.

A subsequent live retry reported completion after two browser actions, but a separate screenshot
showed Gmail Inbox rather than Chat. The completion guard only required an inspection before any
successful step; it now requires a successful screen inspection after the latest action before
accepting completion. A further retry still reported completion with Gmail Inbox active after an
inspection. Gmail Chat completion now also checks the active browser title and, when needed,
replans by opening the requested site or grounding a click on the visible Chat label. Profile and
sign-in screens still pause for the user. Regression tests cover these states; a fresh live
confirmation remains pending.

The next live run exposed a conflicting planner instruction: even when the goal explicitly named
the user-authorized Aravind profile, Gemini asked the user to select or confirm the profile tile.
A local screenshot confirmed the Chrome profile chooser was open and displayed the named tile.
The planner prompt now permits selecting only an explicitly named visible option and still asks if
that option is absent or ambiguous. Gemini still asked where the tile was on a second run despite
the fresh screenshot clearly showing it. A fail-closed fallback now sends that exact named target
through the existing UIA/visual grounding path when the model asks only for its location. The
fallback is regression-tested; live navigation has not yet been reconfirmed.

On the next live attempt, the exact Aravind profile selection opened Gmail Inbox (independently
confirmed by a Chrome window title). Gemini then proposed opening a new tab and self-reported only
30/100 intent confidence, so Fifi correctly paused instead of executing that unrelated action.
For a Gmail Chat request already on an Inbox page, the planner now sends the visible Chat label
through the harness's normal UIA/vision-grounded click path before asking Gemini to replan. This
specific route has unit coverage but still needs a successful live confirmation.

## Active handoff / next steps
1. **Browser attachment:** the selected Aravind profile is active and Gmail Chat navigation has
   been confirmed. Playwright still cannot attach to the visible Chrome instance; keep its managed
   profile distinct and do not infer page state from it.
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
- Intent confidence is a model self-assessment, not a calibrated probability. Missing or low
  scores fail closed and the restatement is retained for clarification, but high confidence is
  not proof that the model interpreted the request correctly.
- The shared `gemini-4-live` planner can still misread the current page or choose an incorrect
  coordinate; screenshot-based target refinement and fresh-screen completion checks mitigate this,
  but additional live workflows are needed to measure reliability.
- WinEvent hooks are exercised by unit tests; a live desktop session is still needed to confirm
  hook delivery.
- UIA/Chrome behavior is covered by unit tests, not yet by a fully green live session.
- Voice lock validation needs real recorded clips; `fifi voice-check` currently reports "skipped".
- Voice lock default is `permissive` (audio always forwarded); switch to `always` in config.yaml
  for owner-only enforcement once the voiceprint is well enrolled.

## Gmail Chat live verification follow-up (2026-12-14)
The next live attempt showed why the task could still pause: Chrome retained a generic Gmail title
while Gmail Chat Home was already active. CUA's broad actionable matcher selected the invokable
`Chat content` document at the center of the page instead of the sidebar Chat hyperlink, and the
recorded pixel diff was 0.0. The planner therefore treated a redundant click as a failed navigation.

CUA click grounding now excludes whole-document nodes and prefers the short Chat link label.
Before forcing a Gmail Chat click, the planner checks whether an accessible Chat content document
occupies the main browser viewport; an unknown state is left to the screenshot planner rather than
treated as Inbox. After a click, a fresh inspection and semantic Chat postcondition are required.

Required verification passes: Ruff, strict mypy, and 214 tests. A live task run then returned
`DONE`, with `semantic_chat_active=True` and zero actions because Chat was already open. This
confirms completion detection on the current Chat page, but does not yet verify a fresh
Inbox-to-Chat click after the target-selection fix.

### Fifi Planner Debug overlay integrated (2026-12-14)
- Added `fifi.core.planner_trace`, `fifi.ui.planner_debug.PlannerDebugWindow`,
  `FifiPlannerDebugApp` (`fifi planner-debug` / `launch_fifi_planner_debug.bat`), `fifi run
  --planner-debug`, and tray toggle so typed prompts route directly into `TaskManager` -> planner
  -> `FifiHarness` (bypassing Live voice/TTS), with `Short | Long` toggle, inline screenshot
  thumbnails, and `QLocalServer` pipe streaming.

### Planner-harness reliability fixes (2026-12-14)
- Fixed `target_label` propagation (`plan_action` -> `ComputerUsePlanner` & `ChatCompletionsPlanner`),
  `SendInput` return verification in `send_unicode_text` & `send_desktop_hotkey` (`F1`-`F12` + chord
  syntax), UIA `ValuePattern` write/readback & regional invoke pixel verification, browser-only top-bar
  filtering (`ny < 105`), non-browser visual grounding fallback, `ToolBarControl` UIA indexing,
  apostrophe/modal-HWND UIA control matching (`Don't Save`), `Cua.AgentCursorOverlay` filtering,
  unfiltered CUA tree retry on empty query, and HWND-based fallback in `close_desktop_app` /
  `os.startfile` fallback in `open_desktop_app` (verified in `tests/test_harness_fixes.py`,
  `fifi eval`, live Notepad UIA E2E, and `verify.py`).

### Standalone MCP Harness server (`fifi mcp`, 2026-12-14)
- Added `fifi.mcp_server.FifiHarnessMCPServer` and `fifi mcp` (`stdio` + `streamable-http` on
  `/mcp`, returning `[VERIFIED]`/`[VERIFY]` text plus base64 JPEG `ImageContent` frames, with
  `--print-config` and `.agents/plugins/fifi-harness/` Antigravity workspace plugin via
  `scripts/launch_mcp.cmd` resolving repo `.venv` from `pluginRoot`) so any external planner or
  AI agent can invoke `FifiHarness` directly as MCP tools; also fixed unchecked `SetCursorPos()`
  return checks and `"mspaint"` -> `"paint"` Store query mapping.

### OpenCode MCP integration & free-model delegation (2026-12-14)
- Connected `fifi-harness` to OpenCode v2.5.1 via repo `opencode.json` and global OpenCode MCP
  config (`"protocol": "2026-07-28"`), added `--client opencode` to `fifi mcp --print-config`,
  and created `.agents/skills/opencode-delegate/` (`SKILL.md` + `scripts/delegate.py`) using
  verified free max-reasoning models (`opencode/muse-ember-1.1-free#max`,
  `opencode/deepseek-v4.1-flash-free#max`, `opencode/nemotron-3.5-super-vl-free#xhigh`).

### Live MS Paint planner run & harness reliability hardening (2026-12-14)
- Tested opening and sketching a full dog in MS Paint directly via `fifi-harness` MCP, surfacing and
  fixing episodic postcondition self-poisoning (`strip_harness_context`), foreground-only element
  resolution (`WorldStateTracker.resolve_element`), `app_name` focus locking on input tools,
  `coordinate_only` canvas clicks with regional pixel diff, distance-scaled `drag_screen` (`36`
  stroke batching), and `@norm(x, y)` `QUERY MATCHES` in `inspect_screen`.

### Unified planner capabilities & `.env` model selection (2026-12-14)
- Added `VOICE_MODEL` / `PLANNER_PROVIDER` / `PLANNER_MODEL` / `PLANNER_BASE_URL` / `PLANNER_API_KEY`
  (plus `OPEN_CODE` / `NVIDIA` / `OPEN_ROUTER` aliases) `.env` overrides with strict key isolation,
  dynamic `app.py` task-manager wiring (supporting `gemini`, `gemini-chat`, `opencode`, `ollama`,
  `openai`, `nvidia`, `openrouter`, and `custom`), shared `_VisualPlannerBase` /
  `PLANNER_HARNESS_INSTRUCTIONS`, and full `path` / `coordinate_only` / `app_name` / `inspect` /
  `window_control` support across both `GeminiComputerUseProvider` and `ChatCompletionsPlanner`
  (`tests/test_unified_planner.py`).

### Stateful planner memory, Paint Win32 precision, & OpenCode `--session` planner (2026-12-14)
- Fixed remaining Paint harness bugs: unified `@norm(nx, ny)` coordinates in `WorldStateTracker`,
  `color`/`colour` synonyms, Paint `image` UIA canvas bounds + `src/fifi/skills/paint.md`,
  Win32 `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` mouse drags/clicks (eliminating pointer
  acceleration overshoot), `ActionLedger` `_visual_epoch` across repeated tool switches, active
  Ribbon toggle detection (`_uia_control_is_active`), and Paint HWND refocus before canvas clicks
  (clearing `Pop-upHost` Ribbon focus).
- Eliminated stateless planner amnesia in `cu_planner.py` + `app.py` via full chronological
  `PREVIOUS STEPS`, deterministic `TRACKED STATE` (Paint active tool/color + drag/fill counts),
  model `"plan"` scratchpad persistence, multi-turn HTTP `messages` history (`max_tokens=8192`),
  and persistent `OpenCodeSessionCompleter` (`--session`, `--thinking`, `-f` frames under
  `%LOCALAPPDATA%\fifi\cache\opencode_planner\`).
- Configured default `.env` to split voice (`VOICE_MODEL=gemini-4-live`) and free high-reasoning
  vision planning (`PLANNER_PROVIDER=opencode`, `PLANNER_MODEL=opencode/muse-ember-1.1-free#max`);
  verified live MS Paint colored dog completion (`25` turns, `23/24` verified steps).

### MS Paint dog drawing E2E suite (2026-12-14)
- Added `tests/test_paint_dog_e2e.py` with both an offline regression workflow
  (`test_paint_dog_e2e_workflow_offline`) included in `verify.py` and a live desktop + planner
  integration test (`@pytest.mark.integration test_live_paint_dog_drawing_e2e`) verifying `23/23`
  verified Paint steps (`dark_outline=4332`, `chromatic=8995`) and saving visual artifacts under
  `%LOCALAPPDATA%\fifi\cache\paint_dog_e2e\`.

### Skydive-aligned Voice delegation, Chrome/game fixes, HUD overlay, & E2Es (2026-12-15)
- Wired `GeminiLiveAgent` `start_task` delegation + `[BACKGROUND TASK UPDATE]` push narration,
  faster `stream_vision_fps=2.0` non-blind streaming, repeatable navigation/game keys + `;`-key
  batches, `_GENERIC_UI_PREFIXES` + proximity UIA filtering (`"New Game"` no longer clicks
  `"New tab"`), Chrome `chrome_bar_only` grounding, click-through `TargetIndicatorOverlay`, and
  `check_user_mouse_takeover` auto-pause.
- Added and verified `tests/test_skydive_e2e.py` (offline checks + live HTML5 2048 gameplay
  `score=60 / moves=12 / new_game_clicks=1` and live Compose haiku draft) alongside Paint Dog live
  re-verification (`steps=20/21`, `dark_outline=2209`, `chromatic=12515`).

### Skydive Showcase Benchmark Suite & Extended-Key Navigation (2026-12-15)
- Fixed Win32 `SendInput` arrow/navigation key dispatch (`src/fifi/tools/screen.py`,
  `src/fifi/tools/desktop_harness.py`) using `MapVirtualKeyW` + `KEYEVENTF_EXTENDEDKEY` so Chromium
  and React apps (`https://play2048.co`) receive arrow sequences reliably.
- Fixed Chrome UIA `switch_tab` COM session scope and added double-tap `Esc` emergency abort unified
  into `FifiHarness.check_user_interrupt()` (`src/fifi/tools/fifi_harness.py`, `src/fifi/core/app.py`).
- Added shared `is_repeatable_click_label()` across `TaskLoop._repeats_successful_click` and
  `FifiHarness._visual_epoch` so consecutive stepper/seek clicks (e.g., `'Forward 5s'`) progress cleanly
  across changing frames while still halting on stalls.
- Expanded `tests/test_skydive_e2e.py` to cover all flagship Skydive walkthrough demos and passed 7/7
  live integration runs with `opencode/muse-ember-1.1-free#max`:
  - `test_live_skydive_2048_game_e2e`: `Score=24`, `Moves=8`, `max_tile=8`, `new_game_clicks=1`
  - `test_live_skydive_real_play2048_web_e2e`: fresh `New Game` reset on `https://play2048.co`,
    `SCORE=32`, `board_diff=9.069`
  - `test_live_skydive_video_scrub_e2e`: scrubbed timeline to `t=00:35 / 01:00` (`has_sunglasses=True`,
    `SUNGLASSES DETECTED`)
  - `test_live_skydive_compose_draft_e2e`: `alice@example.com` / `Morning Haiku` + draft saved
  - `test_live_skydive_rss_workflow_e2e`: PowerShell fetched RSS XML, wrote & printed `digest.md`
  - `test_live_skydive_paint_clock_e2e`: 3 o'clock yellow/black clock in MS Paint
    (`dark_outline=9502`, `chromatic=12336`)
  - `test_live_paint_dog_drawing_e2e`: orange/black/red dog (`steps=20/20`, `dark_outline=9917`,
    `chromatic=9668`)

### Async Gemini 4 Live Observer-Supervisor & Nudge Feedback Channel (2026-12-15)
- Enabled `contextWindowCompression` (`slidingWindow`) in `build_setup_payload()` so continuous
  audio + screen video sessions stay connected across multi-minute background tasks.
- Kept `_vision_pump` active at ~1 FPS on pixel diffs (`>= 0.45`) while `_voice_task_active` is True,
  and added silent `turnComplete=False` step progress streaming (`notify_background_context` /
  `create_voice_task_trace_listener`) plus rate-limited anomaly watch checkpoints and final
  live-screen sanity check prompts on `DONE`.
- Added asynchronous observer feedback channel (`nudge_task` harness tool -> `TaskManager.nudge()` ->
  `TaskLoop.inject_nudge()` -> `_format_user_or_observer_note()`) bypassing the user-intent gate so
  Live can steer an active planner mid-task without slowing healthy runs.
- Verified end-to-end with offline unit tests (`task_loop` + `skydive_e2e`) and live full-stack test
  `test_live_gemini_supervisor_and_planner_compose_e2e` (`gemini-4-live` WebSocket + continuous
  video stream + `opencode/muse-ember-1.1-free#max`).

### Debug-Run Reliability Hardening, Chrome Omnibox & DOM Fixes, & `#medium` Model Speedup (2026-12-15)
- Benchmarked free OpenCode vision models and switched default `.env` `PLANNER_MODEL` to
  `opencode/muse-ember-1.1-free#medium` (~`7.6–10.0s/turn`, ~2x faster than `#max`, zero timeouts vs
  `deepseek-v4.1-flash-free` / `subq-savant-1.4-free` Paint timeouts and `hy4-flash-free` pipe hangs).
- Fixed Windows hung subprocess tree cleanup (`Popen` new process group + `taskkill /F /T /PID`),
  explicit `navigate` + `;`-key sequence prompting (`computer_use_gemini.py`), `15s` `nudge()` cooldown
  and Turn-1 `[WARN:]` suppression (`task_manager.py`, `app.py`), pre-task cursor reset
  (`on_task_reset=harness.reset_auto_cursor`, `140px` takeover threshold), and focus-surface
  unchanged-pixel warning suppression (`fifi_harness.py`).
- Fixed `coordinate_only=True` DOM button escalation in `TaskLoop._repeats_ungrounded_click()`,
  Chrome omnibox `ctrl+l` focus/clear timing + `file:///` scheme-drop retry + `_chrome_has_search_url()`
  YouTube verification (`fifi_harness.py`, `screen.py`), `gemini_live.py` `_is_self_echo()` filter +
  `0.65s` post-TTS mic zeroing, and UTF-8 BOM `.env` parsing (`utf-8-sig` in `config.py`).
- Expanded `tests/test_skydive_e2e.py`, `tests/test_task_loop.py`, and `tests/test_fifi_live.py` with
  debug-mirrored E2Es (`/flowchart` navigation + node/arrow creation, Dua Lipa YouTube search +
  proactive Voice->2048 speed run) and passed `verify.py` (`250 passed`, `mypy --strict` 0 issues)
  plus `10/10` live integration E2Es (`918.92s` total, including autonomous Live `nudge_task`
  corrections, real `play2048.co` `44.2s`, Flowchart `78.6s`, Voice->2048 `40.0s`, Paint Clock
  `18/18`, and Paint Dog `25/25`).

### External Voice-to-Antigravity MCP Planner Bridge (2026-12-15)
- Added `src/fifi/core/external_bridge.py` (`ExternalBridgePlanner`) and CLI bridge commands
  (`fifi external-wait`, `fifi external-reply`, `fifi external-status`) so `PLANNER_PROVIDER=external`
  (or `PLANNER_MODEL=antigravity`) keeps Gemini 4 Live handling voice I/O, 1 FPS screen observation,
  1-step reflexes, and spoken feedback while delegating multi-step planning/execution to an external
  MCP agent via `%LOCALAPPDATA%\fifi\cache\external_bridge\` using kernel directory/event waits.
- Wired real-time `notify_nudge` / `notify_cancel` hooks in `TaskLoop`, safe double-tap `Esc`-only
  takeover checks in `app.py` (ignoring cross-process MCP cursor moves), and verified via
  `tests/test_external_bridge.py` (`5 passed`) + `verify.py`.

### Single-Source `.env` Model Loading & Muse Default (2026-12-15)
- Updated `src/fifi/config.py` (`_resolve_dotenv_path`, `_infer_planner_provider`) so launching Fifi
  from any working directory locates `.env`, editing `PLANNER_MODEL` alone in `.env` automatically
  syncs `computer_use.provider` without stale `PLANNER_PROVIDER` conflicts, and `.env` defaults back
  to `VOICE_MODEL=gemini-4-live` and `PLANNER_MODEL=opencode/muse-ember-1.1-free#max`.
