"""Skydive-inspired E2E tests: 2048 game, composer, voice delegation, & takeover guard."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fifi.config import AudioConfig, FifiConfig, GeminiLiveConfig
from fifi.core.app import _build_core_runtime
from fifi.core.cu_planner import ChatCompletionsPlanner, OpenCodeSessionCompleter
from fifi.core.planner_trace import PlannerTraceEvent
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.task_loop import ActionStep, PlannerDecision, StepEvidence, TaskLoop, TaskState
from fifi.core.task_manager import TaskManager
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.events import EventBus
from fifi.live.gemini_live import GeminiLiveAgent, build_fifi_system_prompt
from fifi.tools import fifi_harness as harness_module
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor, ViewportCapture
from fifi.ui.overlay import TargetIndicatorOverlay

_HTML_2048 = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>2048 Game - Score 0</title>
<style>
  body { font-family: Segoe UI, sans-serif; background: #faf8ef; color: #776e65;
         display: flex; flex-direction: column; align-items: center; padding: 24px; }
  .header { display: flex; gap: 18px; align-items: center; margin-bottom: 16px; }
  .title { font-size: 46px; font-weight: 800; color: #776e65; margin: 0; }
  .pill { background: #bbada0; color: #fff; padding: 8px 16px; border-radius: 6px;
          font-size: 16px; font-weight: 700; text-align: center; }
  button { background: #8f7a66; color: #fff; border: none; padding: 12px 18px;
           border-radius: 6px; font-size: 16px; font-weight: 700; cursor: pointer; }
  #board { background: #bbada0; padding: 12px; border-radius: 10px;
           display: grid; grid-template-columns: repeat(4, 86px); gap: 12px; outline: none; }
  .cell { width: 86px; height: 86px; border-radius: 6px; display: flex; align-items: center;
          justify-content: center; font-size: 30px; font-weight: 800; }
  .t0 { background: #cdc1b4; color: transparent; }
  .t2 { background: #eee4da; color: #776e65; }
  .t4 { background: #ede0c8; color: #776e65; }
  .t8 { background: #f2b179; color: #f9f6f2; }
  .t16 { background: #f59563; color: #f9f6f2; }
  .t32 { background: #f67c5f; color: #f9f6f2; }
  .t64 { background: #f65e3b; color: #f9f6f2; }
  .t128 { background: #edcf72; color: #f9f6f2; }
  #status { margin-top: 12px; font-size: 15px; font-weight: 600; }
</style>
</head>
<body>
  <div class="header">
    <h1 class="title">2048</h1>
    <div class="pill">Score<br><span id="score">0</span></div>
    <div class="pill">Moves<br><span id="moves">0</span></div>
    <button id="new-game" type="button">New Game</button>
  </div>
  <div id="board" tabindex="0" aria-label="2048 Game Board"></div>
  <div id="status">Use arrow keys (Up, Down, Left, Right) to play!</div>
<script>
  let grid = [[0,0,0,0],[0,0,0,0],[0,0,0,0],[0,0,0,0]];
  let score = 0;
  let moves = 0;
  let newGameClicks = 0;
  function sendState(evtName) {
    const maxTile = Math.max(...grid.flat());
    const payload = JSON.stringify({event: evtName, score, moves, max_tile: maxTile,
                                    new_game_clicks: newGameClicks});
    document.title = `2048 Game - Score ${score} (Moves ${moves})`;
    if (navigator.sendBeacon) {
      navigator.sendBeacon('/api/2048_state', payload);
    } else {
      fetch('/api/2048_state', {method: 'POST', body: payload});
    }
  }
  function spawn() {
    const empty = [];
    for (let r = 0; r < 4; r++) for (let c = 0; c < 4; c++) if (!grid[r][c]) empty.push([r,c]);
    if (empty.length) {
      const [r, c] = empty[(moves + empty.length) % empty.length];
      grid[r][c] = 2;
    }
  }
  function slideRow(row) {
    let arr = row.filter(v => v !== 0);
    for (let i = 0; i < arr.length - 1; i++) {
      if (arr[i] === arr[i+1]) {
        arr[i] *= 2;
        score += arr[i];
        arr.splice(i+1, 1);
      }
    }
    while (arr.length < 4) arr.push(0);
    return arr;
  }
  function rotateRight(g) {
    return [0,1,2,3].map(r => [0,1,2,3].map(c => g[3-c][r]));
  }
  function moveDir(dir) {
    const before = JSON.stringify(grid);
    let g = grid.map(r => r.slice());
    let rot = dir === 'left' ? 0 : dir === 'down' ? 1 : dir === 'right' ? 2 : 3;
    for (let i = 0; i < rot; i++) g = rotateRight(g);
    g = g.map(slideRow);
    for (let i = 0; i < (4 - rot) % 4; i++) g = rotateRight(g);
    grid = g;
    moves++;
    if (JSON.stringify(grid) !== before) spawn();
    render();
    sendState('move_' + dir);
  }
  function resetGame() {
    grid = [[2,0,0,2],[0,4,0,0],[0,0,0,0],[0,0,0,0]];
    score = 0;
    moves = 0;
    render();
  }
  function render() {
    const board = document.getElementById('board');
    board.innerHTML = '';
    for (let r = 0; r < 4; r++) {
      for (let c = 0; c < 4; c++) {
        const v = grid[r][c];
        const cell = document.createElement('div');
        cell.className = 'cell t' + v;
        cell.textContent = v ? String(v) : '';
        board.appendChild(cell);
      }
    }
    document.getElementById('score').textContent = String(score);
    document.getElementById('moves').textContent = String(moves);
    document.getElementById('status').textContent =
      `Score: ${score} | Moves: ${moves} — keep merging tiles!`;
  }
  document.getElementById('new-game').addEventListener('click', () => {
    newGameClicks++;
    resetGame();
    document.getElementById('board').focus();
    sendState('new_game');
  });
  window.addEventListener('keydown', (ev) => {
    const keyMap = {
      ArrowLeft: 'left', a: 'left', A: 'left',
      ArrowRight: 'right', d: 'right', D: 'right',
      ArrowUp: 'up', w: 'up', W: 'up',
      ArrowDown: 'down', s: 'down', S: 'down',
    };
    const dir = keyMap[ev.key];
    if (dir) {
      ev.preventDefault();
      moveDir(dir);
    }
  });
  resetGame();
  sendState('loaded');
</script>
</body>
</html>"""

