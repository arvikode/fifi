"""Toggleable CPU-only 2-hand webcam gesture controls (`0 MB VRAM`) via MediaPipe."""

from __future__ import annotations

import contextlib
import ctypes
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import numpy as np
from numpy.typing import NDArray

from fifi.config import GestureConfig
from fifi.events import ErrorEvent, EventBus, GestureEvent

_GESTURE_MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/gesture_recognizer/"
    "gesture_recognizer/float16/1/gesture_recognizer.task"
)
_GESTURE_MODEL_FILENAME = "gesture_recognizer.task"
_VK_MEDIA_PLAY_PAUSE = 0xB3
_KEYEVENTF_KEYUP = 0x0002
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800

# Canonical 21-point MediaPipe hand skeleton topology (thumb, fingers, palm knuckles).
HAND_CONNECTIONS: tuple[tuple[int, int], ...] = (
    (0, 1),
    (1, 2),
    (2, 3),
    (3, 4),
    (0, 5),
    (5, 6),
    (6, 7),
    (7, 8),
    (5, 9),
    (9, 13),
    (13, 17),
    (0, 17),
    (9, 10),
    (10, 11),
    (11, 12),
    (13, 14),
    (14, 15),
    (15, 16),
    (17, 18),
    (18, 19),
    (19, 20),
)

GESTURE_GUIDE: tuple[tuple[str, str, str], ...] = (
    ("Open Palm (either hand)", "Stop Fifi speaking / Pause or Play media", "open_palm"),
    ("Point Index Finger", "Move mouse cursor smoothly across screen", "point_move"),
    (
        "Pinch (Thumb + Index)",
        "Left click at cursor (single hand, or point with one hand and pinch with the other)",
        "pinch_click",
    ),
    ("Victory / Peace (2 fingers)", "Right click at cursor position", "right_click"),
    ("Thumb Up / Thumb Down", "Scroll up / down (or Prev / Next YouTube Short)", "scroll"),
)


