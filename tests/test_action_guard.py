"""Tests for the harness action loop guard and vault field filling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fifi.core.vault import PiiVault
from fifi.core.world_state import ElementNode
from fifi.tools.fifi_harness import FifiHarness, HarnessToolOutcome, ViewportCapture


class FakeCipher:
    def encrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)

    def decrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)


def _capture() -> ViewportCapture:
    return ViewportCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0same-screen",
        origin_x=0,
        origin_y=0,
        width=1280,
        height=720,
    )


def _harness(
    foreground: dict[str, str],
    *,
    vault: PiiVault | None = None,
    episodic: Any = None,
    focus: dict[str, str] | None = None,
) -> FifiHarness:
    return FifiHarness(
        capture_fn=_capture,
        fg_fn=lambda: (
            1,
            foreground["title"],
            foreground["process"],
            (0, 0, 1280, 720),
        ),
        windows_fn=lambda _own, _limit: [foreground["title"]],
        click_fn=lambda _px, _py, _btn, _cnt: True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=(lambda: focus["label"]) if focus is not None else (lambda: ""),
        vault=vault,
        episodic=episodic,
    )


def test_repeated_action_in_unchanged_state_is_blocked() -> None:
    harness = _harness({"title": "Untitled - Paint", "process": "mspaint.exe"})
    args = {"x": 500, "y": 500, "label": "Canvas"}

    first = harness.execute_tool("click_screen", args)
    second = harness.execute_tool("click_screen", args)

    assert not first.text.startswith("[STOP:")
    assert second.text.startswith("[STOP:")
    assert "screen state has not changed" in second.text


def test_state_change_allows_the_same_action_again() -> None:
    foreground = {"title": "Untitled - Paint", "process": "mspaint.exe"}
    harness = _harness(foreground)
    args = {"x": 500, "y": 500, "label": "Canvas"}

    harness.execute_tool("click_screen", args)
    assert harness.execute_tool("click_screen", args).text.startswith("[STOP:")

    foreground["title"] = "Saved - Paint"
    retry = harness.execute_tool("click_screen", args)
    assert not retry.text.startswith("[STOP:")


def test_new_turn_resets_the_loop_guard() -> None:
    harness = _harness({"title": "Paint", "process": "mspaint.exe"})
    args = {"x": 10, "y": 10, "label": "Canvas"}

    harness.execute_tool("click_screen", args)
    assert harness.execute_tool("click_screen", args).text.startswith("[STOP:")

    harness.set_turn_context(2, "click the canvas")
    assert not harness.execute_tool("click_screen", args).text.startswith("[STOP:")


def test_focus_change_counts_as_state_change() -> None:
    focus = {"label": "Search box"}
    harness = _harness({"title": "Gmail", "process": "chrome.exe"}, focus=focus)
    args = {"x": 300, "y": 300, "label": "Subject"}

    harness.execute_tool("click_screen", args)
    assert harness.execute_tool("click_screen", args).text.startswith("[STOP:")

    focus["label"] = "Subject"
    retry = harness.execute_tool("click_screen", args)
    assert not retry.text.startswith("[STOP:")


def test_type_text_refuses_when_focus_conflicts() -> None:
    focus = {"label": "To recipients"}
    harness = _harness({"title": "Gmail", "process": "chrome.exe"}, focus=focus)
    outcome = harness.execute_tool(
        "type_text", {"text": "hello", "label": "Subject", "x": 300, "y": 300}
    )
    assert outcome.text.startswith("[WARN: Refused to type")
    assert "instead of 'Subject'" in outcome.text


def test_fill_from_vault_never_echoes_the_value(tmp_path: Path) -> None:
    vault = PiiVault(tmp_path / "vault.json", FakeCipher())
    vault.unlock()
    vault.put("email", "secret@example.com", label="Email")
    harness = _harness({"title": "Gmail", "process": "chrome.exe"}, vault=vault)

    typed: list[dict[str, Any]] = []

    def fake_inner(name: str, args: dict[str, Any] | None = None) -> HarnessToolOutcome:
        typed.append({"name": name, **dict(args or {})})
        return HarnessToolOutcome(text=f"Typed {args['text']!r}" if args else "Typed")

    harness._execute_tool_inner = fake_inner  # type: ignore[method-assign]

    denied = harness._handle_fill_from_vault({"vault_key": "email"})
    assert "not used" in denied.text
    assert typed == []

    outcome = harness._handle_fill_from_vault(
        {"vault_key": "email", "label": "To", "confirm": True}
    )
    assert "secret@example.com" not in outcome.text
    assert "vault:email" in outcome.text
    assert typed[0]["text"] == "secret@example.com"
    assert typed[0]["label"] == "To"


def test_near_duplicate_retries_are_blocked() -> None:
    harness = _harness({"title": "Paint", "process": "mspaint.exe"})
    for x in (100, 110):
        out = harness.execute_tool("click_screen", {"x": x, "y": 200, "label": "Canvas"})
        assert not out.text.startswith("[STOP:")

    third = harness.execute_tool("click_screen", {"x": 120, "y": 200, "label": "Canvas"})
    assert third.text.startswith("[STOP:")
    assert "attempted 2 times" in third.text


def test_close_target_prefers_the_app_named_by_the_user(monkeypatch: Any) -> None:
    harness = _harness({"title": "Save As - Paint", "process": "explorer.exe"})
    harness.set_turn_context(1, "Just close the Paint.")
    closed: list[str] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.close_desktop_app",
        lambda app_name, force=False: closed.append(app_name) or f"Closed {app_name}.",
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _seconds: None)

    harness.execute_tool("window_control", {"action": "close"})
    assert closed == ["mspaint"]

    harness.set_turn_context(2, "close this")
    harness.execute_tool("window_control", {"action": "close"})
    assert closed[-1] == "explorer"


def test_uia_invoke_is_preferred_over_cursor(monkeypatch: Any) -> None:
    frames = iter([b"\xff\xd8pre", b"\xff\xd8post"])
    latest = {"bytes": b"\xff\xd8post"}

    def capture() -> ViewportCapture:
        latest["bytes"] = next(frames, latest["bytes"])
        return ViewportCapture(
            jpeg_bytes=latest["bytes"], origin_x=0, origin_y=0, width=1280, height=720
        )

    clicks: list[tuple[int, int]] = []
    harness = FifiHarness(
        capture_fn=capture,
        fg_fn=lambda: (1, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _btn, _cnt: clicks.append((px, py)) or True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "Compose",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.click_desktop_control",
        lambda target, app_hint="": "Clicked Compose.",
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _seconds: None)

    outcome = harness.execute_tool("click_screen", {"x": 500, "y": 500, "label": "Compose"})
    assert "UIA invoke, no cursor" in outcome.text
    assert clicks == []


def test_unverified_invoke_falls_back_to_cursor(monkeypatch: Any) -> None:
    same = b"\xff\xd8same"
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(
            jpeg_bytes=same, origin_x=0, origin_y=0, width=1280, height=720
        ),
        fg_fn=lambda: (1, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda _px, _py, _btn, _cnt: True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.click_desktop_control",
        lambda target, app_hint="": "Clicked Compose.",
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _seconds: None)

    outcome = harness.execute_tool("click_screen", {"x": 500, "y": 500, "label": "Compose"})
    assert "UIA invoke" not in outcome.text
    assert harness._invoke_failures["compose"] == 1


def test_cursor_used_when_invoke_consistently_fails(monkeypatch: Any) -> None:
    same = b"\xff\xd8same"
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(
            jpeg_bytes=same, origin_x=0, origin_y=0, width=1280, height=720
        ),
        fg_fn=lambda: (1, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda _px, _py, _btn, _cnt: True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    harness._invoke_failures["compose"] = 2
    invoke_calls: list[str] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.click_desktop_control",
        lambda target, app_hint="": invoke_calls.append(target) or "Clicked Compose.",
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _seconds: None)

    harness.execute_tool("click_screen", {"x": 500, "y": 500, "label": "Compose"})
    assert invoke_calls == []


def test_world_graph_element_bounds_drive_cursor_fallback(monkeypatch: Any) -> None:
    same = b"\xff\xd8same"
    clicks: list[tuple[int, int]] = []
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(
            jpeg_bytes=same, origin_x=0, origin_y=0, width=1280, height=720
        ),
        fg_fn=lambda: (7, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        click_fn=lambda px, py, _btn, _cnt: clicks.append((px, py)) or True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness._collect_uia_elements",
        lambda hwnd, max_items=200, **_kwargs: [
            ElementNode(hwnd, "button", "Compose", bounds=(100, 200, 300, 260))
        ],
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.click_desktop_control",
        lambda target, app_hint="": "Could not find control.",
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _seconds: None)

    harness.execute_tool("click_screen", {"x": 1, "y": 1, "label": "Compose"})
    assert clicks == [(200, 230)]


def test_auth_page_click_is_refused_with_handoff() -> None:
    clicks: list[tuple[int, int]] = []
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(
            jpeg_bytes=b"\xff\xd8same", origin_x=0, origin_y=0, width=1280, height=720
        ),
        fg_fn=lambda: (
            1,
            "Authenticate Your Email Address - Gmail - Google Chrome",
            "chrome.exe",
            (0, 0, 1280, 720),
        ),
        windows_fn=lambda _own, _limit: ["Authenticate Your Email Address - Gmail"],
        click_fn=lambda px, py, _btn, _cnt: clicks.append((px, py)) or True,
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    outcome = harness.execute_tool("click_screen", {"x": 77, "y": 214, "label": "Chat"})
    assert "authentication/verification" in outcome.text
    assert clicks == []


def test_numeric_tab_switch_resolves_to_title(monkeypatch: Any) -> None:
    seen: list[str] = []
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(
            jpeg_bytes=b"\xff\xd8same", origin_x=0, origin_y=0, width=1280, height=720
        ),
        fg_fn=lambda: (1, "Gmail", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Gmail"],
        tab_switch_fn=lambda query: seen.append(query)
        or f"Switched Chrome tab to '{query}'.",
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness._enumerate_chrome_tabs_via_uia",
        lambda: [(1, "Inbox - Gmail", None)],
    )
    harness.execute_tool("browser_action", {"action": "switch_tab", "value": "1"})
    assert seen == ["Inbox - Gmail"]


def test_fill_from_vault_without_vault_is_refused() -> None:
    harness = _harness({"title": "Gmail", "process": "chrome.exe"})
    outcome = harness._handle_fill_from_vault({"vault_key": "email"})
    assert "not available" in outcome.text


def test_inspect_screen_includes_world_episodic_and_vault_context(tmp_path: Path) -> None:
    from fifi.core.episodic_memory import EpisodicMemoryStore

    vault = PiiVault(tmp_path / "vault.json", FakeCipher())
    vault.unlock()
    vault.put("email", "hidden@example.com", label="Email")
    episodic = EpisodicMemoryStore(tmp_path / "episodes.db")
    episodic.remember("open paint", app="mspaint", outcome="opened")

    harness = _harness(
        {"title": "Untitled - Paint", "process": "mspaint.exe"},
        vault=vault,
        episodic=episodic,
    )
    harness.set_turn_context(1, "open paint")
    outcome = harness.execute_tool("inspect_screen", {})

    assert "WORLD STATE:" in outcome.text
    assert "FOREGROUND: Untitled - Paint" in outcome.text
    assert "RELEVANT PAST EPISODES:" in outcome.text
    assert "AVAILABLE VAULT FIELDS" in outcome.text
    assert "hidden@example.com" not in outcome.text

    recorded = episodic.recent(limit=1)[0]
    assert recorded.actions.startswith("inspect_screen")
    episodic.close()
