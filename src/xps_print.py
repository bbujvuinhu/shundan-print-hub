"""Windows XPS 打印接口（xpsprint.dll StartXpsPrintJob）与本机打印机枚举。"""

from __future__ import annotations

from . import runtime

import ctypes
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

HRESULT = ctypes.c_long
ULONG = wintypes.ULONG
DWORD = wintypes.DWORD
LPWSTR = wintypes.LPWSTR

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
XPS_JOB_IN_PROGRESS = 0
XPS_JOB_COMPLETED = 1
XPS_JOB_CANCELLED = 2
XPS_JOB_FAILED = 3
CHUNK_SIZE = 64 * 1024

PRINTER_ENUM_LOCAL = 0x00000002
PRINTER_ENUM_CONNECTIONS = 0x00000004

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.FormatMessageW.restype = wintypes.DWORD
_kernel32.FormatMessageW.argtypes = [
    wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
    wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
]

_xpsprint = None
_winspool = None


class XPS_JOB_STATUS(ctypes.Structure):
    _fields_ = [
        ("jobId", wintypes.UINT),
        ("currentDocument", ctypes.c_int),
        ("currentPage", ctypes.c_int),
        ("currentPageTotal", ctypes.c_int),
        ("completion", ctypes.c_int),
        ("jobStatus", HRESULT),
    ]


class PRINTER_INFO_4W(ctypes.Structure):
    _fields_ = [
        ("pPrinterName", LPWSTR),
        ("pServerName", LPWSTR),
        ("Attributes", DWORD),
    ]


def _get_winspool():
    global _winspool
    if _winspool is None:
        _winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    return _winspool


def _get_xpsprint():
    global _xpsprint
    if _xpsprint is None:
        lib = ctypes.WinDLL(r"C:\Windows\System32\xpsprint.dll", use_last_error=True)
        fn = lib.StartXpsPrintJob
        fn.restype = HRESULT
        fn.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.USHORT,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        _xpsprint = lib
    return _xpsprint


def _vtable_method(ptr, index, restype, *argtypes):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _release(ptr) -> None:
    if ptr:
        _vtable_method(ptr, 2, ULONG)(ptr)


def _hresult_text(hr: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(512)
        _kernel32.FormatMessageW(
            0x1000, None, ctypes.c_uint32(hr & 0xFFFFFFFF), 0, buf, len(buf), None
        )
        text = buf.value.strip()
    except Exception:
        text = ""
    return f"0x{hr & 0xFFFFFFFF:08X} {text}".strip()


def list_printers(exclude_names: set[str] | None = None) -> list[str]:
    """快速枚举本机及已连接的 Windows 打印机名称。"""
    runtime.require_formal()
    ws = _get_winspool()
    flags = PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
    needed = DWORD(0)
    returned = DWORD(0)
    ws.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(returned))
    if needed.value == 0:
        return []
    buf = ctypes.create_string_buffer(needed.value)
    ok = ws.EnumPrintersW(
        flags, None, 4, buf, needed.value, ctypes.byref(needed), ctypes.byref(returned)
    )
    if not ok:
        return []
    arr = ctypes.cast(buf, ctypes.POINTER(PRINTER_INFO_4W * returned.value)).contents
    excl = {n.lower() for n in (exclude_names or set())}
    names: list[str] = []
    for item in arr:
        if item.pPrinterName and item.pPrinterName.lower() not in excl:
            names.append(item.pPrinterName)
    return names


def print_xps_file(
    xps_path: str | Path,
    printer_name: str,
    job_name: str = "聚合单打印助手",
    timeout_ms: int = 60000,
) -> dict:
    from .vault import read
    return print_xps_bytes(read(xps_path), printer_name, job_name, timeout_ms)


