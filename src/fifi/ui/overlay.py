"""Frameless always-on-top Apple/Gemini-Live floating capsule with scrollable transcript."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes
import math
import os
import re
import sys
from pathlib import Path
from typing import Literal

from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from fifi.config import OverlayConfig
from fifi.events import AgentState
from fifi.vision.gestures import GESTURE_GUIDE, HAND_CONNECTIONS, GestureObservation, HandTrack

_WM_HOTKEY = 0x0312
_HOTKEY_LISTEN_ID = 0x4649
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000
_VK_SPACE = 0x20

_SHADOW_PAD = 10
_DEFAULT_WIDTH = 680
_DEBUG_GESTURE_WIDTH = 860
_GESTURE_PANEL_WIDTH = 248
_MIN_WIDTH = 540
_MAX_WIDTH = 1280
_COMPACT_HEIGHT = 124
_DEFAULT_EXPANDED_HEIGHT = 330
_MIN_EXPANDED_HEIGHT = 200
_MAX_EXPANDED_HEIGHT = 740
_TOP_ROW_HEIGHT = 34
_COMPACT_DRAWER_HEIGHT = 56
_TEXT_COL_WIDTH = 136
_RESIZE_EDGE_PX = 18

_STATE_SURFACE: dict[AgentState, tuple[QColor, QColor, QColor]] = {
    # (top_bg, bottom_bg, hairline_border) — subtle frosted glass lift when listening.
    AgentState.IDLE: (
        QColor(24, 25, 31, 242),
        QColor(15, 16, 21, 242),
        QColor(255, 255, 255, 26),
    ),
    AgentState.LISTENING: (
        QColor(40, 44, 55, 246),
        QColor(27, 30, 39, 246),
        QColor(255, 255, 255, 56),
    ),
    AgentState.TRANSCRIBING: (
        QColor(34, 37, 46, 244),
        QColor(22, 24, 31, 244),
        QColor(255, 255, 255, 42),
    ),
    AgentState.THINKING: (
        QColor(33, 36, 45, 244),
        QColor(21, 23, 30, 244),
        QColor(255, 255, 255, 40),
    ),
    AgentState.SPEAKING: (
        QColor(32, 36, 45, 244),
        QColor(20, 23, 30, 244),
        QColor(255, 255, 255, 42),
    ),
    AgentState.MUTED: (
        QColor(22, 23, 28, 236),
        QColor(14, 15, 19, 236),
        QColor(255, 255, 255, 18),
    ),
    AgentState.ERROR: (
        QColor(42, 28, 32, 244),
        QColor(26, 17, 20, 244),
        QColor(248, 113, 113, 70),
    ),
}

_STATE_TITLE: dict[AgentState, str] = {
    AgentState.IDLE: "Fifi",
    AgentState.LISTENING: "Listening",
    AgentState.TRANSCRIBING: "Understanding",
    AgentState.THINKING: "Thinking",
    AgentState.SPEAKING: "Speaking",
    AgentState.MUTED: "Muted",
    AgentState.ERROR: "Notice",
}


class VoiceVisualizerWidget(QWidget):
    """Real-time horizontal wave: flat glowing line in silence, organic curves on live voice."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(56, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click wave or press Ctrl+Shift+Space to talk now")
        self._state = AgentState.IDLE
        self._phase = 0.0
        self._rms = 0.0
        self._amp = 0.0
        self._noise_floor = 0.0022
        self._speech_hold_ticks = 0

    def set_state(self, state: AgentState) -> None:
        self._state = state
        if state == AgentState.MUTED:
            self._speech_hold_ticks = 0
            self._rms = 0.0
            self._amp = 0.0
        self.update()

    def set_rms(self, rms: float, is_speech: bool = False) -> None:
        """React immediately to live mic audio while staying flat on ambient room silence."""
        if self._state == AgentState.MUTED:
            self._rms = 0.0
            return

        if not is_speech and rms < 0.01:
            self._noise_floor = max(0.001, min(0.006, self._noise_floor * 0.96 + rms * 0.04))

        active = is_speech or rms > max(0.0042, self._noise_floor * 1.9)
        if not active:
            target = 0.0
        else:
            above = max(0.0, rms - self._noise_floor)
            target = min(1.0, (above * 26.0) ** 0.62)
            if is_speech:
                target = max(0.24, target)
            self._speech_hold_ticks = 7

        self._rms = target
        if target > self._amp:
            self._amp = self._amp * 0.15 + target * 0.85
        self.update()

    def tick(self) -> None:
        """Advance smooth 60 FPS curve animation and settle cleanly back to a flat line."""
        if self._state == AgentState.MUTED:
            self._amp = 0.0
            self.update()
            return

        if self._state == AgentState.SPEAKING:
            step = 0.095
            target = 0.48 + 0.18 * math.sin(self._phase * 0.85)
            self._amp = self._amp * 0.82 + target * 0.18
        else:
            step = 0.09 if (self._amp > 0.02 or self._state == AgentState.THINKING) else 0.035
            target = self._rms if self._speech_hold_ticks > 0 else 0.0
            if target >= self._amp:
                self._amp = self._amp * 0.25 + target * 0.75
            else:
                self._amp = self._amp * 0.78 + target * 0.22
            if self._amp < 0.012 and self._speech_hold_ticks == 0:
                self._amp = 0.0

        self._phase = (self._phase + step) % (math.tau * 200.0)
        self._rms *= 0.80
        if self._speech_hold_ticks > 0:
            self._speech_hold_ticks -= 1
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        cy = h / 2.0
        margin = 2.5

        if self._state == AgentState.MUTED or self._amp <= 0.015:
            self._paint_flat_line(painter, margin, w - margin, cy)
            return

        self._paint_fluid_wave(painter, margin, w - margin, h, cy)

    def _paint_flat_line(
        self, painter: QPainter, x1: float, x2: float, cy: float
    ) -> None:
        if self._state == AgentState.MUTED:
            pen = QPen(
                QColor(161, 161, 170, 130),
                1.8,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
            painter.setPen(pen)
            painter.drawLine(QPointF(x1, cy), QPointF(x2, cy))
            return

        shimmer = 0.5 + 0.5 * math.sin(self._phase * 0.9)
        if self._state == AgentState.ERROR:
            c1 = c2 = c3 = QColor(248, 113, 113, 210)
        else:
            alpha = 215 if self._state == AgentState.LISTENING else 185
            c1 = QColor(125, 211, 252, alpha)
            c2 = QColor(165, 180, 252, alpha)
            c3 = QColor(226, 232, 240, alpha)

        glow = QLinearGradient(x1, cy, x2, cy)
        glow.setColorAt(0.0, QColor(c1.red(), c1.green(), c1.blue(), 40))
        glow.setColorAt(max(0.1, min(0.9, shimmer)), QColor(c2.red(), c2.green(), c2.blue(), 75))
        glow.setColorAt(1.0, QColor(c3.red(), c3.green(), c3.blue(), 40))
        painter.setPen(QPen(QBrush(glow), 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(x1, cy), QPointF(x2, cy))

        line_grad = QLinearGradient(x1, cy, x2, cy)
        line_grad.setColorAt(0.0, c1)
        line_grad.setColorAt(max(0.15, min(0.85, shimmer)), c2)
        line_grad.setColorAt(1.0, c3)
        painter.setPen(QPen(QBrush(line_grad), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(x1, cy), QPointF(x2, cy))

    def _paint_fluid_wave(
        self, painter: QPainter, x1: float, x2: float, h: float, cy: float
    ) -> None:
        max_px = (h * 0.42) * min(1.0, self._amp)
        layers = (
            (1.0, 0.0, QColor(52, 211, 153, 225), QColor(56, 189, 248, 225)),
            (0.70, 1.35, QColor(96, 165, 250, 175), QColor(192, 132, 252, 175)),
            (0.45, 2.65, QColor(244, 114, 182, 125), QColor(56, 189, 248, 125)),
        )
        steps = 26
        span = x2 - x1

        for scale, offset, c1, c2 in layers:
            path = QPainterPath()
            for i in range(steps + 1):
                u = i / float(steps)
                x = x1 + u * span
                envelope = math.sin(math.pi * u) ** 1.35
                y = cy + math.sin(u * math.tau * 1.6 - self._phase * 1.65 + offset) * (
                    max_px * scale * envelope
                )
                if i == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)

            grad = QLinearGradient(x1, cy, x2, cy)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(1.0, c2)
            painter.setPen(QPen(QBrush(grad), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)


class _ConversationTurnWidget(QWidget):
    """Gemini-Live chat row: right-aligned user speech bubble or left-aligned Fifi reply."""

    def __init__(
        self,
        speaker: Literal["user", "fifi"],
        parent: QWidget | None = None,
        max_bubble_width: int = 500,
    ) -> None:
        super().__init__(parent)
        self._speaker = speaker
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self._bubble = QFrame(self)
        self._bubble.setObjectName("UserTurnBubble" if speaker == "user" else "FifiTurnBubble")
        self._bubble.setMaximumWidth(max_bubble_width)
        self._bubble.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)

        layout = QVBoxLayout(self._bubble)
        layout.setContentsMargins(10, 5, 10, 6)
        layout.setSpacing(3)

        tag = QLabel("YOU" if speaker == "user" else "FIFI", self._bubble)
        tag.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        tag.setStyleSheet(
            "color: rgba(148, 163, 184, 215); letter-spacing: 0.6px;"
            if speaker == "user"
            else "color: rgba(125, 211, 252, 230); letter-spacing: 0.6px;"
        )
        layout.addWidget(tag)

        self._action_label = QLabel("", self._bubble)
        self._action_label.setWordWrap(True)
        self._action_label.setFont(QFont("Segoe UI", 8))
        self._action_label.setStyleSheet(
            "color: rgba(167, 243, 208, 225); background-color: rgba(52, 211, 153, 22); "
            "border-radius: 6px; padding: 3px 7px;"
        )
        self._action_label.hide()
        layout.addWidget(self._action_label)

        self._body = QLabel("", self._bubble)
        self._body.setWordWrap(True)
        self._body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._body.setFont(QFont("Segoe UI", 9))
        self._body.setStyleSheet(
            "color: rgba(241, 245, 249, 235);" if speaker == "user" else "color: #FFFFFF;"
        )
        layout.addWidget(self._body)

        if speaker == "user":
            row.addStretch(1)
            row.addWidget(self._bubble)
        else:
            row.addWidget(self._bubble)
            row.addStretch(1)

        self._actions: list[str] = []

    def set_max_bubble_width(self, width: int) -> None:
        self._bubble.setMaximumWidth(max(240, width))

    def set_text(self, text: str, *, live: bool = False) -> None:
        self._body.setText(text)
        if live and self._speaker == "user":
            self._body.setStyleSheet("color: rgba(226, 232, 240, 185); font-style: italic;")
        elif self._speaker == "user":
            self._body.setStyleSheet("color: rgba(241, 245, 249, 240); font-style: normal;")
        self._body.updateGeometry()
        self.updateGeometry()

    def add_action(self, summary: str) -> None:
        if summary and summary not in self._actions:
            self._actions.append(summary)
        self._action_label.setText("\n".join(self._actions))
        self._action_label.setVisible(bool(self._actions))
        self._action_label.updateGeometry()
        self.updateGeometry()


class _GesturePreviewWidget(QFrame):
    """Live mirrored debug webcam feed with 21-point hand skeleton and health metrics."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GesturePanel")
        self.setFixedWidth(_GESTURE_PANEL_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._image: QImage | None = None
        self._obs = GestureObservation()

    def update_frame(self, image: QImage | None, obs: GestureObservation) -> None:
        self._image = image
        self._obs = obs
        self.update()

    def _status_colors(self, obs: GestureObservation) -> tuple[QColor, QColor, QColor]:
        if obs.triggered or obs.is_open_palm:
            return (
                QColor(52, 211, 153, 240),
                QColor(209, 250, 229, 255),
                QColor(52, 211, 153, 140),
            )
        if obs.is_near_miss or obs.low_light:
            return (
                QColor(251, 191, 36, 240),
                QColor(254, 243, 199, 255),
                QColor(251, 191, 36, 130),
            )
        return (
            QColor(56, 189, 248, 225),
            QColor(224, 242, 254, 250),
            QColor(255, 255, 255, 26),
        )

    def _draw_skeleton(
        self,
        painter: QPainter,
        video_rect: QRectF,
        obs: GestureObservation,
        bone_color: QColor,
        dot_color: QColor,
        *,
        compact: bool,
    ) -> None:
        tracks = obs.hands or (
            (HandTrack(landmarks=obs.landmarks, gesture=obs.gesture, confidence=obs.confidence),)
            if obs.landmarks
            else ()
        )
        if not tracks:
            return
        conns = obs.connections or HAND_CONNECTIONS
        for h_idx, hand in enumerate(tracks):
            if not hand.landmarks:
                continue
            h_bone = bone_color if h_idx == 0 else QColor(192, 132, 252, 235)
            h_dot = dot_color if h_idx == 0 else QColor(243, 232, 255, 250)
            if hand.gesture == "Open_Palm" and obs.triggered:
                h_bone, h_dot = QColor(52, 211, 153, 240), QColor(209, 250, 229, 255)
            elif hand.is_pinching:
                h_bone, h_dot = QColor(251, 191, 36, 245), QColor(254, 243, 199, 255)

            pts = [
                QPointF(
                    video_rect.left() + max(0.0, min(1.0, x)) * video_rect.width(),
                    video_rect.top() + max(0.0, min(1.0, y)) * video_rect.height(),
                )
                for x, y in hand.landmarks
            ]
            painter.setPen(
                QPen(
                    h_bone,
                    1.3 if compact else 2.0,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                )
            )
            for i, j in conns:
                if 0 <= i < len(pts) and 0 <= j < len(pts):
                    painter.drawLine(pts[i], pts[j])

            painter.setPen(QPen(QColor(15, 23, 42, 220), 1.0))
            painter.setBrush(h_dot)
            for idx, pt in enumerate(pts):
                is_tip_or_wrist = idx in (0, 4, 8, 12, 16, 20)
                radius = (2.1 if is_tip_or_wrist else 1.4) if compact else (
                    3.8 if is_tip_or_wrist else 2.4
                )
                painter.drawEllipse(pt, radius, radius)

            if not compact and len(pts) > 8 and (hand.is_pinching or hand.gesture == "Pointing_Up"):
                ring_col = (
                    QColor(251, 191, 36, 235)
                    if hand.is_pinching
                    else QColor(56, 189, 248, 225)
                )
                painter.setPen(QPen(ring_col, 1.8))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pts[8], 7.0, 7.0)

    def _paint_compact(self, painter: QPainter, obs: GestureObservation) -> None:
        bone_color, dot_color, border_color = self._status_colors(obs)
        h = max(36.0, float(self.height()) - 8.0)
        video_rect = QRectF(5.0, 4.0, min(68.0, h * (4.0 / 3.0)), h)
        clip = QPainterPath()
        clip.addRoundedRect(video_rect, 7.0, 7.0)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(video_rect, QColor(9, 13, 22))
        if self._image is not None and not self._image.isNull():
            painter.drawImage(video_rect, self._image)
        self._draw_skeleton(painter, video_rect, obs, bone_color, dot_color, compact=True)
        painter.restore()

        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(video_rect, 7.0, 7.0)

        text_x = int(video_rect.right()) + 8
        text_w = max(40, self.width() - text_x - 8)
        font1 = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        painter.setFont(font1)
        hint = obs.health_hint or "Scanning for hand"
        painter.setPen(dot_color if obs.landmarks else QColor(226, 232, 240, 210))
        painter.drawText(
            text_x,
            21,
            QFontMetrics(font1).elidedText(hint, Qt.TextElideMode.ElideRight, text_w),
        )
        font2 = QFont("Segoe UI", 7)
        painter.setFont(font2)
        painter.setPen(QColor(148, 163, 184, 220))
        metrics = f"{obs.effective_fps:.0f}fps • {obs.inference_ms:.0f}ms • L{obs.mean_luma:.0f}"
        painter.drawText(
            text_x,
            39,
            QFontMetrics(font2).elidedText(metrics, Qt.TextElideMode.ElideRight, text_w),
        )

    def _paint_expanded(self, painter: QPainter, obs: GestureObservation) -> None:
        bone_color, dot_color, border_color = self._status_colors(obs)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bone_color)
        painter.drawEllipse(QPointF(14.0, 14.0), 3.2, 3.2)

        hdr_font = QFont("Segoe UI", 7, QFont.Weight.Bold)
        painter.setFont(hdr_font)
        painter.setPen(QColor(148, 163, 184, 230))
        painter.drawText(22, 18, "HAND TRACKER")

        mode_tag = f"{obs.effective_fps:.0f} FPS • {'BOOST' if obs.priority_active else 'IDLE'}"
        mode_w = QFontMetrics(hdr_font).horizontalAdvance(mode_tag) + 12
        mode_rect = QRectF(self.width() - mode_w - 8.0, 6.0, float(mode_w), 16.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(
            QColor(56, 189, 248, 36) if obs.priority_active else QColor(255, 255, 255, 18)
        )
        painter.drawRoundedRect(mode_rect, 6.0, 6.0)
        painter.setPen(QColor(125, 211, 252) if obs.priority_active else QColor(148, 163, 184))
        painter.drawText(mode_rect, Qt.AlignmentFlag.AlignCenter, mode_tag)

        avail_h = max(72.0, float(self.height()) - 70.0)
        vid_w = min(float(self.width()) - 16.0, avail_h * (4.0 / 3.0))
        vid_h = vid_w * 0.75
        vid_x = (float(self.width()) - vid_w) / 2.0
        video_rect = QRectF(vid_x, 26.0, vid_w, vid_h)

        clip = QPainterPath()
        clip.addRoundedRect(video_rect, 9.0, 9.0)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(video_rect, QColor(9, 13, 22))
        if self._image is not None and not self._image.isNull():
            painter.drawImage(video_rect, self._image)
        else:
            painter.setFont(QFont("Segoe UI", 8))
            painter.setPen(QColor(148, 163, 184, 190))
            painter.drawText(video_rect, Qt.AlignmentFlag.AlignCenter, "Warming camera feed...")

        self._draw_skeleton(painter, video_rect, obs, bone_color, dot_color, compact=False)

        raw_tag = obs.active_action or obs.gesture
        hand_count = len(obs.hands) or (1 if obs.landmarks else 0)
        badge_text = (
            f"{raw_tag.replace('_', ' ').upper()} {obs.confidence:.0%}"
            if raw_tag
            else (f"{hand_count} HAND{'S' if hand_count > 1 else ''}" if hand_count else "SCANNING")
        )
        badge_font = QFont("Segoe UI", 7, QFont.Weight.Bold)
        painter.setFont(badge_font)
        raw_badge_w = float(QFontMetrics(badge_font).horizontalAdvance(badge_text) + 12)
        badge_w = min(vid_w - 48.0, raw_badge_w)
        badge_rect = QRectF(video_rect.left() + 6.0, video_rect.top() + 6.0, badge_w, 16.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(9, 13, 22, 185))
        painter.drawRoundedRect(badge_rect, 5.0, 5.0)
        painter.setPen(dot_color)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

        if obs.streak > 0 or obs.triggered:
            st_text = f"{obs.streak}/{obs.required_streak}"
            st_rect = QRectF(video_rect.right() - 34.0, video_rect.top() + 6.0, 28.0, 16.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(16, 185, 129, 200) if obs.triggered else QColor(9, 13, 22, 185))
            painter.drawRoundedRect(st_rect, 5.0, 5.0)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(st_rect, Qt.AlignmentFlag.AlignCenter, st_text)
        painter.restore()

        painter.setPen(QPen(border_color, 1.1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(video_rect, 9.0, 9.0)

        footer_y = int(video_rect.bottom()) + 16
        text_w = max(80, self.width() - 18)
        hint_font = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        painter.setFont(hint_font)
        painter.setPen(
            QColor(167, 243, 208)
            if (obs.triggered or obs.is_open_palm)
            else (
                QColor(253, 230, 138)
                if (obs.low_light or obs.is_near_miss)
                else QColor(241, 245, 249)
            )
        )
        hint = obs.health_hint or "Show Open Palm to stop or pause"
        painter.drawText(
            9,
            footer_y,
            QFontMetrics(hint_font).elidedText(hint, Qt.TextElideMode.ElideRight, text_w),
        )

        meta_font = QFont("Segoe UI", 7)
        painter.setFont(meta_font)
        painter.setPen(QColor(148, 163, 184, 225))
        pts_total = sum(len(h.landmarks) for h in obs.hands) if obs.hands else len(obs.landmarks)
        meta = (
            f"{obs.inference_ms:.0f} ms  •  luma {obs.mean_luma:.0f}  •  "
            f"{hand_count}h/{pts_total}pt"
        )
        painter.drawText(
            9,
            footer_y + 15,
            QFontMetrics(meta_font).elidedText(meta, Qt.TextElideMode.ElideRight, text_w),
        )

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        painter.setPen(QPen(QColor(255, 255, 255, 20), 1.0))
        painter.setBrush(QColor(12, 15, 24, 200))
        painter.drawRoundedRect(rect, 13.0, 13.0)

        if self.height() < 120:
            self._paint_compact(painter, self._obs)
        else:
            self._paint_expanded(painter, self._obs)


class _GestureGuidePopup(QFrame):
    """Floating reference card listing supported 1- and 2-hand CPU gestures."""

    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GestureGuidePopup")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedWidth(360)
        self.setStyleSheet(
            """
            QFrame#GestureGuidePopup {
                background-color: rgba(18, 21, 31, 246);
                border: 1px solid rgba(125, 211, 252, 85);
                border-radius: 14px;
            }
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 11, 14, 12)
        layout.setSpacing(6)

        hdr = QHBoxLayout()
        title = QLabel("Hand Gestures (1 or 2 Hands • CPU Only)", self)
        title.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        title.setStyleSheet("color: #7DD3FC;")
        hdr.addWidget(title)
        hdr.addStretch(1)

        close_btn = QPushButton("x", self)
        close_btn.setFixedSize(20, 20)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,18); color: #E2E8F0; border: none; "
            "border-radius: 10px; font-weight: bold; } "
            "QPushButton:hover { background: rgba(255,255,255,36); color: #FFFFFF; }"
        )
        close_btn.clicked.connect(self._dismiss)
        hdr.addWidget(close_btn)
        layout.addLayout(hdr)

        for pose, desc, _code in GESTURE_GUIDE:
            row = QFrame(self)
            row.setStyleSheet(
                "background-color: rgba(255, 255, 255, 10); border-radius: 8px;"
            )
            rlay = QVBoxLayout(row)
            rlay.setContentsMargins(8, 5, 8, 5)
            rlay.setSpacing(1)
            plbl = QLabel(pose, row)
            plbl.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
            plbl.setStyleSheet("color: #A7F3D0; background: transparent;")
            dlbl = QLabel(desc, row)
            dlbl.setWordWrap(True)
            dlbl.setFont(QFont("Segoe UI", 8))
            dlbl.setStyleSheet("color: rgba(241, 245, 249, 220); background: transparent;")
            rlay.addWidget(plbl)
            rlay.addWidget(dlbl)
            layout.addWidget(row)

    def _dismiss(self) -> None:
        self.hide()
        self.closed.emit()


