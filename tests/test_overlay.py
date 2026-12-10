"""Offscreen Qt tests for the expandable Gemini-Live style Fifi overlay."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from fifi.config import OverlayConfig
from fifi.events import AgentState
from fifi.ui.overlay import OverlayWindow
from fifi.vision.gestures import GESTURE_GUIDE, GestureObservation, HandTrack


def test_overlay_fixed_width_expandable_transcript_and_live_stream(qtbot: object) -> None:
    overlay = OverlayWindow(
        OverlayConfig(transcript_hold_sec=1.0, expanded_by_default=True),
        wake_word_label="Hey Fifi",
    )
    qtbot.addWidget(overlay)  # type: ignore[attr-defined]

    flags = overlay.windowFlags()
    assert flags & Qt.WindowType.FramelessWindowHint
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
    assert overlay._status_label.text() == "Fifi"
    assert overlay._always_btn.objectName() == "SegActive"
    assert overlay._wake_btn.objectName() == "SegInactive"

    # Expanded mode defaults to a sleek horizontal rectangle (wide > tall * 1.8).
    expanded_size = overlay.size()
    assert overlay.is_expanded is True
    assert expanded_size.width() >= 600
    assert expanded_size.width() > int(expanded_size.height() * 1.8)
    assert overlay._wake_btn.width() == 82
    assert overlay._always_btn.width() == 82
    assert overlay._segment.height() == 28

    # Collapse to compact horizontal strip and verify compact height & toggle.
    overlay._expand_btn.click()
    assert overlay.is_expanded is False
    compact_size = overlay.size()
    assert compact_size.width() == expanded_size.width()
    assert compact_size.height() < expanded_size.height()

    selected_modes: list[str] = []
    overlay.mode_selected.connect(selected_modes.append)
    overlay._always_btn.click()
    overlay._wake_btn.click()
    assert selected_modes == ["continuous", "wake_word"]

    overlay.set_mode_label("continuous")
    assert overlay._always_btn.objectName() == "SegActive"
    assert overlay._wake_btn.objectName() == "SegInactive"

    # Silent noise stays dead flat; speech curves right away.
    overlay.audio_level_signal.emit(0.001, False)
    for _ in range(10):
        overlay._visualizer.tick()
    assert overlay._visualizer._amp == 0.0

    overlay.state_signal.emit(AgentState.LISTENING, "Listening...")
    overlay.audio_level_signal.emit(0.04, True)
    assert overlay._visualizer._amp > 0.2
    for _ in range(25):
        overlay._visualizer.tick()
    assert overlay._visualizer._amp == 0.0

    # Live interim transcription updates the active turn before finalizing cleanly.
    overlay.transcript_signal.emit("open youtube and", False, 40.0)
    assert len(overlay._turn_widgets) == 1
    assert "open youtube and..." in overlay._prompt_label.text()

    overlay.transcript_signal.emit("open youtube and search lo fi", True, 95.0)
    assert len(overlay._turn_widgets) == 1
    assert overlay._turn_widgets[0]._body.text() == "open youtube and search lo fi"
    assert "open youtube and search" in overlay._prompt_label.text()

    # Action chip + streaming response chunks build live before final response arrives.
    overlay.action_signal.emit("browser_search", "site=youtube", "Searched YouTube for lo fi.")
    overlay.response_chunk_signal.emit(
        "open youtube and search lo fi", "Opening YouTube.", "gemini-4-live"
    )
    assert overlay._reply_label.text() == "Opening YouTube."
    assert len(overlay._turn_widgets) == 2

    overlay.response_signal.emit(
        "open youtube and search lo fi",
        "Opening YouTube. Here are lo fi results.",
        0.1,
    )
    assert overlay._reply_label.isHidden() is False
    assert overlay.size() == compact_size

    # Explicit expand chevron opens scrollable Gemini-Live drawer, and user resize sticks.
    overlay._expand_btn.click()
    assert overlay.is_expanded is True
    assert overlay.width() == compact_size.width()
    assert overlay.height() > compact_size.height()
    assert overlay._history_scroll.isHidden() is False
    assert overlay._history_scroll.widgetResizable() is True

    overlay.resize(780, 320)
    overlay.show()
    QApplication.processEvents()
    assert overlay.width() == 780
    assert overlay.height() == 320
    assert overlay._turn_widgets[0]._bubble.maximumWidth() >= 580

    # Multiple turns populate scrollable history.
    for idx in range(6):
        overlay.transcript_signal.emit(f"question {idx}", True, 50.0)
        overlay.response_signal.emit(f"question {idx}", f"answer {idx}", 100.0)
    assert len(overlay._turn_widgets) >= 14

    overlay._expand_btn.click()
    assert overlay.is_expanded is False
    assert overlay.width() == 780
    assert overlay.height() == compact_size.height()

    for st in AgentState:
        overlay.state_signal.emit(st, st.value)
        overlay._visualizer.tick()
        overlay.repaint()
        overlay._visualizer.repaint()
        assert overlay.size().height() == compact_size.height()

    overlay.state_signal.emit(AgentState.IDLE, "")
    overlay._collapse_drawer()
    assert overlay._reply_label.isHidden() is True
    assert overlay.height() == compact_size.height()

    overlay.set_debug_mode(True)
    assert "DEBUG" in overlay._sub_label.text()
    overlay.set_debug_mode(False)
    assert "DEBUG" not in overlay._sub_label.text()

    # Action progress detail shows in subtitle + compact working pill without changing height.
    overlay.state_signal.emit(AgentState.THINKING, "Opening YouTube...")
    assert "Opening YouTube..." in overlay._sub_label.text()
    assert "Opening YouTube..." in overlay._action_hint_label.text()
    assert overlay._action_hint_label.isHidden() is False
    assert overlay.size().height() == compact_size.height()
    overlay.repaint()


def test_overlay_auto_scrolls_long_chat_and_truncates_snapshot_actions(qtbot: object) -> None:
    overlay = OverlayWindow(
        OverlayConfig(transcript_hold_sec=2.0, expanded_by_default=True),
        wake_word_label="Hey Fifi",
    )
    qtbot.addWidget(overlay)  # type: ignore[attr-defined]
    overlay.show()
    QApplication.processEvents()

    for idx in range(14):
        overlay.transcript_signal.emit(f"Question number {idx} about desktop tools", True, 50.0)
        overlay.response_signal.emit(
            f"Question number {idx} about desktop tools",
            f"Detailed reply line {idx}\nSecond line of reply number {idx}.",
            40.0,
        )

    overlay.transcript_signal.emit("Open Google", True, 30.0)
    overlay.action_signal.emit(
        "browser_open",
        "target=https://www.google.com",
        "### Page\n- Page URL: https://www.google.com/\n- Page Title: Google\n"
        '### Snapshot\n  - link "About" [ref=e4] [cursor=pointer]',
    )
    overlay.response_signal.emit("Open Google", "Opened Google in Chrome.", 80.0)

    qtbot.wait(60)  # type: ignore[attr-defined]
    QApplication.processEvents()

    bar = overlay._history_scroll.verticalScrollBar()
    assert bar.maximum() > 0
    assert bar.value() >= bar.maximum() - 4

    fifi_turns = [t for t in overlay._turn_widgets if t._speaker == "fifi"]
    last_action = fifi_turns[-1]._action_label.text()
    assert "Page: Google" in last_action
    assert "### Snapshot" not in last_action
    assert "[ref=" not in last_action


def test_overlay_gestures_pill_defaults_on_and_toggles_cleanly(qtbot: object) -> None:
    overlay = OverlayWindow(
        OverlayConfig(expanded_by_default=False),
        wake_word_label="Hey Fifi",
        gestures_enabled=True,
    )
    qtbot.addWidget(overlay)  # type: ignore[attr-defined]
    overlay.show()
    QApplication.processEvents()

    assert overlay._gesture_btn.isChecked() is True
    assert overlay._gesture_btn.objectName() == "GestureActive"
    assert not overlay._gesture_btn.geometry().intersects(overlay._segment.geometry())
    assert not overlay._gesture_btn.geometry().intersects(overlay._expand_btn.geometry())

    toggles: list[bool] = []
    overlay.gestures_toggled.connect(toggles.append)
    overlay._gesture_btn.click()
    assert toggles == [False]
    assert overlay._gesture_btn.isChecked() is False
    assert overlay._gesture_btn.objectName() == "GestureInactive"

    overlay._gesture_btn.click()
    assert toggles == [False, True]
    assert overlay._gesture_btn.isChecked() is True
    assert overlay._gesture_btn.objectName() == "GestureActive"


def test_overlay_debug_gesture_preview_shows_skeleton_and_respects_toggle(qtbot: object) -> None:
    overlay = OverlayWindow(
        OverlayConfig(expanded_by_default=True),
        wake_word_label="Hey Fifi",
        gestures_enabled=True,
    )
    qtbot.addWidget(overlay)  # type: ignore[attr-defined]
    assert overlay._gesture_panel.isHidden() is True

    overlay.set_debug_mode(True)
    overlay.show()
    QApplication.processEvents()
    assert overlay._gesture_panel.isVisible() is True
    assert overlay.width() >= 840

    img = QImage(128, 96, QImage.Format.Format_RGB888)
    img.fill(QColor(24, 34, 48))
    landmarks = tuple((0.25 + 0.02 * i, 0.25 + 0.015 * (i % 5)) for i in range(21))
    obs = GestureObservation(
        gesture="Open_Palm",
        confidence=0.89,
        is_open_palm=True,
        triggered=True,
        landmarks=landmarks,
        mean_luma=92.0,
        inference_ms=42.0,
        effective_fps=12.0,
        streak=2,
        required_streak=2,
        priority_active=True,
        health_hint="Open Palm confirmed (89%)",
        frame_width=128,
        frame_height=96,
    )
    overlay.gesture_preview_signal.emit(img, obs)
    QApplication.processEvents()
    overlay._gesture_panel.repaint()
    assert overlay._gesture_panel._obs.triggered is True
    assert len(overlay._gesture_panel._obs.landmarks) == 21

    # Collapsing to compact strip still renders miniature skeleton feed at compact height (124px).
    overlay._expand_btn.click()
    QApplication.processEvents()
    overlay._gesture_panel.repaint()
    assert overlay.is_expanded is False
    assert overlay.height() == 124
    assert overlay._gesture_panel.isVisible() is True

    # Toggling Gestures OFF immediately hides the debug camera preview panel.
    overlay._gesture_btn.click()
    QApplication.processEvents()
    assert overlay._gesture_panel.isVisible() is False


def test_overlay_two_hand_preview_and_gesture_info_popup(qtbot: object) -> None:
    overlay = OverlayWindow(OverlayConfig(expanded_by_default=True))
    qtbot.addWidget(overlay)  # type: ignore[attr-defined]
    overlay.set_debug_mode(True)
    overlay.set_gestures_enabled(True)
    overlay.show()
    QApplication.processEvents()

    info_rect = overlay._gesture_info_btn.geometry()
    assert info_rect.intersects(overlay._gesture_btn.geometry()) is False
    assert info_rect.intersects(overlay._expand_btn.geometry()) is False

    lm = tuple((0.2 + 0.02 * i, 0.5) for i in range(21))
    obs2 = GestureObservation(
        gesture="Pointing_Up",
        confidence=0.91,
        landmarks=lm,
        hands=(
            HandTrack("Left", "Pointing_Up", 0.91, lm),
            HandTrack("Right", "Thumb_Up", 0.85, lm),
        ),
        frame_width=320,
        frame_height=240,
    )
    frame = QImage(32, 24, QImage.Format.Format_RGB888)
    frame.fill(QColor(40, 48, 60))
    overlay.gesture_preview_signal.emit(frame, obs2)
    QApplication.processEvents()
    overlay._gesture_panel.repaint()
    assert len(overlay._gesture_panel._obs.hands) == 2

    assert overlay._gesture_guide_popup.isVisible() is False
    overlay._gesture_info_btn.click()
    QApplication.processEvents()
    assert overlay._gesture_guide_popup.isVisible() is True
    popup_labels = overlay._gesture_guide_popup.findChildren(type(overlay._status_label))
    labels_txt = " ".join(lbl.text() for lbl in popup_labels)
    for pose, _desc, _code in GESTURE_GUIDE:
        assert pose in labels_txt

    overlay._gesture_info_btn.click()
    QApplication.processEvents()
    assert overlay._gesture_guide_popup.isVisible() is False
