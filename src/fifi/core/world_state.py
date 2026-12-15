"""Bounded world-state graph for desktop and browser context.

The tracker keeps a compact, thread-safe model of what is currently on screen:
the foreground window, open background windows, Chrome tabs, and dialogs.  It is
deliberately dependency-free so it can be fed from Win32/UIA, MCP, or tests.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fifi.tools.screen import ScreenSnapshot

_MAX_SUMMARY_WINDOWS = 8
_MAX_SUMMARY_TABS = 10
_ELEMENT_QUERY_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "box",
        "button",
        "click",
        "field",
        "for",
        "from",
        "icon",
        "in",
        "into",
        "of",
        "on",
        "open",
        "option",
        "please",
        "press",
        "select",
        "swatch",
        "tab",
        "the",
        "to",
        "tool",
        "with",
    }
)
_GENERIC_UI_PREFIXES = frozenset(
    {
        "new",
        "open",
        "close",
        "show",
        "hide",
        "add",
        "edit",
        "view",
        "get",
        "set",
        "start",
        "stop",
        "play",
        "next",
        "back",
    }
)
_ELEMENT_SPELLING_SYNONYMS: dict[str, str] = {
    "color": "colour",
    "colour": "color",
    "colors": "colours",
    "colours": "colors",
    "gray": "grey",
    "grey": "gray",
    "minimize": "minimise",
    "minimise": "minimize",
    "maximize": "maximise",
    "maximise": "maximize",
    "center": "centre",
    "centre": "center",
}
_FRAME_NOISE_NAMES = frozenset(
    {
        "minimise",
        "minimize",
        "maximise",
        "maximize",
        "restore",
        "close",
        "system",
        "what's new",
        "sign in",
        "open settings",
    }
)
_SECONDARY_CHROME_NAMES = frozenset(
    {
        "share",
        "fit to window",
        "zoom",
        "zoom in",
        "zoom out",
        "toolbar options",
        "more options",
        "copilot",
        "crop",
        "remove background",
        "rotate",
        "flip",
        "resize and skew",
        "right triangle",
        "diamond",
        "pentagon",
        "hexagon",
        "right arrow",
        "left arrow",
        "up arrow",
        "down arrow",
        "four-point star",
        "five-point star",
        "six-point star",
        "rounded rectangular callout",
        "oval callout",
        "cloud callout",
        "heart",
        "lightning",
    }
)


def _expand_element_words(words: set[str]) -> set[str]:
    """Include common US/UK spelling equivalents when matching control names."""
    expanded = set(words)
    for word in words:
        syn = _ELEMENT_SPELLING_SYNONYMS.get(word)
        if syn:
            expanded.add(syn)
    return expanded


@dataclass(frozen=True, slots=True)
class WindowNode:
    """A top-level desktop window."""

    hwnd: int
    process: str
    title: str
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def app(self) -> str:
        """Lower-case executable stem, e.g. ``mspaint`` for ``mspaint.exe``."""
        return self.process.removesuffix(".exe").lower()


@dataclass(frozen=True, slots=True)
class TabNode:
    """A browser tab belonging to a Chrome window."""

    window_hwnd: int
    title: str
    url: str = ""

    @property
    def search_text(self) -> str:
        return f"{self.title} {self.url}".lower()


@dataclass(frozen=True, slots=True)
class ElementNode:
    """An actionable UI element indexed from UIA or the browser ARIA tree."""

    window_hwnd: int
    role: str
    name: str
    automation_id: str = ""
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    enabled: bool = True
    invokable: bool = False
    source: str = "uia"

    @property
    def key(self) -> str:
        """Stable identity across small layout shifts."""
        ident = self.automation_id or self.name.strip().lower()
        return f"{self.role}:{ident}"

    @property
    def center(self) -> tuple[int, int]:
        """Center point in screen pixels."""
        left, top, right, bottom = self.bounds
        return ((left + right) // 2, (top + bottom) // 2)

    @property
    def search_text(self) -> str:
        return f"{self.role} {self.name} {self.automation_id}".lower()


@dataclass(slots=True)
class WorldState:
    """Immutable-ish snapshot of the tracked world."""

    foreground: WindowNode | None = None
    open_windows: list[str] = field(default_factory=list)
    tabs: list[TabNode] = field(default_factory=list)
    dialogs: list[str] = field(default_factory=list)
    focused_label: str = ""
    elements: list[ElementNode] = field(default_factory=list)
    element_generation: int = 0
    updated_at: float = 0.0


class WorldStateTracker:
    """Maintains and diffs the current world state in a thread-safe way."""

    def __init__(
        self,
        *,
        max_windows: int = 32,
        max_tabs: int = 48,
        max_dialogs: int = 8,
    ) -> None:
        self._max_windows = max_windows
        self._max_tabs = max_tabs
        self._max_dialogs = max_dialogs
        self._lock = threading.Lock()
        self._foreground: WindowNode | None = None
        self._open_windows: list[str] = []
        self._tabs: list[TabNode] = []
        self._dialogs: list[str] = []
        self._focused_label = ""
        self._elements: dict[int, list[ElementNode]] = {}
        self._generations: dict[int, int] = {}
        self._fingerprint = ""
        self._last_summary = ""
        self._dirty = False

    # -- updates ---------------------------------------------------------
    def update_foreground(
        self,
        hwnd: int,
        title: str,
        process: str,
        rect: tuple[int, int, int, int] = (0, 0, 0, 0),
    ) -> None:
        """Record the focused window."""
        node = WindowNode(int(hwnd), process or "", title or "", rect)
        with self._lock:
            self._foreground = node
            self._open_windows = [
                w for w in self._open_windows if w != (title or "")
            ]

    def update_open_windows(self, labels: Iterable[str]) -> None:
        """Record visible background window labels (most recent first)."""
        cleaned = [str(label).strip() for label in labels if str(label).strip()]
        with self._lock:
            self._open_windows = cleaned[: self._max_windows]

    def update_tabs(self, tabs: Iterable[TabNode]) -> None:
        """Replace the known browser tabs, de-duplicating by window + title."""
        seen: set[tuple[int, str]] = set()
        cleaned: list[TabNode] = []
        for tab in tabs:
            key = (tab.window_hwnd, tab.title)
            if key in seen or not tab.title.strip():
                continue
            seen.add(key)
            cleaned.append(tab)
            if len(cleaned) >= self._max_tabs:
                break
        with self._lock:
            self._tabs = cleaned

    def set_dialogs(self, dialogs: Iterable[str]) -> None:
        """Record visible modal dialog titles."""
        cleaned = [str(d).strip() for d in dialogs if str(d).strip()]
        with self._lock:
            self._dialogs = cleaned[: self._max_dialogs]

    def update_focus(self, label: str) -> None:
        """Record the UIA label of the currently focused control."""
        with self._lock:
            self._focused_label = (label or "").strip()

    def update_elements(
        self, window_hwnd: int, elements: Iterable[ElementNode], *, max_elements: int = 240
    ) -> int:
        """Replace the indexed elements of one window and bump its generation."""
        cleaned: list[ElementNode] = []
        seen: set[str] = set()
        for element in elements:
            if element.key in seen:
                continue
            seen.add(element.key)
            cleaned.append(element)
            if len(cleaned) >= max_elements:
                break
        with self._lock:
            self._elements[int(window_hwnd)] = cleaned
            self._generations[int(window_hwnd)] = self._generations.get(int(window_hwnd), 0) + 1
            return self._generations[int(window_hwnd)]

    def invalidate_window(self, window_hwnd: int) -> None:
        """Drop cached elements for a window whose UI changed."""
        with self._lock:
            self._elements.pop(int(window_hwnd), None)
            self._generations[int(window_hwnd)] = self._generations.get(int(window_hwnd), 0) + 1

    def mark_dirty(self) -> None:
        """Flag an out-of-band UI change reported by WinEvent hooks."""
        with self._lock:
            self._dirty = True

    def consume_dirty(self) -> bool:
        """Return and clear the dirty flag."""
        with self._lock:
            dirty = self._dirty
            self._dirty = False
            return dirty

    @property
    def is_dirty(self) -> bool:
        """Whether an out-of-band change is waiting to be consumed."""
        with self._lock:
            return self._dirty

    def element_generation(self, window_hwnd: int) -> int:
        """Generation stamp of a window's element cache (0 when never populated)."""
        with self._lock:
            return self._generations.get(int(window_hwnd), 0)

    def element_count(self, window_hwnd: int | None = None) -> int:
        """Number of indexed elements, optionally for one window."""
        with self._lock:
            if window_hwnd is not None:
                return len(self._elements.get(int(window_hwnd), []))
            return sum(len(items) for items in self._elements.values())

    def rank_elements(
        self,
        query: str,
        *,
        role: str | None = None,
        require_bounds: bool = False,
        hint_xy: tuple[float, float] | None = None,
        viewport_bounds: tuple[int, int, int, int] | None = None,
    ) -> list[tuple[int, ElementNode]]:
        """Score and rank matching indexed elements, preferring concise foreground hits."""
        needle = query.strip().lower()
        if not needle:
            return []
        raw_words = [word for word in re.findall(r"[a-z0-9]+", needle) if len(word) >= 2]
        words = {word for word in raw_words if word not in _ELEMENT_QUERY_STOPWORDS}
        if not words:
            return []
        expanded_words = _expand_element_words(words)
        with self._lock:
            fg_hwnd = self._foreground.hwnd if self._foreground else 0
            if fg_hwnd:
                pool = [
                    (fg_hwnd, element)
                    for element in self._elements.get(fg_hwnd, [])
                ]
            else:
                pool = [
                    (hwnd, element)
                    for hwnd, items in self._elements.items()
                    for element in items
                ]
        scored: list[tuple[int, ElementNode]] = []
        normalized_query = " ".join(re.findall(r"[a-z0-9]+", needle))
        for hwnd, element in pool:
            if role and role.lower() not in element.role.lower():
                continue
            if element.role == "canvas" and role != "canvas":
                continue
            if require_bounds and element.bounds == (0, 0, 0, 0):
                continue
            text = f"{element.name} {element.automation_id}".lower()
            name_words = set(re.findall(r"[a-z0-9]+", element.name.lower()))
            element_words = set(re.findall(r"[a-z0-9]+", text)) | {
                w
                for w in re.findall(r"[a-z0-9]+", element.role.lower())
                if w not in _ELEMENT_QUERY_STOPWORDS
            }
            overlap = expanded_words & _expand_element_words(element_words)
            if not overlap:
                continue
            normalized_name = " ".join(re.findall(r"[a-z0-9]+", element.name.lower()))
            exact_phrase = normalized_query == normalized_name or (
                bool(normalized_query) and normalized_query in element.search_text.lower()
            )
            if len(words) >= 2 and not exact_phrase and overlap <= _GENERIC_UI_PREFIXES:
                # Reject generic-verb-only overlaps like "New Game" matching Chrome "New tab".
                continue
            dist_norm: float | None = None
            if (
                hint_xy is not None
                and viewport_bounds is not None
                and element.bounds != (0, 0, 0, 0)
                and viewport_bounds[2] > 0
                and viewport_bounds[3] > 0
            ):
                ox, oy, vw, vh = viewport_bounds
                enx = ((element.center[0] - ox) / max(1, vw - 1)) * 1000.0
                eny = ((element.center[1] - oy) / max(1, vh - 1)) * 1000.0
                dist_norm = math.hypot(enx - hint_xy[0], eny - hint_xy[1])
                if not exact_phrase and dist_norm > 280.0:
                    continue
            score = len(overlap) * 4
            if normalized_query == normalized_name:
                score += 10
            elif normalized_query and normalized_query in element.search_text.lower():
                score += 4
            if name_words and name_words <= expanded_words:
                score += 6
            else:
                extra_name_words = len(_expand_element_words(name_words) - overlap)
                score -= min(3, extra_name_words)
            if dist_norm is not None:
                if dist_norm <= 90.0:
                    score += 3
                elif dist_norm <= 180.0:
                    score += 1
            if hwnd == fg_hwnd:
                score += 1
            if element.source == "browser":
                # DOM refs are more reliable than anonymous UIA nodes on web pages.
                score += 1
            scored.append((score, element))
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored

    def resolve_element(
        self,
        query: str,
        *,
        role: str | None = None,
        hint_xy: tuple[float, float] | None = None,
        viewport_bounds: tuple[int, int, int, int] | None = None,
    ) -> ElementNode | None:
        """Find the best matching indexed element, preferring the foreground window."""
        scored = self.rank_elements(
            query,
            role=role,
            hint_xy=hint_xy,
            viewport_bounds=viewport_bounds,
        )
        if not scored:
            return None
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None
        return scored[0][1]

    def planner_context(
        self,
        max_chars: int = 1800,
        *,
        viewport_bounds: tuple[int, int, int, int] | None = None,
    ) -> str:
        """Render the graph for the Computer Use planner, including indexed elements."""
        with self._lock:
            text = self._render_locked(
                include_elements=True,
                viewport_bounds=viewport_bounds,
            )
        if len(text) <= max_chars:
            return text
        return text[: max(0, max_chars - 3)].rstrip() + "..."

    def apply_snapshot(self, snapshot: ScreenSnapshot) -> None:
        """Fold a ``ScreenSnapshot`` from ``ScreenAwarenessEngine`` into the graph."""
        self.update_foreground(
            snapshot.foreground_hwnd,
            snapshot.foreground_title,
            snapshot.foreground_process,
            snapshot.foreground_rect,
        )
        self.update_open_windows(snapshot.open_windows)
        if snapshot.browser_tabs:
            self.update_tabs(
                TabNode(snapshot.foreground_hwnd, title)
                for title in snapshot.browser_tabs
            )

    # -- reads -----------------------------------------------------------
    def snapshot(self) -> WorldState:
        """Return a shallow copy safe to read outside the lock."""
        with self._lock:
            hwnd = self._foreground.hwnd if self._foreground else 0
            return WorldState(
                foreground=self._foreground,
                open_windows=list(self._open_windows),
                tabs=list(self._tabs),
                dialogs=list(self._dialogs),
                focused_label=self._focused_label,
                elements=list(self._elements.get(hwnd, [])),
                element_generation=self._generations.get(hwnd, 0),
                updated_at=time.time(),
            )

    def active_app(self) -> str:
        """Return the foreground app stem (``chrome``, ``mspaint``...)."""
        with self._lock:
            return self._foreground.app if self._foreground else ""

    def find_tabs(self, query: str) -> list[TabNode]:
        """Return tabs whose title or URL contains any query word."""
        needle = query.strip().lower()
        if not needle:
            return []
        words = [w for w in needle.replace("_", " ").split() if len(w) >= 2]
        with self._lock:
            tabs = list(self._tabs)
        scored: list[tuple[int, TabNode]] = []
        for tab in tabs:
            text = tab.search_text
            score = sum(1 for word in words if word in text)
            if needle in text:
                score += 2
            if score:
                scored.append((score, tab))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [tab for _score, tab in scored]

    def fingerprint(self) -> str:
        """Stable hash of the salient state, used for idempotency guards."""
        with self._lock:
            fg = self._foreground
            parts = [
                f"fg={fg.hwnd}:{fg.process}:{fg.title}" if fg else "fg=",
                "wins=" + "|".join(self._open_windows),
                "tabs=" + "|".join(f"{t.window_hwnd}:{t.title}" for t in self._tabs),
                "dlg=" + "|".join(self._dialogs),
                f"focus={self._focused_label}",
                "els="
                + "|".join(
                    f"{hwnd}:"
                    + "|".join(
                        f"{element.role}:{element.name}:{element.automation_id}:"
                        f"{element.bounds}:{element.enabled}:{element.source}"
                        for element in items
                    )
                    for hwnd, items in sorted(self._elements.items())
                ),
            ]
        digest = hashlib.sha1("\n".join(parts).encode("utf-8", "replace"))
        return digest.hexdigest()[:16]

    def diff(self) -> list[str]:
        """Human-readable changes since the previous ``diff()`` call."""
        with self._lock:
            previous = self._last_summary
            current = self._render_locked()
            self._last_summary = current
        if not previous:
            return [current] if current else []
        old_lines = set(previous.splitlines())
        new_lines = set(current.splitlines())
        return sorted(new_lines - old_lines)

    def compact_summary(self, max_chars: int = 1200) -> str:
        """Render the state as compact prompt context."""
        with self._lock:
            text = self._render_locked()
        if len(text) <= max_chars:
            return text
        return text[: max(0, max_chars - 3)].rstrip() + "..."

    # -- internals -------------------------------------------------------
    def _render_locked(
        self,
        include_elements: bool = False,
        *,
        viewport_bounds: tuple[int, int, int, int] | None = None,
    ) -> str:
        lines: list[str] = []
        fg = self._foreground
        if fg is not None:
            lines.append(f"FOREGROUND: {fg.title or '(untitled)'} [{fg.process}] hwnd={fg.hwnd}")
        else:
            lines.append("FOREGROUND: (unknown)")
        if self._open_windows:
            lines.append(
                "OPEN WINDOWS: " + "; ".join(self._open_windows[:_MAX_SUMMARY_WINDOWS])
            )
        if self._tabs:
            tabs = "; ".join(
                f"[{i + 1}] {t.title[:60]}" for i, t in enumerate(self._tabs[:_MAX_SUMMARY_TABS])
            )
            lines.append(f"CHROME TABS: {tabs}")
        if self._dialogs:
            lines.append("DIALOGS: " + "; ".join(self._dialogs))
        if self._focused_label:
            lines.append(f"FOCUSED CONTROL: {self._focused_label}")
        if include_elements:
            hwnd = fg.hwnd if fg is not None else 0
            elements = [
                el
                for el in self._elements.get(hwnd, [])
                if el.role != "canvas"
            ]
            if elements:
                # Prioritize primary workspace tools/swatches over secondary shapes & frame chrome.
                bounded = [el for el in elements if el.bounds != (0, 0, 0, 0)]
                pool = bounded if bounded else elements
                primary_items: list[ElementNode] = []
                secondary_items: list[ElementNode] = []
                frame_items: list[ElementNode] = []
                seen_names: set[tuple[str, tuple[int, int, int, int]]] = set()
                for el in pool:
                    low_name = el.name.strip().lower()
                    # Drop duplicate ButtonControl copies of Shapes listitems when adjacent.
                    dedup_key = (low_name, el.bounds)
                    if dedup_key in seen_names:
                        continue
                    seen_names.add(dedup_key)
                    if low_name in _FRAME_NOISE_NAMES:
                        frame_items.append(el)
                    elif low_name in _SECONDARY_CHROME_NAMES:
                        secondary_items.append(el)
                    else:
                        primary_items.append(el)
                ordered = (primary_items + secondary_items + frame_items)[:36]
                vb_ox, vb_oy, vb_w, vb_h = viewport_bounds or (0, 0, 0, 0)

                def _fmt_loc(el: ElementNode) -> str:
                    if el.bounds == (0, 0, 0, 0):
                        return ""
                    cx, cy = el.center
                    if vb_w > 1 and vb_h > 1:
                        nx = max(0, min(1000, round(((cx - vb_ox) / (vb_w - 1)) * 1000)))
                        ny = max(0, min(1000, round(((cy - vb_oy) / (vb_h - 1)) * 1000)))
                        return f" @norm({nx}, {ny})"
                    return f" @({cx}, {cy})"

                shown = "; ".join(
                    f"[{i + 1}] {element.role.replace('Control', '')} "
                    f"{element.name[:36]!r}{_fmt_loc(element)}"
                    for i, element in enumerate(ordered)
                )
                lines.append(f"ELEMENTS ({len(elements)}): {shown}")
        return "\n".join(lines)
