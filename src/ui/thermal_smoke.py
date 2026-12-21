"""Isolated acceptance fixture for the Windows package, using synthetic artwork."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

from PIL import ImageChops
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtPdf import QPdfDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from ..models import BATCH_STATE_FAILED, ProductItem, WaybillRecord, apply_safety_review_policy
from ..thermal_document import Paper, TextMark, render_raster
from .thermal_board import LabelTextDialog

LEFT = Qt.MouseButton.LeftButton
CTRL = Qt.KeyboardModifier.ControlModifier
ALT = Qt.KeyboardModifier.AltModifier


def wait_for(predicate, timeout: float = 6.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError("等待界面状态超时。")
        QTest.qWait(15)


def _records():
    entries = (
        ("中通", "DEMO-001", "浙江", "杭州", "帆布工具袋", "米白", "双件合包"),
        ("中通", "DEMO-002", "浙江", "宁波", "帆布工具袋", "砂灰", ""),
        ("圆通", "DEMO-003", "江苏", "苏州", "防水收纳包", "深蓝", "先复核款式"),
        ("圆通", "DEMO-004", "江苏", "苏州", "防水收纳包", "黑色", ""),
        ("顺丰", "", "广东", "深圳", "标签收纳盒", "透明", "需补录单号"),
        ("中通", "DEMO-002", "浙江", "宁波", "帆布工具袋", "砂灰", "同批重复"),
        ("邮政", "DEMO-007", "上海", "", "牛皮纸信封", "原色", "提交失败"),
        ("顺丰", "DEMO-008", "广东", "佛山", "封箱胶带", "棕色", ""),
        ("顺丰", "DEMO-009", "广东", "广州", "封箱胶带", "透明", ""),
    )
    file_hash = hashlib.sha256(b"v04-layout-demo").hexdigest()
    for index, (carrier, number, province, city, product, color, remark) in enumerate(entries, 1):
        record = WaybillRecord(
            seq=index, source_file="layout-demo.xps", source_path="synthetic/layout-demo.xps",
            page_index=index, carrier=carrier, tracking_no=number, province=province, city=city,
            three_seg_code=f"D{index:02d}-A", file_sha256=file_hash, orig_order=index,
            selected=index in (1, 3), is_duplicate=index in (2, 6),
            duplicate_count=2, duplicate_info="同批重复" if index in (2, 6) else "",
            batch_state=BATCH_STATE_FAILED if index == 7 else "pending", order_remark=remark,
            items=[ProductItem(name=product, specification=color, quantity=2 if index == 1 else 1, unit="件")],
        )
        yield apply_safety_review_policy(record, preserve_manual_selection=True)


def _screen(window, output: Path) -> list[int]:
    QApplication.processEvents()
    image = window.grab()
    if not image.save(str(output), "PNG"):
        raise OSError(f"无法保存截图 {output}")
    return [image.width(), image.height()]


def exercise_thermal(win, directory: Path, *, compact: bool = False) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    win.activateWindow()
    win.raise_()
    wait_for(win.isActiveWindow)
    win.switch_page(0)
    win.table_model.set_records(list(_records()))
    for row in (0, 2):
        win.table_model.set_record_selected(win.records[row].page_id, True)
    win._apply_printer_list(["演示热敏机"])
    if not compact:
        win.set_drawer_visible(True, user_action=False)
    win.table_view.select_page_id(win.records[0].page_id, scroll=False)
    QTest.keyClick(win.table_view, Qt.Key.Key_F, CTRL)
    wait_for(win.edt_search.hasFocus)
    assert "2/" in win.lbl_status_right.text()
    assert win.nav_btn_workbench.isChecked()
    workbench_px = _screen(win, directory / "workbench.png")

    QTest.keyClick(win.edt_search, Qt.Key.Key_4, ALT)
    wait_for(lambda: win.nav_btn_thermal.hasFocus() and win.nav_btn_thermal.isChecked())
    page = win.page_thermal
    assert page.drawing.paper == Paper() and not page.drawing.marks
    assert win.rect().contains(page.print_button.mapTo(win, page.print_button.rect().bottomRight()))
    _screen(win, directory / "blank.png")
    canvas = page.canvas

    def stroke(points, width=1.25, tool="pen"):
        page.tool_buttons[tool].click()
        page.stroke_width.setValue(width)
        positions = [canvas.screen_point(*point) for point in points]
        QTest.mousePress(canvas, LEFT, pos=positions[0])
        for pos in positions[1:]:
            QTest.mouseMove(canvas, pos)
        QTest.mouseRelease(canvas, LEFT, pos=positions[-1])

    def text_input(value: str, x=None, y=None, points: float = 18):
        completed = []

        def fill():
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, LabelTextDialog):
                return
            dialog.editor.selectAll()
            event = QInputMethodEvent()
            event.setCommitString(value)
            QApplication.sendEvent(dialog.editor, event)
            dialog.points.setValue(points)
            completed.append(dialog.editor.toPlainText())
            dialog.confirm.click()

        QTimer.singleShot(0, fill)
        if x is None:
            page.edit_button.click()
        else:
            page.tool_buttons["text"].click()
            QTest.mouseClick(canvas, LEFT, pos=canvas.screen_point(x, y))
        assert completed == [value]
        if QApplication.platformName() == "offscreen":
            QApplication.setActiveWindow(win)
            canvas.setFocus(Qt.FocusReason.OtherFocusReason)
        wait_for(canvas.hasFocus)

    stroke(((14, 41), (29, 41.6), (49, 41), (58, 41.4), (64, 40.9)))
    first = render_raster(page.drawing, 203, 203)
    assert first.ink_bounds and first.image.getpixel((round(49 * 203 / 25.4), round(41 * 203 / 25.4))) == 0
    stroke(((48, 36), (48, 41), (48, 45)), 5, "erase")
    erased = render_raster(page.drawing, 203, 203)
    assert erased.image.getpixel((round(49 * 203 / 25.4), round(41 * 203 / 25.4))) == 255
    QTest.keyClick(canvas, Qt.Key.Key_Z, CTRL)
    assert len(page.drawing.marks) == 1
    QTest.keyClick(canvas, Qt.Key.Key_Y, CTRL)
    assert len(page.drawing.marks) == 2
    assert render_raster(page.drawing, 203, 203).image.tobytes() == erased.image.tobytes()

    text_input("仓储拣货", 14, 13, 30)
    text_input("拣货标签", points=30)
    assert isinstance(page.drawing.marks[-1], TextMark) and page.drawing.marks[-1].text == "拣货标签"
    selected_x = page.drawing.marks[-1].x
    QTest.keyClick(canvas, Qt.Key.Key_Right)
    assert page.drawing.marks[-1].x == selected_x + 1
    QTest.keyClick(canvas, Qt.Key.Key_Z, CTRL)
    assert page.drawing.marks[-1].x == selected_x
    anchor = page.drawing.marks[-1]
    start, end = canvas.screen_point(anchor.x + 7, anchor.y + 8), canvas.screen_point(anchor.x + 12, anchor.y + 8)
    QTest.mousePress(canvas, LEFT, pos=start)
    QTest.mouseMove(canvas, end)
    QTest.mouseRelease(canvas, LEFT, pos=end)
    assert 4 < page.drawing.marks[-1].x - selected_x < 6
    QTest.keyClick(canvas, Qt.Key.Key_Delete)
    assert not any(isinstance(m, TextMark) for m in page.drawing.marks)
    QTest.keyClick(canvas, Qt.Key.Key_Z, CTRL)
    QTest.keyClick(canvas, Qt.Key.Key_Z, CTRL)
    assert page.drawing.marks[-1] == anchor
    text_input("订单 B-03\n复核后装箱", 14, 49, 22)
    text_input("轻放", 50, 106, 22)
    text_input("仓储演示样例", 14, 74, 15)
    for brush in (
        ((14, 97), (36, 97.2), (59, 97), (64, 97.3)),
        ((64, 97), (64.3, 110), (64.1, 117)),
        ((64, 117), (63, 117.4), (42, 117), (14, 117.2)),
        ((14, 117), (13.8, 109), (14, 97)),
        ((32, 116), (32.4, 111), (32, 102)),
        ((26, 108), (29.4, 105), (32, 102), (35, 105.2), (38.5, 108.2)),
    ):
        stroke(brush, 1.1)

    snapshot = page.drawing
    draft = directory / "sample.shundan-label.json"
    from unittest.mock import patch

    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
        page.clear_button.click()
    assert page.drawing == snapshot
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        page.clear_button.click()
    assert not page.drawing.marks
    page.undo()
    assert page.drawing == snapshot
    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(draft), "")):
        page.save_button.click()
    assert draft.is_file() and not page.dirty
    page.undo()
    assert page.dirty
    page.redo()
    assert not page.dirty
    with patch.object(QFileDialog, "getOpenFileName", return_value=(str(draft), "")):
        page.open_button.click()
    assert page.drawing == snapshot and not page.dirty

    assert page.drawing.paper == Paper(76, 130)
    custom = render_raster(page.drawing, 300, 300)
    assert custom.image.size == (898, 1535)
    assert page.drawing == snapshot and not page.dirty
    page.canvas.fit()
    page.canvas.setFocus()
    board_px = _screen(win, directory / "thermal-board.png")

    QTest.keyClick(canvas, Qt.Key.Key_P, CTRL)
    wait_for(lambda: page.preview is not None and page.preview.raster is not None)
    dialog = page.preview
    raster = dialog.raster
    assert dialog.target.count() == 1 and dialog.target.currentData() == ""
    assert raster.image.mode == "1" and raster.image.size == (607, 1039)
    assert raster.image.getextrema() == (0, 255)
    image = raster.preview_image()
    assert sorted(image.colorTable()) == [0xff000000, 0xffffffff]
    preview_px = _screen(dialog, directory / "preflight.png")
    pdf = directory / "thermal-sample-76x130mm-203dpi.pdf"
    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(pdf), "")):
        dialog.action.click()
    assert pdf.is_file()
    reader = QPdfDocument()
    assert reader.load(str(pdf)) == QPdfDocument.Error.None_
    assert reader.pageCount() == 1
    size = reader.pagePointSize(0)
    assert abs(size.width() * 25.4 / 72 - 76) < .01 and abs(size.height() * 25.4 / 72 - 130) < .01
    reader.close()
    raster.image.save(directory / "thermal-sample-76x130mm-203dpi.png", dpi=(203, 203))
    margins = ImageChops.invert(raster.image).getbbox()
    assert margins[0] >= 10 * 203 / 25.4 and margins[1] >= 10 * 203 / 25.4
    assert raster.image.width - margins[2] >= 10 * 203 / 25.4
    assert raster.image.height - margins[3] >= 10 * 203 / 25.4
    dialog.close()
    assert page.preview is None
    assert len(win.history_db.list_print_batches()) == 0
    return {
        "sample_mm": [76, 130],
        "sample_dpi": [203, 203],
        "sample_pixels": list(raster.image.size),
        "distinct_pixel_values": list(raster.image.getextrema()),
        "ink_bounds_px": list(margins),
        "pdf_mediabox_pt": [size.width(), size.height()],
        "custom_mm": [76, 130],
        "custom_dpi": [300, 300],
        "custom_pixels": list(custom.image.size),
        "workbench_screenshot_px": workbench_px,
        "board_screenshot_px": board_px,
        "preflight_screenshot_px": preview_px,
        "scale_factor": win.devicePixelRatioF(),
        "keyboard_focus_workbench_and_board": True,
        "chinese_ime_edit_box": True,
        "stroke_erase_undo_redo": True,
        "drag_nudge_delete_and_undo": True,
        "clear_confirmation": True,
        "draft_open_roundtrip": True,
        "mode_1bit_preview_and_pdf": True,
        "submitted_waybill_batches": 0,
    }
