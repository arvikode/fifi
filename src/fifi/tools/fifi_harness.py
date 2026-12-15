"""Lightweight Project Fifi desktop viewport capture and universal OS/browser action harness."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import ctypes.wintypes
import io
import json
import math
import re
import sys
import time
import urllib.parse
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import httpx
import numpy as np
from PIL import Image, ImageGrab

from fifi.audio.speaker import WindowsAudioMeter
from fifi.config import SafetyConfig
from fifi.core.guardrails import GuardrailPolicy, build_guardrail_policy
from fifi.core.improvement import ImprovementEntry, ImprovementStore
from fifi.core.planner import ActionLedger
from fifi.core.postconditions import WorldProbe, check_postcondition, strip_harness_context
from fifi.core.recorder import SessionRecorder
from fifi.core.skills import SkillKnowledgeStore, adapt_skills_context_for_fifi
from fifi.core.task_loop import ActionStep, StepEvidence, is_repeatable_click_label
from fifi.core.task_manager import TaskManager
from fifi.core.world_state import ElementNode, TabNode, WorldStateTracker
from fifi.providers.base import ToolDefinition

if TYPE_CHECKING:
    from fifi.core.episodic_memory import EpisodicMemoryStore
    from fifi.core.memory import UserMemoryStore
    from fifi.core.notes import NoteManager
    from fifi.core.vault import PiiVault
from fifi.tools.apps import _APP_ALIASES, close_desktop_app, open_desktop_app
from fifi.tools.cua_bridge import CuaDriverBridge, _expand_search_needles
from fifi.tools.desktop_harness import (
    _dpi_aware_context,
    _focus_hwnd,
    click_desktop_control,
    control_desktop_window,
    execute_calculator_via_uia,
    focus_window_reliable,
    list_matching_windows,
    read_focused_uia_value,
    send_desktop_hotkey,
    write_focused_uia_value,
)
from fifi.tools.mcp_bridge import MCPToolBridge, match_playwright_page_item
from fifi.tools.screen import (
    get_foreground_window_info,
    list_visible_windows,
    send_hotkey,
    send_unicode_text,
)
from fifi.tools.web_research import web_research

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_PLAY_PAUSE = 0xB3
_VK_VOLUME_MUTE = 0xAD
_VK_VOLUME_DOWN = 0xAE
_VK_VOLUME_UP = 0xAF

_BROWSER_PROCESS_HINTS: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"}
)

_DESTRUCTIVE_CLICK_PATTERNS: tuple[str, ...] = (
    "delete permanently",
    "empty recycle bin",
    "confirm purchase",
    "place order",
    "pay now",
    "format drive",
    "erase disk",
    "delete account",
)

_CAPTCHA_GATES: tuple[str, ...] = (
    "google.com/sorry",
    "/sorry/index",
    "i'm not a robot",
    "our systems have detected unusual traffic",
    "verify you are human",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "cf-turnstile",
    "hcaptcha",
    "recaptcha",
)


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


@dataclass(frozen=True, slots=True)
class ViewportCapture:
    """Compressed viewport JPEG + exact DPI-aware virtual desktop bounds."""

    jpeg_bytes: bytes
    origin_x: int
    origin_y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class HarnessToolOutcome:
    """Result returned by FifiHarness back to Gemini Live with optional fresh visual."""

    text: str
    screenshot_jpeg: bytes | None = None
    viewport_summary: str = ""
    blocked_captcha: bool = False
    screenshot_width: int = 0
    screenshot_height: int = 0


def get_virtual_screen_bounds() -> tuple[int, int, int, int]:
    """Return `(origin_x, origin_y, width, height)` in DPI-aware physical pixels."""
    if sys.platform != "win32":
        return 0, 0, 1440, 810
    with _dpi_aware_context():
        user32 = ctypes.windll.user32
        x = int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        y = int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        w = int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        h = int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        if w <= 0 or h <= 0:
            x, y = 0, 0
            w = max(1, int(user32.GetSystemMetrics(_SM_CXSCREEN)))
            h = max(1, int(user32.GetSystemMetrics(_SM_CYSCREEN)))
        return x, y, w, h


def normalize_to_screen_px(
    x_norm: int | float,
    y_norm: int | float,
    bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """Map `[0..1000]` normalized screen coordinates to DPI-aware Windows pixels."""
    ox, oy, w, h = bounds if bounds is not None else get_virtual_screen_bounds()
    nx = max(0.0, min(1000.0, float(x_norm))) / 1000.0
    ny = max(0.0, min(1000.0, float(y_norm))) / 1000.0
    px = ox + round(nx * max(1, w - 1))
    py = oy + round(ny * max(1, h - 1))
    return int(px), int(py)


def capture_viewport_screenshot(
    *,
    max_width: int = 1024,
    quality: int = 75,
) -> ViewportCapture | None:
    """Capture the Windows desktop cleanly (~15 ms) via GDI BitBlt."""
    if sys.platform != "win32":
        return None
    ox, oy, w, h = get_virtual_screen_bounds()
    if w <= 0 or h <= 0:
        return None

    img: Image.Image | None = None
    with _dpi_aware_context():
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        desktop_dc = user32.GetDC(0)
        if desktop_dc:
            mem_dc = 0
            bmp = 0
            old_obj = 0
            try:
                mem_dc = gdi32.CreateCompatibleDC(desktop_dc)
                bmp = gdi32.CreateCompatibleBitmap(desktop_dc, w, h)
                if mem_dc and bmp:
                    old_obj = gdi32.SelectObject(mem_dc, bmp)
                    # SRCCOPY (0x00CC0020) | CAPTUREBLT (0x40000000); HUD uses capture exclusion.
                    if gdi32.BitBlt(mem_dc, 0, 0, w, h, desktop_dc, ox, oy, 0x40CC0020):
                        bmi = _BITMAPINFO()
                        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                        bmi.bmiHeader.biWidth = w
                        bmi.bmiHeader.biHeight = -h  # Top-down DIB
                        bmi.bmiHeader.biPlanes = 1
                        bmi.bmiHeader.biBitCount = 32
                        bmi.bmiHeader.biCompression = 0  # BI_RGB
                        buf = ctypes.create_string_buffer(w * h * 4)
                        if gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0) > 0:
                            img = Image.frombuffer(
                                "RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1
                            ).convert("RGB")
            except Exception:
                img = None
            finally:
                with contextlib.suppress(Exception):
                    if old_obj and mem_dc:
                        gdi32.SelectObject(mem_dc, old_obj)
                with contextlib.suppress(Exception):
                    if bmp:
                        gdi32.DeleteObject(bmp)
                with contextlib.suppress(Exception):
                    if mem_dc:
                        gdi32.DeleteDC(mem_dc)
                with contextlib.suppress(Exception):
                    user32.ReleaseDC(0, desktop_dc)

    if img is None:
        with contextlib.suppress(Exception):
            img = ImageGrab.grab(all_screens=True).convert("RGB")
            w, h = img.size
    if img is None:
        return None

    if w > max_width:
        target_h = max(1, round(h * (max_width / float(w))))
        img = img.resize((max_width, target_h), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality, optimize=False)
    return ViewportCapture(
        jpeg_bytes=out.getvalue(),
        origin_x=ox,
        origin_y=oy,
        width=w,
        height=h,
    )


def _perform_win32_mouse_click(px: int, py: int, *, button: str = "left", clicks: int = 1) -> bool:
    if sys.platform != "win32":
        return False

    class _MI(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _U(ctypes.Union):
        _fields_ = [("mi", _MI)]

    class _INP(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("u", _U)]

    try:
        with _dpi_aware_context():
            user32 = ctypes.windll.user32
            if not user32.SetCursorPos(int(px), int(py)):
                return False
            ox, oy, vw, vh = get_virtual_screen_bounds()
            abs_flags = _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK
            ax = max(0, min(65535, int(((int(px) - ox) + 0.5) * 65536 / max(1, vw))))
            ay = max(0, min(65535, int(((int(py) - oy) + 0.5) * 65536 / max(1, vh))))
            mv_abs = _INP(type=0, u=_U(mi=_MI(ax, ay, 0, abs_flags, 0, 0)))
            user32.SendInput(1, ctypes.byref(mv_abs), ctypes.sizeof(_INP))
            # Relative move nudge wakes auto-hidden hover controls (e.g., YouTube player bar).
            nudge_a = _INP(type=0, u=_U(mi=_MI(1, 0, 0, _MOUSEEVENTF_MOVE, 0, 0)))
            nudge_b = _INP(type=0, u=_U(mi=_MI(-1, 0, 0, _MOUSEEVENTF_MOVE, 0, 0)))
            user32.SendInput(2, (_INP * 2)(nudge_a, nudge_b), ctypes.sizeof(_INP))
            time.sleep(0.075)
            down_flag, up_flag = (
                (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP)
                if button.lower() == "right"
                else (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP)
            )
            for _ in range(max(1, min(3, clicks))):
                down = _INP(type=0, u=_U(mi=_MI(0, 0, 0, down_flag, 0, 0)))
                if int(user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INP))) != 1:
                    return False
                time.sleep(0.045)
                up = _INP(type=0, u=_U(mi=_MI(0, 0, 0, up_flag, 0, 0)))
                if int(user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INP))) != 1:
                    return False
                time.sleep(0.04)
        return True
    except Exception:
        return False


def _perform_win32_mouse_drag(sx: int, sy: int, ex: int, ey: int) -> bool:
    """Press, smoothly drag across screen coordinates without pointer acceleration, and release."""
    if sys.platform != "win32":
        return False

    class _MI(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _U(ctypes.Union):
        _fields_ = [("mi", _MI)]

    class _INP(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("u", _U)]

    try:
        with _dpi_aware_context():
            user32 = ctypes.windll.user32
            if not user32.SetCursorPos(int(sx), int(sy)):
                return False
            ox, oy, vw, vh = get_virtual_screen_bounds()
            abs_flags = _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK

            def _to_abs(px: int, py: int) -> tuple[int, int]:
                ax = max(0, min(65535, int(((px - ox) + 0.5) * 65536 / max(1, vw))))
                ay = max(0, min(65535, int(((py - oy) + 0.5) * 65536 / max(1, vh))))
                return ax, ay

            time.sleep(0.025)
            down = _INP(type=0, u=_U(mi=_MI(0, 0, 0, _MOUSEEVENTF_LEFTDOWN, 0, 0)))
            if int(user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INP))) != 1:
                return False
            time.sleep(0.025)
            dist = math.hypot(ex - sx, ey - sy)
            steps = max(6, min(20, round(dist / 16.0) + 2))
            for step in range(1, steps + 1):
                cur_x = round(sx + (ex - sx) * (step / steps))
                cur_y = round(sy + (ey - sy) * (step / steps))
                ax, ay = _to_abs(cur_x, cur_y)
                mv = _INP(type=0, u=_U(mi=_MI(ax, ay, 0, abs_flags, 0, 0)))
                user32.SendInput(1, ctypes.byref(mv), ctypes.sizeof(_INP))
                time.sleep(0.004)
            time.sleep(0.025)
            up = _INP(type=0, u=_U(mi=_MI(0, 0, 0, _MOUSEEVENTF_LEFTUP, 0, 0)))
            if int(user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INP))) != 1:
                return False
        return True
    except Exception:
        return False


def _perform_win32_scroll(px: int, py: int, *, direction: str, amount: int) -> bool:
    if sys.platform != "win32":
        return False

    class _MI(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _U(ctypes.Union):
        _fields_ = [("mi", _MI)]

    class _INP(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("u", _U)]

    low = direction.strip().lower()
    if low == "top":
        return send_hotkey(0x24)
    if low == "bottom":
        return send_hotkey(0x23)

    notches = max(1, min(15, int(amount)))
    with _dpi_aware_context():
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(px), int(py))
        time.sleep(0.02)
        if low in {"left", "right"}:
            flag = _MOUSEEVENTF_HWHEEL
            delta = (120 * notches) if low == "right" else (-120 * notches)
        else:
            flag = _MOUSEEVENTF_WHEEL
            delta = (120 * notches) if low == "up" else (-120 * notches)
        inp = _INP(type=0, u=_U(mi=_MI(0, 0, delta & 0xFFFFFFFF, flag, 0, 0)))
        return int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INP))) == 1


def list_visible_windows_labeled(
    exclude_hwnds: set[int] | None = None, limit: int = 10
) -> list[str]:
    """List visible uncloaked windows with process hints (e.g. `[Antigravity]`)."""
    if sys.platform != "win32":
        return []
    excluded = exclude_hwnds or set()
    try:
        import win32api
        import win32gui
        import win32process

        from fifi.tools.desktop_harness import _is_window_cloaked

        labels: list[str] = []

        def _cb(hwnd: int, _extra: object) -> bool:
            if len(labels) >= limit:
                return False
            if (
                hwnd in excluded
                or not win32gui.IsWindowVisible(hwnd)
                or _is_window_cloaked(int(hwnd))
            ):
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if (
                not title
                or title in {"Fifi", "Fifi Planner Debug", "Program Manager", "Settings"}
                or title.startswith("Cua.AgentCursorOverlay")
            ):
                return True
            stem = ""
            with contextlib.suppress(Exception):
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid:
                    handle = win32api.OpenProcess(0x1000, False, pid)
                    try:
                        exe = str(win32process.GetModuleFileNameEx(handle, 0))
                        stem = exe.rsplit("\\", 1)[-1].removesuffix(".exe").strip()
                    finally:
                        win32api.CloseHandle(handle)
            if stem.lower() == "cua-driver":
                return True
            entry = (
                f"{title} [{stem}]"
                if stem and stem.lower() not in title.lower()
                else title
            )
            if entry not in labels:
                labels.append(entry)
            return True

        win32gui.EnumWindows(_cb, None)
        return labels
    except Exception:
        return list_visible_windows(exclude_hwnds, limit)


def jpegs_mean_diff(pre_jpeg: bytes | None, post_jpeg: bytes | None) -> float:
    """Measure mean 0..255 luma delta across 64x36 thumbnails to detect unchanged screens."""
    if pre_jpeg is None or post_jpeg is None:
        return 99.0
    if pre_jpeg == post_jpeg:
        return 0.0
    try:
        img_a = Image.open(io.BytesIO(pre_jpeg)).convert("L").resize((64, 36))
        img_b = Image.open(io.BytesIO(post_jpeg)).convert("L").resize((64, 36))
        arr_a = np.asarray(img_a, dtype=np.float32)
        arr_b = np.asarray(img_b, dtype=np.float32)
        return float(np.mean(np.abs(arr_a - arr_b)))
    except Exception:
        return 99.0


def jpegs_region_diff(
    pre_jpeg: bytes | None,
    post_jpeg: bytes | None,
    x_norm: float,
    y_norm: float,
    *,
    rx_norm: float = 170.0,
    ry_norm: float = 110.0,
) -> float:
    """Measure mean 0..255 luma delta in a tight [0..1000] crop around `(x_norm, y_norm)`."""
    if pre_jpeg is None or post_jpeg is None:
        return 99.0
    if pre_jpeg == post_jpeg:
        return 0.0
    try:
        img_a = Image.open(io.BytesIO(pre_jpeg)).convert("L").resize((320, 180))
        img_b = Image.open(io.BytesIO(post_jpeg)).convert("L").resize((320, 180))
        x1 = max(0, int(((x_norm - rx_norm) / 1000.0) * 320))
        y1 = max(0, int(((y_norm - ry_norm) / 1000.0) * 180))
        x2 = min(320, max(x1 + 8, int(((x_norm + rx_norm) / 1000.0) * 320)))
        y2 = min(180, max(y1 + 6, int(((y_norm + ry_norm) / 1000.0) * 180)))
        arr_a = np.asarray(img_a.crop((x1, y1, x2, y2)), dtype=np.float32)
        arr_b = np.asarray(img_b.crop((x1, y1, x2, y2)), dtype=np.float32)
        return float(np.mean(np.abs(arr_a - arr_b)))
    except Exception:
        return 99.0


def _parse_drag_path(
    path_text: str,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Parse `'x1,y1->x2,y2; ...'` or `'x1,y1->x2,y2->x3,y3'` stroke sequences."""
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for chain in path_text.split(";"):
        pts: list[tuple[float, float]] = []
        for raw_pt in chain.split("->"):
            coords = re.findall(r"-?\d+(?:\.\d+)?", raw_pt)
            if len(coords) >= 2:
                pts.append((float(coords[0]), float(coords[1])))
        for idx in range(len(pts) - 1):
            segments.append((pts[idx], pts[idx + 1]))
    return segments


_TEXT_FIELD_HINT_TERMS = (
    "subject",
    "to",
    "cc",
    "bcc",
    "body",
    "message",
    "recipient",
    "email",
    "address",
    "search",
    "title",
    "description",
    "comment",
    "reply",
    "field",
    "box",
    "input",
    "compose",
)
_FIELD_ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "to": ("to recipients", "to:", "recipient", "to"),
    "cc": ("cc recipients", "cc:", "cc"),
    "bcc": ("bcc recipients", "bcc:", "bcc"),
    "subject": ("subject box", "subject line", "subject"),
    "body": ("message body", "describe your message", "compose", "email body", "body"),
    "search": ("search box", "search bar", "ask gmail", "search"),
}
_UIA_MATCH_ALIASES: dict[str, tuple[str, ...]] = {
    "subject": ("subject", "subject box"),
    "to": ("to recipients", "to"),
    "cc": ("cc",),
    "bcc": ("bcc",),
    "body": ("message body", "describe your message", "body"),
    "message body": ("message body", "describe your message"),
    "don't save": ("don't save", "dont save", "discard"),
    "save": ("save",),
}
_MULTI_SCROLL_CUE_RE = re.compile(
    r"\b(twice|two times|multiple|several|more|keep|until|find|bottom|very top|"
    r"far|row|pages|lot|continuously|again|further|all the way)\b",
    re.IGNORECASE,
)
_FORCE_CLOSE_CONFIRM_RE = re.compile(
    r"\b(don'?t save|dont save|do not save|discard|without saving|"
    r"force\s*close|kill\s*it|close\s+anyway|yes\b.*\bclose|confirm)\b",
    re.IGNORECASE,
)
_AFFIRMATIVE_REPLY_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|sure|go ahead|do it|ok|okay|please)[.!]?\s*$",
    re.IGNORECASE,
)

_FAILURE_MARKERS = (
    "[warn",
    "could not",
    "still open",
    "failed",
    "no open",
    "not found",
    "unable to",
    "unknown tool",
    "doesn't appear to be open",
)


def _looks_like_failure(text: str) -> bool:
    """Heuristic: did a tool outcome describe a failed or unverified action?"""
    low = strip_harness_context(text).lower()
    return any(marker in low for marker in _FAILURE_MARKERS)


