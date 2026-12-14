"""End-to-end test suite for MS Paint dog drawing (offline CI smoke + live integration)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from fifi.config import FifiConfig
from fifi.core.app import _build_core_runtime
from fifi.core.cu_planner import ChatCompletionsPlanner, OpenCodeSessionCompleter
from fifi.core.planner_trace import PlannerTraceEvent
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.task_loop import TaskState
from fifi.core.task_manager import TaskManager
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.tools import fifi_harness as harness_module
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor, ViewportCapture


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


def _render_paint_frame(
    *,
    outlined: bool,
    ear_orange: bool,
    head_yellow: bool,
    active_tool: str = "Pencil",
    active_color: str = "Black",
) -> ViewportCapture:
    """Build a synthetic 640x360 MS Paint viewport frame for offline E2E verification."""
    img = Image.new("RGB", (640, 360), (32, 32, 32))
    draw = ImageDraw.Draw(img)
    # Minimal Ribbon indicators matching mock UIA bounds so Ribbon clicks show real local diffs.
    if active_tool == "Fill":
        draw.rectangle((110, 28, 135, 50), fill=(90, 140, 220))
    if active_color == "Orange":
        draw.rectangle((355, 28, 375, 48), fill=(255, 128, 20))
    elif active_color == "Yellow":
        draw.rectangle((380, 28, 400, 48), fill=(255, 240, 20))
    # White canvas matching normalized bounds x=200..800, y=250..900 -> (128,90)-(512,324).
    draw.rectangle((128, 90, 512, 324), fill=(255, 255, 255))
    if outlined:
        ear_pts = [(205, 130), (235, 120), (235, 190), (200, 175)]
        if ear_orange:
            draw.polygon(ear_pts, fill=(255, 128, 20))
        if head_yellow:
            draw.rectangle((245, 115, 395, 215), fill=(255, 240, 20))
        draw.rectangle((245, 115, 395, 215), outline=(10, 10, 10), width=3)
        draw.polygon(ear_pts, outline=(10, 10, 10), width=3)
        draw.rectangle((260, 215, 380, 295), outline=(10, 10, 10), width=3)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return ViewportCapture(buf.getvalue(), 0, 0, 640, 360)


def test_paint_dog_e2e_workflow_offline(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify the full Paint dog pipeline (session planner -> harness -> TaskManager -> stats)."""
    import subprocess as sp_mod
    import time as time_mod

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fake_cli = tmp_path / "opencode-cli.exe"
    fake_cli.write_text("", encoding="utf-8")

    state: dict[str, Any] = {
        "outlined": False,
        "ear_orange": False,
        "head_yellow": False,
        "tool": "Pencil",
        "color": "Black",
        "turn": 0,
    }
    seen_prompts: list[str] = []
    elems = [
        ElementNode(7, "button", "Fill", bounds=(110, 28, 135, 50), invokable=True),
        ElementNode(7, "button", "Pencil", bounds=(80, 28, 105, 50), invokable=True),
        ElementNode(7, "listitem", "Orange", bounds=(355, 28, 375, 48), invokable=True),
        ElementNode(7, "listitem", "Yellow", bounds=(380, 28, 400, 48), invokable=True),
        ElementNode(7, "canvas", "Paint Canvas", automation_id="image", bounds=(128, 90, 512, 324)),
    ]

    def _capture() -> ViewportCapture:
        return _render_paint_frame(
            outlined=bool(state["outlined"]),
            ear_orange=bool(state["ear_orange"]),
            head_yellow=bool(state["head_yellow"]),
            active_tool=str(state["tool"]),
            active_color=str(state["color"]),
        )

    def _drag(sx: int, sy: int, ex: int, ey: int, **_kw: Any) -> bool:
        del sx, sy, ex, ey
        state["outlined"] = True
        return True

    def _click(px: int, py: int, _button: str = "left", _clicks: int = 1) -> bool:
        if 190 <= px <= 245 and 115 <= py <= 200:
            state["ear_orange"] = True
        elif 245 <= px <= 400 and 115 <= py <= 220:
            state["head_yellow"] = True
        return True

    def _uia_click(label: str, **_kw: Any) -> str:
        low = label.lower()
        if "fill" in low:
            state["tool"] = "Fill"
        elif "orange" in low:
            state["color"] = "Orange"
        elif "yellow" in low:
            state["color"] = "Yellow"
        return f"Clicked {label}."

    dog_outline_path = (
        "385,320->615,320->615,600->385,600->385,320; "
        "320,360->370,335->370,525->315,490->320,360"
    )
    scripted_actions: list[tuple[str, dict[str, Any]]] = [
        (
            "Sketch closed head, ears, and body outlines in Black.",
            {
                "action": "drag",
                "path": dog_outline_path,
                "label": "dog outline",
                "app_name": "paint",
                "plan": "1) draw dog outline 2) select Fill+Orange 3) fill ear 4) fill head Yellow",
                "intent_confidence": 96,
                "understood_intent": "Draw dog outline in MS Paint",
            },
        ),
        (
            "Select Fill tool.",
            {
                "action": "click",
                "x": 192,
                "y": 108,
                "label": "Fill",
                "app_name": "paint",
                "plan": "2) Fill selected -> pick Orange swatch next",
                "intent_confidence": 96,
                "understood_intent": "Select Fill tool",
            },
        ),
        (
            "Select Orange color.",
            {
                "action": "click",
                "x": 570,
                "y": 105,
                "label": "Orange",
                "app_name": "paint",
                "plan": "3) Orange active -> click left ear interior",
                "intent_confidence": 96,
                "understood_intent": "Select Orange swatch",
            },
        ),
        (
            "Fill left ear orange.",
            {
                "action": "click",
                "x": 340,
                "y": 430,
                "label": "left ear interior",
                "coordinate_only": True,
                "app_name": "paint",
                "plan": "4) ear filled orange -> pick Yellow next",
                "intent_confidence": 96,
                "understood_intent": "Fill left ear orange",
            },
        ),
        (
            "Select Yellow color.",
            {
                "action": "click",
                "x": 609,
                "y": 105,
                "label": "Yellow",
                "app_name": "paint",
                "plan": "5) Yellow active -> click head interior",
                "intent_confidence": 96,
                "understood_intent": "Select Yellow swatch",
            },
        ),
        (
            "Fill head yellow.",
            {
                "action": "click",
                "x": 500,
                "y": 455,
                "label": "head interior",
                "coordinate_only": True,
                "app_name": "paint",
                "plan": "6) head filled yellow -> inspect dog before done",
                "intent_confidence": 96,
                "understood_intent": "Fill dog head yellow",
            },
        ),
        (
            "Verify finished colored dog on canvas.",
            {
                "action": "inspect",
                "label": "Paint",
                "plan": "7) visually verify dog artwork",
                "intent_confidence": 98,
                "understood_intent": "Inspect completed Paint canvas",
            },
        ),
        (
            "Cute colored dog is visibly drawn and colored in Paint.",
            {
                "action": "done",
                "reason": "Cute colored dog drawn and filled in MS Paint.",
                "intent_confidence": 99,
                "understood_intent": "Confirm dog drawing complete",
            },
        ),
    ]

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        idx = state["turn"]
        state["turn"] = idx + 1
        seen_prompts.append(cmd[-1])
        thought, payload = scripted_actions[min(idx, len(scripted_actions) - 1)]
        stdout = "\n".join(
            [
                json.dumps({"type": "step_start", "sessionID": "ses_offline_dog"}),
                json.dumps(
                    {
                        "type": "reasoning",
                        "sessionID": "ses_offline_dog",
                        "part": {"type": "reasoning", "text": thought},
                    }
                ),
                json.dumps(
                    {
                        "type": "text",
                        "sessionID": "ses_offline_dog",
                        "part": {"type": "text", "text": json.dumps(payload)},
                    }
                ),
            ]
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(sp_mod, "run", _fake_run)
    monkeypatch.setattr(harness_module, "_collect_uia_elements", lambda *_a, **_kw: list(elems))
    monkeypatch.setattr(harness_module, "click_desktop_control", _uia_click)
    monkeypatch.setattr(harness_module, "_uia_control_is_active", lambda *_a, **_kw: False)
    monkeypatch.setattr(time_mod, "sleep", lambda _s: None)

    world = WorldStateTracker()
    world.update_foreground(7, "Untitled - Paint", "mspaint.exe", (0, 0, 640, 360))
    harness = FifiHarness(
        capture_fn=_capture,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 640, 360)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        click_fn=_click,
        drag_fn=_drag,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    completer = OpenCodeSessionCompleter("opencode/muse-ember-1.1-free#max", cli_path=fake_cli)
    tm = TaskManager(
        lambda: ChatCompletionsPlanner(
            completer,
            _capture,
            context_fn=lambda _g: harness.planner_screen_context(max_chars=1800),
            foreground_fn=harness.foreground_process_name,
            foreground_title_fn=harness.foreground_window_title,
            model_name="opencode/muse-ember-1.1-free#max",
            provider_name="opencode",
        ),
        HarnessStepExecutor(harness),
        max_steps=16,
    )
    tm.submit_input("Open Paint and draw a cute colored dog")
    result = tm.wait(timeout=10.0)
    assert result is not None
    assert result.state == TaskState.DONE
    assert result.verified_steps >= 6
    assert completer.session_id == "ses_offline_dog"
    assert any("TRACKED STATE:" in p and "Paint active tool: Fill" in p for p in seen_prompts)
    assert any("5) Yellow active -> click head interior" in p for p in seen_prompts)

    dark_outline, chromatic = _canvas_pixel_stats(_capture().jpeg_bytes)
    assert dark_outline >= 100
    assert chromatic >= 1000


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="MS Paint E2E requires Windows desktop")
def test_live_paint_dog_drawing_e2e(monkeypatch: Any) -> None:
    """Live desktop + vision-planner E2E: draw and color a cute dog in MS Paint."""
    override_provider = os.environ.get("FIFI_E2E_PLANNER_PROVIDER", "").strip()
    override_model = os.environ.get("FIFI_E2E_PLANNER_MODEL", "").strip()
    if override_provider:
        monkeypatch.setenv("PLANNER_PROVIDER", override_provider)
    if override_model:
        monkeypatch.setenv("PLANNER_MODEL", override_model)

    cfg = FifiConfig.load()
    log = SessionLogger()
    log.start_session()
    recorder = SessionRecorder(enabled=True)
    recorder.start_session()

    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    out_dir = local_app / "fifi" / "cache" / "paint_dog_e2e"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Start from a clean MS Paint slate.
    subprocess.run(
        ["taskkill", "/F", "/IM", "mspaint.exe"],
        capture_output=True,
        check=False,
        timeout=3,
    )
    time.sleep(0.5)

    core = _build_core_runtime(cfg, log, recorder, init_planner=True)
    try:
        tm = core.task_manager
        assert tm is not None, "Planner runtime must be configured for Paint dog E2E."

        paint_frames: list[bytes] = []

        def _on_trace(ev: PlannerTraceEvent) -> None:
            idx = ev.turn_index
            if ev.phase == "sending" and ev.sent_images:
                img_bytes = ev.sent_images[0].jpeg_bytes
                (out_dir / f"turn_{idx:02d}_sent.jpg").write_bytes(img_bytes)
                if "Untitled - Paint" in ev.sent_text:
                    paint_frames.append(img_bytes)
            elif ev.phase == "action_finished":
                for j, act in enumerate(ev.actions):
                    if act.after_image is not None:
                        (out_dir / f"turn_{idx:02d}_after_{j}_{act.tool}.jpg").write_bytes(
                            act.after_image.jpeg_bytes
                        )
                        if "Untitled - Paint" in act.output:
                            paint_frames.append(act.after_image.jpeg_bytes)

        tm.add_trace_listener(_on_trace)
        msg = tm.submit_input("Open Paint and draw a cute colored dog")
        assert msg.startswith("Started"), f"Unexpected task start response: {msg}"

        res = tm.wait(timeout=480.0)
        if res is None:
            tm.cancel()
            res = tm.wait(timeout=15.0)
            pytest.fail("Timed out waiting for live MS Paint dog E2E task completion.")

        assert res.state == TaskState.DONE, (
            f"Expected TaskState.DONE, got {res.state.value}: {res.summary} ({res.question})"
        )
        assert res.verified_steps >= 6, f"Too few verified steps: {res.verified_steps}"

        drags_ok = [e for e in res.evidence if e.ok and e.step.tool == "drag_screen"]
        fills_ok = [
            e
            for e in res.evidence
            if e.ok and e.step.tool == "click_screen" and e.step.args.get("coordinate_only")
        ]
        assert drags_ok, "Expected at least one verified drag_screen dog outline."
        assert len(fills_ok) >= 2, (
            f"Expected at least 2 verified coordinate_only Fill clicks, got {len(fills_ok)}"
        )

        final_fg = core.harness.foreground_process_name().lower()
        final_cap = core.harness.capture_screen() if "mspaint" in final_fg else None
        canvas_jpeg = (
            final_cap.jpeg_bytes
            if final_cap is not None
            else (paint_frames[-1] if paint_frames else b"")
        )
        assert canvas_jpeg, "Expected at least one captured Paint canvas frame."
        (out_dir / "final_paint.jpg").write_bytes(canvas_jpeg)

        dark_outline, chromatic = _canvas_pixel_stats(canvas_jpeg)
        print(
            f"[PAINT E2E] state={res.state.value} steps={res.verified_steps}/{len(res.evidence)} "
            f"dark_outline={dark_outline} chromatic={chromatic} "
            f"saved={out_dir / 'final_paint.jpg'}",
            flush=True,
        )
        assert dark_outline >= 150, (
            f"Expected visible dark outlines on Paint canvas, got {dark_outline}"
        )
        assert chromatic >= 1500, (
            f"Expected chromatic fill pixels on Paint canvas, got {chromatic}"
        )
    finally:
        core.close()
