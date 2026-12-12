"""Tests for machine-checkable tool postconditions."""

from __future__ import annotations

from fifi.core.postconditions import WorldProbe, check_postcondition
from fifi.tools.fifi_harness import FifiHarness, HarnessToolOutcome, ViewportCapture


def _capture(jpeg: bytes = b"\xff\xd8\xff\xe0frame") -> ViewportCapture:
    return ViewportCapture(
        jpeg_bytes=jpeg, origin_x=0, origin_y=0, width=1280, height=720
    )


def _harness(
    *,
    foreground: tuple[str, str] = ("Desktop", "explorer.exe"),
    windows: tuple[str, ...] = ("Desktop",),
    focus: str = "",
    jpeg: bytes = b"\xff\xd8\xff\xe0frame",
) -> FifiHarness:
    return FifiHarness(
        capture_fn=lambda: _capture(jpeg),
        fg_fn=lambda: (1, foreground[0], foreground[1], (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: list(windows),
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: focus,
    )


# ── pure contracts ──────────────────────────────────────────────────────────


def test_window_open_contract() -> None:
    probe = WorldProbe(foreground_title="Paint", foreground_process="mspaint.exe")
    result = check_postcondition(
        "window_control", {"action": "open", "app_name": "paint"}, "Opened Paint.", probe
    )
    assert result.status == "passed"

    background = WorldProbe(
        foreground_title="GitHub Copilot",
        foreground_process="github.exe",
        open_windows=("Paint",),
    )
    result = check_postcondition(
        "window_control", {"action": "open", "app_name": "paint"}, "Opened Paint.", background
    )
    assert result.status == "failed"

    missing = check_postcondition(
        "window_control", {"action": "open", "app_name": "paint"}, "Opened Paint.", WorldProbe()
    )
    assert missing.status == "failed"


def test_window_switch_requires_target_in_foreground() -> None:
    background = WorldProbe(
        foreground_title="GitHub Copilot",
        foreground_process="github.exe",
        open_windows=("Google Chrome",),
    )
    result = check_postcondition(
        "window_control",
        {"action": "switch", "app_name": "Chrome"},
        "Switched to Chrome.",
        background,
    )
    assert result.status == "failed"
    assert "not in the foreground" in result.detail

    foreground = WorldProbe(
        foreground_title="Gmail - Google Chrome",
        foreground_process="chrome.exe",
    )
    result = check_postcondition(
        "window_control",
        {"action": "switch", "app_name": "Chrome"},
        "Switched to Chrome.",
        foreground,
    )
    assert result.status == "passed"


def test_window_close_contract() -> None:
    still_open = WorldProbe(open_windows=("Paint",))
    result = check_postcondition(
        "window_control", {"action": "close", "app_name": "paint"}, "Closed.", still_open
    )
    assert result.status == "failed"

    gone = check_postcondition(
        "window_control", {"action": "close", "app_name": "paint"}, "Closed.", WorldProbe()
    )
    assert gone.status == "passed"


def test_browser_url_contract() -> None:
    probe = WorldProbe(browser_url="https://www.youtube.com/watch?v=1")
    good = check_postcondition(
        "browser_action", {"action": "open_url", "value": "youtube.com"}, "Navigated.", probe
    )
    assert good.status == "passed"

    bad = check_postcondition(
        "browser_action", {"action": "open_url", "value": "gmail.com"}, "Navigated.", probe
    )
    assert bad.status == "failed"

    unknown = check_postcondition(
        "browser_action", {"action": "open_url", "value": "gmail.com"}, "Navigated.", WorldProbe()
    )
    assert unknown.status == "unverifiable"


def test_typing_focus_contract() -> None:
    probe = WorldProbe(focused_label="Subject edit")
    good = check_postcondition("type_text", {"label": "Subject"}, "Typed.", probe)
    assert good.status == "passed"

    bad = check_postcondition("type_text", {"label": "To"}, "Typed.", probe)
    assert bad.status == "failed"

    unknown = check_postcondition("type_text", {"label": "To"}, "Typed.", WorldProbe())
    assert unknown.status == "unverifiable"


def test_pixel_contract_three_states() -> None:
    changed = WorldProbe(screen_changed=True)
    unchanged = WorldProbe(screen_changed=False)
    unknown = WorldProbe(screen_changed=None)
    assert check_postcondition("click_screen", {}, "Clicked.", changed).status == "passed"
    assert check_postcondition("click_screen", {}, "Clicked.", unchanged).status == "failed"
    assert check_postcondition("click_screen", {}, "Clicked.", unknown).status == "unverifiable"
    assert check_postcondition("scroll_screen", {}, "Scrolled.", unchanged).status == "unverifiable"


def test_tool_failure_short_circuits() -> None:
    result = check_postcondition(
        "window_control",
        {"action": "open", "app_name": "paint"},
        "Could not find window",
        WorldProbe(foreground_title="Paint"),
    )
    assert result.status == "failed"


# ── harness integration ────────────────────────────────────────────────────


def test_harness_appends_verified_verdict() -> None:
    harness = _harness(foreground=("Paint", "mspaint.exe"), windows=("Paint",))
    outcome = HarnessToolOutcome(text="Opened Paint.")
    result = harness._apply_postcondition(
        "window_control", {"action": "open", "app_name": "paint"}, outcome, None
    )
    assert "[VERIFIED: paint is in the foreground]" in result.text


def test_harness_appends_failed_verdict() -> None:
    harness = _harness(foreground=("Paint", "mspaint.exe"), windows=("Paint",))
    outcome = HarnessToolOutcome(text="Closed Paint.")
    result = harness._apply_postcondition(
        "window_control", {"action": "close", "app_name": "paint"}, outcome, None
    )
    assert "[VERIFY: postcondition failed" in result.text
    assert "still appears to be open" in result.text


def test_harness_pixel_verdict_uses_before_after() -> None:
    harness = _harness()
    before = b"\xff\xd8\xff\xe0before"
    after = b"\xff\xd8\xff\xe0after"
    outcome = HarnessToolOutcome(text="Clicked Save.", screenshot_jpeg=after)
    result = harness._apply_postcondition("click_screen", {}, outcome, before)
    assert "[VERIFIED: the screen changed]" in result.text

    unchanged = harness._apply_postcondition(
        "click_screen", {}, HarnessToolOutcome(text="Clicked Save.", screenshot_jpeg=before), before
    )
    assert "[VERIFY: postcondition failed" in unchanged.text