def default_gesture_cache_dir() -> Path:
    """Keep MediaPipe gesture task & cache assets under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "gestures"


def compute_frame_luma(frame_rgb: NDArray[np.uint8]) -> float:
    """Estimate Rec.601 frame luminance (`0..255`) using strided subsampling (< 0.1 ms CPU)."""
    if frame_rgb.size == 0:
        return 0.0
    sub = frame_rgb[::4, ::4]
    if sub.ndim == 3 and sub.shape[2] >= 3:
        r = float(np.mean(sub[:, :, 0]))
        g = float(np.mean(sub[:, :, 1]))
        b = float(np.mean(sub[:, :, 2]))
        return 0.299 * r + 0.587 * g + 0.114 * b
    return float(np.mean(sub))


def compute_pinch_ratio(landmarks: tuple[tuple[float, float], ...]) -> float:
    """Return thumb-tip (`4`) to index-tip (`8`) distance normalized by palm scale (`0->9`)."""
    if len(landmarks) < 10:
        return 1.0
    scale = math.hypot(landmarks[9][0] - landmarks[0][0], landmarks[9][1] - landmarks[0][1])
    tip_dist = math.hypot(landmarks[8][0] - landmarks[4][0], landmarks[8][1] - landmarks[4][1])
    return tip_dist / max(scale, 0.05)


@dataclass(frozen=True, slots=True)
class HandTrack:
    """Per-hand 21-point landmarks, handedness, pose classification, and pinch state."""

    handedness: str = ""
    gesture: str = ""
    confidence: float = 0.0
    landmarks: tuple[tuple[float, float], ...] = ()
    pinch_ratio: float = 1.0
    is_pinching: bool = False


@dataclass(frozen=True, slots=True)
class GestureObservation:
    """Per-frame CPU vision telemetry across up to 2 hands plus health signals."""

    gesture: str = ""
    confidence: float = 0.0
    is_open_palm: bool = False
    is_near_miss: bool = False
    triggered: bool = False
    landmarks: tuple[tuple[float, float], ...] = ()
    hands: tuple[HandTrack, ...] = ()
    connections: tuple[tuple[int, int], ...] = HAND_CONNECTIONS
    mean_luma: float = 0.0
    inference_ms: float = 0.0
    effective_fps: float = 8.0
    streak: int = 0
    required_streak: int = 2
    priority_active: bool = False
    low_light: bool = False
    health_hint: str = ""
    active_action: str = ""
    cursor_norm: tuple[float, float] | None = None
    frame_width: int = 0
    frame_height: int = 0


@dataclass(frozen=True, slots=True)
class GestureMonitorStats:
    """Aggregated runtime health & latency telemetry for intelligent gesture monitoring."""

    frames_processed: int = 0
    hands_detected: int = 0
    triggers: int = 0
    near_misses: int = 0
    low_light_frames: int = 0
    avg_inference_ms: float = 0.0
    last_luma: float = 0.0
    effective_fps: float = 8.0


def _build_health_hint(
    *,
    gesture: str,
    confidence: float,
    min_confidence: float,
    is_open_palm: bool,
    is_near_miss: bool,
    triggered: bool,
    low_light: bool,
    mean_luma: float,
    hand_count: int,
    active_action: str = "",
) -> str:
    action_labels = {
        "open_palm": f"Open Palm confirmed ({confidence:.0%})",
        "pinch_click": "Left click (pinch)",
        "right_click": f"Right click ({confidence:.0%})",
        "scroll_up": f"Scrolling up ({confidence:.0%})",
        "scroll_down": f"Scrolling down ({confidence:.0%})",
        "point_move": f"Cursor active ({hand_count}h)",
    }
    if active_action and active_action in action_labels:
        return action_labels[active_action]
    if triggered:
        return f"Open Palm confirmed ({confidence:.0%})"
    if low_light:
        return f"Low light (luma {mean_luma:.0f}) — add light"
    if is_near_miss:
        return f"Near-miss Palm ({confidence:.0%} < {min_confidence:.0%})"
    if is_open_palm:
        return f"Holding Open Palm ({confidence:.0%})"
    if hand_count > 0 and gesture:
        prefix = f"{hand_count} hands • " if hand_count > 1 else ""
        return f"{prefix}{gesture} ({confidence:.0%})"
    if hand_count > 0:
        return f"{hand_count} hand{'s' if hand_count > 1 else ''} tracked"
    return "Scanning for hand"


class FrameGrabber(Protocol):
    """Protocol for toggleable webcam frame capture backends."""

    def open(self) -> bool: ...

    def read_rgb(self) -> NDArray[np.uint8] | None: ...

    def release(self) -> None: ...


class PalmDetector(Protocol):
    """Protocol for CPU hand-gesture classifiers returning `(is_open_palm, score)`."""

    def ensure_loaded(self) -> None: ...

    def detect_open_palm(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> tuple[bool, float]: ...

    def close(self) -> None: ...


@runtime_checkable
class FrameAnalyzer(PalmDetector, Protocol):
    """Extended detector returning multi-hand landmarks and diagnostic telemetry."""

    def analyze_frame(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> GestureObservation: ...


def pause_active_media() -> bool:
    """Toggle system media playback (YouTube, Spotify, etc.) using Windows media play/pause VK."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.keybd_event(_VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
        user32.keybd_event(_VK_MEDIA_PLAY_PAUSE, 0, _KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


def move_cursor_normalized(nx: float, ny: float) -> bool:
    """Move the primary-monitor Windows cursor cleanly using normalized `[0..1]` coords."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        sw = max(1, int(user32.GetSystemMetrics(0)))
        sh = max(1, int(user32.GetSystemMetrics(1)))
        px = max(0, min(sw - 1, round(max(0.0, min(1.0, nx)) * (sw - 1))))
        py = max(0, min(sh - 1, round(max(0.0, min(1.0, ny)) * (sh - 1))))
        return bool(user32.SetCursorPos(px, py))
    except Exception:
        return False


def perform_mouse_click(button: Literal["left", "right"] = "left") -> bool:
    """Trigger a desktop mouse click cleanly at the current cursor position."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        if button == "right":
            user32.mouse_event(_MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
            user32.mouse_event(_MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
        else:
            user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return True
    except Exception:
        return False


def perform_mouse_scroll(direction: Literal["up", "down"], delta: int = 360) -> bool:
    """Scroll the window under the cursor (works across Chrome, YouTube Shorts, Explorer)."""
    if sys.platform != "win32":
        return False
    try:
        amount = abs(int(delta)) if direction == "up" else -abs(int(delta))
        ctypes.windll.user32.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, amount, 0)
        return True
    except Exception:
        return False


def _draw_single_skeleton_cv(
    bgr: NDArray[np.uint8],
    landmarks: tuple[tuple[float, float], ...],
    connections: tuple[tuple[int, int], ...],
    bone_bgr: tuple[int, int, int],
    joint_bgr: tuple[int, int, int],
    w: int,
    h: int,
    label: str = "",
    is_pinching: bool = False,
) -> None:
    import cv2

    pts = [
        (
            max(0, min(w - 1, round(x * w))),
            max(0, min(h - 1, round(y * h))),
        )
        for x, y in landmarks
    ]
    for i, j in connections:
        if 0 <= i < len(pts) and 0 <= j < len(pts):
            cv2.line(bgr, pts[i], pts[j], bone_bgr, 2, lineType=cv2.LINE_AA)
    for idx, (px, py) in enumerate(pts):
        radius = 5 if idx in (0, 4, 8, 12, 16, 20) else 3
        cv2.circle(bgr, (px, py), radius, joint_bgr, -1, lineType=cv2.LINE_AA)
        cv2.circle(bgr, (px, py), radius, (20, 24, 34), 1, lineType=cv2.LINE_AA)
    if is_pinching and len(pts) > 8:
        cv2.circle(bgr, pts[8], 9, (120, 245, 255), 2, lineType=cv2.LINE_AA)
    if label and pts:
        cv2.putText(
            bgr,
            label,
            (max(4, pts[0][0] - 8), max(40, pts[0][1] - 10)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.42,
            joint_bgr,
            1,
            cv2.LINE_AA,
        )


def render_gesture_debug_jpeg(
    frame_rgb: NDArray[np.uint8],
    obs: GestureObservation,
    out_path: Path,
) -> tuple[int, int] | None:
    """Render mirrored RGB frame + up to 2 21-point hand skeletons & metrics to JPEG."""
    if frame_rgb.size == 0 or frame_rgb.ndim < 2:
        return None
    import cv2

    bgr: NDArray[np.uint8] = np.ascontiguousarray(cv2.cvtColor(frame_rgb, cv2.COLOR_RGB2BGR))
    h, w = bgr.shape[:2]

    hands: tuple[HandTrack, ...] = obs.hands or (
        (HandTrack(landmarks=obs.landmarks, gesture=obs.gesture, confidence=obs.confidence),)
        if obs.landmarks
        else ()
    )
    for idx, hand in enumerate(hands):
        if not hand.landmarks:
            continue
        if obs.triggered or hand.gesture == "Open_Palm":
            bone_bgr, joint_bgr = (153, 211, 52), (210, 245, 160)
        elif obs.is_near_miss or hand.is_pinching:
            bone_bgr, joint_bgr = (36, 191, 251), (140, 225, 255)
        elif idx == 0:
            bone_bgr, joint_bgr = (248, 189, 56), (255, 232, 180)
        else:
            bone_bgr, joint_bgr = (252, 132, 192), (245, 200, 255)
        tag = hand.handedness[:1] if hand.handedness else f"H{idx + 1}"
        _draw_single_skeleton_cv(
            bgr,
            hand.landmarks,
            obs.connections,
            bone_bgr,
            joint_bgr,
            w,
            h,
            label=tag,
            is_pinching=hand.is_pinching,
        )

    cv2.rectangle(bgr, (0, 0), (w, 28), (16, 20, 30), -1)
    label = obs.active_action or obs.gesture or (f"{len(hands)}H" if hands else "Idle")
    banner = (
        f"{label} {obs.confidence:.0%} | {len(hands)}H | "
        f"{obs.effective_fps:.0f}fps | luma {obs.mean_luma:.0f}"
    )
    cv2.putText(
        bgr,
        banner[:62],
        (8, 19),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.46,
        (236, 242, 255),
        1,
        cv2.LINE_AA,
    )

    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not ok:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(bytes(buf.tobytes()))
    return w, h


class OpenCVCameraSource:
    """Lightweight OpenCV webcam capture releasing hardware immediately when toggled off."""

    def __init__(self, camera_index: int = 0, *, target_size: tuple[int, int] = (480, 360)) -> None:
        self._index = camera_index
        self._target_size = target_size
        self._cap: Any | None = None
        self._lock = threading.Lock()

    def open(self) -> bool:
        with self._lock:
            if self._cap is not None and bool(self._cap.isOpened()):
                return True
            import cv2

            backends = (cv2.CAP_DSHOW, cv2.CAP_ANY) if sys.platform == "win32" else (cv2.CAP_ANY,)
            for backend in backends:
                cap = cv2.VideoCapture(self._index, backend)
                if cap is not None and bool(cap.isOpened()):
                    with contextlib.suppress(Exception):
                        cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(self._target_size[0]))
                        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(self._target_size[1]))
                        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1.0)
                    self._cap = cap
                    return True
                if cap is not None:
                    with contextlib.suppress(Exception):
                        cap.release()
            self._cap = None
            return False

    def read_rgb(self) -> NDArray[np.uint8] | None:
        with self._lock:
            cap = self._cap
            if cap is None:
                return None
            ok, bgr = cap.read()
        if not ok or bgr is None:
            return None
        import cv2

        h, w = bgr.shape[:2]
        tw, th = self._target_size
        if w > tw or h > th:
            bgr = cv2.resize(bgr, (tw, th), interpolation=cv2.INTER_AREA)
        # Mirror horizontally so live debug feedback matches natural webcam expectations.
        bgr = cv2.flip(bgr, 1)
        rgb: NDArray[np.uint8] = np.asarray(
            cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8
        )
        return rgb

    def release(self) -> None:
        with self._lock:
            cap = self._cap
            self._cap = None
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()


