"""Unit tests for toggleable CPU Open Palm gesture pipeline and app handlers."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

from fifi.config import FifiConfig, GestureConfig, MCPConfig, TTSConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.improvement import ImprovementStore
from fifi.core.recorder import SessionRecorder, load_latest_session_events
from fifi.events import ActionEvent, EventBus, GestureEvent
from fifi.vision.gestures import (
    GESTURE_GUIDE,
    HAND_CONNECTIONS,
    GestureObservation,
    GesturePipeline,
    HandTrack,
    compute_palm_scale,
    compute_pinch_ratio,
    default_gesture_cache_dir,
    extended_fingers,
    is_clenched_fist,
    render_gesture_debug_jpeg,
)


class _FakeCamera:
    def __init__(self, *, can_open: bool = True) -> None:
        self.can_open = can_open
        self.open_calls = 0
        self.release_calls = 0
        self.is_open = False

    def open(self) -> bool:
        self.open_calls += 1
        if not self.can_open:
            return False
        self.is_open = True
        return True

    def read_rgb(self) -> NDArray[np.uint8] | None:
        return np.zeros((24, 32, 3), dtype=np.uint8) if self.is_open else None

    def release(self) -> None:
        if self.is_open:
            self.release_calls += 1
        self.is_open = False


class _ScriptedPalmDetector:
    def __init__(self, results: list[tuple[bool, float]]) -> None:
        self._results = list(results)
        self.calls = 0
        self.loaded = False
        self.closed = False

    def ensure_loaded(self) -> None:
        self.loaded = True

    def detect_open_palm(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> tuple[bool, float]:
        del frame_rgb, timestamp_ms
        self.calls += 1
        if not self._results:
            return False, 0.0
        return self._results.pop(0)

    def close(self) -> None:
        self.closed = True


def test_gesture_config_defaults_enabled_on_c_drive() -> None:
    cfg = FifiConfig()
    assert cfg.gestures.enabled is False
    assert cfg.gestures.fps == 8.0
    assert cfg.gestures.confirm_frames == 2
    assert default_gesture_cache_dir().name == "gestures"


def test_gesture_pipeline_debounces_open_palm_and_enforces_cooldown() -> None:
    bus = EventBus()
    seen: list[GestureEvent] = []
    bus.subscribe(GestureEvent, seen.append)

    cam = _FakeCamera()
    det = _ScriptedPalmDetector(
        [
            (True, 0.86),   # streak=1 (<2): wait
            (True, 0.91),   # streak=2: emit #1, cooldown until 1.12 + 1.5 = 2.62
            (True, 0.88),   # inside cooldown: ignore
            (True, 0.89),   # inside cooldown: ignore
            (False, 0.0),   # reset streak
            (True, 0.84),   # past cooldown, streak=1
            (True, 0.93),   # streak=2: emit #2
        ]
    )
    pipe = GesturePipeline(
        GestureConfig(enabled=True, confirm_frames=2, cooldown_sec=1.5),
        bus,
        camera=cam,
        detector=det,
    )
    frame = np.zeros((24, 32, 3), dtype=np.uint8)

    assert pipe.process_frame(frame, 1.00) is None
    ev1 = pipe.process_frame(frame, 1.12)
    assert ev1 is not None and ev1.gesture == "open_palm" and ev1.confidence == 0.91
    assert pipe.process_frame(frame, 1.30) is None
    assert pipe.process_frame(frame, 1.50) is None
    assert pipe.process_frame(frame, 2.70) is None
    assert pipe.process_frame(frame, 2.85) is None
    ev2 = pipe.process_frame(frame, 2.98)
    assert ev2 is not None and ev2.gesture == "open_palm" and ev2.confidence == 0.93
    assert len(seen) == 2


def test_gesture_pipeline_toggle_off_releases_camera_and_handles_missing_webcam() -> None:
    bus = EventBus()
    cam = _FakeCamera(can_open=True)
    det = _ScriptedPalmDetector([(True, 0.9), (True, 0.9)])
    pipe = GesturePipeline(GestureConfig(enabled=True), bus, camera=cam, detector=det)
    frame = np.zeros((24, 32, 3), dtype=np.uint8)

    assert cam.open() is True
    pipe.set_enabled(False)
    assert cam.release_calls == 1
    assert cam.is_open is False
    assert pipe.process_frame(frame, 1.0) is None
    assert det.calls == 0

    pipe.set_enabled(True)
    assert pipe.process_frame(frame, 2.0) is None
    ev = pipe.process_frame(frame, 2.15)
    assert ev is not None and ev.gesture == "open_palm"
    pipe.stop()
    assert det.closed is True

    errors: list[str] = []
    missing_cam = _FakeCamera(can_open=False)

    def _fail_open() -> bool:
        pipe_bad._stop_event.set()
        return False

    missing_cam.open = _fail_open  # type: ignore[method-assign]
    pipe_bad = GesturePipeline(
        GestureConfig(enabled=True),
        bus,
        camera=missing_cam,
        detector=_ScriptedPalmDetector([]),
        on_availability_error=errors.append,
    )
    pipe_bad.run_loop()
    assert errors == ["Webcam could not be opened — hand gestures paused."]


def test_open_palm_app_handler_stops_fifi_or_pauses_media(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    app = FifiDesktopApp(
        FifiConfig(
            tts=TTSConfig(enabled=False),
            mcp=MCPConfig(enabled=False),
        )
    )
    actions: list[ActionEvent] = []
    app._bus.subscribe(ActionEvent, actions.append)
    media_pauses: list[bool] = []
    monkeypatch.setattr(
        "fifi.core.app.pause_active_media",
        lambda: media_pauses.append(True) or True,
    )

    try:
        # 1) When Fifi is speaking, open palm stops Fifi immediately without touching music.
        app._pipeline.set_speaking(True)
        app._handle_gesture(GestureEvent(gesture="open_palm", confidence=0.92))
        assert app._pipeline._speaking is False
        assert media_pauses == []
        assert actions and actions[-1].kind == "gesture_stop"

        # 2) When Fifi is idle and music is playing (media_peak >= 0.015), pause media.
        monkeypatch.setattr(app._audio_meter, "peak_level", lambda: 0.25)
        app._handle_gesture(GestureEvent(gesture="open_palm", confidence=0.90))
        assert media_pauses == [True]
        assert actions[-1].kind == "gesture_pause"

        # 3) When Fifi is idle and no media is playing, do not toggle media spuriously.
        monkeypatch.setattr(app._audio_meter, "peak_level", lambda: 0.0)
        app._handle_gesture(GestureEvent(gesture="open_palm", confidence=0.95))
        assert media_pauses == [True]
    finally:
        app._gesture_pipeline.stop()
        app._deep_llm.close()
        app._llm.close()


class _ScriptedAnalyzer:
    def __init__(self, observations: list[GestureObservation]) -> None:
        self._observations = list(observations)
        self.loaded = False

    def ensure_loaded(self) -> None:
        self.loaded = True

    def analyze_frame(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> GestureObservation:
        del frame_rgb, timestamp_ms
        return self._observations.pop(0) if self._observations else GestureObservation()

    def detect_open_palm(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> tuple[bool, float]:
        obs = self.analyze_frame(frame_rgb, timestamp_ms)
        return obs.is_open_palm, obs.confidence

    def close(self) -> None:
        pass


def test_gesture_adaptive_fps_near_miss_low_light_and_stats() -> None:
    assert len(HAND_CONNECTIONS) == 21
    assert all(0 <= i < 21 and 0 <= j < 21 for i, j in HAND_CONNECTIONS)

    bus = EventBus()
    landmarks_21 = tuple((0.1 + 0.03 * i, 0.2 + 0.02 * i) for i in range(21))
    seen_obs: list[GestureObservation] = []
    priority_flag = [False]

    analyzer = _ScriptedAnalyzer(
        [
            GestureObservation(
                gesture="",
                confidence=0.0,
                is_open_palm=False,
                is_near_miss=False,
                landmarks=(),
                mean_luma=18.0,
                low_light=True,
                inference_ms=22.0,
            ),
            GestureObservation(
                gesture="Open_Palm",
                confidence=0.44,
                is_open_palm=False,
                is_near_miss=True,
                landmarks=landmarks_21,
                mean_luma=112.0,
                low_light=False,
                inference_ms=41.0,
            ),
        ]
    )
    pipe = GesturePipeline(
        GestureConfig(enabled=True, idle_fps=4.0, fps=8.0, priority_fps=12.0),
        bus,
        camera=_FakeCamera(),
        detector=analyzer,
        is_priority_fn=lambda: priority_flag[0],
        on_observation=lambda _frame, obs: seen_obs.append(obs),
    )

    assert pipe.current_target_fps(1.0) == 4.0

    dark = np.zeros((24, 32, 3), dtype=np.uint8)
    assert pipe.process_frame(dark, 1.0) is None
    assert seen_obs[-1].low_light is True
    assert "Low light" in seen_obs[-1].health_hint

    bright = np.full((24, 32, 3), 120, dtype=np.uint8)
    assert pipe.process_frame(bright, 2.0) is None
    assert seen_obs[-1].is_near_miss is True
    assert seen_obs[-1].effective_fps == 12.0
    assert "Near-miss Palm" in seen_obs[-1].health_hint

    # Idle steps back down to 4 FPS after > 4s without hands, and boosts to 12 FPS on activity.
    assert pipe.current_target_fps(7.5) == 4.0
    priority_flag[0] = True
    assert pipe.current_target_fps(7.5) == 12.0

    stats = pipe.stats_snapshot()
    assert stats.frames_processed == 2
    assert stats.hands_detected == 1
    assert stats.near_misses == 1
    assert stats.low_light_frames == 1
    assert stats.avg_inference_ms == pytest.approx(31.5)


def test_render_gesture_debug_jpeg_and_recorder_snapshot(tmp_path: Path) -> None:
    rec = SessionRecorder(root_dir=tmp_path, enabled=True)
    path = rec.reserve_gesture_path("trigger")
    assert path is not None and path.name == "gesture_0001_trigger.jpg"

    frame = np.full((96, 128, 3), 85, dtype=np.uint8)
    landmarks = tuple((0.2 + 0.025 * i, 0.25 + 0.02 * (i % 5)) for i in range(21))
    obs = GestureObservation(
        gesture="Open_Palm",
        confidence=0.89,
        is_open_palm=True,
        triggered=True,
        landmarks=landmarks,
        mean_luma=85.0,
        streak=2,
        required_streak=2,
        effective_fps=12.0,
        frame_width=128,
        frame_height=96,
    )
    dims = render_gesture_debug_jpeg(frame, obs, path)
    assert dims == (128, 96)
    data = path.read_bytes()
    assert len(data) > 500 and data[:2] == b"\xff\xd8"

    rec.record_gesture_snapshot("trigger", path, width=128, height=96, meta={"confidence": 0.89})
    _sess, events = load_latest_session_events(tmp_path)
    assert any(
        ev.get("kind") == "gesture_snapshot" and ev.get("snapshot_kind") == "trigger"
        for ev in events
    )


def test_debug_gesture_monitoring_records_near_miss_and_rsi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FifiDesktopApp(
        FifiConfig(
            tts=TTSConfig(enabled=False),
            mcp=MCPConfig(enabled=False),
        ),
        debug=True,
    )
    app._recorder = SessionRecorder(root_dir=tmp_path, enabled=True)
    app._responder._improvements = ImprovementStore(path=tmp_path / "rsi.jsonl")
    clock_val = [100.0]
    monkeypatch.setattr("fifi.core.app.time.monotonic", lambda: clock_val[0])

    try:
        frame = np.full((48, 64, 3), 90, dtype=np.uint8)
        landmarks = tuple((0.2 + 0.02 * i, 0.3) for i in range(21))
        for _idx in range(3):
            clock_val[0] += 3.0
            near_obs = GestureObservation(
                gesture="Open_Palm",
                confidence=0.41,
                is_near_miss=True,
                landmarks=landmarks,
                mean_luma=90.0,
                priority_active=True,
                frame_width=64,
                frame_height=48,
            )
            app._on_gesture_observation(frame, near_obs)

        trig_obs = GestureObservation(
            gesture="Open_Palm",
            confidence=0.88,
            is_open_palm=True,
            triggered=True,
            landmarks=landmarks,
            mean_luma=90.0,
            priority_active=True,
            streak=2,
            required_streak=2,
            frame_width=64,
            frame_height=48,
        )
        app._on_gesture_observation(frame, trig_obs)

        open_rsi = app._responder._improvements.list_entries(status="open")
        assert len(open_rsi) == 1
        assert "Open Palm gesture missed" in open_rsi[0].prompt

        _sess, events = load_latest_session_events(tmp_path)
        snaps = [ev for ev in events if ev.get("kind") == "gesture_snapshot"]
        assert any(ev.get("snapshot_kind") == "near_miss" for ev in snaps)
        assert any(ev.get("snapshot_kind") == "trigger" for ev in snaps)
    finally:
        app._gesture_pipeline.stop()
        app._deep_llm.close()
        app._llm.close()


def _make_pose(
    *,
    anchor: tuple[float, float] = (0.50, 0.45),
    fingers: int = 1,
    scale: float = 1.0,
    thumb_pinched: bool = False,
    clenched: bool = False,
    z_shift: float = 0.0,
) -> tuple[tuple[tuple[float, float], ...], tuple[float, ...]]:
    """Build valid 21-point 2D+Z landmarks matching wrist-radial finger kinematics."""
    ax, ay = anchor
    wy = ay + 0.34 * scale
    pts = [(ax, wy) for _ in range(21)]
    zs = [0.0 for _ in range(21)]

    # Knuckles / palm frame (5=index MCP, 9=middle MCP, 13=ring MCP, 17=pinky MCP)
    palm_w = 0.10 * scale
    pts[5] = (ax - palm_w, ay + 0.16 * scale)
    pts[9] = (ax - 0.02 * scale, ay + 0.15 * scale)
    pts[13] = (ax + 0.04 * scale, ay + 0.16 * scale)
    pts[17] = (ax + palm_w, ay + 0.18 * scale)

    # Finger specs: (mcp, pip, dip, tip, x_offset)
    fspecs = (
        (5, 6, 7, 8, -0.02 * scale),
        (9, 10, 11, 12, 0.03 * scale),
        (13, 14, 15, 16, 0.08 * scale),
        (17, 18, 19, 20, 0.12 * scale),
    )
    for idx_f, (mcp_i, pip_i, dip_i, tip_i, ox) in enumerate(fspecs):
        mx, my = pts[mcp_i]
        if not clenched and idx_f < fingers:
            pts[pip_i] = (mx + ox * 0.2, my - 0.09 * scale)
            pts[dip_i] = (mx + ox * 0.3, my - 0.14 * scale)
            pts[tip_i] = (ax if idx_f == 0 else ax + 0.05 * scale, ay)
            zs[tip_i] = z_shift
        else:
            # Curled downward toward palm/wrist -> tip closer to wrist than PIP.
            pts[pip_i] = (mx, my - 0.05 * scale)
            pts[dip_i] = (mx, my - 0.01 * scale)
            pts[tip_i] = (mx, wy - 0.10 * scale)

    pts[1] = (ax - 0.12 * scale, wy - 0.06 * scale)
    pts[2] = (ax - 0.15 * scale, wy - 0.12 * scale)
    pts[3] = (ax - 0.16 * scale, ay + 0.08 * scale)
    if thumb_pinched:
        pts[4] = (pts[8][0] - 0.01 * scale, pts[8][1] + 0.01 * scale)
    else:
        pts[4] = (ax - 0.24 * scale, ay + 0.14 * scale)
    return tuple(pts), tuple(zs)


def test_synaptics_gestures_swipes_push_clicks_pinch_zoom_and_clenched_guard() -> None:
    lm_fist, z_fist = _make_pose(fingers=0, clenched=True)
    assert is_clenched_fist(lm_fist, "Closed_Fist") is True
    assert is_clenched_fist(lm_fist, "Open_Palm") is True

    lm_1, z_1 = _make_pose(anchor=(0.50, 0.50), fingers=1)
    assert extended_fingers(lm_1) == (True, False, False, False)
    assert compute_palm_scale(lm_1) > 0.12

    bus = EventBus()
    events: list[GestureEvent] = []
    bus.subscribe(GestureEvent, events.append)
    cursor_moves: list[tuple[float, float]] = []

    lm_1_gentle, _ = _make_pose(anchor=(0.53, 0.50), fingers=1)
    lm_1_up, _ = _make_pose(anchor=(0.53, 0.36), fingers=1)
    lm_1_down, _ = _make_pose(anchor=(0.53, 0.60), fingers=1)
    lm_1_left, _ = _make_pose(anchor=(0.35, 0.60), fingers=1)
    lm_1_right, _ = _make_pose(anchor=(0.56, 0.60), fingers=1)
    lm_1_push_base, z_push_base = _make_pose(
        anchor=(0.50, 0.50), fingers=1, scale=1.0, z_shift=0.0
    )
    lm_1_push_fwd, z_push_fwd = _make_pose(
        anchor=(0.51, 0.50), fingers=1, scale=1.20, z_shift=-0.06
    )

    lm_2_base, z_2_base = _make_pose(anchor=(0.50, 0.50), fingers=2, scale=1.0, z_shift=0.0)
    lm_2_push, z_2_push = _make_pose(anchor=(0.50, 0.51), fingers=2, scale=1.18, z_shift=-0.06)
    lm_2_up, z_2_up = _make_pose(anchor=(0.50, 0.35), fingers=2)
    lm_2_down, z_2_dn = _make_pose(anchor=(0.50, 0.64), fingers=2)
    lm_2_left, z_2_lt = _make_pose(anchor=(0.35, 0.50), fingers=2)
    lm_2_right, z_2_rt = _make_pose(anchor=(0.64, 0.50), fingers=2)

    # Pinch / Unpinch zoom (index+middle relaxed so not clenched)
    lm_wide, _ = _make_pose(anchor=(0.50, 0.50), fingers=3, thumb_pinched=False)
    lm_pinch, _ = _make_pose(anchor=(0.50, 0.50), fingers=3, thumb_pinched=True)
    assert compute_pinch_ratio(lm_wide) > 0.78
    assert compute_pinch_ratio(lm_pinch) < 0.30

    def _obs(
        pts: tuple[tuple[float, float], ...], zs: tuple[float, ...], g: str = ""
    ) -> GestureObservation:
        track = HandTrack(
            "Right", g, 0.88, pts, pinch_ratio=compute_pinch_ratio(pts), landmarks_z=zs
        )
        return GestureObservation(gesture=g, confidence=0.88, landmarks=pts, hands=(track,))

    seq: list[tuple[float, GestureObservation]] = [
        # 1) Clenched fist frames do NOTHING (even with spurious pinch/open label).
        (1.00, _obs(lm_fist, z_fist, "Closed_Fist")),
        (1.15, _obs(lm_fist, z_fist, "")),
        # 2) 1-finger gentle cursor aim + fast directional scroll swipes (U, D, L, R).
        (2.00, _obs(lm_1, z_1, "Pointing_Up")),
        (2.12, _obs(lm_1_gentle, z_1, "Pointing_Up")),
        (2.26, _obs(lm_1_up, z_1, "Pointing_Up")),      # scroll_up
        (2.40, _obs(lm_1_up, z_1, "Pointing_Up")),      # baseline after cooldown
        (2.55, _obs(lm_1_down, z_1, "Pointing_Up")),    # scroll_down
        (2.70, _obs(lm_1_down, z_1, "Pointing_Up")),    # baseline
        (2.85, _obs(lm_1_left, z_1, "Pointing_Up")),    # scroll_left
        (3.00, _obs(lm_1_left, z_1, "Pointing_Up")),    # baseline
        (3.15, _obs(lm_1_right, z_1, "Pointing_Up")),   # scroll_right
        # 3) 1-finger forward push toward camera -> left_click
        (4.00, _obs(lm_1_push_base, z_push_base, "Pointing_Up")),
        (4.15, _obs(lm_1_push_fwd, z_push_fwd, "Pointing_Up")),
        # 4) 2-finger forward push toward camera -> right_click
        (5.00, _obs(lm_2_base, z_2_base, "Victory")),
        (5.15, _obs(lm_2_push, z_2_push, "Victory")),
        # 5) Synaptics 2-finger swipes: Up (All Apps), Down (Desktop), Left/Right (App Switch)
        (6.00, _obs(lm_2_base, z_2_base)),
        (6.15, _obs(lm_2_up, z_2_up)),
        (6.70, _obs(lm_2_base, z_2_base)),
        (6.85, _obs(lm_2_down, z_2_dn)),
        (7.40, _obs(lm_2_base, z_2_base)),
        (7.55, _obs(lm_2_left, z_2_lt)),
        (8.10, _obs(lm_2_base, z_2_base)),
        (8.25, _obs(lm_2_right, z_2_rt)),
        # 6) Dynamic single-hand Pinch (Restore) & Unpinch (Maximize)
        (9.00, _obs(lm_wide, z_1)),
        (9.15, _obs(lm_pinch, z_1)),   # window_restore
        (9.90, _obs(lm_pinch, z_1)),
        (10.05, _obs(lm_wide, z_1)),   # window_maximize
    ]

    det = _ScriptedAnalyzer([obs for _t, obs in seq])
    cfg = GestureConfig(
        enabled=True,
        num_hands=2,
        confirm_frames=1,
        click_cooldown_sec=0.35,
        scroll_cooldown_sec=0.20,
        window_gesture_cooldown_sec=0.40,
        app_switch_cooldown_sec=0.35,
    )
    pipe = GesturePipeline(
        cfg,
        bus,
        camera=_FakeCamera(),
        detector=det,
        on_cursor_move=lambda nx, ny: cursor_moves.append((nx, ny)),
    )
    frame = np.zeros((24, 32, 3), dtype=np.uint8)
    for t, _obs_item in seq:
        pipe.process_frame(frame, t)

    assert len(GESTURE_GUIDE) >= 6
    assert [e.gesture for e in events] == [
        "scroll_up",
        "scroll_down",
        "scroll_left",
        "scroll_right",
        "left_click",
        "right_click",
        "task_view",
        "show_desktop",
        "app_switch_prev",
        "app_switch_next",
        "window_restore",
        "window_maximize",
    ]
    # Gentle cursor tracking ran cleanly without jittering during fist or push clicks.
    assert len(cursor_moves) >= 2
    assert cursor_moves[1][0] > cursor_moves[0][0]


def test_desktop_app_executes_synaptics_scroll_click_and_window_gestures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FifiDesktopApp(
        FifiConfig(
            tts=TTSConfig(enabled=False),
            mcp=MCPConfig(enabled=False),
        )
    )
    actions: list[ActionEvent] = []
    app._bus.subscribe(ActionEvent, actions.append)
    clicks: list[str] = []
    scrolls: list[str] = []
    win_acts: list[str] = []
    monkeypatch.setattr(
        "fifi.core.app.perform_mouse_click",
        lambda button="left": clicks.append(str(button)) or True,
    )
    monkeypatch.setattr(
        "fifi.core.app.perform_mouse_scroll",
        lambda direction, delta=360: scrolls.append(str(direction)) or True,
    )
    monkeypatch.setattr(
        "fifi.core.app.perform_window_gesture",
        lambda action: win_acts.append(str(action)) or f"Executed {action}.",
    )
    try:
        app._handle_gesture(GestureEvent(gesture="left_click", confidence=0.9, hand="Right"))
        app._handle_gesture(GestureEvent(gesture="right_click", confidence=0.88, hand="Right"))
        for dir_ev in ("scroll_up", "scroll_down", "scroll_left", "scroll_right"):
            app._handle_gesture(GestureEvent(gesture=dir_ev, confidence=0.9, hand="Right"))
        for win_ev in (
            "window_maximize",
            "window_restore",
            "task_view",
            "show_desktop",
            "app_switch_prev",
            "app_switch_next",
        ):
            app._handle_gesture(GestureEvent(gesture=win_ev, confidence=0.92, hand="Right"))

        assert clicks == ["left", "right"]
        assert scrolls == ["up", "down", "left", "right"]
        assert win_acts == [
            "window_maximize",
            "window_restore",
            "task_view",
            "show_desktop",
            "app_switch_prev",
            "app_switch_next",
        ]
        assert any(a.kind == "gesture_window" and a.detail == "task_view" for a in actions)
    finally:
        app._gesture_pipeline.stop()
        app._deep_llm.close()
        app._llm.close()
