"""RAW 字节流直打通道（winspool.drv StartDocPrinterW + WritePrinter）。"""

from __future__ import annotations

from . import runtime

import ctypes
import time
from ctypes import wintypes
from datetime import datetime

DWORD = wintypes.DWORD
LPWSTR = wintypes.LPWSTR


class DOC_INFO_1W(ctypes.Structure):
    _fields_ = [
        ("pDocName", LPWSTR),
        ("pOutputFile", LPWSTR),
        ("pDatatype", LPWSTR),
    ]


_winspool = None


def _get_winspool():
    global _winspool
    if _winspool is None:
        ws = ctypes.WinDLL("winspool.drv", use_last_error=True)
        ws.OpenPrinterW.argtypes = [LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
        ws.OpenPrinterW.restype = wintypes.BOOL
        ws.ClosePrinter.argtypes = [wintypes.HANDLE]
        ws.ClosePrinter.restype = wintypes.BOOL
        ws.StartDocPrinterW.argtypes = [wintypes.HANDLE, DWORD, ctypes.c_void_p]
        ws.StartDocPrinterW.restype = DWORD
        ws.EndDocPrinter.argtypes = [wintypes.HANDLE]
        ws.EndDocPrinter.restype = wintypes.BOOL
        ws.StartPagePrinter.argtypes = [wintypes.HANDLE]
        ws.StartPagePrinter.restype = wintypes.BOOL
        ws.EndPagePrinter.argtypes = [wintypes.HANDLE]
        ws.EndPagePrinter.restype = wintypes.BOOL
        ws.WritePrinter.argtypes = [wintypes.HANDLE, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD)]
        ws.WritePrinter.restype = wintypes.BOOL
        _winspool = ws
    return _winspool


def print_raw_bytes(
    data: bytes,
    printer_name: str,
    job_name: str = "聚合单打印助手_RAW",
    copies: int = 1,
) -> dict:
    """将原始打印机指令字节（TSPL/ZPL/EPL/CPCL/ESC-POS 等）通过 RAW 通道原样发送到打印机。"""
    runtime.require_formal()
    start = time.monotonic()
    if not data:
        return {"ok": False, "status": "失败", "job_id": None, "error": "RAW 数据为空"}
    if not printer_name:
        return {"ok": False, "status": "失败", "job_id": None, "error": "未指定目标打印机"}

    ws = _get_winspool()
    handle = wintypes.HANDLE()
    if not ws.OpenPrinterW(printer_name, ctypes.byref(handle), None):
        err = ctypes.get_last_error()
        return {"ok": False, "status": "失败", "job_id": None, "error": f"OpenPrinterW 失败 Win32={err}"}

    doc_started = False
    try:
        doc_info = DOC_INFO_1W(job_name, None, "RAW")
        job_id = int(ws.StartDocPrinterW(handle, 1, ctypes.byref(doc_info)))
        if job_id == 0:
            err = ctypes.get_last_error()
            return {"ok": False, "status": "失败", "job_id": None, "error": f"StartDocPrinterW 失败 Win32={err}"}
        doc_started = True

        n_copies = max(1, int(copies or 1))
        total_written = 0
        for _ in range(n_copies):
            if not ws.StartPagePrinter(handle):
                err = ctypes.get_last_error()
                return {"ok": False, "status": "失败", "job_id": job_id, "error": f"StartPagePrinter 失败 Win32={err}"}
            try:
                offset = 0
                chunk_size = 65536
                while offset < len(data):
                    chunk = data[offset : offset + chunk_size]
                    written = DWORD(0)
                    buf = ctypes.create_string_buffer(chunk, len(chunk))
                    if not ws.WritePrinter(handle, buf, len(chunk), ctypes.byref(written)):
                        err = ctypes.get_last_error()
                        return {
                            "ok": False,
                            "status": "失败",
                            "job_id": job_id,
                            "error": f"WritePrinter 失败 Win32={err}",
                        }
                    if written.value <= 0:
                        return {
                            "ok": False,
                            "status": "失败",
                            "job_id": job_id,
                            "error": "WritePrinter 写入 0 字节",
                        }
                    offset += written.value
                    total_written += written.value
            finally:
                ws.EndPagePrinter(handle)

        ws.EndDocPrinter(handle)
        doc_started = False
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)
        return {
            "ok": True,
            "status": "已打印",
            "job_id": job_id,
            "bytes_written": total_written,
            "channel": "RAW",
            "error": "",
            "elapsed_ms": elapsed_ms,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except OSError as exc:
        return {"ok": False, "unknown": True, "status": "失败", "job_id": None, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if doc_started:
            ws.EndDocPrinter(handle)
        ws.ClosePrinter(handle)
