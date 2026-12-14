"""Machine-checkable postconditions for Fifi harness tools.

A tool outcome is only trustworthy if the world it claims to have changed can be
checked: a window exists or is gone, a URL loaded, focus landed in the expected
field, or the pixels actually moved.  Checks are deliberately three-state so a
missing sensor reports ``unverifiable`` instead of a false failure.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

PostconditionStatus = Literal["passed", "failed", "unverifiable"]

_HARD_FAILURE_MARKERS = ("[warn", "could not", "failed", "not found", "unable to")
_CONTEXT_SECTION_MARKERS = (
    "\nworld state:",
    "\nrelevant past episodes:",
    "\nrelevant memory vault",
    "\nworkflow skills & context:",
    "\nopen windows in background:",
)


def strip_harness_context(text: str) -> str:
    """Return only the primary action outcome text, omitting appended telemetry sections."""
    raw = text or ""
    low = raw.lower()
    cut = len(raw)
    for marker in _CONTEXT_SECTION_MARKERS:
        idx = low.find(marker)
        if idx != -1 and idx < cut:
            cut = idx
    return raw[:cut]


@dataclass(frozen=True, slots=True)
class WorldProbe:
    """What the harness can observe about the world right now."""

    foreground_title: str = ""
    foreground_process: str = ""
    open_windows: tuple[str, ...] = ()
    focused_label: str = ""
    browser_url: str = ""
    screen_changed: bool | None = None

    def mentions(self, target: str) -> bool:
        """Whether a window/process/title mentions the target (paint -> mspaint)."""
        needle = target.strip().lower()
        if not needle:
            return False
        haystack = " | ".join(
            (self.foreground_title, self.foreground_process, *self.open_windows)
        ).lower()
        return needle in haystack


@dataclass(frozen=True, slots=True)
class PostconditionResult:
    """Three-state outcome of a postcondition contract."""

    status: PostconditionStatus
    detail: str = ""

    @property
    def ok(self) -> bool:
        """False only for a confirmed contract violation."""
        return self.status != "failed"


def _passed(detail: str) -> PostconditionResult:
    return PostconditionResult("passed", detail)


def _failed(detail: str) -> PostconditionResult:
    return PostconditionResult("failed", detail)


def _unverifiable(detail: str) -> PostconditionResult:
    return PostconditionResult("unverifiable", detail)


def _check_window(args: Mapping[str, Any], probe: WorldProbe) -> PostconditionResult:
    action = str(args.get("action") or "").strip().lower()
    target = str(args.get("app_name") or "").strip()
    if not target:
        return _unverifiable("no app name was given")
    needle = target.lower()
    if action in {"open", "switch"}:
        active = " | ".join((probe.foreground_title, probe.foreground_process)).lower()
        if needle in active:
            return _passed(f"{target} is in the foreground")
        return _failed(f"{target} is not in the foreground")
    if action == "close":
        if probe.mentions(target):
            return _failed(f"{target} still appears to be open")
        return _passed(f"{target} is gone")
    return _unverifiable(f"window action {action or '(none)'} has no contract")


def _check_browser(args: Mapping[str, Any], probe: WorldProbe) -> PostconditionResult:
    action = str(args.get("action") or "").strip().lower()
    if action != "open_url":
        return _unverifiable(f"browser action {action or '(none)'} has no contract")
    value = str(args.get("value") or "").strip()
    if not value:
        return _unverifiable("no URL was given")
    if not probe.browser_url:
        return _unverifiable("browser URL is not observable")
    url = value if "://" in value else f"https://{value}"
    host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
    if host and host in probe.browser_url.lower():
        return _passed(f"browser is on {host}")
    return _failed(f"browser is on {probe.browser_url[:80]!r}, not {host!r}")


def _check_typing(args: Mapping[str, Any], probe: WorldProbe) -> PostconditionResult:
    label = str(args.get("label") or "").strip()
    if not probe.focused_label:
        return _unverifiable("focused control is not observable")
    if not label:
        return _unverifiable("no field label was given")
    if label.lower() in probe.focused_label.lower():
        return _passed(f"focus is in {probe.focused_label[:60]!r}")
    return _failed(
        f"focus is in {probe.focused_label[:60]!r}, not the requested {label!r}"
    )


def _check_pixels(
    tool: str, probe: WorldProbe
) -> PostconditionResult:
    if probe.screen_changed is None:
        return _unverifiable("screen change is not observable")
    if probe.screen_changed:
        return _passed("the screen changed")
    if tool == "scroll_screen":
        # The edge of a document produces no pixels but the action is not wrong.
        return _unverifiable("no visible change (already at the edge?)")
    return _failed("the screen did not change")


def check_postcondition(
    tool: str,
    args: Mapping[str, Any],
    outcome_text: str,
    probe: WorldProbe,
) -> PostconditionResult:
    """Evaluate the postcondition contract for one tool outcome."""
    low = strip_harness_context(outcome_text).lower()
    if any(marker in low for marker in _HARD_FAILURE_MARKERS):
        return _failed("the tool reported a warning or failure")

    if tool == "window_control":
        return _check_window(args, probe)
    if tool == "browser_action":
        return _check_browser(args, probe)
    if tool == "type_text":
        return _check_typing(args, probe)
    if tool in {"click_screen", "drag_screen", "scroll_screen"}:
        return _check_pixels(tool, probe)
    return _unverifiable(f"{tool} has no contract")
