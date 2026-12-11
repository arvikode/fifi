"""Tests for DOM-ref-first browser grounding."""

from __future__ import annotations

from typing import Any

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
