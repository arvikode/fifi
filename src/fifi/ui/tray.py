"""System tray icon and menu for controlling Fifi unobtrusively."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget


def _build_tray_icon(color: str = "#38BDF8") -> QIcon:
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#0F172A"))
    painter.setPen(QColor(color))
    painter.drawEllipse(2, 2, 28, 28)
    painter.setBrush(QColor(color))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(10, 10, 12, 12)
    painter.end()
    return QIcon(pixmap)


class FifiTray(QSystemTrayIcon):
    """System tray icon with quick actions for listen, mute, overlay toggle, and quit."""

    listen_requested = Signal()
    toggle_mute_requested = Signal()
    toggle_gestures_requested = Signal()
    toggle_overlay_requested = Signal()
    toggle_planner_debug_requested = Signal()
    quit_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(_build_tray_icon(), parent)
        self.setToolTip("Fifi Hands-Free Agent")

        menu = QMenu(parent)
        listen_action = QAction("Listen Now (Ctrl+Shift+Space)", menu)
        listen_action.triggered.connect(self.listen_requested.emit)
        menu.addAction(listen_action)

        mute_action = QAction("Toggle Mute", menu)
        mute_action.triggered.connect(self.toggle_mute_requested.emit)
        menu.addAction(mute_action)

        gestures_action = QAction("Toggle Hand Gestures", menu)
        gestures_action.triggered.connect(self.toggle_gestures_requested.emit)
        menu.addAction(gestures_action)

        overlay_action = QAction("Show / Hide Overlay", menu)
        overlay_action.triggered.connect(self.toggle_overlay_requested.emit)
        menu.addAction(overlay_action)

        planner_debug_action = QAction("Show / Hide Planner Debug", menu)
        planner_debug_action.triggered.connect(self.toggle_planner_debug_requested.emit)
        menu.addAction(planner_debug_action)

        menu.addSeparator()
        quit_action = QAction("Quit Fifi", menu)
        quit_action.triggered.connect(self.quit_requested.emit)
        menu.addAction(quit_action)

        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_overlay_requested.emit()
