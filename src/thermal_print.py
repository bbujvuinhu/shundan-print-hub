"""Human-initiated label printing through a named Windows driver and a 1-bit DIB."""

from __future__ import annotations

import ctypes
import sys
import threading
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass

from PIL import Image, ImageChops

from .config import TCP_PORT_NAME_PREFIX
from .gdi_print import (
    BI_RGB, COLORONCOLOR, DEVMODEW_PARTIAL, DIB_RGB_COLORS, DM_COPIES,
    DM_IN_BUFFER, DM_ORIENTATION, DM_OUT_BUFFER, DM_PAPERLENGTH, DM_PAPERSIZE,
    DM_PAPERWIDTH, DMORIENT_PORTRAIT, DMPAPER_USER, DOCINFOW, HORZRES,
    LOGPIXELSX, LOGPIXELSY, PHYSICALHEIGHT, PHYSICALOFFSETX, PHYSICALOFFSETY,
    PHYSICALWIDTH, SRCCOPY, VERTRES, BITMAPINFOHEADER, RGBQUAD,
    _blit_via_dib_section, _format_win32_error, _get_gdi32,
)
from .printer_manager import VIRTUAL_PRINTER_NAME, inspect_physical_printer_status
from .thermal_document import Paper, Raster
from .xps_print import list_printers

DM_SCALE = 0x10
DM_FORMNAME = 0x10000
DM_PAPER_FIELDS = DM_PAPERSIZE | DM_PAPERLENGTH | DM_PAPERWIDTH | DM_FORMNAME
DC_PAPERS = 2
DC_PAPERSIZE = 3
IDOK = 1


class PrintRejected(RuntimeError):
    pass


@dataclass(frozen=True)
class DevicePage:
    name: str
    dpi_x: int
    dpi_y: int
    width: int
    height: int
    printable: tuple[int, int, int, int]
    port: str = ""
    driver: str = ""

    @property
    def paper(self) -> Paper:
        return Paper(self.width * 25.4 / self.dpi_x, self.height * 25.4 / self.dpi_y)

    @property
    def printable_mm(self) -> tuple[float, float, float, float]:
        x, y, right, bottom = self.printable
        return (x * 25.4 / self.dpi_x, y * 25.4 / self.dpi_y,
                (right - x) * 25.4 / self.dpi_x, (bottom - y) * 25.4 / self.dpi_y)


@dataclass(frozen=True)
class Submission:
    state: str
    detail: str
    job_id: int = 0


