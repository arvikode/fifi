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
from fifi.core.world_state import ElementNode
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
