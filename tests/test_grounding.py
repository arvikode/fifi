"""Tests for DOM-ref-first browser grounding."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fifi.core.recorder import SessionRecorder
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.tools import fifi_harness as harness_module
from fifi.tools.fifi_harness import FifiHarness, ViewportCapture
from fifi.tools.mcp_bridge import PlaywrightPageItem


class _FakeMCP:
    """Minimal Playwright-backed MCP surface used by the harness grounding paths."""

    playwright_active = True
    playwright_enabled = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def can_reuse_existing_chrome(self) -> bool:
        return True

    def cached_playwright_items(
        self,
    ) -> tuple[str, str, list[PlaywrightPageItem], float]:
        return (
            "https://www.youtube.com",
            "YouTube",
            [
                PlaywrightPageItem(ref="e13", title="First video", role="Video"),
                PlaywrightPageItem(ref="e21", title="Search", role="Searchbox"),
            ],
            0.0,
        )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        self.calls.append((name, dict(arguments or {})))
        return "Clicked the element."


def _capture() -> ViewportCapture:
    return ViewportCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0frame", origin_x=0, origin_y=0, width=1280, height=720
    )


def _harness(mcp: _FakeMCP) -> FifiHarness:
    return FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "YouTube", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["YouTube"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )


def test_click_browser_ref_prefers_dom() -> None:
    mcp = _FakeMCP()
    harness = _harness(mcp)
    outcome = harness.execute_tool(
        "click_screen", {"x": 500, "y": 500, "label": "first video"}
    )
    assert "via browser DOM ref e13" in outcome.text
    assert mcp.calls == [("browser_click", {"target": "e13", "element": "First video"})]


def test_click_browser_ref_returns_none_without_match() -> None:
    mcp = _FakeMCP()
    harness = _harness(mcp)
    assert harness._click_browser_ref("nothing like this exists") is None
    assert mcp.calls == []


def test_planner_context_includes_fresh_accessible_foreground_controls(
    monkeypatch: Any,
) -> None:
    mcp = _FakeMCP()
    harness = _harness(mcp)
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda hwnd, **_kwargs: [
            ElementNode(
                hwnd,
                "button",
                "Work profile",
                bounds=(10, 20, 100, 60),
                invokable=True,
            ),
            ElementNode(
                hwnd,
                "button",
                "Personal profile",
                bounds=(120, 20, 210, 60),
                invokable=True,
            ),
        ],
    )

    context = harness.planner_screen_context()

    assert "Work profile" in context
    assert "Personal profile" in context


def test_click_fallback_records_grounding_and_coordinate_evidence(
    monkeypatch: Any, tmp_path: Path
) -> None:
    recorder = SessionRecorder(root_dir=tmp_path, enabled=True)
    session_dir = recorder.start_session()
    assert session_dir is not None
    mcp = _FakeMCP()
    mcp.playwright_active = False
    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(harness_module, "_collect_uia_elements", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        harness_module,
        "click_desktop_control",
        lambda target, app_hint="": f"Could not find control: {target}",
    )
    monkeypatch.setattr(harness_module.time, "sleep", lambda _seconds: None)
    harness = FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _button, _count: clicks.append((px, py)) or True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
        recorder=recorder,
    )

    outcome = harness.execute_tool(
        "click_screen", {"x": 60, "y": 260, "label": "Chat"}
    )

    events = [
        json.loads(line)
        for line in (session_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    diagnostics = [event for event in events if event["kind"] == "grounding_debug"]
    stages = {event["stage"]: event for event in diagnostics}
    assert stages["browser_dom_lookup"]["result"] == "skipped"
    assert stages["world_graph_lookup"]["result"] == "no_match"
    assert stages["uia_invoke"]["result"] == "not_clicked"
    assert stages["coordinate_click"]["requested_normalized"] == [60.0, 260.0]
    assert tuple(stages["coordinate_click"]["screen_point"]) == clicks[0]
    assert stages["click_result"]["result"] == "unchanged"
    assert len({event["trace_id"] for event in diagnostics}) == 1
    assert "WARN: Screen pixels look unchanged" in outcome.text


def test_click_does_not_use_coordinates_when_accessible_targets_conflict(
    monkeypatch: Any,
) -> None:
    mcp = _FakeMCP()
    clicks: list[tuple[int, int]] = []
    invocations: list[str] = []
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_args, **_kwargs: [
            ElementNode(
                7,
                "button",
                "Back from sign in",
                bounds=(0, 0, 0, 0),
                invokable=True,
            )
        ],
    )
    monkeypatch.setattr(harness_module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        harness_module,
        "click_desktop_control",
        lambda target, app_hint="": invocations.append(target) or f"Clicked {target}.",
    )
    harness = FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _button, _count: clicks.append((px, py)) or True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )

    outcome = harness.execute_tool(
        "click_screen",
        {"x": 70, "y": 260, "label": "Click the Chat icon in the Gmail sidebar"},
    )

    assert "[VERIFY:" in outcome.text
    assert "Back from sign in" in outcome.text
    assert "No click was made" in outcome.text
    assert invocations == []
    assert clicks == []


def test_browser_frame_controls_allow_screenshot_grounded_target(
    monkeypatch: Any,
) -> None:
    mcp = _FakeMCP()
    mcp.playwright_active = False
    clicks: list[tuple[int, int]] = []
    refinements: list[tuple[str, tuple[int, int]]] = []
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_args, **_kwargs: [
            ElementNode(7, "button", "Minimise", bounds=(0, 0, 0, 0)),
            ElementNode(7, "button", "Maximise", bounds=(0, 0, 0, 0)),
            ElementNode(7, "button", "Restore", bounds=(0, 0, 0, 0)),
        ],
    )
    monkeypatch.setattr(harness_module.time, "sleep", lambda _seconds: None)
    harness = FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _button, _count: clicks.append((px, py)) or True,
        vision_refine_fn=lambda _jpg, label, hint: (
            refinements.append((label, hint)) or (21, 315)
        ),
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )

    outcome = harness.execute_tool(
        "click_screen",
        {"x": 66, "y": 271, "label": "Click the Chat icon in the Gmail sidebar"},
    )

    expected_xy = harness_module.normalize_to_screen_px(
        21, 315, bounds=(0, 0, 1280, 720)
    )
    assert clicks == [expected_xy]
    assert refinements == [
        ("Click the Chat icon in the Gmail sidebar", (66, 271))
    ]
    assert "WARN: Screen pixels look unchanged" in outcome.text


def test_browser_frame_controls_still_block_without_visual_match(
    monkeypatch: Any,
) -> None:
    mcp = _FakeMCP()
    mcp.playwright_active = False
    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_args, **_kwargs: [
            ElementNode(7, "button", "Minimise", bounds=(0, 0, 0, 0))
        ],
    )
    harness = FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _button, _count: clicks.append((px, py)) or True,
        vision_refine_fn=lambda _jpg, _label, _hint: None,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )

    outcome = harness.execute_tool(
        "click_screen", {"x": 66, "y": 271, "label": "Chat"}
    )

    assert "No click was made" in outcome.text
    assert clicks == []


def test_browser_without_accessible_items_still_uses_visual_grounding(
    monkeypatch: Any,
) -> None:
    mcp = _FakeMCP()
    mcp.playwright_active = False
    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(
        harness_module, "_collect_uia_elements", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(harness_module.time, "sleep", lambda _seconds: None)
    harness = FifiHarness(
        mcp_bridge=mcp,  # type: ignore[arg-type]
        capture_fn=_capture,
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _button, _count: clicks.append((px, py)) or True,
        vision_refine_fn=lambda _jpg, _label, _hint: (21, 315),
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )

    outcome = harness.execute_tool(
        "click_screen", {"x": 66, "y": 271, "label": "Chat"}
    )

    assert clicks == [
        harness_module.normalize_to_screen_px(21, 315, bounds=(0, 0, 1280, 720))
    ]
    assert "WARN: Screen pixels look unchanged" in outcome.text


def test_uia_tree_scan_error_is_distinguished_from_no_match(monkeypatch: Any) -> None:
    class _Root:
        ControlTypeName = "WindowControl"
        Name = ""

        def GetChildren(self) -> list[Any]:
            raise RuntimeError("UIA provider unavailable")

    class _UIAutomation:
        @staticmethod
        def UIAutomationInitializerInThread() -> Any:
            class _Context:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *_args: Any) -> None:
                    return None

            return _Context()

        @staticmethod
        def ControlFromHandle(_hwnd: int) -> _Root:
            return _Root()

    monkeypatch.setattr(harness_module.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "uiautomation", _UIAutomation())
    errors: list[str] = []

    elements = harness_module._collect_uia_elements(7, on_error=errors.append)
    target_errors: list[str] = []
    target = harness_module._find_uia_target_norm_xy(
        7, "Chat", (0, 0, 1280, 720), on_error=target_errors.append
    )

    assert elements == []
    assert errors == ["child enumeration RuntimeError: UIA provider unavailable"]
    assert target is None
    assert target_errors == ["child enumeration RuntimeError: UIA provider unavailable"]


def test_world_elements_include_browser_dom_refs(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        harness_module, "_collect_uia_elements", lambda hwnd, **kwargs: []
    )
    harness = _harness(_FakeMCP())
    harness._refresh_world_state()
    harness._ensure_world_elements(force=True)
    snapshot = harness._world.snapshot()
    assert [element.name for element in snapshot.elements] == ["First video", "Search"]
    assert all(element.source == "browser" for element in snapshot.elements)


def test_resolve_element_prefers_browser_source() -> None:
    world = WorldStateTracker()
    world.update_elements(
        7,
        [
            ElementNode(window_hwnd=7, role="LinkControl", name="First video"),
            ElementNode(
                window_hwnd=7, role="Link", name="First video", source="browser"
            ),
        ],
    )
    resolved = world.resolve_element("first video")
    assert resolved is not None
    assert resolved.source == "browser"