class MediaPipeOpenPalmDetector:
    """CPU-only MediaPipe `GestureRecognizer` tracking 1 or 2 hands and 21-point landmarks."""

    def __init__(self, config: GestureConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._recognizer: Any | None = None
        self._last_ts_ms = 0

    def _model_path(self) -> Path:
        if self._config.model_path is not None:
            return self._config.model_path
        return default_gesture_cache_dir() / _GESTURE_MODEL_FILENAME

    def ensure_loaded(self) -> None:
        """Download once over IPv4 onto C:\\ and load MediaPipe GestureRecognizer on CPU."""
        with self._lock:
            if self._recognizer is not None:
                return
            cache_dir = default_gesture_cache_dir()
            mpl_dir = cache_dir / "mplconfig"
            with contextlib.suppress(OSError):
                mpl_dir.mkdir(parents=True, exist_ok=True)
            os.environ.setdefault("MPLCONFIGDIR", str(mpl_dir))
            os.environ.setdefault("GLOG_minloglevel", "2")
            os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")

            model_path = self._model_path()
            if not model_path.exists():
                model_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = model_path.with_suffix(".task.part")
                transport = httpx.HTTPTransport(local_address="0.0.0.0")
                try:
                    with (
                        httpx.Client(
                            transport=transport, follow_redirects=True, timeout=120.0
                        ) as client,
                        client.stream("GET", _GESTURE_MODEL_URL) as resp,
                    ):
                        resp.raise_for_status()
                        with tmp.open("wb") as handle:
                            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                                handle.write(chunk)
                    tmp.replace(model_path)
                except Exception:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)
                    raise

            from mediapipe.tasks.python import BaseOptions
            from mediapipe.tasks.python.vision import (
                GestureRecognizer,
                GestureRecognizerOptions,
                RunningMode,
            )

            options = GestureRecognizerOptions(
                base_options=BaseOptions(
                    model_asset_path=str(model_path),
                    delegate=BaseOptions.Delegate.CPU,
                ),
                running_mode=RunningMode.VIDEO,
                num_hands=self._config.num_hands,
                min_hand_detection_confidence=0.45,
                min_hand_presence_confidence=0.45,
                min_tracking_confidence=0.45,
            )
            self._recognizer = GestureRecognizer.create_from_options(options)

    def analyze_frame(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> GestureObservation:
        """Return up to 2 tracked hands, 21-point skeletons, classification & luma on CPU."""
        mean_luma = compute_frame_luma(frame_rgb)
        low_light = mean_luma < self._config.low_light_luma
        h, w = (int(frame_rgb.shape[0]), int(frame_rgb.shape[1])) if frame_rgb.ndim >= 2 else (0, 0)
        if frame_rgb.size == 0:
            return GestureObservation(
                mean_luma=0.0,
                low_light=low_light,
                required_streak=self._config.confirm_frames,
                health_hint="Empty frame",
                frame_width=w,
                frame_height=h,
            )

        t0 = time.perf_counter()
        self.ensure_loaded()
        import mediapipe as mp

        with self._lock:
            rec = self._recognizer
            if rec is None:
                return GestureObservation(
                    mean_luma=mean_luma,
                    low_light=low_light,
                    required_streak=self._config.confirm_frames,
                    health_hint="Recognizer unavailable",
                    frame_width=w,
                    frame_height=h,
                )
            ts = max(int(timestamp_ms), self._last_ts_ms + 1)
            self._last_ts_ms = ts
            mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=frame_rgb)
            res = rec.recognize_for_video(mp_img, ts)
        infer_ms = (time.perf_counter() - t0) * 1000.0

        raw_hands = getattr(res, "hand_landmarks", None) or []
        raw_gestures = getattr(res, "gestures", None) or []
        raw_handedness = getattr(res, "handedness", None) or []

        tracks: list[HandTrack] = []
        top_name = ""
        top_score = 0.0
        any_open_palm = False
        best_open_palm_score = 0.0
        best_near_miss_score = 0.0

        for idx, hand_lm in enumerate(raw_hands):
            if not hand_lm:
                continue
            pts = tuple(
                (float(getattr(pt, "x", 0.0)), float(getattr(pt, "y", 0.0))) for pt in hand_lm
            )
            cat_name = ""
            cat_score = 0.0
            if idx < len(raw_gestures) and raw_gestures[idx]:
                top = raw_gestures[idx][0]
                raw_name = str(getattr(top, "category_name", "") or "")
                cat_name = "" if raw_name.lower() == "none" else raw_name
                cat_score = float(getattr(top, "score", 0.0) or 0.0)

            handed = ""
            if idx < len(raw_handedness) and raw_handedness[idx]:
                handed = str(getattr(raw_handedness[idx][0], "category_name", "") or "")

            pinch_r = compute_pinch_ratio(pts)
            exclude_pinch = cat_name in {"Closed_Fist", "Thumb_Up", "Thumb_Down", "Open_Palm"}
            pinching = (not exclude_pinch) and pinch_r <= self._config.pinch_ratio_threshold

            tracks.append(
                HandTrack(
                    handedness=handed,
                    gesture=cat_name,
                    confidence=cat_score,
                    landmarks=pts,
                    pinch_ratio=pinch_r,
                    is_pinching=pinching,
                )
            )
            if cat_name == "Open_Palm":
                if cat_score >= self._config.min_confidence:
                    any_open_palm = True
                    best_open_palm_score = max(best_open_palm_score, cat_score)
                elif cat_score >= self._config.near_miss_confidence:
                    best_near_miss_score = max(best_near_miss_score, cat_score)
            if cat_name and cat_score >= top_score:
                top_name = cat_name
                top_score = cat_score

        if any_open_palm:
            top_name = "Open_Palm"
            top_score = best_open_palm_score

        is_near_miss = (not any_open_palm) and (
            best_near_miss_score >= self._config.near_miss_confidence
        )
        if is_near_miss and top_name != "Open_Palm":
            top_name = "Open_Palm"
            top_score = best_near_miss_score

        primary_lm = tracks[0].landmarks if tracks else ()
        hint = _build_health_hint(
            gesture=top_name,
            confidence=top_score,
            min_confidence=self._config.min_confidence,
            is_open_palm=any_open_palm,
            is_near_miss=is_near_miss,
            triggered=False,
            low_light=low_light,
            mean_luma=mean_luma,
            hand_count=len(tracks),
        )
        return GestureObservation(
            gesture=top_name,
            confidence=top_score,
            is_open_palm=any_open_palm,
            is_near_miss=is_near_miss,
            triggered=False,
            landmarks=primary_lm,
            hands=tuple(tracks),
            connections=HAND_CONNECTIONS,
            mean_luma=mean_luma,
            inference_ms=infer_ms,
            effective_fps=float(self._config.fps),
            streak=0,
            required_streak=self._config.confirm_frames,
            priority_active=False,
            low_light=low_light,
            health_hint=hint,
            frame_width=w,
            frame_height=h,
        )

    def detect_open_palm(
        self, frame_rgb: NDArray[np.uint8], timestamp_ms: int
    ) -> tuple[bool, float]:
        """Return `(is_open_palm, score)` for an RGB uint8 frame on CPU."""
        obs = self.analyze_frame(frame_rgb, timestamp_ms)
        return (True, obs.confidence) if obs.is_open_palm else (False, 0.0)

    def close(self) -> None:
        with self._lock:
            rec = self._recognizer
            self._recognizer = None
        if rec is not None:
            with contextlib.suppress(Exception):
                rec.close()