def _apply_noactivate_capture_exclusion(hwnd: int, *, transparent_mouse: bool = False) -> None:
    """Keep a floating Win32 HUD non-focusing and excluded from GDI screenshots."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        gwl_exstyle = -20
        ws_ex_noactivate = 0x08000000
        ws_ex_topmost = 0x00000008
        ws_ex_transparent = 0x00000020
        extra = ws_ex_noactivate | ws_ex_topmost | (ws_ex_transparent if transparent_mouse else 0)
        style = user32.GetWindowLongW(hwnd, gwl_exstyle)
        user32.SetWindowLongW(hwnd, gwl_exstyle, style | extra)
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            wda_excludefromcapture = 0x00000011
            with contextlib.suppress(Exception):
                user32.SetWindowDisplayAffinity(hwnd, wda_excludefromcapture)
    except Exception:
        pass


class TargetIndicatorOverlay(QWidget):
    """Skydive-style click-through cyan target ring/arrow excluded from screen capture."""

    show_target_signal = Signal(int, int, int, int, str)

    def __init__(self) -> None:
        super().__init__(None)
        self._sx = 0
        self._sy = 0
        self._ex = 0
        self._ey = 0
        self._label = ""
        self._origin_x = 0
        self._origin_y = 0
        self.setWindowTitle("Fifi Target Indicator")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self.show_target_signal.connect(self._on_show_target)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        with contextlib.suppress(Exception):
            _apply_noactivate_capture_exclusion(int(self.winId()), transparent_mouse=True)

    def _on_show_target(self, sx: int, sy: int, ex: int, ey: int, label: str) -> None:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        self._sx, self._sy, self._ex, self._ey = sx, sy, ex, ey
        self._label = label.strip()[:36]
        pad = 64
        x1 = min(sx, ex) - pad
        y1 = min(sy, ey) - pad
        x2 = max(sx, ex) + pad
        y2 = max(sy, ey) + pad
        self._origin_x, self._origin_y = x1, y1
        self.setGeometry(x1, y1, max(128, x2 - x1), max(128, y2 - y1))
        self.show()
        self.update()
        self._hide_timer.start(700)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        lsx = self._sx - self._origin_x
        lsy = self._sy - self._origin_y
        lex = self._ex - self._origin_x
        ley = self._ey - self._origin_y
        if (self._sx, self._sy) != (self._ex, self._ey):
            dash_pen = QPen(QColor(56, 189, 248, 220), 2.5, Qt.PenStyle.DashLine)
            painter.setPen(dash_pen)
            painter.drawLine(QPointF(lsx, lsy), QPointF(lex, ley))
        painter.setPen(QPen(QColor(56, 189, 248, 235), 2.5))
        painter.setBrush(QColor(56, 189, 248, 36))
        painter.drawEllipse(QPointF(lsx, lsy), 18.0, 18.0)
        if self._label:
            font = QFont("Segoe UI", 8)
            font.setBold(True)
            painter.setFont(font)
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(self._label) + 14
            pill = QRectF(max(4.0, lsx - tw / 2.0), max(4.0, lsy + 22.0), tw, 20.0)
            painter.setPen(QPen(QColor(56, 189, 248, 190), 1.0))
            painter.setBrush(QColor(15, 23, 42, 205))
            painter.drawRoundedRect(pill, 6.0, 6.0)
            painter.setPen(QColor(224, 242, 254))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._label)


class OverlayWindow(QWidget):
    """Resizable horizontal Apple/Gemini Live HUD with compact pill and scrollable transcript."""

    trigger_listen_requested = Signal()
    mode_selected = Signal(str)
    gestures_toggled = Signal(bool)
    voice_mode_changed = Signal(str)
    voice_re_enroll_requested = Signal()

    state_signal = Signal(object, str)
    audio_level_signal = Signal(float, bool)
    transcript_signal = Signal(str, bool, float)
    action_signal = Signal(str, str, str)
    response_chunk_signal = Signal(str, str, str)
    response_signal = Signal(str, str, float)
    error_signal = Signal(str, str)
    capture_screenshot_signal = Signal(str, str, int, int)
    screenshot_captured = Signal(str, str, int, int, int)
    gesture_preview_signal = Signal(object, object)

    def __init__(
        self,
        config: OverlayConfig,
        wake_word_label: str = "Hey Fifi",
        gestures_enabled: bool = True,
    ) -> None:
        super().__init__(None)
        self._config = config
        self._wake_word_label = wake_word_label
        self._gestures_enabled = bool(gestures_enabled)
        self._debug_mode = False
        self._state = AgentState.IDLE
        self._mode: Literal["wake_word", "continuous", "push_to_talk"] = "continuous"
        self._expanded = False
        self._preferred_width = _DEFAULT_WIDTH
        self._pre_debug_width = _DEFAULT_WIDTH
        self._preferred_expanded_height = _DEFAULT_EXPANDED_HEIGHT
        self._resizing_programmatically = False
        self._drag_offset: QPoint | None = None
        self._resize_mode = ""
        self._resize_origin_pos = QPoint()
        self._resize_origin_geom = self.geometry()
        self._user_moved = False
        self._hotkey_registered = False
        self._bubble_max_width = 500

        self._turn_widgets: list[_ConversationTurnWidget] = []
        self._active_user_turn: _ConversationTurnWidget | None = None
        self._active_fifi_turn: _ConversationTurnWidget | None = None
        self._auto_scroll_enabled = True
        self._programmatic_scroll = False

        self.setWindowTitle("Fifi")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setWindowOpacity(config.opacity)
        self.setMinimumSize(QSize(_MIN_WIDTH, _COMPACT_HEIGHT))
        self.setMaximumSize(QSize(_MAX_WIDTH, _COMPACT_HEIGHT))
        self.resize(QSize(_DEFAULT_WIDTH, _COMPACT_HEIGHT))

        self._build_ui()

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.timeout.connect(self._collapse_drawer)

        self.state_signal.connect(self._on_state)
        self.audio_level_signal.connect(self._on_audio_level)
        self.transcript_signal.connect(self._on_transcript)
        self.action_signal.connect(self._on_action)
        self.response_chunk_signal.connect(self._on_response_chunk)
        self.response_signal.connect(self._on_response)
        self.error_signal.connect(self._on_error)
        self.capture_screenshot_signal.connect(self._on_capture_screenshot_requested)
        self.gesture_preview_signal.connect(self._on_gesture_preview)

        self._apply_styles()
        self._set_standby_drawer_text()
        if config.expanded_by_default:
            self.set_expanded(True)
        self.reposition()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(_SHADOW_PAD, _SHADOW_PAD, _SHADOW_PAD, _SHADOW_PAD)
        outer.setSpacing(0)

        self._card = QFrame(self)
        self._card.setObjectName("IslandCard")
        self._card.setMouseTracking(True)
        self._card.installEventFilter(self)
        outer.addWidget(self._card)

        card_layout = QVBoxLayout(self._card)
        card_layout.setContentsMargins(12, 8, 12, 8)
        card_layout.setSpacing(6)

        top_bar = QFrame(self._card)
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(_TOP_ROW_HEIGHT)
        top_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        top_row = QHBoxLayout(top_bar)
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self._visualizer = VoiceVisualizerWidget(top_bar)
        self._visualizer.clicked.connect(self.trigger_listen_requested.emit)
        top_row.addWidget(self._visualizer, alignment=Qt.AlignmentFlag.AlignVCenter)

        text_frame = QFrame(top_bar)
        text_frame.setFixedWidth(_TEXT_COL_WIDTH)
        text_frame.setFixedHeight(32)
        text_col = QVBoxLayout(text_frame)
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)

        self._status_label = QLabel("Fifi", text_frame)
        self._status_label.setFont(QFont("Segoe UI Variable Display", 10, QFont.Weight.DemiBold))
        text_col.addWidget(self._status_label)

        self._sub_label = QLabel("", text_frame)
        self._sub_label.setFont(QFont("Segoe UI", 8))
        self._sub_label.setStyleSheet("color: rgba(245, 245, 247, 135);")
        text_col.addWidget(self._sub_label)

        top_row.addWidget(text_frame, alignment=Qt.AlignmentFlag.AlignVCenter)

        # Clean fixed-size Apple 2-option segmented switch: Wake Word | Always On
        self._segment = QFrame(top_bar)
        self._segment.setObjectName("SegmentedControl")
        self._segment.setFixedSize(172, 28)
        self._segment.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        seg_layout = QHBoxLayout(self._segment)
        seg_layout.setContentsMargins(3, 3, 3, 3)
        seg_layout.setSpacing(2)

        self._wake_btn = QPushButton("Wake Word", self._segment)
        self._wake_btn.setFixedSize(82, 22)
        self._wake_btn.setToolTip(f"Listen only after '{self._wake_word_label}'")
        self._wake_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._wake_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._wake_btn.clicked.connect(lambda: self.mode_selected.emit("wake_word"))
        seg_layout.addWidget(self._wake_btn)

        self._always_btn = QPushButton("Always On", self._segment)
        self._always_btn.setFixedSize(82, 22)
        self._always_btn.setToolTip("Respond whenever you speak without saying the wake word")
        self._always_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._always_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._always_btn.clicked.connect(lambda: self.mode_selected.emit("continuous"))
        seg_layout.addWidget(self._always_btn)

        top_row.addStretch(1)
        top_row.addWidget(self._segment, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._gesture_btn = QPushButton("Gestures", top_bar)
        self._gesture_btn.setCheckable(True)
        self._gesture_btn.setChecked(self._gestures_enabled)
        self._gesture_btn.setFixedSize(68, 26)
        self._gesture_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._gesture_btn.clicked.connect(self._on_gesture_clicked)
        top_row.addWidget(self._gesture_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._gesture_guide_popup = _GestureGuidePopup()
        self._gesture_guide_popup.closed.connect(self._on_guide_closed)

        self._gesture_info_btn = QPushButton("i", top_bar)
        self._gesture_info_btn.setObjectName("GestureInfoBtn")
        self._gesture_info_btn.setCheckable(True)
        self._gesture_info_btn.setFixedSize(24, 24)
        self._gesture_info_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gesture_info_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._gesture_info_btn.setToolTip(
            "Gesture Guide (click for full card):\n"
            + "\n".join(f"• {pose}: {desc}" for pose, desc, _ in GESTURE_GUIDE)
        )
        self._gesture_info_btn.clicked.connect(self._on_gesture_info_clicked)
        top_row.addWidget(self._gesture_info_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        # Clear self-explanatory toggle for the Gemini-Live scrollable conversation sheet
        self._expand_btn = QPushButton("Chat ▾", top_bar)
        self._expand_btn.setObjectName("ExpandBtn")
        self._expand_btn.setFixedSize(60, 26)
        self._expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._expand_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._expand_btn.setToolTip("Show live scrollable conversation transcript")
        self._expand_btn.clicked.connect(self.toggle_expanded)
        top_row.addWidget(self._expand_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        card_layout.addWidget(top_bar)

        # Dual-mode frosted bottom surface: Compact 1-turn preview OR Scrollable Gemini Live log
        self._drawer = QFrame(self._card)
        self._drawer.setObjectName("Drawer")
        self._drawer.setMouseTracking(True)
        self._drawer.installEventFilter(self)
        self._drawer.setMinimumHeight(_COMPACT_DRAWER_HEIGHT)
        self._drawer.setMaximumHeight(_COMPACT_DRAWER_HEIGHT)
        self._drawer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        drawer_outer = QVBoxLayout(self._drawer)
        drawer_outer.setContentsMargins(0, 0, 0, 0)
        drawer_outer.setSpacing(0)

        # 1) Compact mode pane
        self._compact_pane = QFrame(self._drawer)
        self._compact_pane.setObjectName("CompactPane")
        self._compact_pane.setMouseTracking(True)
        self._compact_pane.installEventFilter(self)
        compact_layout = QVBoxLayout(self._compact_pane)
        compact_layout.setContentsMargins(12, 7, 12, 7)
        compact_layout.setSpacing(2)
        compact_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self._prompt_label = QLabel("", self._compact_pane)
        self._prompt_label.setFont(QFont("Segoe UI", 9))
        self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 145);")
        compact_layout.addWidget(self._prompt_label)

        self._action_hint_label = QLabel("", self._compact_pane)
        self._action_hint_label.setFont(QFont("Segoe UI", 8))
        self._action_hint_label.setStyleSheet("color: rgba(167, 243, 208, 210);")
        self._action_hint_label.hide()
        compact_layout.addWidget(self._action_hint_label)

        self._reply_label = QLabel("", self._compact_pane)
        self._reply_label.setWordWrap(True)
        self._reply_label.setMaximumHeight(34)
        self._reply_label.setFont(QFont("Segoe UI Variable Display", 10, QFont.Weight.Medium))
        self._reply_label.setStyleSheet("color: #FFFFFF;")
        self._reply_label.hide()
        compact_layout.addWidget(self._reply_label)

        drawer_outer.addWidget(self._compact_pane)

        # 2) Expanded Gemini-Live scrollable conversation pane
        self._history_scroll = QScrollArea(self._drawer)
        self._history_scroll.setObjectName("HistoryScroll")
        self._history_scroll.setWidgetResizable(True)
        self._history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._history_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._history_scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._history_container = QWidget()
        self._history_container.setObjectName("HistoryContainer")
        self._history_layout = QVBoxLayout(self._history_container)
        self._history_layout.setContentsMargins(10, 10, 10, 10)
        self._history_layout.setSpacing(8)

        self._history_empty_label = QLabel(
            "Live conversation transcript appears here as you speak.",
            self._history_container,
        )
        self._history_empty_label.setWordWrap(True)
        self._history_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._history_empty_label.setFont(QFont("Segoe UI", 9))
        self._history_empty_label.setStyleSheet("color: rgba(245, 245, 247, 120); padding: 24px;")
        self._history_layout.addWidget(self._history_empty_label)
        self._history_layout.addStretch(1)

        self._history_scroll.setWidget(self._history_container)
        self._history_scroll.viewport().setMouseTracking(True)
        self._history_scroll.viewport().installEventFilter(self)
        vbar = self._history_scroll.verticalScrollBar()
        vbar.rangeChanged.connect(self._on_history_range_changed)
        vbar.valueChanged.connect(self._on_history_scroll_changed)
        self._history_scroll.hide()
        drawer_outer.addWidget(self._history_scroll, stretch=1)

        grip_row = QHBoxLayout()
        grip_row.setContentsMargins(0, 0, 4, 2)
        grip_row.addStretch(1)
        self._size_grip = QSizeGrip(self._drawer)
        self._size_grip.setFixedSize(12, 10)
        self._size_grip.setStyleSheet("background: transparent;")
        self._size_grip.setVisible(False)
        grip_row.addWidget(self._size_grip)
        drawer_outer.addLayout(grip_row)

        body_row = QHBoxLayout()
        body_row.setContentsMargins(0, 0, 0, 0)
        body_row.setSpacing(8)
        body_row.addWidget(self._drawer, stretch=1)

        self._gesture_panel = _GesturePreviewWidget(self._card)
        self._gesture_panel.hide()
        body_row.addWidget(self._gesture_panel)

        card_layout.addLayout(body_row, stretch=1)

    def _apply_styles(self) -> None:
        self._status_label.setText(_STATE_TITLE.get(self._state, "Fifi"))
        self._status_label.setStyleSheet("color: #F5F5F7; letter-spacing: 0.2px;")
        self._sub_label.setText(self._subtitle_for_state(self._state))

        wake_active = self._mode == "wake_word"
        always_active = self._mode == "continuous"
        self._wake_btn.setObjectName("SegActive" if wake_active else "SegInactive")
        self._always_btn.setObjectName("SegActive" if always_active else "SegInactive")
        self._gesture_btn.setObjectName(
            "GestureActive" if self._gestures_enabled else "GestureInactive"
        )
        self._gesture_btn.setToolTip(
            "Hand gestures ON — show open palm to stop Fifi or pause music (click to turn off)"
            if self._gestures_enabled
            else "Hand gestures OFF — click to enable webcam open-palm detection"
        )

        self._card.setStyleSheet(
            """
            QFrame#IslandCard, QFrame#TopBar, QFrame#CompactPane, QWidget#HistoryContainer {
                background-color: transparent;
            }
            QFrame#SegmentedControl {
                background-color: rgba(255, 255, 255, 16);
                border-radius: 14px;
            }
            QFrame#Drawer {
                background-color: rgba(255, 255, 255, 14);
                border: 1px solid rgba(255, 255, 255, 18);
                border-radius: 14px;
            }
            QScrollArea#HistoryScroll {
                background-color: transparent;
                border: none;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 6px 2px 6px 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 55);
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QFrame#UserTurnBubble {
                background-color: rgba(255, 255, 255, 20);
                border: 1px solid rgba(255, 255, 255, 18);
                border-radius: 12px;
            }
            QFrame#FifiTurnBubble {
                background-color: rgba(125, 211, 252, 16);
                border: 1px solid rgba(125, 211, 252, 26);
                border-radius: 12px;
            }
            QPushButton#SegActive {
                background-color: rgba(255, 255, 255, 38);
                color: #FFFFFF;
                border: none;
                border-radius: 11px;
                padding: 0px 4px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
            }
            QPushButton#SegInactive {
                background-color: transparent;
                color: rgba(245, 245, 247, 140);
                border: none;
                border-radius: 11px;
                padding: 0px 4px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 500;
            }
            QPushButton#SegInactive:hover {
                color: rgba(245, 245, 247, 225);
            }
            QPushButton#ExpandBtn {
                background-color: rgba(255, 255, 255, 16);
                color: rgba(245, 245, 247, 210);
                border: none;
                border-radius: 13px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
                padding: 0px 6px;
            }
            QPushButton#ExpandBtn:hover {
                background-color: rgba(255, 255, 255, 32);
                color: #FFFFFF;
            }
            QPushButton#GestureActive {
                background-color: rgba(52, 211, 153, 44);
                color: #A7F3D0;
                border: 1px solid rgba(52, 211, 153, 120);
                border-radius: 13px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
                padding: 0px 6px;
            }
            QPushButton#GestureActive:hover {
                background-color: rgba(52, 211, 153, 64);
                color: #D1FAE5;
            }
            QPushButton#GestureInactive {
                background-color: rgba(255, 255, 255, 16);
                color: rgba(245, 245, 247, 145);
                border: none;
                border-radius: 13px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 500;
                padding: 0px 6px;
            }
            QPushButton#GestureInactive:hover {
                background-color: rgba(255, 255, 255, 28);
                color: #FFFFFF;
            }
            QPushButton#GestureInfoBtn {
                background-color: rgba(255, 255, 255, 18);
                color: #7DD3FC;
                border: 1px solid rgba(125, 211, 252, 75);
                border-radius: 12px;
                font-family: "Segoe UI";
                font-size: 9pt;
                font-weight: 700;
                padding: 0px;
            }
            QPushButton#GestureInfoBtn:hover, QPushButton#GestureInfoBtn:checked {
                background-color: rgba(56, 189, 248, 48);
                color: #FFFFFF;
                border: 1px solid rgba(125, 211, 252, 160);
            }
            """
        )

    def _on_gesture_info_clicked(self, checked: bool) -> None:
        if checked:
            self._gesture_guide_popup.adjustSize()
            btn_h = self._gesture_info_btn.height() + 8
            anchor = self._gesture_info_btn.mapToGlobal(QPoint(0, btn_h))
            popup_w = self._gesture_guide_popup.width()
            px = anchor.x() - popup_w + self._gesture_info_btn.width()
            screen = QApplication.primaryScreen()
            if screen is not None:
                geom = screen.availableGeometry()
                px = max(geom.x() + 8, min(px, geom.right() - popup_w - 8))
            self._gesture_guide_popup.move(px, anchor.y())
            self._gesture_guide_popup.show()
        else:
            self._gesture_guide_popup.hide()

    def _on_guide_closed(self) -> None:
        self._gesture_info_btn.blockSignals(True)
        self._gesture_info_btn.setChecked(False)
        self._gesture_info_btn.blockSignals(False)

    def _on_gesture_clicked(self, checked: bool) -> None:
        self.set_gestures_enabled(checked)
        self.gestures_toggled.emit(bool(checked))

    def _sync_gesture_panel_visibility(self, *, adjust_width: bool) -> None:
        was_visible = not self._gesture_panel.isHidden()
        should_show = bool(self._debug_mode and self._gestures_enabled)
        self._gesture_panel.setVisible(should_show)
        if adjust_width and was_visible != should_show:
            self._resizing_programmatically = True
            try:
                if should_show:
                    if self._preferred_width < _DEBUG_GESTURE_WIDTH:
                        self._pre_debug_width = self._preferred_width
                        self._preferred_width = _DEBUG_GESTURE_WIDTH
                        self.resize(QSize(self._preferred_width, self.height()))
                elif (
                    self._preferred_width == _DEBUG_GESTURE_WIDTH
                    and self._pre_debug_width < _DEBUG_GESTURE_WIDTH
                ):
                    self._preferred_width = self._pre_debug_width
                    self.resize(QSize(self._preferred_width, self.height()))
                if not self._user_moved:
                    self.reposition()
            finally:
                self._resizing_programmatically = False
        self._sync_turn_widths(self.width())
        self.update()

    def set_gestures_enabled(self, enabled: bool) -> None:
        """Update the overlay's Gestures pill visual state and debug preview panel."""
        self._gestures_enabled = bool(enabled)
        self._gesture_btn.blockSignals(True)
        self._gesture_btn.setChecked(self._gestures_enabled)
        self._gesture_btn.blockSignals(False)
        if not self._gestures_enabled:
            self._gesture_panel.update_frame(None, GestureObservation())
        self._sync_gesture_panel_visibility(adjust_width=False)
        self._apply_styles()

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def toggle_expanded(self) -> None:
        """Toggle between the compact preview strip and scrollable Gemini-Live transcript."""
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._resizing_programmatically = True
        try:
            self._expanded = expanded
            self._expand_btn.setText("Hide ▴" if expanded else "Chat ▾")
            self._expand_btn.setToolTip(
                "Collapse transcript bar"
                if expanded
                else "Show live scrollable conversation transcript"
            )
            self._compact_pane.setVisible(not expanded)
            self._history_scroll.setVisible(expanded)
            self._size_grip.setVisible(expanded)
            target_w = max(_MIN_WIDTH, min(_MAX_WIDTH, self._preferred_width))
            if expanded:
                self._drawer.setMinimumHeight(80)
                self._drawer.setMaximumHeight(16777215)
                self.setMinimumSize(QSize(_MIN_WIDTH, _MIN_EXPANDED_HEIGHT))
                self.setMaximumSize(QSize(_MAX_WIDTH, _MAX_EXPANDED_HEIGHT))
                target_h = max(
                    _MIN_EXPANDED_HEIGHT,
                    min(_MAX_EXPANDED_HEIGHT, self._preferred_expanded_height),
                )
                self.resize(QSize(target_w, target_h))
            else:
                self._drawer.setMinimumHeight(_COMPACT_DRAWER_HEIGHT)
                self._drawer.setMaximumHeight(_COMPACT_DRAWER_HEIGHT)
                self.setMinimumSize(QSize(_MIN_WIDTH, _COMPACT_HEIGHT))
                self.setMaximumSize(QSize(_MAX_WIDTH, _COMPACT_HEIGHT))
                self.resize(QSize(target_w, _COMPACT_HEIGHT))
            if not self._user_moved and self._config.anchor == "bottom_center":
                self.reposition()
            if expanded:
                self._maybe_auto_scroll(force=True)
            self.update()
        finally:
            self._resizing_programmatically = False

    def _on_history_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._expanded and self._auto_scroll_enabled and maximum > 0:
            self._scroll_to_bottom()

    def _on_history_scroll_changed(self, value: int) -> None:
        if self._programmatic_scroll:
            return
        bar = self._history_scroll.verticalScrollBar()
        self._auto_scroll_enabled = (bar.maximum() - value) <= 48

    def _scroll_to_bottom(self) -> None:
        bar = self._history_scroll.verticalScrollBar()
        self._programmatic_scroll = True
        try:
            bar.setValue(bar.maximum())
        finally:
            self._programmatic_scroll = False

    def _maybe_auto_scroll(self, *, force: bool = False) -> None:
        if force:
            self._auto_scroll_enabled = True
        if not self._expanded or not self._auto_scroll_enabled:
            return
        self._history_layout.activate()
        self._history_container.adjustSize()
        self._scroll_to_bottom()
        QTimer.singleShot(0, self._scroll_to_bottom)
        QTimer.singleShot(30, self._scroll_to_bottom)

    def _append_turn_widget(self, speaker: Literal["user", "fifi"]) -> _ConversationTurnWidget:
        self._history_empty_label.hide()
        widget = _ConversationTurnWidget(
            speaker,
            self._history_container,
            max_bubble_width=self._bubble_max_width,
        )
        insert_idx = max(0, self._history_layout.count() - 1)
        self._history_layout.insertWidget(insert_idx, widget)
        self._turn_widgets.append(widget)
        while len(self._turn_widgets) > 40:
            oldest = self._turn_widgets.pop(0)
            self._history_layout.removeWidget(oldest)
            oldest.deleteLater()
        return widget

    def _ensure_active_user_turn(self) -> _ConversationTurnWidget:
        if self._active_user_turn is None:
            self._active_user_turn = self._append_turn_widget("user")
            self._active_fifi_turn = None
        return self._active_user_turn

    def _ensure_active_fifi_turn(self) -> _ConversationTurnWidget:
        if self._active_fifi_turn is None:
            self._active_fifi_turn = self._append_turn_widget("fifi")
        return self._active_fifi_turn

    def _subtitle_for_state(self, state: AgentState) -> str:
        suffix = " • DEBUG" if self._debug_mode else ""
        if state == AgentState.IDLE:
            if self._mode == "continuous":
                return f"Speak anytime{suffix}"
            return f'Say "{self._wake_word_label}"{suffix}'
        mapping = {
            AgentState.LISTENING: "Speak your command",
            AgentState.TRANSCRIBING: "Processing speech",
            AgentState.THINKING: "Preparing reply",
            AgentState.SPEAKING: "Responding aloud",
            AgentState.MUTED: "Mic muted",
            AgentState.ERROR: "Attention needed",
        }
        return f"{mapping.get(state, 'Ready')}{suffix}"

    def set_debug_mode(self, enabled: bool) -> None:
        """Show subtle DEBUG badge and live hand-tracker preview when enabled."""
        self._debug_mode = enabled
        self._sub_label.setText(self._subtitle_for_state(self._state))
        if not self._debug_mode:
            self._gesture_panel.update_frame(None, GestureObservation())
        self._sync_gesture_panel_visibility(adjust_width=True)

    def _on_gesture_preview(self, image_obj: object, obs_obj: object) -> None:
        if not self._debug_mode or not self._gestures_enabled:
            return
        img = image_obj if isinstance(image_obj, QImage) else None
        obs = obs_obj if isinstance(obs_obj, GestureObservation) else GestureObservation()
        self._gesture_panel.update_frame(img, obs)

    def _on_capture_screenshot_requested(
        self, path_str: str, phase: str, turn_seq: int, delay_ms: int
    ) -> None:
        if delay_ms > 0:
            QTimer.singleShot(
                delay_ms,
                lambda: self._grab_desktop_screenshot(path_str, phase, turn_seq),
            )
            return
        self._grab_desktop_screenshot(path_str, phase, turn_seq)

    def _grab_desktop_screenshot(self, path_str: str, phase: str, turn_seq: int) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        with contextlib.suppress(Exception):
            pix = screen.grabWindow(0)
            if pix.isNull():
                return
            if pix.width() > 1440:
                pix = pix.scaledToWidth(1440, Qt.TransformationMode.SmoothTransformation)
            out_path = Path(path_str)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if pix.save(str(out_path), "JPG", 75):
                self.screenshot_captured.emit(
                    phase, str(out_path), turn_seq, pix.width(), pix.height()
                )

    def _drawer_text_width(self) -> int:
        if self._drawer.width() > 120:
            return max(200, self._drawer.width() - 48)
        panel_pad = _GESTURE_PANEL_WIDTH + 8 if not self._gesture_panel.isHidden() else 0
        return max(200, self.width() - panel_pad - 72)

    def _elide_line(self, label: QLabel, text: str) -> str:
        return QFontMetrics(label.font()).elidedText(
            text, Qt.TextElideMode.ElideRight, self._drawer_text_width()
        )

    def _fit_two_lines(self, label: QLabel, text: str) -> str:
        clean = " ".join(text.split())
        fm = QFontMetrics(label.font())
        max_total = int(self._drawer_text_width() * 1.92)
        if fm.horizontalAdvance(clean) <= max_total:
            return clean
        return fm.elidedText(clean, Qt.TextElideMode.ElideRight, max_total)

    def _set_standby_drawer_text(self) -> None:
        self._reply_label.hide()
        self._reply_label.setText("")
        self._action_hint_label.hide()
        self._action_hint_label.setText("")
        if self._state == AgentState.MUTED:
            hint = "Microphone muted (unmute from tray)"
        elif self._mode == "continuous":
            hint = "Always On active — speak anytime"
        else:
            hint = f'Say "{self._wake_word_label}" or click the wave (▾ for transcript)'
        self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 130); font-style: italic;")
        self._prompt_label.setText(self._elide_line(self._prompt_label, hint))

    def set_mode_label(self, mode: Literal["wake_word", "continuous", "push_to_talk"]) -> None:
        self._mode = mode
        self._apply_styles()
        if not self._reply_label.isVisible() and self._state in {AgentState.IDLE, AgentState.MUTED}:
            self._set_standby_drawer_text()

    def _on_anim_tick(self) -> None:
        self._visualizer.tick()
        if self._state in {AgentState.THINKING, AgentState.TRANSCRIBING}:
            self.update()

    def _on_state(self, state: AgentState, detail: str) -> None:
        self._state = state
        self._visualizer.set_state(state)
        self._apply_styles()

        clean_detail = detail.strip()
        if (
            state in {AgentState.THINKING, AgentState.TRANSCRIBING, AgentState.ERROR}
            and clean_detail
        ):
            suffix = " • DEBUG" if self._debug_mode else ""
            shown_detail = (
                "Starting engine" if clean_detail.startswith("Starting") else clean_detail
            )
            self._sub_label.setText(self._elide_line(self._sub_label, f"{shown_detail}{suffix}"))
            if (
                state == AgentState.THINKING
                and clean_detail not in {"Thinking...", "Preparing reply"}
            ):
                self._collapse_timer.stop()
                self._reply_label.hide()
                self._action_hint_label.setText(
                    self._elide_line(self._action_hint_label, f"Working • {clean_detail}")
                )
                self._action_hint_label.show()
        elif (
            clean_detail in {"Follow-up ready — speak your next command", "Stopped — go ahead"}
            and state == AgentState.IDLE
        ):
            self._sub_label.setText(
                "Stopped — go ahead"
                if clean_detail == "Stopped — go ahead"
                else "Follow-up ready"
            )

        if state == AgentState.LISTENING:
            self._collapse_timer.stop()
            self._reply_label.hide()
            self._reply_label.setText("")
            self._action_hint_label.hide()
            self._action_hint_label.setText("")
            self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 155); font-style: italic;")
            self._prompt_label.setText("Listening for your words...")
        elif state in {AgentState.IDLE, AgentState.MUTED} and not self._collapse_timer.isActive():
            self._set_standby_drawer_text()
        self.update()

    def _on_audio_level(self, rms: float, is_speech: bool) -> None:
        self._visualizer.set_rms(rms, is_speech=is_speech)

    def _on_transcript(self, text: str, is_final: bool, latency_ms: float) -> None:
        del latency_ms
        self._collapse_timer.stop()
        is_new_turn = self._active_user_turn is None
        turn = self._ensure_active_user_turn()
        turn.set_text(text, live=not is_final)
        self._maybe_auto_scroll(force=is_new_turn or is_final)

        if is_final:
            self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 195); font-style: normal;")
            self._prompt_label.setText(self._elide_line(self._prompt_label, f'You: "{text}"'))
            # Freeze this user bubble so the next turn gets a new bubble cleanly.
            self._active_user_turn = None
            self._active_fifi_turn = None
            self._collapse_timer.start(int(self._config.transcript_hold_sec * 1000))
        else:
            self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 165); font-style: italic;")
            self._prompt_label.setText(self._elide_line(self._prompt_label, f'You: "{text}..."'))

    def _on_action(self, kind: str, detail: str, outcome: str) -> None:
        clean_kind = kind.removeprefix("tool:").removeprefix("mcp:").replace("_", " ").strip()
        raw_text = (outcome or detail).strip()
        if "### Page" in raw_text or "- Page Title:" in raw_text:
            title_m = re.search(r"-\s*Page Title:\s*(.+)", raw_text)
            raw_text = f"Page: {title_m.group(1).strip()}" if title_m else (detail or "Done.")
        first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
        if len(first_line) > 110:
            first_line = first_line[:107] + "..."
        summary = f"Action • {clean_kind}: {first_line}"
        fifi_turn = self._ensure_active_fifi_turn()
        fifi_turn.add_action(summary)
        self._maybe_auto_scroll()

        self._action_hint_label.setText(self._elide_line(self._action_hint_label, summary))
        if not self._reply_label.isVisible():
            self._action_hint_label.show()

    def _on_response_chunk(self, prompt: str, text_so_far: str, model: str) -> None:
        del model
        self._collapse_timer.stop()
        if prompt:
            self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 165); font-style: normal;")
            self._prompt_label.setText(self._elide_line(self._prompt_label, f'You: "{prompt}"'))

        fifi_turn = self._ensure_active_fifi_turn()
        fifi_turn.set_text(text_so_far)
        self._maybe_auto_scroll()

        self._action_hint_label.hide()
        self._reply_label.setText(self._fit_two_lines(self._reply_label, text_so_far))
        self._reply_label.show()

    def _on_response(self, prompt: str, reply: str, latency_ms: float) -> None:
        del latency_ms
        self._collapse_timer.stop()
        if prompt:
            self._prompt_label.setStyleSheet("color: rgba(245, 245, 247, 165); font-style: normal;")
            self._prompt_label.setText(self._elide_line(self._prompt_label, f'You: "{prompt}"'))

        fifi_turn = self._ensure_active_fifi_turn()
        fifi_turn.set_text(reply)
        self._active_fifi_turn = None
        self._active_user_turn = None
        self._maybe_auto_scroll()

        self._action_hint_label.hide()
        self._reply_label.setText(self._fit_two_lines(self._reply_label, reply))
        self._reply_label.show()
        self._collapse_timer.start(int(self._config.transcript_hold_sec * 1000))

    def _on_error(self, source: str, message: str) -> None:
        self._collapse_timer.stop()
        self._prompt_label.setStyleSheet("color: #FCA5A5; font-style: normal;")
        self._prompt_label.setText(self._elide_line(self._prompt_label, f"{source}: {message}"))
        self._reply_label.hide()
        fifi_turn = self._ensure_active_fifi_turn()
        fifi_turn.set_text(f"[{source}] {message}")
        self._active_fifi_turn = None
        self._maybe_auto_scroll()

    def _collapse_drawer(self) -> None:
        if self._state in {AgentState.IDLE, AgentState.MUTED}:
            self._set_standby_drawer_text()

    def reposition(self) -> None:
        """Snap capsule to configured top-center or bottom-center dock spot."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geom = screen.availableGeometry()
        x = geom.x() + (geom.width() - self.width()) // 2
        if self._config.anchor == "bottom_center":
            y = geom.y() + geom.height() - self.height() - self._config.margin_px + _SHADOW_PAD
        else:
            y = geom.y() + self._config.margin_px - _SHADOW_PAD
        self.move(x, y)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._ensure_win32_noactivate()
        self._register_global_hotkey()
        self.reposition()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._gesture_guide_popup.hide()
        self._unregister_global_hotkey()
        super().closeEvent(event)

    def _ensure_win32_noactivate(self) -> None:
        if sys.platform != "win32":
            return
        with contextlib.suppress(Exception):
            _apply_noactivate_capture_exclusion(int(self.winId()))

    def _register_global_hotkey(self) -> None:
        if sys.platform != "win32" or self._hotkey_registered:
            return
        try:
            hwnd = int(self.winId())
            ok = ctypes.windll.user32.RegisterHotKey(
                hwnd,
                _HOTKEY_LISTEN_ID,
                _MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT,
                _VK_SPACE,
            )
            self._hotkey_registered = bool(ok)
        except Exception:
            self._hotkey_registered = False

    def _unregister_global_hotkey(self) -> None:
        if sys.platform != "win32" or not self._hotkey_registered:
            return
        with contextlib.suppress(Exception):
            ctypes.windll.user32.UnregisterHotKey(int(self.winId()), _HOTKEY_LISTEN_ID)
        self._hotkey_registered = False

    def nativeEvent(
        self,
        eventType: QByteArray | bytes | bytearray | memoryview,
        message: int,
    ) -> tuple[bool, int]:
        if sys.platform == "win32" and message:
            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_LISTEN_ID:
                    self.trigger_listen_requested.emit()
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)  # type: ignore[return-value]

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype in {
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
        } and isinstance(event, QMouseEvent):
            local = self.mapFromGlobal(event.globalPosition().toPoint())
            edges = self._hit_test_resize_edges(local)
            if etype == QEvent.Type.MouseMove:
                if self._resize_mode and event.buttons() & Qt.MouseButton.LeftButton:
                    self._apply_drag_resize(event.globalPosition().toPoint())
                    return True
                if edges:
                    self._update_resize_cursor(edges)
                elif not self._resize_mode:
                    self.unsetCursor()
            elif etype == QEvent.Type.MouseButtonPress and (
                event.button() == Qt.MouseButton.LeftButton and edges
            ):
                self._start_resize(edges, event.globalPosition().toPoint())
                return True
            elif etype == QEvent.Type.MouseButtonRelease and self._resize_mode:
                self._resize_mode = ""
                return True
        return super().eventFilter(watched, event)

    def _sync_turn_widths(self, width: int) -> None:
        panel_pad = _GESTURE_PANEL_WIDTH + 8 if not self._gesture_panel.isHidden() else 0
        self._bubble_max_width = max(220, min(680, width - panel_pad - 160))
        for turn in self._turn_widgets:
            turn.set_max_bubble_width(self._bubble_max_width)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        w = self.width()
        h = self.height()
        self._sync_turn_widths(w)
        if not self._resizing_programmatically:
            self._preferred_width = w
            if self._expanded:
                self._preferred_expanded_height = h

    def _hit_test_resize_edges(self, pos: QPoint) -> str:
        edges = ""
        x, y, w, h = pos.x(), pos.y(), self.width(), self.height()
        if y >= h - _RESIZE_EDGE_PX and self._expanded:
            edges += "B"
        if x <= _RESIZE_EDGE_PX:
            edges += "L"
        elif x >= w - _RESIZE_EDGE_PX:
            edges += "R"
        return edges

    def _update_resize_cursor(self, edges: str) -> None:
        if edges == "BL":
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges == "BR":
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif "L" in edges or "R" in edges:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif "B" in edges:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def _start_resize(self, edges: str, global_pos: QPoint) -> None:
        self._resize_mode = edges
        self._resize_origin_pos = global_pos
        self._resize_origin_geom = self.geometry()

    def _apply_drag_resize(self, gpos: QPoint) -> None:
        dx = gpos.x() - self._resize_origin_pos.x()
        dy = gpos.y() - self._resize_origin_pos.y()
        orig = self._resize_origin_geom
        new_x, new_w, new_h = orig.x(), orig.width(), orig.height()
        if "R" in self._resize_mode:
            new_w = max(_MIN_WIDTH, min(_MAX_WIDTH, orig.width() + dx))
        elif "L" in self._resize_mode:
            clamped_w = max(_MIN_WIDTH, min(_MAX_WIDTH, orig.width() - dx))
            new_x = orig.right() - clamped_w + 1
            new_w = clamped_w
        if "B" in self._resize_mode and self._expanded:
            new_h = max(_MIN_EXPANDED_HEIGHT, min(_MAX_EXPANDED_HEIGHT, orig.height() + dy))
        self._user_moved = True
        self.setGeometry(new_x, orig.y(), new_w, new_h)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            edges = self._hit_test_resize_edges(pos)
            if edges:
                self._start_resize(edges, event.globalPosition().toPoint())
            else:
                self._resize_mode = ""
                g_pos = event.globalPosition().toPoint()
                self._drag_offset = g_pos - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        gpos = event.globalPosition().toPoint()
        if self._resize_mode and event.buttons() & Qt.MouseButton.LeftButton:
            self._apply_drag_resize(gpos)
            event.accept()
            return

        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._user_moved = True
            self.move(gpos - self._drag_offset)
            event.accept()
            return

        self._update_resize_cursor(self._hit_test_resize_edges(event.position().toPoint()))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_offset = None
        self._resize_mode = ""
        super().mouseReleaseEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        card_rect = QRectF(
            _SHADOW_PAD,
            _SHADOW_PAD,
            self.width() - 2 * _SHADOW_PAD,
            self.height() - 2 * _SHADOW_PAD,
        )
        radius = 22.0

        for step, alpha in ((8.0, 14), (5.0, 24), (2.5, 42)):
            shadow_rect = card_rect.adjusted(
                -step * 0.4, -step * 0.1 + 3.0, step * 0.4, step + 3.0
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(shadow_rect, radius + step * 0.4, radius + step * 0.4)

        top_color, bottom_color, rim_color = _STATE_SURFACE.get(
            self._state,
            _STATE_SURFACE[AgentState.IDLE],
        )
        surface_grad = QLinearGradient(card_rect.topLeft(), card_rect.bottomLeft())
        surface_grad.setColorAt(0.0, top_color)
        surface_grad.setColorAt(1.0, bottom_color)

        painter.setPen(QPen(rim_color, 1.0))
        painter.setBrush(QBrush(surface_grad))
        painter.drawRoundedRect(card_rect, radius, radius)

        inner_path = QPainterPath()
        inner_rect = card_rect.adjusted(1.0, 1.0, -1.0, -1.0)
        inner_path.addRoundedRect(inner_rect, radius - 1.0, radius - 1.0)
        painter.setClipPath(inner_path)
        highlight_end = QPointF(card_rect.left(), card_rect.top() + 18.0)
        highlight = QLinearGradient(card_rect.topLeft(), highlight_end)
        highlight.setColorAt(0.0, QColor(255, 255, 255, 18))
        highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
        top_band = QRectF(card_rect.left(), card_rect.top(), card_rect.width(), 18.0)
        painter.fillRect(top_band, highlight)

        if self._state in {AgentState.THINKING, AgentState.TRANSCRIBING}:
            bar_w = max(84.0, card_rect.width() * 0.28)
            travel = card_rect.width() + bar_w
            pos = ((self._visualizer._phase * 65.0) % travel) - bar_w
            bar_x = card_rect.left() + pos
            bar_rect = QRectF(bar_x, card_rect.top() + 1.0, bar_w, 3.0)
            bar_grad = QLinearGradient(bar_rect.topLeft(), bar_rect.topRight())
            c_left = QColor(56, 189, 248, 0)
            c_mid = (
                QColor(96, 165, 250, 235)
                if self._state == AgentState.THINKING
                else QColor(52, 211, 153, 235)
            )
            bar_grad.setColorAt(0.0, c_left)
            bar_grad.setColorAt(0.5, c_mid)
            bar_grad.setColorAt(1.0, c_left)
            painter.fillRect(bar_rect, bar_grad)
