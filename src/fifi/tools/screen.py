"""Always-on Windows foreground screen & UI Automation awareness engine (CPU-only)."""

from __future__ import annotations

import contextlib
import ctypes
import re
import sys
import threading
import time
from collections.abc import Callable
from ctypes import POINTER, Structure, byref, c_int, c_long, c_ulong, c_void_p
from dataclasses import dataclass, field
from typing import Any, Literal

_STRICT_ORDINAL_WORDS: dict[str, int] = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "7th": 7,
    "eighth": 8,
    "8th": 8,
    "ninth": 9,
    "9th": 9,
    "tenth": 10,
    "10th": 10,
}

_INDEXED_CARDINALS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"}
)

# Windows UIA interactive control type IDs -> short role labels.
_UIA_ROLE_NAMES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Link",
    50007: "ListItem",
    50011: "MenuItem",
    50013: "RadioButton",
    50019: "Tab",
    50020: "Text",
    50024: "TreeItem",
}


class _GUID(Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _RECT(Structure):
    _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]


class _MOUSEINPUT(Structure):
    _fields_ = [
        ("dx", c_long),
        ("dy", c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


_CLSID_CUI_AUTOMATION = _GUID(
    0xFF48DBA4, 0x60EF, 0x4201, (ctypes.c_ubyte * 8)(0xAA, 0x87, 0x54, 0x10, 0x3E, 0xEF, 0x59, 0x4E)
)
_IID_IUI_AUTOMATION = _GUID(
    0x30CBE57D, 0xD9D0, 0x452A, (ctypes.c_ubyte * 8)(0xAB, 0x13, 0x7A, 0xC5, 0xAC, 0x48, 0x25, 0xEE)
)
_TLS = threading.local()


@dataclass(frozen=True, slots=True)
class ScreenElement:
    """Single interactive tile, button, link, or control visible on screen."""

    index: int
    name: str
    role: str
    center_x: int = 0
    center_y: int = 0
    source: Literal["browser", "uia"] = "browser"
    href: str = ""


@dataclass(slots=True)
class ScreenSnapshot:
    """Live combined OS-window + browser DOM + UIA snapshot cached in RAM."""

    captured_at: float = 0.0
    foreground_hwnd: int = 0
    foreground_title: str = ""
    foreground_process: str = ""
    foreground_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_browser_foreground: bool = False
    open_windows: list[str] = field(default_factory=list)
    browser_url: str = ""
    browser_title: str = ""
    browser_tabs: list[str] = field(default_factory=list)
    elements: list[ScreenElement] = field(default_factory=list)
    snippet: str = ""

    def compact_summary(self, max_elements: int = 16) -> str:
        """Render a concise screen overview for system prompt injection & Q&A."""
        lines: list[str] = []
        fg_desc = self.foreground_title or self.foreground_process or "Desktop"
        if self.foreground_process:
            lines.append(f"Active Window: {fg_desc} ({self.foreground_process})")
        else:
            lines.append(f"Active Window: {fg_desc}")
        if self.open_windows:
            lines.append(f"Open Apps: {', '.join(self.open_windows[:6])}")
        if self.browser_title or self.browser_url:
            lines.append(f"Active Browser Page: {self.browser_title} ({self.browser_url})")
        if self.browser_tabs:
            tabs_fmt = ", ".join(f"[{i + 1}] {t[:36]}" for i, t in enumerate(self.browser_tabs[:6]))
            lines.append(f"Browser Tabs: {tabs_fmt}")
        if self.elements:
            items = [
                f"[{el.index}] {el.role}: {el.name[:68]}"
                for el in self.elements[:max_elements]
            ]
            lines.append("Visible Screen Items:\n" + "\n".join(items))
        elif self.snippet:
            lines.append(f"Page Snippet: {self.snippet[:260]}")
        return "\n".join(lines)


def parse_ordinal_word(text: str) -> int | None:
    """Extract an ordinal index ('2nd', 'second', 'item 3') without stealing digits like 'five'."""
    low = text.lower()
    tokens = re.findall(r"[a-z0-9]+", low)
    for idx, tok in enumerate(tokens):
        if tok in _STRICT_ORDINAL_WORDS:
            return _STRICT_ORDINAL_WORDS[tok]
        prev = tokens[idx - 1] if idx > 0 else ""
        if prev in {"number", "item", "tile", "video", "result", "song", "tab", "option", "no"}:
            if tok in _INDEXED_CARDINALS:
                return _INDEXED_CARDINALS[tok]
            if tok.isdigit():
                val = int(tok)
                if 1 <= val <= 20:
                    return val
    m_hash = re.search(r"#\s*(\d{1,2})\b", low)
    if m_hash:
        val = int(m_hash.group(1))
        if 1 <= val <= 20:
            return val
    return None


def _vtbl_call(ptr: c_void_p, slot: int, restype: Any, *argtypes: Any) -> Any:
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p)))[0]
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[slot])


