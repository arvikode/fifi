"""Skydive-inspired E2E tests: 2048 game, composer, voice delegation, & takeover guard."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from fifi.config import AudioConfig, FifiConfig, GeminiLiveConfig
from fifi.core.app import _build_core_runtime, create_voice_task_trace_listener
from fifi.core.cu_planner import ChatCompletionsPlanner, OpenCodeSessionCompleter
from fifi.core.planner_trace import PlannerTraceEvent
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.task_loop import (
    ActionStep,
    PlannerDecision,
    StepEvidence,
    TaskLoop,
    TaskResult,
    TaskState,
)
from fifi.core.task_manager import TaskManager
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.events import AgentState, EventBus, ResponseEvent, StateChangedEvent, TranscriptEvent
from fifi.live.gemini_live import (
    GeminiLiveAgent,
    _is_self_echo,
    build_fifi_system_prompt,
    encode_client_content_text,
)
from fifi.tools import fifi_harness as harness_module
from fifi.tools.fifi_harness import (
    FifiHarness,
    HarnessStepExecutor,
    ViewportCapture,
    jpegs_region_diff,
)
from fifi.tools.screen import _EXTENDED_VIRTUAL_KEYS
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


_HTML_VIDEO_SCRUB = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Demo Video Player - 00:00 / 01:00</title>
<style>
  body { font-family: Segoe UI, sans-serif; background: #111827; color: #f9fafb;
         display: flex; flex-direction: column; align-items: center; padding: 24px; }
  canvas { border-radius: 12px; border: 2px solid #334155; background: #0f172a; }
  .controls { display: flex; align-items: center; gap: 14px; width: 720px; margin-top: 14px; }
  #scrubber { flex: 1; height: 28px; cursor: pointer; }
  button { background: #2563eb; color: #fff; border: none; padding: 9px 14px;
           border-radius: 6px; font-weight: 700; cursor: pointer; }
  #scene-label { margin-top: 10px; font-size: 18px; font-weight: 700; color: #38bdf8; }
</style>
</head>
<body>
  <canvas id="frame" width="720" height="380"></canvas>
  <div class="controls">
    <button id="step-back" type="button">Back 5s</button>
    <input id="scrubber" type="range" min="0" max="60" value="0" aria-label="Video Timeline" />
    <button id="step-fwd" type="button">Forward 5s</button>
    <span id="timecode">00:00 / 01:00</span>
  </div>
  <div id="scene-label">Scene: Desk Review (No Glasses)</div>
<script>
  let curSec = 0;
  function hasGlasses(t) { return t >= 35 && t <= 44; }
  function sceneName(t) {
    if (t < 16) return 'Scene: Desk Review (No Glasses)';
    if (t < 35) return 'Scene: Outdoor Walk (No Glasses)';
    if (t <= 44) return 'Scene: PUTTING ON DARK SUNGLASSES';
    return 'Scene: Closing Sunset Credits (No Glasses)';
  }
  function drawFrame(t) {
    const ctx = document.getElementById('frame').getContext('2d');
    const glasses = hasGlasses(t);
    ctx.fillStyle = glasses ? '#0c4a6e' : (t < 16 ? '#1e293b' : '#312e81');
    ctx.fillRect(0, 0, 720, 380);
    // Draw speaker head and shoulders clearly.
    ctx.fillStyle = '#334155';
    ctx.beginPath();
    ctx.ellipse(360, 340, 120, 90, 0, Math.PI, 2 * Math.PI);
    ctx.fill();
    ctx.fillStyle = '#f1c27d';
    ctx.beginPath();
    ctx.arc(360, 175, 76, 0, 2 * Math.PI);
    ctx.fill();
    if (glasses) {
      // Bold black sunglasses across eyes with bridge.
      ctx.fillStyle = '#09090b';
      ctx.fillRect(306, 152, 46, 26);
      ctx.fillRect(368, 152, 46, 26);
      ctx.fillRect(352, 160, 16, 6);
    } else {
      ctx.fillStyle = '#111827';
      ctx.beginPath();
      ctx.arc(330, 165, 8, 0, 2 * Math.PI);
      ctx.arc(390, 165, 8, 0, 2 * Math.PI);
      ctx.fill();
    }
    ctx.strokeStyle = '#7c2d12';
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.arc(360, 200, 22, 0.15 * Math.PI, 0.85 * Math.PI);
    ctx.stroke();
    ctx.fillStyle = glasses ? '#fde047' : '#e2e8f0';
    ctx.font = 'bold 26px Segoe UI';
    const secStr = String(t).padStart(2, '0');
    ctx.fillText(`t = 00:${secStr} / 01:00`, 24, 42);
    ctx.fillText(glasses ? 'SUNGLASSES DETECTED' : 'NO SUNGLASSES', 24, 354);
  }
  function setSec(t) {
    curSec = Math.max(0, Math.min(60, Math.round(t)));
    document.getElementById('scrubber').value = String(curSec);
    const secStr = String(curSec).padStart(2, '0');
    document.getElementById('timecode').textContent = `00:${secStr} / 01:00`;
    document.getElementById('scene-label').textContent = sceneName(curSec);
    document.title = `Demo Video Player - 00:${secStr}`;
    drawFrame(curSec);
    fetch('/api/video_state', {
      method: 'POST',
      body: JSON.stringify({t: curSec, has_sunglasses: hasGlasses(curSec)})
    });
  }
  document.getElementById('scrubber').addEventListener(
    'input', (e) => setSec(Number(e.target.value))
  );
  document.getElementById('step-back').addEventListener('click', () => setSec(curSec - 5));
  document.getElementById('step-fwd').addEventListener('click', () => setSec(curSec + 5));
  window.addEventListener('keydown', (ev) => {
    if (ev.key === 'ArrowRight') { ev.preventDefault(); setSec(curSec + 5); }
    else if (ev.key === 'ArrowLeft') { ev.preventDefault(); setSec(curSec - 5); }
  });
  setSec(0);
</script>
</body>
</html>"""

