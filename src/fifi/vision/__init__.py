"""Toggleable CPU-only 2-hand webcam gesture controls (0 MB VRAM)."""

from __future__ import annotations

from fifi.vision.gestures import (
    GESTURE_GUIDE,
    HAND_CONNECTIONS,
    GestureMonitorStats,
    GestureObservation,
    GesturePipeline,
    HandTrack,
    MediaPipeOpenPalmDetector,
    OpenCVCameraSource,
    compute_frame_luma,
    compute_palm_scale,
    compute_pinch_ratio,
    default_gesture_cache_dir,
    extended_fingers,
    is_clenched_fist,
    move_cursor_normalized,
    pause_active_media,
    perform_mouse_click,
    perform_mouse_scroll,
    perform_window_gesture,
    render_gesture_debug_jpeg,
)

__all__ = [
    "GESTURE_GUIDE",
    "HAND_CONNECTIONS",
    "GestureMonitorStats",
    "GestureObservation",
    "GesturePipeline",
    "HandTrack",
    "MediaPipeOpenPalmDetector",
    "OpenCVCameraSource",
    "compute_frame_luma",
    "compute_palm_scale",
    "compute_pinch_ratio",
    "default_gesture_cache_dir",
    "extended_fingers",
    "is_clenched_fist",
    "move_cursor_normalized",
    "pause_active_media",
    "perform_mouse_click",
    "perform_mouse_scroll",
    "perform_window_gesture",
    "render_gesture_debug_jpeg",
]