def print_xps_bytes(
    data: bytes,
    printer_name: str,
    job_name: str = "聚合单打印助手",
    timeout_ms: int = 60000,
) -> dict:
    """通过 Windows StartXpsPrintJob 将 XPS 字节流作为一个作业提交到目标打印机。"""
    runtime.require_formal()
    start = time.monotonic()
    event = _kernel32.CreateEventW(None, True, False, None)
    if not event:
        return {
            "ok": False,
            "status": "失败",
            "job_id": None,
            "error": f"CreateEventW 失败 Win32={ctypes.get_last_error()}",
        }

    job = ctypes.c_void_p()
    stream = ctypes.c_void_p()
    try:
        hr = _get_xpsprint().StartXpsPrintJob(
            printer_name,
            job_name,
            None,
            None,
            event,
            None,
            0,
            ctypes.byref(job),
            ctypes.byref(stream),
            None,
        )
        if hr != 0:
            return {
                "ok": False,
                "status": "失败",
                "job_id": None,
                "unknown": bool(job or stream),
                "error": f"StartXpsPrintJob 失败: {_hresult_text(hr)}",
            }
        if not stream:
            return {
                "ok": False,
                "status": "失败",
                "job_id": None,
                "unknown": True,
                "error": "StartXpsPrintJob 未返回写入流",
            }

        write_fn = _vtable_method(stream, 4, HRESULT, ctypes.c_void_p, ULONG, ctypes.POINTER(ULONG))
        close_fn = _vtable_method(stream, 5, HRESULT)
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + CHUNK_SIZE]
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            written = ULONG(0)
            hr = write_fn(stream, buf, len(chunk), ctypes.byref(written))
            if hr != 0 or not (0 < written.value <= len(chunk)):
                return {
                    "ok": False, "unknown": bool(stream),
                    "status": "失败",
                    "job_id": None,
                    "error": f"XPS 流写入失败: {_hresult_text(hr)}",
                }
            offset += written.value

        hr = close_fn(stream)
        if hr != 0:
            return {
                "ok": False, "unknown": bool(stream),
                "status": "失败",
                "job_id": None,
                "error": f"XPS 流关闭失败: {_hresult_text(hr)}",
            }

        wait = _kernel32.WaitForSingleObject(event, timeout_ms)
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)
        if wait == WAIT_TIMEOUT:
            return {
                "ok": False, "unknown": bool(stream),
                "status": "失败",
                "job_id": None,
                "error": f"等待打印完成超时 ({timeout_ms}ms)",
                "elapsed_ms": elapsed_ms,
            }
        if wait != WAIT_OBJECT_0 or not job:
            return {
                "ok": False, "unknown": bool(stream),
                "status": "失败",
                "job_id": None,
                "error": f"等待打印事件异常 wait={wait}",
                "elapsed_ms": elapsed_ms,
            }

        st = XPS_JOB_STATUS()
        get_status = _vtable_method(job, 4, HRESULT, ctypes.POINTER(XPS_JOB_STATUS))
        st_hr = get_status(job, ctypes.byref(st))
        if st_hr != 0:
            return {
                "ok": False, "unknown": bool(stream),
                "status": "失败",
                "job_id": None,
                "error": f"读取作业状态失败: {_hresult_text(st_hr)}",
                "elapsed_ms": elapsed_ms,
            }

        if st.completion == XPS_JOB_COMPLETED:
            return {
                "ok": True,
                "status": "已打印",
                "job_id": int(st.jobId),
                "error": "",
                "elapsed_ms": elapsed_ms,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        return {
            "ok": False, "unknown": bool(stream),
            "status": "失败",
            "job_id": int(st.jobId),
            "error": f"打印作业未完成 completion={st.completion} {_hresult_text(st.jobStatus)}",
            "elapsed_ms": elapsed_ms,
        }
    except OSError as exc:
        return {
            "ok": False, "unknown": bool(stream),
            "status": "失败",
            "job_id": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        _release(stream.value if stream else None)
        _release(job.value if job else None)
        _kernel32.CloseHandle(event)
