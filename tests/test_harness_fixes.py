"""Regression and end-to-end tests for planner-harness reliability fixes."""

from __future__ import annotations

import ctypes
import io
import json
import sys
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw

from fifi.core.cu_planner import ComputerUsePlanner, parse_planner_reply
from fifi.core.episodic_memory import EpisodicMemoryStore
from fifi.core.postconditions import WorldProbe, check_postcondition, strip_harness_context
from fifi.core.world_state import ElementNode, WorldStateTracker
from fifi.providers.computer_use_gemini import (
    ComputerUseResult,
    GeminiComputerUseProvider,
)
from fifi.tools import desktop_harness as dh
from fifi.tools import fifi_harness as harness_module
from fifi.tools.apps import close_desktop_app, open_desktop_app
from fifi.tools.cua_bridge import CuaDriverBridge, _expand_search_needles
from fifi.tools.fifi_harness import FifiHarness, ViewportCapture


def _make_solid_jpeg(
    width: int = 320,
    height: int = 180,
    bg: tuple[int, int, int] = (20, 20, 20),
    box: tuple[tuple[int, int, int, int], tuple[int, int, int]] | None = None,
) -> bytes:
    img = Image.new("RGB", (width, height), bg)
    if box is not None:
        rect, fill = box
        ImageDraw.Draw(img).rectangle(rect, fill=fill)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_target_label_propagates_from_live_ws_and_chat_planners(monkeypatch: Any) -> None:
    class _FakeWs:
        def __enter__(self) -> _FakeWs:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def send(self, _payload: str) -> None:
            return None

        def recv(self, timeout: float | None = None) -> str:
            del timeout
            if not hasattr(self, "_step"):
                self._step = 0
            self._step += 1
            if self._step == 1:
                return json.dumps({"setupComplete": {}})
            return json.dumps(
                {
                    "toolCall": {
                        "functionCalls": [
                            {
                                "id": "c1",
                                "name": "plan_action",
                                "args": {
                                    "action": "click_at",
                                    "target_label": "Chat",
                                    "intent": "Clicking the Chat icon in the left Gmail sidebar.",
                                    "intent_confidence": 96,
                                    "understood_intent": "Open Chat in Gmail",
                                    "clarification_question": "",
                                    "x": 55,
                                    "y": 272,
                                },
                            }
                        ]
                    }
                }
            )

    monkeypatch.setattr(
        "fifi.providers.computer_use_gemini._connect_live_websocket",
        lambda *_args, **_kwargs: _FakeWs(),
    )
    provider = GeminiComputerUseProvider(api_key="dummy-key", model="gemini-4-live")
    res = provider.plan_action(_make_solid_jpeg(), "open chat", 1920, 1080)
    assert res.target_label == "Chat"

    planner = ComputerUsePlanner(
        SimpleNamespace(plan_action=lambda *_a, **_kw: res),  # type: ignore[arg-type]
        lambda: SimpleNamespace(jpeg_bytes=_make_solid_jpeg(), width=1920, height=1080),
    )
    dec = planner.decide("open chat", [], None)
    assert dec.kind == "steps"
    assert dec.steps[0].args["label"] == "Chat"

    type_res = ComputerUseResult(
        action="type_text",
        intent="Type subject line",
        target_label="Subject",
        x_norm=0.4,
        y_norm=0.45,
        text="Hello world",
        intent_confidence=95,
        understood_intent="Enter Subject",
    )
    planner_type = ComputerUsePlanner(
        SimpleNamespace(plan_action=lambda *_a, **_kw: type_res),  # type: ignore[arg-type]
        lambda: SimpleNamespace(jpeg_bytes=_make_solid_jpeg(), width=1920, height=1080),
    )
    dec_type = planner_type.decide("enter subject", [], None)
    assert dec_type.steps[0].tool == "type_text"
    assert dec_type.steps[0].args["label"] == "Subject"

    chat_click = parse_planner_reply(
        json.dumps(
            {
                "action": "click",
                "x": 100,
                "y": 200,
                "label": "File",
                "reason": "Open File menu",
                "intent_confidence": 92,
                "understood_intent": "Open File menu",
                "clarification_question": "",
            }
        ),
        goal="open file menu",
    )
    assert chat_click.steps[0].args["label"] == "File"

    chat_type = parse_planner_reply(
        json.dumps(
            {
                "action": "type",
                "x": 500,
                "y": 400,
                "label": "Text Editor",
                "text": "abc",
                "press_enter": True,
                "intent_confidence": 92,
                "understood_intent": "Type abc",
                "clarification_question": "",
            }
        ),
        goal="type abc",
    )
    assert chat_type.steps[0].args == {
        "text": "abc",
        "press_enter": True,
        "label": "Text Editor",
        "x": 500,
        "y": 400,
    }


