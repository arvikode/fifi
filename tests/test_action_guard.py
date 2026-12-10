"""Tests for the harness action loop guard and vault field filling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fifi.core.vault import PiiVault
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
