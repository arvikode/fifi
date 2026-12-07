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
_VK_LWIN = 0x5B
_VK_TAB = 0x09
_VK_D = 0x44
_KEYEVENTF_KEYUP = 0x0002
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x01000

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
    (
        "1-Finger Aim + Forward Push",
        "Point 1 finger to move cursor; push toward camera for Left Click",
        "left_click",
    ),
    (
        "2-Finger Forward Push",
        "Push 2 extended fingers toward camera for Right Click",
        "right_click",
    ),
    (
        "1-Finger Swipes (U / D / L / R)",
        "Swipe up, down, left, or right with 1 finger to scroll",
        "scroll",
    ),
    (
        "Pinch / Unpinch (Thumb + Index)",
        "Spread open to Maximize active window; pinch shut to Restore",
        "window_zoom",
    ),
    (
        "2-Finger Swipes (Synaptics)",
        "Up: All Apps (Win+Tab) | Down: Desktop (Win+D) | L/R: Switch Apps",
        "app_switch",
    ),
    (
        "Open Palm (either hand)",
        "Stop Fifi speaking immediately / Pause or Play media",
        "open_palm",
    ),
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


def compute_palm_scale(landmarks: tuple[tuple[float, float], ...]) -> float:
    """Estimate normalized apparent palm size from wrist-MCP (`0->9`) & knuckle span (`5->17`)."""
    if len(landmarks) < 18:
        return 0.1
    spine = math.hypot(landmarks[9][0] - landmarks[0][0], landmarks[9][1] - landmarks[0][1])
    width = math.hypot(landmarks[17][0] - landmarks[5][0], landmarks[17][1] - landmarks[5][1])
    return max(0.03, 0.5 * (spine + width))


def extended_fingers(landmarks: tuple[tuple[float, float], ...]) -> tuple[bool, bool, bool, bool]:
    """Return `(index, middle, ring, pinky)` extension booleans via wrist-radial geometry."""
    if len(landmarks) < 21:
        return False, False, False, False
    wx, wy = landmarks[0]
    flags: list[bool] = []
    for mcp_i, pip_i, tip_i in ((5, 6, 8), (9, 10, 12), (13, 14, 16), (17, 18, 20)):
        d_tip = math.hypot(landmarks[tip_i][0] - wx, landmarks[tip_i][1] - wy)
        d_pip = math.hypot(landmarks[pip_i][0] - wx, landmarks[pip_i][1] - wy)
        d_mcp = math.hypot(landmarks[mcp_i][0] - wx, landmarks[mcp_i][1] - wy)
        flags.append(d_tip > d_pip * 1.09 and d_tip > d_mcp * 1.18)
    return flags[0], flags[1], flags[2], flags[3]


def is_clenched_fist(landmarks: tuple[tuple[float, float], ...], gesture: str = "") -> bool:
    """Return True for a clenched/resting fist so resting hands never click or minimize."""
    if len(landmarks) < 21:
        return gesture == "Closed_Fist"
    ext = extended_fingers(landmarks)
    ext_count = sum(ext)
    if gesture == "Closed_Fist" and ext_count <= 1:
        return True
    if ext_count == 0:
        wx, wy = landmarks[0]
        d_idx_tip = math.hypot(landmarks[8][0] - wx, landmarks[8][1] - wy)
        d_idx_pip = math.hypot(landmarks[6][0] - wx, landmarks[6][1] - wy)
        # Distinguish tight closed fist from an arched OK/pinch loop reaching toward thumb tip.
        if d_idx_tip <= d_idx_pip * 1.10:
            return True
    return False


@dataclass(frozen=True, slots=True)
class HandTrack:
    """Per-hand 21-point landmarks, handedness, pose classification, and pinch state."""

    handedness: str = ""
    gesture: str = ""
    confidence: float = 0.0
    landmarks: tuple[tuple[float, float], ...] = ()
    pinch_ratio: float = 1.0
    is_pinching: bool = False
    landmarks_z: tuple[float, ...] = ()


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
        "left_click": "Left click (1-finger push)",
        "pinch_click": "Left click",
        "right_click": "Right click (2-finger push)",
        "scroll_up": "Scroll up (1-finger swipe)",
        "scroll_down": "Scroll down (1-finger swipe)",
        "scroll_left": "Scroll left (1-finger swipe)",
        "scroll_right": "Scroll right (1-finger swipe)",
        "window_maximize": "Maximize window (unpinch)",
        "window_restore": "Restore window (pinch)",
        "task_view": "All Apps view (2-finger up)",
        "show_desktop": "Show Desktop (2-finger down)",
        "app_switch_prev": "Previous app (2-finger left)",
        "app_switch_next": "Next app (2-finger right)",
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


