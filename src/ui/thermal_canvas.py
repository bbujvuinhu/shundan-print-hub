"""Interactive editing surface. Tool overlays only exist in this widget."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

from ..thermal_document import Drawing, Mark, MAX_POINTS, Stroke, TextMark, hit_test, mark_bounds, move_mark, paint_marks, paint_stroke
from .theme import COLORS, get_mono_font, get_ui_font

WORK_MAT = QColor("#E2E7EE")
RULER_INK = QColor("#435670")


class ThermalCanvas(QWidget):
    stroke_finished = Signal(object)
    mark_moved = Signal(int, object)
    selection_changed = Signal(object)
    text_requested = Signal(object)
    edit_requested = Signal()
    delete_requested = Signal()
    zoom_changed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(280, 220)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("毫米纸面")
        self.setMouseTracking(True)
        self.setToolTip("中键拖动纸面，Ctrl + 滚轮缩放。")
        self.drawing = Drawing()
        self.tool = "pen"
        self.width_mm = 1.0
        self.selection: int | None = None
        self._zoom: float | None = None
        self._pan = QPointF()
        self._pan_anchor: QPointF | None = None
        self._pointer: QPointF | None = None
        self._points: list[tuple[float, float]] = []
        self._move_anchor: QPointF | None = None
        self._moved: Mark | None = None
        self._cache_key = None
        self._cache = QImage()
        self._live = QImage()
        self.setCursor(Qt.CursorShape.CrossCursor)

    @property
    def scale(self) -> float:
        if self._zoom is not None:
            return self._zoom
        return max(.1, min((self.width() - 106) / self.drawing.paper.width,
                            (self.height() - 82) / self.drawing.paper.height))

    @property
    def sheet(self) -> QRectF:
        paper = self.drawing.paper
        w, h = paper.width * self.scale, paper.height * self.scale
        return QRectF((self.width() - w) / 2 + 11 + self._pan.x(),
                      (self.height() - h) / 2 + 8 + self._pan.y(), w, h)

    def screen_point(self, x_mm: float, y_mm: float):
        return (self.sheet.topLeft() + QPointF(x_mm * self.scale, y_mm * self.scale)).toPoint()

    def _point_mm(self, pos: QPointF) -> QPointF:
        offset = (pos - self.sheet.topLeft()) / self.scale
        paper = self.drawing.paper
        return QPointF(max(0, min(paper.width, offset.x())), max(0, min(paper.height, offset.y())))

    def set_drawing(self, drawing: Drawing, selected: int | None = None) -> None:
        if drawing != self.drawing:
            self.drawing = drawing
            self._cache_key = None
        self.set_selection(selected)
        self.update()

    def set_selection(self, index: int | None) -> None:
        if self.selection != index:
            self.selection = index
            self.selection_changed.emit(index)
            self.update()

    def set_tool(self, tool: str) -> None:
        self.tool = tool
        self.setCursor(Qt.CursorShape.ArrowCursor if tool == "select" else Qt.CursorShape.CrossCursor)
        self.update()

    def fit(self) -> None:
        self._zoom = None
        self._pan = QPointF()
        self.zoom_changed.emit(round(self.scale * 25.4 / 96 * 100))
        self.update()

    def zoom(self, step: float) -> None:
        new_scale = max(.28, min(12, self.scale * step))
        self._pan *= new_scale / self.scale
        self._zoom = new_scale
        self.zoom_changed.emit(round(new_scale * 25.4 / 96 * 100))
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._zoom is None:
            self.zoom_changed.emit(round(self.scale * 25.4 / 96 * 100))

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.angleDelta().y():
            self.zoom(1.2 if event.angleDelta().y() > 0 else 1 / 1.2)
            event.accept()
        else:
            super().wheelEvent(event)

    def _render_marks(self, painter: QPainter, marks: tuple[Mark, ...]) -> None:
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        painter.scale(self.scale, self.scale)
        painter.setClipRect(self.drawing.paper.rect)
        paint_marks(painter, marks)

    def _ensure_cache(self) -> None:
        size = self.sheet.size()
        dpr = self.devicePixelRatioF()
        w, h = max(1, math.ceil(size.width() * dpr)), max(1, math.ceil(size.height() * dpr))
        key = (w, h, self.scale, dpr)
        if self._cache_key == key:
            return
        self._cache = QImage(w, h, QImage.Format.Format_Grayscale8)
        self._cache.setDevicePixelRatio(dpr)
        self._cache.fill(Qt.GlobalColor.white)
        painter = QPainter(self._cache)
        self._render_marks(painter, self.drawing.marks)
        painter.end()
        self._cache_key = key

    def _draw_segment(self, points: tuple[tuple[float, float], ...]) -> None:
        painter = QPainter(self._live)
        self._render_marks(painter, (Stroke(points, self.width_mm, self.tool == "erase"),))
        painter.end()
        rect = mark_bounds(Stroke(points, self.width_mm))
        sheet = self.sheet
        dirty = QRectF(sheet.x() + rect.x() * self.scale, sheet.y() + rect.y() * self.scale,
                       rect.width() * self.scale, rect.height() * self.scale)
        self.update(dirty.adjusted(-3, -3, 3, 3).toAlignedRect())

    def _paint_rulers(self, painter: QPainter, sheet: QRectF) -> None:
        x, y, w, h = sheet.x(), sheet.y(), sheet.width(), sheet.height()
        painter.fillRect(QRectF(x - 28, y - 25, 27, 24), QColor("#CFD8E4"))
        painter.fillRect(QRectF(x, y - 25, w, 24), QColor("#D5DEE9"))
        painter.fillRect(QRectF(x - 28, y, 27, h), QColor("#D5DEE9"))
        painter.setFont(get_mono_font(10))
        painter.setPen(RULER_INK)
        painter.drawText(QPointF(x - 23, y - 8), "mm")
        spacing = 5 if self.scale >= 2 else 10 if self.scale >= 1 else 20
        label_spacing = spacing * (2 if spacing * self.scale >= 14 else 4)
        for mm in range(0, int(self.drawing.paper.width) + 1, spacing):
            px = x + mm * self.scale
            large = mm % label_spacing == 0
            painter.drawLine(QPointF(px, y - 1), QPointF(px, y - (9 if large else 5)))
            if large:
                painter.drawText(QPointF(px + 2, y - 11), str(mm))
        for mm in range(0, int(self.drawing.paper.height) + 1, spacing):
            py = y + mm * self.scale
            large = mm % label_spacing == 0
            painter.drawLine(QPointF(x - 1, py), QPointF(x - (9 if large else 5), py))
            if large:
                painter.drawText(QPointF(x - 27, py + 9), str(mm))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(event.rect(), WORK_MAT)
        painter.setPen(QPen(QColor("#B9C6D6"), 1))
        rect = event.rect()
        points = [QPointF(x, y) for y in range(rect.top() // 16 * 16, rect.bottom() + 1, 16)
                  for x in range(rect.left() // 16 * 16, rect.right() + 1, 16)]
        if points:
            painter.drawPoints(points)
        sheet = self.sheet
        self._paint_rulers(painter, sheet)
        painter.fillRect(sheet.translated(2, 4).adjusted(-1, -1, 3, 2), QColor("#A6B5C7"))
        painter.fillRect(sheet, Qt.GlobalColor.white)
        painter.save()
        painter.setClipRect(sheet)
        if self._moved is not None and self.selection is not None:
            idx = self.selection
            marks = self.drawing.marks
            painter.save()
            painter.translate(sheet.topLeft())
            self._render_marks(painter, marks[:idx] + (self._moved,) + marks[idx + 1:])
            painter.restore()
        else:
            self._ensure_cache()
            painter.drawImage(sheet.topLeft(), self._live if self._points else self._cache)
        if not self.drawing.marks and not self._points and sheet.width() > 130:
            painter.setPen(RULER_INK)
            painter.setFont(get_ui_font(14, bold=True))
            painter.drawText(sheet, Qt.AlignmentFlag.AlignCenter, "空白面单")
        painter.restore()
        painter.setPen(QPen(QColor("#8B9CB0"), 1))
        painter.drawRect(sheet.adjusted(-.5, -.5, .5, .5))
        if self.selection is not None:
            mark = self._moved or self.drawing.marks[self.selection]
            bounds = mark_bounds(mark)
            outline = QRectF(sheet.x() + bounds.x() * self.scale, sheet.y() + bounds.y() * self.scale,
                             bounds.width() * self.scale, bounds.height() * self.scale).adjusted(-3, -3, 3, 3)
            painter.setClipRect(sheet)
            painter.setPen(QPen(QColor(COLORS["primary"]), 1.5, Qt.PenStyle.DashLine))
            painter.drawRect(outline)
            painter.setClipping(False)
        if self.tool == "erase" and self._pointer is not None and sheet.contains(self._pointer):
            radius = self.scale * self.width_mm / 2
            painter.setPen(QPen(QColor(COLORS["primary"]), 1))
            painter.drawEllipse(self._pointer, radius, radius)
        if self.hasFocus():
            painter.setPen(QPen(QColor(COLORS["primary"]), 2))
            painter.drawRect(self.rect().adjusted(1, 1, -2, -2))
        painter.end()

    def _append_point(self, position: QPointF, *, final: bool = False) -> None:
        pt = self._point_mm(position)
        xy = (round(pt.x(), 4), round(pt.y(), 4))
        x, y = self._points[-1]
        if xy != (x, y) and (final or math.hypot(xy[0] - x, xy[1] - y) >= .08) and len(self._points) < MAX_POINTS:
            self._points.append(xy)
            self._draw_segment(((x, y), xy))

    def mousePressEvent(self, event) -> None:
        pos = event.position()
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_anchor = pos - self._pan
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() != Qt.MouseButton.LeftButton or not self.sheet.contains(pos):
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        pt = self._point_mm(pos)
        if self.tool == "text":
            self.text_requested.emit(pt)
        elif self.tool == "select":
            self.set_selection(hit_test(self.drawing.marks, pt, 5 / self.scale))
            self._move_anchor = pt if self.selection is not None else None
        else:
            self.set_selection(None)
            self._ensure_cache()
            self._live = QImage(self._cache)
            self._points = [(round(pt.x(), 4), round(pt.y(), 4))]
            self._draw_segment(tuple(self._points))
            if len(self.drawing.marks) == 0:
                self.update(self.sheet.toAlignedRect())

    def mouseMoveEvent(self, event) -> None:
        previous = self._pointer
        pos = event.position()
        self._pointer = pos
        if self._pan_anchor is not None:
            self._pan = pos - self._pan_anchor
            self.update()
        elif self._points:
            self._append_point(pos)
        elif self._move_anchor is not None and self.selection is not None:
            self._moved = move_mark(self.drawing.marks[self.selection], self._point_mm(pos) - self._move_anchor,
                                    self.drawing.paper)
            self.update()
        if self.tool == "erase":
            diameter = self.scale * self.width_mm + 6
            square = QRectF(0, 0, diameter, diameter)
            for center in (previous, pos):
                if center is not None:
                    square.moveCenter(center)
                    self.update(square.toAlignedRect())

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_anchor = None
            self.set_tool(self.tool)
        elif event.button() == Qt.MouseButton.LeftButton:
            if self._points:
                self._append_point(event.position(), final=True)
                stroke = Stroke(tuple(self._points), self.width_mm, self.tool == "erase")
                self._points.clear()
                self._live = QImage()
                self.stroke_finished.emit(stroke)
            elif self._move_anchor is not None and self.selection is not None:
                index = self.selection
                moved = move_mark(self.drawing.marks[index], self._point_mm(event.position()) - self._move_anchor,
                                  self.drawing.paper)
                self._moved = None
                self.mark_moved.emit(index, moved)
            self._move_anchor = None
            self.update()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.tool in ("text", "select"):
            idx = hit_test(self.drawing.marks, self._point_mm(event.position()), 4 / self.scale)
            if idx is not None and isinstance(self.drawing.marks[idx], TextMark):
                self.set_selection(idx)
                self.edit_requested.emit()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        arrows = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0), Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}
        if self.selection is not None and key in arrows:
            index = self.selection
            self.mark_moved.emit(index, move_mark(self.drawing.marks[index], QPointF(*arrows[key]), self.drawing.paper))
        elif self.selection is not None and key == Qt.Key.Key_Delete:
            self.delete_requested.emit()
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.selection is not None:
                self.edit_requested.emit()
            elif self.tool == "text":
                self.text_requested.emit(QPointF(min(10, self.drawing.paper.width / 3), min(10, self.drawing.paper.height / 3)))
            else:
                super().keyPressEvent(event)
                return
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def leaveEvent(self, event) -> None:
        self._pointer = None
        if self.tool == "erase":
            self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:
        self.update()
        super().focusOutEvent(event)
