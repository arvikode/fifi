"""Tests for the external Voice-to-Antigravity planner IPC bridge."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from fifi.cli import main as cli_main
from fifi.config import AudioConfig, FifiConfig, GeminiLiveConfig
from fifi.core.app import _build_task_manager, create_voice_task_trace_listener
from fifi.core.episodic_memory import EpisodicMemoryStore
from fifi.core.external_bridge import (
    ExternalBridgePlanner,
    clear_external_bridge,
    read_external_state,
    send_external_reply,
    wait_for_external_request,
)
from fifi.core.memory import UserMemoryStore
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.skills import SkillKnowledgeStore
from fifi.core.task_loop import TaskState
from fifi.core.task_manager import TaskManager
from fifi.events import EventBus
from fifi.live.gemini_live import GeminiLiveAgent
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor


def test_config_infers_external_provider_from_model(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("PLANNER_MODEL", "antigravity")
    monkeypatch.delenv("PLANNER_PROVIDER", raising=False)
    cfg = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg.computer_use.provider == "external"
    assert cfg.computer_use.model == "antigravity"


def test_external_bridge_full_roundtrip_with_nudge_and_resume(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    clear_external_bridge(bridge_dir)
    traces: list[tuple[str, str]] = []
    harness = FifiHarness(
        fg_fn=lambda: (1, "MS Paint", "mspaint.exe", (0, 0, 1280, 720)),
        focus_label_fn=lambda: "",
    )
    live_agent = GeminiLiveAgent(
        live_config=GeminiLiveConfig(api_key="test-key"),
        audio_config=AudioConfig(speaker_verify_enabled=False),
        harness=harness,
        bus=EventBus(),
        log=SessionLogger(path=tmp_path / "ext.log", default_stdout=False),
        recorder=SessionRecorder(enabled=False),
    )

    manager = TaskManager(
        lambda: ExternalBridgePlanner(bridge_dir=bridge_dir, context_fn=lambda g: f"ctx:{g}"),
        HarnessStepExecutor(harness),
    )
    manager.add_trace_listener(lambda ev: traces.append((ev.phase, ev.task_state)))
    live_agent._voice_task_active = True
    manager.add_trace_listener(create_voice_task_trace_listener(live_agent))

    started = manager.start("Open Paint and draw a cute dog")
    assert started.startswith("Started task-1:")

    req1 = wait_for_external_request(timeout=3.0, bridge_dir=bridge_dir)
    assert req1 is not None
    assert req1["goal"] == "Open Paint and draw a cute dog"
    seq1 = int(req1["seq"])

    prog = send_external_reply(
        seq=seq1,
        status="progress",
        summary="Opened Paint canvas",
        bridge_dir=bridge_dir,
    )
    assert prog["ok"] is True
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not live_agent._pending_context_notes:
        time.sleep(0.02)
    assert any("Opened Paint canvas" in note for note in live_agent._pending_context_notes)

    nudge_msg = manager.nudge("Add floppy brown ears next")
    assert nudge_msg.startswith("Queued observation")
    state = read_external_state(bridge_dir=bridge_dir)
    assert state["pending"] is True
    assert state["request"]["nudges"] == ["Add floppy brown ears next"]

    ask_out = send_external_reply(
        seq=seq1,
        status="needs_user",
        question="Should I color the dog golden or brown?",
        options=["Golden", "Brown"],
        bridge_dir=bridge_dir,
    )
    assert ask_out["status"] == "needs_user"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not manager.is_waiting_for_user:
        time.sleep(0.02)
    assert manager.is_waiting_for_user is True
    assert any(
        "Should I color the dog golden or brown?" in m for m in live_agent._pending_notifications
    )

    live_agent._pending_notifications.clear()
    resumed = manager.resume("Golden please")
    assert resumed.startswith("Resuming task-1")

    req2 = wait_for_external_request(after_seq=seq1, timeout=3.0, bridge_dir=bridge_dir)
    assert req2 is not None
    assert "Golden please" in str(req2["user_answer"])
    assert "Add floppy brown ears next" in str(req2["user_answer"])
    seq2 = int(req2["seq"])
    assert seq2 > seq1

    send_external_reply(
        seq=seq2,
        status="done",
        summary="Painted a golden dog in MS Paint.",
        bridge_dir=bridge_dir,
    )
    res = manager.wait(timeout=3.0)
    assert res is not None and res.state is TaskState.DONE
    assert any("DONE: Painted a golden dog" in m for m in live_agent._pending_notifications)
    assert live_agent.has_active_voice_task is False
    assert any(phase == "task_finished" and st == "done" for phase, st in traces)


def test_external_bridge_cancel_unblocks_waiter(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "cancel_bridge"
    harness = FifiHarness(fg_fn=lambda: (1, "Desktop", "explorer.exe", (0, 0, 1280, 720)))
    manager = TaskManager(
        lambda: ExternalBridgePlanner(bridge_dir=bridge_dir),
        HarnessStepExecutor(harness),
    )
    manager.start("Long running task")
    req = wait_for_external_request(timeout=2.0, bridge_dir=bridge_dir)
    assert req is not None
    cancel_msg = manager.cancel()
    assert "Cancel requested" in cancel_msg
    res = manager.wait(timeout=3.0)
    assert res is not None and res.state is TaskState.CANCELLED
    state = read_external_state(bridge_dir=bridge_dir)
    assert state["request"]["cancelled"] is True
    assert state["pending"] is False


def test_external_provider_wiring_ignores_cross_process_cursor(
    monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cfg = FifiConfig(
        memory_path=tmp_path / "mem.json",
        live=GeminiLiveConfig(enabled=True, api_key=""),
    )
    cfg.computer_use.enabled = True
    cfg.computer_use.provider = "external"
    cfg.computer_use.model = "antigravity"

    esc_flag = {"pressed": False}
    harness = FifiHarness(
        fg_fn=lambda: (1, "Paint", "mspaint.exe", (0, 0, 1920, 1080)),
        cursor_pos_fn=lambda: (1600, 900),
        esc_pressed_fn=lambda: esc_flag["pressed"],
    )
    harness._last_auto_cursor = (10, 10)
    harness._auto_cursor_at = time.monotonic() - 10.0

    manager = _build_task_manager(
        config=cfg,
        harness=harness,
        mcp_bridge=None,
        computer_use=None,
        memory=UserMemoryStore(path=tmp_path / "mem.json"),
        episodic=EpisodicMemoryStore(tmp_path / "ep.db"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        log=SessionLogger(path=tmp_path / "wire.log", default_stdout=False),
    )
    assert manager is not None
    assert manager._mouse_takeover_fn is not None
    # Moving the mouse via external MCP does NOT trigger false pause; double-tap Esc does.
    assert manager._mouse_takeover_fn() is None
    esc_flag["pressed"] = True
    assert manager._mouse_takeover_fn() is None
    time.sleep(0.02)
    assert "double-tapped Esc" in (manager._mouse_takeover_fn() or "")


def test_external_cli_commands(tmp_path: Path, capsys: Any) -> None:
    bridge_dir = tmp_path / "cli_bridge"
    assert cli_main(["external-wait", "--timeout", "0.1", "--dir", str(bridge_dir)]) == 2
    capsys.readouterr()

    planner = ExternalBridgePlanner(bridge_dir=bridge_dir)
    done_box: list[Any] = []

    def _run() -> None:
        done_box.append(planner.decide("Check inbox", [], None))

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    assert cli_main(["external-wait", "--timeout", "3.0", "--dir", str(bridge_dir)]) == 0
    wait_payload = json.loads(capsys.readouterr().out)
    assert wait_payload["goal"] == "Check inbox"

    assert (
        cli_main(
            [
                "external-reply",
                "--seq",
                str(wait_payload["seq"]),
                "--status",
                "done",
                "--summary",
                "Inbox checked.",
                "--dir",
                str(bridge_dir),
            ]
        )
        == 0
    )
    reply_payload = json.loads(capsys.readouterr().out)
    assert reply_payload["status"] == "done"
    t.join(timeout=2.0)
    assert done_box and done_box[0].kind == "done"

    assert cli_main(["external-status", "--dir", str(bridge_dir)]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["pending"] is False