def test_send_unicode_text_checks_sendinput_count_and_no_coord_type_warns(
    monkeypatch: Any,
) -> None:
    from fifi.tools import screen as screen_mod

    monkeypatch.setattr(screen_mod.sys, "platform", "win32")
    fake_user32 = SimpleNamespace(SendInput=lambda *_args: 0)
    fake_windll = SimpleNamespace(user32=fake_user32)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    assert screen_mod.send_unicode_text("hi") is False

    # Type_text with no coordinates and unchanged screen must emit WARN when focus is unconfirmed.
    frame = _make_solid_jpeg(320, 180)
    cap = ViewportCapture(jpeg_bytes=frame, origin_x=0, origin_y=0, width=320, height=180)
    monkeypatch.setattr(harness_module, "send_unicode_text", lambda *_a, **_kw: True)
    harness = FifiHarness(
        capture_fn=lambda: cap,
        fg_fn=lambda: (9, "Notepad", "notepad.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Notepad"],
        focus_label_fn=lambda: "",
    )
    out = harness.execute_tool("type_text", {"text": "blocked text"})
    assert "[WARN: Screen pixels look unchanged" in out.text
    assert "[VERIFY: postcondition failed" in out.text


def test_desktop_top_band_and_non_browser_frame_controls(monkeypatch: Any, tmp_path: Any) -> None:
    assert "file" in _expand_search_needles("click the file menu")

    # CUA allows top-band (y=70, ny=65) elements when window is NOT a browser.
    cua = CuaDriverBridge(enabled=True, binary_path=tmp_path / "dummy.exe")
    monkeypatch.setattr("fifi.tools.cua_bridge._pid_from_hwnd", lambda hwnd: 101 if hwnd else None)
    monkeypatch.setattr(
        cua,
        "call_tool",
        lambda name, args, **_kw: (
            {
                "elements": [
                    {
                        "element_token": "np:1",
                        "role": "menuitem",
                        "label": "File",
                        "enabled": True,
                        "in_web_content": False,
                        "frame": {"x": 50, "y": 70, "w": 40, "h": 24},
                    }
                ]
            }
            if name == "get_window_state"
            else None
        ),
    )
    hit = cua.find_element(55, "Click the File menu", (0, 0, 1920, 1080), is_browser=False)
    assert hit is not None and hit[0] == "np:1"

    # inspect_window_tree retries unfiltered when query matches empty tree.
    seen_queries: list[str | None] = []

    def _mock_call(name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any] | None:
        del name
        q = args.get("query")
        seen_queries.append(q)
        if q:
            return {"tree_markdown": ""}
        return {"tree_markdown": "- [0] MenuItem 'File'"}

    monkeypatch.setattr(cua, "call_tool", _mock_call)
    tree = cua.inspect_window_tree(55, query="file menu")
    assert seen_queries == ["file menu", None]
    assert "MenuItem 'File'" in tree

    # Non-browser app with only window-frame controls invokes vision refinement instead of refusing.
    pre_frame = _make_solid_jpeg(320, 180)
    post_frame = _make_solid_jpeg(320, 180, box=((40, 20, 80, 50), (240, 240, 240)))
    caps = iter(
        [
            ViewportCapture(pre_frame, 0, 0, 320, 180),
            ViewportCapture(post_frame, 0, 0, 320, 180),
        ]
    )
    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_a, **_kw: [
            ElementNode(7, "button", "Minimise", bounds=(280, 0, 300, 20)),
            ElementNode(7, "button", "Close", bounds=(300, 0, 320, 20)),
        ],
    )
    monkeypatch.setattr(harness_module, "click_desktop_control", lambda *_a, **_kw: "not found")
    monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
    paint_harness = FifiHarness(
        capture_fn=lambda: next(caps, ViewportCapture(post_frame, 0, 0, 320, 180)),
        fg_fn=lambda: (7, "Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Paint"],
        click_fn=lambda px, py, _b, _c: clicks.append((px, py)) or True,
        vision_refine_fn=lambda _jpg, _lbl, _hint: (150, 80),
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    paint_out = paint_harness.execute_tool("click_screen", {"x": 500, "y": 500, "label": "Brushes"})
    assert len(clicks) == 1
    assert "No click was made" not in paint_out.text


def test_regional_uia_invoke_diff_rejects_background_animation(monkeypatch: Any) -> None:
    # MenuItem 'File' at top-left; background noise at bottom-right must not certify it.
    pre = _make_solid_jpeg(320, 180)
    post_bg_noise = _make_solid_jpeg(320, 180, box=((240, 130, 315, 175), (255, 255, 255)))
    caps = iter(
        [
            ViewportCapture(pre, 0, 0, 320, 180),
            ViewportCapture(post_bg_noise, 0, 0, 320, 180),
            ViewportCapture(post_bg_noise, 0, 0, 320, 180),
        ]
    )
    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_a, **_kw: [
            ElementNode(7, "menuitem", "File", bounds=(10, 20, 50, 40), invokable=True),
        ],
    )
    monkeypatch.setattr(harness_module, "click_desktop_control", lambda *_a, **_kw: "Clicked File.")
    monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
    harness = FifiHarness(
        capture_fn=lambda: next(caps, ViewportCapture(post_bg_noise, 0, 0, 320, 180)),
        fg_fn=lambda: (7, "Untitled - Notepad", "notepad.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Notepad"],
        click_fn=lambda px, py, _b, _c: clicks.append((px, py)) or True,
        focus_label_fn=lambda: "",
    )
    out = harness.execute_tool("click_screen", {"x": 500, "y": 500, "label": "File"})
    # Local region around File didn't change, so UIA invoke did not short-circuit.
    assert "(UIA invoke, no cursor)" not in out.text
    assert clicks == [(30, 30)]