class SubmissionGate:
    """Only one of cancel-before-submit and starting a driver job can win."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = "ready"

    def cancel(self) -> bool:
        with self._lock:
            if self._state == "ready":
                self._state = "cancelled"
            return self._state == "cancelled"

    def claim(self) -> bool:
        with self._lock:
            if self._state != "ready":
                return False
            self._state = "claimed"
            return True

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._state == "cancelled"


def is_capture_queue(name: str) -> bool:
    return name.rsplit("\\", 1)[-1].strip().casefold() == VIRTUAL_PRINTER_NAME.casefold()


def _printer_api():
    ws = ctypes.WinDLL("winspool.drv", use_last_error=True)
    ws.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    ws.OpenPrinterW.restype = wintypes.BOOL
    ws.ClosePrinter.argtypes = [wintypes.HANDLE]
    ws.ClosePrinter.restype = wintypes.BOOL
    ws.DocumentPropertiesW.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.LPWSTR,
                                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
    ws.DocumentPropertiesW.restype = ctypes.c_long
    ws.DeviceCapabilitiesW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.WORD,
                                      ctypes.c_void_p, ctypes.c_void_p]
    ws.DeviceCapabilitiesW.restype = ctypes.c_int
    return ws


def _matching_forms(ws, name: str, port: str, mode, paper: Paper) -> list[int]:
    # DeviceCapabilities returns corresponding arrays, with sizes in tenths of a millimetre.
    count = ws.DeviceCapabilitiesW(name, port, DC_PAPERS, None, mode)
    size_count = ws.DeviceCapabilitiesW(name, port, DC_PAPERSIZE, None, mode)
    if count != size_count or not 0 < count <= 4096:
        return []
    # Win32 has no output buffer length parameter. The driver uses this job's DEVMODE.
    ids = (wintypes.WORD * 4096)()
    sizes = (wintypes.POINT * 4096)()
    used = ws.DeviceCapabilitiesW(name, port, DC_PAPERS, ids, mode)
    if used != count or ws.DeviceCapabilitiesW(name, port, DC_PAPERSIZE, sizes, mode) != count:
        return []
    return [ids[i] for i in range(count) if ids[i] <= 32767
            and abs(sizes[i].x / 10 - paper.width) <= .18 and abs(sizes[i].y / 10 - paper.height) <= .18]


def _set_job_mode(data, paper: Paper, form: int | None) -> None:
    mode = DEVMODEW_PARTIAL.from_buffer(data)
    mode.dmFields |= DM_ORIENTATION
    mode.dmOrientation = DMORIENT_PORTRAIT
    if mode.dmFields & DM_SCALE:
        mode.dmScale = 100
    if mode.dmFields & DM_COPIES:
        mode.dmCopies = 1
    if form is None:
        return
    mode.dmFields = (mode.dmFields & ~DM_PAPER_FIELDS) | DM_PAPERSIZE
    mode.dmPaperSize = form
    if form == DMPAPER_USER:
        mode.dmFields |= DM_PAPERWIDTH | DM_PAPERLENGTH
        mode.dmPaperWidth = round(paper.width * 10)
        mode.dmPaperLength = round(paper.height * 10)


def _read_device_page(api, dc, name: str, port: str, driver: str) -> DevicePage:
    caps = [api.GetDeviceCaps(dc, key) for key in (LOGPIXELSX, LOGPIXELSY, PHYSICALWIDTH, PHYSICALHEIGHT,
                                                 PHYSICALOFFSETX, PHYSICALOFFSETY, HORZRES, VERTRES)]
    dx, dy, width, height, left, top, pw, ph = caps
    if min(dx, dy, width, height, pw, ph) <= 0 or min(left, top) < 0:
        raise PrintRejected("驱动未返回有效的纸张尺寸或可打印区。")
    right, bottom = min(left + pw, width), min(top + ph, height)
    if right <= left or bottom <= top:
        raise PrintRejected("驱动报告的可打印区超出了整张物理纸。")
    return DevicePage(name, dx, dy, width, height, (left, top, right, bottom), port, driver)


@contextmanager
def _device_context(name: str, paper: Paper, port: str, driver: str):
    api, ws = _get_gdi32(), _printer_api()
    handle = wintypes.HANDLE()
    if not ws.OpenPrinterW(name, ctypes.byref(handle), None):
        raise PrintRejected(f"无法打开所选打印机（{_format_win32_error(ctypes.get_last_error())}）。")
    try:
        size = ws.DocumentPropertiesW(None, handle, name, None, None, 0)
        if size < ctypes.sizeof(DEVMODEW_PARTIAL) or size > 2**20:
            raise PrintRejected("驱动未返回有效的打印参数。")
        baseline = ctypes.create_string_buffer(size)
        if ws.DocumentPropertiesW(None, handle, name, baseline, None, DM_OUT_BUFFER) != IDOK:
            raise PrintRejected("读取驱动纸张设置失败。")
        if DEVMODEW_PARTIAL.from_buffer(baseline).dmSize < ctypes.sizeof(DEVMODEW_PARTIAL):
            raise PrintRejected("驱动打印参数不支持配置纸型。")

        forms = _matching_forms(ws, name, port, baseline, paper)
        candidates = dict.fromkeys([None, *forms, DMPAPER_USER])
        last_paper = None
        for form in candidates:
            # Apply per-job settings only. DocumentProperties has no UI flag and writes no defaults.
            requested = ctypes.create_string_buffer(baseline.raw, size)
            accepted = ctypes.create_string_buffer(size)
            _set_job_mode(requested, paper, form)
            result = ws.DocumentPropertiesW(None, handle, name, accepted, requested, DM_IN_BUFFER | DM_OUT_BUFFER)
            if result != IDOK:
                continue
            mode = DEVMODEW_PARTIAL.from_buffer(accepted)
            if (mode.dmFields & DM_SCALE and mode.dmScale != 100) or (mode.dmFields & DM_COPIES and mode.dmCopies != 1):
                continue
            dc = api.CreateDCW("WINSPOOL", name, None, accepted)
            if not dc:
                continue
            try:
                page = _read_device_page(api, dc, name, port, driver)
                last_paper = page.paper
                if (abs(last_paper.width - paper.width) <= max(.18, 25.4 / page.dpi_x)
                        and abs(last_paper.height - paper.height) <= max(.18, 25.4 / page.dpi_y)):
                    yield api, dc, page
                    return
            finally:
                api.DeleteDC(dc)
        reported = f"驱动实际返回 {last_paper.width:.2f} × {last_paper.height:.2f} mm。" if last_paper else ""
        raise PrintRejected(f"驱动未接受 {paper.size_label} 原尺寸纸型。{reported}请在驱动中添加对应纸型，再重新预检。")
    finally:
        ws.ClosePrinter(handle)


class _MonoBitmapInfo(ctypes.Structure):
    _fields_ = [("header", BITMAPINFOHEADER), ("colors", RGBQUAD * 2)]


def _mono_dib(image: Image.Image) -> tuple[_MonoBitmapInfo, bytes]:
    w, h = image.size
    packed_row = (w + 7) // 8
    padding = b"\0" * (-packed_row % 4)
    raw = image.tobytes()
    data = b"".join(raw[row * packed_row:(row + 1) * packed_row] + padding for row in reversed(range(h)))
    info = _MonoBitmapInfo()
    info.header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    info.header.biWidth = w
    info.header.biHeight = h
    info.header.biPlanes = 1
    info.header.biBitCount = 1
    info.header.biCompression = BI_RGB
    info.header.biSizeImage = len(data)
    info.header.biClrUsed = 2
    info.colors[1] = RGBQUAD(255, 255, 255, 0)
    return info, data


def _check_result(result: int, action: str) -> None:
    if result <= 0:
        raise PrintRejected(f"{action}失败（{_format_win32_error(ctypes.get_last_error())}）。")


class WindowsLabelPrinter:
    def __init__(self, *, enabled: bool = True, stock: Paper | None = None):
        self.stock = stock
        self.enabled = enabled

    def _check_platform(self) -> None:
        from . import runtime
        if not runtime.formal() or not self.enabled or sys.platform != "win32":
            raise PrintRejected("当前会话仅支持本地 PDF 预览与导出。")

    def discover(self) -> list[str]:
        self._check_platform()
        return sorted({p for p in list_printers() if p.strip() and not is_capture_queue(p)}, key=str.casefold)

    def _check_target(self, name: str):
        self._check_platform()
        if not name or is_capture_queue(name):
            raise PrintRejected("请选择实体打印机。应用的收单打印机不可用于画板。")
        status = inspect_physical_printer_status(name)
        if not status.ok:
            raise PrintRejected(status.detail or "所选打印机当前不可用。")
        for port in status.port_name.upper().split(","):
            key = port.strip().rstrip(":")
            if not key or key.startswith((TCP_PORT_NAME_PREFIX.upper(), "FILE", "PORTPROMPT", "XPSPORT", "FAX")) or key == "NUL":
                raise PrintRejected("请选择可直接出纸的设备。文件输出请使用「导出 PDF」。")
        return status

    def probe(self, name: str, paper: Paper) -> DevicePage:
        if self.stock and paper != self.stock:
            raise PrintRejected('画板纸张固定为 76 × 130 mm。')
        status = self._check_target(name)
        with _device_context(name, paper, status.port_name, status.driver_name) as (_, _, page):
            return page

    def submit(self, expected: DevicePage, paper: Paper, raster: Raster, copies: int,
               allow_crop: bool, gate: SubmissionGate, starting) -> Submission:
        job_id = 0
        try:
            if gate.cancelled:
                return Submission("cancelled", "已取消。未提交到打印机。")
            if self.stock and (paper != self.stock or abs(expected.paper.width-paper.width) > .18 or
                               abs(expected.paper.height-paper.height) > .18):
                raise PrintRejected('画板纸张固定为 76 × 130 mm，请重新预检。')
            if not 1 <= copies <= 20 or raster.image.mode != "1" or raster.image.size != (expected.width, expected.height):
                raise PrintRejected("份数或位图与预检不一致，请重新预检。")
            if raster.would_crop(expected.printable) and not allow_crop:
                raise PrintRejected("有内容超出打印范围，请修改图稿或确认允许裁切。")
            visible = raster.image.crop(expected.printable)
            if not ImageChops.invert(visible).getbbox():
                raise PrintRejected("可打印区内没有黑色内容，请调整图稿。")
            info, pixels = _mono_dib(visible)
            status = self._check_target(expected.name)
            with _device_context(expected.name, paper, status.port_name, status.driver_name) as (api, dc, fresh):
                if fresh != expected:
                    raise PrintRejected("设备纸型、可打印区或 DPI 已改变。请返回预检并核对新参数。")
                if not gate.claim():
                    return Submission("cancelled", "已取消。未提交到打印机。")
                starting()
                document = DOCINFOW(ctypes.sizeof(DOCINFOW), "顺单热敏画板", None, None, 0)
                started = api.StartDocW(dc, ctypes.byref(document))
                _check_result(started, "驱动接受打印作业")
                job_id = started
                try:
                    w, h = visible.size
                    for _ in range(copies):
                        _check_result(api.StartPage(dc), "开始打印页")
                        api.SetStretchBltMode(dc, COLORONCOLOR)
                        # The device origin is already at PHYSICALOFFSET. The cropped DIB starts there.
                        blit = api.StretchDIBits(dc, 0, 0, w, h, 0, 0, w, h, pixels,
                                                 ctypes.byref(info), DIB_RGB_COLORS, SRCCOPY)
                        if blit <= 0:
                            ok, errno, step = _blit_via_dib_section(api, dc, 0, 0, w, h, w, h, info, pixels)
                            if not ok:
                                raise PrintRejected(f"驱动无法绘制 1 位图稿（{step}，{_format_win32_error(errno)}）。")
                        _check_result(api.EndPage(dc), "完成打印页")
                    _check_result(api.EndDoc(dc), "驱动完成提交")
                except Exception:
                    api.AbortDoc(dc)
                    raise
            return Submission("submitted", f"驱动已接收 {copies} 份（作业 {job_id}）。请核对实际出纸。", job_id)
        except (PrintRejected, OSError) as error:
            if job_id:
                return Submission("uncertain", f"提交中断。{error} 请先核对打印队列与实际出纸，再决定是否重打。", job_id)
            if gate.cancelled:
                return Submission("cancelled", "已取消。未提交到打印机。")
            return Submission("rejected", str(error))
