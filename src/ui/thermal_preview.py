"""Preflight for label artwork, with explicit local PDF and native destinations."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from ..thermal_document import Drawing, Paper, Raster, render_raster, save_pdf
from ..thermal_print import DevicePage, Submission, SubmissionGate, WindowsLabelPrinter, is_capture_queue
from .theme import COLORS


class PrintSheetView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(250, 220)
        self.setAccessibleName("原尺寸纸张与可打印区预览")
        self.paper = Paper()
        self.image = None
        self.device: DevicePage | None = None

    def set_preview(self, paper: Paper, raster: Raster | None, device: DevicePage | None) -> None:
        self.paper = paper
        self.image = raster.preview_image() if raster is not None else None
        self.device = device
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#E2E7EE"))
        scale = min((self.width() - 46) / self.paper.width, (self.height() - 42) / self.paper.height)
        width, height = self.paper.width * scale, self.paper.height * scale
        sheet = QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)
        painter.fillRect(sheet.translated(3, 4), QColor("#A6B5C7"))
        painter.fillRect(sheet, Qt.GlobalColor.white)
        if self.image is not None:
            painter.drawImage(sheet, self.image)
        if self.device:
            x, y, w, h = self.device.printable_mm
            area = QRectF(sheet.left() + x * scale, sheet.top() + y * scale, w * scale, h * scale)
            tint = QColor(230, 165, 67, 108)
            painter.fillRect(QRectF(sheet.left(), sheet.top(), width, area.top() - sheet.top()), tint)
            painter.fillRect(QRectF(sheet.left(), area.bottom(), width, sheet.bottom() - area.bottom()), tint)
            painter.fillRect(QRectF(sheet.left(), area.top(), area.left() - sheet.left(), area.height()), tint)
            painter.fillRect(QRectF(area.right(), area.top(), sheet.right() - area.right(), area.height()), tint)
            painter.setPen(QPen(QColor(COLORS["amber"]), 1.3, Qt.PenStyle.DashLine))
            painter.drawRect(area)
        painter.setPen(QPen(QColor("#8395AB"), 1))
        painter.drawRect(sheet)
        painter.end()


class ThermalPrintDialog(QDialog):
    submitted_to_driver = Signal()
    feedback = Signal(str, str)

    def __init__(self, drawing: Drawing, jobs, printer: WindowsLabelPrinter, export_dir: Path, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("热敏画板 · 打印预检")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(730, 534)
        self.drawing = drawing
        self.jobs = jobs
        self.printer = printer
        self.export_dir = export_dir
        self.device: DevicePage | None = None
        self.raster: Raster | None = None
        self.outcome: Submission | None = None
        self._gate: SubmissionGate | None = None
        self._submitted = False
        self._listing = False
        self._tasks: dict[str, str] = {}
        self._device_job = ""
        self._render_job = ""
        self._build()
        jobs.job_finished.connect(self._finished)
        jobs.job_failed.connect(self._failed)
        self.submitted_to_driver.connect(self._starting)
        self._choose_target()
        if getattr(printer, "enabled", True):
            self._discover()
        else:
            self.refresh.setEnabled(False)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 14)
        outer.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("打印预检")
        title.setProperty("role", "view-title")
        header.addWidget(title)
        header.addStretch()
        self.size_label = QLabel()
        self.size_label.setProperty("role", "secondary")
        header.addWidget(self.size_label)
        outer.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(12)
        self.sheet_view = PrintSheetView()
        body.addWidget(self.sheet_view, 1)

        panel = QFrame()
        panel.setProperty("card", "true")
        panel.setFixedWidth(288)
        controls = QVBoxLayout(panel)
        controls.setContentsMargins(14, 12, 14, 12)
        controls.setSpacing(8)
        dest_heading = QHBoxLayout()
        dest_label = QLabel("输出目标")
        dest_label.setProperty("role", "section-title")
        dest_heading.addWidget(dest_label)
        dest_heading.addStretch()
        self.refresh = QPushButton("查找设备")
        self.refresh.clicked.connect(self._discover)
        dest_heading.addWidget(self.refresh)
        controls.addLayout(dest_heading)
        self.target = QComboBox()
        self.target.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target.setAccessibleName("输出目标")
        self.target.addItem("本地 PDF", "")
        self.target.currentIndexChanged.connect(self._choose_target)
        dest_label.setBuddy(self.target)
        controls.addWidget(self.target)

        self.device_hint = QLabel()
        self.device_hint.setProperty("role", "secondary")
        self.device_hint.setWordWrap(True)
        controls.addWidget(self.device_hint)

        self.pdf_specs = QWidget()
        pdf_row = QHBoxLayout(self.pdf_specs)
        pdf_row.setContentsMargins(0, 0, 0, 0)
        pdf_label = QLabel("PDF 分辨率")
        pdf_row.addWidget(pdf_label)
        self.dpi = QComboBox()
        self.dpi.setAccessibleName("PDF DPI")
        for val in (203, 300, 600):
            self.dpi.addItem(f"{val} DPI", val)
        self.dpi.currentIndexChanged.connect(self._choose_target)
        pdf_label.setBuddy(self.dpi)
        pdf_row.addWidget(self.dpi, 1)
        controls.addWidget(self.pdf_specs)

        self.stock_specs = QWidget()
        stock_row = QHBoxLayout(self.stock_specs)
        stock_row.setContentsMargins(0, 0, 0, 0)
        count_label = QLabel("份数")
        stock_row.addWidget(count_label)
        self.copies = QSpinBox()
        self.copies.setAccessibleName("打印份数")
        self.copies.setRange(1, 20)
        self.copies.valueChanged.connect(self._update_action)
        count_label.setBuddy(self.copies)
        stock_row.addWidget(self.copies)
        stock_row.addStretch()
        stock_row.addWidget(QLabel("实际尺寸 100%"))
        controls.addWidget(self.stock_specs)

        self.crop_description = QLabel()
        self.crop_description.setWordWrap(True)
        self.crop_description.setProperty("role", "notice")
        controls.addWidget(self.crop_description)
        self.allow_crop = QCheckBox("允许裁切后提交")
        self.allow_crop.toggled.connect(self._update_action)
        controls.addWidget(self.allow_crop)
        controls.addStretch(1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(44)
        self.status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        controls.addWidget(self.status)
        actions = QHBoxLayout()
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.reject)
        self.close_button.setAutoDefault(False)
        actions.addWidget(self.close_button)
        self.action = QPushButton("导出 PDF")
        self.action.setProperty("variant", "primary")
        self.action.setAutoDefault(False)
        self.action.clicked.connect(self._commit)
        actions.addWidget(self.action, 1)
        controls.addLayout(actions)
        body.addWidget(panel)
        outer.addLayout(body, 1)

    def _run(self, task, function, **kwargs) -> str:
        job = self.jobs.submit_thermal_task(function, **kwargs)
        self._tasks[job] = task
        return job

    def _forget(self, ident: str) -> None:
        if ident:
            self._tasks.pop(ident, None)
            self.jobs.cancel_job(ident)

    def _discover(self) -> None:
        self._listing = True
        self.refresh.setEnabled(False)
        self.refresh.setText("查找中…")
        self._update_action()
        self._run("list", self.printer.discover)

    def _choose_target(self) -> None:
        self._forget(self._device_job)
        self._forget(self._render_job)
        name = self.target.currentData() or ""
        self.target.setToolTip(str(name) if name else "保存到本地的单页 PDF")
        self.device = None
        self.raster = None
        self.allow_crop.setChecked(False)
        self.sheet_view.set_preview(self.drawing.paper, None, None)
        self.size_label.setText(f"{self.drawing.paper.size_label}    单色")
        self.pdf_specs.setVisible(not name)
        self.stock_specs.setVisible(bool(name))
        self.device_hint.setText("正在读取驱动纸张、边距与状态…" if name else "整张纸可输出。可另选已安装的实体设备。")
        self._message("正在生成位图…" if not name else "正在预检…")
        self._show_crop()
        self._update_action()
        if name:
            self._device_job = self._run("probe", self.printer.probe, name=name, paper=self.drawing.paper)
        else:
            self._render()

    def _render(self) -> None:
        if self.device is None:
            x = y = int(self.dpi.currentData())
            size = None
        else:
            x, y = self.device.dpi_x, self.device.dpi_y
            size = self.device.width, self.device.height
        self._render_job = self._run("render", render_raster, drawing=self.drawing, dpi_x=x, dpi_y=y, size=size)

    def _message(self, message: str, kind: str = "") -> None:
        color = {"error": "crimson", "warning": "amber", "success": "emerald"}.get(kind, "ink_secondary")
        self.status.setStyleSheet(f"color: {COLORS[color]};")
        self.status.setText(message)
        self.status.setToolTip(message)

    def _has_crop(self) -> bool:
        return bool(self.raster and self.device and self.raster.would_crop(self.device.printable))

    def _show_crop(self) -> None:
        crop = self._has_crop()
        paper_edge = bool(self.raster and self.raster.objects_beyond_paper)
        text = "有对象超出纸边，纸外部分会裁切。" if paper_edge else ""
        if crop and not paper_edge:
            text = "黑色内容进入裁切区。可调整图稿，或确认后继续。"
        if self.device:
            text = "琥珀色边缘为驱动裁切区。" + (f"\n{text}" if text else "")
        self.crop_description.setText(text)
        self.crop_description.setVisible(bool(text))
        self.allow_crop.setVisible(crop)

    def _update_action(self) -> None:
        native = bool(self.target.currentData())
        enabled = self.raster is not None and self._gate is None and not self._submitted
        if native:
            enabled = enabled and not self._listing and bool(self.device and self.raster.ink_bounds) and (not self._has_crop() or self.allow_crop.isChecked())
        self.action.setEnabled(enabled)
        self.action.setText(f"提交 {self.copies.value()} 份" if native else "导出 PDF")

    def _finished(self, ident: str, _kind: str, result) -> None:
        task = self._tasks.pop(ident, None)
        if task == "list":
            self._listing = False
            self.refresh.setText("刷新设备")
            self.refresh.setEnabled(True)
            selected = self.target.currentData() or ""
            self.target.blockSignals(True)
            while self.target.count() > 1:
                self.target.removeItem(1)
            for name in result:
                if name and not is_capture_queue(name):
                    self.target.addItem(name, name)
            self.target.setCurrentIndex(max(0, self.target.findData(selected)))
            self.target.blockSignals(False)
            if selected:
                self._choose_target()
            if self.target.count() == 1:
                self.device_hint.setText("未找到设备。可连接打印机后刷新，或导出 PDF。")
            self._update_action()
        elif task == "probe":
            self.device = result
            page = result.paper
            x, y, w, h = result.printable_mm
            self.device_hint.setText(f"驱动纸张 {page.width:.2f} × {page.height:.2f} mm\n"
                                     f"可打印区 {w:.2f} × {h:.2f} mm\n"
                                     f"距左 {x:.2f} mm / 距上 {y:.2f} mm")
            self._render()
        elif task == "render":
            self.raster = result
            device = self.device
            w, h = result.image.size
            dpi = f"{device.dpi_x} × {device.dpi_y}" if device else str(self.dpi.currentData())
            paper = device.paper if device else self.drawing.paper
            self.sheet_view.set_preview(paper, result, device)
            self.size_label.setText(f"{self.drawing.paper.size_label}    {dpi} DPI    {w} × {h} px")
            self._message("预检就绪。" if result.ink_bounds else "纸面没有黑色内容。", "success" if result.ink_bounds else "warning")
            self._show_crop()
            self._update_action()
        elif task == "submit":
            self._end_submission(result)

    def _failed(self, ident: str, _kind: str, message: str) -> None:
        task = self._tasks.pop(ident, None)
        message = message.split(": ", 1)[-1]
        if task == "list":
            self._listing = False
            self.refresh.setText("刷新设备")
            self.refresh.setEnabled(True)
            self.device_hint.setText("读取设备列表失败。仍可导出 PDF。")
            self.device_hint.setToolTip(message)
            self._update_action()
        elif task in ("probe", "render"):
            self._message(message, "error")
            self._update_action()
        elif task == "submit":
            self._end_submission(Submission("uncertain", f"提交状态无法确认。{message} 请核对队列与出纸。"))

    def export_to(self, path: Path) -> None:
        if self.raster is None or self.device is not None:
            raise ValueError("请选择本地 PDF 并等待预览。")
        save_pdf(path, self.drawing.paper, self.raster)
        self._message(f"已保存 {path.name}", "success")
        self.feedback.emit("success", f"已导出 PDF  {path.name}")

    def _commit(self) -> None:
        if not self.action.isEnabled():
            return
        if not self.target.currentData():
            path, _ = QFileDialog.getSaveFileName(self, "导出热敏标签 PDF", str(self.export_dir / "热敏标签.pdf"), "PDF (*.pdf)")
            if path:
                target = Path(path)
                try:
                    self.export_to(target if target.suffix.lower() == ".pdf" else target.with_name(target.name + ".pdf"))
                except (OSError, ValueError) as error:
                    self._message(f"PDF 保存失败。{error}", "error")
            return
        self._gate = SubmissionGate()
        self.target.setEnabled(False)
        self.refresh.setEnabled(False)
        self.copies.setEnabled(False)
        self.allow_crop.setEnabled(False)
        self.close_button.setText("取消提交准备")
        self._message("正在重新校验设备状态和纸型…")
        self._update_action()
        self._run("submit", self.printer.submit, expected=self.device, paper=self.drawing.paper,
                  raster=self.raster, copies=self.copies.value(), allow_crop=self.allow_crop.isChecked(),
                  gate=self._gate, starting=self.submitted_to_driver.emit)

    def _starting(self) -> None:
        self.close_button.setEnabled(False)
        self._message("驱动正在接收，请等待提交结果…")

    def _end_submission(self, result: Submission) -> None:
        self.outcome = result
        self._gate = None
        self._submitted = result.state in ("submitted", "uncertain")
        kind = {"submitted": "success", "cancelled": "warning", "rejected": "error", "uncertain": "error"}[result.state]
        if not self._submitted:
            self.target.setEnabled(True)
            self.refresh.setEnabled(True)
            self.copies.setEnabled(True)
            self.allow_crop.setEnabled(True)
            if result.state == "rejected":
                self.raster = None
        self.close_button.setEnabled(True)
        self.close_button.setText("关闭")
        self._message(result.detail, kind)
        self.feedback.emit(kind, result.detail)
        self._update_action()

    def reject(self) -> None:
        if self._gate is not None:
            if self._gate.cancel():
                self.close_button.setEnabled(False)
                self._message("正在取消准备，尚未提交到驱动。", "warning")
            return
        for job in list(self._tasks):
            self._forget(job)
        super().reject()
