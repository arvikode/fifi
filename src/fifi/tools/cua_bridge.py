"""Persistent stdio JSON-RPC bridge to `cua-driver` (Rust UIA + window engine)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_CHROME_BAR_TERMS: tuple[str, ...] = (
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
_EDITABLE_ROLES: frozenset[str] = frozenset(
    {
        "edit",
        "editcontrol",
        "combobox",
        "comboboxcontrol",
        "textbox",
        "textfield",
        "textarea",
        "searchbox",
        "searchfield",
        "input",
        "document",
        "documentcontrol",
        "richedit",
    }
)
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "subject": ("subject", "subject box"),
    "to": ("to recipients", "to:", "to"),
    "cc": ("cc recipients", "cc:", "cc"),
    "bcc": ("bcc recipients", "bcc:", "bcc"),
    "body": ("message body", "describe your message", "body"),
    "message body": ("message body", "describe your message"),
    "search": ("search", "search box", "ask gmail"),
    "don't save": ("don't save", "dont save", "discard"),
    "save": ("save",),
}


def resolve_cua_binary() -> Path | None:
    """Locate bundled `cua-driver` executable on Windows when installed."""
    if sys.platform != "win32":
        return None
    with contextlib.suppress(Exception):
        from cua_driver.wrapper import get_binary_path  # type: ignore[import-untyped]

        path = Path(get_binary_path())
        if path.is_file():
            return path
    return None


def _pid_from_hwnd(hwnd: int) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    with contextlib.suppress(Exception):
        import ctypes

        pid = ctypes.c_uint32(0)
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        if int(pid.value) > 0:
            return int(pid.value)
    return None


def _normalize_label(label: str) -> str:
    clean = " ".join(label.strip().lower().split())
    for suffix in (" input field", " input box", " field", " line", " box", " button"):
        clean = clean.removesuffix(suffix).strip()
    return clean


_ACTION_LEAD_RE = re.compile(
    r"^(?:click(?:ing)?|tap(?:ping)?|press(?:ing)?|select(?:ing)?|"
    r"open(?:ing)?|hover(?:ing)?)\s+(?:the\s+|on\s+|on the\s+)?",
    re.IGNORECASE,
)
_LABEL_NOISE_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "in",
        "on",
        "at",
        "to",
        "from",
        "of",
        "icon",
        "button",
        "menu",
        "menuitem",
        "tab",
        "link",
        "field",
        "box",
        "option",
        "tile",
    }
)


def _expand_search_needles(clean_lbl: str) -> tuple[str, ...]:
    """Expand alias variants plus short noun extracts from verbose action phrases."""
    out: list[str] = list(_FIELD_ALIASES.get(clean_lbl, (clean_lbl,)))
    for quoted in re.findall(r"""['"]([^'"]+)['"]""", clean_lbl):
        q_clean = _normalize_label(quoted)
        if q_clean and q_clean not in out:
            out.append(q_clean)
    if _ACTION_LEAD_RE.match(clean_lbl):
        stripped = _ACTION_LEAD_RE.sub("", clean_lbl).strip()
        words = [w for w in re.findall(r"[a-z0-9.+/-]+", stripped) if w not in _LABEL_NOISE_WORDS]
        if 1 <= len(words) <= 3:
            phrase = " ".join(words)
            if phrase not in out:
                out.append(phrase)
            for alias in _FIELD_ALIASES.get(phrase, ()):
                if alias not in out:
                    out.append(alias)
    return tuple(out)


def _parse_frame_xy(
    elem: dict[str, Any],
    bounds: tuple[int, int, int, int],
) -> tuple[int, int] | None:
    frame = elem.get("frame")
    if not isinstance(frame, dict):
        return None
    ox, oy, w, h = bounds
    if w <= 0 or h <= 0:
        return None
    def _fval(primary: str, fallback: str) -> float:
        raw: Any = frame.get(primary)
        if raw is None:
            raw = frame.get(fallback)
        return float(0.0 if raw is None else raw)

    try:
        fx = _fval("x", "left")
        fy = _fval("y", "top")
        fw = _fval("w", "width")
        fh = _fval("h", "height")
    except (TypeError, ValueError):
        return None
    if fw <= 2.0 or fh <= 2.0:
        return None
    cx = fx + fw / 2.0
    cy = fy + fh / 2.0
    if not (ox <= cx <= ox + w and oy <= cy <= oy + h):
        return None
    nx = max(0, min(1000, round(((cx - ox) / max(1, w - 1)) * 1000)))
    ny = max(0, min(1000, round(((cy - oy) / max(1, h - 1)) * 1000)))
    return nx, ny


class CuaDriverBridge:
    """Fast persistent `cua-driver mcp` stdio client for UIA elements and window state."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        binary_path: Path | None = None,
        call_timeout: float = 5.0,
    ) -> None:
        self._enabled = bool(enabled)
        self._binary_path = binary_path if binary_path is not None else resolve_cua_binary()
        self._call_timeout = max(1.0, float(call_timeout))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._pending_lock = threading.Lock()
        self._closed = False

    @property
    def available(self) -> bool:
        return self._enabled and self._binary_path is not None and self._binary_path.is_file()

    def _start_locked(self) -> bool:
        if self._closed or not self.available or self._binary_path is None:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            proc = subprocess.Popen(
                [str(self._binary_path), "mcp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                env=env,
                creationflags=creationflags,
            )
        except OSError:
            return False
        self._proc = proc
        threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name="fifi-cua-reader",
            daemon=True,
        ).start()
        init_res = self._rpc_call_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "fifi", "version": "0.1.0"},
            },
            timeout=min(4.0, self._call_timeout),
        )
        if init_res is None:
            self._kill_locked()
            return False
        self._write_line_locked({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return True

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        for raw in iter(stdout.readline, ""):
            line = raw.strip()
            if not line:
                continue
            with contextlib.suppress(Exception):
                msg = json.loads(line)
                rid = msg.get("id")
                if isinstance(rid, int):
                    with self._pending_lock:
                        slot = self._pending.get(rid)
                    if slot is not None:
                        evt, box = slot
                        box.append(msg)
                        evt.set()
        with self._pending_lock:
            for evt, _box in self._pending.values():
                evt.set()

    def _write_line_locked(self, payload: dict[str, Any]) -> bool:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            return True
        except OSError:
            return False

    def _rpc_call_locked(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any] | None:
        rid = self._next_id
        self._next_id += 1
        evt = threading.Event()
        box: list[dict[str, Any]] = []
        with self._pending_lock:
            self._pending[rid] = (evt, box)
        try:
            if not self._write_line_locked(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            ):
                return None
            if not evt.wait(timeout=timeout) or not box:
                return None
            return box[0]
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=1.5)

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Invoke a `cua-driver` MCP tool synchronously and return parsed payload."""
        if not self.available or self._closed:
            return None
        with self._lock:
            if not self._start_locked():
                return None
            resp = self._rpc_call_locked(
                "tools/call",
                {"name": name, "arguments": arguments},
                timeout=timeout or self._call_timeout,
            )
            if resp is None or "error" in resp:
                return None
            result = resp.get("result")
            if not isinstance(result, dict) or result.get("isError"):
                return None
            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                return structured
            text = "\n".join(
                str(c.get("text", ""))
                for c in (result.get("content") or [])
                if isinstance(c, dict) and c.get("type") == "text"
            ).strip()
            return {"text": text} if text else {}

    def find_element(
        self,
        hwnd: int,
        label: str,
        bounds: tuple[int, int, int, int],
        *,
        editable_only: bool = False,
        actionable_only: bool = False,
        hint_xy: tuple[int, int] | None = None,
        is_browser: bool | None = None,
    ) -> tuple[str, tuple[int, int]] | None:
        """Find `(element_token, (nx, ny))` in `hwnd` via Rust single-COM UIA batch walk."""
        pid = _pid_from_hwnd(hwnd)
        clean_lbl = _normalize_label(label)
        if pid is None or not clean_lbl:
            return None
        needles = _expand_search_needles(clean_lbl)
        query_expr = "|".join(dict.fromkeys(needles))
        data = self.call_tool(
            "get_window_state",
            {
                "pid": pid,
                "window_id": int(hwnd),
                "query": query_expr,
                "tree_format": "elements",
                "include_screenshot": False,
                "max_elements": 80,
                "timeout_ms": 1400,
            },
            timeout=2.8,
        )
        if not isinstance(data, dict):
            return None
        elements = data.get("elements")
        if not isinstance(elements, list):
            return None

        short_exact = all(len(n) <= 3 for n in needles)
        allow_top_bar = any(
            any(tok in n for tok in _CHROME_BAR_TERMS) for n in needles
        )
        browser_mode = (
            is_browser
            if is_browser is not None
            else any(isinstance(el, dict) and el.get("in_web_content") is True for el in elements)
        )
        best: tuple[tuple[int, int, int], str, tuple[int, int]] | None = None

        for item in elements:
            if not isinstance(item, dict):
                continue
            if item.get("enabled") is False:
                continue
            token = str(item.get("element_token") or "").strip()
            if not token:
                continue
            role = " ".join(str(item.get("role") or item.get("control_type") or "").lower().split())
            if editable_only and not any(er in role for er in _EDITABLE_ROLES):
                continue
            if actionable_only:
                # Whole documents can expose an "invoke" action without being
                # the named control (for example Gmail's "Chat content" iframe).
                if "document" in role:
                    continue
                actions = {
                    str(action).lower()
                    for action in (item.get("actions") or [])
                    if isinstance(action, str)
                }
                actionable_role = any(
                    term in role
                    for term in (
                        "button",
                        "hyperlink",
                        "link",
                        "menuitem",
                        "tab",
                        "checkbox",
                        "radio",
                        "toggle",
                        "listitem",
                        "treeitem",
                        "combobox",
                        "textfield",
                        "textbox",
                        "searchfield",
                    )
                )
                if not actionable_role and not actions.intersection(
                    {"invoke", "click", "press", "select", "toggle", "expand", "collapse"}
                ):
                    continue
            cname = " ".join(
                str(item.get("label") or item.get("name") or item.get("title") or "")
                .lower()
                .split()
            )
            if not cname:
                continue
            rank: int | None = None
            if any(cname == n for n in needles):
                rank = 0
            elif actionable_only and len(clean_lbl) <= 4 and any(
                re.match(rf"^{re.escape(n)}(?:\b[\s,:-])", cname) for n in needles
            ):
                rank = 1
            elif not short_exact and any(
                re.search(rf"\b{re.escape(n)}\b", cname) for n in needles if len(n) >= 4
            ):
                rank = 2 if actionable_only and len(clean_lbl) <= 4 else 1
            elif not short_exact and any(n in cname for n in needles if len(n) >= 4):
                rank = 2
            if rank is None:
                continue
            xy = _parse_frame_xy(item, bounds)
            if xy is None:
                continue
            _nx, ny = xy
            in_web = item.get("in_web_content") is True
            if browser_mode and not in_web and ny < 105 and not allow_top_bar:
                continue
            if hint_xy is not None and hint_xy[1] >= 120 and abs(ny - hint_xy[1]) > 340:
                continue
            is_edit_role = 0 if any(er in role for er in _EDITABLE_ROLES) else 1
            web_penalty = 0 if in_web else 1
            score = (rank, web_penalty, is_edit_role)
            if rank == 0 and in_web and is_edit_role == 0:
                return token, xy
            if best is None or score < best[0]:
                best = (score, token, xy)
        return (best[1], best[2]) if best is not None else None

    def has_main_web_document(
        self,
        hwnd: int,
        label: str,
        bounds: tuple[int, int, int, int],
    ) -> bool | None:
        """Check whether an accessible web document occupies the main viewport."""
        pid = _pid_from_hwnd(hwnd)
        if pid is None or not label.strip():
            return None
        data = self.call_tool(
            "get_window_state",
            {
                "pid": pid,
                "window_id": int(hwnd),
                "query": label,
                "tree_format": "elements",
                "include_screenshot": False,
                "max_elements": 80,
                "timeout_ms": 1400,
            },
            timeout=2.8,
        )
        elements = data.get("elements") if isinstance(data, dict) else None
        if not isinstance(elements, list):
            return None
        ox, oy, width, height = bounds
        if width <= 0 or height <= 0:
            return None
        expected = " ".join(label.lower().split())
        for item in elements:
            if not isinstance(item, dict):
                continue
            role = " ".join(
                str(item.get("role") or item.get("control_type") or "").lower().split()
            )
            name = " ".join(
                str(item.get("label") or item.get("name") or item.get("title") or "")
                .lower()
                .split()
            )
            if role != "document" or name != expected or item.get("in_web_content") is not True:
                continue
            frame = item.get("frame")
            if not isinstance(frame, dict):
                continue
            try:
                x_raw: Any = frame.get("x")
                y_raw: Any = frame.get("y")
                w_raw: Any = frame.get("w")
                h_raw: Any = frame.get("h")
                x = float(frame.get("left", 0) if x_raw is None else x_raw)
                y = float(frame.get("top", 0) if y_raw is None else y_raw)
                w = float(frame.get("width", 0) if w_raw is None else w_raw)
                h = float(frame.get("height", 0) if h_raw is None else h_raw)
            except (TypeError, ValueError):
                continue
            if (
                w >= width * 0.5
                and h >= height * 0.5
                and x < ox + width
                and y < oy + height
                and x + w > ox
                and y + h > oy
            ):
                return True
        return False

    def inspect_window_tree(self, hwnd: int, *, query: str = "", max_elements: int = 35) -> str:
        """Return compact CUA UIA markdown summary for the active window."""
        pid = _pid_from_hwnd(hwnd)
        if pid is None:
            return ""
        args: dict[str, Any] = {
            "pid": pid,
            "window_id": int(hwnd),
            "tree_format": "markdown",
            "include_screenshot": False,
            "max_elements": max_elements,
            "timeout_ms": 1200,
        }
        if query.strip():
            args["query"] = query.strip()
        data = self.call_tool("get_window_state", args, timeout=2.5)
        md = ""
        if isinstance(data, dict):
            md = str(data.get("tree_markdown") or data.get("text") or "").strip()
        if not md and query.strip():
            fallback_args = dict(args)
            fallback_args.pop("query", None)
            data = self.call_tool("get_window_state", fallback_args, timeout=2.5)
            if isinstance(data, dict):
                md = str(data.get("tree_markdown") or data.get("text") or "").strip()
        if not md:
            return ""
        lines: Sequence[str] = [ln.rstrip() for ln in md.splitlines() if ln.strip()]
        return "\n".join(lines[:30])

    def close(self) -> None:
        self._closed = True
        with self._lock:
            self._kill_locked()
