"""Lightweight Project Astra desktop viewport capture and universal OS/browser action harness."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import ctypes.wintypes
import io
import json
import re
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import httpx
import numpy as np
from PIL import Image, ImageGrab

from fifi.audio.speaker import WindowsAudioMeter
from fifi.config import SafetyConfig
from fifi.providers.base import ToolDefinition

if TYPE_CHECKING:
    from fifi.core.memory import UserMemoryStore
    from fifi.core.notes import NoteManager
from fifi.tools.apps import close_desktop_app, open_desktop_app
from fifi.tools.desktop_harness import (
    _dpi_aware_context,
    control_desktop_window,
    execute_calculator_via_uia,
    focus_window_reliable,
    send_desktop_hotkey,
)
from fifi.tools.mcp_bridge import MCPToolBridge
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
    """Result returned by AstraHarness back to Gemini Live with optional fresh visual."""

    text: str
    screenshot_jpeg: bytes | None = None
    viewport_summary: str = ""
    blocked_captcha: bool = False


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
            user32.SetCursorPos(int(px), int(py))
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
    """Press, smoothly drag across screen coordinates, and release left button."""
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
            user32.SetCursorPos(int(sx), int(sy))
            time.sleep(0.05)
            down = _INP(type=0, u=_U(mi=_MI(0, 0, 0, _MOUSEEVENTF_LEFTDOWN, 0, 0)))
            if int(user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INP))) != 1:
                return False
            time.sleep(0.04)
            steps = 16
            prev_x, prev_y = int(sx), int(sy)
            for step in range(1, steps + 1):
                cur_x = round(sx + (ex - sx) * (step / steps))
                cur_y = round(sy + (ey - sy) * (step / steps))
                dx = cur_x - prev_x
                dy = cur_y - prev_y
                if dx or dy:
                    mv = _INP(type=0, u=_U(mi=_MI(dx, dy, 0, _MOUSEEVENTF_MOVE, 0, 0)))
                    user32.SendInput(1, ctypes.byref(mv), ctypes.sizeof(_INP))
                    user32.SetCursorPos(cur_x, cur_y)
                prev_x, prev_y = cur_x, cur_y
                time.sleep(0.012)
            time.sleep(0.04)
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
            if not title or title in {"Fifi", "Program Manager", "Settings"}:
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
_FLASH_COOLDOWN_UNTIL: dict[str, float] = {}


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


def _find_uia_target_norm_xy(
    hwnd: int,
    label: str,
    bounds: tuple[int, int, int, int],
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
    needles = _UIA_MATCH_ALIASES.get(clean_lbl, (clean_lbl,))
    allowed_types = {
        "EditControl",
        "ComboBoxControl",
        "ButtonControl",
        "MenuItemControl",
        "HyperlinkControl",
        "DocumentControl",
    }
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
                    elif any(re.search(rf"\b{re.escape(n)}\b", cname) for n in needles if n):
                        rank = 1
                    elif any(n in cname for n in needles if len(n) >= 4):
                        rank = 2
                    if rank is not None:
                        with contextlib.suppress(Exception):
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
                                    if ctype in {"EditControl", "ComboBoxControl"} and rank == 0:
                                        return nx, ny
                                    if best is None or rank < best[0]:
                                        best = (rank, (nx, ny))
                if depth < 14:
                    with contextlib.suppress(Exception):
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
            return best[1] if best is not None else None
    except Exception:
        return None


def refine_click_target_via_flash(
    jpeg_bytes: bytes,
    label: str,
    hint_xy: tuple[int, int],
    *,
    api_key: str,
    model_id: str = "gemini-3.6-flash",
    client: httpx.Client | None = None,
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
                    _FLASH_COOLDOWN_UNTIL[cand] = time.monotonic() + 60.0
                    continue
                if resp.status_code != 200:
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
            except Exception:
                _FLASH_COOLDOWN_UNTIL[cand] = time.monotonic() + 25.0
                continue
        return None
    finally:
        if own_client:
            http.close()


def _switch_chrome_tab_via_uia(
    query: str,
    click_fn: Callable[[int, int, str, int], bool],
) -> str | None:
    """Switch directly to a named Chrome tab via shallow Windows UIA TabItem lookup."""
    if sys.platform != "win32":
        return None
    hwnd = focus_window_reliable("chrome")
    if not hwnd:
        return None
    raw_q = query.strip().lower()
    if raw_q in {"", "next", "prev", "previous", "other"} or raw_q.isdigit():
        return None

    alias_terms: dict[str, tuple[str, ...]] = {
        "gmail": ("gmail", "inbox", "mail"),
        "inbox": ("inbox", "gmail", "mail"),
        "mail": ("gmail", "inbox", "mail"),
        "yt": ("youtube",),
        "youtube": ("youtube",),
        "ai studio": ("ai studio", "aistudio"),
    }
    needles = alias_terms.get(raw_q, (raw_q,))
    try:
        import uiautomation as auto

        tabs: list[tuple[str, Any]] = []
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return None
            queue_nodes: list[tuple[Any, int]] = [(root, 0)]
            visited = 0
            while queue_nodes and visited < 180:
                node, depth = queue_nodes.pop(0)
                visited += 1
                ctype = str(getattr(node, "ControlTypeName", "") or "")
                cname = str(getattr(node, "Name", "") or "").strip()
                if ctype == "TabItemControl" and cname:
                    tabs.append((cname, node))
                elif depth < 6 and ctype not in {"DocumentControl", "CustomControl"}:
                    with contextlib.suppress(Exception):
                        for child in node.GetChildren():
                            queue_nodes.append((child, depth + 1))

            if not tabs:
                return None
            for tab_name, tab_node in tabs:
                low_name = tab_name.lower()
                if any(n in low_name for n in needles):
                    with contextlib.suppress(Exception):
                        sel = tab_node.GetSelectionItemPattern()
                        if sel is not None:
                            sel.Select()
                            return f"Switched Chrome tab to '{tab_name}'."
                    with contextlib.suppress(Exception):
                        rc = tab_node.BoundingRectangle
                        if rc and rc.width() > 4 and rc.height() > 4:
                            cx = int((rc.left + rc.right) // 2)
                            cy = int((rc.top + rc.bottom) // 2)
                            if click_fn(cx, cy, "left", 1):
                                return f"Switched Chrome tab to '{tab_name}'."
            titles = ", ".join(t[0][:36] for t in tabs[:7])
            return f"No open Chrome tab matched {query!r}. Open tabs: {titles}."
    except Exception:
        return None


def astra_tool_definitions() -> list[ToolDefinition]:
    """Return the lean universal Astra toolset (vision-grounded desktop + browser control)."""
    return [
        ToolDefinition(
            name="inspect_screen",
            description=(
                "Capture a fresh screenshot of what is currently visible on screen along with "
                "the active window title and open background windows."
            ),
            parameters={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="click_screen",
            description=(
                "Click visibly rendered content on screen at normalized [0..1000] coordinates "
                "(x=0 left..1000 right, y=0 top..1000 bottom)."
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
                },
                "required": ["x", "y", "label"],
            },
        ),
        ToolDefinition(
            name="drag_screen",
            description=(
                "Click and drag from [start_x, start_y] to [end_x, end_y] (0..1000) OR draw "
                "multiple Paint strokes in ONE call using `path='x1,y1->x2,y2; x3,y3->x4,y4'`."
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
                },
                "required": ["text"],
            },
        ),
        ToolDefinition(
            name="press_hotkey",
            description=(
                "Send a keyboard shortcut: ctrl+z (undo mistake), ctrl+a, ctrl+t, "
                "ctrl+w, alt+tab, f11, esc."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "keys": {"type": "string", "description": "Plus-separated shortcut keys"},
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
                "PREFERRED way to control Chrome: open_url (top-level sites like youtube.com or "
                "gmail.com — NEVER guess deep /watch?v= video URLs; use click_screen on visible "
                "videos!), search_youtube, search_web, back, forward, refresh, new_tab, close_tab, "
                "switch_tab (finds tab by name like 'Gmail' or 'Inbox')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "open_url, search_youtube, search_web, back, forward, refresh, "
                            "new_tab, close_tab, or switch_tab"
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
                "Save preferences or structured Notepad notes only when explicitly asked."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "remember, rule, forget, note_start, note_add, note_stop",
                    },
                    "key": {"type": "string", "description": "Preference key or topic"},
                    "value": {"type": "string", "description": "Value, rule, or note thought"},
                },
                "required": ["action"],
            },
        ),
    ]


class AstraHarness:
    """Executes clean vision-grounded Windows desktop, browser, media, and memory tools."""

    def __init__(
        self,
        *,
        mcp_bridge: MCPToolBridge | None = None,
        safety: SafetyConfig | None = None,
        memory: UserMemoryStore | None = None,
        notes: NoteManager | None = None,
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
    ) -> None:
        self._mcp = mcp_bridge
        self._safety = safety or SafetyConfig()
        self._memory = memory
        self._notes = notes
        self._audio_meter = audio_meter or WindowsAudioMeter()
        self._search_engine = search_engine
        self._capture_fn = capture_fn or (
            lambda: capture_viewport_screenshot(max_width=960, quality=68)
        )
        self._fg_fn = fg_fn
        self._windows_fn = windows_fn
        self._click_fn = click_fn or (
            lambda px, py, btn, cnt: _perform_win32_mouse_click(px, py, button=btn, clicks=cnt)
        )
        self._drag_fn = drag_fn or _perform_win32_mouse_drag
        self._scroll_fn = scroll_fn or (
            lambda px, py, dr, amt: _perform_win32_scroll(px, py, direction=dr, amount=amt)
        )
        self._http_client: httpx.Client | None = (
            httpx.Client(timeout=6.5)
            if live_api_key and vision_refine_fn is None
            else None
        )
        if vision_refine_fn is not None:
            self._vision_refine_fn: Callable[
                [bytes, str, tuple[int, int]], tuple[int, int] | None
            ] | None = vision_refine_fn
        elif live_api_key and self._http_client is not None:
            http_ref = self._http_client
            self._vision_refine_fn = (
                lambda jpg, lbl, hint: refine_click_target_via_flash(
                    jpg,
                    lbl,
                    hint,
                    api_key=live_api_key,
                    model_id=vision_model,
                    client=http_ref,
                )
            )
        else:
            self._vision_refine_fn = None
        self._tab_switch_fn = tab_switch_fn or (
            lambda q: _switch_chrome_tab_via_uia(q, self._click_fn)
        )
        self._uia_target_fn = uia_target_fn or _find_uia_target_norm_xy
        self._focus_label_fn = focus_label_fn or _get_focused_uia_label
        self._own_hwnds: set[int] = set()
        self._turn_seq = 0
        self._last_user_prompt = ""
        self._turn_scroll_counts: dict[str, int] = {}
        self._last_live_jpeg: bytes | None = None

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
        if prompt.strip():
            self._last_user_prompt = prompt.strip()

    def capture_screen(self) -> ViewportCapture | None:
        return self._capture_fn()

    def describe_viewport_and_apps(self) -> str:
        """Strictly distinguish active viewport window vs open background windows."""
        _hwnd, fg_title, fg_proc, _rect = self._fg_fn()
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

    def _ground_target_xy(
        self,
        fg_hwnd: int,
        pre: ViewportCapture | None,
        label: str,
        hint_xy: tuple[int, int],
        *,
        flash_label: str | None = None,
        allow_flash: bool = True,
    ) -> tuple[tuple[int, int] | None, str]:
        """Resolve normalized [0..1000] target via zero-quota Windows UIA, then Flash."""
        if not label.strip():
            return None, ""
        bounds = (
            (pre.origin_x, pre.origin_y, pre.width, pre.height)
            if pre is not None
            else get_virtual_screen_bounds()
        )
        uia_xy = self._uia_target_fn(fg_hwnd, label, bounds)
        if uia_xy is not None:
            return uia_xy, "UIA"
        if allow_flash and self._vision_refine_fn is not None and pre is not None:
            flash_xy = self._vision_refine_fn(
                pre.jpeg_bytes,
                flash_label or label,
                hint_xy,
            )
            if flash_xy is not None:
                return flash_xy, "Flash"
        return None, ""

    def execute_tool(self, name: str, args: dict[str, Any] | None = None) -> HarnessToolOutcome:
        """Run one structured Astra tool call and attach fresh verification state."""
        params = dict(args or {})
        if name == "inspect_screen":
            cap = self._capture_fn()
            return HarnessToolOutcome(
                text=self.describe_viewport_and_apps(),
                screenshot_jpeg=cap.jpeg_bytes if cap else None,
                viewport_summary=self.describe_viewport_and_apps(),
            )

        if name == "click_screen":
            label = str(params.get("label") or "").strip()
            low_lbl = label.lower()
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
            fg_before = self._fg_fn()[0]
            px, py, pre = self._safe_click_bounds(x_val, y_val)
            ok = self._click_fn(px, py, btn, clicks)
            time.sleep(0.22)
            post = self._capture_fn()
            fg_after = self._fg_fn()[0]

            # Self-healing click refinement when initial coordinates left screen unchanged.
            refined_xy: tuple[int, int] | None = None
            diff = jpegs_mean_diff(
                pre.jpeg_bytes if pre else None,
                post.jpeg_bytes if post else None,
            )
            if (
                ok
                and btn == "left"
                and clicks == 1
                and label
                and fg_before == fg_after
                and diff < 1.1
            ):
                refined_xy, _via = self._ground_target_xy(
                    fg_before,
                    pre,
                    label,
                    (round(x_val), round(y_val)),
                )
                if refined_xy is not None and (
                    abs(refined_xy[0] - x_val) >= 12 or abs(refined_xy[1] - y_val) >= 12
                ):
                    rpx, rpy, _ = self._safe_click_bounds(
                        refined_xy[0], refined_xy[1], cached_cap=pre
                    )
                    ok = self._click_fn(rpx, rpy, btn, clicks)
                    time.sleep(0.24)
                    post = self._capture_fn()
                    fg_after = self._fg_fn()[0]
                    diff = jpegs_mean_diff(
                        pre.jpeg_bytes if pre else None,
                        post.jpeg_bytes if post else None,
                    )

            summary = self.describe_viewport_and_apps()
            warn_note = ""
            if ok and fg_before == fg_after and diff < 1.1:
                warn_note = (
                    "\n[WARN: Screen pixels look unchanged after click — target likely missed. "
                    "Do NOT claim it succeeded; check screenshot or use a shortcut.]"
                )
            at_lbl = (
                f" (refined to {refined_xy})"
                if refined_xy is not None and diff >= 1.1
                else ""
            )
            msg = (
                f"Clicked {label or f'({int(x_val)}, {int(y_val)})'}{at_lbl}."
                if ok
                else f"Failed to click {label or 'screen coordinates'}."
            )
            return HarnessToolOutcome(
                text=f"{msg}{warn_note}\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
            )

        if name == "drag_screen":
            lbl = str(params.get("label") or "drag").strip()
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
            for (raw_sx, raw_sy), (raw_ex, raw_ey) in segments[:12]:
                sx, sy, _ = self._safe_click_bounds(raw_sx, raw_sy)
                ex, ey, _ = self._safe_click_bounds(raw_ex, raw_ey)
                if not self._drag_fn(sx, sy, ex, ey):
                    ok = False
                if len(segments) > 1:
                    time.sleep(0.04)
            time.sleep(0.20)
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            msg = f"Dragged {lbl} ({len(segments)} stroke(s))." if ok else f"Failed drag {lbl}."
            return HarnessToolOutcome(
                text=f"{msg}\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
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
                    )
                self._turn_scroll_counts[direction] = done_count + 1
            px, py, _pre = self._safe_click_bounds(x_val, y_val)
            ok = self._scroll_fn(px, py, direction, amount)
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
                    )
                    if refined_field_xy is not None:
                        tx, ty = float(refined_field_xy[0]), float(refined_field_xy[1])
                used_xy = (round(tx), round(ty))
                px, py, _ = self._safe_click_bounds(tx, ty, cached_cap=pre)
                self._click_fn(px, py, "left", 1)
                time.sleep(0.08)

            focused_now = self._focus_label_fn().strip()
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
                )

            if clear_first:
                send_desktop_hotkey("ctrl+a")
                time.sleep(0.04)
                send_hotkey(0x08)  # VK_BACK
                time.sleep(0.04)
            ok = send_unicode_text(text, press_enter=press_enter) if text else True
            time.sleep(0.26)
            post = self._capture_fn()
            fg_after = self._fg_fn()[0]
            diff = jpegs_mean_diff(
                pre.jpeg_bytes if pre else None,
                post.jpeg_bytes if post else None,
            )
            summary = self.describe_viewport_and_apps()
            focus_desc = f" [focused='{focused_now}']" if focused_now else ""
            warn_note = ""
            if ok and used_xy is not None and fg_before == fg_after and diff < 0.12:
                warn_note = (
                    "\n[WARN: Screen pixels look unchanged after typing — no editable field "
                    "was focused! Re-check target coordinates before claiming it succeeded.]"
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
            return HarnessToolOutcome(
                text=(
                    f"{action_desc}{loc_desc}{ref_desc}{focus_desc}.{warn_note}\n{summary}"
                    if ok
                    else "Failed typing into active window."
                ),
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
            )

        if name == "press_hotkey":
            keys = str(params.get("keys") or "").strip()
            msg = send_desktop_hotkey(keys)
            time.sleep(0.30)
            post = self._capture_fn()
            return HarnessToolOutcome(
                text=msg,
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=self.describe_viewport_and_apps(),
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

    def _handle_browser_action(self, raw_action: str, value: str) -> HarnessToolOutcome:
        act = raw_action.strip().lower().replace("-", "_").replace(" ", "_")
        use_pw = self._mcp is not None and self._mcp.playwright_enabled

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
                )
            _hwnd, fg_title, fg_proc, _ = self._fg_fn()
            focused_hwnd = focus_window_reliable("chrome")
            if not focused_hwnd:
                open_desktop_app("chrome")
                time.sleep(0.85)
                focus_window_reliable("chrome")
            elif "new tab" not in fg_title.lower() and (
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
            time.sleep(0.08)
            send_desktop_hotkey("ctrl+l")
            time.sleep(0.06)
            send_unicode_text(url, press_enter=True)
            time.sleep(0.55)
            post = self._capture_fn()
            summary = self.describe_viewport_and_apps()
            host = urllib.parse.urlparse(url).netloc or url
            return HarnessToolOutcome(
                text=f"Opened {host} in Chrome.\n{summary}",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=summary,
            )

        if act == "switch_tab":
            if value.strip():
                uia_msg = self._tab_switch_fn(value)
                if uia_msg is not None:
                    time.sleep(0.20)
                    post = self._capture_fn()
                    return HarnessToolOutcome(
                        text=f"{uia_msg}\n{self.describe_viewport_and_apps()}",
                        screenshot_jpeg=post.jpeg_bytes if post else None,
                        viewport_summary=self.describe_viewport_and_apps(),
                    )
            if value.strip().isdigit() and 1 <= int(value.strip()) <= 8:
                msg = send_desktop_hotkey(f"ctrl+{value.strip()}")
                time.sleep(0.20)
                post = self._capture_fn()
                return HarnessToolOutcome(
                    text=f"{msg}\n{self.describe_viewport_and_apps()}",
                    screenshot_jpeg=post.jpeg_bytes if post else None,
                    viewport_summary=self.describe_viewport_and_apps(),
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
            return HarnessToolOutcome(
                text=f"Completed browser {act}.",
                screenshot_jpeg=post.jpeg_bytes if post else None,
                viewport_summary=self.describe_viewport_and_apps(),
            )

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
        return HarnessToolOutcome(
            text=msg,
            screenshot_jpeg=post.jpeg_bytes if post else None,
            viewport_summary=self.describe_viewport_and_apps(),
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

    def _handle_window_control(
        self, raw_action: str, app_name: str, *, force: bool = False
    ) -> HarnessToolOutcome:
        act = raw_action.strip().lower().replace("-", "_").replace(" ", "_")
        target = app_name.strip()
        if act == "close" and (
            not target or target.lower() in {"active", "this", "current", "window"}
        ):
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
            if (
                target.lower() in {"chrome", "browser"}
                and self._mcp
                and self._mcp.playwright_enabled
            ):
                self._mcp.call_tool("browser_close", {})
                res = "Closed Chrome."
            else:
                res = close_desktop_app(target or "active", force=force)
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
        return HarnessToolOutcome(
            text=f"{res}\n{self.describe_viewport_and_apps()}",
            screenshot_jpeg=post.jpeg_bytes if post else None,
            viewport_summary=self.describe_viewport_and_apps(),
        )