def test_uia_control_variants_apostrophe_expand_hotkeys_and_apps_fallbacks(
    monkeypatch: Any,
) -> None:
    variants = dh._control_name_variants("Don't Save")
    assert "don't save" in variants
    assert "dont save" in variants

    expanded: list[str] = []

    class _FakeMenuItem:
        ControlType = 50011  # MenuItemControl

        def GetExpandCollapsePattern(self) -> Any:
            return SimpleNamespace(Expand=lambda: expanded.append("expand"))

        def GetInvokePattern(self) -> Any:
            return SimpleNamespace(Invoke=lambda: expanded.append("invoke"))

    class _FakeAuto:
        class ControlType:
            MenuItemControl = 50011
            ComboBoxControl = 50003

    monkeypatch.setitem(sys.modules, "uiautomation", _FakeAuto())
    assert dh._activate_uia_control(_FakeMenuItem()) is True
    assert expanded == ["expand"]

    assert dh._format_sendkeys_chord(["f11"]) == "{F11}"
    assert dh._format_sendkeys_chord(["ctrl", "shift", "t"]) == "{CTRL}({SHIFT}(t))"
    assert dh._parts_to_vk_codes(["f11"]) == [0x7A]

    # send_desktop_hotkey reports OS SendInput denial instead of pretending success.
    monkeypatch.setattr(dh, "_ensure_touchpoint_configured", lambda: None)
    monkeypatch.setattr("fifi.tools.desktop_harness.sys.platform", "win32")
    monkeypatch.setattr("fifi.tools.screen.send_hotkey", lambda *_vks: False)
    assert "Could not press" in dh.send_desktop_hotkey("f11")

    # close_desktop_app falls back to HWND close when tasklist misses.
    monkeypatch.setattr("fifi.tools.apps.sys.platform", "win32")
    monkeypatch.setattr("fifi.tools.apps._is_exe_running", lambda _e, _cf: False)
    closed_hwnds: list[int] = []
    remaining = [(88, "Untitled - Notepad", "notepad.exe")]
    monkeypatch.setattr(
        "fifi.tools.desktop_harness.list_matching_windows",
        lambda _hint: list(remaining),
    )

    def _mock_close_hwnd(hwnd: int) -> bool:
        closed_hwnds.append(hwnd)
        remaining.clear()
        return True

    monkeypatch.setattr("fifi.tools.desktop_harness.close_window_by_hwnd", _mock_close_hwnd)
    assert close_desktop_app("notepad") == "Closed notepad."
    assert closed_hwnds == [88]

    # open_desktop_app falls back cleanly on OSError (e.g. WinError 1920 on WindowsApps alias).
    started: list[str] = []
    monkeypatch.setattr("fifi.tools.desktop_harness.focus_window_reliable", lambda _n: 0)
    monkeypatch.setattr(
        "fifi.tools.apps.resolve_app_target",
        lambda *_a, **_kw: ("Mspaint", r"C:\WindowsApps\mspaint.exe"),
    )
    monkeypatch.setattr(
        "fifi.tools.apps.subprocess.Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(1920, "Access denied")),
    )
    monkeypatch.setattr(
        "fifi.tools.apps.os.startfile",
        lambda path: started.append(str(path)),
        raising=False,
    )
    open_desktop_app("mspaint")
    assert started == [r"C:\WindowsApps\mspaint.exe"]


