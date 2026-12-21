from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import QApplication

from src import thermal_print
from src.async_jobs import AsyncJobManager
from src.thermal_document import Drawing, Paper, Stroke, TextMark, read_draft, render_raster, save_draft, save_pdf
from src.thermal_print import DevicePage, SubmissionGate, WindowsLabelPrinter
from src.ui.thermal_preview import ThermalPrintDialog
from src.ui.thermal_smoke import wait_for


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def art():
    return Drawing(Paper(60.2, 40.1), (
        Stroke(((0.8, 10), (51, 10)), 1.2),
        Stroke(((22, 7), (22, 13)), 4, erase=True),
        TextMark(7, 15, "拣货复核\n轻放", 18),
    ))


@pytest.mark.parametrize("x,y", [(203, 203), (300, 300), (300, 203)])
def test_mm_raster_draft_pdf(app, art, tmp_path: Path, x: int, y: int):
    save_draft(tmp_path / "draft.json", art)
    assert read_draft(tmp_path / "draft.json") == art
    assert art.marks[2].text == "拣货复核\n轻放"
    raster = render_raster(art, x, y)
    assert raster.image.size == (round(60.2 * x / 25.4), round(40.1 * y / 25.4))
    assert raster.image.mode == "1"
    assert raster.image.getextrema() == (0, 255)
    assert raster.image.getpixel((round(15 * x / 25.4), round(10 * y / 25.4))) == 0
    assert raster.image.getpixel((round(22 * x / 25.4), round(10 * y / 25.4))) == 255
    assert raster.ink_bounds[3] > round(23 * y / 25.4)
    bitmap = raster.preview_image()
    for px, py in ((1, 1), (round(15 * x / 25.4), round(10 * y / 25.4)), (round(22 * x / 25.4), round(10 * y / 25.4))):
        color = raster.image.getpixel((px, py))
        assert bitmap.pixelColor(px, py).getRgb() == (color, color, color, 255)
    pdf_file = tmp_path / "export.pdf"
    save_pdf(pdf_file, art.paper, raster)
    assert b"/BitsPerComponent 1" in pdf_file.read_bytes()
    pdf = QPdfDocument()
    assert pdf.load(str(pdf_file)) == QPdfDocument.Error.None_
    assert pdf.pageCount() == 1
    size = pdf.pagePointSize(0)
    assert size.width() * 25.4 / 72 == pytest.approx(60.2, abs=.001)
    assert size.height() * 25.4 / 72 == pytest.approx(40.1, abs=.001)
    pdf.close()


def test_draft_invalid_numbers_and_schema(tmp_path):
    file = tmp_path / "bad.json"
    file.write_text('{"format":"shundan-thermal-1","paper":{"width": NaN, "height":40},"marks":[]}', encoding="utf-8")
    with pytest.raises(ValueError):
        read_draft(file)
    file.write_text('{"format":"unknown","paper":{},"marks":[]}', encoding="utf-8")
    with pytest.raises(ValueError):
        read_draft(file)


class DriverSpy:
    def __init__(self):
        self.jobs = []
        self.transfers = []
        self.pages = 0
        self.ended = 0
        self.aborted = 0
        self.reject_start = False
        self.fail_page = False

    def StartDocW(self, dc, doc):
        self.jobs.append((dc, doc._obj.lpszDocName))
        return -1 if self.reject_start else 32

    def StartPage(self, _dc):
        self.pages += 1
        return 1

    def EndPage(self, _dc):
        return -1 if self.fail_page else 1

    def SetStretchBltMode(self, *_args):
        return 1

    def StretchDIBits(self, _dc, x, y, w, h, sx, sy, sw, sh, bits, info, *_args):
        self.transfers.append((x, y, w, h, sx, sy, sw, sh, bits, info._obj))
        return h

    def EndDoc(self, _dc):
        self.ended += 1
        return 1

    def AbortDoc(self, _dc):
        self.aborted += 1
        return 1


@pytest.fixture
def printer(monkeypatch, art):
    class Stack:
        spy = DriverSpy()
        connects = []
        reachable = True
        port = "DEMO_USB"
        page = DevicePage("标签机替身", 203, 300, round(60.2 * 203 / 25.4), round(40.1 * 300 / 25.4), (10, 13, 478, 465))
        changed = False
        invalid = False
        cancel_at_context = None

    stack = Stack()

    @contextmanager
    def connect(name, paper, port, driver):
        stack.connects.append((name, paper, port, driver))
        if stack.invalid:
            raise thermal_print.PrintRejected("驱动未接受纸型")
        if stack.cancel_at_context:
            stack.cancel_at_context()
        yield stack.spy, 92, replace(stack.page, name=name, port=port, driver=driver,
                                      printable=(12, 13, 478, 465) if stack.changed else stack.page.printable)

    def inspect(_name):
        return SimpleNamespace(ok=stack.reachable, port_name=stack.port, driver_name="测试驱动",
                               detail="设备离线" if not stack.reachable else "")

    monkeypatch.setattr(thermal_print, "_device_context", connect)
    monkeypatch.setattr(thermal_print, "inspect_physical_printer_status", inspect)
    monkeypatch.setattr(thermal_print, "list_printers",
                        lambda: ["标签机替身", "聚合单打印助手", r"\\host\聚合单打印助手"])
    backend = WindowsLabelPrinter()
    monkeypatch.setattr(backend, "_check_platform", lambda: None)
    return backend, stack


def _dialog(app, art, tmp_path, backend):
    jobs = AsyncJobManager()
    dialog = ThermalPrintDialog(art, jobs, backend, tmp_path)
    dialog.open()
    wait_for(lambda: dialog.raster is not None and dialog.target.count() == 2)
    assert dialog.target.currentData() == ""
    assert dialog.copies.value() == 1
    return dialog, jobs


