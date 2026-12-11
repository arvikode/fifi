"""WinEvent-driven invalidation for the world-state graph.

Polling on every tool call is cheap but stale: a dialog can appear or a window
can close between calls.  A dedicated message-loop thread subscribes to the
handful of accessibility events that matter and marks the world state dirty,
debounced so a burst of events costs one refresh.  Non-Windows platforms and
hook failures degrade to the existing polling path.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import sys
import threading
import time
from collections.abc import Callable

_EVENT_SYSTEM_FOREGROUND = 0x0003
_EVENT_SYSTEM_MOVESIZEEND = 0x000B
_EVENT_SYSTEM_MINIMIZEEND = 0x0017
_EVENT_OBJECT_CREATE = 0x8000
_EVENT_OBJECT_DESTROY = 0x8001
_EVENT_OBJECT_SHOW = 0x8002
_EVENT_OBJECT_HIDE = 0x8003
_EVENT_OBJECT_STATECHANGE = 0x800A
_EVENT_OBJECT_NAMECHANGE = 0x800C

_WINEVENT_OUTOFCONTEXT = 0x0000
_WINEVENT_SKIPOWNPROCESS = 0x0002
_WM_QUIT = 0x0012

_EVENT_NAMES: dict[int, str] = {
    _EVENT_SYSTEM_FOREGROUND: "foreground",
    _EVENT_SYSTEM_MOVESIZEEND: "move_size",
    _EVENT_SYSTEM_MINIMIZEEND: "restore",
    _EVENT_OBJECT_CREATE: "create",
    _EVENT_OBJECT_DESTROY: "destroy",
    _EVENT_OBJECT_SHOW: "show",
    _EVENT_OBJECT_HIDE: "hide",
    _EVENT_OBJECT_STATECHANGE: "state",
    _EVENT_OBJECT_NAMECHANGE: "name",
}

_EVENT_RANGES: tuple[tuple[int, int], ...] = (
    (_EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_MINIMIZEEND),
    (_EVENT_OBJECT_CREATE, _EVENT_OBJECT_NAMECHANGE),
)


class WinEventWatcher:
    """Marks the world state dirty when Windows reports a relevant UI change."""

    def __init__(
        self,
        on_event: Callable[[str, int], None],
        *,
        debounce_sec: float = 0.2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_event = on_event
        self._debounce = max(0.0, debounce_sec)
        self._clock = clock
        self._lock = threading.Lock()
        self._last_emit = -1e9
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._stop = threading.Event()
        self._callback_ref: object | None = None
        self._running = False

    @property
    def is_running(self) -> bool:
        """Whether the hook thread is alive."""
        return self._running

    def handle_event(self, kind: str, hwnd: int = 0) -> bool:
        """Debounced entry point; returns whether the callback fired."""
        now = self._clock()
        with self._lock:
            if now - self._last_emit < self._debounce:
                return False
            self._last_emit = now
        try:
            self._on_event(kind, hwnd)
        except Exception:
            return False
        return True

    def start(self) -> bool:
        """Install the hooks on a background message loop.  False when unsupported."""
        if sys.platform != "win32" or self._thread is not None:
            return False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name="fifi-winevent", daemon=True
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """Ask the message loop to exit and unhook."""
        self._stop.set()
        if sys.platform == "win32" and self._thread_id:
            with contextlib.suppress(Exception):
                ctypes.windll.user32.PostThreadMessageW(
                    ctypes.wintypes.DWORD(self._thread_id),
                    _WM_QUIT,
                    ctypes.wintypes.WPARAM(0),
                    ctypes.wintypes.LPARAM(0),
                )
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None
        self._running = False

    # -- internals --------------------------------------------------------
    def _thread_main(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())
        callback_type = ctypes.WINFUNCTYPE(
            None,
            ctypes.wintypes.HANDLE,
            ctypes.wintypes.DWORD,
            ctypes.wintypes.HWND,
            ctypes.wintypes.LONG,
            ctypes.wintypes.LONG,
            ctypes.wintypes.DWORD,
            ctypes.wintypes.DWORD,
        )

        def _callback(
            _hook: int,
            event: int,
            hwnd: int,
            _id_object: int,
            _id_child: int,
            _thread: int,
            _ms: int,
        ) -> None:
            kind = _EVENT_NAMES.get(int(event))
            if kind is not None:
                self.handle_event(kind, int(hwnd or 0))

        callback = callback_type(_callback)
        self._callback_ref = callback
        hooks: list[int] = []
        flags = _WINEVENT_OUTOFCONTEXT | _WINEVENT_SKIPOWNPROCESS
        try:
            for low, high in _EVENT_RANGES:
                hook = user32.SetWinEventHook(low, high, 0, callback, 0, 0, flags)
                if hook:
                    hooks.append(int(hook))
            self._running = bool(hooks)
            message = ctypes.wintypes.MSG()
            while not self._stop.is_set():
                got = user32.GetMessageW(ctypes.byref(message), 0, 0, 0)
                if got <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            for hook in hooks:
                user32.UnhookWinEvent(hook)
            self._running = False
