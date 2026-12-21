"""非阻塞浮层轻提示（ToastOverlay / ToastManager）。

支持 info / success / warning / error 四色，默认 2.5 秒自动淡出，
绝不使用模态弹窗打断高频操作（复制单号、排序、导出、后台新单合入、补识别完成）。
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPropertyAnimation, Qt, QTimer
from PySide6.QtWidgets import QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QWidget

_TOAST_PALETTE: dict[str, tuple[str, str, str, str]] = {
    # kind: (dot_color, fg, bg, border)
    "info": ("#3B82F6", "#F8FAFC", "rgba(15, 23, 42, 232)", "#334155"),
    "success": ("#10B981", "#ECFDF5", "rgba(6, 78, 59, 236)", "#059669"),
    "warning": ("#F59E0B", "#FFFBEB", "rgba(120, 53, 15, 238)", "#D97706"),
    "error": ("#F87171", "#FEF2F2", "rgba(127, 29, 29, 240)", "#DC2626"),
}


class ToastOverlay(QFrame):
    """主窗口顶部居中浮层轻提示控件。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("ToastOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setWindowFlags(Qt.WindowType.SubWindow)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 16, 8)
        layout.setSpacing(8)

        self._dot = QLabel("●")
        self._dot.setFixedWidth(12)
        self._dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._dot)

        self._label = QLabel("")
        self._label.setWordWrap(False)
        layout.addWidget(self._label)

        self._opacity = QGraphicsOpacityEffect(self)
        self._opacity.setOpacity(1.0)
        self.setGraphicsEffect(self._opacity)

        self._fade_anim = QPropertyAnimation(self._opacity, b"opacity", self)
        self._fade_anim.setDuration(145)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._fade_anim.finished.connect(self._on_anim_finished)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._start_fade_out)

        self._fading_out = False
        self.motion_enabled = True
        self.hide()

        parent.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.parent() and event.type() == QEvent.Type.Resize and self.isVisible():
            self._reposition()
        return super().eventFilter(watched, event)

    def show_message(self, message: str, *, kind: str = "info", duration_ms: int = 2500) -> None:
        text = (message or "").strip()
        if not text:
            return
        dot_c, fg, bg, border = _TOAST_PALETTE.get(kind, _TOAST_PALETTE["info"])
        self.setStyleSheet(
            f"QFrame#ToastOverlay {{"
            f"  background-color: {bg};"
            f"  border: 1px solid {border};"
            f"  border-radius: 10px;"
            f"}}"
        )
        self._dot.setStyleSheet(f"color: {dot_c}; font-size: 10px; background: transparent;")
        self._label.setStyleSheet(
            f"color: {fg}; font-size: 12px; font-weight: 500; background: transparent;"
        )
        self._label.setText(text)
        self.adjustSize()
        self._reposition()

        self._hide_timer.stop()
        self._fade_anim.stop()
        self._fading_out = False
        self._opacity.setOpacity(1.0)
        self.show()
        self.raise_()

        if duration_ms > 0:
            self._hide_timer.start(int(duration_ms))

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        sidebar = parent.findChild(QFrame, "Sidebar")
        left_offset = sidebar.width() if (sidebar is not None and sidebar.isVisible()) else 0
        work_w = max(260, parent.width() - left_offset)
        max_w = max(220, work_w - 48)
        self.setMaximumWidth(max_w)
        self.adjustSize()

        status_bar = parent.statusBar() if hasattr(parent, "statusBar") else None
        sb_h = status_bar.height() if (status_bar is not None and status_bar.isVisible()) else 0
        x = left_offset + max(16, (work_w - self.width()) // 2)
        y = max(16, parent.height() - sb_h - self.height() - 16)
        self.move(x, y)

    def _start_fade_out(self) -> None:
        if not self.isVisible():
            return
        if not self.motion_enabled:
            self.dismiss()
            return
        self._fading_out = True
        self._fade_anim.stop()
        self._fade_anim.setStartValue(1.0)
        self._fade_anim.setEndValue(0.0)
        self._fade_anim.start()

    def _on_anim_finished(self) -> None:
        if self._fading_out:
            self._fading_out = False
            self.hide()
            self._opacity.setOpacity(1.0)

    def dismiss(self) -> None:
        self._hide_timer.stop()
        self._fade_anim.stop()
        self._fading_out = False
        self.hide()


class ToastManager(QObject):
    """主窗口 Toast 便捷调度器，记录最近一条消息便于自动化测试断言。"""

    def __init__(self, host_widget: QWidget):
        super().__init__(host_widget)
        self.overlay = ToastOverlay(host_widget)
        self.last_message: str = ""
        self.last_kind: str = ""

    def show(self, message: str, kind: str = "info", duration_ms: int = 2500) -> None:
        self.last_message = (message or "").strip()
        self.last_kind = kind
        self.overlay.show_message(self.last_message, kind=kind, duration_ms=duration_ms)

    def info(self, message: str, duration_ms: int = 2500) -> None:
        self.show(message, kind="info", duration_ms=duration_ms)

    def success(self, message: str, duration_ms: int = 2500) -> None:
        self.show(message, kind="success", duration_ms=duration_ms)

    def warning(self, message: str, duration_ms: int = 3000) -> None:
        self.show(message, kind="warning", duration_ms=duration_ms)

    def error(self, message: str, duration_ms: int = 3500) -> None:
        self.show(message, kind="error", duration_ms=duration_ms)

    def dismiss(self) -> None:
        self.overlay.dismiss()