def test_print_click_uses_explicit_target_copies_and_1bit_dib(app, art, tmp_path, printer):
    backend, stack = printer
    dialog, jobs = _dialog(app, art, tmp_path, backend)
    try:
        assert not stack.connects and not stack.spy.jobs
        dialog.target.setCurrentIndex(1)
        wait_for(lambda: dialog.raster is not None)
        assert dialog._has_crop() and not dialog.action.isEnabled()
        dialog.allow_crop.setChecked(True)
        dialog.copies.setValue(3)
        dialog.action.click()
        dialog.action.click()
        wait_for(lambda: dialog.outcome is not None)
        assert dialog.outcome.state == "submitted" and "实际出纸" in dialog.outcome.detail
        assert stack.connects == [("标签机替身", art.paper, "DEMO_USB", "测试驱动")] * 2
        assert stack.spy.jobs == [(92, "顺单热敏画板")]
        assert stack.spy.pages == 3 and stack.spy.ended == 1 and stack.spy.aborted == 0
        for x, y, w, h, sx, sy, sw, sh, bits, info in stack.spy.transfers:
            assert (x, y, w, h, sx, sy, sw, sh) == (0, 0, 468, 452, 0, 0, 468, 452)
            assert info.header.biBitCount == 1 and info.header.biHeight == h
            assert len(bits) == info.header.biSizeImage == h * 60
            assert [(c.rgbRed, c.rgbGreen, c.rgbBlue) for c in info.colors] == [(0, 0, 0), (255, 255, 255)]
    finally:
        dialog.close()
        jobs.shutdown()


@pytest.mark.parametrize("failure,expected,attempts", [
    ("offline", "rejected", 0),
    ("reconfigured", "rejected", 0),
    ("paper", "rejected", 0),
    ("cancelled_before_start", "cancelled", 0),
    ("start_doc", "rejected", 1),
    ("after_start", "uncertain", 1),
])
def test_driver_failure_and_prepare_cancel_never_retry(app, art, printer, failure, expected, attempts):
    backend, stack = printer
    device = backend.probe("标签机替身", art.paper)
    raster = render_raster(art, device.dpi_x, device.dpi_y, size=(device.width, device.height))
    gate = SubmissionGate()
    if failure == "offline":
        stack.reachable = False
    elif failure == "reconfigured":
        stack.changed = True
    elif failure == "paper":
        stack.invalid = True
    elif failure == "cancelled_before_start":
        stack.cancel_at_context = gate.cancel
    elif failure == "start_doc":
        stack.spy.reject_start = True
    elif failure == "after_start":
        stack.spy.fail_page = True
    req = backend.submit(device, art.paper, raster, 1, True, gate, lambda: None)
    assert req.state == expected
    assert len(stack.spy.jobs) == attempts
    assert stack.spy.ended == 0
    assert stack.spy.aborted == (1 if failure == "after_start" else 0)


def test_dialog_cancel_and_capture_alias_are_blocked(app, art, tmp_path, printer):
    backend, stack = printer
    dialog, jobs = _dialog(app, art, tmp_path, backend)
    try:
        dialog.target.setCurrentIndex(1)
        wait_for(lambda: dialog.raster is not None)
        dialog.close_button.click()
        assert not stack.spy.jobs
        assert not dialog.isVisible()
        stack.port = "ShunDan_TCP_19000"
        with pytest.raises(thermal_print.PrintRejected):
            backend.probe("重命名的收单队列", art.paper)
        assert len(stack.connects) == 1
    finally:
        jobs.shutdown()


@pytest.mark.parametrize("cancel", [True, False])
def test_click_submit_reports_cancel_or_offline_without_starting_driver(app, art, tmp_path, printer, cancel):
    backend, stack = printer
    dialog, jobs = _dialog(app, art, tmp_path, backend)
    entering, release = Event(), Event()

    def hold_context():
        entering.set()
        if not release.wait(4):
            raise RuntimeError("测试未释放替身")

    try:
        dialog.target.setCurrentIndex(1)
        wait_for(lambda: dialog.raster is not None)
        dialog.allow_crop.setChecked(True)
        if cancel:
            stack.cancel_at_context = hold_context
        else:
            stack.reachable = False
        dialog.action.click()
        if cancel:
            wait_for(entering.is_set)
            dialog.close_button.click()
            release.set()
        wait_for(lambda: dialog.outcome is not None)
        assert dialog.outcome.state == ("cancelled" if cancel else "rejected")
        assert ("未提交" if cancel else "离线") in dialog.status.text()
        assert not stack.spy.jobs and not stack.spy.transfers
    finally:
        release.set()
        dialog.close()
        jobs.shutdown()


def test_driver_devmode_paper_fields_are_per_job():
    buf = ctypes.create_string_buffer(ctypes.sizeof(thermal_print.DEVMODEW_PARTIAL))
    mode = thermal_print.DEVMODEW_PARTIAL.from_buffer(buf)
    mode.dmFields = thermal_print.DM_FORMNAME | thermal_print.DM_COPIES | thermal_print.DM_SCALE
    mode.dmScale, mode.dmCopies = 87, 3
    thermal_print._set_job_mode(buf, Paper(100.2, 150.3), thermal_print.DMPAPER_USER)
    assert (mode.dmPaperWidth, mode.dmPaperLength, mode.dmScale, mode.dmCopies) == (1002, 1503, 100, 1)
    assert not mode.dmFields & thermal_print.DM_FORMNAME
