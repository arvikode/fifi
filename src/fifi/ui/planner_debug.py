"""Frameless always-on-top Fifi Planner Debug overlay with Short/Long trace inspection."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sys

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
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from fifi.core.planner_trace import (
    PlannerActionTrace,
    PlannerImageArtifact,
    PlannerTraceEvent,
    compact_text,
    trace_event_from_json,
)

DEFAULT_TRACE_PIPE_NAME = "fifi-planner-debug-trace"

_SHADOW_PAD = 10
_DEFAULT_WIDTH = 740
_MIN_WIDTH = 520
_MAX_WIDTH = 1360
_DEFAULT_HEIGHT = 500
_MIN_HEIGHT = 280
_MAX_HEIGHT = 880
_RESIZE_EDGE_PX = 18

def _mono_font() -> QFont:
    return QFont("Cascadia Mono", 8)


def _ui_font() -> QFont:
    return QFont("Segoe UI", 9)

_STATUS_BADGE_STYLE: dict[str, tuple[str, str]] = {
    "sending": ("rgba(56, 189, 248, 42)", "#7DD3FC"),
    "planned": ("rgba(168, 85, 247, 46)", "#D8B4FE"),
    "running": ("rgba(56, 189, 248, 48)", "#BAE6FD"),
    "done": ("rgba(52, 211, 153, 46)", "#A7F3D0"),
    "needs_user": ("rgba(251, 191, 36, 46)", "#FDE68A"),
    "waiting_for_user": ("rgba(251, 191, 36, 46)", "#FDE68A"),
    "failed": ("rgba(248, 113, 113, 46)", "#FECACA"),
    "error": ("rgba(248, 113, 113, 46)", "#FECACA"),
    "cancelled": ("rgba(148, 163, 184, 38)", "#CBD5E1"),
}


def _apply_exclude_from_capture(widget: QWidget) -> None:
    """Exclude debug overlay from GDI screenshots so the planner sees only real apps."""
    if sys.platform != "win32" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return
    with contextlib.suppress(Exception):
        hwnd = int(widget.winId())
        wda_excludefromcapture = 0x00000011
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, wda_excludefromcapture)


def _pixmap_from_bytes(jpeg_bytes: bytes) -> QPixmap:
    pix = QPixmap()
    if jpeg_bytes:
        pix.loadFromData(QByteArray(jpeg_bytes))
    return pix


class _ImageLightboxDialog(QDialog):
    """Full-resolution dark lightbox when the user clicks an inline planner screenshot."""

    def __init__(
        self,
        title: str,
        pixmap: QPixmap,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Fifi Planner Debug — {title}")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setStyleSheet(
            "QDialog { background-color: rgba(15, 17, 23, 250); "
            "border: 1px solid rgba(255, 255, 255, 36); border-radius: 14px; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)

        header = QHBoxLayout()
        lbl = QLabel(title, self)
        lbl.setFont(QFont("Segoe UI Variable Display", 10, QFont.Weight.DemiBold))
        lbl.setStyleSheet("color: #F8FAFC;")
        header.addWidget(lbl)
        header.addStretch(1)

        close_btn = QPushButton("Close", self)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            "QPushButton { background-color: rgba(255, 255, 255, 24); color: #F8FAFC; "
            "border: none; border-radius: 10px; padding: 4px 12px; font-size: 8.5pt; }"
            "QPushButton:hover { background-color: rgba(255, 255, 255, 42); }"
        )
        close_btn.clicked.connect(self.close)
        header.addWidget(close_btn)
        layout.addLayout(header)

        img_lbl = QLabel(self)
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        screen = QApplication.primaryScreen()
        max_w, max_h = 1120, 720
        if screen is not None:
            geom = screen.availableGeometry()
            max_w = max(480, int(geom.width() * 0.82))
            max_h = max(360, int(geom.height() * 0.80))
        if not pixmap.isNull():
            scaled = pixmap.scaled(
                QSize(max_w, max_h),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            img_lbl.setPixmap(scaled)
        layout.addWidget(img_lbl)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        _apply_exclude_from_capture(self)


class _ClickableImageCard(QFrame):
    """Inline agent-chat style image preview card with dimensions badge and click zoom."""

    def __init__(
        self,
        artifact: PlannerImageArtifact,
        *,
        verbose: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._artifact = artifact
        self._pixmap = _pixmap_from_bytes(artifact.jpeg_bytes)
        self._verbose = verbose
        self.setObjectName("ImageAttachmentCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to inspect full screenshot")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        self._img_label = QLabel(self)
        self._img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._img_label)

        dims = f"{artifact.width}x{artifact.height}" if artifact.width else "image"
        self._caption = QLabel(
            f"{artifact.label} · {dims} · {artifact.size_kb:.1f} KB",
            self,
        )
        self._caption.setFont(QFont("Segoe UI", 8))
        self._caption.setStyleSheet("color: rgba(203, 213, 225, 200);")
        layout.addWidget(self._caption)

        self.set_verbose(verbose)

    def set_verbose(self, verbose: bool) -> None:
        """Resize the preview cleanly for Short vs Long mode."""
        self._verbose = verbose
        max_w = 460 if verbose else 230
        max_h = 220 if verbose else 108
        if self._pixmap.isNull():
            self._img_label.setText(f"[{self._artifact.label}: {len(self._artifact.jpeg_bytes)} B]")
            self._img_label.setStyleSheet("color: rgba(148, 163, 184, 190); padding: 8px;")
            return
        scaled = self._pixmap.scaled(
            QSize(max_w, max_h),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._img_label.setPixmap(scaled)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self._pixmap.isNull():
            dlg = _ImageLightboxDialog(self._artifact.label, self._pixmap, self)
            dlg.show()
            event.accept()
            return
        super().mousePressEvent(event)


class _ActionRowWidget(QFrame):
    """Renders one planned or executed harness step in Short or Long form."""

    def __init__(
        self,
        action: PlannerActionTrace,
        *,
        verbose: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._action = action
        self._verbose = verbose
        self._after_card: _ClickableImageCard | None = None
        self.setObjectName("ActionRowCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        self._headline = QLabel(self)
        self._headline.setWordWrap(True)
        self._headline.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._headline.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        layout.addWidget(self._headline)

        self._detail = QLabel(self)
        self._detail.setWordWrap(True)
        self._detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._detail.setFont(_mono_font())
        self._detail.setStyleSheet("color: rgba(226, 232, 240, 220);")
        layout.addWidget(self._detail)

        if action.after_image is not None and action.after_image.jpeg_bytes:
            self._after_card = _ClickableImageCard(
                action.after_image,
                verbose=verbose,
                parent=self,
            )
            layout.addWidget(self._after_card, alignment=Qt.AlignmentFlag.AlignLeft)

        self.set_verbose(verbose)

    def set_verbose(self, verbose: bool) -> None:
        """Update Short/Long layout of this action step."""
        self._verbose = verbose
        act = self._action
        glyph = {
            "planned": "◌",
            "running": "▸",
            "ok": "✓",
            "failed": "✗",
        }.get(act.status, "•")
        color = {
            "planned": "#CBD5E1",
            "running": "#7DD3FC",
            "ok": "#A7F3D0",
            "failed": "#FECACA",
        }.get(act.status, "#E2E8F0")

        args_compact = compact_text(json.dumps(act.args, ensure_ascii=False), 90)
        lat = f" · {act.duration_ms:.0f} ms" if act.duration_ms > 0 else ""
        self._headline.setStyleSheet(f"color: {color};")
        self._headline.setText(f"{glyph} {act.tool}({args_compact}){lat}")

        if verbose:
            lines = [f"status={act.status} | attempts={act.attempts}"]
            if act.expect:
                lines.append(f"expect: {act.expect}")
            lines.append(f"args: {json.dumps(act.args, indent=2, ensure_ascii=False)}")
            if act.output:
                lines.append(f"output:\n{act.output}")
            if act.world_summary:
                lines.append(f"world_state:\n{act.world_summary}")
            self._detail.setText("\n".join(lines))
            self._detail.setVisible(True)
        else:
            out_short = compact_text(act.output, 130)
            self._detail.setText(out_short)
            self._detail.setVisible(bool(out_short))

        if self._after_card is not None:
            self._after_card.set_verbose(verbose)


class _UserMessageBubble(QWidget):
    """Right-aligned user input bubble (goal or answer to planner question)."""

    def __init__(
        self,
        text: str,
        *,
        is_answer: bool = False,
        parent: QWidget | None = None,
        max_bubble_width: int = 560,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)

        self._bubble = QFrame(self)
        self._bubble.setObjectName("UserTurnBubble")
        self._bubble.setMaximumWidth(max_bubble_width)
        layout = QVBoxLayout(self._bubble)
        layout.setContentsMargins(10, 6, 10, 7)
        layout.setSpacing(3)

        tag = QLabel("YOU · ANSWER" if is_answer else "YOU · GOAL", self._bubble)
        tag.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        tag.setStyleSheet("color: rgba(148, 163, 184, 220); letter-spacing: 0.6px;")
        layout.addWidget(tag)

        body = QLabel(text, self._bubble)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setFont(_ui_font())
        body.setStyleSheet("color: rgba(248, 250, 252, 240);")
        layout.addWidget(body)

        row.addStretch(1)
        row.addWidget(self._bubble)

    def set_max_bubble_width(self, width: int) -> None:
        self._bubble.setMaximumWidth(max(240, width))


class _SectionBox(QFrame):
    """Labeled sub-card inside a planner turn (Sent, Thinking, Got Back, Actions)."""

    def __init__(
        self,
        title: str,
        accent_hex: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TraceSectionBox")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 7, 9, 7)
        layout.setSpacing(5)

        self._title_lbl = QLabel(title, self)
        self._title_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet(f"color: {accent_hex}; letter-spacing: 0.6px;")
        layout.addWidget(self._title_lbl)

        self._body_layout = QVBoxLayout()
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(5)
        layout.addLayout(self._body_layout)

    @property
    def body_layout(self) -> QVBoxLayout:
        return self._body_layout


class _PlannerTurnCard(QWidget):
    """Agent-chat style card displaying Sent, Thinking, Got Back, and Actions for one turn."""

    option_chosen = Signal(str)

    def __init__(
        self,
        task_id: str,
        turn_index: int,
        *,
        verbose: bool = False,
        parent: QWidget | None = None,
        max_card_width: int = 640,
    ) -> None:
        super().__init__(parent)
        self.task_id = task_id
        self.turn_index = turn_index
        self._verbose = verbose
        self._latest_event: PlannerTraceEvent | None = None
        self._sent_images: tuple[PlannerImageArtifact, ...] = ()
        self._sent_image_cards: list[_ClickableImageCard] = []
        self._actions: list[PlannerActionTrace] = []
        self._action_widgets: list[_ActionRowWidget] = []
        self._sent_summary = ""
        self._sent_text = ""
        self._sent_payload_json = ""
        self._thinking_short = ""
        self._thinking_full = ""
        self._received_short = ""
        self._received_raw = ""
        self._decision_summary = ""
        self._question = ""
        self._options: tuple[str, ...] = ()
        self._status = "sending"
        self._model = ""
        self._latency_ms = 0.0
        self._error = ""

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._card = QFrame(self)
        self._card.setObjectName("PlannerTurnBubble")
        self._card.setMaximumWidth(max_card_width)
        self._card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        outer.addWidget(self._card)
        outer.addStretch(1)

        root = QVBoxLayout(self._card)
        root.setContentsMargins(10, 8, 10, 9)
        root.setSpacing(7)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        title_txt = (
            f"PLANNER · {task_id} · TURN {turn_index}"
            if turn_index > 0
            else f"PLANNER · {task_id}"
        )
        self._title_lbl = QLabel(title_txt, self._card)
        self._title_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet("color: rgba(125, 211, 252, 235); letter-spacing: 0.6px;")
        hdr.addWidget(self._title_lbl)

        self._meta_lbl = QLabel("", self._card)
        self._meta_lbl.setFont(QFont("Segoe UI", 8))
        self._meta_lbl.setStyleSheet("color: rgba(148, 163, 184, 200);")
        hdr.addWidget(self._meta_lbl)
        hdr.addStretch(1)

        self._status_pill = QLabel("SENDING", self._card)
        self._status_pill.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        hdr.addWidget(self._status_pill)
        root.addLayout(hdr)

        # 1. Sent to Planner
        self._sent_sec = _SectionBox("SENT TO PLANNER", "#93C5FD", self._card)
        self._sent_images_row = QHBoxLayout()
        self._sent_images_row.setContentsMargins(0, 0, 0, 0)
        self._sent_images_row.setSpacing(6)
        self._sent_sec.body_layout.addLayout(self._sent_images_row)

        self._sent_body = QLabel("", self._sent_sec)
        self._sent_body.setWordWrap(True)
        self._sent_body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._sent_sec.body_layout.addWidget(self._sent_body)
        self._sent_sec.hide()
        root.addWidget(self._sent_sec)

        # 2. Planner Thinking
        self._think_sec = _SectionBox("PLANNER THINKING", "#C4B5FD", self._card)
        self._think_body = QLabel("", self._think_sec)
        self._think_body.setWordWrap(True)
        self._think_body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._think_sec.body_layout.addWidget(self._think_body)
        self._think_sec.hide()
        root.addWidget(self._think_sec)

        # 3. Got Back
        self._recv_sec = _SectionBox("GOT BACK", "#7DD3FC", self._card)
        self._recv_body = QLabel("", self._recv_sec)
        self._recv_body.setWordWrap(True)
        self._recv_body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._recv_sec.body_layout.addWidget(self._recv_body)
        self._recv_sec.hide()
        root.addWidget(self._recv_sec)

        # 4. Actions Taken
        self._act_sec = _SectionBox("ACTIONS TAKEN", "#6EE7B7", self._card)
        self._actions_layout = QVBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(4)
        self._act_sec.body_layout.addLayout(self._actions_layout)
        self._act_sec.hide()
        root.addWidget(self._act_sec)

        # Quick-answer options when waiting for user
        self._options_frame = QFrame(self._card)
        self._options_layout = QHBoxLayout(self._options_frame)
        self._options_layout.setContentsMargins(0, 2, 0, 0)
        self._options_layout.setSpacing(6)
        self._options_frame.hide()
        root.addWidget(self._options_frame)

        self._render()

    def set_max_card_width(self, width: int) -> None:
        self._card.setMaximumWidth(max(260, width))

    def set_verbose(self, verbose: bool) -> None:
        """Toggle Short vs Long display for this turn card."""
        self._verbose = verbose
        self._render()

    def apply_event(self, ev: PlannerTraceEvent) -> None:
        """Merge an incoming trace update for this turn and re-render."""
        self._latest_event = ev
        if ev.model:
            self._model = ev.model
        if ev.latency_ms > 0:
            self._latency_ms = ev.latency_ms
        if ev.sent_summary:
            self._sent_summary = ev.sent_summary
        if ev.sent_text:
            self._sent_text = ev.sent_text
        if ev.sent_payload_json:
            self._sent_payload_json = ev.sent_payload_json
        if ev.sent_images:
            self._set_sent_images(ev.sent_images)
        if ev.thinking_short:
            self._thinking_short = ev.thinking_short
        if ev.thinking_full:
            self._thinking_full = ev.thinking_full
        if ev.received_short:
            self._received_short = ev.received_short
        if ev.received_raw:
            self._received_raw = ev.received_raw
        if ev.decision_summary:
            self._decision_summary = ev.decision_summary
        if ev.question:
            self._question = ev.question
        if ev.options:
            self._set_options(ev.options)
        if ev.error:
            self._error = ev.error

        if ev.phase == "sending":
            self._status = "sending"
            if not self._thinking_short:
                self._thinking_short = "Waiting for planner response..."
        elif ev.phase == "planned":
            self._status = ev.decision_kind or "planned"
        elif ev.phase == "action_started":
            self._status = "running"
        elif ev.phase == "action_finished":
            self._status = "ok" if (ev.actions and ev.actions[0].ok) else "failed"
        elif ev.phase == "task_finished":
            self._status = ev.task_state or "done"
        elif ev.phase == "error":
            self._status = "error"

        if ev.actions:
            self._merge_actions(ev.actions)

        self._render()

    def _set_sent_images(self, images: tuple[PlannerImageArtifact, ...]) -> None:
        if images == self._sent_images:
            return
        self._sent_images = images
        while self._sent_images_row.count():
            item = self._sent_images_row.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        self._sent_image_cards.clear()
        for art in images:
            card = _ClickableImageCard(art, verbose=self._verbose, parent=self._sent_sec)
            self._sent_images_row.addWidget(card)
            self._sent_image_cards.append(card)
        self._sent_images_row.addStretch(1)

    def _merge_actions(self, incoming: tuple[PlannerActionTrace, ...]) -> None:
        for act in incoming:
            if act.status == "planned":
                self._actions.append(act)
                continue
            # Update the latest matching planned/running action if present
            updated = False
            for idx in range(len(self._actions) - 1, -1, -1):
                existing = self._actions[idx]
                if existing.tool == act.tool and existing.status in {"planned", "running"}:
                    self._actions[idx] = act
                    updated = True
                    break
            if not updated:
                self._actions.append(act)

        while self._actions_layout.count():
            item = self._actions_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        self._action_widgets.clear()
        for act in self._actions:
            row = _ActionRowWidget(act, verbose=self._verbose, parent=self._act_sec)
            self._actions_layout.addWidget(row)
            self._action_widgets.append(row)

    def _set_options(self, options: tuple[str, ...]) -> None:
        if options == self._options:
            return
        self._options = options
        while self._options_layout.count():
            item = self._options_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        if not options:
            self._options_frame.hide()
            return
        lbl = QLabel("Reply:", self._options_frame)
        lbl.setFont(QFont("Segoe UI", 8))
        lbl.setStyleSheet("color: rgba(253, 230, 138, 220);")
        self._options_layout.addWidget(lbl)
        for opt in options:
            btn = QPushButton(opt, self._options_frame)
            btn.setObjectName("OptionChipBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _checked=False, ans=opt: self.option_chosen.emit(ans))
            self._options_layout.addWidget(btn)
        self._options_layout.addStretch(1)
        self._options_frame.show()

    def _render(self) -> None:
        lat_lbl = f"{self._latency_ms:.0f} ms" if self._latency_ms else ""
        meta_parts = [p for p in (self._model, lat_lbl) if p]
        self._meta_lbl.setText(" · ".join(meta_parts))

        bg_col, fg_col = _STATUS_BADGE_STYLE.get(
            self._status.lower(),
            ("rgba(148, 163, 184, 36)", "#E2E8F0"),
        )
        self._status_pill.setText(self._status.upper().replace("_", " "))
        self._status_pill.setStyleSheet(
            f"background-color: {bg_col}; color: {fg_col}; border-radius: 8px; padding: 2px 7px;"
        )

        # 1. Sent to Planner
        has_sent = bool(self._sent_images or self._sent_summary or self._sent_text)
        self._sent_sec.setVisible(has_sent)
        if has_sent:
            for img_card in self._sent_image_cards:
                img_card.set_verbose(self._verbose)
            if self._verbose:
                parts = [p for p in (self._sent_text, self._sent_payload_json) if p]
                self._sent_body.setFont(_mono_font())
                self._sent_body.setStyleSheet("color: rgba(226, 232, 240, 230);")
                self._sent_body.setText("\n\n".join(parts))
            else:
                self._sent_body.setFont(_ui_font())
                self._sent_body.setStyleSheet("color: rgba(226, 232, 240, 225);")
                self._sent_body.setText(self._sent_summary or compact_text(self._sent_text, 160))

        # 2. Planner Thinking
        has_think = bool(self._thinking_short or self._thinking_full)
        self._think_sec.setVisible(has_think)
        if has_think:
            if self._verbose:
                self._think_body.setFont(_mono_font())
                self._think_body.setStyleSheet("color: rgba(237, 233, 254, 235);")
                self._think_body.setText(self._thinking_full or self._thinking_short)
            else:
                self._think_body.setFont(_ui_font())
                self._think_body.setStyleSheet("color: rgba(237, 233, 254, 225);")
                self._think_body.setText(
                    self._thinking_short or compact_text(self._thinking_full, 160)
                )

        # 3. Got Back
        has_recv = bool(
            self._received_short
            or self._received_raw
            or self._decision_summary
            or self._question
            or self._error
        )
        self._recv_sec.setVisible(has_recv)
        if has_recv:
            if self._verbose:
                blocks: list[str] = []
                if self._error:
                    blocks.append(f"ERROR: {self._error}")
                if self._decision_summary:
                    blocks.append(f"Decision summary: {self._decision_summary}")
                if self._question:
                    blocks.append(f"Question: {self._question}")
                if self._received_raw:
                    blocks.append(self._received_raw)
                self._recv_body.setFont(_mono_font())
                self._recv_body.setStyleSheet(
                    "color: #FECACA;" if self._error else "color: rgba(224, 242, 254, 235);"
                )
                self._recv_body.setText("\n\n".join(blocks))
            else:
                short_txt = (
                    self._received_short
                    or self._question
                    or self._decision_summary
                    or self._error
                )
                self._recv_body.setFont(_ui_font())
                self._recv_body.setStyleSheet(
                    "color: #FECACA;" if self._error else "color: rgba(224, 242, 254, 230);"
                )
                self._recv_body.setText(compact_text(short_txt, 180))

        # 4. Actions Taken
        self._act_sec.setVisible(bool(self._action_widgets))
        for row in self._action_widgets:
            row.set_verbose(self._verbose)


class PlannerDebugWindow(QWidget):
    """Floating Fifi-styled Planner Debug overlay with direct text input and Short/Long toggle."""

    prompt_submitted = Signal(str)
    cancel_requested = Signal()
    trace_signal = Signal(object)
    verbose_toggled = Signal(bool)
    closed_by_user = Signal()

    def __init__(
        self,
        *,
        model_name: str = "gemini-4-live",
        verbose: bool = False,
    ) -> None:
        super().__init__(None)
        self._model_name = model_name
        self._verbose = bool(verbose)
        self._busy = False
        self._waiting_for_user = False
        self._phase = 0.0
        self._preferred_width = _DEFAULT_WIDTH
        self._preferred_height = _DEFAULT_HEIGHT
        self._drag_offset: QPoint | None = None
        self._resize_mode = ""
        self._resize_origin_pos = QPoint()
        self._resize_origin_geom = self.geometry()
        self._user_moved = False
        self._auto_scroll_enabled = True
        self._programmatic_scroll = False
        self._card_max_width = 640

        self._feed_widgets: list[QWidget] = []
        self._turn_cards: dict[tuple[str, int], _PlannerTurnCard] = {}
        self._ipc_server: QLocalServer | None = None
        self._ipc_buffers: dict[QLocalSocket, bytearray] = {}

        self.setWindowTitle("Fifi Planner Debug")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setWindowOpacity(0.96)
        self.setMinimumSize(QSize(_MIN_WIDTH, _MIN_HEIGHT))
        self.setMaximumSize(QSize(_MAX_WIDTH, _MAX_HEIGHT))
        self.resize(QSize(_DEFAULT_WIDTH, _DEFAULT_HEIGHT))

        self._build_ui()

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(24)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self.trace_signal.connect(self._on_trace_event)

        self._apply_styles()
        self.reposition()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(_SHADOW_PAD, _SHADOW_PAD, _SHADOW_PAD, _SHADOW_PAD)
        outer.setSpacing(0)

        self._card = QFrame(self)
        self._card.setObjectName("PlannerCard")
        self._card.setMouseTracking(True)
        self._card.installEventFilter(self)
        outer.addWidget(self._card)

        card_layout = QVBoxLayout(self._card)
        card_layout.setContentsMargins(12, 9, 12, 9)
        card_layout.setSpacing(8)

        # Top header bar
        top_bar = QFrame(self._card)
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(36)
        top_row = QHBoxLayout(top_bar)
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self._orb_lbl = QLabel("●", top_bar)
        self._orb_lbl.setFont(QFont("Segoe UI", 12))
        self._orb_lbl.setStyleSheet("color: #38BDF8;")
        top_row.addWidget(self._orb_lbl)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(0)
        self._title_lbl = QLabel("Fifi Planner Debug", top_bar)
        self._title_lbl.setFont(QFont("Segoe UI Variable Display", 10, QFont.Weight.DemiBold))
        self._title_lbl.setStyleSheet("color: #F5F5F7;")
        title_col.addWidget(self._title_lbl)

        self._sub_lbl = QLabel("", top_bar)
        self._sub_lbl.setFont(QFont("Segoe UI", 8))
        self._sub_lbl.setStyleSheet("color: rgba(245, 245, 247, 145);")
        title_col.addWidget(self._sub_lbl)
        top_row.addLayout(title_col)
        top_row.addStretch(1)

        # Short | Long output segmented toggle
        self._toggle_frame = QFrame(top_bar)
        self._toggle_frame.setObjectName("SegmentedControl")
        self._toggle_frame.setFixedSize(124, 28)
        seg = QHBoxLayout(self._toggle_frame)
        seg.setContentsMargins(3, 3, 3, 3)
        seg.setSpacing(2)

        self._short_btn = QPushButton("Short", self._toggle_frame)
        self._short_btn.setFixedSize(58, 22)
        self._short_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._short_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._short_btn.setToolTip("Show concise planner summary and compact image thumbnails")
        self._short_btn.clicked.connect(lambda: self.set_verbose_mode(False))
        seg.addWidget(self._short_btn)

        self._long_btn = QPushButton("Long", self._toggle_frame)
        self._long_btn.setFixedSize(58, 22)
        self._long_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._long_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._long_btn.setToolTip(
            "Show full prompt, raw response, thinking, actions, and large screenshots"
        )
        self._long_btn.clicked.connect(lambda: self.set_verbose_mode(True))
        seg.addWidget(self._long_btn)
        top_row.addWidget(self._toggle_frame)

        self._stop_btn = QPushButton("Stop", top_bar)
        self._stop_btn.setObjectName("StopBtn")
        self._stop_btn.setFixedSize(52, 26)
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self.cancel_requested.emit)
        top_row.addWidget(self._stop_btn)

        self._clear_btn = QPushButton("Clear", top_bar)
        self._clear_btn.setObjectName("HeaderBtn")
        self._clear_btn.setFixedSize(54, 26)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._clear_btn.clicked.connect(self.clear_history)
        top_row.addWidget(self._clear_btn)

        self._hide_btn = QPushButton("Hide", top_bar)
        self._hide_btn.setObjectName("HeaderBtn")
        self._hide_btn.setFixedSize(46, 26)
        self._hide_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hide_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._hide_btn.setToolTip("Hide Planner Debug window")
        self._hide_btn.clicked.connect(self._on_hide_clicked)
        top_row.addWidget(self._hide_btn)

        card_layout.addWidget(top_bar)

        # Scrollable planner trace drawer
        self._drawer = QFrame(self._card)
        self._drawer.setObjectName("Drawer")
        self._drawer.setMouseTracking(True)
        self._drawer.installEventFilter(self)
        drawer_layout = QVBoxLayout(self._drawer)
        drawer_layout.setContentsMargins(0, 0, 0, 0)
        drawer_layout.setSpacing(0)

        self._feed_scroll = QScrollArea(self._drawer)
        self._feed_scroll.setObjectName("FeedScroll")
        self._feed_scroll.setWidgetResizable(True)
        self._feed_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._feed_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._feed_scroll.setFrameShape(QFrame.Shape.NoFrame)

        self._feed_container = QWidget()
        self._feed_container.setObjectName("FeedContainer")
        self._feed_layout = QVBoxLayout(self._feed_container)
        self._feed_layout.setContentsMargins(10, 10, 10, 10)
        self._feed_layout.setSpacing(10)

        self._empty_label = QLabel(
            "Enter a command below to send it straight to Fifi's planner.\n"
            "Toggle Short / Long to inspect prompts, screenshots, thinking, responses, "
            "and executed actions.",
            self._feed_container,
        )
        self._empty_label.setWordWrap(True)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setFont(_ui_font())
        self._empty_label.setStyleSheet("color: rgba(245, 245, 247, 125); padding: 32px;")
        self._feed_layout.addWidget(self._empty_label)
        self._feed_layout.addStretch(1)

        self._feed_scroll.setWidget(self._feed_container)
        self._feed_scroll.viewport().setMouseTracking(True)
        self._feed_scroll.viewport().installEventFilter(self)
        vbar = self._feed_scroll.verticalScrollBar()
        vbar.rangeChanged.connect(self._on_feed_range_changed)
        vbar.valueChanged.connect(self._on_feed_scroll_changed)
        drawer_layout.addWidget(self._feed_scroll, stretch=1)

        card_layout.addWidget(self._drawer, stretch=1)

        # Bottom text input bar + resize grip
        input_bar = QFrame(self._card)
        input_bar.setObjectName("InputBar")
        input_bar.setFixedHeight(42)
        input_row = QHBoxLayout(input_bar)
        input_row.setContentsMargins(8, 5, 6, 5)
        input_row.setSpacing(8)

        self._input = QLineEdit(input_bar)
        self._input.setObjectName("PromptInput")
        self._input.setFont(QFont("Segoe UI", 10))
        self._input.setPlaceholderText(
            "Enter task straight to planner (e.g. 'open gmail and click chat')..."
        )
        self._input.returnPressed.connect(self._submit_current_input)
        input_row.addWidget(self._input, stretch=1)

        self._send_btn = QPushButton("Send", input_bar)
        self._send_btn.setObjectName("SendBtn")
        self._send_btn.setFixedSize(68, 30)
        self._send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._send_btn.clicked.connect(self._submit_current_input)
        input_row.addWidget(self._send_btn)

        self._size_grip = QSizeGrip(input_bar)
        self._size_grip.setFixedSize(12, 12)
        self._size_grip.setStyleSheet("background: transparent;")
        input_row.addWidget(self._size_grip, alignment=Qt.AlignmentFlag.AlignBottom)

        card_layout.addWidget(input_bar)

    def _apply_styles(self) -> None:
        self._short_btn.setObjectName("SegActive" if not self._verbose else "SegInactive")
        self._long_btn.setObjectName("SegActive" if self._verbose else "SegInactive")
        self._update_subtitle()
        self._card.setStyleSheet(
            """
            QFrame#PlannerCard, QFrame#TopBar, QWidget#FeedContainer {
                background-color: transparent;
            }
            QFrame#SegmentedControl {
                background-color: rgba(255, 255, 255, 16);
                border-radius: 14px;
            }
            QFrame#Drawer {
                background-color: rgba(255, 255, 255, 12);
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 14px;
            }
            QFrame#InputBar {
                background-color: rgba(255, 255, 255, 16);
                border: 1px solid rgba(255, 255, 255, 26);
                border-radius: 14px;
            }
            QLineEdit#PromptInput {
                background-color: transparent;
                border: none;
                color: #F8FAFC;
                selection-background-color: rgba(56, 189, 248, 95);
            }
            QScrollArea#FeedScroll {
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
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 12px;
            }
            QFrame#PlannerTurnBubble {
                background-color: rgba(30, 41, 59, 175);
                border: 1px solid rgba(125, 211, 252, 36);
                border-radius: 12px;
            }
            QFrame#TraceSectionBox {
                background-color: rgba(15, 23, 42, 165);
                border: 1px solid rgba(255, 255, 255, 18);
                border-radius: 9px;
            }
            QFrame#ImageAttachmentCard {
                background-color: rgba(2, 6, 23, 180);
                border: 1px solid rgba(148, 163, 184, 48);
                border-radius: 8px;
            }
            QFrame#ImageAttachmentCard:hover {
                border: 1px solid rgba(125, 211, 252, 150);
            }
            QFrame#ActionRowCard {
                background-color: rgba(255, 255, 255, 10);
                border: 1px solid rgba(255, 255, 255, 16);
                border-radius: 7px;
            }
            QPushButton#SegActive {
                background-color: rgba(255, 255, 255, 38);
                color: #FFFFFF;
                border: none;
                border-radius: 11px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
            }
            QPushButton#SegInactive {
                background-color: transparent;
                color: rgba(245, 245, 247, 140);
                border: none;
                border-radius: 11px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 500;
            }
            QPushButton#SegInactive:hover {
                color: rgba(245, 245, 247, 225);
            }
            QPushButton#SendBtn {
                background-color: rgba(56, 189, 248, 56);
                color: #E0F2FE;
                border: 1px solid rgba(56, 189, 248, 130);
                border-radius: 10px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
            }
            QPushButton#SendBtn:hover {
                background-color: rgba(56, 189, 248, 84);
                color: #FFFFFF;
            }
            QPushButton#StopBtn {
                background-color: rgba(248, 113, 113, 36);
                color: #FECACA;
                border: 1px solid rgba(248, 113, 113, 90);
                border-radius: 12px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
            }
            QPushButton#StopBtn:disabled {
                background-color: rgba(255, 255, 255, 10);
                color: rgba(245, 245, 247, 85);
                border: none;
            }
            QPushButton#HeaderBtn {
                background-color: rgba(255, 255, 255, 16);
                color: rgba(245, 245, 247, 210);
                border: none;
                border-radius: 12px;
                font-family: "Segoe UI";
                font-size: 8.5pt;
                font-weight: 600;
            }
            QPushButton#HeaderBtn:hover {
                background-color: rgba(255, 255, 255, 32);
                color: #FFFFFF;
            }
            QPushButton#OptionChipBtn {
                background-color: rgba(251, 191, 36, 38);
                color: #FDE68A;
                border: 1px solid rgba(251, 191, 36, 120);
                border-radius: 9px;
                padding: 3px 10px;
                font-family: "Segoe UI";
                font-size: 8pt;
                font-weight: 600;
            }
            QPushButton#OptionChipBtn:hover {
                background-color: rgba(251, 191, 36, 68);
                color: #FFFFFF;
            }
            """
        )

    @property
    def is_verbose(self) -> bool:
        """Whether Long-form output mode is active."""
        return self._verbose

    def set_verbose_mode(self, verbose: bool) -> None:
        """Switch between Short-form and Long-form output and re-render all turns."""
        next_val = bool(verbose)
        if self._verbose == next_val:
            return
        self._verbose = next_val
        self._apply_styles()
        for card in self._turn_cards.values():
            card.set_verbose(self._verbose)
        self.verbose_toggled.emit(self._verbose)
        self._maybe_auto_scroll()

    def set_model_label(self, model_name: str) -> None:
        """Update the planner model badge shown in the top bar."""
        self._model_name = model_name.strip() or self._model_name
        self._update_subtitle()

    def clear_history(self) -> None:
        """Clear all rendered user bubbles and planner cards."""
        for widget in self._feed_widgets:
            self._feed_layout.removeWidget(widget)
            widget.deleteLater()
        self._feed_widgets.clear()
        self._turn_cards.clear()
        self._empty_label.show()

    def append_system_note(self, text: str) -> None:
        """Append a standalone status/notice card (e.g. startup error or rejection)."""
        cleaned = text.strip()
        if not cleaned:
            return
        self._empty_label.hide()
        note = QLabel(cleaned, self._feed_container)
        note.setWordWrap(True)
        note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        note.setFont(QFont("Segoe UI", 9))
        note.setStyleSheet(
            "background-color: rgba(251, 191, 36, 26); color: #FDE68A; "
            "border: 1px solid rgba(251, 191, 36, 75); border-radius: 10px; padding: 7px 10px;"
        )
        self._insert_feed_widget(note)
        self._maybe_auto_scroll()

    def start_ipc_server(self, pipe_name: str = DEFAULT_TRACE_PIPE_NAME) -> bool:
        """Listen on a local pipe for external planner trace events (zero polling)."""
        if self._ipc_server is not None:
            return True
        server = QLocalServer(self)
        QLocalServer.removeServer(pipe_name)
        if not server.listen(pipe_name):
            return False
        server.newConnection.connect(self._on_ipc_connection)
        self._ipc_server = server
        return True

    def stop_ipc_server(self) -> None:
        """Close the local trace pipe server if active."""
        for sock in list(self._ipc_buffers):
            with contextlib.suppress(Exception):
                sock.close()
        self._ipc_buffers.clear()
        if self._ipc_server is not None:
            with contextlib.suppress(Exception):
                self._ipc_server.close()
            self._ipc_server = None

    def _on_ipc_connection(self) -> None:
        if self._ipc_server is None:
            return
        while self._ipc_server.hasPendingConnections():
            sock = self._ipc_server.nextPendingConnection()
            if sock is None:
                continue
            self._ipc_buffers[sock] = bytearray()
            sock.readyRead.connect(self._on_ipc_socket_ready)
            sock.disconnected.connect(self._on_ipc_socket_disconnected)
            if sock.bytesAvailable() > 0:
                self._on_ipc_ready_read(sock)

    def _on_ipc_socket_ready(self) -> None:
        sock = self.sender()
        if isinstance(sock, QLocalSocket):
            self._on_ipc_ready_read(sock)

    def _on_ipc_socket_disconnected(self) -> None:
        sock = self.sender()
        if isinstance(sock, QLocalSocket):
            self._on_ipc_disconnected(sock)

    def _on_ipc_ready_read(self, sock: QLocalSocket) -> None:
        buf = self._ipc_buffers.get(sock)
        if buf is None:
            return
        buf.extend(bytes(sock.readAll().data()))
        while b"\n" in buf:
            idx = buf.index(b"\n")
            raw_line = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
            del buf[: idx + 1]
            if not raw_line:
                continue
            with contextlib.suppress(Exception):
                event = trace_event_from_json(raw_line)
                self._on_trace_event(event)

    def _on_ipc_disconnected(self, sock: QLocalSocket) -> None:
        if sock.bytesAvailable() > 0:
            self._on_ipc_ready_read(sock)
        self._ipc_buffers.pop(sock, None)
        sock.deleteLater()

    def _submit_current_input(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        self._input.clear()
        # Drop keyboard focus immediately so target desktop apps can receive clicks/typing.
        self._input.clearFocus()
        self._submit_prompt_text(text, is_answer=self._waiting_for_user)

    def _submit_prompt_text(self, text: str, *, is_answer: bool = False) -> None:
        self._empty_label.hide()
        bubble = _UserMessageBubble(
            text,
            is_answer=is_answer,
            parent=self._feed_container,
            max_bubble_width=max(240, self._card_max_width - 80),
        )
        self._insert_feed_widget(bubble)
        self._maybe_auto_scroll(force=True)
        self.prompt_submitted.emit(text)

    def _on_option_chosen(self, answer: str) -> None:
        self._submit_prompt_text(answer, is_answer=True)

    def _insert_feed_widget(self, widget: QWidget) -> None:
        insert_idx = max(0, self._feed_layout.count() - 1)
        self._feed_layout.insertWidget(insert_idx, widget)
        self._feed_widgets.append(widget)
        while len(self._feed_widgets) > 80:
            oldest = self._feed_widgets.pop(0)
            self._feed_layout.removeWidget(oldest)
            for key, card in list(self._turn_cards.items()):
                if card is oldest:
                    del self._turn_cards[key]
            oldest.deleteLater()

    def _get_or_create_turn_card(self, task_id: str, turn_index: int) -> _PlannerTurnCard:
        key = (task_id, turn_index)
        existing = self._turn_cards.get(key)
        if existing is not None:
            return existing
        self._empty_label.hide()
        card = _PlannerTurnCard(
            task_id,
            turn_index,
            verbose=self._verbose,
            parent=self._feed_container,
            max_card_width=self._card_max_width,
        )
        card.option_chosen.connect(self._on_option_chosen)
        self._turn_cards[key] = card
        self._insert_feed_widget(card)
        return card

    def _on_trace_event(self, event_obj: object) -> None:
        if not isinstance(event_obj, PlannerTraceEvent):
            return
        ev = event_obj
        if ev.model:
            self._model_name = ev.model

        if ev.phase == "task_started":
            self._set_busy(True)
            self._waiting_for_user = False
            self._update_subtitle(f"Planning {ev.task_id}...")
            return

        if ev.phase == "task_finished":
            self._set_busy(False)
            self._waiting_for_user = ev.task_state == "waiting_for_user"
            if self._waiting_for_user:
                self._input.setPlaceholderText("Answer planner question and press Enter...")
                self._update_subtitle(f"{ev.task_id} · Waiting for your answer")
            else:
                self._input.setPlaceholderText(
                    "Enter task straight to planner (e.g. 'open gmail and click chat')..."
                )
                self._update_subtitle(f"{ev.task_id} · {ev.task_state.upper()}")

            target_turn = ev.turn_index if ev.turn_index > 0 else 1
            if (ev.task_id, target_turn) in self._turn_cards or ev.question or ev.decision_summary:
                card = self._get_or_create_turn_card(ev.task_id, target_turn)
                card.apply_event(ev)
            self._maybe_auto_scroll()
            return

        turn = ev.turn_index if ev.turn_index > 0 else 1
        card = self._get_or_create_turn_card(ev.task_id, turn)
        card.apply_event(ev)

        if ev.phase in {"sending", "planned", "action_started"}:
            self._set_busy(True)
            if ev.phase == "sending":
                self._update_subtitle(f"{ev.task_id} · Turn {turn}: sending to planner...")
            elif ev.phase == "planned":
                self._update_subtitle(f"{ev.task_id} · Turn {turn}: {ev.decision_kind}")
            elif ev.phase == "action_started" and ev.actions:
                self._update_subtitle(f"{ev.task_id} · Running {ev.actions[0].tool}...")
        elif ev.phase == "error":
            self._set_busy(False)
            self._waiting_for_user = ev.decision_kind == "needs_user"
            self._update_subtitle(f"{ev.task_id} · Error: {compact_text(ev.error, 45)}")
        elif ev.phase == "action_finished" and ev.actions:
            act = ev.actions[0]
            self._update_subtitle(
                f"{ev.task_id} · {act.tool} {'OK' if act.ok else 'FAILED'}"
            )
        self._maybe_auto_scroll()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._stop_btn.setEnabled(busy)
        if busy:
            self._orb_lbl.setStyleSheet("color: #60A5FA;")
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._orb_lbl.setStyleSheet(
                "color: #FBBF24;" if self._waiting_for_user else "color: #34D399;"
            )
            self._anim_timer.stop()
        self.update()

    def _update_subtitle(self, status_text: str | None = None) -> None:
        mode_lbl = "Long" if self._verbose else "Short"
        left = status_text or ("Waiting for answer" if self._waiting_for_user else "Idle")
        self._sub_lbl.setText(f"{left} • {self._model_name} • {mode_lbl} output")

    def _on_hide_clicked(self) -> None:
        self.hide()
        self.closed_by_user.emit()

    def _on_anim_tick(self) -> None:
        self._phase += 0.14
        self.update()

    def _on_feed_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._auto_scroll_enabled and maximum > 0:
            self._scroll_to_bottom()

    def _on_feed_scroll_changed(self, value: int) -> None:
        if self._programmatic_scroll:
            return
        bar = self._feed_scroll.verticalScrollBar()
        self._auto_scroll_enabled = (bar.maximum() - value) <= 48

    def _scroll_to_bottom(self) -> None:
        bar = self._feed_scroll.verticalScrollBar()
        self._programmatic_scroll = True
        try:
            bar.setValue(bar.maximum())
        finally:
            self._programmatic_scroll = False

    def _maybe_auto_scroll(self, *, force: bool = False) -> None:
        if force:
            self._auto_scroll_enabled = True
        if not self._auto_scroll_enabled:
            return
        self._feed_layout.activate()
        self._feed_container.adjustSize()
        self._scroll_to_bottom()
        QTimer.singleShot(0, self._scroll_to_bottom)
        QTimer.singleShot(30, self._scroll_to_bottom)

    def reposition(self) -> None:
        """Anchor neatly at bottom-center so it stays clear of Fifi's top-center HUD."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geom = screen.availableGeometry()
        x = geom.x() + max(0, (geom.width() - self.width()) // 2)
        y = geom.y() + max(0, geom.height() - self.height() - 16)
        self.move(x, y)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        _apply_exclude_from_capture(self)
        if not self._user_moved:
            self.reposition()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.stop_ipc_server()
        super().closeEvent(event)

    def _sync_card_widths(self, width: int) -> None:
        self._card_max_width = max(320, width - 64)
        for widget in self._feed_widgets:
            if isinstance(widget, _PlannerTurnCard):
                widget.set_max_card_width(self._card_max_width)
            elif isinstance(widget, _UserMessageBubble):
                widget.set_max_bubble_width(max(240, self._card_max_width - 80))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._preferred_width = self.width()
        self._preferred_height = self.height()
        self._sync_card_widths(self.width())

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

    def _hit_test_resize_edges(self, pos: QPoint) -> str:
        edges = ""
        x, y, w, h = pos.x(), pos.y(), self.width(), self.height()
        if y >= h - _RESIZE_EDGE_PX:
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
        if "B" in self._resize_mode:
            new_h = max(_MIN_HEIGHT, min(_MAX_HEIGHT, orig.height() + dy))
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
                gpos = event.globalPosition().toPoint()
                self._drag_offset = gpos - self.frameGeometry().topLeft()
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

        top_color = QColor(28, 31, 40, 245) if self._busy else QColor(24, 25, 31, 244)
        bottom_color = QColor(17, 19, 26, 245) if self._busy else QColor(15, 16, 21, 244)
        rim_color = (
            QColor(125, 211, 252, 85) if self._busy else QColor(255, 255, 255, 30)
        )
        grad = QLinearGradient(card_rect.topLeft(), card_rect.bottomLeft())
        grad.setColorAt(0.0, top_color)
        grad.setColorAt(1.0, bottom_color)

        painter.setPen(QPen(rim_color, 1.0))
        painter.setBrush(QBrush(grad))
        painter.drawRoundedRect(card_rect, radius, radius)

        inner_path = QPainterPath()
        inner_rect = card_rect.adjusted(1.0, 1.0, -1.0, -1.0)
        inner_path.addRoundedRect(inner_rect, radius - 1.0, radius - 1.0)
        painter.setClipPath(inner_path)

        highlight_end = QPointF(card_rect.left(), card_rect.top() + 18.0)
        highlight = QLinearGradient(card_rect.topLeft(), highlight_end)
        highlight.setColorAt(0.0, QColor(255, 255, 255, 18))
        highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(
            QRectF(card_rect.left(), card_rect.top(), card_rect.width(), 18.0),
            highlight,
        )

        if self._busy:
            bar_w = max(96.0, card_rect.width() * 0.28)
            travel = card_rect.width() + bar_w
            pos = ((self._phase * 65.0) % travel) - bar_w
            bar_rect = QRectF(card_rect.left() + pos, card_rect.top() + 1.0, bar_w, 3.0)
            bar_grad = QLinearGradient(bar_rect.topLeft(), bar_rect.topRight())
            bar_grad.setColorAt(0.0, QColor(56, 189, 248, 0))
            bar_grad.setColorAt(0.5, QColor(96, 165, 250, 235))
            bar_grad.setColorAt(1.0, QColor(56, 189, 248, 0))
            painter.fillRect(bar_rect, bar_grad)