_RSS_FEED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Fifi Skydive Demo Feed</title>
    <item><title>Skydive Plays 2048 Using Arrow Sequences</title></item>
    <item><title>Gemini 4 Live Streams Continuous Desktop Frames</title></item>
    <item><title>Muse Ember Runs Stateful OpenCode Tasks Free</title></item>
    <item><title>Win32 Extended Scan Codes Fix Chrome Arrow Input</title></item>
  </channel>
</rss>"""

_HTML_FLOWCHART = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Excalidraw Demo - Cookie Delivery Flowchart</title>
<style>
  body { font-family: Arial, sans-serif; background: #f8fafc; margin: 0; padding: 20px; }
  .bar { display: flex; gap: 10px; align-items: center; margin-bottom: 12px; }
  input { padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; width: 220px; }
  button { padding: 8px 14px; border: 0; border-radius: 6px; background: #6366f1;
           color: #fff; font-weight: 700; cursor: pointer; }
  canvas { border: 2px solid #cbd5e1; background: #fff; border-radius: 8px; display: block; }
  #fc-status { margin-top: 8px; color: #334155; font-weight: 700; }
</style>
</head>
<body>
  <div class="bar">
    <input id="node-label" aria-label="Node label" placeholder="Node text..." value="">
    <button id="add-box">Add Node</button>
    <button id="add-arrow">Connect Arrow</button>
    <span id="counts">Nodes: 0 | Arrows: 0</span>
  </div>
  <canvas id="fc-canvas" width="760" height="400"></canvas>
  <div id="fc-status">Ready to draw Cookie Delivery flowchart</div>
<script>
  const cv = document.getElementById('fc-canvas');
  const ctx = cv.getContext('2d');
  const state = { nodes: [], arrows: 0, strokes: 0, labels: [] };
  let drawing = false;
  function sync() {
    document.getElementById('counts').textContent =
      `Nodes: ${state.nodes.length} | Arrows: ${state.arrows}`;
    document.getElementById('fc-status').textContent =
      `Cookie Flowchart active (${state.nodes.length} nodes, ${state.arrows} arrows)`;
    fetch('/api/flowchart_state', { method: 'POST', body: JSON.stringify(state) });
  }
  function drawScene() {
    ctx.clearRect(0, 0, cv.width, cv.height);
    ctx.strokeStyle = '#1e293b'; ctx.lineWidth = 2; ctx.font = 'bold 16px Arial';
    state.nodes.forEach((n) => {
      ctx.fillStyle = '#e0e7ff';
      ctx.fillRect(n.x, n.y, 170, 64);
      ctx.strokeRect(n.x, n.y, 170, 64);
      ctx.fillStyle = '#0f172a';
      ctx.fillText(n.label.slice(0, 18), n.x + 14, n.y + 38);
    });
    for (let i = 0; i + 1 < state.nodes.length && i < state.arrows; i++) {
      const a = state.nodes[i], b = state.nodes[i + 1];
      ctx.beginPath();
      ctx.moveTo(a.x + 170, a.y + 32);
      ctx.lineTo(b.x, b.y + 32);
      ctx.stroke();
    }
  }
  document.getElementById('add-box').addEventListener('click', () => {
    const inp = document.getElementById('node-label');
    const lbl = (inp.value || '').trim() || `Cookie Step ${state.nodes.length + 1}`;
    const idx = state.nodes.length;
    state.nodes.push({ x: 40 + (idx % 3) * 230, y: 60 + Math.floor(idx / 3) * 120, label: lbl });
    state.labels.push(lbl);
    inp.value = '';
    drawScene(); sync();
  });
  document.getElementById('add-arrow').addEventListener('click', () => {
    state.arrows += 1;
    drawScene(); sync();
  });
  cv.addEventListener('mousedown', (e) => {
    drawing = true;
    const r = cv.getBoundingClientRect();
    ctx.beginPath(); ctx.moveTo(e.clientX - r.left, e.clientY - r.top);
  });
  cv.addEventListener('mousemove', (e) => {
    if (!drawing) return;
    const r = cv.getBoundingClientRect();
    ctx.lineTo(e.clientX - r.left, e.clientY - r.top);
    ctx.stroke();
  });
  cv.addEventListener('mouseup', () => {
    if (drawing) { drawing = false; state.strokes += 1; sync(); }
  });
  sync();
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
        content_type = "text/html; charset=utf-8"
        if self.path.startswith("/compose"):
            body_text = _HTML_COMPOSE
        elif self.path.startswith("/video_player"):
            body_text = _HTML_VIDEO_SCRUB
        elif self.path.startswith("/flowchart"):
            body_text = _HTML_FLOWCHART
        elif self.path.startswith("/rss.xml"):
            body_text = _RSS_FEED_XML
            content_type = "application/rss+xml; charset=utf-8"
        else:
            body_text = _HTML_2048
        raw = body_text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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
                elif self.path.startswith("/api/video_state"):
                    self.demo_state["video"] = data
                elif self.path.startswith("/api/flowchart_state"):
                    self.demo_state["flowchart"] = data
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")


@contextlib.contextmanager
def _serve_skydive_demos() -> Any:
    state: dict[str, Any] = {"2048": {}, "compose": {}, "video": {}}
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
    esc_state = {"pressed": False}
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
        esc_pressed_fn=lambda: esc_state["pressed"],
        on_target_highlight=lambda sx, sy, ex, ey, lbl: highlights.append((sx, sy, ex, ey, lbl)),
    )
    assert {0x25, 0x26, 0x27, 0x28} <= _EXTENDED_VIRTUAL_KEYS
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
    # Double-tap Esc triggers user abort cleanly once automated esc cooldown expires.
    esc_state["pressed"] = True
    assert harness.check_user_interrupt() is not None  # detects mouse move or 1st esc edge
    cursor_state["pos"] = (312, 486)
    harness.reset_auto_cursor()
    harness._last_auto_esc_at = 0.0
    assert harness.check_user_escape_abort() is False  # first Esc press alone waits for 2nd tap
    assert harness.check_user_escape_abort() is True  # second Esc press triggers abort!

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


def _canvas_pixel_stats(jpeg_bytes: bytes) -> tuple[int, int]:
    """Return `(dark_outline_pixels, chromatic_fill_pixels)` inside Paint's canvas region."""
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        crop = rgb.crop((int(w * 0.20), int(h * 0.25), int(w * 0.80), int(h * 0.90)))
        pixels = crop.load()
        assert pixels is not None
        dark_outline = 0
        chromatic = 0
        cw, ch = crop.size
        for y in range(0, ch, 2):
            for x in range(0, cw, 2):
                px = pixels[x, y]
                assert isinstance(px, tuple)
                r, g, b = px[0], px[1], px[2]
                if r < 60 and g < 60 and b < 60:
                    dark_outline += 1
                if max(r, g, b) - min(r, g, b) > 40:
                    chromatic += 1
        return dark_outline, chromatic