def perform_mouse_scroll(
    direction: Literal["up", "down", "left", "right"], delta: int = 360
) -> bool:
    """Scroll vertically or horizontally in the active window under the cursor."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        if direction in {"left", "right"}:
            amount = abs(int(delta)) if direction == "right" else -abs(int(delta))
            user32.mouse_event(_MOUSEEVENTF_HWHEEL, 0, 0, amount, 0)
        else:
            amount = abs(int(delta)) if direction == "up" else -abs(int(delta))
            user32.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, amount, 0)
        return True
    except Exception:
        return False


def perform_window_gesture(action: str) -> str:
    """Execute Synaptics-style window maximize/restore/task-view/desktop/app-switch gestures."""
    if sys.platform != "win32":
        return f"Simulated {action} gesture (non-Windows)."
    try:
        from fifi.tools.desktop_harness import control_desktop_window, cycle_desktop_window

        if action == "window_maximize":
            return control_desktop_window("", "maximize")
        if action == "window_restore":
            return control_desktop_window("", "restore")
        if action == "app_switch_prev":
            return cycle_desktop_window("prev")
        if action == "app_switch_next":
            return cycle_desktop_window("next")
        if action == "task_view":
            user32 = ctypes.windll.user32
            user32.keybd_event(_VK_LWIN, 0, 0, 0)
            user32.keybd_event(_VK_TAB, 0, 0, 0)
            user32.keybd_event(_VK_TAB, 0, _KEYEVENTF_KEYUP, 0)
            user32.keybd_event(_VK_LWIN, 0, _KEYEVENTF_KEYUP, 0)
            return "Opened All Apps Task View."
        if action == "show_desktop":
            user32 = ctypes.windll.user32
            user32.keybd_event(_VK_LWIN, 0, 0, 0)
            user32.keybd_event(_VK_D, 0, 0, 0)
            user32.keybd_event(_VK_D, 0, _KEYEVENTF_KEYUP, 0)
            user32.keybd_event(_VK_LWIN, 0, _KEYEVENTF_KEYUP, 0)
            return "Toggled Show Desktop."
    except Exception as exc:
        return f"Window gesture failed: {exc}"
    return f"Unknown window gesture '{action}'."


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
            pts_z = tuple(float(getattr(pt, "z", 0.0)) for pt in hand_lm)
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

            clenched = is_clenched_fist(pts, cat_name)
            ext_count = sum(extended_fingers(pts)) if len(pts) >= 21 else 4
            pinch_r = compute_pinch_ratio(pts)
            exclude_pinch = clenched or cat_name in {
                "Closed_Fist",
                "Thumb_Up",
                "Thumb_Down",
                "Open_Palm",
            }
            pinching = (not exclude_pinch) and pinch_r <= self._config.pinch_ratio_threshold

            tracks.append(
                HandTrack(
                    handedness=handed,
                    gesture=cat_name,
                    confidence=cat_score,
                    landmarks=pts,
                    pinch_ratio=pinch_r,
                    is_pinching=pinching,
                    landmarks_z=pts_z,
                )
            )
            if cat_name == "Open_Palm" and not clenched and ext_count >= 3:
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
        self._click_cooldown_until = 0.0
        self._scroll_cooldown_until = 0.0
        self._window_cooldown_until = 0.0
        self._app_switch_cooldown_until = 0.0
        self._motion_history: list[tuple[float, float, float, float, float, str]] = []
        self._pinch_history: list[tuple[float, float]] = []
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

    def _reset_kinematics(self) -> None:
        self._motion_history.clear()
        self._pinch_history.clear()

    def set_enabled(self, enabled: bool) -> None:
        """Toggle webcam capture and CPU gesture inference on/off cleanly."""
        self._enabled = bool(enabled)
        self._streak = 0
        self._reset_kinematics()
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

    @staticmethod
    def _finger_mode(hand: HandTrack) -> str:
        """Classify active hand into `two_finger`, `one_finger`, or `` cleanly."""
        if len(hand.landmarks) < 21:
            return ""
        idx_ext, mid_ext, ring_ext, pnk_ext = extended_fingers(hand.landmarks)
        if (idx_ext and mid_ext and not ring_ext and not pnk_ext) or (
            hand.gesture == "Victory" and hand.confidence >= 0.50 and not ring_ext and not pnk_ext
        ):
            return "two_finger"
        if idx_ext and not mid_ext and not ring_ext and not pnk_ext and not hand.is_pinching:
            return "one_finger"
        return ""

    def _evaluate_secondary_gestures(
        self, obs: GestureObservation, now_sec: float
    ) -> tuple[list[GestureEvent], tuple[float, float] | None, str]:
        """Process Synaptics swipes, pinch/unpinch zoom, camera-push clicks, & cursor aim."""
        tracks = obs.hands or (
            (HandTrack(landmarks=obs.landmarks, gesture=obs.gesture, confidence=obs.confidence),)
            if obs.landmarks
            else ()
        )
        active_hands = [
            h
            for h in tracks
            if len(h.landmarks) >= 21 and not is_clenched_fist(h.landmarks, h.gesture)
        ]
        if not active_hands:
            # Clenched or absent hands cleanly reset kinematics and never click/minimize.
            self._reset_kinematics()
            return [], None, ""

        events: list[GestureEvent] = []
        cursor_out: tuple[float, float] | None = None
        action = ""

        # Choose the hand in an active 1/2-finger pose first; else fall back to primary hand.
        primary = next((h for h in active_hands if self._finger_mode(h)), active_hands[0])
        pts = primary.landmarks
        pts_z = primary.landmarks_z
        ext = extended_fingers(pts)
        mode = self._finger_mode(primary)
        cur_ratio = (
            primary.pinch_ratio
            if primary.pinch_ratio != 1.0
            else compute_pinch_ratio(pts)
        )

        # 1) Single-hand dynamic Pinch (Restore) & Unpinch (Maximize) transitions.
        if mode != "two_finger":
            self._pinch_history = [
                (ts, r) for ts, r in self._pinch_history if (now_sec - ts) <= 0.65
            ]
            if now_sec >= self._window_cooldown_until and len(self._pinch_history) >= 1:
                min_prev = min(r for _ts, r in self._pinch_history)
                max_prev = max(r for _ts, r in self._pinch_history)
                if (
                    ext[0]
                    and min_prev <= 0.42
                    and cur_ratio >= 0.85
                    and (cur_ratio - min_prev) >= 0.43
                ):
                    self._pinch_history.clear()
                    self._motion_history.clear()
                    self._window_cooldown_until = (
                        now_sec + self._config.window_gesture_cooldown_sec
                    )
                    events.append(
                        GestureEvent(
                            gesture="window_maximize",
                            confidence=round(min(1.0, cur_ratio), 3),
                            hand=primary.handedness,
                        )
                    )
                    return events, self._smooth_cursor, "window_maximize"
                if (
                    max_prev >= 0.78
                    and cur_ratio <= self._config.pinch_ratio_threshold
                    and (max_prev - cur_ratio) >= 0.40
                ):
                    self._pinch_history.clear()
                    self._motion_history.clear()
                    self._window_cooldown_until = (
                        now_sec + self._config.window_gesture_cooldown_sec
                    )
                    events.append(
                        GestureEvent(
                            gesture="window_restore",
                            confidence=round(max(0.5, 1.0 - cur_ratio), 3),
                            hand=primary.handedness,
                        )
                    )
                    return events, self._smooth_cursor, "window_restore"
            self._pinch_history.append((now_sec, cur_ratio))
        else:
            self._pinch_history.clear()

        if not mode:
            self._motion_history.clear()
            return events, None, action

        # 2) Track 1-finger or 2-finger anchor + apparent scale / depth over a 0.50s window.
        if mode == "one_finger":
            ax, ay = pts[8]
            az = pts_z[8] if len(pts_z) > 8 else 0.0
        else:
            ax = 0.5 * (pts[8][0] + pts[12][0])
            ay = 0.5 * (pts[8][1] + pts[12][1])
            az = 0.5 * (pts_z[8] + pts_z[12]) if len(pts_z) > 12 else 0.0
        cur_scale = compute_palm_scale(pts)

        self._motion_history = [
            item
            for item in self._motion_history
            if (now_sec - item[0]) <= 0.50 and item[5] == mode
        ]
        baseline = [item for item in self._motion_history if 0.08 <= (now_sec - item[0]) <= 0.45]

        # 2a) Forward camera push -> Left Click (1 finger) or Right Click (2 fingers).
        max_scale_ratio = 1.0
        clicked_here = False
        if baseline:
            max_scale_ratio = max(cur_scale / max(item[3], 0.03) for item in baseline)
            push_match = any(
                math.hypot(ax - bx, ay - by) <= 0.075
                and (
                    (cur_scale / max(bs, 0.03)) >= self._config.push_scale_threshold
                    or (
                        len(pts_z) > 8
                        and (az - bz) <= -0.045
                        and (cur_scale / max(bs, 0.03)) >= 1.04
                    )
                )
                for _bt, bx, by, bs, bz, _bm in baseline
            )
            if (
                push_match
                and self._config.pointer_enabled
                and now_sec >= self._click_cooldown_until
            ):
                self._click_cooldown_until = now_sec + self._config.click_cooldown_sec
                self._motion_history.clear()
                cx, cy = self._smooth_cursor or (0.0, 0.0)
                ev_name = "left_click" if mode == "one_finger" else "right_click"
                events.append(
                    GestureEvent(
                        gesture=ev_name,
                        confidence=round(min(0.99, 0.6 + 0.25 * (max_scale_ratio - 1.0)), 3),
                        hand=primary.handedness,
                        x=round(cx, 4),
                        y=round(cy, 4),
                    )
                )
                action = ev_name
                clicked_here = True

        # 2b) Fast directional swipe -> Scroll (1-finger) or Synaptics App/Desktop (2-finger).
        swiped_here = False
        if not clicked_here and baseline:
            swipe_dir = ""
            best_mag = 0.0
            for _bt, bx, by, bs, _bz, _bm in baseline:
                if (cur_scale / max(bs, 0.03)) >= 1.12:
                    continue
                dx = ax - bx
                dy = ay - by
                adx, ady = abs(dx), abs(dy)
                if max(adx, ady) < self._config.swipe_distance_threshold:
                    continue
                if adx >= ady * 1.7 and adx > best_mag:
                    best_mag = adx
                    swipe_dir = "left" if dx < 0 else "right"
                elif ady >= adx * 1.7 and ady > best_mag:
                    best_mag = ady
                    swipe_dir = "up" if dy < 0 else "down"

            if swipe_dir:
                if (
                    mode == "one_finger"
                    and self._config.scroll_enabled
                    and now_sec >= self._scroll_cooldown_until
                ):
                    self._scroll_cooldown_until = now_sec + self._config.scroll_cooldown_sec
                    self._motion_history.clear()
                    ev_name = f"scroll_{swipe_dir}"
                    events.append(
                        GestureEvent(
                            gesture=ev_name,
                            confidence=0.9,
                            hand=primary.handedness,
                        )
                    )
                    action = ev_name
                    swiped_here = True
                elif mode == "two_finger" and now_sec >= self._app_switch_cooldown_until:
                    self._app_switch_cooldown_until = (
                        now_sec + self._config.app_switch_cooldown_sec
                    )
                    self._motion_history.clear()
                    synaptics_map = {
                        "up": "task_view",
                        "down": "show_desktop",
                        "left": "app_switch_prev",
                        "right": "app_switch_next",
                    }
                    ev_name = synaptics_map[swipe_dir]
                    events.append(
                        GestureEvent(
                            gesture=ev_name,
                            confidence=0.92,
                            hand=primary.handedness,
                        )
                    )
                    action = ev_name
                    swiped_here = True

        if not clicked_here and not swiped_here:
            self._motion_history.append((now_sec, ax, ay, cur_scale, az, mode))

        # 2c) Gentle 1-finger pointing smoothly moves desktop cursor (frozen during push/swipe).
        if (
            self._config.pointer_enabled
            and mode == "one_finger"
            and not clicked_here
            and not swiped_here
            and max_scale_ratio < 1.09
        ):
            tx = self._map_comfort_zone(ax)
            ty = self._map_comfort_zone(ay)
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
            if self._on_cursor_move is not None:
                with contextlib.suppress(Exception):
                    self._on_cursor_move(sx, sy)
            if not action:
                action = "point_move"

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