class GesturePipeline:
    """Context-aware CPU 2-hand gesture poller publishing debounced `GestureEvent`s."""

    def __init__(
        self,
        config: GestureConfig,
        bus: EventBus,
        *,
        camera: FrameGrabber | None = None,
        detector: PalmDetector | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_availability_error: Callable[[str], None] | None = None,
        is_priority_fn: Callable[[], bool] | None = None,
        on_observation: Callable[[NDArray[np.uint8], GestureObservation], None] | None = None,
        on_cursor_move: Callable[[float, float], Any] | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._camera = camera or OpenCVCameraSource(camera_index=config.camera_index)
        self._detector = detector or MediaPipeOpenPalmDetector(config)
        self._clock = clock
        self._on_availability_error = on_availability_error
        self._is_priority_fn = is_priority_fn
        self._on_observation = on_observation
        self._on_cursor_move = on_cursor_move

        self._enabled = bool(config.enabled)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._streak = 0
        self._cooldown_until = 0.0
        self._pinch_streak = 0
        self._victory_streak = 0
        self._scroll_up_streak = 0
        self._scroll_down_streak = 0
        self._click_cooldown_until = 0.0
        self._scroll_cooldown_until = 0.0
        self._smooth_cursor: tuple[float, float] | None = None
        self._last_pointer_at = -1000.0
        self._last_hand_seen_sec = -1000.0

        self._stats_lock = threading.Lock()
        self._frames_processed = 0
        self._hands_detected = 0
        self._triggers = 0
        self._near_misses = 0
        self._low_light_frames = 0
        self._total_infer_ms = 0.0
        self._last_luma = 0.0
        self._last_effective_fps = float(config.fps)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def ensure_loaded(self) -> None:
        if self._enabled:
            self._detector.ensure_loaded()

    def set_enabled(self, enabled: bool) -> None:
        """Toggle webcam capture and CPU gesture inference on/off cleanly."""
        self._enabled = bool(enabled)
        self._streak = 0
        self._pinch_streak = 0
        self._victory_streak = 0
        self._scroll_up_streak = 0
        self._scroll_down_streak = 0
        self._smooth_cursor = None
        if not self._enabled:
            self._camera.release()
        self._wake_event.set()

    def current_target_fps(self, now_sec: float | None = None) -> float:
        """Return context-aware polling FPS: boosted when speaking/playing/hand active."""
        if not self._config.adaptive_fps:
            return float(self._config.fps)
        t = self._clock() if now_sec is None else now_sec
        priority_ctx = self._is_priority_fn is not None and bool(self._is_priority_fn())
        hand_recent = (t - self._last_hand_seen_sec) <= 3.0
        if priority_ctx or hand_recent:
            return float(self._config.priority_fps)
        if (t - self._last_hand_seen_sec) > 4.0:
            return float(self._config.idle_fps)
        return float(self._config.fps)

    def stats_snapshot(self) -> GestureMonitorStats:
        """Return aggregated runtime gesture telemetry for logging and diagnostics."""
        with self._stats_lock:
            avg_ms = (
                self._total_infer_ms / self._frames_processed
                if self._frames_processed > 0
                else 0.0
            )
            return GestureMonitorStats(
                frames_processed=self._frames_processed,
                hands_detected=self._hands_detected,
                triggers=self._triggers,
                near_misses=self._near_misses,
                low_light_frames=self._low_light_frames,
                avg_inference_ms=avg_ms,
                last_luma=self._last_luma,
                effective_fps=self._last_effective_fps,
            )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.set()
        self._thread = threading.Thread(target=self.run_loop, name="fifi-gestures", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self._camera.release()
        self._detector.close()

    def _observe_frame(self, frame_rgb: NDArray[np.uint8], timestamp_ms: int) -> GestureObservation:
        if isinstance(self._detector, FrameAnalyzer):
            return self._detector.analyze_frame(frame_rgb, timestamp_ms=timestamp_ms)
        detected, score = self._detector.detect_open_palm(frame_rgb, timestamp_ms=timestamp_ms)
        mean_luma = compute_frame_luma(frame_rgb)
        low_light = mean_luma < self._config.low_light_luma
        h, w = (int(frame_rgb.shape[0]), int(frame_rgb.shape[1])) if frame_rgb.ndim >= 2 else (0, 0)
        gesture = "Open_Palm" if detected else ""
        hint = _build_health_hint(
            gesture=gesture,
            confidence=score,
            min_confidence=self._config.min_confidence,
            is_open_palm=detected,
            is_near_miss=False,
            triggered=False,
            low_light=low_light,
            mean_luma=mean_luma,
            hand_count=1 if detected else 0,
        )
        return GestureObservation(
            gesture=gesture,
            confidence=score,
            is_open_palm=detected,
            is_near_miss=False,
            landmarks=(),
            hands=(),
            connections=HAND_CONNECTIONS,
            mean_luma=mean_luma,
            inference_ms=0.0,
            effective_fps=float(self._config.fps),
            streak=0,
            required_streak=self._config.confirm_frames,
            priority_active=False,
            low_light=low_light,
            health_hint=hint,
            frame_width=w,
            frame_height=h,
        )

    @staticmethod
    def _map_comfort_zone(raw: float) -> float:
        clamped = max(0.16, min(0.84, raw))
        return (clamped - 0.16) / 0.68

    def _evaluate_secondary_gestures(
        self, obs: GestureObservation, now_sec: float
    ) -> tuple[list[GestureEvent], tuple[float, float] | None, str]:
        """Process 2-hand cursor movement, pinch/victory clicks, and thumb scrolls."""
        tracks = obs.hands or (
            (HandTrack(landmarks=obs.landmarks, gesture=obs.gesture, confidence=obs.confidence),)
            if obs.landmarks
            else ()
        )
        events: list[GestureEvent] = []
        cursor_out: tuple[float, float] | None = None
        action = ""

        # 1) Cursor aiming via Pointing_Up (stays steady if a pinch is tightening to click).
        pointer_hand = next(
            (h for h in tracks if h.gesture == "Pointing_Up" and h.confidence >= 0.45),
            None,
        )
        if self._config.pointer_enabled and pointer_hand and len(pointer_hand.landmarks) > 8:
            tip = pointer_hand.landmarks[8]
            freeze = len(tracks) == 1 and pointer_hand.pinch_ratio < 0.52
            if not freeze:
                tx = self._map_comfort_zone(tip[0])
                ty = self._map_comfort_zone(tip[1])
                if self._smooth_cursor is None or (now_sec - self._last_pointer_at) > 0.8:
                    sx, sy = tx, ty
                else:
                    alpha = 0.42
                    px, py = self._smooth_cursor
                    sx = alpha * tx + (1.0 - alpha) * px
                    sy = alpha * ty + (1.0 - alpha) * py
                self._smooth_cursor = (sx, sy)
                self._last_pointer_at = now_sec
            cursor_out = self._smooth_cursor
            if cursor_out is not None and self._on_cursor_move is not None:
                with contextlib.suppress(Exception):
                    self._on_cursor_move(cursor_out[0], cursor_out[1])
            action = "point_move"

        # 2) Left click on Pinch (works single-hand OR 2-hand: one aims, other pinches!).
        pinch_hand = next((h for h in tracks if h.is_pinching), None)
        if self._config.pointer_enabled and pinch_hand is not None:
            self._pinch_streak += 1
            if self._pinch_streak >= 2 and now_sec >= self._click_cooldown_until:
                self._pinch_streak = 0
                self._click_cooldown_until = now_sec + self._config.click_cooldown_sec
                cx, cy = self._smooth_cursor or (0.0, 0.0)
                events.append(
                    GestureEvent(
                        gesture="pinch_click",
                        confidence=round(max(0.5, 1.0 - pinch_hand.pinch_ratio), 3),
                        hand=pinch_hand.handedness,
                        x=round(cx, 4),
                        y=round(cy, 4),
                    )
                )
                action = "pinch_click"
        else:
            self._pinch_streak = 0

        # 3) Right click on Victory / Peace.
        vic_hand = next(
            (h for h in tracks if h.gesture == "Victory" and h.confidence >= 0.55),
            None,
        )
        if self._config.pointer_enabled and vic_hand is not None:
            self._victory_streak += 1
            if (
                self._victory_streak >= self._config.confirm_frames
                and now_sec >= self._click_cooldown_until
            ):
                self._victory_streak = 0
                self._click_cooldown_until = now_sec + max(0.75, self._config.click_cooldown_sec)
                cx, cy = self._smooth_cursor or (0.0, 0.0)
                events.append(
                    GestureEvent(
                        gesture="right_click",
                        confidence=round(vic_hand.confidence, 3),
                        hand=vic_hand.handedness,
                        x=round(cx, 4),
                        y=round(cy, 4),
                    )
                )
                action = "right_click"
        else:
            self._victory_streak = 0

        # 4) Scroll Up / Down on Thumb_Up / Thumb_Down (repeatable while held smoothly).
        scroll_thresh = max(0.48, self._config.min_confidence - 0.06)
        up_hand = next(
            (h for h in tracks if h.gesture == "Thumb_Up" and h.confidence >= scroll_thresh),
            None,
        )
        dn_hand = next(
            (h for h in tracks if h.gesture == "Thumb_Down" and h.confidence >= scroll_thresh),
            None,
        )
        if self._config.scroll_enabled and up_hand is not None:
            self._scroll_up_streak += 1
            self._scroll_down_streak = 0
            if (
                self._scroll_up_streak >= self._config.confirm_frames
                and now_sec >= self._scroll_cooldown_until
            ):
                self._scroll_cooldown_until = now_sec + self._config.scroll_cooldown_sec
                events.append(
                    GestureEvent(
                        gesture="scroll_up",
                        confidence=round(up_hand.confidence, 3),
                        hand=up_hand.handedness,
                    )
                )
                action = "scroll_up"
        elif self._config.scroll_enabled and dn_hand is not None:
            self._scroll_down_streak += 1
            self._scroll_up_streak = 0
            if (
                self._scroll_down_streak >= self._config.confirm_frames
                and now_sec >= self._scroll_cooldown_until
            ):
                self._scroll_cooldown_until = now_sec + self._config.scroll_cooldown_sec
                events.append(
                    GestureEvent(
                        gesture="scroll_down",
                        confidence=round(dn_hand.confidence, 3),
                        hand=dn_hand.handedness,
                    )
                )
                action = "scroll_down"
        else:
            self._scroll_up_streak = 0
            self._scroll_down_streak = 0

        return events, cursor_out, action

    def process_frame(self, frame_rgb: NDArray[np.uint8], now_sec: float) -> GestureEvent | None:
        """Run one multi-hand debounce/cooldown step synchronously and publish events."""
        if not self._enabled:
            self._streak = 0
            return None

        obs = self._observe_frame(frame_rgb, timestamp_ms=int(now_sec * 1000.0))
        hand_count = len(obs.hands) or (1 if obs.landmarks else 0)
        if hand_count > 0 or obs.is_open_palm or obs.is_near_miss or bool(obs.gesture):
            self._last_hand_seen_sec = now_sec

        priority_active = self._is_priority_fn is not None and bool(self._is_priority_fn())
        effective_fps = self.current_target_fps(now_sec)

        triggered = False
        open_palm_ev: GestureEvent | None = None
        if not obs.is_open_palm:
            self._streak = 0
        else:
            self._streak += 1
            if self._streak >= self._config.confirm_frames and now_sec >= self._cooldown_until:
                self._streak = 0
                self._cooldown_until = now_sec + self._config.cooldown_sec
                triggered = True
                palm_hand = next(
                    (h.handedness for h in obs.hands if h.gesture == "Open_Palm"), ""
                )
                open_palm_ev = GestureEvent(
                    gesture="open_palm", confidence=round(obs.confidence, 3), hand=palm_hand
                )

        secondary_evs, cursor_norm, sec_action = self._evaluate_secondary_gestures(obs, now_sec)
        active_action = "open_palm" if triggered else sec_action

        hint = _build_health_hint(
            gesture=obs.gesture,
            confidence=obs.confidence,
            min_confidence=self._config.min_confidence,
            is_open_palm=obs.is_open_palm,
            is_near_miss=obs.is_near_miss,
            triggered=triggered,
            low_light=obs.low_light,
            mean_luma=obs.mean_luma,
            hand_count=hand_count,
            active_action=active_action,
        )
        enriched = replace(
            obs,
            triggered=triggered,
            streak=self._config.confirm_frames if triggered else self._streak,
            required_streak=self._config.confirm_frames,
            effective_fps=effective_fps,
            priority_active=priority_active,
            health_hint=hint,
            active_action=active_action,
            cursor_norm=cursor_norm,
        )

        with self._stats_lock:
            self._frames_processed += 1
            if hand_count > 0 or enriched.is_open_palm or enriched.is_near_miss:
                self._hands_detected += 1
            if triggered or secondary_evs:
                self._triggers += 1
            if enriched.is_near_miss:
                self._near_misses += 1
            if enriched.low_light:
                self._low_light_frames += 1
            self._total_infer_ms += enriched.inference_ms
            self._last_luma = enriched.mean_luma
            self._last_effective_fps = effective_fps

        if self._on_observation is not None:
            with contextlib.suppress(Exception):
                self._on_observation(frame_rgb, enriched)

        all_events: list[GestureEvent] = []
        if open_palm_ev is not None:
            all_events.append(open_palm_ev)
        all_events.extend(secondary_evs)
        for ev in all_events:
            self._bus.publish(ev)
        return open_palm_ev or (secondary_evs[0] if secondary_evs else None)

    def run_loop(self) -> None:
        """Poll webcam frames with adaptive FPS while enabled; idle cleanly when off."""
        camera_open_failed_notified = False
        while not self._stop_event.is_set():
            if not self._enabled:
                self._camera.release()
                self._streak = 0
                camera_open_failed_notified = False
                self._wake_event.wait(timeout=0.4)
                self._wake_event.clear()
                continue

            t0 = self._clock()
            interval = 1.0 / max(0.5, self.current_target_fps(t0))
            try:
                if not self._camera.open():
                    if not camera_open_failed_notified:
                        camera_open_failed_notified = True
                        if self._on_availability_error is not None:
                            self._on_availability_error(
                                "Webcam could not be opened — hand gestures paused."
                            )
                    self._stop_event.wait(timeout=1.5)
                    continue
                camera_open_failed_notified = False
                frame = self._camera.read_rgb()
                if frame is not None:
                    self.process_frame(frame, t0)
                    interval = 1.0 / max(0.5, self.current_target_fps(t0))
            except Exception as exc:  # pragma: no cover - runtime safety net
                self._bus.publish(ErrorEvent(source="gestures", message=str(exc)))
                self._camera.release()
                self._stop_event.wait(timeout=1.0)
                continue

            spent = self._clock() - t0
            sleep_for = max(0.01, interval - spent)
            self._stop_event.wait(timeout=sleep_for)