def _run_live_planner_task(
    cache_name: str,
    goal: str,
    *,
    setup_fn: Any = None,
    timeout: float = 240.0,
) -> tuple[TaskResult, bytes | None, list[bytes]]:
    """Shared runner for live Skydive E2E tests saving turn frames under LOCALAPPDATA."""
    cfg = FifiConfig.load()
    log = SessionLogger()
    log.start_session()
    recorder = SessionRecorder(enabled=True)
    recorder.start_session()
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    out_dir = local_app / "fifi" / "cache" / cache_name
    out_dir.mkdir(parents=True, exist_ok=True)
    core = _build_core_runtime(cfg, log, recorder, init_planner=True)
    frames: list[bytes] = []
    try:
        tm = core.task_manager
        assert tm is not None, f"Planner must be configured for {cache_name}."
        if setup_fn is not None:
            setup_fn(core)

        def _on_trace(ev: PlannerTraceEvent) -> None:
            if ev.phase == "sending" and ev.sent_images:
                jpg = ev.sent_images[0].jpeg_bytes
                (out_dir / f"turn_{ev.turn_index:02d}_sent.jpg").write_bytes(jpg)
                frames.append(jpg)
            elif ev.phase == "action_finished":
                for j, act in enumerate(ev.actions):
                    if act.after_image is not None:
                        (out_dir / f"turn_{ev.turn_index:02d}_after_{j}.jpg").write_bytes(
                            act.after_image.jpeg_bytes
                        )
                        frames.append(act.after_image.jpeg_bytes)

        tm.add_trace_listener(_on_trace)
        tm.submit_input(goal)
        res = tm.wait(timeout=timeout)
        if res is None:
            tm.cancel()
            tm.wait(timeout=10.0)
            pytest.fail(f"Timed out waiting for live E2E '{cache_name}'.")
        final_cap = core.harness.capture_screen()
        fallback_jpg = frames[-1] if frames else None
        final_bytes = final_cap.jpeg_bytes if final_cap is not None else fallback_jpg
        if final_bytes is not None:
            (out_dir / "final.jpg").write_bytes(final_bytes)
        return res, final_bytes, frames
    finally:
        core.close()


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_2048_game_e2e() -> None:
    """Live Skydive E2E: open 2048 in Chrome, verify UIA focus/click, play & increase score."""
    with _serve_skydive_demos() as (base_url, demo_state):
        url = f"{base_url}/2048"

        def _setup(core: Any) -> None:
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

        goal = (
            f"In Chrome on {url} (already open), click the 'New Game' button once "
            "(label='New Game', never click Chrome's 'New tab' button), then play 2048 by "
            "sending multi-move hotkey sequences (like 'left; up; right; down') until Score "
            "is at least 16 and Moves is at least 4."
        )
        res, _final, _frames = _run_live_planner_task("skydive_2048_e2e", goal, setup_fn=_setup)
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


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_real_play2048_web_e2e() -> None:
    """Live Skydive E2E against the real public play2048.co website in Chrome."""
    before_bytes: dict[str, bytes | None] = {"jpg": None}

    def _setup(core: Any) -> None:
        core.harness.execute_tool(
            "browser_action", {"action": "open_url", "value": "https://play2048.co"}
        )
        time.sleep(1.8)
        cap0 = core.harness.capture_screen()
        before_bytes["jpg"] = cap0.jpeg_bytes if cap0 is not None else None

    goal = (
        "On play2048.co in Chrome (already open), ALWAYS start by clicking 'New Game' "
        "(and confirm any 'Start a New Game' / 'New Game' confirmation prompt if one appears) so "
        "the game resets fresh, dismiss any cookie/modal overlay if shown, click the 2048 board "
        "center (coordinate_only=True) to focus, and then play arrow hotkey sequences "
        "(such as 'left; up; right; down') until the visible SCORE reaches at least 16."
    )
    t_wall = time.monotonic()
    res, final_bytes, _frames = _run_live_planner_task(
        "skydive_real_play2048_e2e", goal, setup_fn=_setup
    )
    elapsed = time.monotonic() - t_wall
    assert res.state is TaskState.DONE, f"Real play2048.co failed: {res.summary} ({res.question})"
    assert all("Clicked New tab" not in e.output for e in res.evidence)
    assert any(e.step.tool == "press_hotkey" and e.ok for e in res.evidence), (
        "Expected live arrow hotkeys to be played on play2048.co rather than returning immediately"
    )
    board_diff = jpegs_region_diff(
        before_bytes["jpg"], final_bytes, 500.0, 450.0, rx_norm=260.0, ry_norm=260.0
    )
    print(
        f"[SKYDIVE REAL PLAY2048] state={res.state.value} board_diff={board_diff:.3f} "
        f"elapsed={elapsed:.1f}s",
        flush=True,
    )
    assert board_diff >= 0.8, (
        f"Expected visible board tile movement on play2048.co, got {board_diff}"
    )
    assert elapsed < 140.0, f"Expected reasonable 2048 turnaround <140s, took {elapsed:.1f}s"


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_video_scrub_e2e() -> None:
    """Live Skydive E2E: scrub a video timeline until the speaker puts on dark sunglasses."""
    with _serve_skydive_demos() as (base_url, demo_state):
        url = f"{base_url}/video_player"

        def _setup(core: Any) -> None:
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

        goal = (
            f"In Chrome on {url} (already open), scrub the video timeline (clicking 'Forward 5s', "
            "pressing 'right' arrow sequences, or clicking the Video Timeline bar) until you "
            "visibly see SUNGLASSES on the speaker ('SUNGLASSES DETECTED'), stop on that frame, "
            "and state the exact timestamp."
        )
        res, _final, _frames = _run_live_planner_task(
            "skydive_video_scrub_e2e", goal, setup_fn=_setup
        )
        assert res.state is TaskState.DONE, f"Video scrub failed: {res.summary} ({res.question})"
        vstate = demo_state.get("video") or {}
        print(f"[SKYDIVE VIDEO SCRUB E2E] video_state={vstate} summary={res.summary}", flush=True)
        assert vstate.get("has_sunglasses") is True, (
            f"Expected timeline stopped inside sunglasses segment (35..44s), got {vstate}"
        )


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Skydive E2E requires Windows")
def test_live_skydive_compose_draft_e2e() -> None:
    """Live Skydive E2E: compose recipient, subject, and 3-line haiku in Chrome composer."""
    with _serve_skydive_demos() as (base_url, demo_state):
        url = f"{base_url}/compose"

        def _setup(core: Any) -> None:
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

        goal = (
            f"In Chrome on {url} (already open), enter To='alice@example.com' (label='To'), "
            "Subject='Morning Haiku' (label='Subject'), write a short haiku about sunshine in "
            "the 'Message body' field, then click 'Save Draft'."
        )
        res, _final, _frames = _run_live_planner_task(
            "skydive_compose_e2e", goal, setup_fn=_setup
        )
        assert res.state is TaskState.DONE, f"Compose failed: {res.summary} ({res.question})"
        saved = demo_state.get("compose") or {}
        print(f"[SKYDIVE COMPOSE E2E] saved={saved}", flush=True)
        assert saved.get("to") == "alice@example.com"
        assert "haiku" in str(saved.get("subject", "")).lower() or bool(saved.get("subject"))
        assert len(str(saved.get("body", "")).strip()) >= 12


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Windows GUI workflow E2E requires Windows")
def test_live_skydive_rss_workflow_e2e() -> None:
    """Live Skydive E2E (MacStories Challenge): build & run an RSS digest script in PowerShell."""
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    rss_dir = local_app / "fifi" / "cache" / "skydive_rss_e2e"
    rss_dir.mkdir(parents=True, exist_ok=True)
    digest_path = rss_dir / "digest.md"
    if digest_path.exists():
        digest_path.unlink()

    with _serve_skydive_demos() as (base_url, _demo_state):
        rss_url = f"{base_url}/rss.xml"
        cmd_snippet = (
            f"$r=[xml](Invoke-WebRequest '{rss_url}' -UseBasicParsing).Content; "
            f"$r.rss.channel.item.title | Out-File -Encoding utf8 '{digest_path}'; "
            f"Get-Content '{digest_path}'"
        )

        def _setup(core: Any) -> None:
            core.harness.execute_tool(
                "window_control", {"action": "open", "app_name": "powershell"}
            )
            time.sleep(1.0)

        goal = (
            f"In the open PowerShell window, type and run this exact RSS reader automation command "
            f"(press_enter=True): {cmd_snippet} — verify that all 4 RSS feed titles print on "
            "screen before finishing."
        )
        res, _final, _frames = _run_live_planner_task(
            "skydive_rss_e2e", goal, setup_fn=_setup
        )
        assert res.state is TaskState.DONE, f"RSS workflow failed: {res.summary} ({res.question})"
        assert digest_path.exists(), f"Expected RSS digest written at {digest_path}"
        content = digest_path.read_text(encoding="utf-8", errors="replace")
        print(f"[SKYDIVE RSS E2E] digest=\n{content}", flush=True)
        assert "Skydive Plays 2048" in content
        assert "Muse Ember" in content


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="MS Paint E2E requires Windows")
def test_live_skydive_paint_clock_e2e() -> None:
    """Live Skydive E2E: sketch and color an analog clock showing 3 o'clock in MS Paint."""
    subprocess.run(
        ["taskkill", "/F", "/IM", "mspaint.exe"], capture_output=True, check=False, timeout=3
    )
    time.sleep(0.5)
    goal = (
        "Open MS Paint and draw a colorful analog clock showing 3 o'clock inside the canvas "
        "(Black closed circular/polygonal clock frame ~260 units wide, Yellow clock face fill, "
        "Black center dot + vertical 12-o'clock minute hand + horizontal 3-o'clock hour hand)."
    )
    res, final_bytes, frames = _run_live_planner_task(
        "skydive_paint_clock_e2e", goal, timeout=360.0
    )
    assert res.state is TaskState.DONE, f"Paint clock failed: {res.summary} ({res.question})"
    drags_ok = [e for e in res.evidence if e.ok and e.step.tool == "drag_screen"]
    assert drags_ok, "Expected verified drag_screen clock outlines."
    canvas_jpg = final_bytes or (frames[-1] if frames else b"")
    try:
        assert canvas_jpg
        dark_outline, chromatic = _canvas_pixel_stats(canvas_jpg)
        print(
            f"[SKYDIVE PAINT CLOCK E2E] steps={res.verified_steps}/{len(res.evidence)} "
            f"dark_outline={dark_outline} chromatic={chromatic}",
            flush=True,
        )
        assert dark_outline >= 120, f"Expected dark clock frame & hands, got {dark_outline}"
        assert chromatic >= 1000, f"Expected colorful clock face, got {chromatic}"
    finally:
        subprocess.run(
            ["taskkill", "/F", "/IM", "mspaint.exe"], capture_output=True, check=False, timeout=3
        )