_MAX_DRAG_SEGMENTS = 36
_CANVAS_LABEL_TOKENS = (
    "canvas",
    "interior",
    "pixel",
    "coordinate",
    "region",
    "area",
    "point",
)
_PAINT_UI_CONTROL_TOKENS = (
    "fill",
    "pencil",
    "brush",
    "eraser",
    "picker",
    "magnifier",
    "size",
    "color",
    "colour",
    "edit",
    "save",
    "file",
    "view",
    "shape",
    "oval",
    "line",
    "curve",
    "rect",
    "triangle",
    "polygon",
    "diamond",
    "star",
    "select",
    "crop",
    "rotate",
    "flip",
    "resize",
    "zoom",
    "undo",
    "redo",
    "copilot",
    "layers",
    "close",
    "minim",
    "maxim",
    "restore",
    "don't",
    "dont",
    "cancel",
    "menu",
    "button",
    "tab",
    "black",
    "grey",
    "gray",
    "red",
    "orange",
    "yellow",
    "green",
    "turquoise",
    "indigo",
    "purple",
    "white",
    "brown",
    "rose",
    "gold",
    "lime",
    "lavender",
)


_PIXEL_CHECKED_TOOLS: frozenset[str] = frozenset(
    {"click_screen", "drag_screen", "scroll_screen", "type_text", "press_hotkey"}
)
_REPEATABLE_HOTKEYS: frozenset[str] = frozenset(
    {
        "up",
        "down",
        "left",
        "right",
        "enter",
        "return",
        "space",
        "tab",
        "esc",
        "escape",
        "pgup",
        "pgdn",
        "page_up",
        "page_down",
        "home",
        "end",
        "backspace",
        "delete",
        "ctrl+z",
        "ctrl+y",
    }
)
_FLASH_COOLDOWN_UNTIL: dict[str, float] = {}


def _is_repeatable_hotkey(keys_raw: str) -> bool:
    """Return True when `keys_raw` holds repeatable navigation/game/undo key(s)."""
    parts = [part.strip().lower() for part in keys_raw.split(";") if part.strip()]
    return bool(parts) and all(part in _REPEATABLE_HOTKEYS for part in parts)


def get_cursor_pos() -> tuple[int, int] | None:
    """Return physical desktop cursor `(x, y)` on Windows, else None."""
    if sys.platform != "win32":
        return None
    with _dpi_aware_context():
        pt = ctypes.wintypes.POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    return None


def get_escape_pressed() -> bool:
    """Return True if physical `Esc` was pressed since the previous check on Windows."""
    if sys.platform != "win32":
        return False
    with contextlib.suppress(Exception):
        return bool(int(ctypes.windll.user32.GetAsyncKeyState(0x1B)) & 0x0001)
    return False


def _classify_field_role(text: str) -> str | None:
    low = " ".join(text.strip().lower().split())
    if not low:
        return None
    for role, phrases in _FIELD_ROLE_ALIASES.items():
        for p in phrases:
            if p == low or (len(p) >= 3 and re.search(rf"\b{re.escape(p)}\b", low)):
                return role
            if p == "to" and re.fullmatch(r"to(?:\s+(?:field|box|line|input|recipients))?", low):
                return "to"
    return None


def _focus_conflicts_with_label(wanted_label: str, focused_label: str) -> bool:
    """Return True only when both labels identify distinct known form field roles."""
    wanted_role = _classify_field_role(wanted_label)
    focused_role = _classify_field_role(focused_label)
    return bool(wanted_role and focused_role and wanted_role != focused_role)


def _get_focused_uia_label() -> str:
    """Read active focused control name/id quickly via Windows UIA (~5 ms)."""
    if sys.platform != "win32":
        return ""
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl = auto.GetFocusedControl()
            if ctrl is None:
                return ""
            name = str(getattr(ctrl, "Name", "") or "").strip()
            if name:
                return name[:80]
            return str(getattr(ctrl, "AutomationId", "") or "").strip()[:80]
    except Exception:
        return ""


_CHROME_BAR_TERMS = (
    "address",
    "omnibox",
    "url",
    "tab",
    "back",
    "forward",
    "refresh",
    "reload",
    "bookmark",
    "extension",
    "close",
    "minimize",
    "minimise",
    "maximize",
    "maximise",
)


_FRAME_CONTROL_NAMES: frozenset[str] = frozenset(
    {"system", "minimise", "minimize", "maximise", "maximize", "restore", "close"}
)


def _window_looks_like_browser(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        buf = ctypes.create_unicode_buffer(128)
        ctypes.windll.user32.GetClassNameW(int(hwnd), buf, 128)
        cls = buf.value.lower()
        return any(tok in cls for tok in ("chrome_widgetwin", "mozillawindowclass"))
    except Exception:
        return False


def _find_uia_target_norm_xy(
    hwnd: int,
    label: str,
    bounds: tuple[int, int, int, int],
    *,
    editable_only: bool = False,
    actionable_only: bool = False,
    hint_xy: tuple[int, int] | None = None,
    on_error: Callable[[str], None] | None = None,
    is_browser: bool | None = None,
) -> tuple[int, int] | None:
    """Locate a named interactive control inside `hwnd` via bounded Windows UIA search."""
    if sys.platform != "win32" or not hwnd or not label.strip():
        return None
    ox, oy, w, h = bounds
    if w <= 0 or h <= 0:
        return None
    clean_lbl = " ".join(label.strip().lower().split())
    for suffix in (" input field", " input box", " field", " line", " box", " button"):
        clean_lbl = clean_lbl.removesuffix(suffix).strip()
    if not clean_lbl:
        return None
    needles = tuple(
        dict.fromkeys(
            [*_UIA_MATCH_ALIASES.get(clean_lbl, (clean_lbl,)), *_expand_search_needles(clean_lbl)]
        )
    )
    short_exact_only = all(len(n) <= 3 for n in needles)
    allow_top_bar = any(any(tok in n for tok in _CHROME_BAR_TERMS) for n in needles)
    browser_mode = _window_looks_like_browser(hwnd) if is_browser is None else is_browser
    allowed_types = (
        {"EditControl", "ComboBoxControl", "DocumentControl"}
        if editable_only
        else {
            "EditControl",
            "ComboBoxControl",
            "ButtonControl",
            "MenuItemControl",
            "HyperlinkControl",
            "DocumentControl",
        }
    )
    if actionable_only:
        allowed_types.discard("DocumentControl")
    errors: list[str] = []
    try:
        import uiautomation as auto

        deadline = time.monotonic() + 0.18
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return None
            queue: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            best: tuple[int, tuple[int, int]] | None = None
            while queue and visited < 320 and time.monotonic() < deadline:
                node, depth = queue.pop(0)
                visited += 1
                ctype = str(getattr(node, "ControlTypeName", "") or "")
                cname = " ".join(str(getattr(node, "Name", "") or "").lower().split())
                if cname and ctype in allowed_types:
                    rank: int | None = None
                    if any(cname == n for n in needles):
                        rank = 0
                    elif (
                        actionable_only
                        and short_exact_only
                        and any(
                            re.match(rf"^{re.escape(n)}(?:\b[\s,:-])", cname)
                            for n in needles
                        )
                    ) or (
                        not short_exact_only
                        and any(
                            re.search(rf"\b{re.escape(n)}\b", cname)
                            for n in needles
                            if len(n) >= 4
                        )
                    ):
                        rank = 1
                    elif not short_exact_only and any(
                        n in cname for n in needles if len(n) >= 4
                    ):
                        rank = 2
                    if rank is not None:
                        try:
                            rc = node.BoundingRectangle
                            if rc and rc.width() > 4 and rc.height() > 4:
                                cx = int((rc.left + rc.right) // 2)
                                cy = int((rc.top + rc.bottom) // 2)
                                if ox <= cx <= ox + w and oy <= cy <= oy + h:
                                    nx = max(
                                        0,
                                        min(1000, round(((cx - ox) / max(1, w - 1)) * 1000)),
                                    )
                                    ny = max(
                                        0,
                                        min(1000, round(((cy - oy) / max(1, h - 1)) * 1000)),
                                    )
                                    # Reject Chrome top toolbar / extension icons for page targets.
                                    if browser_mode and ny < 105 and not allow_top_bar:
                                        continue
                                    if (
                                        hint_xy is not None
                                        and hint_xy[1] >= 120
                                        and abs(ny - hint_xy[1]) > 340
                                    ):
                                        continue
                                    if ctype in {"EditControl", "ComboBoxControl"} and rank == 0:
                                        if errors and on_error is not None:
                                            on_error("; ".join(errors))
                                        return nx, ny
                                    if best is None or rank < best[0]:
                                        best = (rank, (nx, ny))
                        except Exception as exc:
                            if len(errors) < 5:
                                errors.append(
                                    f"bounds {type(exc).__name__}: {exc}"[:160]
                                )
                if depth < 14:
                    try:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception as exc:
                        if len(errors) < 5:
                            errors.append(
                                f"child enumeration {type(exc).__name__}: {exc}"[:160]
                            )
            if errors and on_error is not None:
                on_error("; ".join(errors))
            return best[1] if best is not None else None
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}"[:160])
        if on_error is not None:
            on_error("; ".join(errors))
        return None


def refine_click_target_via_flash(
    jpeg_bytes: bytes,
    label: str,
    hint_xy: tuple[int, int],
    *,
    api_key: str,
    model_id: str = "gemini-3.6-flash",
    client: httpx.Client | None = None,
    on_error: Callable[[str], None] | None = None,
) -> tuple[int, int] | None:
    """Refine exact [0..1000] click center using fast non-thinking Flash vision grounding."""
    if not api_key or not label.strip() or not jpeg_bytes:
        return None
    prompt = (
        f'Locate the exact clickable center of "{label}" on this 0..1000 normalized '
        "desktop screenshot. If the target is a text input box/field, pick a point "
        "strictly INSIDE the editable input area itself (not a row label, chip, or "
        f"neighboring box above/below it). Note a prior rough guess was {hint_xy} — "
        'ignore it if the layout shifted. Return ONLY raw JSON {"x": int, "y": int}.'
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "inlineData": {
                            "mimeType": "image/jpeg",
                            "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                        }
                    },
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 60,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    candidates = list(
        dict.fromkeys([model_id, "gemini-3.5-flash", "gemini-3.8-flash", "gemini-3-flash-preview"])
    )
    own_client = client is None
    http = client or httpx.Client(timeout=6.5)
    now = time.monotonic()
    try:
        for cand in candidates:
            if _FLASH_COOLDOWN_UNTIL.get(cand, 0.0) > now:
                continue
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{cand}:generateContent"
            )
            try:
                resp = http.post(url, headers={"x-goog-api-key": api_key}, json=payload)
                if resp.status_code == 429:
                    if on_error is not None:
                        on_error(f"{cand}: HTTP 429")
                    _FLASH_COOLDOWN_UNTIL[cand] = time.monotonic() + 60.0
                    continue
                if resp.status_code != 200:
                    if on_error is not None:
                        on_error(f"{cand}: HTTP {resp.status_code}")
                    _FLASH_COOLDOWN_UNTIL[cand] = time.monotonic() + 25.0
                    continue
                data = resp.json()
                txt = str(data["candidates"][0]["content"]["parts"][0]["text"])
                m = re.search(r"\{[^}]+\}", txt)
                if not m:
                    continue
                parsed = json.loads(m.group(0))
                rx = max(0, min(1000, round(float(parsed["x"]))))
                ry = max(0, min(1000, round(float(parsed["y"]))))
                return rx, ry
            except Exception as exc:
                if on_error is not None:
                    on_error(f"{cand}: {type(exc).__name__}: {exc}"[:240])
                _FLASH_COOLDOWN_UNTIL[cand] = time.monotonic() + 25.0
                continue
        return None
    finally:
        if own_client:
            http.close()


_CHROME_TAB_ALIASES: dict[str, tuple[str, ...]] = {
    "gmail": ("gmail", "inbox", "mail"),
    "inbox": ("inbox", "gmail", "mail"),
    "mail": ("gmail", "inbox", "mail"),
    "yt": ("youtube",),
    "youtube": ("youtube",),
    "ai studio": ("ai studio", "aistudio"),
}

_PROMPT_APP_HINTS: tuple[tuple[str, str], ...] = (
    ("paint", "mspaint"),
    ("mspaint", "mspaint"),
    ("notepad", "notepad"),
    ("calculator", "calculator"),
    ("calc", "calculator"),
    ("chrome", "chrome"),
    ("browser", "chrome"),
    ("explorer", "explorer"),
    ("terminal", "WindowsTerminal"),
    ("cmd", "cmd"),
)


_ACTIONABLE_UIA_TYPES: dict[str, tuple[str, bool]] = {
    "ButtonControl": ("button", True),
    "EditControl": ("edit", False),
    "LinkControl": ("link", True),
    "ListItemControl": ("listitem", True),
    "TabItemControl": ("tab", True),
    "MenuItemControl": ("menuitem", True),
    "CheckBoxControl": ("checkbox", True),
    "RadioButtonControl": ("radio", True),
    "ComboBoxControl": ("combobox", False),
}


def _collect_uia_elements(
    hwnd: int,
    *,
    max_items: int = 200,
    on_error: Callable[[str], None] | None = None,
) -> list[ElementNode]:
    """Walk one window's UIA tree and index its actionable, named controls."""
    if sys.platform != "win32" or not hwnd:
        return []
    found: list[ElementNode] = []
    errors: list[str] = []
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                errors.append("ControlFromHandle returned no root")
                if on_error is not None:
                    on_error("ControlFromHandle returned no root")
                return []
            queue: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            while queue and len(found) < max_items and visited < 900:
                node, depth = queue.pop(0)
                visited += 1
                ctype = str(getattr(node, "ControlTypeName", "") or "")
                spec = _ACTIONABLE_UIA_TYPES.get(ctype)
                auto_id = str(getattr(node, "AutomationId", "") or "")
                if spec is not None:
                    role, invokable = spec
                    name = str(getattr(node, "Name", "") or "").strip()
                    if name:
                        rc = node.BoundingRectangle
                        bounds = (
                            (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                            if rc
                            else (0, 0, 0, 0)
                        )
                        found.append(
                            ElementNode(
                                window_hwnd=hwnd,
                                role=role,
                                name=name[:80],
                                automation_id=auto_id[:60],
                                bounds=bounds,
                                enabled=bool(getattr(node, "IsEnabled", True)),
                                invokable=invokable,
                            )
                        )
                elif ctype == "GroupControl" and auto_id == "image":
                    name = str(getattr(node, "Name", "") or "").strip()
                    if "canvas" in name.lower():
                        rc = node.BoundingRectangle
                        if rc:
                            bounds = (
                                int(rc.left),
                                int(rc.top),
                                int(rc.right),
                                int(rc.bottom),
                            )
                            if bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                                found.append(
                                    ElementNode(
                                        window_hwnd=hwnd,
                                        role="canvas",
                                        name="Paint Canvas",
                                        automation_id="image",
                                        bounds=bounds,
                                        enabled=True,
                                        invokable=False,
                                    )
                                )
                if depth < 12 and ctype not in {
                    "DocumentControl",
                    "ScrollBarControl",
                    "StatusBarControl",
                }:
                    try:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception as exc:
                        if len(errors) < 5:
                            errors.append(
                                f"child enumeration {type(exc).__name__}: {exc}"[:160]
                            )
    except Exception as exc:
        if len(errors) < 5:
            errors.append(f"tree scan {type(exc).__name__}: {exc}"[:160])
        if errors and on_error is not None:
            on_error("; ".join(errors))
        return found
    if errors and on_error is not None:
        on_error("; ".join(errors))
    return found


def _enumerate_chrome_tabs_via_uia() -> list[tuple[int, str, Any]]:
    """Collect `(hwnd, tab_title, uia_node)` across all visible Chrome windows."""
    if sys.platform != "win32":
        return []
    wins = list_matching_windows("chrome")
    if not wins:
        hwnd = focus_window_reliable("chrome")
        if hwnd:
            wins = [(hwnd, "", "chrome.exe")]
    if not wins:
        return []

    found: list[tuple[int, str, Any]] = []
    seen_keys: set[tuple[int, str]] = set()
    skip_types = {
        "DocumentControl",
        "ToolBarControl",
        "ScrollBarControl",
        "StatusBarControl",
        "MenuBarControl",
    }
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            for hwnd, _wtitle, _proc in wins[:4]:
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    continue
                queue_nodes: list[tuple[Any, int]] = [(root, 0)]
                visited = 0
                while queue_nodes and visited < 600:
                    node, depth = queue_nodes.pop(0)
                    visited += 1
                    ctype = str(getattr(node, "ControlTypeName", "") or "")
                    cname = str(getattr(node, "Name", "") or "").strip()
                    if ctype == "TabItemControl" and cname:
                        key = (hwnd, cname)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            found.append((hwnd, cname, node))
                    elif depth < 14 and ctype not in skip_types:
                        with contextlib.suppress(Exception):
                            for child in node.GetChildren():
                                queue_nodes.append((child, depth + 1))
    except Exception:
        return found
    return found


def _switch_chrome_tab_via_uia(
    query: str,
    click_fn: Callable[[int, int, str, int], bool],
) -> str | None:
    """Switch to a matching Chrome tab across open Chrome windows via Windows UIA."""
    if sys.platform != "win32":
        return None
    raw_q = query.strip().lower()
    if raw_q in {"", "next", "prev", "previous", "other"} or raw_q.isdigit():
        return None
    needles = _CHROME_TAB_ALIASES.get(raw_q, (raw_q,))
    tabs = _enumerate_chrome_tabs_via_uia()
    if not tabs:
        return None

    matches: list[tuple[int, str, Any]] = [
        (hwnd, tab_name, tab_node)
        for hwnd, tab_name, tab_node in tabs
        if any(n in tab_name.lower() for n in needles)
    ]
    if len(matches) >= 2:
        exact = [m for m in matches if m[1].lower() == raw_q]
        if len(exact) == 1:
            matches = exact
        else:
            choices = "; ".join(f"[{i + 1}] {m[1][:48]}" for i, m in enumerate(matches[:5]))
            return (
                f"Found {len(matches)} open Chrome tabs matching {query!r}: {choices}. "
                "Ask the user which tab they want before switching or opening a new page."
            )

    if len(matches) == 1:
        hwnd, tab_name, _tab_node = matches[0]
        with contextlib.suppress(Exception):
            _focus_hwnd(hwnd)
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if root is not None:
                    q_walk: list[tuple[Any, int]] = [(root, 0)]
                    seen = 0
                    while q_walk and seen < 600:
                        nd, dp = q_walk.pop(0)
                        seen += 1
                        ct = str(getattr(nd, "ControlTypeName", "") or "")
                        cn = str(getattr(nd, "Name", "") or "").strip()
                        if ct == "TabItemControl" and cn == tab_name:
                            sel = nd.GetSelectionItemPattern()
                            if sel is not None:
                                sel.Select()
                                return f"Switched Chrome tab to '{tab_name}'."
                            rc = nd.BoundingRectangle
                            if rc and rc.width() > 4 and rc.height() > 4:
                                cx = int((rc.left + rc.right) // 2)
                                cy = int((rc.top + rc.bottom) // 2)
                                if click_fn(cx, cy, "left", 1):
                                    return f"Switched Chrome tab to '{tab_name}'."
                        elif dp < 14 and ct not in {
                            "DocumentControl",
                            "ToolBarControl",
                            "ScrollBarControl",
                            "StatusBarControl",
                            "MenuBarControl",
                        }:
                            with contextlib.suppress(Exception):
                                for ch in nd.GetChildren():
                                    q_walk.append((ch, dp + 1))
        except Exception:
            pass

    titles = ", ".join(t[1][:40] for t in tabs[:8])
    return f"No open Chrome tab matched {query!r}. Open tabs: {titles}."


def _read_chrome_address_bar(hwnd: int) -> str:
    """Return the current Chrome address bar value via UIA, or empty string."""
    if sys.platform != "win32" or not hwnd:
        return ""
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return ""
            queue: list[tuple[Any, int]] = [(root, 0)]
            seen = 0
            while queue and seen < 400:
                nd, dp = queue.pop(0)
                seen += 1
                ct = str(getattr(nd, "ControlTypeName", "") or "")
                cn = str(getattr(nd, "Name", "") or "").lower()
                if ct == "EditControl" and ("address" in cn or "search" in cn or "url" in cn):
                    vp = nd.GetValuePattern()
                    return str(getattr(vp, "Value", "") or "") if vp is not None else ""
                if dp < 12 and ct not in {
                    "DocumentControl",
                    "ScrollBarControl",
                    "StatusBarControl",
                }:
                    with contextlib.suppress(Exception):
                        for ch in nd.GetChildren():
                            queue.append((ch, dp + 1))
    except Exception:
        return ""
    return ""


def _chrome_has_search_url(hwnd: int, query: str) -> bool:
    """Return True if Chrome's foreground address bar actually holds search results."""
    val = _read_chrome_address_bar(hwnd).lower()
    if not val:
        return False
    if "search_query=" in val or "/results" in val:
        return True
    tokens = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 3]
    return bool(tokens and all(tok in val for tok in tokens[:2]))


def fifi_tool_definitions() -> list[ToolDefinition]:
    """Return the lean universal Fifi toolset (vision-grounded desktop + browser control)."""
    return [
        ToolDefinition(
            name="inspect_screen",
            description=(
                "Capture a fresh screenshot of what is currently visible on screen, active "
                "window title, open background windows, and optionally inspect UI element "
                "coordinates matching `query` via CUA."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Optional UI element label to search in the active window (e.g. "
                            "'Subject', 'To', 'Send', 'Search')"
                        ),
                    }
                },
            },
        ),
        ToolDefinition(
            name="click_screen",
            description=(
                "Click visibly rendered content on screen at normalized [0..1000] coordinates "
                "(x=0 left..1000 right, y=0 top..1000 bottom). Set `coordinate_only=true` when "
                "clicking non-UIA surfaces like a Paint drawing canvas."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Horizontal coordinate 0..1000"},
                    "y": {"type": "integer", "description": "Vertical coordinate 0..1000"},
                    "button": {"type": "string", "description": "left or right"},
                    "clicks": {
                        "type": "integer",
                        "description": "1 for single click, 2 for double",
                    },
                    "label": {"type": "string", "description": "Visible label/title being clicked"},
                    "app_name": {
                        "type": "string",
                        "description": (
                            "Optional window/app to keep foreground before clicking (e.g. 'paint')"
                        ),
                    },
                    "coordinate_only": {
                        "type": "boolean",
                        "description": (
                            "Bypass UIA label matching and click exact (x, y) pixels directly"
                        ),
                    },
                },
                "required": ["x", "y", "label"],
            },
        ),
        ToolDefinition(
            name="drag_screen",
            description=(
                "Click and drag from [start_x, start_y] to [end_x, end_y] (0..1000) OR draw up to "
                f"{_MAX_DRAG_SEGMENTS} Paint strokes in ONE call using "
                "`path='x1,y1->x2,y2; x3,y3->x4,y4'`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "start_x": {"type": "integer", "description": "Start x 0..1000"},
                    "start_y": {"type": "integer", "description": "Start y 0..1000"},
                    "end_x": {"type": "integer", "description": "End x 0..1000"},
                    "end_y": {"type": "integer", "description": "End y 0..1000"},
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional multi-stroke Paint path like '300,300->400,400; ...'"
                        ),
                    },
                    "label": {"type": "string", "description": "What is being drawn or dragged"},
                    "app_name": {
                        "type": "string",
                        "description": (
                            "Optional window/app to keep foreground before dragging (e.g. 'paint')"
                        ),
                    },
                },
                "required": ["start_x", "start_y", "end_x", "end_y", "label"],
            },
        ),
        ToolDefinition(
            name="scroll_screen",
            description=(
                "Scroll the active window or browser up, down, left, right, top, or bottom."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "up, down, left, right, top, or bottom",
                    },
                    "amount": {
                        "type": "integer",
                        "description": "Scroll wheel notches (default 5)",
                    },
                    "x": {"type": "integer", "description": "Optional cursor x 0..1000"},
                    "y": {"type": "integer", "description": "Optional cursor y 0..1000"},
                    "app_name": {
                        "type": "string",
                        "description": "Optional window/app to keep foreground before scrolling",
                    },
                },
                "required": ["direction"],
            },
        ),
        ToolDefinition(
            name="type_text",
            description=(
                "Type into a visible text field, search bar, compose box, or editor. "
                "When passing (x, y), ALWAYS include `label` ('To', 'Subject', 'Message body') "
                "so shifted layouts ground accurately. Use `clear_first=True` (with empty "
                "`text=''` if just erasing) to fix a wrong entry. NEVER use on taskbar "
                "to open apps (use window_control) or for Chrome URLs (use browser_action)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Exact text to type (or '' with clear_first=True to erase)",
                    },
                    "label": {
                        "type": "string",
                        "description": (
                            "Visible field name/placeholder (e.g. 'Subject', 'To', 'Search')"
                        ),
                    },
                    "press_enter": {"type": "boolean", "description": "Press Enter after typing"},
                    "x": {"type": "integer", "description": "Optional input box x 0..1000"},
                    "y": {"type": "integer", "description": "Optional input box y 0..1000"},
                    "clear_first": {
                        "type": "boolean",
                        "description": (
                            "Select-all & clear before typing (replace misplaced text)"
                        ),
                    },
                    "app_name": {
                        "type": "string",
                        "description": "Optional window/app to keep foreground before typing",
                    },
                },
                "required": ["text"],
            },
        ),
        ToolDefinition(
            name="press_hotkey",
            description=(
                "Send a keyboard shortcut (`ctrl+z`, `ctrl+a`, `alt+tab`, `esc`) or a "
                "semicolon-separated key sequence (`up; left; down; right`) up to 12 keys."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "keys": {
                        "type": "string",
                        "description": "Plus-separated shortcut or ';'-separated sequence",
                    },
                    "app_name": {
                        "type": "string",
                        "description": "Optional window/app to keep foreground before sending keys",
                    },
                },
                "required": ["keys"],
            },
        ),
        ToolDefinition(
            name="media_control",
            description=(
                "Control audio/video playback globally: pause, play, play_pause, next, previous, "
                "mute, volume_up, or volume_down."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "pause, play, play_pause, next, previous, mute, volume_up, volume_down"
                        ),
                    }
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name="browser_action",
            description=(
                "PREFERRED way to control Chrome: list_tabs (check open tabs first!), "
                "switch_tab (finds tab by name like 'Gmail' or 'Inbox'), open_url (top-level "
                "sites like youtube.com or gmail.com — NEVER guess deep /watch?v= video URLs; "
                "use click_screen on visible videos!), search_youtube, search_web, back, "
                "forward, refresh, new_tab, close_tab."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "list_tabs, switch_tab, open_url, search_youtube, search_web, "
                            "back, forward, refresh, new_tab, or close_tab"
                        ),
                    },
                    "value": {
                        "type": "string",
                        "description": "URL, search query, or tab index/title for switch_tab",
                    },
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name="window_control",
            description=(
                "PREFERRED way to open, switch to, close, maximize, minimize, restore, fullscreen, "
                "or snap ANY Windows app (chrome, mspaint/paint, task manager, calculator, "
                "notepad, antigravity, explorer) or list_open."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "open, switch, close, maximize, minimize, restore, fullscreen, "
                            "snap_left, snap_right, or list_open"
                        ),
                    },
                    "app_name": {
                        "type": "string",
                        "description": (
                            "App/window title (e.g. chrome, notepad) or empty for active"
                        ),
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "True on close only if user confirms discarding unsaved work"
                        ),
                    },
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name="calculator_math",
            description=(
                "Execute exact arithmetic or scientific steps directly on Windows Calculator."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Key sequence such as '5*5=', '+11=', or 'sqrt'",
                    }
                },
                "required": ["expression"],
            },
        ),
        ToolDefinition(
            name="web_research",
            description=(
                "Silently search web docs/shortcuts in background without moving Chrome."
            ),
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search query"}},
                "required": ["query"],
            },
        ),
        ToolDefinition(
            name="memory_or_notes",
            description=(
                "Persist preferences/rules, save learned workflow skills, log user feedback, "
                "or manage Notepad notes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "remember, rule, forget, skill_save, feedback, "
                            "note_start, note_add, note_stop"
                        ),
                    },
                    "key": {
                        "type": "string",
                        "description": "Preference key, skill slug, or topic",
                    },
                    "value": {
                        "type": "string",
                        "description": "Rule, skill guidance, feedback, or note",
                    },
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name="fill_from_vault",
            description=(
                "Fill the focused form field with a value from the user's local PII vault by "
                "key (never reveals the value). Use only when the user asked you to fill that "
                "field."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "vault_key": {
                        "type": "string",
                        "description": "Stored key such as 'support_email' or 'phone'",
                    },
                    "label": {
                        "type": "string",
                        "description": "Editable field label ('To', 'Subject', 'Message body')",
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": "Press Enter after filling",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": (
                            "True only when the user explicitly confirmed using this "
                            "sensitive value"
                        ),
                    },
                },
                "required": ["vault_key"],
            },
        ),
        ToolDefinition(
            name="start_task",
            description=(
                "Start a multi-step desktop task in the background when the user asks for "
                "something that needs several GUI steps (e.g. 'draw and save a dog in Paint'). "
                "Returns immediately; poll task_status for progress."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "The complete natural-language task goal",
                    }
                },
                "required": ["goal"],
            },
        ),
        ToolDefinition(
            name="task_status",
            description=(
                "Report the current background task's state, progress, summary, and any "
                "question it is waiting on."
            ),
            parameters={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="resume_task",
            description=(
                "Answer the question a paused background task asked (for example "
                "'save', 'discard', or 'cancel')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "description": "The user's answer to the task's question",
                    }
                },
                "required": ["answer"],
            },
        ),
        ToolDefinition(
            name="cancel_task",
            description="Cancel the running background task.",
            parameters={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="nudge_task",
            description=(
                "Silently send a factual real-time screen observation or correction to the "
                "active background planner task (e.g., wrong window/tab active, popup blocking "
                "progress, or missed click) without narrating aloud."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "feedback": {
                        "type": "string",
                        "description": "Concise factual observation of what needs adjustment.",
                    }
                },
                "required": ["feedback"],
            },
        ),
    ]


