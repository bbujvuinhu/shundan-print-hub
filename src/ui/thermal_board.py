"""Independent thermal label editor and draft file entry points."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from ..thermal_document import (
    Drawing, MAX_PAPER_MM, MAX_TEXT, MIN_PAPER_MM, Mark, Paper, Stroke, TextMark,
    fit_board, has_capacity, read_draft, save_draft,
)
from ..thermal_print import WindowsLabelPrinter
from .thermal_canvas import ThermalCanvas
from .thermal_preview import ThermalPrintDialog
from .theme import COLORS


DRAFT_FILTER = "热敏草稿 (*.shundan-label.json)"


def _label(text: str, role: str, parent=None) -> QLabel:
    label = QLabel(text, parent)
    label.setProperty("role", role)
    return label


def _number_box(low: float, high: float, initial: float, suffix="") -> QDoubleSpinBox:
    box = QDoubleSpinBox()
    box.setRange(low, high)
    box.setDecimals(1)
    box.setValue(initial)
    box.setSuffix(suffix)
    box.setKeyboardTracking(False)
    return box


class LabelTextDialog(QDialog):
    def __init__(self, value: str, points: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle("标签文字")
        self.resize(420, 280)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addWidget(_label("标签文字", "view-title"))
        self.editor = QPlainTextEdit(value)
        self.editor.setAccessibleName("输入中文或多行文字")
        self.editor.setPlaceholderText("输入文字，回车换行")
        self.editor.setTabChangesFocus(True)
        layout.addWidget(self.editor, 1)
        row = QHBoxLayout()
        label = QLabel("字号")
        row.addWidget(label)
        self.points = _number_box(6, 96, points, " pt")
        label.setBuddy(self.points)
        row.addWidget(self.points)
        row.addStretch()
        self.count = _label("", "muted")
        row.addWidget(self.count)
        layout.addLayout(row)
        buttons = QDialogButtonBox()
        self.confirm = buttons.addButton("应用文字", QDialogButtonBox.ButtonRole.AcceptRole)
        self.confirm.setProperty("variant", "primary")
        self.confirm.setAutoDefault(False)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole).setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.editor.textChanged.connect(self._update_count)
        self._update_count()
        self.editor.setFocus()

    def _update_count(self) -> None:
        value = self.editor.toPlainText()
        self.count.setText(f"{len(value)} / {MAX_TEXT} 字符")
        self.confirm.setEnabled(bool(value.strip()) and len(value) <= MAX_TEXT and "\0" not in value)


class ThermalBoardPage(QWidget):
    def __init__(self, data_dir: Path, export_dir: Path, jobs, parent=None, *, printer=None, native_enabled=True):
        super().__init__(parent)
        self.setObjectName("ThermalBoard")
        self.data_dir = data_dir
        self.export_dir = export_dir
        self.jobs = jobs
        self.printer = printer if printer is not None else WindowsLabelPrinter(enabled=native_enabled, stock=Paper())
        self.drawing = Drawing()
        self.saved = self.drawing
        self.path: Path | None = None
        self.preview: ThermalPrintDialog | None = None
        self._undo: list[Drawing] = []
        self._redo: list[Drawing] = []
        self._tool_widths = {"pen": 1.0, "erase": 5.0}
        self._size_pt = 18.0
        self._syncing = False
        self._build()
        self._sync_controls()

    @property
    def dirty(self) -> bool:
        return self.drawing != self.saved

    def _shortcut(self, sequence: str, action, *, host=None) -> None:
        shortcut = QShortcut(QKeySequence(sequence), host or self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(action)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 14, 22, 12)
        outer.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(7)
        heading = QVBoxLayout()
        heading.setSpacing(2)
        heading.addWidget(_label("热敏画板", "workspace-title"))
        self.draft_name = _label("", "secondary")
        heading.addWidget(self.draft_name)
        header.addLayout(heading, 1)
        self.open_button = QPushButton("打开草稿")
        self.open_button.setToolTip("打开本地草稿 (Ctrl+O)")
        self.open_button.clicked.connect(self.open_file)
        header.addWidget(self.open_button)
        self.save_button = QPushButton("保存草稿")
        self.save_button.setToolTip("保存本地草稿 (Ctrl+S)")
        self.save_button.clicked.connect(self.save_file)
        header.addWidget(self.save_button)
        outer.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(10)
        board = QFrame()
        board.setObjectName("ThermalStage")
        board_layout = QVBoxLayout(board)
        board_layout.setContentsMargins(1, 1, 1, 1)
        board_layout.setSpacing(0)
        self.canvas = ThermalCanvas()
        self.canvas.selection_changed.connect(self._sync_object)
        self.canvas.stroke_finished.connect(self._add_stroke)
        self.canvas.mark_moved.connect(self._replace_mark)
        self.canvas.text_requested.connect(self._new_text)
        self.canvas.edit_requested.connect(self.edit_text)
        self.canvas.delete_requested.connect(self.delete_selection)
        self.canvas.zoom_changed.connect(self._zoom_changed)

        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(9, 7, 9, 7)
        toolbar.setSpacing(5)
        self.tools = QButtonGroup(self)
        self.tool_buttons = {}
        for name, text, key in (("select", "选择", "V"), ("pen", "画笔", "B"), ("erase", "橡皮", "E"), ("text", "文字", "T")):
            button = QPushButton(text)
            button.setCheckable(True)
            button.setProperty("tool", "true")
            button.setToolTip(f"{text} ({key})")
            button.clicked.connect(lambda _checked, tool=name: self._set_tool(tool))
            self.tools.addButton(button)
            self.tool_buttons[name] = button
            toolbar.addWidget(button)
            self._shortcut(key, lambda b=button: b.click(), host=self.canvas)
        toolbar.addStretch(1)
        self.undo_button = QPushButton("撤销")
        self.undo_button.setToolTip("撤销 (Ctrl+Z)")
        self.undo_button.clicked.connect(self.undo)
        toolbar.addWidget(self.undo_button)
        self.redo_button = QPushButton("重做")
        self.redo_button.setToolTip("重做 (Ctrl+Y)")
        self.redo_button.clicked.connect(self.redo)
        toolbar.addWidget(self.redo_button)
        board_layout.addLayout(toolbar)
        board_layout.addWidget(self.canvas, 1)

        zoom = QHBoxLayout()
        zoom.setContentsMargins(9, 5, 9, 5)
        zoom.setSpacing(5)
        self.paper_caption = _label("", "secondary")
        zoom.addWidget(self.paper_caption, 1)
        zoom_out = QPushButton("−")
        zoom_out.setAccessibleName("缩小纸面")
        zoom_out.clicked.connect(lambda: self.canvas.zoom(1 / 1.2))
        zoom.addWidget(zoom_out)
        self.zoom_percent = _label("", "secondary")
        self.zoom_percent.setMinimumWidth(39)
        self.zoom_percent.setAlignment(Qt.AlignmentFlag.AlignCenter)
        zoom.addWidget(self.zoom_percent)
        zoom_in = QPushButton("＋")
        zoom_in.setAccessibleName("放大纸面")
        zoom_in.clicked.connect(lambda: self.canvas.zoom(1.2))
        zoom.addWidget(zoom_in)
        fit_button = QPushButton("适合窗口")
        fit_button.setToolTip("适合窗口 (Ctrl+0)")
        fit_button.clicked.connect(self.canvas.fit)
        zoom.addWidget(fit_button)
        board_layout.addLayout(zoom)
        body.addWidget(board, 1)

        inspector = QFrame()
        inspector.setProperty("card", "true")
        inspector.setFixedWidth(208)
        panel = QVBoxLayout(inspector)
        panel.setContentsMargins(13, 12, 13, 10)
        panel.setSpacing(7)
        panel.addWidget(_label("纸张规格", "section-title"))
        panel.addWidget(_label("76 × 130 mm   ·   竖向", "secondary"))

        line = QFrame()
        line.setObjectName("WorkspaceRule")
        line.setFixedHeight(1)
        panel.addWidget(line)
        panel.addWidget(_label("工具属性", "section-title"))
        self.width_label = _label("笔宽 mm", "secondary")
        panel.addWidget(self.width_label)
        self.stroke_width = _number_box(.2, 12, self._tool_widths["pen"])
        self.width_label.setBuddy(self.stroke_width)
        self.stroke_width.valueChanged.connect(self._set_width)
        panel.addWidget(self.stroke_width)
        points_label = _label("字号 pt", "secondary")
        panel.addWidget(points_label)
        self.text_points = _number_box(6, 96, self._size_pt)
        points_label.setBuddy(self.text_points)
        self.text_points.valueChanged.connect(self._change_text_size)
        panel.addWidget(self.text_points)
        self.selection_label = _label("", "secondary")
        panel.addWidget(self.selection_label)
        selection_row = QHBoxLayout()
        self.edit_button = QPushButton("编辑文字")
        self.edit_button.clicked.connect(self.edit_text)
        selection_row.addWidget(self.edit_button)
        self.delete_button = QPushButton("删除")
        self.delete_button.setToolTip("删除选中对象 (Delete)")
        self.delete_button.clicked.connect(self.delete_selection)
        selection_row.addWidget(self.delete_button)
        panel.addLayout(selection_row)
        panel.addStretch(1)

        self.clear_button = QPushButton("清空图稿")
        self.clear_button.setProperty("variant", "subtle")
        self.clear_button.clicked.connect(self.clear)
        panel.addWidget(self.clear_button)
        self.print_button = QPushButton("打印预检")
        self.print_button.setProperty("variant", "primary")
        self.print_button.setToolTip("打开打印预检 (Ctrl+P)")
        self.print_button.clicked.connect(self.open_preview)
        panel.addWidget(self.print_button)
        body.addWidget(inspector)
        outer.addLayout(body, 1)
        self.feedback = _label("在纸面上绘制，或选择文字工具添加标签。", "secondary")
        self.feedback.setWordWrap(True)
        outer.addWidget(self.feedback)

        for seq, action in (("Ctrl+S", self.save_file), ("Ctrl+O", self.open_file), ("Ctrl+Z", self.undo),
                            ("Ctrl+Y", self.redo), ("Ctrl+Shift+Z", self.redo), ("Ctrl+0", self.canvas.fit)):
            self._shortcut(seq, action)
        self._set_tool("pen")

    def _set_tool(self, tool: str) -> None:
        self.tool_buttons[tool].setChecked(True)
        self.canvas.set_tool(tool)
        drawing_tool = tool in self._tool_widths
        self.stroke_width.setEnabled(drawing_tool)
        if drawing_tool:
            self.width_label.setText("橡皮宽度 mm" if tool == "erase" else "笔宽 mm")
            self.stroke_width.blockSignals(True)
            self.stroke_width.setMaximum(24 if tool == "erase" else 12)
            self.stroke_width.setValue(self._tool_widths[tool])
            self.stroke_width.blockSignals(False)
            self.canvas.width_mm = self._tool_widths[tool]
        if tool != "select":
            self.canvas.set_selection(None)

    def _set_width(self, value: float) -> None:
        if self.canvas.tool in self._tool_widths:
            self._tool_widths[self.canvas.tool] = value
            self.canvas.width_mm = value

    def _zoom_changed(self, percentage: int) -> None:
        self.zoom_percent.setText(f"{percentage}%")

    def _sync_object(self) -> None:
        index = self.canvas.selection
        selected = self.drawing.marks[index] if index is not None else None
        self.edit_button.setEnabled(isinstance(selected, TextMark))
        self.delete_button.setEnabled(selected is not None)
        self.selection_label.setText("已选 1 个文字对象" if isinstance(selected, TextMark) else
                                     "已选 1 条笔迹" if selected is not None else "未选对象")
        self.text_points.blockSignals(True)
        self.text_points.setValue(selected.points if isinstance(selected, TextMark) else self._size_pt)
        self.text_points.blockSignals(False)

    def _sync_controls(self, selected: int | None = None) -> None:
        self._syncing = True
        size = self.drawing.paper
        self._syncing = False
        if size != self.canvas.drawing.paper:
            self.canvas.set_drawing(self.drawing, selected)
            self.canvas.fit()
        else:
            self.canvas.set_drawing(self.drawing, selected)
        self._sync_object()
        self.paper_caption.setText(size.size_label)
        name = self.path.name if self.path else "未命名草稿"
        self.draft_name.setText(f"{name}    {'未保存' if self.dirty else '已保存' if self.path else '空白纸张'}")
        self.draft_name.setToolTip(str(self.path) if self.path else name)
        self.undo_button.setEnabled(bool(self._undo))
        self.redo_button.setEnabled(bool(self._redo))
        self.clear_button.setEnabled(bool(self.drawing.marks))

    def _set_feedback(self, kind: str, text: str) -> None:
        token = {"error": "crimson", "success": "emerald", "warning": "amber"}.get(kind, "ink_secondary")
        self.feedback.setStyleSheet(f"color: {COLORS[token]};")
        self.feedback.setText(text)

    def _commit(self, drawing: Drawing, selected: int | None = None) -> None:
        if drawing == self.drawing:
            return
        if not has_capacity(drawing):
            self._set_feedback("error", "图稿已达到笔迹或对象上限。请保存草稿，再清空或删除部分内容。")
            self.canvas.update()
            return
        self._undo.append(self.drawing)
        self._undo = self._undo[-80:]
        self._redo.clear()
        self.drawing = drawing
        self._sync_controls(selected)

    def _add_stroke(self, stroke: Stroke) -> None:
        if stroke.erase and not self.drawing.marks:
            return
        self._commit(replace(self.drawing, marks=self.drawing.marks + (stroke,)))

    def _replace_mark(self, index: int, mark: Mark) -> None:
        marks = self.drawing.marks
        self._commit(replace(self.drawing, marks=marks[:index] + (mark,) + marks[index + 1:]), index)

    def _ask_text(self, point: QPointF, index: int | None = None) -> None:
        existing = self.drawing.marks[index] if index is not None else None
        if isinstance(existing, TextMark):
            dialog = LabelTextDialog(existing.text, existing.points, self)
        else:
            dialog = LabelTextDialog("", self._size_pt, self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.confirm.isEnabled():
                return
            self._size_pt = dialog.points.value()
            mark = TextMark(round(point.x(), 4), round(point.y(), 4), dialog.editor.toPlainText(), self._size_pt)
            self._set_tool("select")
            if index is None:
                self._commit(replace(self.drawing, marks=self.drawing.marks + (mark,)), len(self.drawing.marks))
            else:
                self._replace_mark(index, mark)
        finally:
            dialog.deleteLater()
            self.window().activateWindow()
            self.canvas.setFocus(Qt.FocusReason.OtherFocusReason)

    def _new_text(self, point: QPointF) -> None:
        self._ask_text(point)

    def edit_text(self) -> None:
        index = self.canvas.selection
        if index is not None and isinstance(mark := self.drawing.marks[index], TextMark):
            self._ask_text(QPointF(mark.x, mark.y), index)

    def _change_text_size(self, points: float) -> None:
        self._size_pt = points
        index = self.canvas.selection
        if index is not None and isinstance(mark := self.drawing.marks[index], TextMark):
            self._replace_mark(index, replace(mark, points=points))

    def delete_selection(self) -> None:
        index = self.canvas.selection
        if index is not None:
            marks = self.drawing.marks
            self._commit(replace(self.drawing, marks=marks[:index] + marks[index + 1:]))

    def undo(self) -> None:
        if self._undo:
            self._redo.append(self.drawing)
            self.drawing = self._undo.pop()
            self._sync_controls()

    def redo(self) -> None:
        if self._redo:
            self._undo.append(self.drawing)
            self.drawing = self._redo.pop()
            self._sync_controls()

    def clear(self) -> None:
        if self.drawing.marks and QMessageBox.question(self, "清空图稿", "清除纸面上的所有笔迹和文字？可以撤销。",
                                                       QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                                       QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes:
            self._commit(Drawing(self.drawing.paper))
            self._set_feedback("success", "图稿已清空，可用 Ctrl+Z 恢复。")

    def can_discard(self) -> bool:
        if not self.dirty:
            return True
        result = QMessageBox.question(self, "保存热敏草稿", "这份图稿有未保存的修改。要保存到本地吗？",
                                      QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                                      QMessageBox.StandardButton.Save)
        return result == QMessageBox.StandardButton.Discard or (result == QMessageBox.StandardButton.Save and self.save_file())

    def save_file(self) -> bool:
        target = self.path
        if target is None:
            path, _ = QFileDialog.getSaveFileName(self, "保存热敏草稿", str(self.data_dir / "热敏草稿.shundan-label.json"), DRAFT_FILTER)
            if not path:
                return False
            target = Path(path)
            if not target.name.casefold().endswith(".shundan-label.json"):
                target = target.with_name(target.name + ".shundan-label.json")
        try:
            self.save_to(target)
        except (OSError, ValueError) as error:
            self._set_feedback("error", f"草稿保存失败。{error}")
            return False
        return True

    def save_to(self, path: Path) -> None:
        if path.resolve() == getattr(self, "legacy_path", None):
            raise ValueError("请另选新文件名，保留原稿。")
        save_draft(path, fit_board(self.drawing))
        self.path = path
        self.saved = self.drawing
        self._sync_controls(self.canvas.selection)
        self._set_feedback("success", "草稿已保存到本地。")

    def open_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "打开热敏草稿", str(self.path or self.data_dir), DRAFT_FILTER)
        if path and self.can_discard():
            try:
                self.open_from(Path(path))
            except (OSError, ValueError) as error:
                self._set_feedback("error", f"无法打开草稿。{error}")

    def open_from(self, path: Path) -> None:
        source = read_draft(path)
        drawing = fit_board(source)
        self.legacy_path = path.resolve() if source != drawing else None
        self.path = None if self.legacy_path else path
        self.saved = self.drawing = drawing
        self._undo.clear()
        self._redo.clear()
        self._sync_controls()
        self.canvas.fit()
        self._set_feedback("success", "旧稿已等比居中，保存时另存新稿。" if self.legacy_path else "草稿已打开。")

    def open_preview(self) -> ThermalPrintDialog:
        if self.preview is not None:
            self.preview.raise_()
            return self.preview
        self.preview = ThermalPrintDialog(fit_board(self.drawing), self.jobs, self.printer, self.export_dir, self)
        self.preview.feedback.connect(self._set_feedback)
        self.preview.finished.connect(self._preview_closed)
        self.preview.open()
        return self.preview

    def _preview_closed(self) -> None:
        self.preview = None