def _com_release(ptr: c_void_p | None) -> None:
    if ptr and ptr.value:
        with contextlib.suppress(Exception):
            _vtbl_call(ptr, 2, c_ulong)(ptr)


def _get_thread_uia() -> tuple[Any, Any, c_void_p | None]:
    if sys.platform != "win32":
        return None, None, None
    uia = getattr(_TLS, "uia", None)
    if uia is not None and uia.value:
        return ctypes.windll.ole32, ctypes.windll.oleaut32, uia
    try:
        ole32 = ctypes.windll.ole32
        oleaut32 = ctypes.windll.oleaut32
        ole32.CoInitializeEx(None, 2)
        ptr = c_void_p()
        hr = ole32.CoCreateInstance(
            byref(_CLSID_CUI_AUTOMATION),
            None,
            1,
            byref(_IID_IUI_AUTOMATION),
            byref(ptr),
        )
        if hr == 0 and ptr.value:
            _TLS.uia = ptr
            return ole32, oleaut32, ptr
    except Exception:
        pass
    return None, None, None


def get_foreground_window_info() -> tuple[int, str, str, tuple[int, int, int, int]]:
    """Return active (hwnd, title, exe_name, rect) via Win32 user32 (<2 ms)."""
    if sys.platform != "win32":
        return 0, "", "", (0, 0, 0, 0)
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, "", "", (0, 0, 0, 0)
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value.strip()

        pid = c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, byref(pid))
        proc_name = ""
        if pid.value:
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(0x1000, False, pid.value)
            if handle:
                try:
                    pbuf = ctypes.create_unicode_buffer(512)
                    sz = c_ulong(512)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, pbuf, byref(sz)):
                        proc_name = pbuf.value.rsplit("\\", 1)[-1].lower()
                finally:
                    kernel32.CloseHandle(handle)

        rc = _RECT()
        rect = (0, 0, 0, 0)
        if user32.GetWindowRect(hwnd, byref(rc)):
            rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        return hwnd, title, proc_name, rect
    except Exception:
        return 0, "", "", (0, 0, 0, 0)


def list_visible_windows(exclude_hwnds: set[int] | None = None, limit: int = 10) -> list[str]:
    """List titles of visible non-minimized top-level desktop windows cleanly."""
    if sys.platform != "win32":
        return []
    excluded = exclude_hwnds or set()
    titles: list[str] = []
    try:
        user32 = ctypes.windll.user32

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if len(titles) >= limit:
                return False
            if hwnd in excluded or not user32.IsWindowVisible(hwnd):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0 or length > 240:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            text = buf.value.strip()
            if (
                text
                and text not in {"Program Manager", "Settings"}
                and not text.startswith("Cua.AgentCursorOverlay")
                and text not in titles
            ):
                titles.append(text)
            return True

        cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, c_void_p, c_void_p)
        user32.EnumWindows(cb_type(_enum_cb), 0)
    except Exception:
        pass
    return titles