_HTML_COMPOSE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Compose Mail - Draft</title>
<style>
  body { font-family: Segoe UI, sans-serif; background: #f3f6fc; padding: 36px; }
  .card { max-width: 640px; margin: 0 auto; background: #fff; border-radius: 12px;
          padding: 24px; box-shadow: 0 4px 16px rgba(0,0,0,0.08); }
  h2 { margin: 0 0 16px 0; color: #1f2937; }
  label { display: block; font-weight: 600; margin: 10px 0 4px 0; color: #374151; }
  input, textarea { width: 100%; box-sizing: border-box; padding: 10px; font-size: 15px;
                    border: 1px solid #cbd5e1; border-radius: 8px; }
  button { margin-top: 14px; background: #1a73e8; color: #fff; border: none;
           padding: 11px 22px; border-radius: 8px; font-size: 15px; font-weight: 600; }
  #banner { margin-top: 12px; font-weight: 700; color: #047857; }
</style>
</head>
<body>
  <div class="card">
    <h2>New Message</h2>
    <label for="to-input">To</label>
    <input id="to-input" type="email" aria-label="To" placeholder="To" />
    <label for="subject-input">Subject</label>
    <input id="subject-input" type="text" aria-label="Subject" placeholder="Subject" />
    <label for="body-input">Message body</label>
    <textarea id="body-input" rows="5" aria-label="Message body"
              placeholder="Message body"></textarea>
    <button id="save-draft" type="button">Save Draft</button>
    <div id="banner"></div>
  </div>
<script>
  document.getElementById('save-draft').addEventListener('click', () => {
    const payload = {
      to: document.getElementById('to-input').value,
      subject: document.getElementById('subject-input').value,
      body: document.getElementById('body-input').value,
    };
    document.getElementById('banner').textContent = 'Draft saved cleanly!';
    document.title = 'Draft Saved - Compose Mail';
    fetch('/api/compose_save', {method: 'POST', body: JSON.stringify(payload)});
  });
</script>
</body>
</html>"""


class _DemoHandler(BaseHTTPRequestHandler):
    def __init__(self, state: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        self.demo_state = state
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def do_GET(self) -> None:
        html = _HTML_COMPOSE if self.path.startswith("/compose") else _HTML_2048
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b"{}"
        with contextlib.suppress(Exception):
            data = json.loads(body.decode("utf-8"))
            if isinstance(data, dict):
                if self.path.startswith("/api/2048_state"):
                    self.demo_state["2048"] = data
                elif self.path.startswith("/api/compose_save"):
                    self.demo_state["compose"] = data
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


@contextlib.contextmanager
def _serve_skydive_demos() -> Any:
    state: dict[str, Any] = {"2048": {}, "compose": {}}
    handler_cls = partial(_DemoHandler, state)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thr = threading.Thread(target=server.serve_forever, daemon=True)
    thr.start()
    try:
        port = server.server_address[1]
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def _cap_frame(w: int = 1280, h: int = 720, byte_tag: bytes = b"FRAME") -> ViewportCapture:
    return ViewportCapture(b"\xff\xd8\xff\xe0" + byte_tag, 0, 0, w, h)


def test_skydive_uia_game_guard_arrows_and_takeover_offline(
    monkeypatch: Any,
    qtbot: Any,
) -> None:
    """Verify UIA partial-verb rejection, arrow batches, TargetIndicatorOverlay, and takeover."""
    world = WorldStateTracker()
    world.update_foreground(7, "2048 Game - Chrome", "chrome.exe", (0, 0, 1280, 720))
    world.update_elements(
        7,
        [
            ElementNode(7, "button", "New tab", bounds=(300, 6, 360, 34), invokable=True),
            ElementNode(7, "button", "Back", bounds=(18, 42, 48, 72), invokable=True),
            ElementNode(7, "button", "New message", bounds=(40, 180, 140, 220), invokable=True),
        ],
    )
    # "New Game" MUST NOT hijack Chrome's "New tab" via single generic verb overlap ("New").
    assert (
        world.resolve_element(
            "New Game",
            hint_xy=(762.0, 220.0),
            viewport_bounds=(0, 0, 1280, 720),
        )
        is None
    )
    exact_tab = world.resolve_element("New tab")
    assert exact_tab is not None and exact_tab.name == "New tab"
    compose_btn = world.resolve_element(
        "New message", hint_xy=(70.0, 275.0), viewport_bounds=(0, 0, 1280, 720)
    )
    assert compose_btn is not None and compose_btn.name == "New message"

    # Repeatable arrow/game hotkeys and `;`-separated sequences must NOT hit [STOP:].
    keys_sent: list[str] = []

    def _send_key(k: str) -> str:
        keys_sent.append(k)
        return f"Pressed {k}."

    monkeypatch.setattr(harness_module, "send_desktop_hotkey", _send_key)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    cursor_state = {"pos": (400, 400)}
    highlights: list[tuple[int, int, int, int, str]] = []

    harness = FifiHarness(
        capture_fn=lambda: _cap_frame(),
        fg_fn=lambda: (7, "2048 Game - Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _o, _l: ["2048 Game - Chrome"],
        click_fn=lambda _px, _py, _btn, _c: True,
        drag_fn=lambda _sx, _sy, _ex, _ey: True,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
        cursor_pos_fn=lambda: cursor_state["pos"],
        on_target_highlight=lambda sx, sy, ex, ey, lbl: highlights.append((sx, sy, ex, ey, lbl)),
    )
    for _ in range(4):
        out = harness.execute_tool("press_hotkey", {"keys": "down"})
        assert not out.text.startswith("[STOP:")
    seq_out = harness.execute_tool("press_hotkey", {"keys": "up; left; down; right"})
    assert not seq_out.text.startswith("[STOP:")
    assert len(keys_sent) == 5

    # Non-repeatable hotkeys still get deduplicated by ActionLedger.
    assert not harness.execute_tool("press_hotkey", {"keys": "ctrl+s"}).text.startswith("[STOP:")
    assert harness.execute_tool("press_hotkey", {"keys": "ctrl+s"}).text.startswith("[STOP:")

    # Click emits Skydive TargetIndicatorOverlay signal + tracks cursor; human jump triggers pause.
    indicator = TargetIndicatorOverlay()
    qtbot.addWidget(indicator)
    indicator.show_target_signal.emit(300, 350, 420, 460, "Click Fill")
    click_out = harness.execute_tool(
        "click_screen",
        {"x": 312, "y": 486, "label": "Game Grid", "coordinate_only": True},
    )
    assert "Clicked Game Grid" in click_out.text
    assert highlights and highlights[-1][4] == "Game Grid"
    harness._auto_cursor_at = time.monotonic() - 1.0  # bypass 0.20s settle floor cleanly
    cursor_state["pos"] = (750, 400)  # +350 px user mouse takeover!
    moved = harness.check_user_mouse_takeover()
    assert moved == (750, 400)

    # TaskLoop pauses for user takeover cleanly, then finishes once resumed.
    steps_run = {"count": 0}

    class _TwoStepPlanner:
        def decide(
            self, _goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            if not evidence:
                return PlannerDecision(
                    "steps",
                    steps=(
                        ActionStep("click_screen", {"x": 312, "y": 486, "coordinate_only": True}),
                        ActionStep("press_hotkey", {"keys": "up; left"}),
                    ),
                )
            if user_answer == "continue":
                return PlannerDecision("done", summary="Resumed after mouse release.")
            return PlannerDecision("done", summary="Completed.")

    class _TakeoverExec:
        def execute(self, step: ActionStep) -> StepEvidence:
            steps_run["count"] += 1
            if steps_run["count"] == 1:
                cursor_state["pos"] = (720, 400)  # Simulate user moving mouse after step 1.
                return StepEvidence(step, True, "Clicked.")
            return StepEvidence(step, True, "Done.")

    takeover_calls = {"n": 0}

    def _takeover_check() -> str | None:
        takeover_calls["n"] += 1
        if takeover_calls["n"] == 2:
            return "Paused because user moved mouse."
        return None

    loop = TaskLoop(_TwoStepPlanner(), _TakeoverExec(), mouse_takeover_fn=_takeover_check)
    paused = loop.run("Play 2048")
    assert paused.state is TaskState.WAITING_FOR_USER
    assert "moved mouse" in paused.summary.lower()
    resumed = loop.resume("continue")
    assert resumed.state is TaskState.DONE


def test_skydive_voice_delegation_to_muse_offline(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify GeminiLiveAgent delegates multi-step task via start_task and pushes completion."""
    import subprocess as sp_mod

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fake_cli = tmp_path / "opencode-cli.exe"
    fake_cli.write_text("", encoding="utf-8")

    sys_prompt = build_fifi_system_prompt()
    assert "start_task" in sys_prompt
    assert "2048" in sys_prompt

    def _fake_run(_cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        stdout = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_voice_muse"}),
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": "ses_voice_muse",
                        "part": {
                            "type": "text",
                            "text": (
                                '{"action":"done","reason":"2048 score reached 32",'
                                '"intent_confidence":97,"understood_intent":"Play 2048"}'
                            ),
                        },
                    }
                ),
            ]
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(sp_mod, "run", _fake_run)
    completer = OpenCodeSessionCompleter("opencode/muse-ember-1.1-free#max", cli_path=fake_cli)
    harness = FifiHarness(
        capture_fn=lambda: _cap_frame(),
        fg_fn=lambda: (7, "2048 Game - Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _o, _l: ["2048 Game - Chrome"],
        click_fn=lambda *_a: True,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
    )
    tm = TaskManager(
        lambda: ChatCompletionsPlanner(completer, lambda: _cap_frame(), model_name="muse"),
        HarnessStepExecutor(harness),
    )
    harness.attach_task_manager(tm)

    live_agent = GeminiLiveAgent(
        live_config=GeminiLiveConfig(api_key="test-key"),
        audio_config=AudioConfig(speaker_verify_enabled=False),
        harness=harness,
        bus=EventBus(),
        log=SessionLogger(path=tmp_path / "live.log", default_stdout=False),
        recorder=SessionRecorder(enabled=False),
    )
    assert live_agent._live_cfg.stream_vision_fps == 2.0

    def _on_trace(ev: PlannerTraceEvent) -> None:
        if ev.phase == "task_finished" and live_agent.has_active_voice_task:
            if ev.task_state in {"done", "failed", "cancelled"}:
                live_agent.clear_active_voice_task()
            live_agent.notify_background_event(f"{ev.task_state}: {ev.decision_summary}")

    tm.add_trace_listener(_on_trace)

    async def _run_call() -> str:
        send_q: asyncio.Queue[str] = asyncio.Queue()
        pkt = {
            "toolCall": {
                "functionCalls": [
                    {
                        "id": "tc1",
                        "name": "start_task",
                        "args": {
                            "goal": "Play 2048 in Chrome",
                            "intent_confidence": 96,
                            "understood_intent": "Play 2048 autonomously",
                            "clarification_question": "",
                        },
                    }
                ]
            }
        }
        await live_agent.handle_server_packet(pkt, send_q)
        raw_resp = ""
        while not send_q.empty():
            raw_resp = await send_q.get()
        res = tm.wait(timeout=5.0)
        assert res is not None and res.state is TaskState.DONE
        return raw_resp

    resp_json = asyncio.run(_run_call())
    assert "Started task-" in resp_json
    assert len(live_agent._pending_notifications) == 1
    assert "2048 score reached 32" in live_agent._pending_notifications[0]


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_2048_game_e2e() -> None:
    """Live Skydive E2E: open 2048 in Chrome, verify UIA focus/click, play & increase score."""
    cfg = FifiConfig.load()
    log = SessionLogger()
    log.start_session()
    recorder = SessionRecorder(enabled=True)
    recorder.start_session()
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    out_dir = local_app / "fifi" / "cache" / "skydive_2048_e2e"
    out_dir.mkdir(parents=True, exist_ok=True)

    with _serve_skydive_demos() as (base_url, demo_state):
        core = _build_core_runtime(cfg, log, recorder, init_planner=True)
        try:
            tm = core.task_manager
            assert tm is not None, "Planner must be configured for live 2048 E2E."
            url = f"{base_url}/2048"
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

            goal = (
                f"In Chrome on {url} (already open), click the 'New Game' button once "
                "(label='New Game', never click Chrome's 'New tab' button), then play 2048 by "
                "sending multi-move hotkey sequences (like 'left; up; right; down') until Score "
                "is at least 16 and Moves is at least 4."
            )

            def _on_trace(ev: PlannerTraceEvent) -> None:
                if ev.phase == "sending" and ev.sent_images:
                    (out_dir / f"turn_{ev.turn_index:02d}_sent.jpg").write_bytes(
                        ev.sent_images[0].jpeg_bytes
                    )

            tm.add_trace_listener(_on_trace)
            tm.submit_input(goal)
            res = tm.wait(timeout=240.0)
            if res is None:
                tm.cancel()
                tm.wait(timeout=10.0)
                pytest.fail("Timed out waiting for live 2048 E2E.")
            cap = core.harness.capture_screen()
            if cap is not None:
                (out_dir / "final_2048.jpg").write_bytes(cap.jpeg_bytes)
            assert res.state is TaskState.DONE, f"2048 failed: {res.summary} ({res.question})"
            assert all("Clicked New tab" not in e.output for e in res.evidence), (
                "Regression: 'New Game' hijacked Chrome 'New tab'!"
            )
            g2048 = demo_state.get("2048") or {}
            score = int(g2048.get("score") or 0)
            moves = int(g2048.get("moves") or 0)
            ng_clicks = int(g2048.get("new_game_clicks") or 0)
            print(f"[SKYDIVE 2048 E2E] score={score} moves={moves} data={g2048}", flush=True)
            assert ng_clicks >= 1, f"Expected New Game click to hit page button, got {g2048}"
            assert moves >= 4 and score >= 16, f"Expected live 2048 progress, got {g2048}"
        finally:
            core.close()


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_compose_draft_e2e() -> None:
    """Live Skydive E2E: compose recipient, subject, and 3-line haiku in Chrome composer."""
    cfg = FifiConfig.load()
    log = SessionLogger()
    log.start_session()
    recorder = SessionRecorder(enabled=True)
    recorder.start_session()
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    out_dir = local_app / "fifi" / "cache" / "skydive_compose_e2e"
    out_dir.mkdir(parents=True, exist_ok=True)

    with _serve_skydive_demos() as (base_url, demo_state):
        core = _build_core_runtime(cfg, log, recorder, init_planner=True)
        try:
            tm = core.task_manager
            assert tm is not None, "Planner must be configured for live Compose E2E."
            url = f"{base_url}/compose"
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

            goal = (
                f"In Chrome on {url} (already open), enter To='alice@example.com' (label='To'), "
                "Subject='Morning Haiku' (label='Subject'), write a short haiku about sunshine in "
                "the 'Message body' field, then click 'Save Draft'."
            )

            def _on_trace(ev: PlannerTraceEvent) -> None:
                if ev.phase == "sending" and ev.sent_images:
                    (out_dir / f"turn_{ev.turn_index:02d}_sent.jpg").write_bytes(
                        ev.sent_images[0].jpeg_bytes
                    )

            tm.add_trace_listener(_on_trace)
            tm.submit_input(goal)
            res = tm.wait(timeout=240.0)
            if res is None:
                tm.cancel()
                tm.wait(timeout=10.0)
                pytest.fail("Timed out waiting for live Compose E2E.")
            cap = core.harness.capture_screen()
            if cap is not None:
                (out_dir / "final_compose.jpg").write_bytes(cap.jpeg_bytes)
            assert res.state is TaskState.DONE, f"Compose failed: {res.summary} ({res.question})"
            saved = demo_state.get("compose") or {}
            print(f"[SKYDIVE COMPOSE E2E] saved={saved}", flush=True)
            assert saved.get("to") == "alice@example.com"
            assert "haiku" in str(saved.get("subject", "")).lower() or bool(saved.get("subject"))
            assert len(str(saved.get("body", "")).strip()) >= 12
        finally:
            core.close()