def test_live_observer_supervisor_nudge_and_silent_progress_offline(
    tmp_path: Path,
) -> None:
    """Verify silent context updates, compression payload, & autonomous Live nudge_task."""
    nudge_seen: list[str] = []
    click_started = threading.Event()
    step_gate = threading.Event()
    turn_idx = 0

    def _cap_frame() -> ViewportCapture:
        buf = io.BytesIO()
        Image.new("RGB", (320, 180), (245, 245, 245)).save(buf, format="JPEG", quality=80)
        return ViewportCapture(buf.getvalue(), 0, 0, 320, 180)

    def _completer(messages: list[dict[str, Any]]) -> str:
        nonlocal turn_idx
        turn_idx += 1
        user_txt = str(messages[-1].get("content") or "")
        if "LIVE SCREEN OBSERVER FEEDBACK" in user_txt:
            nudge_seen.append(user_txt)
            return json.dumps(
                {
                    "action": "done",
                    "reason": "Fixed course via Live nudge.",
                    "intent_confidence": 96,
                    "understood_intent": "Finish 2048",
                }
            )
        if turn_idx == 1:
            return json.dumps(
                {
                    "action": "click",
                    "x": 400,
                    "y": 400,
                    "label": "Start Game",
                    "coordinate_only": True,
                    "reason": "Focus board",
                    "intent_confidence": 96,
                    "understood_intent": "Click 2048 board",
                }
            )
        return json.dumps(
            {
                "action": "done",
                "reason": "Completed without nudge.",
                "intent_confidence": 96,
                "understood_intent": "Finish 2048",
            }
        )

    def _blocking_click(*_a: Any) -> bool:
        click_started.set()
        step_gate.wait(timeout=3.0)
        return True

    harness = FifiHarness(
        capture_fn=_cap_frame,
        fg_fn=lambda: (7, "2048 Game - Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _o, _l: ["2048 Game - Chrome"],
        click_fn=_blocking_click,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
    )
    tm = TaskManager(
        lambda: ChatCompletionsPlanner(_completer, _cap_frame, model_name="muse"),
        HarnessStepExecutor(harness),
    )
    harness.attach_task_manager(tm)
    live_agent = GeminiLiveAgent(
        live_config=GeminiLiveConfig(api_key="test-key"),
        audio_config=AudioConfig(speaker_verify_enabled=False),
        harness=harness,
        bus=EventBus(),
        log=SessionLogger(path=tmp_path / "sup.log", default_stdout=False),
        recorder=SessionRecorder(enabled=False),
    )
    setup = live_agent.build_setup_payload("gemini-4-live")["setup"]
    assert setup["contextWindowCompression"] == {"slidingWindow": {}}
    silent_pkt = json.loads(encode_client_content_text("Step ok", turn_complete=False))
    assert silent_pkt["clientContent"]["turnComplete"] is False

    tm.add_trace_listener(create_voice_task_trace_listener(live_agent))

    async def _drive() -> str:
        send_q: asyncio.Queue[str] = asyncio.Queue()
        start_pkt = {
            "toolCall": {
                "functionCalls": [
                    {
                        "id": "st1",
                        "name": "start_task",
                        "args": {
                            "goal": "Play 2048",
                            "intent_confidence": 96,
                            "understood_intent": "Play 2048",
                            "clarification_question": "",
                        },
                    }
                ]
            }
        }
        await live_agent.handle_server_packet(start_pkt, send_q)
        assert click_started.wait(timeout=3.0)
        nudge_pkt = {
            "toolCall": {
                "functionCalls": [
                    {
                        "id": "nd1",
                        "name": "nudge_task",
                        "args": {"feedback": "Board not focused; click center first"},
                    }
                ]
            }
        }
        await live_agent.handle_server_packet(nudge_pkt, send_q)
        step_gate.set()
        res = tm.wait(timeout=5.0)
        assert res is not None and res.state is TaskState.DONE
        out_items: list[str] = []
        while not send_q.empty():
            out_items.append(await send_q.get())
        return "\n".join(out_items)

    tool_log = asyncio.run(_drive())
    assert "Queued observation" in tool_log
    assert nudge_seen and "Board not focused" in nudge_seen[0]
    assert not live_agent.has_active_voice_task
    assert len(live_agent._pending_context_notes) >= 1
    assert any("DONE:" in note for note in live_agent._pending_notifications)


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Live Voice+Planner E2E requires Windows")
def test_live_gemini_supervisor_and_planner_compose_e2e() -> None:
    """Full live Gemini 4 Live (eyes/voice) + Muse Ember (planner) supervision E2E."""
    cfg = FifiConfig.load()
    if not cfg.live.api_key.strip():
        pytest.skip("GEMINI_API_KEY / VOICE_API_KEY not configured for live Gemini test.")

    class _NullPlayer:
        def __init__(self, sample_rate: int, stop_event: threading.Event) -> None:
            self.sample_rate = sample_rate
            self.stop_event = stop_event

        @property
        def has_queued_audio(self) -> bool:
            return False

        def start(self) -> None:
            return

        def push(self, _pcm_mono: Any) -> None:
            return

        def finish_and_close(self) -> None:
            return

    with _serve_skydive_demos() as (base_url, demo_state):
        url = f"{base_url}/compose"
        log = SessionLogger()
        log.start_session()
        rec = SessionRecorder(enabled=False)
        core = _build_core_runtime(cfg, log, rec, init_planner=True)
        bus = EventBus()
        replies: list[str] = []
        connected_evt = threading.Event()
        bus.subscribe(
            StateChangedEvent,
            lambda ev: connected_evt.set()
            if (ev.state is AgentState.IDLE and "Fifi live" in ev.detail)
            else None,
        )
        bus.subscribe(ResponseEvent, lambda ev: replies.append(ev.reply))
        live_agent = GeminiLiveAgent(
            live_config=cfg.live,
            audio_config=cfg.audio,
            harness=core.harness,
            bus=bus,
            log=log,
            recorder=rec,
            memory=core.memory,
            skills=core.skills,
            mic=None,
            voice_gate_mode="off",
            playback_factory=_NullPlayer,  # type: ignore[arg-type]
            intent_confidence_threshold=cfg.computer_use.intent_confidence_threshold,
        )
        try:
            tm = core.task_manager
            assert tm is not None
            tm.add_trace_listener(create_voice_task_trace_listener(live_agent))
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": url})
            time.sleep(0.9)

            live_agent.start()
            assert connected_evt.wait(timeout=15.0), "Gemini Live failed to connect in 15s"
            live_agent.notify_background_event(
                f"[USER REQUEST] Please start a background task now via start_task with goal: "
                f"\"In Chrome on {url} (already open), enter To='bob@example.com' (label='To'), "
                "Subject='Live Check' (label='Subject'), write a brief 2-line greeting about "
                "mountains in 'Message body', then click 'Save Draft'.\""
            )

            deadline = time.monotonic() + 240.0
            while time.monotonic() < deadline and not tm.current_task_id:
                time.sleep(0.25)
            assert tm.current_task_id, "Gemini Live did not invoke start_task within deadline."
            res = tm.wait(timeout=max(20.0, deadline - time.monotonic()))
            assert res is not None and res.state is TaskState.DONE, (
                f"Live supervised task failed: {res}"
            )
            saved = demo_state.get("compose") or {}
            print(
                f"[LIVE SUPERVISOR + PLANNER] saved={saved} "
                f"live_frame={core.harness._last_live_jpeg is not None}",
                flush=True,
            )
            assert saved.get("to") == "bob@example.com", f"Unexpected saved compose: {saved}"
            assert saved.get("subject") == "Live Check"
            assert len(str(saved.get("body") or "").strip()) >= 8
            assert core.harness._last_live_jpeg is not None
        finally:
            live_agent.stop()
            core.close()


def test_debug_run_regressions_offline(tmp_path: Path) -> None:
    """Verify debug-run regressions: self-echo drop, warmup nudge guard, focus/takeover reset."""
    # 1. Self-echo drops spoken assistant phrases without suppressing genuine user commands.
    now = time.monotonic()
    history = [("i ve paused the music for you", now - 2.0)]
    assert _is_self_echo("I've paused the music for you.", history, now) is True
    assert _is_self_echo("Pause it", history, now) is False
    assert _is_self_echo("Search for Dua Lipa", history, now) is False

    # 2. GeminiLiveAgent ignores echo transcripts and blocks accidental tool calls.
    cap_buf = io.BytesIO()
    Image.new("RGB", (320, 180), (245, 245, 245)).save(cap_buf, format="JPEG", quality=80)
    static_cap = ViewportCapture(cap_buf.getvalue(), 0, 0, 320, 180)
    cursor_pos = {"xy": (1460, 27)}
    bus = EventBus()
    tx_seen: list[str] = []
    bus.subscribe(TranscriptEvent, lambda ev: tx_seen.append(ev.text) if ev.is_final else None)

    harness = FifiHarness(
        capture_fn=lambda: static_cap,
        fg_fn=lambda: (7, "2048 Game - Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _o, _l: ["2048 Game - Chrome"],
        click_fn=lambda *_a: True,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        cursor_pos_fn=lambda: cursor_pos["xy"],
    )
    # Board focus clicks do NOT emit misleading '[WARN: Screen pixels look unchanged]'.
    board_click = harness.execute_tool(
        "click_screen",
        {"x": 500, "y": 488, "label": "2048 board", "coordinate_only": True},
    )
    assert "[WARN:" not in board_click.text

    live_agent = GeminiLiveAgent(
        live_config=GeminiLiveConfig(api_key="test-key"),
        audio_config=AudioConfig(speaker_verify_enabled=False),
        harness=harness,
        bus=bus,
        log=SessionLogger(path=tmp_path / "echo.log", default_stdout=False),
        recorder=SessionRecorder(enabled=False),
    )

    async def _run_echo_turn() -> str:
        send_q: asyncio.Queue[str] = asyncio.Queue()
        await live_agent.handle_server_packet(
            {"serverContent": {"outputTranscription": {"text": "I've paused the music for you."}}},
            send_q,
        )
        await live_agent.handle_server_packet({"serverContent": {"turnComplete": True}}, send_q)
        await live_agent.handle_server_packet(
            {"serverContent": {"inputTranscription": {"text": "I've paused the music for you."}}},
            send_q,
        )
        await live_agent.handle_server_packet(
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "echo1",
                            "name": "media_control",
                            "args": {
                                "action": "pause",
                                "intent_confidence": 95,
                                "understood_intent": "Pause",
                                "clarification_question": "",
                            },
                        }
                    ]
                }
            },
            send_q,
        )
        items: list[str] = []
        while not send_q.empty():
            items.append(await send_q.get())
        return "\n".join(items)

    echo_resp = asyncio.run(_run_echo_turn())
    assert "self_echo" in echo_resp
    assert tx_seen == []

    # 3. TaskManager resets stale pre-task cursor on start & suppresses Turn-1 warmup checkpoints.
    step_gate = threading.Event()
    turn_calls = 0

    def _planner_fn(_msgs: list[dict[str, Any]]) -> str:
        nonlocal turn_calls
        turn_calls += 1
        step_gate.wait(timeout=2.0)
        return json.dumps(
            {
                "action": "done",
                "reason": "Completed cleanly",
                "intent_confidence": 96,
                "understood_intent": "Done",
            }
        )

    tm = TaskManager(
        lambda: ChatCompletionsPlanner(_planner_fn, lambda: static_cap, model_name="muse"),
        HarnessStepExecutor(harness),
        mouse_takeover_fn=harness.check_user_interrupt,
        on_task_reset=harness.reset_auto_cursor,
    )
    harness.attach_task_manager(tm)
    harness._last_auto_cursor = (250, 820)
    harness._auto_cursor_at = time.monotonic() - 10.0
    assert harness.check_user_mouse_takeover() == (1460, 27)
    tm.start("Open Excalidraw")
    assert harness.check_user_mouse_takeover() is None  # reset on start prevented false takeover!
    assert tm.nudge("First nudge").startswith("Queued observation")
    assert "wait for the planner turn" in tm.nudge("Spam nudge").lower()
    step_gate.set()
    res = tm.wait(timeout=3.0)
    assert res is not None and res.state is TaskState.DONE

    # Turn-1 WARN checkpoint must NOT wake Gemini Live prematurely.
    live_agent._pending_notifications.clear()
    live_agent._voice_task_active = True
    listener = create_voice_task_trace_listener(live_agent)
    listener(
        PlannerTraceEvent(
            task_id="task-9",
            turn_index=1,
            phase="action_finished",
            goal="Play 2048",
            received_short="Clicked 2048 board",
            actions=(),
        )
    )
    assert len(live_agent._pending_notifications) == 0

    # 4. UTF-8 BOM on line 1 of .env must not break key lookup.
    from fifi.config import _parse_dotenv

    bom_env = tmp_path / ".env"
    bom_env.write_bytes(b"\xef\xbb\xbfVOICE_API_KEY=bom-secret\nPLANNER_MODEL=opencode/muse\n")
    parsed = _parse_dotenv(bom_env)
    assert parsed["VOICE_API_KEY"] == "bom-secret"
    assert parsed["PLANNER_MODEL"] == "opencode/muse"


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Chrome Flowchart E2E requires Windows")
def test_live_debug_run_navigation_from_other_tab_flowchart_e2e() -> None:
    """Debug-mirrored E2E: stale cursor + other page open -> navigate() cleanly -> flowchart."""
    with _serve_skydive_demos() as (base_url, demo_state):
        start_url = f"{base_url}/video_player"
        fc_url = f"{base_url}/flowchart"

        def _setup(core: Any) -> None:
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": start_url})
            time.sleep(0.9)
            # Simulate a pre-task cursor jump before start_task runs (like 14:41:54 debug log).
            core.harness._last_auto_cursor = (250, 820)
            core.harness._auto_cursor_at = time.monotonic() - 5.0

        goal = (
            f"In Chrome (currently open on a different page), navigate directly to {fc_url} "
            "using navigate/open_url (do NOT click the Chrome address bar manually), enter "
            "'Cookie Order' into the 'Node label' field, click 'Add Node', then add one more "
            "node and click 'Connect Arrow' so at least 2 nodes and 1 arrow appear on the canvas."
        )
        t_wall = time.monotonic()
        res, _final, _frames = _run_live_planner_task(
            "debug_flowchart_e2e", goal, timeout=180.0, setup_fn=_setup
        )
        elapsed = time.monotonic() - t_wall
        assert res.state is TaskState.DONE, f"Flowchart E2E failed: {res.summary} ({res.question})"
        fc_state = demo_state.get("flowchart") or {}
        print(
            f"[DEBUG FLOWCHART E2E] elapsed={elapsed:.1f}s state={fc_state}",
            flush=True,
        )
        assert res.evidence and res.evidence[0].step.tool == "browser_action", (
            f"Expected direct browser_action navigate first, got {res.evidence[0].step.tool}"
        )
        assert len(fc_state.get("nodes") or []) >= 2, f"Expected >=2 flowchart nodes: {fc_state}"
        assert int(fc_state.get("arrows") or 0) >= 1, f"Expected >=1 arrow: {fc_state}"


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Live Voice+YouTube+2048 E2E requires Windows")
def test_live_debug_run_voice_youtube_search_and_2048_speed_e2e() -> None:
    """Debug-mirrored full-stack E2E: YouTube search nav check + proactive Voice->2048 speed."""
    cfg = FifiConfig.load()
    if not cfg.live.api_key.strip():
        pytest.skip("GEMINI_API_KEY / VOICE_API_KEY not configured for live Gemini test.")

    class _NullPlayer:
        def __init__(self, sample_rate: int, stop_event: threading.Event) -> None:
            self.sample_rate = sample_rate
            self.stop_event = stop_event

        @property
        def has_queued_audio(self) -> bool:
            return False

        def start(self) -> None:
            return

        def push(self, _pcm_mono: Any) -> None:
            return

        def finish_and_close(self) -> None:
            return

    with _serve_skydive_demos() as (base_url, demo_state):
        g_url = f"{base_url}/2048"
        log = SessionLogger()
        log.start_session()
        rec = SessionRecorder(enabled=False)
        core = _build_core_runtime(cfg, log, rec, init_planner=True)
        bus = EventBus()
        replies: list[str] = []
        connected_evt = threading.Event()
        bus.subscribe(
            StateChangedEvent,
            lambda ev: connected_evt.set()
            if (ev.state is AgentState.IDLE and "Fifi live" in ev.detail)
            else None,
        )
        bus.subscribe(ResponseEvent, lambda ev: replies.append(ev.reply))
        live_agent = GeminiLiveAgent(
            live_config=cfg.live,
            audio_config=cfg.audio,
            harness=core.harness,
            bus=bus,
            log=log,
            recorder=rec,
            memory=core.memory,
            skills=core.skills,
            mic=None,
            voice_gate_mode="off",
            playback_factory=_NullPlayer,  # type: ignore[arg-type]
            intent_confidence_threshold=cfg.computer_use.intent_confidence_threshold,
        )
        try:
            tm = core.task_manager
            assert tm is not None
            tm.add_trace_listener(create_voice_task_trace_listener(live_agent))

            # Part 1: Reproduce 14:39:52 YouTube Search ("Search for Dua Lipa") & verify navigation!
            core.harness.execute_tool(
                "browser_action", {"action": "open_url", "value": "https://www.youtube.com"}
            )
            time.sleep(1.5)
            yt_out = core.harness.execute_tool(
                "browser_action", {"action": "search_youtube", "value": "Dua Lipa"}
            )
            fg_title_after_yt = core.harness.foreground_window_title().lower()
            print(
                f"[DEBUG YT SEARCH E2E] title={fg_title_after_yt!r} "
                f"out={yt_out.text.splitlines()[0]!r}",
                flush=True,
            )
            assert not fg_title_after_yt.startswith("file:///"), (
                f"Chrome omnibox dropped URL scheme prefix: title={fg_title_after_yt!r}"
            )
            yt_hwnd = int(core.harness._fg_fn()[0] or 0)
            from fifi.tools.fifi_harness import _chrome_has_search_url

            assert "dua" in fg_title_after_yt or _chrome_has_search_url(yt_hwnd, "Dua Lipa"), (
                f"YouTube search failed to land on Dua Lipa results: title={fg_title_after_yt!r}"
            )

            # Part 2: Switch to /2048, simulate stale pre-task cursor, demand proactive start_task!
            core.harness.execute_tool("browser_action", {"action": "open_url", "value": g_url})
            time.sleep(0.9)
            core.harness._last_auto_cursor = (100, 100)
            core.harness._auto_cursor_at = time.monotonic() - 5.0

            t_wall = time.monotonic()
            live_agent.start()
            assert connected_evt.wait(timeout=15.0), "Gemini Live failed to connect in 15s"
            live_agent.notify_background_event(
                f"[USER REQUEST] Start playing 2048 right now using start_task with goal: "
                f"\"In Chrome on {g_url} (already open), click 'New Game' once (never Chrome's "
                "'New tab'), then play multi-move hotkey sequences ('left; up; right; down') until "
                "Score is at least 16 and Moves is at least 4.\" Do NOT ask for confirmation."
            )
            deadline = time.monotonic() + 150.0
            while time.monotonic() < deadline and not tm.current_task_id:
                time.sleep(0.25)
            assert tm.current_task_id, "Gemini Live did not proactively start_task."
            res = tm.wait(timeout=max(20.0, deadline - time.monotonic()))
            elapsed = time.monotonic() - t_wall
            assert res is not None and res.state is TaskState.DONE, f"Voice->2048 failed: {res}"
            g2048 = demo_state.get("2048") or {}
            print(
                f"[DEBUG VOICE->2048 SPEED] elapsed={elapsed:.1f}s score={g2048.get('score')} "
                f"moves={g2048.get('moves')}",
                flush=True,
            )
            assert int(g2048.get("score") or 0) >= 16
            assert int(g2048.get("moves") or 0) >= 4
            assert elapsed < 120.0, (
                f"Expected fast Voice->2048 completion <120s, took {elapsed:.1f}s"
            )
        finally:
            live_agent.stop()
            core.close()
