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
    compute_pinch_ratio,
    default_gesture_cache_dir,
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
    assert cfg.gestures.enabled is True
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


def _make_hand_landmarks(
    index_tip: tuple[float, float] = (0.50, 0.50),
    thumb_tip: tuple[float, float] = (0.68, 0.52),
) -> tuple[tuple[float, float], ...]:
    pts = [(0.50, 0.80 - 0.01 * i) for i in range(21)]
    pts[4] = thumb_tip
    pts[5] = (0.40, 0.60)
    pts[8] = index_tip
    pts[17] = (0.60, 0.60)
    return tuple(pts)


def test_two_hand_cursor_pinch_click_victory_and_thumb_scroll() -> None:
    assert compute_pinch_ratio(_make_hand_landmarks((0.50, 0.50), (0.51, 0.51))) < 0.2
    assert compute_pinch_ratio(_make_hand_landmarks((0.50, 0.50), (0.70, 0.55))) > 0.8

    bus = EventBus()
    events: list[GestureEvent] = []
    bus.subscribe(GestureEvent, events.append)
    cursor_moves: list[tuple[float, float]] = []

    lm_left = _make_hand_landmarks(index_tip=(0.50, 0.50), thumb_tip=(0.72, 0.52))
    lm_left_moved = _make_hand_landmarks(index_tip=(0.67, 0.33), thumb_tip=(0.82, 0.35))
    lm_right_pinch = _make_hand_landmarks(index_tip=(0.25, 0.50), thumb_tip=(0.26, 0.51))
    lm_right_open = _make_hand_landmarks(index_tip=(0.25, 0.50), thumb_tip=(0.45, 0.52))

    obs_seq = [
        GestureObservation(
            gesture="Pointing_Up",
            confidence=0.88,
            landmarks=lm_left,
            hands=(
                HandTrack("Left", "Pointing_Up", 0.88, lm_left, pinch_ratio=1.1, is_pinching=False),
                HandTrack("Right", "None", 0.72, lm_right_open, pinch_ratio=1.0, is_pinching=False),
            ),
        ),
        GestureObservation(
            gesture="Pointing_Up",
            confidence=0.90,
            landmarks=lm_left_moved,
            hands=(
                HandTrack(
                    "Left", "Pointing_Up", 0.90, lm_left_moved, pinch_ratio=1.0, is_pinching=False
                ),
                HandTrack("Right", "None", 0.80, lm_right_pinch, pinch_ratio=0.1, is_pinching=True),
            ),
        ),
        GestureObservation(
            gesture="Pointing_Up",
            confidence=0.91,
            landmarks=lm_left_moved,
            hands=(
                HandTrack(
                    "Left", "Pointing_Up", 0.91, lm_left_moved, pinch_ratio=1.0, is_pinching=False
                ),
                HandTrack("Right", "None", 0.82, lm_right_pinch, pinch_ratio=0.1, is_pinching=True),
            ),
        ),
        # Single-hand tightening pinch (<0.52) freezes cursor move rather than jittering.
        GestureObservation(
            gesture="Pointing_Up",
            confidence=0.85,
            landmarks=lm_left,
            hands=(
                HandTrack(
                    "Left", "Pointing_Up", 0.85, lm_left, pinch_ratio=0.45, is_pinching=False
                ),
            ),
        ),
        GestureObservation(
            gesture="Victory",
            confidence=0.88,
            landmarks=lm_right_open,
            hands=(HandTrack("Right", "Victory", 0.88, lm_right_open),),
        ),
        GestureObservation(
            gesture="Thumb_Up",
            confidence=0.84,
            landmarks=lm_right_open,
            hands=(HandTrack("Right", "Thumb_Up", 0.84, lm_right_open),),
        ),
        GestureObservation(
            gesture="Thumb_Down",
            confidence=0.86,
            landmarks=lm_right_open,
            hands=(HandTrack("Right", "Thumb_Down", 0.86, lm_right_open),),
        ),
    ]

    det = _ScriptedAnalyzer(obs_seq)
    cfg = GestureConfig(
        enabled=True,
        num_hands=2,
        confirm_frames=1,
        click_cooldown_sec=0.3,
        scroll_cooldown_sec=0.25,
    )
    pipe = GesturePipeline(
        cfg,
        bus,
        camera=_FakeCamera(),
        detector=det,
        on_cursor_move=lambda nx, ny: cursor_moves.append((nx, ny)),
    )
    frame = np.zeros((24, 32, 3), dtype=np.uint8)
    for t in (1.0, 1.1, 1.2, 1.3, 2.0, 3.0, 3.4):
        pipe.process_frame(frame, t)

    assert len(GESTURE_GUIDE) >= 5
    assert [e.gesture for e in events] == [
        "pinch_click",
        "right_click",
        "scroll_up",
        "scroll_down",
    ]
    assert events[0].hand == "Right"
    assert len(cursor_moves) == 4
    # Cursor moved right on frames 2-3, then stayed frozen at frame 4 while tightening pinch.
    assert cursor_moves[1][0] > cursor_moves[0][0]
    assert cursor_moves[3] == cursor_moves[2]


def test_desktop_app_executes_gesture_clicks_and_scrolls(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setattr(
        "fifi.core.app.perform_mouse_click",
        lambda button="left": clicks.append(str(button)) or True,
    )
    monkeypatch.setattr(
        "fifi.core.app.perform_mouse_scroll",
        lambda direction, delta=360: scrolls.append(str(direction)) or True,
    )
    try:
        app._handle_gesture(GestureEvent(gesture="pinch_click", confidence=0.9, hand="Left"))
        app._handle_gesture(GestureEvent(gesture="right_click", confidence=0.88, hand="Right"))
        app._handle_gesture(GestureEvent(gesture="scroll_up", confidence=0.84, hand="Right"))
        app._handle_gesture(GestureEvent(gesture="scroll_down", confidence=0.86, hand="Right"))
        assert clicks == ["left", "right"]
        assert scrolls == ["up", "down"]
        assert [a.kind for a in actions] == [
            "gesture_click",
            "gesture_click",
            "gesture_scroll",
            "gesture_scroll",
        ]
    finally:
        app._gesture_pipeline.stop()
        app._deep_llm.close()
        app._llm.close()