def _uia_control_is_active(hwnd: int, label: str) -> bool | None:
    """Return True if a Windows UIA toggle/radio control matching `label` is selected."""
    if sys.platform != "win32" or not hwnd or not label.strip():
        return None
    needle = " ".join(label.strip().lower().split())
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return None
            queue: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            while queue and visited < 500:
                node, depth = queue.pop(0)
                visited += 1
                name = " ".join(str(getattr(node, "Name", "") or "").lower().split())
                if name == needle:
                    with contextlib.suppress(Exception):
                        tog = node.GetTogglePattern()
                        if tog is not None:
                            return bool(int(tog.ToggleState) == 1)
                    with contextlib.suppress(Exception):
                        sel = node.GetSelectionItemPattern()
                        if sel is not None:
                            return bool(sel.IsSelected)
                if depth < 10:
                    with contextlib.suppress(Exception):
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
    except Exception:
        return None
    return None


def _norm_center(
    bounds: tuple[int, int, int, int], cap: ViewportCapture | None
) -> tuple[float, float] | None:
    if bounds == (0, 0, 0, 0) or cap is None or cap.width <= 1 or cap.height <= 1:
        return None
    cx = (bounds[0] + bounds[2]) // 2
    cy = (bounds[1] + bounds[3]) // 2
    nx = max(0.0, min(1000.0, ((cx - cap.origin_x) / max(1, cap.width - 1)) * 1000.0))
    ny = max(0.0, min(1000.0, ((cy - cap.origin_y) / max(1, cap.height - 1)) * 1000.0))
    return nx, ny


