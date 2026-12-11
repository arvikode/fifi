"""Tests for WinEvent-driven world-state freshness."""

from __future__ import annotations

from fifi.core.winevent import WinEventWatcher
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.tools.fifi_harness import FifiHarness, ViewportCapture


def _capture() -> ViewportCapture:
    return ViewportCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0frame", origin_x=0, origin_y=0, width=1280, height=720
    )


def test_world_state_dirty_flag_round_trip() -> None:
    world = WorldStateTracker()
    assert not world.is_dirty
    world.mark_dirty()
    assert world.is_dirty
    assert world.consume_dirty() is True
    assert world.consume_dirty() is False


def test_winevent_debounces_bursts() -> None:
    now = [100.0]
    seen: list[tuple[str, int]] = []
    watcher = WinEventWatcher(
        lambda kind, hwnd: seen.append((kind, hwnd)),
        debounce_sec=0.2,
        clock=lambda: now[0],
    )
    assert watcher.handle_event("foreground", 1) is True
    assert watcher.handle_event("name", 2) is False
    now[0] += 0.25
    assert watcher.handle_event("name", 3) is True
    assert seen == [("foreground", 1), ("name", 3)]


def test_winevent_callback_errors_do_not_propagate() -> None:
    def _boom(_kind: str, _hwnd: int) -> None:
        raise RuntimeError("bad callback")

    watcher = WinEventWatcher(_boom, debounce_sec=0.0)
    assert watcher.handle_event("create") is False


def test_harness_consumes_dirty_and_invalidates_elements() -> None:
    world = WorldStateTracker()
    world.update_elements(
        1, [ElementNode(window_hwnd=1, role="ButtonControl", name="Save")]
    )
    assert world.element_generation(1) == 1
    harness = FifiHarness(
        capture_fn=_capture,
        fg_fn=lambda: (1, "Paint", "mspaint.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Paint"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    world.mark_dirty()
    harness._refresh_world_state()
    assert not world.is_dirty
    assert world.element_generation(1) == 2