def test_inspect_screen_ignores_failure_markers_in_past_episodes(
    monkeypatch: Any, tmp_path: Any
) -> None:
    primary = "VIEWPORT RIGHT NOW: Paint (mspaint.exe)"
    past = (
        "RELEVANT PAST EPISODES:\n"
        "- 2026-01-01 10:00 [failed] click File | outcome=[VERIFY: screen unchanged]"
    )
    full_text = f"{primary}\n{past}"
    assert strip_harness_context(full_text) == primary
    assert harness_module._looks_like_failure(full_text) is False
    verdict = check_postcondition("inspect_screen", {}, full_text, WorldProbe())
    assert verdict.status == "unverifiable"
    assert verdict.ok is True

    store = EpisodicMemoryStore(tmp_path / "episodes.db")
    store.remember(
        "inspect paint screen",
        app="mspaint.exe",
        actions="click_screen File",
        outcome="[VERIFY: screen unchanged]",
        success=False,
    )
    try:
        monkeypatch.setattr(harness_module, "_collect_uia_elements", lambda *_a, **_kw: [])
        monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
        frame = _make_solid_jpeg(320, 180)
        harness = FifiHarness(
            capture_fn=lambda: ViewportCapture(frame, 0, 0, 320, 180),
            fg_fn=lambda: (7, "Paint", "mspaint.exe", (0, 0, 320, 180)),
            windows_fn=lambda _o, _l: ["Paint"],
            focus_label_fn=lambda: "",
            episodic=store,
        )
        harness.set_turn_context(1, "inspect paint")
        out = harness.execute_tool("inspect_screen", {"query": "Save"})
        assert "RELEVANT PAST EPISODES:" in out.text
        assert "[failed]" in out.text
        assert "[VERIFY: screen unchanged]" in out.text
        assert "[VERIFY: postcondition failed" not in out.text
        assert harness_module._looks_like_failure(out.text) is False
    finally:
        store.close()


def test_world_state_resolve_element_is_foreground_window_only() -> None:
    tracker = WorldStateTracker()
    tracker.update_foreground(7, "Untitled - Paint", "mspaint.exe")
    tracker.update_elements(
        7, [ElementNode(7, "button", "Save", bounds=(0, 0, 20, 20))]
    )
    tracker.update_elements(
        99, [ElementNode(99, "button", "BackgroundOnly", bounds=(0, 0, 20, 20))]
    )
    assert tracker.resolve_element("BackgroundOnly") is None
    resolved = tracker.resolve_element("Save")
    assert resolved is not None
    assert resolved.name == "Save"
    assert resolved.window_hwnd == 7


