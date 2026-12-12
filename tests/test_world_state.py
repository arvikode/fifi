"""Tests for the bounded world-state graph."""

from __future__ import annotations

from fifi.core.world_state import ElementNode, TabNode, WorldStateTracker
from fifi.tools.screen import ScreenSnapshot


def test_foreground_windows_tabs_and_summary() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(101, "Untitled - Paint", "mspaint.exe", (0, 0, 800, 600))
    tracker.update_open_windows(["YouTube - Google Chrome", "File Explorer"])
    tracker.update_tabs(
        [TabNode(202, "Inbox (1,592) - Gmail"), TabNode(202, "YouTube")]
    )
    tracker.set_dialogs(["Save As"])

    summary = tracker.compact_summary()
    assert "FOREGROUND: Untitled - Paint [mspaint.exe] hwnd=101" in summary
    assert "OPEN WINDOWS:" in summary
    assert "Inbox (1,592) - Gmail" in summary
    assert "CHROME TABS:" in summary
    assert "DIALOGS: Save As" in summary
    assert tracker.active_app() == "mspaint"


def test_fingerprint_changes_only_when_state_changes() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(1, "Paint", "mspaint.exe")
    first = tracker.fingerprint()
    assert tracker.fingerprint() == first

    tracker.update_foreground(1, "Paint", "mspaint.exe")
    assert tracker.fingerprint() == first

    tracker.update_tabs([TabNode(2, "Gmail")])
    assert tracker.fingerprint() != first


def test_find_tabs_scores_exact_and_alias_words() -> None:
    tracker = WorldStateTracker()
    tracker.update_tabs(
        [
            TabNode(1, "Inbox (1,592) - aravindmech.cbe@gmail.com - Gmail"),
            TabNode(1, "YouTube"),
            TabNode(2, "GitHub - fifi"),
        ]
    )
    matches = tracker.find_tabs("gmail")
    assert matches and "Gmail" in matches[0].title
    assert tracker.find_tabs("nothing-matches-this") == []
    assert tracker.find_tabs("") == []


def test_update_from_snapshot() -> None:
    tracker = WorldStateTracker()
    snapshot = ScreenSnapshot(
        foreground_hwnd=55,
        foreground_title="Inbox - Gmail",
        foreground_process="chrome.exe",
        foreground_rect=(0, 0, 1920, 1080),
        open_windows=["Paint", "Explorer"],
        browser_tabs=["Inbox - Gmail", "YouTube"],
    )
    tracker.apply_snapshot(snapshot)
    state = tracker.snapshot()
    assert state.foreground is not None
    assert state.foreground.hwnd == 55
    assert state.foreground.app == "chrome"
    assert state.open_windows == ["Paint", "Explorer"]
    assert [tab.title for tab in state.tabs] == ["Inbox - Gmail", "YouTube"]


def test_bounds_and_dedup() -> None:
    tracker = WorldStateTracker(max_windows=2, max_tabs=2)
    tracker.update_open_windows(["a", "b", "c"])
    assert tracker.snapshot().open_windows == ["a", "b"]

    tracker.update_tabs(
        [TabNode(1, "one"), TabNode(1, "one"), TabNode(1, "two"), TabNode(1, "three")]
    )
    assert [tab.title for tab in tracker.snapshot().tabs] == ["one", "two"]


def test_diff_reports_new_lines() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(1, "Paint", "mspaint.exe")
    assert tracker.diff()  # first call seeds the baseline
    assert tracker.diff() == []
    tracker.update_tabs([TabNode(1, "Gmail")])
    changes = tracker.diff()
    assert any("CHROME TABS" in line for line in changes)


def test_focus_is_part_of_state_and_fingerprint() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(1, "Gmail", "chrome.exe")
    before = tracker.fingerprint()
    tracker.update_focus("To recipients")
    assert tracker.fingerprint() != before
    assert tracker.snapshot().focused_label == "To recipients"
    assert "FOCUSED CONTROL: To recipients" in tracker.compact_summary()


def test_elements_are_indexed_resolved_and_versioned() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(7, "Gmail", "chrome.exe")
    generation = tracker.update_elements(
        7,
        [
            ElementNode(7, "button", "Compose", bounds=(10, 20, 110, 60)),
            ElementNode(7, "edit", "Subject", bounds=(0, 0, 100, 40)),
            ElementNode(7, "button", "Compose", bounds=(0, 0, 1, 1)),
        ],
    )
    assert generation == 1
    assert tracker.element_count(7) == 2  # duplicate key dropped

    compose = tracker.resolve_element("compose")
    assert compose is not None
    assert compose.name == "Compose"
    assert compose.center == (60, 40)
    assert tracker.resolve_element("subject", role="edit") is not None
    assert tracker.resolve_element("nothing-here") is None

    before = tracker.fingerprint()
    tracker.update_elements(
        7,
        [
            ElementNode(7, "button", "Compose", bounds=(10, 20, 110, 60)),
            ElementNode(7, "edit", "Subject", bounds=(0, 0, 100, 40)),
        ],
    )
    assert tracker.fingerprint() == before
    tracker.update_elements(7, [ElementNode(7, "button", "Send")])
    assert tracker.element_generation(7) == 3
    assert tracker.fingerprint() != before
    assert "ELEMENTS" in tracker.planner_context()


def test_element_matching_rejects_incidental_stopword_overlap() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(7, "Google sign in", "chrome.exe")
    tracker.update_elements(
        7,
        [ElementNode(7, "button", "Back from sign in", bounds=(0, 0, 0, 0))],
    )

    assert tracker.resolve_element("Click the Chat icon in the Gmail sidebar") is None

    tracker.update_elements(
        7,
        [ElementNode(7, "button", "Chat", bounds=(10, 20, 110, 60))],
    )
    match = tracker.resolve_element("Click the Chat icon in the Gmail sidebar")
    assert match is not None
    assert match.name == "Chat"


def test_elements_are_capped() -> None:
    tracker = WorldStateTracker()
    tracker.update_elements(
        1,
        [ElementNode(1, "button", f"button-{i}") for i in range(10)],
        max_elements=3,
    )
    assert tracker.element_count(1) == 3


def test_summary_truncates_to_budget() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(1, "x" * 500, "app.exe")
    summary = tracker.compact_summary(max_chars=60)
    assert len(summary) <= 60
    assert summary.endswith("...")