def read_hwnd_uia_elements(hwnd: int, *, max_items: int = 64) -> list[ScreenElement]:
    """Extract visually ordered interactive UIA controls via `uiautomation` + COM fallback."""
    if sys.platform != "win32" or not hwnd:
        return []
    from fifi.tools.desktop_harness import _uia_list_elements_for_hwnd

    modern = _uia_list_elements_for_hwnd(hwnd, max_items=max_items)
    if modern:
        return [
            ScreenElement(
                index=int(item["index"]),
                name=str(item["name"]),
                role=str(item["role"]),
                center_x=int(item["x"]),
                center_y=int(item["y"]),
                source="uia",
            )
            for item in modern
        ]
    _ole32, oleaut32, uia = _get_thread_uia()
    if uia is None:
        return []

    root = c_void_p()
    cond = c_void_p()
    arr = c_void_p()
    elements: list[ScreenElement] = []
    seen_keys: set[tuple[str, str]] = set()
    try:
        hr_root = _vtbl_call(uia, 6, c_long, c_void_p, POINTER(c_void_p))(
            uia, c_void_p(hwnd), byref(root)
        )
        if hr_root != 0 or not root.value:
            return []
        hr_cond = _vtbl_call(uia, 21, c_long, POINTER(c_void_p))(uia, byref(cond))
        if hr_cond != 0 or not cond.value:
            return []
        hr_find = _vtbl_call(root, 6, c_long, c_int, c_void_p, POINTER(c_void_p))(
            root, 4, cond, byref(arr)
        )
        if hr_find != 0 or not arr.value:
            return []

        total = c_int(0)
        _vtbl_call(arr, 3, c_long, POINTER(c_int))(arr, byref(total))
        get_el = _vtbl_call(arr, 4, c_long, c_int, POINTER(c_void_p))

        raw_entries: list[tuple[int, int, int, int, str, str]] = []
        cap = min(total.value, 160)
        for i in range(cap):
            item = c_void_p()
            if get_el(arr, i, byref(item)) != 0 or not item.value:
                continue
            try:
                ct = c_int(0)
                _vtbl_call(item, 21, c_long, POINTER(c_int))(item, byref(ct))
                role = _UIA_ROLE_NAMES.get(ct.value)
                if role is None:
                    continue
                bstr = c_void_p()
                _vtbl_call(item, 23, c_long, POINTER(c_void_p))(item, byref(bstr))
                name = ""
                if bstr.value:
                    name = " ".join(ctypes.wstring_at(bstr.value).split()).strip()
                    oleaut32.SysFreeString(bstr)
                skip_names = {"System", "Minimise", "Minimize", "Maximise", "Maximize", "Close"}
                if not name or len(name) < 2 or name in skip_names:
                    continue
                rc = _RECT()
                _vtbl_call(item, 43, c_long, POINTER(_RECT))(item, byref(rc))
                w = int(rc.right - rc.left)
                h = int(rc.bottom - rc.top)
                if w < 6 or h < 6:
                    continue
                key = (role, name.lower())
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                cx = int((rc.left + rc.right) // 2)
                cy = int((rc.top + rc.bottom) // 2)
                raw_entries.append((int(rc.top), int(rc.left), cx, cy, name, role))
            finally:
                _com_release(item)

        raw_entries.sort(key=lambda e: (e[0] // 40, e[1]))
        for idx, (_t, _l, cx, cy, name, role) in enumerate(raw_entries[:max_items], 1):
            elements.append(
                ScreenElement(
                    index=idx,
                    name=name[:90],
                    role=role,
                    center_x=cx,
                    center_y=cy,
                    source="uia",
                )
            )
    except Exception:
        pass
    finally:
        _com_release(arr)
        _com_release(cond)
        _com_release(root)
    return elements


def send_mouse_wheel(direction: str = "down", ticks: int = 5) -> bool:
    """Scroll the active OS foreground window smoothly via Win32 SendInput."""
    if sys.platform != "win32":
        return False
    low = direction.strip().lower()
    if low == "top":
        return send_hotkey(0x24)  # VK_HOME
    if low == "bottom":
        return send_hotkey(0x23)  # VK_END
    delta = 120 * ticks if low == "up" else -120 * ticks
    # MOUSEEVENTF_WHEEL = 0x0800
    inp = _INPUT(type=0, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, delta & 0xFFFFFFFF, 0x0800, 0, 0)))
    return int(ctypes.windll.user32.SendInput(1, byref(inp), ctypes.sizeof(_INPUT))) == 1


def click_screen_point(x: int, y: int) -> bool:
    """Click physical screen coordinates `(x, y)` on Windows via SetCursorPos + SendInput."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        if not user32.SetCursorPos(int(x), int(y)):
            return False
        down = _INPUT(type=0, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, 0x0002, 0, 0)))
        up = _INPUT(type=0, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, 0x0004, 0, 0)))
        pair = (_INPUT * 2)(down, up)
        return int(user32.SendInput(2, pair, ctypes.sizeof(_INPUT))) == 2
    except Exception:
        return False


def focus_window_by_name(name_hint: str) -> int:
    """Restore and focus a visible window reliably (AttachThreadInput + UIA SetFocus)."""
    if sys.platform != "win32":
        return 0
    from fifi.tools.desktop_harness import focus_window_reliable

    hwnd = focus_window_reliable(name_hint)
    if hwnd:
        return hwnd
    needle = name_hint.strip().lower()
    if not needle:
        return 0
    aliases = {"calc": "calculator", "vscode": "visual studio code"}
    needle = aliases.get(needle, needle)
    matched_hwnd = 0
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        def _cb(hwnd: int, _lp: int) -> bool:
            nonlocal matched_hwnd
            if not user32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            title = buf.value.strip().lower()
            proc_name = ""
            pid = c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, byref(pid))
            if pid.value:
                handle = kernel32.OpenProcess(0x1000, False, pid.value)
                if handle:
                    try:
                        pbuf = ctypes.create_unicode_buffer(512)
                        sz = c_ulong(512)
                        if kernel32.QueryFullProcessImageNameW(handle, 0, pbuf, byref(sz)):
                            proc_name = pbuf.value.rsplit("\\", 1)[-1].lower()
                    finally:
                        kernel32.CloseHandle(handle)
            if needle in title or needle in proc_name:
                matched_hwnd = hwnd
                return False
            return True

        cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, c_void_p, c_void_p)
        user32.EnumWindows(cb_type(_cb), 0)
        if matched_hwnd:
            user32.ShowWindow(matched_hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(matched_hwnd)
            return matched_hwnd
    except Exception:
        return 0
    return 0


def send_unicode_text(text: str, *, press_enter: bool = False) -> bool:
    """Type Unicode characters into the foreground Windows application via SendInput."""
    if sys.platform != "win32" or not text:
        return False
    try:
        user32 = ctypes.windll.user32
        for ch in text:
            code = ord(ch)
            down = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, 0x0004, 0, 0)))
            up = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(0, code, 0x0006, 0, 0)))
            pair = (_INPUT * 2)(down, up)
            if int(user32.SendInput(2, pair, ctypes.sizeof(_INPUT))) != 2:
                return False
            time.sleep(0.015)
        if press_enter:
            time.sleep(0.06)
            return bool(send_hotkey(0x0D))
        return True
    except Exception:
        return False


_EXTENDED_VIRTUAL_KEYS: frozenset[int] = frozenset(
    {
        0x21,
        0x22,
        0x23,
        0x24,
        0x25,
        0x26,
        0x27,
        0x28,
        0x2D,
        0x2E,
        0x5B,
        0x5C,
        0x5D,
        0x6F,
    }
)


def send_hotkey(*vk_codes: int) -> bool:
    """Press and release a Win32 virtual-key chord with hardware scan & extended flags."""
    if sys.platform != "win32" or not vk_codes:
        return False
    try:
        user32 = ctypes.windll.user32
        events: list[_INPUT] = []
        for vk in vk_codes:
            scan = int(user32.MapVirtualKeyW(vk, 0))
            ext = 0x0001 if vk in _EXTENDED_VIRTUAL_KEYS else 0
            events.append(_INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(vk, scan, ext, 0, 0))))
        for vk in reversed(vk_codes):
            scan = int(user32.MapVirtualKeyW(vk, 0))
            ext = 0x0001 if vk in _EXTENDED_VIRTUAL_KEYS else 0
            events.append(
                _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(vk, scan, ext | 0x0002, 0, 0)))
            )
        arr = (_INPUT * len(events))(*events)
        return int(user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT))) == len(events)
    except Exception:
        return False


_CALC_UIA_BUTTONS: dict[str, str] = {
    "0": "Zero",
    "1": "One",
    "2": "Two",
    "3": "Three",
    "4": "Four",
    "5": "Five",
    "6": "Six",
    "7": "Seven",
    "8": "Eight",
    "9": "Nine",
    ".": "Decimal separator",
    "+": "Plus",
    "-": "Minus",
    "*": "Multiply",
    "/": "Divide",
    "=": "Equals",
}

_CALC_VK_CODES: dict[str, int] = {
    "0": 0x30,
    "1": 0x31,
    "2": 0x32,
    "3": 0x33,
    "4": 0x34,
    "5": 0x35,
    "6": 0x36,
    "7": 0x37,
    "8": 0x38,
    "9": 0x39,
    ".": 0x6E,  # VK_DECIMAL
    "+": 0x6B,  # VK_ADD
    "-": 0x6D,  # VK_SUBTRACT
    "*": 0x6A,  # VK_MULTIPLY
    "/": 0x6F,  # VK_DIVIDE
    "=": 0x0D,  # VK_RETURN
}


def send_vk_sequence(key_sequence: str) -> bool:
    """Press Calculator/app virtual keys (numpad operators + digits + Enter) reliably."""
    if sys.platform != "win32" or not key_sequence:
        return False
    try:
        sent_any = False
        for ch in key_sequence:
            vk = _CALC_VK_CODES.get(ch)
            if vk is None:
                continue
            send_hotkey(vk)
            sent_any = True
            time.sleep(0.04)
        return sent_any
    except Exception:
        return False


class ScreenAwarenessEngine:
    """Continuously tracks active window, browser DOM tiles, and UIA controls in RAM."""

    def __init__(
        self,
        browser_reader: Callable[[], dict[str, Any]] | None = None,
        *,
        poll_interval_sec: float = 0.9,
        fg_fn: Callable[
            [], tuple[int, str, str, tuple[int, int, int, int]]
        ] = get_foreground_window_info,
        windows_fn: Callable[[set[int] | None, int], list[str]] = list_visible_windows,
        uia_fn: Callable[[int], list[ScreenElement]] = read_hwnd_uia_elements,
    ) -> None:
        self._browser_reader = browser_reader
        self._poll_interval = max(0.3, poll_interval_sec)
        self._fg_fn = fg_fn
        self._windows_fn = windows_fn
        self._uia_fn = uia_fn

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._own_hwnds: set[int] = set()
        self._snapshot = ScreenSnapshot()

    def register_own_hwnd(self, hwnd: int) -> None:
        """Exclude Fifi's own overlay HWND from foreground tracking and automation."""
        if hwnd:
            with self._lock:
                self._own_hwnds.add(hwnd)

    def start(self) -> None:
        """Start low-overhead background screen indexing (<1% CPU, 0% GPU)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="fifi-screen-ctx",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop background screen indexing."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def latest(self) -> ScreenSnapshot:
        """Return the most recent cached ScreenSnapshot immediately (0 ms)."""
        with self._lock:
            return self._snapshot

    def refresh_now(self, *, force_uia: bool = False) -> ScreenSnapshot:
        """Refresh active foreground window, browser tiles, and UIA controls immediately."""
        with self._lock:
            own = set(self._own_hwnds)
            prev = self._snapshot

        hwnd, title, proc, rect = self._fg_fn()
        if hwnd in own:
            # Never lose context of the user's real target window when Fifi's HUD is hovered.
            hwnd = prev.foreground_hwnd
            title = prev.foreground_title
            proc = prev.foreground_process
            rect = prev.foreground_rect

        is_browser = proc in _BROWSER_PROCESSES
        open_wins = self._windows_fn(own, 8)

        b_url = ""
        b_title = ""
        b_tabs: list[str] = []
        b_snippet = ""
        elements: list[ScreenElement] = []

        if self._browser_reader is not None:
            try:
                bdata = self._browser_reader()
                b_url = str(bdata.get("url") or "")
                b_title = str(bdata.get("title") or "")
                b_tabs = [str(t) for t in bdata.get("tabs", []) if str(t).strip()]
                b_snippet = str(bdata.get("snippet") or "")
                raw_els = bdata.get("elements", [])
                for idx, item in enumerate(raw_els, 1):
                    if isinstance(item, dict):
                        elements.append(
                            ScreenElement(
                                index=idx,
                                name=str(item.get("name") or "")[:90],
                                role=str(item.get("role") or "Item"),
                                center_x=int(item.get("x") or 0),
                                center_y=int(item.get("y") or 0),
                                source="browser",
                                href=str(item.get("href") or ""),
                            )
                        )
            except Exception:
                pass

        if hwnd and (force_uia or not elements or not is_browser):
            uia_items = self._uia_fn(hwnd)
            if uia_items and (not is_browser or not elements):
                elements = uia_items

        snap = ScreenSnapshot(
            captured_at=time.monotonic(),
            foreground_hwnd=hwnd,
            foreground_title=title,
            foreground_process=proc,
            foreground_rect=rect,
            is_browser_foreground=is_browser,
            open_windows=open_wins,
            browser_url=b_url,
            browser_title=b_title,
            browser_tabs=b_tabs,
            elements=elements,
            snippet=b_snippet,
        )
        with self._lock:
            self._snapshot = snap
        return snap

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            with contextlib.suppress(Exception):
                self.refresh_now()
            self._stop_event.wait(self._poll_interval)

    def match_element(self, query: str) -> ScreenElement | None:
        """Match spoken target ('Five', '2nd tile'), preferring exact names over ordinals."""
        snap = self.latest()
        if not snap.elements or (time.monotonic() - snap.captured_at) > 2.5:
            snap = self.refresh_now(force_uia=True)
        if not snap.elements:
            return None

        clean = query.strip().lower()
        q_words = [w for w in re.findall(r"[a-z0-9]+", clean) if len(w) >= 2]
        best_score = 0.0
        best_el: ScreenElement | None = None
        for el in snap.elements:
            low_name = el.name.lower()
            if clean == low_name:
                return el
            if clean in low_name:
                score = 0.9 + (len(clean) / max(len(low_name), 1)) * 0.1
            elif q_words:
                hits = sum(1 for w in q_words if w in low_name)
                score = hits / len(q_words)
            else:
                score = 0.0
            if score > best_score and score >= 0.5:
                best_score = score
                best_el = el
        if best_el is not None:
            return best_el

        ord_idx = parse_ordinal_word(clean)
        if ord_idx is not None:
            preferred = [
                el
                for el in snap.elements
                if el.role in {"Video", "Result", "Link", "Tile", "ListItem", "Button"}
            ]
            pool = preferred or snap.elements
            if 1 <= ord_idx <= len(pool):
                return pool[ord_idx - 1]
        return None

    def scroll_active(self, direction: str = "down") -> str:
        """Scroll whatever Windows app the user is currently looking at."""
        snap = self.refresh_now()
        if send_mouse_wheel(direction):
            time.sleep(0.05)
            self.refresh_now()
            app_name = snap.foreground_title or snap.foreground_process or "the screen"
            return f"Scrolled {direction} in {app_name[:40]}."
        return "I couldn't scroll the active window."

    def click_uia_match(self, target: str) -> str:
        """Find and invoke/click a UI control inside the active Windows foreground window."""
        snap = self.refresh_now(force_uia=True)
        if self._uia_fn is read_hwnd_uia_elements and sys.platform == "win32":
            from fifi.tools.desktop_harness import click_desktop_control

            res = click_desktop_control(target, app_hint=snap.foreground_title)
            if not res.startswith("I couldn't"):
                return res

        el = self.match_element(target)
        if (
            el is not None
            and el.source == "uia"
            and (el.center_x > 0 or el.center_y > 0)
            and click_screen_point(el.center_x, el.center_y)
        ):
            return f"Clicked {el.name}."
        if snap.foreground_title:
            return f"I couldn't find '{target}' on {snap.foreground_title[:40]}."
        return f"I couldn't find '{target}' on the active window."

    def dismiss_foreground_popup(self) -> str:
        """Dismiss native popup buttons ('Close', 'Dismiss', 'Cancel', 'Not now') via UIA."""
        hwnd, title, _proc, _rect = self._fg_fn()
        if not hwnd:
            hwnd = self.latest().foreground_hwnd
        items = self._uia_fn(hwnd) if hwnd else []
        dismiss_labels = {"close", "dismiss", "cancel", "no thanks", "not now", "got it", "x"}
        # Look for an explicit dialog/bubble Close button after checking if popup text is present.
        for el in items:
            low = el.name.strip().lower()
            if (
                el.role == "Button"
                and (low in dismiss_labels or low.startswith("close "))
                and low != "close tab"
                and (el.center_x > 0 or el.center_y > 0)
                and click_screen_point(el.center_x, el.center_y)
            ):
                label = el.name.strip()
                time.sleep(0.12)
                after = self._uia_fn(hwnd)
                still_there = any(
                    a.role == "Button" and a.name.strip().lower() == low for a in after
                )
                if not still_there:
                    return f"Closed the {label} dialog."
                return f"Clicked {label}, though the dialog still appears open."
        if send_hotkey(0x1B):  # VK_ESCAPE fallback for transient popups
            target_label = title[:35] if title else "the window"
            return f"Pressed Escape in {target_label} to dismiss any pop-up."
        return "I couldn't find an active pop-up button to close."

    def read_calculator_display(self) -> str | None:
        """Extract live Calculator display value via Windows UI Automation if visible."""
        if self._uia_fn is read_hwnd_uia_elements and sys.platform == "win32":
            from fifi.tools.desktop_harness import read_calculator_display_uia

            val = read_calculator_display_uia()
            if val is not None:
                return val
        hwnd = focus_window_by_name("calculator")
        items = self._uia_fn(hwnd) if hwnd else self._uia_fn(self.latest().foreground_hwnd)
        for el in items:
            m = re.match(r"^Display is\s+(.+)$", el.name.strip(), re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return None

    def run_calculator_expression(
        self,
        key_sequence: str,
        display_expr: str,
        app_opener: Callable[[str], str],
        *,
        clear_first: bool | None = None,
    ) -> str:
        """Open Calculator, invoke/press buttons (fresh or stateful continuation), and verify."""
        if self._uia_fn is read_hwnd_uia_elements and sys.platform == "win32":
            from fifi.tools.desktop_harness import execute_calculator_via_uia

            return execute_calculator_via_uia(
                key_sequence, display_expr, app_opener, clear_first=clear_first
            )

        from fifi.tools.desktop_harness import (
            _calc_results_match,
            compute_expected_math,
            is_calculator_continuation,
            tokenize_calculator_steps,
        )

        reused_hwnd = focus_window_by_name("calculator")
        if not reused_hwnd:
            opened_msg = app_opener("calculator")
            if opened_msg.startswith("I couldn't"):
                return opened_msg
        hwnd = reused_hwnd
        for _ in range(20):
            if hwnd:
                break
            hwnd = focus_window_by_name("calculator")
            if hwnd:
                break
            time.sleep(0.15)
        if not hwnd:
            return (
                f"Started Calculator, but its window didn't appear on screen so I couldn't "
                f"enter {display_expr}."
            )
        time.sleep(0.25)

        should_continue = (clear_first is False) or (
            clear_first is None and is_calculator_continuation(key_sequence)
        )
        prior_display = self.read_calculator_display() if should_continue else None

        uia_items = self._uia_fn(hwnd) if hwnd else []
        btn_coords = {
            el.name.strip().lower(): (el.center_x, el.center_y)
            for el in uia_items
            if el.role == "Button" and (el.center_x > 0 or el.center_y > 0)
        }
        if not should_continue:
            clear_pt = btn_coords.get("clear") or btn_coords.get("clear entry")
            if clear_pt is not None:
                click_screen_point(*clear_pt)
                time.sleep(0.05)
            else:
                send_hotkey(0x1B)
                time.sleep(0.05)

        steps = tokenize_calculator_steps(key_sequence) or list(key_sequence)
        extra_labels = {
            "sqrt": ("square root", "the 2nd root of x"),
            "sq": ("square",),
            "%": ("percent",),
            "cbrt": ("cube root", "the 3rd root of x"),
        }
        pressed_ok = False
        if btn_coords:
            all_clicked = True
            for tok in steps:
                candidates: tuple[str, ...]
                if tok in _CALC_UIA_BUTTONS:
                    candidates = (_CALC_UIA_BUTTONS[tok].lower(),)
                elif tok in extra_labels:
                    candidates = extra_labels[tok]
                else:
                    candidates = (tok.lower(),)
                pt = next((btn_coords.get(lbl) for lbl in candidates if btn_coords.get(lbl)), None)
                if pt is None or not click_screen_point(*pt):
                    all_clicked = False
                    break
                time.sleep(0.045)
            pressed_ok = all_clicked
        if not pressed_ok:
            pressed_ok = send_vk_sequence(key_sequence) or send_unicode_text(key_sequence)
        if not pressed_ok:
            return f"Opened Calculator, but couldn't press keys for {display_expr}."

        time.sleep(0.22)
        shown = self.read_calculator_display()
        expected = compute_expected_math(key_sequence, base_value=prior_display)
        verb = "Using Calculator" if reused_hwnd else "Opened Calculator"
        action_prefix = (
            f"Continued from {prior_display} on Calculator"
            if (should_continue and prior_display)
            else verb
        )
        if shown:
            if not _calc_results_match(shown, expected):
                return (
                    f"{action_prefix} and tried entering {display_expr}, "
                    f"but its display shows {shown} instead of {expected}."
                )
            return f"{action_prefix}, pressed {display_expr}, and the result is {shown}."
        return f"{action_prefix} and entered {display_expr}."

    def open_and_type(
        self,
        app_name: str,
        text: str,
        app_opener: Callable[[str], str],
        *,
        press_enter: bool = False,
    ) -> str:
        """Open a desktop app, focus it cleanly, and type text via UIA / SendInput."""
        if self._uia_fn is read_hwnd_uia_elements and sys.platform == "win32":
            from fifi.tools.desktop_harness import type_into_desktop_app

            return type_into_desktop_app(app_name, text, app_opener, press_enter=press_enter)

        opened_msg = app_opener(app_name)
        if opened_msg.startswith("I couldn't"):
            return opened_msg
        hwnd = 0
        for _ in range(12):
            hwnd = focus_window_by_name(app_name)
            if hwnd:
                break
            time.sleep(0.15)
        if not hwnd:
            return (
                f"Started {app_name}, but couldn't focus its window on screen so I didn't "
                "type blindly."
            )
        time.sleep(0.18)
        if send_unicode_text(text, press_enter=press_enter):
            return f"Opened {app_name} and typed {text!r}."
        return f"Opened {app_name}, but couldn't type into it."