def test_coordinate_only_paint_click_bypasses_grounding_and_warn(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_a, **_kw: [
            ElementNode(7, "button", "Save", bounds=(0, 0, 40, 20)),
            ElementNode(7, "button", "Fill", bounds=(40, 0, 80, 20)),
        ],
    )
    invoke_calls: list[str] = []

    def _record_invoke(*_args: Any, **_kwargs: Any) -> str:
        invoke_calls.append("invoke")
        return "Clicked."

    monkeypatch.setattr(harness_module, "click_desktop_control", _record_invoke)
    monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
    frames = [
        ViewportCapture(_make_solid_jpeg(320, 180), 0, 0, 320, 180),
        ViewportCapture(
            _make_solid_jpeg(320, 180, box=((112, 72, 136, 92), (240, 240, 240))),
            0,
            0,
            320,
            180,
        ),
        ViewportCapture(
            _make_solid_jpeg(320, 180, box=((124, 72, 148, 92), (240, 240, 240))),
            0,
            0,
            320,
            180,
        ),
        ViewportCapture(
            _make_solid_jpeg(320, 180, box=((112, 80, 136, 100), (240, 240, 240))),
            0,
            0,
            320,
            180,
        ),
    ]
    # Capture order per click is pre-frame then post-frame; repeat the last
    # frame for the pre-capture of clicks 2 and 3 by interleaving copies.
    capture_frames = [frames[0], frames[1], frames[1], frames[2], frames[2], frames[3]]
    caps = iter(capture_frames)
    last_frame = capture_frames[-1]
    clicks: list[tuple[int, int]] = []

    def _record_click(px: int, py: int, _btn: str, _count: int) -> bool:
        clicks.append((px, py))
        return True

    harness = FifiHarness(
        capture_fn=lambda: next(caps, last_frame),
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        click_fn=_record_click,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    coords = [(390, 457), (430, 457), (390, 497)]
    outs = [
        harness.execute_tool(
            "click_screen",
            {"x": x, "y": y, "label": "Dog nose", "coordinate_only": True},
        )
        for x, y in coords
    ]
    assert clicks == [(124, 82), (137, 82), (124, 89)]
    assert invoke_calls == []
    for out in outs:
        assert "could not ground" not in out.text.lower()
        assert "No click was made" not in out.text
        assert "[STOP:" not in out.text
        assert "[WARN: Screen pixels look unchanged" not in out.text


def test_drag_screen_app_name_foreground_lock(monkeypatch: Any) -> None:
    monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
    cap = ViewportCapture(_make_solid_jpeg(320, 180), 0, 0, 320, 180)
    drag_args: dict[str, Any] = {
        "start_x": 100,
        "start_y": 100,
        "end_x": 200,
        "end_y": 200,
        "label": "canvas stroke",
        "app_name": "paint",
    }
    antigravity = (99, "Antigravity", "antigravity.exe", (0, 0, 320, 180))
    paint = (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180))
    state: dict[str, tuple[int, str, str, tuple[int, int, int, int]]] = {
        "fg": antigravity
    }
    focused: list[str] = []
    drags: list[tuple[int, int, int, int]] = []

    def _record_drag(sx: int, sy: int, ex: int, ey: int) -> bool:
        drags.append((sx, sy, ex, ey))
        return True

    def _focus_paint(name: str) -> int:
        focused.append(name)
        state["fg"] = paint
        return paint[0]

    def _make_harness() -> FifiHarness:
        return FifiHarness(
            capture_fn=lambda: cap,
            fg_fn=lambda: state["fg"],
            windows_fn=lambda _o, _l: ["Paint"],
            drag_fn=_record_drag,
            focus_label_fn=lambda: "",
        )

    monkeypatch.setattr(harness_module, "focus_window_reliable", _focus_paint)
    out = _make_harness().execute_tool("drag_screen", dict(drag_args))
    assert focused == ["paint"]
    assert drags == [(32, 18, 64, 36)]
    assert "Could not focus 'paint'" not in out.text
    assert "Dragged" in out.text

    def _focus_fails(name: str) -> int:
        focused.append(name)
        return 0

    state["fg"] = antigravity
    focused.clear()
    drags.clear()
    monkeypatch.setattr(harness_module, "focus_window_reliable", _focus_fails)
    refused = _make_harness().execute_tool("drag_screen", dict(drag_args))
    assert focused == ["paint"]
    assert drags == []
    assert "Could not focus 'paint'" in refused.text


def test_drag_screen_batch_limit_executes_36_segments(monkeypatch: Any) -> None:
    monkeypatch.setattr(harness_module.time, "sleep", lambda _s: None)
    assert harness_module._MAX_DRAG_SEGMENTS == 36
    cap = ViewportCapture(_make_solid_jpeg(320, 180), 0, 0, 320, 180)
    drags: list[tuple[int, int, int, int]] = []

    def _record_drag(sx: int, sy: int, ex: int, ey: int) -> bool:
        drags.append((sx, sy, ex, ey))
        return True

    def _path(count: int) -> str:
        strokes = [f"{i * 10},{i * 10}->{i * 10 + 5},{i * 10 + 5}" for i in range(count)]
        return "; ".join(strokes)

    harness = FifiHarness(
        capture_fn=lambda: cap,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        drag_fn=_record_drag,
        focus_label_fn=lambda: "",
    )
    base_args: dict[str, Any] = {
        "start_x": 0,
        "start_y": 0,
        "end_x": 10,
        "end_y": 10,
        "label": "stroke batch",
    }
    out20 = harness.execute_tool("drag_screen", {**base_args, "path": _path(20)})
    assert len(drags) == 20
    assert "20 stroke(s)" in out20.text
    assert "[STOP:" not in out20.text

    drags.clear()
    out40 = harness.execute_tool("drag_screen", {**base_args, "path": _path(40)})
    assert len(drags) == 36
    assert "36 of 40 stroke(s)" in out40.text
    assert "[STOP:" not in out40.text