class FifiHarness:
    """Executes clean vision-grounded Windows desktop, browser, media, and memory tools."""

    def __init__(
        self,
        *,
        mcp_bridge: MCPToolBridge | None = None,
        safety: SafetyConfig | None = None,
        memory: UserMemoryStore | None = None,
        notes: NoteManager | None = None,
        skills: SkillKnowledgeStore | None = None,
        improvements: ImprovementStore | None = None,
        audio_meter: WindowsAudioMeter | None = None,
        search_engine: str = "duckduckgo",
        capture_fn: Callable[[], ViewportCapture | None] | None = None,
        fg_fn: Callable[[], tuple[int, str, str, tuple[int, int, int, int]]] = (
            get_foreground_window_info
        ),
        windows_fn: Callable[[set[int] | None, int], list[str]] = list_visible_windows_labeled,
        click_fn: Callable[[int, int, str, int], bool] | None = None,
        drag_fn: Callable[[int, int, int, int], bool] | None = None,
        scroll_fn: Callable[[int, int, str, int], bool] | None = None,
        live_api_key: str = "",
        vision_model: str = "gemini-3.6-flash",
        vision_refine_fn: Callable[
            [bytes, str, tuple[int, int]], tuple[int, int] | None
        ]
        | None = None,
        tab_switch_fn: Callable[[str], str | None] | None = None,
        uia_target_fn: Callable[
            [int, str, tuple[int, int, int, int]], tuple[int, int] | None
        ]
        | None = None,
        focus_label_fn: Callable[[], str] | None = None,
        cua_bridge: CuaDriverBridge | None = None,
        episodic: EpisodicMemoryStore | None = None,
        vault: PiiVault | None = None,
        world_state: WorldStateTracker | None = None,
        task_manager: TaskManager | None = None,
        guardrail: GuardrailPolicy | None = None,
        recorder: SessionRecorder | None = None,
        cursor_pos_fn: Callable[[], tuple[int, int] | None] | None = None,
        esc_pressed_fn: Callable[[], bool] | None = None,
        on_target_highlight: Callable[[int, int, int, int, str], None] | None = None,
    ) -> None:
        self._mcp = mcp_bridge
        self._safety = safety or SafetyConfig()
        self._memory = memory
        self._notes = notes
        self._skills = skills
        self._improvements = improvements
        self._episodic = episodic
        self._vault = vault
        self._world = world_state or WorldStateTracker()
        self._task_manager = task_manager
        self._guardrail = guardrail or build_guardrail_policy()
        self._recorder = recorder
        self._action_ledger = ActionLedger()
        self._audio_meter = audio_meter or WindowsAudioMeter()
        self._search_engine = search_engine
        raw_capture = capture_fn or (
            lambda: capture_viewport_screenshot(max_width=960, quality=68)
        )
        self._last_capture: ViewportCapture | None = None

        def _tracked_capture() -> ViewportCapture | None:
            capture = raw_capture()
            if capture is not None:
                self._last_capture = capture
            return capture

        self._capture_fn = _tracked_capture
        self._fg_fn = fg_fn
        self._windows_fn = windows_fn
        self._click_fn = click_fn or (
            lambda px, py, btn, cnt: _perform_win32_mouse_click(px, py, button=btn, clicks=cnt)
        )
        self._drag_fn = drag_fn or _perform_win32_mouse_drag
        self._scroll_fn = scroll_fn or (
            lambda px, py, dr, amt: _perform_win32_scroll(px, py, direction=dr, amount=amt)
        )
        default_cursor_fn = get_cursor_pos if click_fn is None else None
        self._cursor_pos_fn: Callable[[], tuple[int, int] | None] | None = (
            cursor_pos_fn if cursor_pos_fn is not None else default_cursor_fn
        )
        default_esc_fn = get_escape_pressed if click_fn is None else None
        self._esc_pressed_fn: Callable[[], bool] | None = (
            esc_pressed_fn if esc_pressed_fn is not None else default_esc_fn
        )
        self._target_highlight_cb = on_target_highlight
        self._last_auto_cursor: tuple[int, int] | None = None
        self._auto_cursor_at: float = 0.0
        self._last_auto_esc_at: float = 0.0
        self._user_esc_timestamps: deque[float] = deque(maxlen=4)
        self._http_client: httpx.Client | None = (
            httpx.Client(timeout=6.5)
            if live_api_key and vision_refine_fn is None
            else None
        )
        self._vision_refine_diagnostic_fn: (
            Callable[
                [bytes, str, tuple[int, int], Callable[[str], None]],
                tuple[int, int] | None,
            ]
            | None
        ) = None
        if vision_refine_fn is not None:
            self._vision_refine_fn: Callable[
                [bytes, str, tuple[int, int]], tuple[int, int] | None
            ] | None = vision_refine_fn
        elif live_api_key and self._http_client is not None:
            http_ref = self._http_client

            def refine_with_diagnostics(
                jpg: bytes,
                lbl: str,
                hint: tuple[int, int],
                on_error: Callable[[str], None],
            ) -> tuple[int, int] | None:
                return refine_click_target_via_flash(
                    jpg,
                    lbl,
                    hint,
                    api_key=live_api_key,
                    model_id=vision_model,
                    client=http_ref,
                    on_error=on_error,
                )

            self._vision_refine_diagnostic_fn = refine_with_diagnostics
            self._vision_refine_fn = lambda jpg, lbl, hint: refine_with_diagnostics(
                jpg, lbl, hint, lambda _error: None
            )
        else:
            self._vision_refine_fn = None
        self._tab_switch_fn = tab_switch_fn or (
            lambda q: _switch_chrome_tab_via_uia(q, self._click_fn)
        )
        self._uia_target_fn = uia_target_fn or _find_uia_target_norm_xy
        self._focus_label_fn = focus_label_fn or _get_focused_uia_label
        self._cua = cua_bridge
        self._own_hwnds: set[int] = set()
        self._turn_seq = 0
        self._last_user_prompt = ""
        self._turn_scroll_counts: dict[str, int] = {}
        self._turn_family_counts: dict[str, int] = {}
        self._turn_family_state: dict[str, str] = {}
        self._pending_force_close: dict[str, float] = {}
        self._invoke_failures: dict[str, int] = {}
        self._elements_at = 0.0
        self._last_live_jpeg: bytes | None = None
        self._last_skill_context_key = ""
        self._visual_epoch = 0
        self._last_guarded_action_key = ""

    def attach_task_manager(self, task_manager: TaskManager | None) -> None:
        """Attach the background task runner once the harness and planner both exist."""
        self._task_manager = task_manager

    def set_target_highlight_callback(
        self, cb: Callable[[int, int, int, int, str], None] | None
    ) -> None:
        """Register HUD callback notified with `(sx, sy, ex, ey, label)` on mouse actions."""
        self._target_highlight_cb = cb

    def _emit_target_highlight(
        self, sx: int, sy: int, ex: int, ey: int, label: str
    ) -> None:
        cb = self._target_highlight_cb
        if cb is None:
            return
        with contextlib.suppress(Exception):
            cb(int(sx), int(sy), int(ex), int(ey), label[:48])

    def _record_auto_cursor(self) -> None:
        if self._cursor_pos_fn is None:
            return
        with contextlib.suppress(Exception):
            pos = self._cursor_pos_fn()
            if pos is not None:
                self._last_auto_cursor = pos
                self._auto_cursor_at = time.monotonic()

    def reset_auto_cursor(self) -> None:
        """Clear tracked automated cursor & Esc interrupt state for a fresh turn/task."""
        self._last_auto_cursor = None
        self._auto_cursor_at = 0.0
        self._user_esc_timestamps.clear()
        if self._esc_pressed_fn is not None:
            with contextlib.suppress(Exception):
                self._esc_pressed_fn()  # flush prior edge bit

    def check_user_mouse_takeover(self, threshold_px: int = 140) -> tuple[int, int] | None:
        """Return `(x, y)` if the user manually moved the mouse since Fifi's last input."""
        if (
            self._cursor_pos_fn is None
            or self._last_auto_cursor is None
            or (time.monotonic() - self._auto_cursor_at) < 0.20
        ):
            return None
        with contextlib.suppress(Exception):
            cur = self._cursor_pos_fn()
            if cur is None:
                return None
            ax, ay = self._last_auto_cursor
            if math.hypot(cur[0] - ax, cur[1] - ay) >= float(threshold_px):
                return cur
        return None

    def check_user_escape_abort(self, window_sec: float = 1.5) -> bool:
        """Return True on double-tap Escape while Fifi was not sending Escape itself."""
        if self._esc_pressed_fn is None:
            return False
        now = time.monotonic()
        if (now - self._last_auto_esc_at) <= 1.0:
            return False
        with contextlib.suppress(Exception):
            if not self._esc_pressed_fn():
                return False
        self._user_esc_timestamps.append(now)
        while self._user_esc_timestamps and (now - self._user_esc_timestamps[0]) > window_sec:
            self._user_esc_timestamps.popleft()
        return len(self._user_esc_timestamps) >= 2

    def check_user_interrupt(self) -> str | None:
        """Detect physical mouse takeover or double-tap Esc abort during task execution."""
        if self.check_user_escape_abort():
            self.reset_auto_cursor()
            return "Paused because you double-tapped Esc — handing control back to you."
        moved = self.check_user_mouse_takeover()
        if moved is not None:
            self.reset_auto_cursor()
            return f"Paused because you moved the mouse to {moved} — handing control back to you."
        return None

    def register_own_hwnd(self, hwnd: int) -> None:
        if hwnd:
            self._own_hwnds.add(hwnd)

    def record_live_vision_frame(self, jpeg_bytes: bytes | None) -> None:
        """Remember the latest desktop JPEG frame pushed to Gemini Live."""
        if jpeg_bytes:
            self._last_live_jpeg = jpeg_bytes

    def set_turn_context(self, turn_seq: int, prompt: str = "") -> None:
        """Reset per-turn anti-loop counters when the user finishes a new spoken turn."""
        if turn_seq != self._turn_seq:
            self._turn_seq = turn_seq
            self._turn_scroll_counts.clear()
            self._turn_family_counts.clear()
            self._turn_family_state.clear()
            self._action_ledger.reset()
            self._visual_epoch = 0
            self._last_guarded_action_key = ""
        self._last_auto_cursor = None
        if prompt.strip():
            self._last_user_prompt = prompt.strip()

    def capture_screen(self) -> ViewportCapture | None:
        return self._capture_fn()

    def world_summary(self) -> str:
        """Compact world-state text for task-loop evidence."""
        return self._world.compact_summary()

    def foreground_process_name(self) -> str:
        """Return the process owning the current foreground window."""
        return self._fg_fn()[2]

    def foreground_window_title(self) -> str:
        """Return the title of the current foreground window."""
        return self._fg_fn()[1]

    def gmail_chat_active_state(self) -> bool | None:
        """Return whether Gmail's main web viewport exposes its Chat content."""
        if self._cua is None:
            return None
        hwnd, _title, process, rect = self._fg_fn()
        if not hwnd or process.lower() not in _BROWSER_PROCESS_HINTS:
            return None
        state = self._cua.has_main_web_document(hwnd, "Chat content", rect)
        self._record_grounding_debug(
            uuid.uuid4().hex[:12],
            "gmail_chat_postcondition",
            result="active" if state is True else "inactive" if state is False else "unknown",
        )
        return state

    def _paint_canvas_bounds_hint(self, cap: ViewportCapture | None = None) -> str:
        """Return normalized Paint canvas bounds derived from UIA when Paint is foreground."""
        snap = self._world.snapshot()
        if snap.foreground is None or snap.foreground.app != "mspaint":
            return ""
        canvas_el = next(
            (el for el in snap.elements if el.role == "canvas" and el.bounds != (0, 0, 0, 0)),
            None,
        )
        if canvas_el is None:
            return ""
        view = cap or self._last_capture or self._capture_fn()
        if view is None or view.width <= 1 or view.height <= 1:
            return ""
        left, top, right, bottom = canvas_el.bounds
        nx1 = max(0, min(1000, round(((left - view.origin_x) / (view.width - 1)) * 1000)))
        ny1 = max(0, min(1000, round(((top - view.origin_y) / (view.height - 1)) * 1000)))
        nx2 = max(0, min(1000, round(((right - view.origin_x) / (view.width - 1)) * 1000)))
        ny2 = max(0, min(1000, round(((bottom - view.origin_y) / (view.height - 1)) * 1000)))
        if nx2 <= nx1 or ny2 <= ny1:
            return ""
        return (
            f"PAINT CANVAS BOUNDS (norm [0..1000]): x={nx1}..{nx2}, y={ny1}..{ny2} "
            "(keep every Paint stroke and fill strictly inside this white canvas)"
        )

    def planner_screen_context(self, *, max_chars: int = 1800) -> str:
        """Refresh accessible foreground controls for the vision planner."""
        self._refresh_world_state()
        self._ensure_world_elements(force=True)
        view = self._last_capture or self._capture_fn()
        vb = (
            (view.origin_x, view.origin_y, view.width, view.height)
            if view is not None and view.width > 1 and view.height > 1
            else None
        )
        canvas_hint = self._paint_canvas_bounds_hint(view)
        if canvas_hint:
            budget = max(400, max_chars - len(canvas_hint) - 1)
            body = self._world.planner_context(max_chars=budget, viewport_bounds=vb)
            return f"{canvas_hint}\n{body}"
        return self._world.planner_context(max_chars=max_chars, viewport_bounds=vb)

    def _refresh_world_state(self) -> tuple[int, str, str, tuple[int, int, int, int]]:
        """Cheaply reconcile foreground + open windows into the state graph."""
        hwnd, title, proc, rect = self._fg_fn()
        with contextlib.suppress(Exception):
            self._world.update_foreground(hwnd, title, proc, rect)
            self._world.update_open_windows(self._windows_fn(self._own_hwnds, 8))
            self._world.update_focus(self._focus_label_fn())
        if self._world.consume_dirty():
            # A WinEvent hook saw a UI change between polls: drop stale element
            # caches so the next grounding pass reads the live tree.
            if hwnd:
                self._world.invalidate_window(hwnd)
            self._elements_at = 0.0
        return hwnd, title, proc, rect

    def _ensure_world_elements(
        self, *, force: bool = False, trace_id: str | None = None
    ) -> None:
        """Refresh the indexed UIA element graph for the foreground window (throttled)."""
        now = time.monotonic()
        if not force and (now - self._elements_at) < 1.5:
            if trace_id:
                self._record_grounding_debug(
                    trace_id,
                    "world_elements_refresh",
                    result="cached",
                    age_ms=round((now - self._elements_at) * 1000),
                    element_count=self._world.element_count(),
                )
            return
        hwnd, _title, _proc, _rect = self._fg_fn()
        if not hwnd:
            if trace_id:
                self._record_grounding_debug(
                    trace_id,
                    "world_elements_refresh",
                    result="no_foreground_window",
                )
            return
        def record_uia_error(error: str) -> None:
            if trace_id:
                self._record_grounding_debug(
                    trace_id,
                    "uia_tree_scan",
                    result="partial_error",
                    error=error,
                )

        elements = _collect_uia_elements(hwnd, on_error=record_uia_error)
        uia_count = len(elements)
        browser_count = 0
        if self._mcp is not None and self._mcp.playwright_active:
            # Browser DOM refs come first in the graph: they are the most
            # reliable identity for web controls that UIA renders anonymously.
            try:
                _url, _page_title, items, _ts = self._mcp.cached_playwright_items()
                browser_elements = [
                    ElementNode(
                        window_hwnd=hwnd,
                        role=item.role,
                        name=item.title,
                        source="browser",
                    )
                    for item in items[:80]
                    if item.title.strip()
                ]
                browser_count = len(browser_elements)
                elements.extend(browser_elements)
            except Exception as exc:
                if trace_id:
                    self._record_grounding_debug(
                        trace_id,
                        "world_elements_refresh",
                        result="browser_elements_exception",
                        error_type=type(exc).__name__,
                        error=str(exc)[:240],
                    )
        if elements or self._world.element_count(hwnd):
            self._world.update_elements(hwnd, elements)
        self._elements_at = now
        if trace_id:
            self._record_grounding_debug(
                trace_id,
                "world_elements_refresh",
                result="refreshed",
                uia_element_count=uia_count,
                browser_element_count=browser_count,
                element_count=len(elements),
                cache_updated=bool(elements),
            )

    def _click_browser_ref(
        self,
        label: str,
        *,
        trace_id: str | None = None,
        pre_capture: ViewportCapture | None = None,
    ) -> HarnessToolOutcome | None:
        """Click a Chrome element by its Playwright ARIA ref before falling back to pixels."""
        trace_id = trace_id or uuid.uuid4().hex[:12]
        mcp = self._mcp
        if mcp is None:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_lookup",
                target=label,
                result="skipped",
                reason="mcp_unavailable",
            )
            return None
        if not mcp.playwright_active:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_lookup",
                target=label,
                result="skipped",
                reason="playwright_inactive",
            )
            return None
        foreground_process = self._fg_fn()[2].lower()
        if foreground_process not in _BROWSER_PROCESS_HINTS:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_lookup",
                target=label,
                result="skipped",
                reason="foreground_not_browser",
                foreground_process=foreground_process,
            )
            return None
        try:
            _url, _title, items, _ts = mcp.cached_playwright_items()
        except Exception as exc:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_lookup",
                target=label,
                result="exception",
                error_type=type(exc).__name__,
                error=str(exc)[:240],
            )
            raise
        item = match_playwright_page_item(items, query=label)
        if item is None:
            query_tokens = [token.lower() for token in label.split() if len(token) >= 2]
            candidates = [
                {"role": candidate.role, "title": candidate.title[:100]}
                for candidate in items
                if query_tokens
                and any(token in candidate.title.lower() for token in query_tokens)
            ][:8]
            self._record_grounding_debug(
                trace_id,
                "browser_dom_lookup",
                target=label,
                result="no_match",
                candidate_count=len(items),
                related_candidates=candidates,
            )
            return None
        self._record_grounding_debug(
            trace_id,
            "browser_dom_lookup",
            target=label,
            result="matched",
            candidate_count=len(items),
            matched={"role": item.role, "title": item.title[:100], "ref": item.ref},
        )
        try:
            raw = mcp.call_tool("browser_click", {"target": item.ref, "element": item.title})
        except Exception as exc:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_click",
                target=label,
                result="exception",
                error_type=type(exc).__name__,
                error=str(exc)[:240],
            )
            raise
        low = raw.lower()
        if low.startswith("mcp tool error") or "unknown tool" in low or "failed" in low[:80]:
            self._record_grounding_debug(
                trace_id,
                "browser_dom_click",
                target=label,
                result="failed",
                matched={"role": item.role, "title": item.title[:100], "ref": item.ref},
                response=raw[:240],
            )
            return None
        time.sleep(0.3)
        post = self._capture_fn()
        summary = self.describe_viewport_and_apps()
        diff = (
            jpegs_mean_diff(pre_capture.jpeg_bytes, post.jpeg_bytes)
            if pre_capture is not None and post is not None
            else None
        )
        self._record_grounding_debug(
            trace_id,
            "browser_dom_click",
            target=label,
            result="returned",
            matched={"role": item.role, "title": item.title[:100], "ref": item.ref},
            response=raw[:240],
            pixel_diff=round(diff, 4) if diff is not None else None,
        )
        return HarnessToolOutcome(
            text=f"Clicked {item.title[:60]!r} via browser DOM ref {item.ref}.\n{summary}",
            screenshot_jpeg=post.jpeg_bytes if post else None,
            viewport_summary=summary,
            screenshot_width=post.width if post else 0,
            screenshot_height=post.height if post else 0,
        )

    def describe_viewport_and_apps(self) -> str:
        """Strictly distinguish active viewport window vs open background windows."""
        _hwnd, fg_title, fg_proc, _rect = self._refresh_world_state()
        open_wins = self._windows_fn(self._own_hwnds, 8)
        fg_desc = fg_title or fg_proc or "Desktop"
        url_hint = ""
        if (
            self._mcp is not None
            and self._mcp.playwright_enabled
            and self._mcp.playwright_active
            and fg_proc.lower() in _BROWSER_PROCESS_HINTS
        ):
            pw_url, _pw_title, _items, _ts = self._mcp.cached_playwright_items()
            if pw_url:
                url_hint = f" | URL={pw_url[:90]}"
        bg_wins = [w for w in open_wins if w != fg_title]
        bg_text = ", ".join(bg_wins[:6]) if bg_wins else "None"
        return (
            f"VIEWPORT RIGHT NOW: {fg_desc} ({fg_proc or 'desktop'}){url_hint}\n"
            f"OPEN WINDOWS IN BACKGROUND: {bg_text}"
        )

    @staticmethod
    def detect_captcha(text: str) -> str | None:
        low = text.lower()
        if any(pat in low for pat in _CAPTCHA_GATES):
            return (
                "Chrome hit a human-verification / CAPTCHA check on that page, so I stopped "
                "automation there. Please complete the check yourself in Chrome and let me know."
            )
        return None

    def _safe_click_bounds(
        self,
        x_norm: int | float,
        y_norm: int | float,
        *,
        cached_cap: ViewportCapture | None = None,
    ) -> tuple[int, int, ViewportCapture | None]:
        cap = cached_cap if cached_cap is not None else self._capture_fn()
        bounds = (
            (cap.origin_x, cap.origin_y, cap.width, cap.height)
            if cap is not None
            else get_virtual_screen_bounds()
        )
        px, py = normalize_to_screen_px(x_norm, y_norm, bounds=bounds)
        # Never accidentally click Fifi's own non-captured overlay HUD rectangle.
        if sys.platform == "win32" and self._own_hwnds:
            user32 = ctypes.windll.user32
            for hwnd in list(self._own_hwnds):
                rc = ctypes.wintypes.RECT()
                if (
                    user32.IsWindowVisible(hwnd)
                    and user32.GetWindowRect(hwnd, ctypes.byref(rc))
                    and rc.left <= px <= rc.right
                    and rc.top <= py <= rc.bottom
                ):
                    py = int(rc.bottom + 8)
        return px, py, cap

    def close(self) -> None:
        """Close external CUA driver process and HTTP vision client cleanly."""
        if self._http_client is not None:
            with contextlib.suppress(Exception):
                self._http_client.close()
        if self._cua is not None:
            with contextlib.suppress(Exception):
                self._cua.close()

    def _maybe_skill_hint(self, hint_text: str = "") -> str:
        """Pre-hook style situational skill injection when active app/context shifts."""
        if self._skills is None:
            return ""
        _hwnd, fg_title, fg_proc, _ = self._fg_fn()
        ctx_key = f"{fg_proc.lower()}|{fg_title[:48]}"
        if ctx_key == self._last_skill_context_key:
            return ""
        ctx = self._skills.select_prompt_context(
            hint_text or fg_title or self._last_user_prompt,
            active_app=fg_proc,
            active_url=fg_title,
            open_windows=self._windows_fn(self._own_hwnds, 6),
            max_chars=750,
        )
        adapted = adapt_skills_context_for_fifi(ctx).strip()
        if not adapted:
            return ""
        self._last_skill_context_key = ctx_key
        return f"\n{adapted}"

    def _record_failure_note(self, tool_name: str, summary: str, detail: str) -> None:
        """Post-hook diagnostic logging into ImprovementStore when a UI action misses."""
        if self._improvements is None:
            return
        with contextlib.suppress(Exception):
            self._improvements.record(
                ImprovementEntry(
                    kind="failure",
                    prompt=self._last_user_prompt or tool_name,
                    reply=detail[:240],
                    outcomes=[f"{tool_name}: {detail[:180]}"],
                    screen_context=summary[:240],
                    diagnosis="Action left target unchanged or conflicted with focused control",
                    suggested_fix="Ground with CUA editable filter or refine situational skill",
                    target_layer="skill",
                )
            )

    def _record_grounding_debug(self, trace_id: str, stage: str, **details: Any) -> None:
        """Record redacted, per-attempt target-grounding details in debug sessions."""
        if self._recorder is None or not self._recorder.enabled:
            return
        self._recorder.record_event(
            "grounding_debug",
            trace_id=trace_id,
            stage=stage,
            **details,
        )

    def _ground_target_xy(
        self,
        fg_hwnd: int,
        pre: ViewportCapture | None,
        label: str,
        hint_xy: tuple[int, int],
        *,
        trace_id: str | None = None,
        flash_label: str | None = None,
        allow_flash: bool = True,
        editable_only: bool = False,
        actionable_only: bool = False,
    ) -> tuple[tuple[int, int] | None, str]:
        """Resolve normalized [0..1000] target via CUA-Driver, Windows UIA, then Flash."""
        trace_id = trace_id or uuid.uuid4().hex[:12]
        if not label.strip():
            return None, ""
        bounds = (
            (pre.origin_x, pre.origin_y, pre.width, pre.height)
            if pre is not None
            else get_virtual_screen_bounds()
        )
        is_browser = self._fg_fn()[2].lower() in _BROWSER_PROCESS_HINTS
        if self._cua is not None and fg_hwnd:
            try:
                cua_hit = self._cua.find_element(
                    fg_hwnd,
                    label,
                    bounds,
                    editable_only=editable_only,
                    actionable_only=actionable_only,
                    hint_xy=hint_xy,
                    is_browser=is_browser,
                )
            except Exception as exc:
                self._record_grounding_debug(
                    trace_id,
                    "coordinate_refinement",
                    method="cua",
                    target=label,
                    result="exception",
                    error_type=type(exc).__name__,
                    error=str(exc)[:240],
                )
                raise
            self._record_grounding_debug(
                trace_id,
                "coordinate_refinement",
                method="cua",
                target=label,
                result="matched" if cua_hit is not None else "no_match",
                coordinates=cua_hit[1] if cua_hit is not None else None,
            )
            if cua_hit is not None:
                return cua_hit[1], "CUA"
        def record_uia_target_error(error: str) -> None:
            self._record_grounding_debug(
                trace_id,
                "coordinate_refinement",
                method="uia",
                target=label,
                result="exception",
                error=error,
            )

        try:
            if self._uia_target_fn is _find_uia_target_norm_xy:
                uia_xy = _find_uia_target_norm_xy(
                    fg_hwnd,
                    label,
                    bounds,
                    editable_only=editable_only,
                    actionable_only=actionable_only,
                    hint_xy=hint_xy,
                    on_error=record_uia_target_error,
                    is_browser=is_browser,
                )
            else:
                uia_xy = self._uia_target_fn(fg_hwnd, label, bounds)
        except Exception as exc:
            record_uia_target_error(f"{type(exc).__name__}: {exc}"[:240])
            raise
        self._record_grounding_debug(
            trace_id,
            "coordinate_refinement",
            method="uia",
            target=label,
            result="matched" if uia_xy is not None else "no_match",
            coordinates=uia_xy,
        )
        if uia_xy is not None:
            return uia_xy, "UIA"
        if allow_flash and self._vision_refine_fn is not None and pre is not None:
            def record_flash_error(error: str) -> None:
                self._record_grounding_debug(
                    trace_id,
                    "coordinate_refinement",
                    method="flash",
                    target=flash_label or label,
                    result="exception",
                    error=error,
                )

            try:
                if self._vision_refine_diagnostic_fn is not None:
                    flash_xy = self._vision_refine_diagnostic_fn(
                        pre.jpeg_bytes,
                        flash_label or label,
                        hint_xy,
                        record_flash_error,
                    )
                else:
                    flash_xy = self._vision_refine_fn(
                        pre.jpeg_bytes,
                        flash_label or label,
                        hint_xy,
                    )
            except Exception as exc:
                record_flash_error(f"{type(exc).__name__}: {exc}"[:240])
                raise
            self._record_grounding_debug(
                trace_id,
                "coordinate_refinement",
                method="flash",
                target=flash_label or label,
                result="matched" if flash_xy is not None else "no_match",
                coordinates=flash_xy,
            )
            if flash_xy is not None:
                return flash_xy, "Flash"
        elif allow_flash:
            self._record_grounding_debug(
                trace_id,
                "coordinate_refinement",
                method="flash",
                target=flash_label or label,
                result="unavailable",
            )
        return None, ""

    _GUARDED_TOOLS: frozenset[str] = frozenset(
        {
            "click_screen",
            "drag_screen",
            "type_text",
            "press_hotkey",
            "window_control",
            "browser_action",
            "media_control",
            "fill_from_vault",
        }
    )

    def _apply_postcondition(
        self,
        name: str,
        params: dict[str, Any],
        outcome: HarnessToolOutcome,
        before_jpeg: bytes | None,
    ) -> HarnessToolOutcome:
        """Attach a machine-checkable contract verdict to a tool outcome."""
        self._refresh_world_state()
        snapshot = self._world.snapshot()
        browser_url = ""
        if self._mcp is not None and self._mcp.playwright_active:
            with contextlib.suppress(Exception):
                browser_url = self._mcp.cached_playwright_items()[0]
        changed: bool | None = None
        if before_jpeg is not None and outcome.screenshot_jpeg is not None:
            changed = jpegs_mean_diff(before_jpeg, outcome.screenshot_jpeg) >= 0.01
        probe = WorldProbe(
            foreground_title=snapshot.foreground.title if snapshot.foreground else "",
            foreground_process=snapshot.foreground.process if snapshot.foreground else "",
            open_windows=tuple(snapshot.open_windows),
            focused_label=snapshot.focused_label,
            browser_url=browser_url,
            screen_changed=changed,
        )
        verdict = check_postcondition(name, params, outcome.text, probe)
        if verdict.status == "failed":
            suffix = f"\n[VERIFY: postcondition failed - {verdict.detail}]"
        elif verdict.status == "passed":
            suffix = f"\n[VERIFIED: {verdict.detail}]"
        else:
            return outcome
        return replace(outcome, text=f"{outcome.text}{suffix}")

    def _apply_guardrail(self, outcome: HarnessToolOutcome) -> HarnessToolOutcome:
        """Sanitize untrusted tool output before it reaches the model."""
        decision = self._guardrail.check(outcome.text, direction="input")
        if decision.verdict == "allow":
            return outcome
        if decision.verdict == "block":
            return replace(
                outcome,
                text=(
                    f"[GUARDRAIL BLOCKED untrusted content: {decision.reason}]\n"
                    f"{decision.redacted[:600]}"
                ),
            )
        return replace(outcome, text=decision.redacted)

    def execute_tool(self, name: str, args: dict[str, Any] | None = None) -> HarnessToolOutcome:
        """Run one tool call, blocking repeats against an unchanged world state."""
        params = dict(args or {})
        self._refresh_world_state()
        action_key = f"{name}:{json.dumps(params, sort_keys=True, default=str)}"
        state_fp = f"{self._world.fingerprint()}:ve{self._visual_epoch}"
        is_repeated_call = action_key == self._last_guarded_action_key
        repeatable_click = name == "click_screen" and is_repeatable_click_label(
            str(params.get("label") or "")
        )
        skip_repeat_block = (
            (name == "press_hotkey" and _is_repeatable_hotkey(str(params.get("keys") or "")))
            or (name == "click_screen" and bool(params.get("coordinate_only", False)))
        )
        if name in self._GUARDED_TOOLS and not skip_repeat_block:
            prior = self._action_ledger.should_block(action_key, state_fp)
            if prior is not None:
                return HarnessToolOutcome(
                    text=(
                        f"[STOP: already ran {name} with these arguments and the screen "
                        "state has not changed. Do not repeat it; re-plan or ask the user.]"
                    )
                )
            family = self._action_family(name, params)
            if family:
                count = self._turn_family_counts.get(family, 0)
                if count >= 2 and self._turn_family_state.get(family) == state_fp:
                    return HarnessToolOutcome(
                        text=(
                            f"[STOP: {name} was already attempted {count} times with no "
                            "screen change. Do not repeat it; re-plan or ask the user.]"
                        )
                    )
                self._turn_family_counts[family] = count + 1
                self._turn_family_state[family] = state_fp
            self._action_ledger.record(action_key, state_fp, "dispatched")
        before_jpeg: bytes | None = (
            self._last_capture.jpeg_bytes
            if name in _PIXEL_CHECKED_TOOLS and self._last_capture is not None
            else None
        )
        if name in _PIXEL_CHECKED_TOOLS:
            switched, focus_error = self._ensure_foreground_target(params, name)
            if focus_error is not None:
                focus_error = self._apply_postcondition(name, params, focus_error, before_jpeg)
                focus_error = self._apply_guardrail(focus_error)
                self._remember_episode(name, params, focus_error)
                return focus_error
            if switched:
                switched_cap = self._capture_fn()
                if switched_cap is not None:
                    self._last_capture = switched_cap
                    before_jpeg = switched_cap.jpeg_bytes
        outcome = self._execute_tool_inner(name, params)
        outcome = self._apply_postcondition(name, params, outcome, before_jpeg)
        outcome = self._apply_guardrail(outcome)
        if name in self._GUARDED_TOOLS:
            if (
                (not is_repeated_call or repeatable_click)
                and (
                    bool(self._last_guarded_action_key)
                    or name in {"drag_screen", "type_text"}
                    or repeatable_click
                )
                and not _looks_like_failure(outcome.text)
                and before_jpeg is not None
                and outcome.screenshot_jpeg is not None
                and before_jpeg != outcome.screenshot_jpeg
            ):
                diff_now = jpegs_mean_diff(before_jpeg, outcome.screenshot_jpeg)
                if diff_now >= 0.01 and diff_now < 90.0:
                    # Only genuine pixel-bearing frame changes advance visual state epoch.
                    self._visual_epoch += 1
            self._last_guarded_action_key = action_key
        self._remember_episode(name, params, outcome)
        return outcome

    @staticmethod
    def _matches_app_target(target: str, fg_title: str, fg_proc: str) -> bool:
        """Return whether the current foreground title/process matches `target`."""
        cleaned = " ".join(target.strip().lower().split())
        if not cleaned:
            return True
        fg_low = f"{fg_title} {fg_proc}".lower()
        if cleaned in fg_low:
            return True
        aliases = _APP_ALIASES.get(cleaned, ())
        return any(alias.lower() in fg_low for alias in aliases)

    def _ensure_foreground_target(
        self, params: dict[str, Any], tool_name: str
    ) -> tuple[bool, HarnessToolOutcome | None]:
        """Keep the requested app in foreground before dispatching mouse/key input."""
        target = str(params.get("app_name") or "").strip()
        if not target:
            return False, None
        _hwnd, fg_title, fg_proc, _rect = self._fg_fn()
        if self._matches_app_target(target, fg_title, fg_proc):
            return False, None
        focus_window_reliable(target)
        time.sleep(0.15)
        self._refresh_world_state()
        _hwnd2, fg_title2, fg_proc2, _rect2 = self._fg_fn()
        if self._matches_app_target(target, fg_title2, fg_proc2):
            return True, None
        cap = self._capture_fn()
        summary = self.describe_viewport_and_apps()
        actual = fg_title2 or fg_proc2 or "unknown"
        return False, HarnessToolOutcome(
            text=(
                f"Could not focus {target!r} before {tool_name} "
                f"(foreground is {actual!r}).\n{summary}"
            ),
            screenshot_jpeg=cap.jpeg_bytes if cap else None,
            viewport_summary=summary,
            screenshot_width=cap.width if cap else 0,
            screenshot_height=cap.height if cap else 0,
        )

    @staticmethod
    def _action_family(name: str, params: dict[str, Any]) -> str:
        """Coarse intent key so near-duplicate retries are caught, not just exact ones."""
        if name == "window_control":
            action = params.get("action", "")
            app = str(params.get("app_name", "")).lower()
            return f"window_control:{action}:{app}"
        if name == "browser_action":
            return (
                f"browser_action:{params.get('action', '')}:"
                f"{str(params.get('value', '')).lower()[:40]}"
            )
        if name == "click_screen":
            if bool(params.get("coordinate_only", False)):
                return f"click_screen:{params.get('x')}:{params.get('y')}"
            label = str(params.get("label") or "").strip().lower()
            return f"click_screen:{label or (params.get('x'), params.get('y'))}"
        if name == "type_text":
            return (
                f"type_text:{str(params.get('label', '')).lower()}:"
                f"{str(params.get('text', ''))[:24]}"
            )
        if name in {"inspect_screen", "press_hotkey", "media_control"}:
            return (
                f"{name}:{params.get('keys') or params.get('action') or params.get('query') or ''}"
            )
        return ""

    def _remember_episode(
        self, name: str, params: dict[str, Any], outcome: HarnessToolOutcome
    ) -> None:
        if self._episodic is None:
            return
        with contextlib.suppress(Exception):
            self._episodic.remember(
                self._last_user_prompt or name,
                app=self._world.active_app(),
                actions=f"{name} {json.dumps(params, sort_keys=True, default=str)[:120]}",
                outcome=outcome.text[:200],
                success=not _looks_like_failure(outcome.text),
            )

    def _execute_tool_inner(
        self, name: str, args: dict[str, Any] | None = None
    ) -> HarnessToolOutcome:
        """Run one structured Fifi tool call and attach fresh verification state."""
        params = dict(args or {})
        if name == "inspect_screen":
            trace_id = uuid.uuid4().hex[:12]
            cap = self._capture_fn()
            fg_hwnd, fg_title, fg_proc, _ = self._fg_fn()
            summary = self.describe_viewport_and_apps()
            query = str(params.get("query") or "").strip()
            cua_tree = ""
            cua_attempted = self._cua is not None and bool(fg_hwnd)
            if self._cua is not None and fg_hwnd:
                try:
                    tree = self._cua.inspect_window_tree(
                        fg_hwnd, query=query, max_elements=30
                    )
                except Exception as exc:
                    self._record_grounding_debug(
                        trace_id,
                        "cua_inspection",
                        target=query,
                        result="exception",
                        error_type=type(exc).__name__,
                        error=str(exc)[:240],
                    )
                    raise
                if tree:
                    cua_tree = f"\nCUA UI TREE ({fg_title or fg_proc}):\n{tree}"
            skill_hint = self._maybe_skill_hint(f"{fg_title} {query}")
            self._ensure_world_elements(trace_id=trace_id)
            world_snapshot = self._world.snapshot()
            is_canvas_inspect = query.lower() in {
                "canvas",
                "paint canvas",
                "screen",
                "screenshot",
            }
            ranked_matches = (
                [
                    el
                    for _score, el in self._world.rank_elements(
                        query, require_bounds=True
                    )
                ]
                if query and not is_canvas_inspect
                else []
            )
            query_tokens = [token.lower() for token in query.split() if len(token) >= 2]
            if not ranked_matches and query_tokens and not is_canvas_inspect:
                ranked_matches = [
                    el
                    for el in world_snapshot.elements
                    if el.role != "canvas"
                    and any(token in el.search_text for token in query_tokens)
                    and el.bounds != (0, 0, 0, 0)
                ]
            query_match_items = ranked_matches[:8]
            world_candidates = [
                {
                    "role": element.role,
                    "name": element.name,
                    "source": element.source,
                    "bounds": element.bounds,
                }
                for element in query_match_items
            ]
            cua_matches = [
                line.strip()[:160]
                for line in cua_tree.splitlines()
                if query and query.casefold() in line.casefold()
            ][:8]
            resolved = self._world.resolve_element(query) if query else None
            query_matches_line = ""
            if query_match_items:
                formatted_matches: list[str] = []
                for el in query_match_items:
                    cx, cy = el.center
                    if cap and cap.width > 1 and cap.height > 1:
                        nx = max(
                            0,
                            min(1000, round(((cx - cap.origin_x) / (cap.width - 1)) * 1000)),
                        )
                        ny = max(
                            0,
                            min(1000, round(((cy - cap.origin_y) / (cap.height - 1)) * 1000)),
                        )
                        loc = f"@norm({nx}, {ny})"
                    else:
                        loc = f"@px({cx}, {cy})"
                    formatted_matches.append(
                        f"{el.role.replace('Control', '')} {el.name[:32]!r} {loc}"
                    )
                query_matches_line = "\nQUERY MATCHES: " + "; ".join(formatted_matches)
            elif query:
                if query.lower() in {"canvas", "paint canvas", "screen", "screenshot"}:
                    canvas_hint = self._paint_canvas_bounds_hint(cap)
                    query_matches_line = (
                        "\nQUERY MATCHES: Visual screenshot is attached directly — "
                        "inspect the image (no UIA lookup needed)."
                        + (f"\n{canvas_hint}" if canvas_hint else "")
                    )
                else:
                    query_matches_line = (
                        f"\nQUERY MATCHES: (no matching UIA controls for {query!r})"
                    )
            self._record_grounding_debug(
                trace_id,
                "inspect_screen",
                query=query,
                foreground_process=fg_proc,
                cua_attempted=cua_attempted,
                cua_tree_returned=bool(cua_tree),
                cua_query_matches=cua_matches,
                world_element_count=len(world_snapshot.elements),
                world_query_candidates=world_candidates,
                world_resolved=(
                    {
                        "role": resolved.role,
                        "name": resolved.name,
                        "source": resolved.source,
                        "bounds": resolved.bounds,
                    }
                    if resolved is not None
                    else None
                ),
            )
            vb = (
                (cap.origin_x, cap.origin_y, cap.width, cap.height)
                if cap is not None and cap.width > 1 and cap.height > 1
                else None
            )
            world_ctx = self._world.planner_context(viewport_bounds=vb)
            episodic_ctx = (
                self._episodic.render_prompt_context(self._last_user_prompt)
                if self._episodic is not None
                else ""
            )
            vault_ctx = (
                self._vault.render_prompt_context()
                if self._vault is not None and self._vault.is_unlocked
                else ""
            )
            blocks = [
                block
                for block in (
                    f"WORLD STATE:\n{world_ctx}" if world_ctx else "",
                    episodic_ctx,
                    vault_ctx,
                )
                if block
            ]
            extra_ctx = "".join(f"\n{block}" for block in blocks)
            head, sep, tail = summary.partition("\n")
            return HarnessToolOutcome(
                text=f"{head}{query_matches_line}{sep}{tail}{cua_tree}{skill_hint}{extra_ctx}",
                screenshot_jpeg=cap.jpeg_bytes if cap else None,
                viewport_summary=summary,
                screenshot_width=cap.width if cap else 0,
                screenshot_height=cap.height if cap else 0,
            )

        if name == "click_screen":
            trace_id = uuid.uuid4().hex[:12]
            label = str(params.get("label") or "").strip()
            low_lbl = label.lower()
            auth_blocker = self._page_handoff_blocker()
            if auth_blocker:
                return HarnessToolOutcome(text=auth_blocker)
            if (
                self._safety.confirm_destructive
                and not self._safety.allow_delete
                and not bool(params.get("confirmed"))
                and any(pat in low_lbl for pat in _DESTRUCTIVE_CLICK_PATTERNS)
            ):
                return HarnessToolOutcome(
                    text=(
                        f"Paused before clicking '{label}' because it looks destructive. "
                        "Confirm aloud if you want me to proceed."
                    )
                )
            x_val = float(params.get("x", 500))
            y_val = float(params.get("y", 500))
            btn = str(params.get("button") or "left").lower()
            clicks = int(params.get("clicks") or 1)
            fg_hwnd, fg_title, fg_proc, _ = self._fg_fn()
            fg_before = fg_hwnd
            px, py, pre = self._safe_click_bounds(x_val, y_val)
            self._record_grounding_debug(
                trace_id,
                "click_request",
                target=label,
                requested_normalized=(x_val, y_val),
                initial_screen_point=(px, py),
                viewport=(
                    {
                        "origin": (pre.origin_x, pre.origin_y),
                        "size": (pre.width, pre.height),
                    }
                    if pre is not None
                    else None
                ),
                foreground_process=fg_proc,
                button=btn,
                click_count=clicks,
            )

            coordinate_only = bool(params.get("coordinate_only", False)) or (
                fg_proc.lower() == "mspaint.exe"
                and any(tok in low_lbl for tok in _CANVAS_LABEL_TOKENS)
            )
            if (
                coordinate_only
                and fg_proc.lower() == "mspaint.exe"
                and y_val < 230.0
                and any(tok in low_lbl for tok in _PAINT_UI_CONTROL_TOKENS)
            ):
                # Ribbon/palette buttons live in the top band; never bypass UIA for them.
                coordinate_only = False
            # Browser DOM refs first: when Playwright owns Chrome, click the
            # accessibility ref instead of guessing pixels.
            if not coordinate_only and label and btn == "left" and clicks == 1 and pre is not None:
                dom_outcome = self._click_browser_ref(
                    label, trace_id=trace_id, pre_capture=pre
                )
                if dom_outcome is not None:
                    return dom_outcome

            element: ElementNode | None = None
            visual_grounding_source = ""
            if not coordinate_only and label and btn == "left" and clicks == 1 and pre is not None:
                self._ensure_world_elements(trace_id=trace_id)
                element = self._world.resolve_element(
                    label,
                    hint_xy=(x_val, y_val),
                    viewport_bounds=(pre.origin_x, pre.origin_y, pre.width, pre.height),
                )
                if (
                    element is None
                    and fg_proc.lower() == "mspaint.exe"
                    and "paint" in fg_title.lower()
                    and 190.0 <= y_val <= 945.0
                    and not any(tok in low_lbl for tok in _PAINT_UI_CONTROL_TOKENS)
                ):
                    coordinate_only = True
            if not coordinate_only and label and btn == "left" and clicks == 1 and pre is not None:
                snapshot = self._world.snapshot()
                self._record_grounding_debug(
                    trace_id,
                    "world_graph_lookup",
                    target=label,
                    element_count=len(snapshot.elements),
                    result="matched" if element is not None else "no_match",
                    matched=(
                        {
                            "role": element.role,
                            "name": element.name,
                            "source": element.source,
                            "bounds": element.bounds,
                            "enabled": element.enabled,
                            "invokable": element.invokable,
                        }
                        if element is not None
                        else None
                    ),
                )
                foreground_elements = [
                    item
                    for item in snapshot.elements
                    if item.window_hwnd == fg_hwnd
                ]
                is_browser = fg_proc.lower() in _BROWSER_PROCESS_HINTS
                frame_only = bool(foreground_elements) and all(
                    item.name.strip().lower() in _FRAME_CONTROL_NAMES
                    for item in foreground_elements
                )
                chrome_bar_only = (
                    is_browser
                    and bool(foreground_elements)
                    and pre is not None
                    and pre.height > 0
                    and all(
                        item.name.strip().lower() in _FRAME_CONTROL_NAMES
                        or (
                            item.bounds != (0, 0, 0, 0)
                            and ((item.center[1] - pre.origin_y) / max(1, pre.height - 1)) * 1000.0
                            < 115.0
                        )
                        for item in foreground_elements
                    )
                )
                allow_visual_grounding = self._vision_refine_fn is not None and (
                    is_browser or not foreground_elements or frame_only or chrome_bar_only
                )
                extra_grounding_attempted = allow_visual_grounding or (
                    not is_browser
                    and (
                        self._cua is not None
                        or self._uia_target_fn is not _find_uia_target_norm_xy
                    )
                )
                if element is None and extra_grounding_attempted:
                    target_xy, grounding_source = self._ground_target_xy(
                        fg_hwnd,
                        pre,
                        label,
                        (round(x_val), round(y_val)),
                        trace_id=trace_id,
                        actionable_only=True,
                        allow_flash=allow_visual_grounding,
                    )
                    if target_xy is not None:
                        visual_grounding_source = grounding_source
                        px, py, _ = self._safe_click_bounds(
                            target_xy[0], target_xy[1], cached_cap=pre
                        )
                allow_page_coords_without_flash = (
                    chrome_bar_only
                    and self._vision_refine_fn is None
                    and y_val >= 125.0
                )
                if (
                    element is None
                    and (foreground_elements or allow_visual_grounding)
                    and not visual_grounding_source
                    and not allow_page_coords_without_flash
                ):
                    sorted_fg = sorted(
                        foreground_elements,
                        key=lambda item: (
                            1 if item.name.strip().lower() in _FRAME_CONTROL_NAMES else 0
                        ),
                    )
                    available = [item.name[:60] for item in sorted_fg[:14]]
                    self._record_grounding_debug(
                        trace_id,
                        "target_grounding",
                        target=label,
                        result="no_semantic_match",
                        available_controls=available,
                    )
                    summary = self.describe_viewport_and_apps()
                    controls = "; ".join(available) or "unnamed controls"
                    return HarnessToolOutcome(
                        text=(
                            f"[VERIFY: I could not ground {label!r} to an accessible "
                            f"control or confirm it visually. No click was made. "
                            f"Current controls: {controls}. Reassess the screen and "
                            f"choose a grounded next step.]\n{summary}"
                        ),
                        screenshot_jpeg=pre.jpeg_bytes,
                        viewport_summary=summary,
                        screenshot_width=pre.width,
                        screenshot_height=pre.height,
                    )
                if element is not None and element.bounds != (0, 0, 0, 0):
                    # The indexed element's real bounds beat model-guessed coordinates.
                    px, py = element.center
                    self._record_grounding_debug(
                        trace_id,
                        "target_selection",
                        source="world_graph_bounds",
                        screen_point=(px, py),
                    )
                else:
                    self._record_grounding_debug(
                        trace_id,
                        "target_selection",
                        source=(
                            f"{visual_grounding_source}_refinement"
                            if visual_grounding_source
                            else "model_normalized_coordinates"
                        ),
                        screen_point=(px, py),
                    )

            # Element-first: invoke the UIA control directly (no cursor) when possible.
            # Cursor coordinates remain the fallback once invocation keeps failing.
            if (
                not coordinate_only
                and label
                and btn == "left"
                and clicks == 1
                and pre is not None
                and not visual_grounding_source
            ):
                invoke_key = low_lbl
                if self._invoke_failures.get(invoke_key, 0) < 2:
                    target_name = element.name if element is not None else label
                    try:
                        if click_desktop_control.__module__ == "fifi.tools.desktop_harness":
                            invoke_msg = click_desktop_control(
                                target_name, app_hint=fg_proc, hwnd=fg_hwnd
                            )
                        else:
                            invoke_msg = click_desktop_control(
                                target_name, app_hint=fg_proc
                            )
                    except Exception as exc:
                        self._record_grounding_debug(
                            trace_id,
                            "uia_invoke",
                            target=label,
                            invoke_target=target_name,
                            result="exception",
                            error_type=type(exc).__name__,
                            error=str(exc)[:240],
                        )
                        raise
                    if invoke_msg.lower().startswith("clicked"):
                        time.sleep(0.18)
                        post_invoke = self._capture_fn()
                        fg_invoke_after = self._fg_fn()[0]
                        if (
                            fg_invoke_after == fg_before
                            and element is not None
                            and element.bounds != (0, 0, 0, 0)
                            and pre.width > 0
                            and pre.height > 0
                        ):
                            nc = _norm_center(element.bounds, pre)
                            assert nc is not None
                            enx, raw_eny = nc
                            eny = min(950.0, raw_eny + 70.0)
                            post_jpg = post_invoke.jpeg_bytes if post_invoke else None
                            invoke_diff = max(
                                jpegs_region_diff(
                                    pre.jpeg_bytes,
                                    post_jpg,
                                    enx,
                                    eny,
                                    rx_norm=320.0,
                                    ry_norm=320.0,
                                ),
                                jpegs_region_diff(
                                    pre.jpeg_bytes,
                                    post_jpg,
                                    enx,
                                    raw_eny,
                                    rx_norm=50.0,
                                    ry_norm=50.0,
                                ),
                            )
                        else:
                            invoke_diff = jpegs_mean_diff(
                                pre.jpeg_bytes,
                                post_invoke.jpeg_bytes if post_invoke else None,
                            )
                        self._record_grounding_debug(
                            trace_id,
                            "uia_invoke",
                            target=label,
                            invoke_target=target_name,
                            result="visible_change" if invoke_diff >= 0.08 else "no_visible_change",
                            response=invoke_msg[:240],
                            pixel_diff=round(invoke_diff, 4),
                            pixel_diff_threshold=0.08,
                        )
                        if invoke_diff >= 0.08:
                            self._invoke_failures.pop(invoke_key, None)
                            summary = self.describe_viewport_and_apps()
                            world_note = (
                                f" [world graph: {element.role} {element.name!r}]"
                                if element is not None
                                else ""
                            )
                            return HarnessToolOutcome(
                                text=(
                                    f"{invoke_msg}{world_note} (UIA invoke, no cursor)\n"
                                    f"{summary}"
                                ),
                                screenshot_jpeg=(
                                    post_invoke.jpeg_bytes if post_invoke else None
                                ),
                                viewport_summary=summary,
                                screenshot_width=post_invoke.width if post_invoke else 0,
                                screenshot_height=post_invoke.height if post_invoke else 0,
                            )
                        if _uia_control_is_active(fg_hwnd, target_name) is True:
                            self._invoke_failures.pop(invoke_key, None)
                            summary = self.describe_viewport_and_apps()
                            return HarnessToolOutcome(
                                text=(
                                    f"{target_name} is already active/selected; proceed to your "
                                    f"next action step.\n{summary}"
                                ),
                                screenshot_jpeg=(
                                    post_invoke.jpeg_bytes if post_invoke else None
                                ),
                                viewport_summary=summary,
                                screenshot_width=post_invoke.width if post_invoke else 0,
                                screenshot_height=post_invoke.height if post_invoke else 0,
                            )
                    else:
                        self._record_grounding_debug(
                            trace_id,
                            "uia_invoke",
                            target=label,
                            invoke_target=target_name,
                            result="not_clicked",
                            response=invoke_msg[:240],
                        )
                    self._invoke_failures[invoke_key] = (
                        self._invoke_failures.get(invoke_key, 0) + 1
                    )
                else:
                    self._record_grounding_debug(
                        trace_id,
                        "uia_invoke",
                        target=label,
                        result="skipped_after_repeated_failures",
                        failure_count=self._invoke_failures.get(invoke_key, 0),
                    )

            if (
                coordinate_only
                and fg_proc.lower() == "mspaint.exe"
                and fg_hwnd
                and btn == "left"
                and pre is not None
            ):
                # UIA invocation of Paint Ribbon controls can leave a Pop-upHost overlay
                # or Ribbon focus active; pull focus back to Paint's window before clicking.
                with contextlib.suppress(Exception):
                    _focus_hwnd(fg_hwnd)
                time.sleep(0.05)

            self._emit_target_highlight(px, py, px, py, label or "Click")
            ok = self._click_fn(px, py, btn, clicks)
            self._record_auto_cursor()
            time.sleep(0.22)
            post = self._capture_fn()
            fg_after = self._fg_fn()[0]

            # Self-healing click refinement when initial coordinates left screen unchanged.
            refined_xy: tuple[int, int] | None = None
            via = ""
            refinement_applied = False
            diff = jpegs_mean_diff(
                pre.jpeg_bytes if pre else None,
                post.jpeg_bytes if post else None,
            )
            self._record_grounding_debug(
                trace_id,
                "coordinate_click",
                target=label,
                source=(
                    "world_graph_bounds"
                    if element is not None and element.bounds != (0, 0, 0, 0)
                    else (
                        f"{visual_grounding_source}_refinement"
                        if visual_grounding_source
                        else "model_normalized_coordinates"
                    )
                ),
                requested_normalized=(x_val, y_val),
                screen_point=(px, py),
                click_returned=ok,
                foreground_changed=fg_before != fg_after,
                pixel_diff=round(diff, 4),
                unchanged_threshold=1.1,
            )
            if (
                ok
                and not coordinate_only
                and btn == "left"
                and clicks == 1
                and label
                and not visual_grounding_source
                and fg_before == fg_after
                and diff < 1.1
            ):
                refined_xy, via = self._ground_target_xy(
                    fg_before,
                    pre,
                    label,
                    (round(x_val), round(y_val)),
                    trace_id=trace_id,
                    actionable_only=True,
                )
                refinement_applied = refined_xy is not None and (
                    abs(refined_xy[0] - x_val) >= 12 or abs(refined_xy[1] - y_val) >= 12
                )
                self._record_grounding_debug(
                    trace_id,
                    "click_refinement",
                    target=label,
                    method=via or "no_match",
                    candidate_normalized=refined_xy,
                    applied=refinement_applied,
                )
                if refinement_applied and refined_xy is not None:
                    rpx, rpy, _ = self._safe_click_bounds(
                        refined_xy[0], refined_xy[1], cached_cap=pre
                    )
                    self._emit_target_highlight(rpx, rpy, rpx, rpy, label or "Click")
                    ok = self._click_fn(rpx, rpy, btn, clicks)
                    self._record_auto_cursor()
                    time.sleep(0.24)
                    post = self._capture_fn()
                    fg_after = self._fg_fn()[0]
                    diff = jpegs_mean_diff(
                        pre.jpeg_bytes if pre else None,
                        post.jpeg_bytes if post else None,
                    )
                    self._record_grounding_debug(
                        trace_id,
                        "coordinate_click",
                        target=label,
                        source=f"{via}_refinement",
                        requested_normalized=refined_xy,
                        screen_point=(rpx, rpy),
                        click_returned=ok,
                        foreground_changed=fg_before != fg_after,
                        pixel_diff=round(diff, 4),
                        unchanged_threshold=1.1,
                    )

            effective_diff = diff
            if coordinate_only and pre is not None and post is not None:
                effective_diff = max(
                    diff,
                    jpegs_region_diff(
                        pre.jpeg_bytes,
                        post.jpeg_bytes,
                        x_val,
                        y_val,
                        rx_norm=80.0,
                        ry_norm=80.0,
                    ),
                )
            elif element is not None and pre is not None and post is not None:
                nc_btn = _norm_center(element.bounds, pre)
                if nc_btn is not None:
                    local_btn_diff = jpegs_region_diff(
                        pre.jpeg_bytes,
                        post.jpeg_bytes,
                        nc_btn[0],
                        nc_btn[1],
                        rx_norm=45.0,
                        ry_norm=45.0,
                    )
                    if local_btn_diff >= 0.08:
                        effective_diff = max(effective_diff, 1.2)
            is_focus_surface = coordinate_only and any(
                k in label.lower() for k in ("board", "canvas", "focus", "grid", "game", "area")
            )
            already_active = False
            if (
                ok
                and fg_before == fg_after
                and effective_diff < 1.1
                and not coordinate_only
                and element is not None
                and _uia_control_is_active(fg_hwnd, element.name) is True
            ):
                already_active = True
            summary = self.describe_viewport_and_apps()
            warn_note = ""
            if (
                ok
                and fg_before == fg_after
                and effective_diff < 1.1
                and not already_active
                and not is_focus_surface
            ):
                warn_note = (
                    "\n[WARN: Screen pixels look unchanged after click — target likely missed. "
                    "Do NOT claim it succeeded; check screenshot or use a shortcut.]"
                )
                self._record_failure_note(
                    "click_screen",
                    summary,
                    f"Click on {label or f'({x_val}, {y_val})'} left screen unchanged",
                )
            self._record_grounding_debug(
                trace_id,
                "click_result",
                target=label,
                result="click_failed" if not ok else (
                    "unchanged" if fg_before == fg_after and diff < 1.1 else "changed"
                ),
                click_returned=ok,
                foreground_changed=fg_before != fg_after,
                pixel_diff=round(diff, 4),
                refinement_method=via or None,
                refinement_applied=refinement_applied,
            )
            skill_hint = self._maybe_skill_hint(label) if fg_after != fg_before else ""
            at_lbl = (
                f" (refined to {refined_xy})"
                if refined_xy is not None and diff >= 1.1
                else ""
            )
            msg = (
                f"{element.name if element is not None else label} is already active/selected; "
                "proceed to your next action step."
                if already_active
                else (
                    f"Clicked {label or f'({int(x_val)}, {int(y_val)})'}{at_lbl}."
                    if ok
                    else f"Failed to click {label or 'screen coordinates'}."
                )
            )
            return HarnessToolOutcome(
                text=f"{msg}{warn_note}{skill_hint}\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "drag_screen":
            lbl = str(params.get("label") or "").strip()
            path_txt = str(params.get("path") or "").strip()
            segments = _parse_drag_path(path_txt) if path_txt else []
            if not segments:
                segments = [
                    (
                        (float(params.get("start_x", 500)), float(params.get("start_y", 500))),
                        (float(params.get("end_x", 600)), float(params.get("end_y", 600))),
                    )
                ]
            ok = True
            executed = segments[:_MAX_DRAG_SEGMENTS]
            if executed:
                hsx, hsy, _ = self._safe_click_bounds(executed[0][0][0], executed[0][0][1])
                hex_, hey, _ = self._safe_click_bounds(executed[-1][1][0], executed[-1][1][1])
                self._emit_target_highlight(hsx, hsy, hex_, hey, lbl or "Drag")
            for (raw_sx, raw_sy), (raw_ex, raw_ey) in executed:
                sx, sy, _ = self._safe_click_bounds(raw_sx, raw_sy)
                ex, ey, _ = self._safe_click_bounds(raw_ex, raw_ey)
                if not self._drag_fn(sx, sy, ex, ey):
                    ok = False
                if len(executed) > 1:
                    time.sleep(0.025)
            self._record_auto_cursor()
            time.sleep(0.18)
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            desc = lbl or "across screen"
            count_desc = (
                f"{len(executed)} of {len(segments)} stroke(s); max {_MAX_DRAG_SEGMENTS} per call"
                if len(segments) > _MAX_DRAG_SEGMENTS
                else f"{len(executed)} stroke(s)"
            )
            msg = (
                f"Dragged {desc} ({count_desc})."
                if ok
                else (f"Failed drag {lbl}." if lbl else "Failed to drag.")
            )
            return HarnessToolOutcome(
                text=f"{msg}\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "scroll_screen":
            direction = str(params.get("direction") or "down").lower()
            amount = int(params.get("amount") or 5)
            x_val = float(params.get("x", 500))
            y_val = float(params.get("y", 500))
            if self._turn_seq > 0:
                max_scrolls = (
                    2 if _MULTI_SCROLL_CUE_RE.search(self._last_user_prompt) else 1
                )
                done_count = self._turn_scroll_counts.get(direction, 0)
                if done_count >= max_scrolls:
                    cur = self._capture_fn()
                    summary = self.describe_viewport_and_apps()
                    return HarnessToolOutcome(
                        text=(
                            f"[STOP: Already scrolled {direction} for this request. Do NOT "
                            "call scroll_screen again — wait briefly for the user.]"
                            f"\n{summary}"
                        ),
                        screenshot_jpeg=cur.jpeg_bytes if cur else None,
                        viewport_summary=summary,
                        screenshot_width=cur.width if cur else 0,
                        screenshot_height=cur.height if cur else 0,
                    )
                self._turn_scroll_counts[direction] = done_count + 1
            px, py, _pre = self._safe_click_bounds(x_val, y_val)
            ok = self._scroll_fn(px, py, direction, amount)
            self._record_auto_cursor()
            time.sleep(0.22)
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            msg = (
                f"Scrolled {direction} cleanly once — stop here unless asked to scroll further."
                f"\n{summary}"
                if ok
                else f"Could not scroll {direction}."
            )
            return HarnessToolOutcome(
                text=msg,
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "type_text":
            text = str(params.get("text") or "")
            label = str(params.get("label") or "").strip()
            clear_first = bool(params.get("clear_first", False))
            if not text and not clear_first:
                return HarnessToolOutcome(
                    text="Provide non-empty text to type (or set clear_first=True to erase)."
                )
            press_enter = bool(params.get("press_enter", True)) if text else False
            low_txt = text.strip().lower()
            app_launch_names = {
                "paint",
                "mspaint",
                "ms paint",
                "task manager",
                "taskmgr",
                "calculator",
                "calc",
                "notepad",
                "chrome",
                "explorer",
                "cmd",
                "terminal",
            }
            y_hint = float(params["y"]) if params.get("y") is not None else -1.0
            if y_hint >= 930.0 and low_txt in app_launch_names:
                return self._handle_window_control("open", text.strip())
            if 0.0 <= y_hint <= 95.0 and press_enter:
                _, _, fg_proc, _ = self._fg_fn()
                if fg_proc.lower() in _BROWSER_PROCESS_HINTS and (
                    low_txt.startswith(("http://", "https://"))
                    or ("." in low_txt and " " not in low_txt)
                ):
                    return self._handle_browser_action("open_url", text.strip())

            fg_before = self._fg_fn()[0]
            pre = self._capture_fn()
            used_xy: tuple[int, int] | None = None
            refined_field_xy: tuple[int, int] | None = None
            grounded_via = ""
            if params.get("x") is not None and params.get("y") is not None:
                tx = float(params["x"])
                ty = float(params["y"])
                if label:
                    frame_shifted = pre is not None and (
                        self._last_live_jpeg is None
                        or jpegs_mean_diff(self._last_live_jpeg, pre.jpeg_bytes) >= 0.6
                    )
                    field_named = any(t in label.lower() for t in _TEXT_FIELD_HINT_TERMS)
                    refined_field_xy, grounded_via = self._ground_target_xy(
                        fg_before,
                        pre,
                        label,
                        (round(tx), round(ty)),
                        flash_label=f"{label} input field",
                        allow_flash=(frame_shifted or field_named),
                        editable_only=True,
                    )
                    if refined_field_xy is not None:
                        tx, ty = float(refined_field_xy[0]), float(refined_field_xy[1])
                used_xy = (round(tx), round(ty))
                px, py, _ = self._safe_click_bounds(tx, ty, cached_cap=pre)
                self._emit_target_highlight(px, py, px, py, label or "Type")
                self._click_fn(px, py, "left", 1)
                self._record_auto_cursor()
                time.sleep(0.08)

            focused_now = self._focus_label_fn().strip()
            if label and not focused_now and used_xy is not None and pre is not None:
                post_click = self._capture_fn()
                clicked_diff = jpegs_mean_diff(
                    pre.jpeg_bytes,
                    post_click.jpeg_bytes if post_click else None,
                )
                if clicked_diff < 0.10:
                    summary = self.describe_viewport_and_apps()
                    return HarnessToolOutcome(
                        text=(
                            f"[WARN: Refused to type {text!r}: focus could not be confirmed for "
                            f"'{label}' and the click produced no visible change. Check the "
                            "screenshot and target the field properly.]\n"
                            f"{summary}"
                        ),
                        screenshot_jpeg=post_click.jpeg_bytes if post_click else None,
                        viewport_summary=summary,
                        screenshot_width=post_click.width if post_click else 0,
                        screenshot_height=post_click.height if post_click else 0,
                    )
            if label and focused_now and _focus_conflicts_with_label(label, focused_now):
                post_focus = self._capture_fn()
                summary = self.describe_viewport_and_apps()
                return HarnessToolOutcome(
                    text=(
                        f"[WARN: Refused to type {text!r} because focus landed on "
                        f"'{focused_now}' instead of '{label}'. Nothing wrong was typed; "
                        f"check the screenshot and target '{label}' properly.]\n{summary}"
                    ),
                    screenshot_jpeg=post_focus.jpeg_bytes if post_focus else None,
                    viewport_summary=summary,
                    screenshot_width=post_focus.width if post_focus else 0,
                    screenshot_height=post_focus.height if post_focus else 0,
                )

            pre_uia_value = (
                read_focused_uia_value(fg_before)
                if self._focus_label_fn is _get_focused_uia_label
                else None
            )
            if clear_first:
                send_desktop_hotkey("ctrl+a")
                time.sleep(0.04)
                send_hotkey(0x08)  # VK_BACK
                time.sleep(0.04)
            ok = send_unicode_text(text, press_enter=press_enter) if text else True
            used_uia_value = False
            if not ok and text and self._focus_label_fn is _get_focused_uia_label:
                ok = write_focused_uia_value(
                    text,
                    clear_first=clear_first,
                    press_enter=press_enter,
                    expected_hwnd=fg_before,
                )
                used_uia_value = ok
            time.sleep(0.26)
            post = self._capture_fn()
            fg_after = self._fg_fn()[0]
            diff = jpegs_mean_diff(
                pre.jpeg_bytes if pre else None,
                post.jpeg_bytes if post else None,
            )
            post_uia_value = (
                read_focused_uia_value(fg_before)
                if (
                    ok
                    and text
                    and pre_uia_value is not None
                    and self._focus_label_fn is _get_focused_uia_label
                )
                else None
            )
            summary = self.describe_viewport_and_apps()
            focus_desc = f" [focused='{focused_now}']" if focused_now else ""
            focus_confirmed = bool(
                label
                and focused_now
                and (
                    (
                        _classify_field_role(focused_now) is not None
                        and _classify_field_role(focused_now) == _classify_field_role(label)
                    )
                    or label.lower() in focused_now.lower()
                )
            )
            local_diff = (
                jpegs_region_diff(
                    pre.jpeg_bytes if pre else None,
                    post.jpeg_bytes if post else None,
                    used_xy[0],
                    used_xy[1],
                )
                if used_xy is not None
                else diff
            )
            focused_after = self._focus_label_fn().strip()
            if (
                ok
                and label
                and focused_after
                and _focus_conflicts_with_label(label, focused_after)
            ):
                send_desktop_hotkey("ctrl+z")
                time.sleep(0.08)
                return HarnessToolOutcome(
                    text=(
                        f"[WARN: Typed {text!r} while focus was '{focused_after}' instead of "
                        f"'{label}'; auto-undid with Ctrl+Z. Nothing wrong was kept.]\n{summary}"
                    ),
                    screenshot_jpeg=post.jpeg_bytes if post else None,
                    viewport_summary=summary,
                    screenshot_width=post.width if post else 0,
                    screenshot_height=post.height if post else 0,
                )
            uia_unchanged = (
                pre_uia_value is not None
                and post_uia_value is not None
                and post_uia_value == pre_uia_value
                and not clear_first
                and bool(text)
            )
            warn_note = ""
            if ok and (
                uia_unchanged
                or (
                    used_xy is not None
                    and fg_before == fg_after
                    and not focus_confirmed
                    and local_diff < 0.35
                )
                or (
                    used_xy is None
                    and fg_before == fg_after
                    and not focus_confirmed
                    and diff < 0.08
                )
            ):
                warn_note = (
                    "\n[WARN: Screen pixels look unchanged after typing — no editable field "
                    "was focused! Re-check target coordinates before claiming it succeeded.]"
                )
                self._record_failure_note(
                    "type_text",
                    summary,
                    f"Typing {text!r} left region around {used_xy} unchanged",
                )
            elif ok:
                target_lbl = label or "the intended input field"
                warn_note = (
                    f"\n[CHECK SCREENSHOT: Confirm {text!r} landed inside '{target_lbl}' and "
                    "NOT in the wrong box; if misplaced, undo (`press_hotkey('ctrl+z')` or "
                    "click the wrong spot with `clear_first=True`) before retrying.]"
                )
            action_desc = (
                f"Cleared{f' and typed {text!r}' if text else ' field'}"
                if clear_first and not text
                else f"Typed {text!r}"
            )
            loc_desc = f" at {used_xy}" if used_xy is not None else ""
            ref_desc = (
                f" ({grounded_via} grounded {refined_field_xy})"
                if refined_field_xy is not None
                else ""
            )
            uia_desc = " (via UIA)" if used_uia_value else ""
            return HarnessToolOutcome(
                text=(
                    f"{action_desc}{loc_desc}{ref_desc}{focus_desc}{uia_desc}.{warn_note}\n{summary}"
                    if ok
                    else "Failed typing into active window."
                ),
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "press_hotkey":
            keys = str(params.get("keys") or "").strip()
            if "esc" in keys.lower():
                self._last_auto_esc_at = time.monotonic()
            msg = send_desktop_hotkey(keys)
            time.sleep(0.30)
            post = self._capture_fn()
            return HarnessToolOutcome(
                text=msg,
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=self.describe_viewport_and_apps(),
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "media_control":
            out = self._handle_media_control(str(params.get("action") or ""))
            return HarnessToolOutcome(text=out)

        if name == "browser_action":
            return self._handle_browser_action(
                str(params.get("action") or ""),
                str(params.get("value") or ""),
            )

        if name == "window_control":
            return self._handle_window_control(
                str(params.get("action") or ""),
                str(params.get("app_name") or ""),
                force=bool(params.get("force", False)),
            )

        if name == "fill_from_vault":
            return self._handle_fill_from_vault(params)

        if name in {"start_task", "task_status", "resume_task", "cancel_task", "nudge_task"}:
            return self._handle_task_tool(name, params)

        if name == "calculator_math":
            expr = str(params.get("expression") or "").strip()
            if not expr:
                return HarnessToolOutcome(
                    text="Provide a Calculator expression like '5*5=' or 'sqrt'."
                )
            res = execute_calculator_via_uia(expr, expr, open_desktop_app)
            post = self._capture_fn()
            return HarnessToolOutcome(
                text=res,
                screenshot_jpeg=post.jpeg_bytes if post else None,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if name == "web_research":
            q = str(params.get("query") or "").strip()
            return HarnessToolOutcome(text=web_research(q) if q else "Provide a search query.")

        if name == "memory_or_notes":
            return HarnessToolOutcome(
                text=self._handle_memory_or_notes(
                    str(params.get("action") or ""),
                    str(params.get("key") or ""),
                    str(params.get("value") or ""),
                )
            )

        return HarnessToolOutcome(text=f"Unknown tool '{name}'.")

    def _handle_memory_or_notes(self, raw_action: str, key: str, value: str) -> str:
        act = raw_action.strip().lower().replace("-", "_")
        if act == "skill_save":
            skill_name = (key or "custom-workflow").strip()
            guidance = (value or key).strip()
            if not guidance:
                return "Provide guidance text to save as a reusable skill."
            low_all = f"{skill_name} {guidance}".lower()
            apps = [a for a in ("chrome", "notepad", "mspaint", "calculator") if a in low_all]
            urls = [u for u in ("mail.google.com", "youtube.com", "github.com") if u in low_all]
            if self._skills is not None:
                triggers = [
                    w for w in re.split(r"[^a-z0-9]+", skill_name.lower()) if len(w) >= 3
                ][:4]
                path = self._skills.save_user_skill(
                    skill_name,
                    guidance,
                    triggers=triggers,
                    apps=apps,
                    urls=urls,
                )
                if self._improvements is not None:
                    self._improvements.record(
                        ImprovementEntry(
                            kind="learned_rule",
                            prompt=self._last_user_prompt or skill_name,
                            reply=f"Saved skill {path.stem}",
                            diagnosis=f"User taught reusable workflow '{path.stem}'",
                            suggested_fix=guidance[:220],
                            target_layer="skill",
                        )
                    )
                return f"Saved reusable workflow skill '{path.stem}' to {path.name}."
            if self._memory is not None:
                return self._memory.add_rule(guidance, explicit=True).message
        if act == "feedback" and self._improvements is not None:
            fb_text = (value or key).strip()
            if not fb_text:
                return "Provide feedback text to record."
            self._improvements.record(
                ImprovementEntry(
                    kind="user_correction",
                    prompt=self._last_user_prompt or "voice feedback",
                    reply="",
                    diagnosis=fb_text[:240],
                    suggested_fix=fb_text[:240],
                    target_layer="skill",
                )
            )
            return f"Logged your feedback for future runs: {fb_text[:120]}"
        if act in {"remember", "rule", "forget"} and self._memory is not None:
            if act == "forget":
                res = self._memory.propose_update(
                    "forget", "forget", value or key, explicit=True
                )
                return res.message
            if act == "rule":
                return self._memory.add_rule(value or key, explicit=True).message
            if key and key.lower() not in {"fact", "general"}:
                return self._memory.set_preference(key, value, explicit=True).message
            return self._memory.remember_fact(value or key, explicit=True).message
        if self._notes is not None and act.startswith("note_"):
            sub = act.removeprefix("note_")
            if sub == "stop":
                return self._notes.pause_or_stop()
            if sub in {"start", "new"}:
                note_res = self._notes.start_or_resume(
                    topic_or_content=value or key,
                    new_note=(sub == "new"),
                )
                return note_res.reply
            if sub == "add":
                note_res = self._notes.process_utterance(value or key)
                return note_res.reply
        return "Memory or notes action unavailable right now."

    def _handle_media_control(self, raw_action: str) -> str:
        act = raw_action.strip().lower().replace("-", "_").replace(" ", "_")
        if act in {"pause", "stop", "play", "resume", "play_pause"}:
            before_peak = 0.0
            with contextlib.suppress(Exception):
                before_peak = float(self._audio_meter.peak_level())
            send_hotkey(_VK_MEDIA_PLAY_PAUSE)
            time.sleep(0.20)
            if act == "pause" and before_peak >= 0.004:
                after_peak = before_peak
                with contextlib.suppress(Exception):
                    after_peak = float(self._audio_meter.peak_level())
                _hwnd, fg_title, fg_proc, _ = self._fg_fn()
                if (
                    after_peak > before_peak * 0.6
                    and fg_proc.lower() in _BROWSER_PROCESS_HINTS
                    and "youtube" in fg_title.lower()
                ):
                    send_hotkey(0x4B)  # YouTube player 'k' toggle
                    time.sleep(0.15)
            if act == "pause":
                return "Paused media playback."
            if act in {"play", "resume"}:
                return "Resumed media playback."
            return "Toggled play/pause."
        if act in {"next", "next_track"}:
            send_hotkey(_VK_MEDIA_NEXT_TRACK)
            return "Skipped to next track."
        if act in {"previous", "prev", "previous_track"}:
            send_hotkey(_VK_MEDIA_PREV_TRACK)
            return "Went to previous track."
        if act == "mute":
            send_hotkey(_VK_VOLUME_MUTE)
            return "Toggled mute."
        if act == "volume_up":
            for _ in range(3):
                send_hotkey(_VK_VOLUME_UP)
                time.sleep(0.04)
            return "Turned volume up."
        if act == "volume_down":
            for _ in range(3):
                send_hotkey(_VK_VOLUME_DOWN)
                time.sleep(0.04)
            return "Turned volume down."
        return f"Unsupported media_control action '{raw_action}'."

    def _build_url(self, action: str, value: str) -> str:
        raw = value.strip()
        if action == "search_youtube":
            return f"https://www.youtube.com/results?search_query={quote_plus(raw)}"
        if action == "search_web":
            eng = self._search_engine.lower()
            if eng == "google":
                return f"https://www.google.com/search?q={quote_plus(raw)}"
            if eng == "bing":
                return f"https://www.bing.com/search?q={quote_plus(raw)}"
            return f"https://duckduckgo.com/?q={quote_plus(raw)}"
        low = raw.lower()
        known = {
            "youtube": "https://www.youtube.com",
            "google": "https://www.google.com",
            "github": "https://github.com",
            "gmail": "https://mail.google.com",
            "translate": "https://translate.google.com",
        }
        if low in known:
            return known[low]
        if low.startswith(("http://", "https://")):
            return raw
        if "." in raw and " " not in raw:
            return f"https://{raw}"
        return f"https://duckduckgo.com/?q={quote_plus(raw or 'home')}"

    @staticmethod
    def _infer_tab_alias_for_url(url: str) -> str:
        low = url.lower()
        for needle, alias in (
            ("mail.google.com", "gmail"),
            ("youtube.com", "youtube"),
            ("github.com", "github"),
            ("aistudio.google.com", "ai studio"),
            ("translate.google.com", "translate"),
        ):
            if needle in low:
                return alias
        return ""

    def _should_use_playwright_mcp(self) -> bool:
        """Only route to Playwright MCP when attached to user Chrome or already active."""
        if self._mcp is None or not self._mcp.playwright_enabled:
            return False
        return self._mcp.playwright_active or self._mcp.can_reuse_existing_chrome()

    def _page_handoff_blocker(self) -> str:
        """Refuse to click blindly on auth / verification / CAPTCHA pages."""
        _hwnd, title, proc, _rect = self._fg_fn()
        if proc.lower() not in _BROWSER_PROCESS_HINTS:
            return ""
        low = title.lower()
        markers = (
            "authenticate your email",
            "sign in",
            "signin",
            "verify your email",
            "captcha",
            "just a moment",
            "attention required",
        )
        if not any(marker in low for marker in markers):
            return ""
        return (
            f"Chrome is on an authentication/verification page ({title[:90]!r}). "
            "Finish signing in there and tell me when it's ready; I won't click blindly."
        )

    def _handle_browser_action(self, raw_action: str, value: str) -> HarnessToolOutcome:
        act = raw_action.strip().lower().replace("-", "_").replace(" ", "_")
        use_pw = self._should_use_playwright_mcp()

        if act == "list_tabs":
            tabs = _enumerate_chrome_tabs_via_uia()
            if tabs:
                self._world.update_tabs(TabNode(hwnd, name) for hwnd, name, _node in tabs)
                summary_tabs = "; ".join(f"[{i + 1}] {t[1][:52]}" for i, t in enumerate(tabs[:10]))
                return HarnessToolOutcome(
                    text=f"Open Chrome tabs: {summary_tabs}\n{self.describe_viewport_and_apps()}"
                )
            if use_pw and self._mcp is not None:
                listed = self._mcp.call_tool("browser_tabs", {"action": "list"})
                return HarnessToolOutcome(text=f"{listed}\n{self.describe_viewport_and_apps()}")
            return HarnessToolOutcome(
                text=f"No Chrome tabs detected right now.\n{self.describe_viewport_and_apps()}"
            )

        if act in {"open_url", "search_youtube", "search_web"}:
            url = self._build_url(act, value)
            if use_pw and self._mcp is not None:
                raw_out = self._mcp.call_tool("browser_navigate", {"url": url})
                blocker = self.detect_captcha(raw_out)
                if blocker:
                    return HarnessToolOutcome(text=blocker, blocked_captcha=True)
                time.sleep(0.45)
                post = self._capture_fn()
                summary = self.describe_viewport_and_apps()
                return HarnessToolOutcome(
                    text=f"Navigated Chrome to {urllib.parse.urlparse(url).netloc}.\n{summary}",
                    screenshot_jpeg=post.jpeg_bytes if post else None,
                    viewport_summary=summary,
                    screenshot_width=post.width if post else 0,
                    screenshot_height=post.height if post else 0,
                )
            _hwnd, fg_title, fg_proc, _ = self._fg_fn()
            focused_hwnd = focus_window_reliable("chrome")
            was_already_open = bool(focused_hwnd)
            if not focused_hwnd:
                open_desktop_app("chrome")
                time.sleep(0.85)
                focused_hwnd = focus_window_reliable("chrome")

            # Reuse an existing matching Chrome tab for direct URLs (Gmail, YouTube, GitHub...).
            if act == "open_url" and focused_hwnd:
                tab_alias = self._infer_tab_alias_for_url(url)
                alias_words = _CHROME_TAB_ALIASES.get(tab_alias, (tab_alias,)) if tab_alias else ()
                already_on_tab = bool(
                    tab_alias and any(w in fg_title.lower() for w in alias_words)
                )
                if tab_alias and not already_on_tab:
                    switched = self._tab_switch_fn(tab_alias)
                    if switched is not None and (
                        switched.startswith("Switched Chrome tab")
                        or switched.startswith("Found ")
                    ):
                        time.sleep(0.18)
                        post = self._capture_fn()
                        summary = self.describe_viewport_and_apps()
                        skill_hint = self._maybe_skill_hint(f"{tab_alias} {value}")
                        return HarnessToolOutcome(
                            text=f"{switched}{skill_hint}\n{summary}",
                            screenshot_jpeg=post.jpeg_bytes if post else None,
                            viewport_summary=summary,
                            screenshot_width=post.width if post else 0,
                            screenshot_height=post.height if post else 0,
                        )

            # On YouTube, type cleanly inside YouTube's on-page Search bar before reloading URLs.
            if act == "search_youtube" and value.strip() and focused_hwnd:
                cur_hwnd, cur_title, _, _ = self._fg_fn()
                on_youtube = "youtube" in cur_title.lower()
                if not on_youtube:
                    switched = self._tab_switch_fn("youtube")
                    if switched is not None and switched.startswith("Switched Chrome tab"):
                        time.sleep(0.22)
                        on_youtube = True
                        cur_hwnd = self._fg_fn()[0]
                if on_youtube:
                    pre = self._capture_fn()
                    search_xy, via = self._ground_target_xy(
                        cur_hwnd or focused_hwnd,
                        pre,
                        "Search",
                        (460, 132),
                        editable_only=True,
                        allow_flash=False,
                    )
                    if search_xy is not None:
                        spx, spy, _ = self._safe_click_bounds(
                            search_xy[0], search_xy[1], cached_cap=pre
                        )
                        self._click_fn(spx, spy, "left", 1)
                        time.sleep(0.08)
                        send_desktop_hotkey("ctrl+a")
                        time.sleep(0.04)
                        send_hotkey(0x08)  # VK_BACK
                        time.sleep(0.04)
                        ok = send_unicode_text(value.strip(), press_enter=True)
                        time.sleep(0.65)
                        post = self._capture_fn()
                        pixel_changed = (
                            pre is None
                            or post is None
                            or jpegs_mean_diff(pre.jpeg_bytes, post.jpeg_bytes) >= 0.4
                        )
                        active_yt_hwnd = int(cur_hwnd or focused_hwnd or 0)
                        real_win = (
                            sys.platform == "win32"
                            and active_yt_hwnd > 0
                            and bool(ctypes.windll.user32.IsWindow(active_yt_hwnd))
                        )
                        nav_confirmed = True
                        if real_win:
                            query_tokens = [
                                w
                                for w in re.findall(r"[a-z0-9]+", value.lower())
                                if len(w) >= 3
                            ]
                            after_title = str(self._fg_fn()[1] or "").lower()
                            nav_confirmed = bool(
                                (query_tokens and any(t in after_title for t in query_tokens))
                                or _chrome_has_search_url(active_yt_hwnd, value)
                            )
                            if not nav_confirmed:
                                time.sleep(0.45)
                                after_title = str(self._fg_fn()[1] or "").lower()
                                nav_confirmed = bool(
                                    (query_tokens and any(t in after_title for t in query_tokens))
                                    or _chrome_has_search_url(active_yt_hwnd, value)
                                )
                        if ok and pixel_changed and nav_confirmed:
                            summary = self.describe_viewport_and_apps()
                            skill_hint = self._maybe_skill_hint(f"youtube {value}")
                            return HarnessToolOutcome(
                                text=(
                                    f"Searched YouTube on-page via {via} for {value.strip()!r}."
                                    f"{skill_hint}\n{summary}"
                                ),
                                screenshot_jpeg=post.jpeg_bytes if post else None,
                                viewport_summary=summary,
                                screenshot_width=post.width if post else 0,
                                screenshot_height=post.height if post else 0,
                            )

            if was_already_open and "new tab" not in fg_title.lower() and (
                fg_proc.lower() not in _BROWSER_PROCESS_HINTS
                or (
                    act == "open_url"
                    and "youtube" in url
                    and "youtube" not in fg_title.lower()
                )
            ):
                # Open cleanly inside the existing Chrome window without clobbering current tab.
                send_desktop_hotkey("ctrl+t")
                time.sleep(0.15)
            # Give Chrome omnibox ample time to focus and clear before typing the URL.
            for attempt in range(2):
                time.sleep(0.08)
                send_desktop_hotkey("ctrl+l")
                time.sleep(0.18 if attempt == 0 else 0.26)
                send_desktop_hotkey("ctrl+a")
                time.sleep(0.04)
                send_hotkey(0x08)  # VK_BACK
                time.sleep(0.05)
                send_unicode_text(url, press_enter=True)
                time.sleep(0.65)
                if url.lower().startswith("file:"):
                    break
                cur_hwnd, cur_title, _, _ = self._fg_fn()
                low_title = str(cur_title or "").lower()
                bar_val = _read_chrome_address_bar(int(cur_hwnd or focused_hwnd or 0)).lower()
                dropped_scheme = (
                    low_title.startswith("file:///")
                    or bar_val.startswith("file:///")
                    or bar_val.startswith("s://")
                )
                if not dropped_scheme:
                    break
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            host = urllib.parse.urlparse(url).netloc or url
            skill_hint = self._maybe_skill_hint(f"{host} {value}")
            return HarnessToolOutcome(
                text=f"Opened {host} in Chrome.{skill_hint}\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if act == "switch_tab":
            clean_val = value.strip()
            _, cur_title, cur_proc, _ = self._fg_fn()
            if (
                clean_val
                and cur_proc.lower() in _BROWSER_PROCESS_HINTS
                and clean_val.lower() not in {"next", "prev", "previous", "other"}
                and not clean_val.isdigit()
            ):
                needles = _CHROME_TAB_ALIASES.get(clean_val.lower(), (clean_val.lower(),))
                if any(n in cur_title.lower() for n in needles):
                    post = self._capture_fn()
                    summary = self.describe_viewport_and_apps()
                    return HarnessToolOutcome(
                        text=f"Switched Chrome tab to '{cur_title}'.\n{summary}",
                        screenshot_jpeg=post.jpeg_bytes if post else None,
                        viewport_summary=summary,
                        screenshot_width=post.width if post else 0,
                        screenshot_height=post.height if post else 0,
                    )
            if clean_val.isdigit():
                tabs = _enumerate_chrome_tabs_via_uia()
                index = int(clean_val) - 1
                if 0 <= index < len(tabs):
                    clean_val = tabs[index][1]
            if clean_val and clean_val.lower() not in {"next", "prev", "previous", "other"}:
                uia_msg = self._tab_switch_fn(clean_val)
                if uia_msg is not None:
                    time.sleep(0.20)
                    post = self._capture_fn()
                    summary = self.describe_viewport_and_apps()
                    return HarnessToolOutcome(
                        text=f"{uia_msg}\n{summary}",
                        screenshot_jpeg=post.jpeg_bytes if post else None,
                        viewport_summary=summary,
                        screenshot_width=post.width if post else 0,
                        screenshot_height=post.height if post else 0,
                    )
            if clean_val.isdigit() and 1 <= int(clean_val) <= 8:
                msg = send_desktop_hotkey(f"ctrl+{clean_val}")
                time.sleep(0.20)
                post = self._capture_fn()
                summary = self.describe_viewport_and_apps()
                return HarnessToolOutcome(
                    text=f"{msg}\n{summary}",
                    screenshot_jpeg=post.jpeg_bytes if post else None,
                    viewport_summary=summary,
                    screenshot_width=post.width if post else 0,
                    screenshot_height=post.height if post else 0,
                )
            if not use_pw and clean_val and clean_val.lower() not in {
                "next",
                "prev",
                "previous",
                "other",
            }:
                summary = self.describe_viewport_and_apps()
                return HarnessToolOutcome(
                    text=(
                        f"Could not read open Chrome tabs to match {value!r}. "
                        "Inspect the screenshot or ask the user which tab to open.\n"
                        f"{summary}"
                    ),
                    viewport_summary=summary,
                )

        if use_pw and self._mcp is not None:
            if act == "back":
                raw_out = self._mcp.call_tool("browser_navigate_back", {})
                if "MCP tool error:" in raw_out:
                    raw_out = self._mcp.call_tool("browser_press_key", {"key": "Alt+ArrowLeft"})
            elif act == "forward":
                raw_out = self._mcp.call_tool("browser_press_key", {"key": "Alt+ArrowRight"})
            elif act in {"refresh", "reload"}:
                raw_out = self._mcp.call_tool("browser_press_key", {"key": "F5"})
            elif act == "new_tab":
                raw_out = self._mcp.call_tool("browser_tabs", {"action": "new"})
            elif act == "close_tab":
                raw_out = self._mcp.call_tool("browser_tabs", {"action": "close"})
            elif act == "switch_tab":
                listed = self._mcp.call_tool("browser_tabs", {"action": "list"})
                idx = self._resolve_tab_index(listed, value)
                if idx is None:
                    return HarnessToolOutcome(text=f"Could not find tab matching {value!r}.")
                raw_out = self._mcp.call_tool("browser_tabs", {"action": "select", "index": idx})
            else:
                return HarnessToolOutcome(text=f"Unknown browser_action '{raw_action}'.")
            blocker = self.detect_captcha(raw_out)
            if blocker:
                return HarnessToolOutcome(text=blocker, blocked_captcha=True)
            time.sleep(0.35)
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            return HarnessToolOutcome(
                text=f"Completed browser {act}.",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
                screenshot_width=post.width if post else 0,
                screenshot_height=post.height if post else 0,
            )

        if act == "switch_tab" and value.strip().lower() in {"prev", "previous"}:
            hk: str | None = "ctrl+shift+tab"
        else:
            hotkey_map = {
                "back": "alt+left",
                "forward": "alt+right",
                "refresh": "f5",
                "reload": "f5",
                "new_tab": "ctrl+t",
                "close_tab": "ctrl+w",
                "switch_tab": "ctrl+tab",
            }
            hk = hotkey_map.get(act)
        if hk is None:
            return HarnessToolOutcome(text=f"Unknown browser_action '{raw_action}'.")
        msg = send_desktop_hotkey(hk)
        time.sleep(0.22)
        post = self._capture_fn()
        summary = self.describe_viewport_and_apps()
        return HarnessToolOutcome(
            text=msg,
            screenshot_jpeg=post.jpeg_bytes if post else None,
            viewport_summary=summary,
            screenshot_width=post.width if post else 0,
            screenshot_height=post.height if post else 0,
        )

    @staticmethod
    def _resolve_tab_index(listed: str, value: str) -> int | None:
        tabs: list[tuple[int, str, bool]] = []
        for ln in listed.splitlines():
            m = re.match(r"^\s*(?:[-*]\s*)?(\d+)\s*:\s*(.*)$", ln)
            if not m:
                continue
            rest = m.group(2).strip()
            tabs.append((int(m.group(1)), rest.lower(), "(current)" in rest.lower()))
        if not tabs:
            return None
        cur = next((i for i, t in enumerate(tabs) if t[2]), 0)
        low = value.strip().lower()
        if low in {"", "next", "other"}:
            return tabs[(cur + 1) % len(tabs)][0]
        if low in {"prev", "previous"}:
            return tabs[(cur - 1) % len(tabs)][0]
        if low.isdigit():
            idx = int(low) - 1
            if 0 <= idx < len(tabs):
                return tabs[idx][0]
        match = next((t for t in tabs if low in t[1]), None)
        return match[0] if match else None

    def _app_target_from_prompt(self) -> str:
        """Prefer the app the user named over whatever happens to be foreground."""
        low = self._last_user_prompt.lower()
        for word, target in _PROMPT_APP_HINTS:
            if re.search(rf"\b{re.escape(word)}\b", low):
                return target
        return ""

    def _handle_fill_from_vault(self, params: dict[str, Any]) -> HarnessToolOutcome:
        """Resolve a vault token locally and type it without exposing the value."""
        key = str(params.get("vault_key") or "").strip()
        label = str(params.get("label") or "").strip()
        if self._vault is None:
            return HarnessToolOutcome(text="PII vault is not available in this session.")
        try:
            if not self._vault.is_unlocked:
                self._vault.unlock()
            value = self._vault.resolve(key, confirmed=bool(params.get("confirm", False)))
        except Exception as exc:
            return HarnessToolOutcome(text=f"Could not read the PII vault: {exc}")
        if value is None:
            return HarnessToolOutcome(
                text=(
                    f"Vault value {key!r} was not used (missing, locked, or not confirmed). "
                    "Ask the user before filling sensitive fields."
                )
            )
        type_args: dict[str, Any] = {
            "text": value,
            "press_enter": bool(params.get("press_enter", False)),
            "clear_first": False,
        }
        if label:
            type_args["label"] = label
        outcome = self._execute_tool_inner("type_text", type_args)
        return HarnessToolOutcome(
            text=outcome.text.replace(value, f"vault:{key}"),
            screenshot_jpeg=outcome.screenshot_jpeg,
            viewport_summary=outcome.viewport_summary,
            blocked_captcha=outcome.blocked_captcha,
            screenshot_width=outcome.screenshot_width,
            screenshot_height=outcome.screenshot_height,
        )

    def _handle_task_tool(self, name: str, params: dict[str, Any]) -> HarnessToolOutcome:
        """Delegate background-task tools to the TaskManager, when configured."""
        manager = self._task_manager
        if manager is None:
            return HarnessToolOutcome(
                text=(
                    "The background task runner is not available in this session "
                    "(no planner configured)."
                )
            )
        if name == "start_task":
            return HarnessToolOutcome(text=manager.start(str(params.get("goal") or "")))
        if name == "task_status":
            return HarnessToolOutcome(text=manager.status())
        if name == "resume_task":
            return HarnessToolOutcome(text=manager.resume(str(params.get("answer") or "")))
        if name == "nudge_task":
            msg = manager.nudge(str(params.get("feedback") or ""))
            if msg.startswith("Queued observation"):
                return HarnessToolOutcome(
                    text=(
                        f"{msg} Continue watching quietly unless blocked or finished."
                    )
                )
            return HarnessToolOutcome(text=msg)
        return HarnessToolOutcome(text=manager.cancel())

    def _handle_window_control(
        self, raw_action: str, app_name: str, *, force: bool = False
    ) -> HarnessToolOutcome:
        act = raw_action.strip().lower().replace("-", "_").replace(" ", "_")
        target = app_name.strip()
        if act == "close" and (
            not target or target.lower() in {"active", "this", "current", "window"}
        ):
            target = self._app_target_from_prompt()
            if not target:
                _, _, fg_proc, _ = self._fg_fn()
                if fg_proc:
                    target = fg_proc.removesuffix(".exe")
        if act == "list_open":
            return HarnessToolOutcome(text=self.describe_viewport_and_apps())
        if act == "open":
            if target.lower() in {"chrome", "browser", "google chrome"}:
                if focus_window_reliable("chrome"):
                    res = "Focused your open Chrome window."
                elif self._mcp and self._mcp.playwright_enabled:
                    return self._handle_browser_action("open_url", "https://www.google.com")
                else:
                    res = open_desktop_app("chrome")
            else:
                res = open_desktop_app(target or "notepad")
        elif act == "switch":
            hwnd = focus_window_reliable(target) if target else 0
            res = (
                f"Switched to {target}."
                if hwnd
                else f"Could not find open window matching {target!r}."
            )
        elif act == "close":
            close_target = target or "active"
            app_key = close_target.strip().lower()
            now_mono = time.monotonic()
            pending_ts = self._pending_force_close.get(app_key)
            has_pending = pending_ts is not None and (now_mono - pending_ts) <= 120.0
            confirmed_discard = bool(_FORCE_CLOSE_CONFIRM_RE.search(self._last_user_prompt))
            confirmed_pending = has_pending and bool(
                _AFFIRMATIVE_REPLY_RE.match(self._last_user_prompt)
            )
            allow_force = bool(force) and (confirmed_discard or confirmed_pending)

            if (
                close_target.lower() in {"chrome", "browser", "google chrome"}
                and self._mcp is not None
                and self._mcp.playwright_active
            ):
                self._mcp.call_tool("browser_close", {})
            if close_target.lower() in {"chrome", "browser", "google chrome"}:
                if sys.platform == "win32" and not list_matching_windows("chrome"):
                    self._pending_force_close.pop(app_key, None)
                    res = "Closed Chrome."
                else:
                    res = close_desktop_app("chrome", force=allow_force)
            else:
                res = close_desktop_app(close_target, force=allow_force)

            if "still open" in res.lower():
                self._pending_force_close[app_key] = now_mono
            else:
                self._pending_force_close.pop(app_key, None)
        elif act in {
            "maximize",
            "minimize",
            "restore",
            "fullscreen",
            "snap_left",
            "snap_right",
            "shrink",
        }:
            res = control_desktop_window(target, act)
        else:
            return HarnessToolOutcome(text=f"Unknown window_control action '{raw_action}'.")

        time.sleep(0.22)
        post = self._capture_fn()
        summary = self.describe_viewport_and_apps()
        return HarnessToolOutcome(
            text=f"{res}\n{summary}",
            screenshot_jpeg=post.jpeg_bytes if post else None,
            viewport_summary=summary,
            screenshot_width=post.width if post else 0,
            screenshot_height=post.height if post else 0,
        )

class HarnessStepExecutor:
    """Runs task-loop steps through FifiHarness and returns verified evidence."""

    def __init__(self, harness: FifiHarness) -> None:
        self._harness = harness

    def execute(self, step: ActionStep) -> StepEvidence:
        """Execute one step and report whether the outcome looks verified."""
        started = time.monotonic()
        required_foreground = step.required_foreground.strip()
        if required_foreground:
            foreground = self._harness.foreground_process_name().lower()
            if required_foreground.lower() not in foreground:
                focus_outcome = self._harness.execute_tool(
                    "window_control",
                    {"action": "open", "app_name": required_foreground},
                )
                foreground = self._harness.foreground_process_name().lower()
                if (
                    _looks_like_failure(focus_outcome.text)
                    or required_foreground.lower() not in foreground
                ):
                    return StepEvidence(
                        step=step,
                        ok=False,
                        output=(
                            f"[VERIFY: {required_foreground} was not in the foreground "
                            "before the planned action; action not executed.]"
                        ),
                        world_summary=self._harness.world_summary(),
                        screenshot_jpeg=focus_outcome.screenshot_jpeg,
                        screenshot_width=focus_outcome.screenshot_width,
                        screenshot_height=focus_outcome.screenshot_height,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 1),
                    )
        outcome = self._harness.execute_tool(step.tool, dict(step.args))
        return StepEvidence(
            step=step,
            ok=not _looks_like_failure(outcome.text),
            output=outcome.text,
            world_summary=self._harness.world_summary(),
            screenshot_jpeg=outcome.screenshot_jpeg,
            screenshot_width=outcome.screenshot_width,
            screenshot_height=outcome.screenshot_height,
            duration_ms=round((time.monotonic() - started) * 1000.0, 1),
        )
