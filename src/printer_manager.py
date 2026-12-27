"""仅在明确点击安装时调用系统驱动配置。正式收单走独占的本机回环及加密分块归档。"""

from __future__ import annotations

from . import runtime

import ctypes
import hashlib
import io
import logging
import os
import socket
import subprocess
import threading
import time
import winreg
import zipfile
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable

from .config import (
    DEFAULT_TCP_HOST,
    DEFAULT_TCP_PORT,
    TCP_PORT_NAME_PREFIX,
    make_tcp_port_name,
    normalize_tcp_host,
    normalize_tcp_port,
)
from .mdparse import read_file_shared

VIRTUAL_PRINTER_NAME = "聚合单打印助手"
VIRTUAL_DRIVER_NAME = "Microsoft enhanced Point and Print compatibility driver"
VIRTUAL_TCP_HOST = DEFAULT_TCP_HOST
VIRTUAL_TCP_PORT = DEFAULT_TCP_PORT
VIRTUAL_PORT_NAME = make_tcp_port_name(DEFAULT_TCP_PORT)
LEGACY_NUL_PORT_NAME = "NUL"

DWORD = wintypes.DWORD
LPWSTR = wintypes.LPWSTR

JOB_STATUS_PAUSED = 0x00000001
JOB_STATUS_ERROR = 0x00000002
JOB_STATUS_DELETING = 0x00000004
JOB_STATUS_SPOOLING = 0x00000008
JOB_STATUS_PRINTING = 0x00000010
JOB_STATUS_OFFLINE = 0x00000020
JOB_STATUS_PRINTED = 0x00000080
JOB_STATUS_DELETED = 0x00000100
JOB_STATUS_BLOCKED_DEVQ = 0x00000200
JOB_STATUS_COMPLETE = 0x00001000
JOB_STATUS_RETAINED = 0x00002000

STALLED_JOB_STATUS_MASK = (
    JOB_STATUS_ERROR
    | JOB_STATUS_OFFLINE
    | JOB_STATUS_PAUSED
    | JOB_STATUS_BLOCKED_DEVQ
)

JOB_CONTROL_RESTART = 4
JOB_CONTROL_DELETE = 5
PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS = 0x00000100
PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x00000400
PRINTER_ATTRIBUTE_ENABLE_BIDI = 0x00000800

PRINTER_STATUS_PAUSED = 0x00000001
PRINTER_STATUS_ERROR = 0x00000002
PRINTER_STATUS_PENDING_DELETION = 0x00000004
PRINTER_STATUS_PAPER_JAM = 0x00000008
PRINTER_STATUS_PAPER_OUT = 0x00000010
PRINTER_STATUS_MANUAL_FEED = 0x00000020
PRINTER_STATUS_PAPER_PROBLEM = 0x00000040
PRINTER_STATUS_OFFLINE = 0x00000080
PRINTER_STATUS_OUTPUT_BIN_FULL = 0x00000800
PRINTER_STATUS_NOT_AVAILABLE = 0x00001000
PRINTER_STATUS_NO_TONER = 0x00040000
PRINTER_STATUS_USER_INTERVENTION = 0x00100000
PRINTER_STATUS_OUT_OF_MEMORY = 0x00200000
PRINTER_STATUS_DOOR_OPEN = 0x00400000
PRINTER_STATUS_SERVER_OFFLINE = 0x02000000

PHYSICAL_PRINTER_FAULT_BITS: tuple[tuple[int, str, str], ...] = (
    (PRINTER_STATUS_OFFLINE, "OFFLINE", "已脱机/离线"),
    (PRINTER_STATUS_PAPER_OUT, "PAPER_OUT", "缺纸"),
    (PRINTER_STATUS_DOOR_OPEN, "DOOR_OPEN", "舱盖/机门打开"),
    (PRINTER_STATUS_PAPER_JAM, "PAPER_JAM", "卡纸"),
    (PRINTER_STATUS_PAPER_PROBLEM, "PAPER_PROBLEM", "纸张异常"),
    (PRINTER_STATUS_PAUSED, "PAUSED", "已暂停打印"),
    (PRINTER_STATUS_ERROR, "ERROR", "打印机硬件错误"),
    (PRINTER_STATUS_USER_INTERVENTION, "USER_INTERVENTION", "需要人工干预"),
    (PRINTER_STATUS_MANUAL_FEED, "MANUAL_FEED", "等待手动送纸"),
    (PRINTER_STATUS_OUTPUT_BIN_FULL, "OUTPUT_BIN_FULL", "出纸口已满"),
    (PRINTER_STATUS_NOT_AVAILABLE, "NOT_AVAILABLE", "设备不可用"),
    (PRINTER_STATUS_SERVER_OFFLINE, "SERVER_OFFLINE", "打印服务离线"),
    (PRINTER_STATUS_PENDING_DELETION, "PENDING_DELETION", "打印机待删除"),
    (PRINTER_STATUS_NO_TONER, "NO_TONER", "耗材不足"),
    (PRINTER_STATUS_OUT_OF_MEMORY, "OUT_OF_MEMORY", "打印机内存不足"),
)

PRINTER_ACCESS_ADMINISTER = 0x00000004
PRINTER_ACCESS_USE = 0x00000008
PRINTER_ALL_ACCESS = 0x000F000C

PRINTER_CHANGE_SET_PRINTER = 0x00000002
PRINTER_CHANGE_ADD_JOB = 0x00000100
PRINTER_CHANGE_SET_JOB = 0x00000200
PRINTER_CHANGE_DELETE_JOB = 0x00000400
PRINTER_CHANGE_WRITE_JOB = 0x00000800
PRINTER_CHANGE_JOB = 0x0000FF00

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_INSUFFICIENT_BUFFER = 122
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class SYSTEMTIME(ctypes.Structure):
    _fields_ = [
        ("wYear", wintypes.WORD),
        ("wMonth", wintypes.WORD),
        ("wDayOfWeek", wintypes.WORD),
        ("wDay", wintypes.WORD),
        ("wHour", wintypes.WORD),
        ("wMinute", wintypes.WORD),
        ("wSecond", wintypes.WORD),
        ("wMilliseconds", wintypes.WORD),
    ]


class JOB_INFO_1W(ctypes.Structure):
    _fields_ = [
        ("JobId", DWORD),
        ("pPrinterName", LPWSTR),
        ("pMachineName", LPWSTR),
        ("pUserName", LPWSTR),
        ("pDocument", LPWSTR),
        ("pDatatype", LPWSTR),
        ("pStatus", LPWSTR),
        ("Status", DWORD),
        ("Priority", DWORD),
        ("Position", DWORD),
        ("TotalPages", DWORD),
        ("PagesPrinted", DWORD),
        ("Submitted", SYSTEMTIME),
    ]


class PRINTER_DEFAULTSW(ctypes.Structure):
    _fields_ = [
        ("pDatatype", LPWSTR),
        ("pDevMode", ctypes.c_void_p),
        ("DesiredAccess", DWORD),
    ]


class PRINTER_INFO_5W(ctypes.Structure):
    _fields_ = [
        ("pPrinterName", LPWSTR),
        ("pPortName", LPWSTR),
        ("Attributes", DWORD),
        ("DeviceNotSelectedTimeout", DWORD),
        ("TransmissionRetryTimeout", DWORD),
    ]


class PRINTER_INFO_2W(ctypes.Structure):
    _fields_ = [
        ("pServerName", LPWSTR),
        ("pPrinterName", LPWSTR),
        ("pShareName", LPWSTR),
        ("pPortName", LPWSTR),
        ("pDriverName", LPWSTR),
        ("pComment", LPWSTR),
        ("pLocation", LPWSTR),
        ("pDevMode", ctypes.c_void_p),
        ("pSepFile", LPWSTR),
        ("pPrintProcessor", LPWSTR),
        ("pDatatype", LPWSTR),
        ("pParameters", LPWSTR),
        ("pSecurityDescriptor", ctypes.c_void_p),
        ("Attributes", DWORD),
        ("Priority", DWORD),
        ("DefaultPriority", DWORD),
        ("StartTime", DWORD),
        ("UntilTime", DWORD),
        ("Status", DWORD),
        ("cJobs", DWORD),
        ("AveragePPM", DWORD),
    ]


_winspool = None
_kernel32 = None


def _api():
    """加载并配置 winspool.drv 全部完整 ctypes 函数签名（64 位安全）。"""
    global _winspool
    if _winspool is None:
        lib = ctypes.WinDLL("winspool.drv", use_last_error=True)

        lib.OpenPrinterW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.POINTER(wintypes.HANDLE),
            ctypes.c_void_p,
        ]
        lib.OpenPrinterW.restype = wintypes.BOOL

        lib.ClosePrinter.argtypes = [wintypes.HANDLE]
        lib.ClosePrinter.restype = wintypes.BOOL

        lib.EnumJobsW.argtypes = [
            wintypes.HANDLE,
            DWORD,
            DWORD,
            DWORD,
            ctypes.c_void_p,
            DWORD,
            ctypes.POINTER(DWORD),
            ctypes.POINTER(DWORD),
        ]
        lib.EnumJobsW.restype = wintypes.BOOL

        lib.SetJobW.argtypes = [
            wintypes.HANDLE,
            DWORD,
            DWORD,
            ctypes.c_void_p,
            DWORD,
        ]
        lib.SetJobW.restype = wintypes.BOOL

        lib.GetPrinterW.argtypes = [
            wintypes.HANDLE,
            DWORD,
            ctypes.c_void_p,
            DWORD,
            ctypes.POINTER(DWORD),
        ]
        lib.GetPrinterW.restype = wintypes.BOOL

        lib.SetPrinterW.argtypes = [
            wintypes.HANDLE,
            DWORD,
            ctypes.c_void_p,
            DWORD,
        ]
        lib.SetPrinterW.restype = wintypes.BOOL

        lib.FindFirstPrinterChangeNotification.argtypes = [
            wintypes.HANDLE,
            DWORD,
            DWORD,
            ctypes.c_void_p,
        ]
        lib.FindFirstPrinterChangeNotification.restype = wintypes.HANDLE

        lib.FindNextPrinterChangeNotification.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(DWORD),
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        lib.FindNextPrinterChangeNotification.restype = wintypes.BOOL

        lib.FindClosePrinterChangeNotification.argtypes = [wintypes.HANDLE]
        lib.FindClosePrinterChangeNotification.restype = wintypes.BOOL

        _winspool = lib
    return _winspool


def _kernel32_api():
    global _kernel32
    if _kernel32 is None:
        lib = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, DWORD]
        lib.WaitForSingleObject.restype = DWORD
        _kernel32 = lib
    return _kernel32


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _open_printer(name: str, administer: bool = False):
    h = wintypes.HANDLE()
    defaults = None
    if administer:
        d = PRINTER_DEFAULTSW(None, None, PRINTER_ACCESS_ADMINISTER | PRINTER_ACCESS_USE)
        defaults = ctypes.byref(d)
        if _api().OpenPrinterW(name, ctypes.byref(h), defaults):
            return h
        # 兼容部分环境需 PRINTER_ALL_ACCESS
        d2 = PRINTER_DEFAULTSW(None, None, PRINTER_ALL_ACCESS)
        if _api().OpenPrinterW(name, ctypes.byref(h), ctypes.byref(d2)):
            return h
        raise ctypes.WinError(ctypes.get_last_error())
    ok = _api().OpenPrinterW(name, ctypes.byref(h), defaults)
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return h


def get_printer_attributes(printer_name: str = VIRTUAL_PRINTER_NAME) -> int | None:
    """读取 Print Spooler 内存中该打印机的实时 Attributes（PRINTER_INFO_5W）。"""
    try:
        h = _open_printer(printer_name, administer=False)
    except OSError:
        return None
    try:
        needed = DWORD(0)
        _api().GetPrinterW(h, 5, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not _api().GetPrinterW(h, 5, buf, needed.value, ctypes.byref(needed)):
            return None
        info = PRINTER_INFO_5W.from_buffer(buf)
        return int(info.Attributes)
    finally:
        _api().ClosePrinter(h)


@dataclass
class PhysicalPrinterStatus:
    """目标物理热敏打印机实时状态体检结果（基于 Win32 GetPrinterW Level 2）。"""

    printer_name: str
    reachable: bool
    ok: bool
    status_bits: int = 0
    attributes: int = 0
    queued_jobs: int = 0
    driver_name: str = ""
    port_name: str = ""
    fault_codes: tuple[str, ...] = ()
    fault_labels: tuple[str, ...] = ()
    detail: str = ""

    @property
    def has_fault(self) -> bool:
        return (not self.reachable) or bool(self.fault_codes)


def decode_printer_status_flags(status_bits: int, attributes: int = 0) -> list[tuple[str, str]]:
    """将 Win32 PRINTER_INFO_2W.Status 与 Attributes 解码为 (fault_code, 中文说明) 列表。"""
    faults: list[tuple[str, str]] = []
    seen_codes: set[str] = set()
    st = int(status_bits or 0)
    attrs = int(attributes or 0)

    if attrs & PRINTER_ATTRIBUTE_WORK_OFFLINE:
        faults.append(("WORK_OFFLINE", "脱机使用中（已勾选脱机打印）"))
        seen_codes.add("WORK_OFFLINE")

    for bit, code, label in PHYSICAL_PRINTER_FAULT_BITS:
        if st & bit:
            if code == "OFFLINE" and "WORK_OFFLINE" in seen_codes:
                continue
            faults.append((code, label))
            seen_codes.add(code)
    return faults


def inspect_physical_printer_status(printer_name: str) -> PhysicalPrinterStatus:
    """只读调用 Win32 GetPrinterW(Level 2) 预检目标热敏机实时物理状态（缺纸/开盖/卡纸/离线/暂停等）。"""
    pname = (printer_name or "").strip()
    if not pname:
        return PhysicalPrinterStatus(
            printer_name="",
            reachable=False,
            ok=False,
            fault_codes=("UNSELECTED",),
            fault_labels=("未选择目标打印机",),
            detail="未选择目标打印机",
        )
    try:
        h = _open_printer(pname, administer=False)
    except OSError as exc:
        return PhysicalPrinterStatus(
            printer_name=pname,
            reachable=False,
            ok=False,
            fault_codes=("OPEN_FAILED",),
            fault_labels=("无法连接打印机队列",),
            detail=f"无法打开打印机「{pname}」：{exc}",
        )
    try:
        needed = DWORD(0)
        _api().GetPrinterW(h, 2, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            err = ctypes.get_last_error()
            return PhysicalPrinterStatus(
                printer_name=pname,
                reachable=False,
                ok=False,
                fault_codes=("QUERY_FAILED",),
                fault_labels=("读取打印机状态失败",),
                detail=f"GetPrinterW(2) 读取长度失败 (Win32={err})",
            )
        buf = ctypes.create_string_buffer(needed.value)
        if not _api().GetPrinterW(h, 2, buf, needed.value, ctypes.byref(needed)):
            err = ctypes.get_last_error()
            return PhysicalPrinterStatus(
                printer_name=pname,
                reachable=False,
                ok=False,
                fault_codes=("QUERY_FAILED",),
                fault_labels=("读取打印机状态失败",),
                detail=f"GetPrinterW(2) 读取失败 (Win32={err})",
            )
        info = PRINTER_INFO_2W.from_buffer(buf)
        status_bits = int(info.Status)
        attrs = int(info.Attributes)
        c_jobs = int(info.cJobs)
        driver = str(info.pDriverName or "")
        port = str(info.pPortName or "")

        faults = decode_printer_status_flags(status_bits, attrs)
        codes = tuple(c for c, _ in faults)
        labels = tuple(lbl for _, lbl in faults)
        if faults:
            detail = f"检测到异常状态：{'、'.join(labels)}（队列积压 {c_jobs} 个作业）"
            return PhysicalPrinterStatus(
                printer_name=pname,
                reachable=True,
                ok=False,
                status_bits=status_bits,
                attributes=attrs,
                queued_jobs=c_jobs,
                driver_name=driver,
                port_name=port,
                fault_codes=codes,
                fault_labels=labels,
                detail=detail,
            )
        return PhysicalPrinterStatus(
            printer_name=pname,
            reachable=True,
            ok=True,
            status_bits=status_bits,
            attributes=attrs,
            queued_jobs=c_jobs,
            driver_name=driver,
            port_name=port,
            fault_codes=(),
            fault_labels=(),
            detail=f"就绪（端口 {port or '未知'} · 驱动 {driver or '未知'} · 队列 {c_jobs} 个作业）",
        )
    finally:
        _api().ClosePrinter(h)


def ensure_keep_printed_jobs(printer_name: str = VIRTUAL_PRINTER_NAME) -> tuple[bool, bool, str]:
    """实时检查并自愈旧版 NUL 虚拟打印机的 KeepPrintedJobs 属性位（TCP 模式不再依赖此属性）。"""
    try:
        h = _open_printer(printer_name, administer=True)
    except OSError as exc:
        attrs = get_printer_attributes(printer_name)
        if attrs is not None and (attrs & PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS):
            return True, False, "already_enabled_readonly"
        return False, False, f"open_admin_failed: {exc}"

    try:
        needed = DWORD(0)
        _api().GetPrinterW(h, 5, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return False, False, f"get_printer_size_failed: winerr={ctypes.get_last_error()}"
        buf = ctypes.create_string_buffer(needed.value)
        if not _api().GetPrinterW(h, 5, buf, needed.value, ctypes.byref(needed)):
            return False, False, f"get_printer_failed: winerr={ctypes.get_last_error()}"

        info = PRINTER_INFO_5W.from_buffer(buf)
        before = int(info.Attributes)
        if before & PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS:
            return True, False, "already_enabled"

        after = before | PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS
        info.Attributes = after
        if not _api().SetPrinterW(h, 5, buf, 0):
            return False, False, f"set_printer_failed: winerr={ctypes.get_last_error()}"

        verified = get_printer_attributes(printer_name)
        if verified is not None and not (verified & PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS):
            return False, False, f"verify_failed: attrs=0x{verified:x}"
        return True, True, f"repaired: 0x{before:x}->0x{after:x}"
    finally:
        _api().ClosePrinter(h)


def _is_nul_port_name(port_name: str) -> bool:
    return (port_name or "").strip().rstrip(":").upper() == LEGACY_NUL_PORT_NAME


def _read_tcp_port_registry(port_name: str) -> dict[str, object] | None:
    """只读查询 Windows 注册表中 Standard TCP/IP Port 的配置（零子进程开销）。"""
    if not port_name:
        return None
    reg_path = rf"SYSTEM\CurrentControlSet\Control\Print\Monitors\Standard TCP/IP Port\Ports\{port_name}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
            def _q(name: str, default=None):
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    return val
                except OSError:
                    return default

            host = str(_q("HostName", "") or _q("IPAddress", "") or "").strip()
            port_num = _q("PortNumber", None)
            protocol = _q("Protocol", None)
            snmp = _q("SNMP Enabled", _q("SNMPEnabled", 0))
            return {
                "host": host,
                "port_number": int(port_num) if port_num is not None else 0,
                "protocol": int(protocol) if protocol is not None else 0,
                "snmp_enabled": bool(snmp),
            }
    except OSError:
        return None


@dataclass
class VirtualPrinterStatus:
    installed: bool
    driver_ok: bool
    keep_printed_jobs: bool
    port_name: str
    spool_dir: Path | None
    detail: str
    mode: str = ""  # tcp | legacy_nul | other | not_installed
    tcp_host: str = VIRTUAL_TCP_HOST
    tcp_port: int = VIRTUAL_TCP_PORT
    tcp_port_ok: bool = False
    listener_alive: bool | None = None
    listener_error: str = ""
    state: str = ""  # checking | tcp_ready | legacy_nul | listener_error | queue_error | needs_repair | not_installed
    queue_offline: bool | None = None  # None 表示未取得系统队列属性

    def __post_init__(self) -> None:
        if not self.mode:
            if not self.installed:
                self.mode = "not_installed"
            elif (self.port_name or "").upper().startswith(TCP_PORT_NAME_PREFIX.upper()):
                self.mode = "tcp"
            elif _is_nul_port_name(self.port_name):
                self.mode = "legacy_nul"
            else:
                self.mode = "other"

        if not self.state:
            if not self.installed:
                self.state = "not_installed"
            elif self.mode == "tcp":
                if not self.tcp_port_ok and (self.port_name or "").upper().startswith(TCP_PORT_NAME_PREFIX.upper()):
                    self.tcp_port_ok = True
                if self.listener_error or self.listener_alive is False:
                    self.state = "listener_error"
                elif self.driver_ok and self.tcp_port_ok:
                    self.state = "tcp_ready" if self.listener_alive is True else "checking"
                else:
                    self.state = "needs_repair"
            elif self.mode == "legacy_nul":
                self.state = "legacy_nul"
            else:
                self.state = "needs_repair"

    @property
    def is_tcp_ready(self) -> bool:
        return (self.installed and self.driver_ok and self.state == "tcp_ready"
                and self.tcp_port_ok and not self.queue_offline and not self.listener_error
                and self.listener_alive is True)

    @property
    def can_configure(self) -> bool:
        # An offline/paused/unknown queue or a missing listener needs no UAC.
        return bool(self.listener_alive is True and not self.listener_error
                    and (self.state in ("not_installed", "legacy_nul")
                         or self.state == "needs_repair" and self.queue_offline is False))


def get_system_default_spool_dir() -> Path:
    """读取 Windows 系统级打印假脱机默认目录 DefaultSpoolDirectory（未配置时回退 System32\\spool\\PRINTERS）。"""
    fallback = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\spool\PRINTERS"
    reg_key_path = r"SYSTEM\CurrentControlSet\Control\Print\Printers"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_key_path) as key:
            val, _ = winreg.QueryValueEx(key, "DefaultSpoolDirectory")
            if isinstance(val, str) and val.strip():
                return Path(winreg.ExpandEnvironmentStrings(val.strip()))
    except OSError:
        pass
    return fallback


def get_configured_spool_dir(printer_name: str = VIRTUAL_PRINTER_NAME) -> Path:
    """读取注册表中该打印机的专属 SpoolDirectory，未配置时回退到系统 DefaultSpoolDirectory。"""
    default_spool = get_system_default_spool_dir()
    reg_key_path = rf"SYSTEM\CurrentControlSet\Control\Print\Printers\{printer_name}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_key_path) as key:
            val, _ = winreg.QueryValueEx(key, "SpoolDirectory")
            if isinstance(val, str) and val.strip():
                return Path(winreg.ExpandEnvironmentStrings(val.strip()))
    except OSError:
        pass
    return default_spool


def _queue_issue(queue: PhysicalPrinterStatus, port: str, driver: str) -> str:
    """Read only the virtual queue. Never restart, resume or remove a job."""
    if not queue.reachable:
        return "无法确认系统队列，请检查 Windows 打印服务。"
    if "PAUSED" in queue.fault_codes:
        return "虚拟队列已暂停，请在 Windows 中恢复打印。"
    if {"WORK_OFFLINE", "OFFLINE", "SERVER_OFFLINE"}.intersection(queue.fault_codes):
        return "虚拟队列脱机，请检查 Windows 打印服务和队列。"
    if not queue.ok:
        return "虚拟队列异常，请检查 Windows 打印队列。"
    if (queue.port_name.casefold() != port.casefold()
            or queue.driver_name.casefold() != driver.casefold()):
        return "队列与已保存的驱动或端口不一致，等待重新检测。"
    if queue.queued_jobs:
        try:
            jobs = list_queue_jobs(queue.printer_name)
        except OSError:
            return "无法核实积压作业，稍后自动复查。"
        if len(jobs) < queue.queued_jobs:
            return "队列作业尚未全部核实，稍后自动复查。"
        done = JOB_STATUS_COMPLETE | JOB_STATUS_PRINTED | JOB_STATUS_DELETED | JOB_STATUS_DELETING
        if any(job.status & STALLED_JOB_STATUS_MASK and not job.status & done for job in jobs):
            return "虚拟队列有阻塞作业，请检查队列状态，避免重复发送。"
    return ""


def get_virtual_printer_status(
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    expected_port: int = VIRTUAL_TCP_PORT,
    expected_host: str = VIRTUAL_TCP_HOST,
    listener_alive: bool | None = None,
    listener_error: str = "",
    inspect_queue: bool = False,
) -> VirtualPrinterStatus:
    """检查虚拟打印机「聚合单打印助手」的安装与配置状态。

    工作台同时读取系统队列状态。检测失败、队列暂停或脱机时不请求安装。
    - queue_error: 系统队列状态异常或暂不可读；
    - checking: 尚未确认本机接收状态；
    - tcp_ready: Standard TCP/IP Port (127.0.0.1:<port> RAW) + MXDC 驱动正常且本地监听存活；
    - listener_error: 队列已绑定 TCP 端口，但本地 TCP 拦截监听异常或端口被占用；
    - legacy_nul: 旧版 NUL 通道（建议一键升级至 TCP 19000）；
    - needs_repair: 驱动或端口参数配置异常；
    - not_installed: 尚未部署虚拟打印机。
    """
    exp_host = normalize_tcp_host(expected_host)
    exp_port = normalize_tcp_port(expected_port)
    exp_port_name = make_tcp_port_name(exp_port)

    reg_key_path = rf"SYSTEM\CurrentControlSet\Control\Print\Printers\{printer_name}"
    found = False
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_key_path) as key:
            found = True
            driver, _ = winreg.QueryValueEx(key, "Printer Driver")
            port, _ = winreg.QueryValueEx(key, "Port")
            attrs, _ = winreg.QueryValueEx(key, "Attributes")
            try:
                sdir, _ = winreg.QueryValueEx(key, "SpoolDirectory")
                spool_dir = Path(winreg.ExpandEnvironmentStrings(sdir.strip())) if sdir and sdir.strip() else None
            except OSError:
                spool_dir = None
    except OSError as exc:
        if found or not isinstance(exc, FileNotFoundError):
            return VirtualPrinterStatus(False, False, False, "", None,
                                        "无法读取虚拟打印机配置，请检查 Windows 打印服务和权限。",
                                        tcp_host=exp_host, tcp_port=exp_port, listener_alive=listener_alive,
                                        state="queue_error")
        return VirtualPrinterStatus(
            installed=False,
            driver_ok=False,
            keep_printed_jobs=False,
            port_name="",
            spool_dir=None,
            detail="未安装虚拟打印机",
            mode="not_installed",
            tcp_host=exp_host,
            tcp_port=exp_port,
            tcp_port_ok=False,
            listener_alive=listener_alive,
            listener_error=listener_error,
            state="not_installed",
        )

    port_str = str(port or "").strip()
    # Level 5 attributes alone cannot distinguish a paused queue from a
    # functioning one. The foreground application requests a live level 2 read.
    queue = inspect_physical_printer_status(printer_name) if inspect_queue else None
    live_attrs = (queue.attributes if queue.reachable else None) if queue else get_printer_attributes(printer_name)
    effective_attrs = live_attrs if live_attrs is not None else int(attrs)
    driver_ok = str(driver).lower() == VIRTUAL_DRIVER_NAME.lower()
    keep_ok = bool(effective_attrs & PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS)

    queue_issue = _queue_issue(queue, port_str, str(driver)) if queue else ""
    if queue and not queue_issue and not driver_ok:
        queue_issue = "同名队列使用其他驱动，请先核对虚拟打印机。"
    if queue and not queue_issue and queue.queued_jobs and _is_nul_port_name(port_str):
        queue_issue = "旧版队列还有作业，等队列清空后再升级。"

    # 1. 旧版 NUL 通道判定
    if _is_nul_port_name(port_str):
        detail = queue_issue or f"旧版 NUL 通道（建议点击「一键安装 / 修复」升级至本地 TCP {exp_host}:{exp_port}）"
        return VirtualPrinterStatus(
            installed=True,
            driver_ok=driver_ok,
            keep_printed_jobs=keep_ok,
            port_name=port_str,
            spool_dir=spool_dir or get_configured_spool_dir(printer_name),
            detail=detail,
            mode="legacy_nul",
            tcp_host=exp_host,
            tcp_port=exp_port,
            tcp_port_ok=False,
            listener_alive=listener_alive,
            listener_error=listener_error,
            state="queue_error" if queue_issue else "legacy_nul",
        )

    # 2. Standard TCP/IP Port 校验
    tcp_cfg = _read_tcp_port_registry(port_str)
    tcp_port_ok = False
    tcp_issues: list[str] = []
    if tcp_cfg is not None:
        cfg_host = str(tcp_cfg.get("host") or "").strip().lower()
        cfg_port = int(tcp_cfg.get("port_number") or 0)
        cfg_proto = int(tcp_cfg.get("protocol") or 0)
        cfg_snmp = bool(tcp_cfg.get("snmp_enabled", False))
        host_ok = cfg_host in (exp_host, "localhost")
        port_ok = cfg_port == exp_port
        proto_ok = cfg_proto == 1  # 1 = RAW
        snmp_ok = not cfg_snmp
        tcp_port_ok = host_ok and port_ok and proto_ok and snmp_ok and port_str.casefold() == exp_port_name.casefold()
        if port_str.casefold() != exp_port_name.casefold():
            tcp_issues.append(f"端口名称不符，期望 {exp_port_name}")
        if not host_ok:
            tcp_issues.append(f"主机非回环({cfg_host or '空'})")
        if not port_ok:
            tcp_issues.append(f"端口不匹配({cfg_port}≠{exp_port})")
        if not proto_ok:
            tcp_issues.append(f"协议非RAW({cfg_proto})")
        if not snmp_ok:
            tcp_issues.append("SNMP状态查询被误开启")
    else:
        tcp_issues.append(f"端口异常({port_str}，期望 {exp_port_name})")

    # 额外漂移检测：若实时属性显示 EnableBIDI 或脱机标志被外部修改，纳入修复提示
    drift_issues: list[str] = []
    if live_attrs is None:
        drift_issues.append("无法核验系统打印队列，请检查打印服务或权限")
    if live_attrs is not None:
        if live_attrs & PRINTER_ATTRIBUTE_ENABLE_BIDI:
            drift_issues.append("双向支持(EnableBIDI)被误开启")
        if live_attrs & PRINTER_ATTRIBUTE_WORK_OFFLINE:
            drift_issues.append("虚拟队列被设为脱机")

    mode = "tcp" if (tcp_cfg is not None or port_str.upper().startswith(TCP_PORT_NAME_PREFIX.upper())) else "other"

    if queue and not queue_issue and queue.queued_jobs and (not tcp_port_ok or drift_issues):
        queue_issue = "虚拟队列还有作业，等队列清空后再修复。"
    if queue_issue:
        detail = queue_issue
        state = "queue_error"
    elif not driver_ok or not tcp_port_ok or drift_issues:
        issues: list[str] = []
        if not driver_ok:
            issues.append(f"驱动异常({driver})")
        issues.extend(tcp_issues)
        issues.extend(drift_issues)
        detail = "需要修复: " + "、".join(issues)
        state = "needs_repair"
    elif listener_error or listener_alive is False:
        err_note = listener_error or f"本地监听 {exp_host}:{exp_port} 未启动或端口被占用"
        detail = f"端口监听异常（{exp_host}:{exp_port}）：{err_note}"
        state = "listener_error"
    elif listener_alive is not True:
        detail = "正在验证本机接收端口。"
        state = "checking"
    else:
        detail = f"本地 TCP 拦截通道就绪（{exp_host}:{exp_port} · 端口 {port_str}）"
        state = "tcp_ready"

    return VirtualPrinterStatus(
        installed=True,
        driver_ok=driver_ok,
        keep_printed_jobs=keep_ok,
        port_name=port_str,
        spool_dir=spool_dir,
        detail=detail,
        mode=mode,
        tcp_host=exp_host,
        tcp_port=exp_port,
        tcp_port_ok=tcp_port_ok,
        listener_alive=listener_alive,
        listener_error=listener_error,
        queue_offline=None if live_attrs is None else bool(live_attrs & PRINTER_ATTRIBUTE_WORK_OFFLINE),
        state=state,
    )


# 语义别名（与升级文档/外部调用保持一致）
check_virtual_printer_status = get_virtual_printer_status


def _run_elevated_powershell(script: str, timeout_sec: int = 45) -> tuple[bool, str]:
    """运行 PowerShell 管理脚本；若当前非管理员则通过 UAC (ShellExecuteW runas) 提权执行。"""
    ps_exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe")
    if is_admin():
        utf8_script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + script
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", utf8_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout_sec,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        return proc.returncode == 0, (out or err or f"exit={proc.returncode}")

    # A separate administrator cannot read this account's private temp folder.
    # Pass only the built-in configuration text through Windows consent.
    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", LPWSTR),
            ("lpFile", LPWSTR),
            ("lpParameters", LPWSTR),
            ("lpDirectory", LPWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", LPWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = ps_exe
    sei.lpParameters = subprocess.list2cmdline(["-NoProfile", "-NonInteractive", "-Command", script])
    sei.lpDirectory = str(Path(ps_exe).parent)
    sei.nShow = 0  # SW_HIDE
    ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei))
    if not ok:
        return False, "已取消管理员授权或提权失败"
    kernel = ctypes.windll.kernel32
    handle = wintypes.HANDLE(sei.hProcess)
    try:
        if kernel.WaitForSingleObject(handle, int(timeout_sec*1000)) != 0:
            return False, "配置结果尚未确认，请稍后重新检测。"
        code = DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 0:
            return False, "配置未完成。请检查 Windows 兼容驱动、打印服务、同名队列与挂起作业。"
        return True, "配置已执行，请核对接收状态。"
    finally:
        kernel.CloseHandle(handle)


def build_install_virtual_printer_script(
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    tcp_host: str = VIRTUAL_TCP_HOST,
    tcp_port: int = VIRTUAL_TCP_PORT,
) -> str:
    """生成创建/平滑升级虚拟打印机到 Standard TCP/IP Port (127.0.0.1:<port> RAW) 的管理脚本。"""
    host = normalize_tcp_host(tcp_host)
    port = normalize_tcp_port(tcp_port)
    port_name = make_tcp_port_name(port)

    escaped_name = printer_name.replace("'", "''")
    escaped_driver = VIRTUAL_DRIVER_NAME.replace("'", "''")
    escaped_port = port_name.replace("'", "''")
    escaped_host = host.replace("'", "''")

    return f"""
$ErrorActionPreference = 'Stop'
$printerName = '{escaped_name}'
$driverName = '{escaped_driver}'
$portName = '{escaped_port}'
$tcpHost = '{escaped_host}'
$tcpPort = {port}

# 记录安装前的默认打印机，严格防止篡改系统默认打印机与真实热敏机
$defaultBefore = (Get-CimInstance Win32_Printer | Where-Object {{ $_.Default }} | Select-Object -ExpandProperty Name -First 1)
try {{
if (-not (Get-PrinterDriver -Name $driverName -ErrorAction SilentlyContinue)) {{
    Add-PrinterDriver -Name $driverName -ErrorAction SilentlyContinue
    if (-not (Get-PrinterDriver -Name $driverName -ErrorAction SilentlyContinue)) {{
        throw "缺少系统内置驱动 $driverName，请由管理员恢复 Windows 打印组件，再点修复。"
    }}
}}
$existing = Get-Printer -Name $printerName -ErrorAction SilentlyContinue
if ($existing -and $existing.DriverName -ne $driverName) {{ throw "同名打印机使用其他驱动，请人工核查。" }}
if ($existing -and (Get-PrintJob -PrinterName $printerName -ErrorAction Stop)) {{ throw "仍有挂起作业，未更改队列。" }}
if (Get-Printer | Where-Object {{ $_.PortName -eq $portName -and $_.Name -ne $printerName }}) {{
    throw "端口正被其他队列使用，未更改。"
}}

# 1. 创建或修复本地 Standard TCP/IP Port (RAW, SNMP=False)
$existingPort = Get-CimInstance Win32_TCPIPPrinterPort -Filter ("Name='" + $portName + "'") -ErrorAction SilentlyContinue
if ($existingPort) {{
    $needFixPort = ($existingPort.HostAddress -ne $tcpHost) -or ([int]$existingPort.PortNumber -ne $tcpPort) -or ([int]$existingPort.Protocol -ne 1) -or ([bool]$existingPort.SNMPEnabled)
    if ($needFixPort) {{
        $existingPort | Set-CimInstance -Property @{{
            HostAddress = $tcpHost
            PortNumber = [uint32]$tcpPort
            Protocol = [uint32]1
            SNMPEnabled = $false
        }}
    }}
}} else {{
    Add-PrinterPort -Name $portName -PrinterHostAddress $tcpHost -PortNumber $tcpPort
    Get-CimInstance Win32_TCPIPPrinterPort -Filter ("Name='" + $portName + "'") | Set-CimInstance -Property @{{ SNMPEnabled = $false }}
}}

# 2. 创建或将旧版 NUL 队列一键平滑切换至 Standard TCP/IP Port
$existing = Get-Printer -Name $printerName -ErrorAction SilentlyContinue
if ($existing) {{
    if ($existing.PortName -ne $portName) {{
        Set-Printer -Name $printerName -PortName $portName
    }}
}} else {{
    Add-Printer -Name $printerName -DriverName $driverName -PortName $portName
}}

# 3. TCP 拦截通道彻底摆脱 KeepPrintedJobs 依赖，并关闭 EnableBIDI 防止双向探针阻塞
Set-Printer -Name $printerName -KeepPrintedJobs $false
$cimP = Get-CimInstance Win32_Printer -Filter ("Name='" + $printerName + "'") -ErrorAction SilentlyContinue
if ($cimP) {{
    $cimP | Set-CimInstance -Property @{{ EnableBIDI = $false }}
}}

}} finally {{
# 4. 恢复原系统默认打印机（绝不让虚拟打印机抢占默认打印机）
$defaultAfter = (Get-CimInstance Win32_Printer | Where-Object {{ $_.Default }} | Select-Object -ExpandProperty Name -First 1)
if ($defaultBefore -and $defaultAfter -ne $defaultBefore -and $defaultBefore -ne $printerName) {{
    $p = Get-CimInstance Win32_Printer -Filter ("Name='" + $defaultBefore.Replace("'", "''") + "'")
    if ($p) {{ Invoke-CimMethod -InputObject $p -MethodName SetDefaultPrinter | Out-Null }}
}}
}}
Write-Output "虚拟打印机已就绪：$printerName (TCP ${{tcpHost}}:${{tcpPort}} / 端口 $portName)"
"""


def build_uninstall_virtual_printer_script(
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    tcp_port: int | None = None,
) -> str:
    """生成安全卸载虚拟打印机并同步清理专属 ShunDan_TCP_* 端口的脚本（绝不触碰真机与默认机）。"""
    escaped_name = printer_name.replace("'", "''")
    target_port_name = make_tcp_port_name(tcp_port if tcp_port is not None else VIRTUAL_TCP_PORT)
    escaped_port = target_port_name.replace("'", "''")
    prefix = TCP_PORT_NAME_PREFIX.replace("'", "''")

    return f"""
$ErrorActionPreference = 'Stop'
$printerName = '{escaped_name}'
$portsToRemove = New-Object System.Collections.Generic.HashSet[string] ([System.StringComparer]::OrdinalIgnoreCase)
[void]$portsToRemove.Add('{escaped_port}')

$existing = Get-Printer -Name $printerName -ErrorAction SilentlyContinue
if ($existing) {{
    if ($existing.PortName -and $existing.PortName.StartsWith('{prefix}', [System.StringComparison]::OrdinalIgnoreCase)) {{
        [void]$portsToRemove.Add($existing.PortName)
    }}
    Get-PrintJob -PrinterName $printerName -ErrorAction SilentlyContinue | Remove-PrintJob -ErrorAction SilentlyContinue
    Remove-Printer -Name $printerName
}}

$removedPorts = @()
foreach ($pName in $portsToRemove) {{
    if (-not ($pName -match '^{prefix}\\d+$')) {{ continue }}
    if (-not (Get-PrinterPort -Name $pName -ErrorAction SilentlyContinue)) {{ continue }}
    for ($i = 0; $i -lt 10; $i++) {{
        Start-Sleep -Milliseconds 400
        if (-not (Get-PrinterPort -Name $pName -ErrorAction SilentlyContinue)) {{
            $removedPorts += $pName
            break
        }}
        try {{
            Remove-PrinterPort -Name $pName -ErrorAction Stop
            $removedPorts += $pName
            break
        }} catch {{
            # 等待 Spooler 释放 TCP 端口句柄后重试
        }}
    }}
}}

if ($existing) {{
    $portNote = if ($removedPorts.Count -gt 0) {{ "，已同步清理端口: " + ($removedPorts -join ', ') }} else {{ "" }}
    Write-Output "已卸载虚拟打印机：$printerName$portNote"
}} elseif ($removedPorts.Count -gt 0) {{
    Write-Output ("虚拟打印机不存在，已清理残留端口: " + ($removedPorts -join ', '))
}} else {{
    Write-Output "虚拟打印机不存在，无需卸载"
}}
"""


def install_or_repair_virtual_printer(
    spool_dir: Path | None = None,
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    tcp_host: str = VIRTUAL_TCP_HOST,
    tcp_port: int = VIRTUAL_TCP_PORT,
) -> tuple[bool, str]:
    """安装、修复或一键平滑升级虚拟打印机至 Standard TCP/IP Port (127.0.0.1:<port> RAW)。

    不再依赖 KeepPrintedJobs=True、自定义 SpoolDirectory ACL 或重启 Spooler；
    严格保护系统原默认打印机与其他真实物理打印机。
    """
    runtime.require_formal()
    _ = spool_dir  # 保留参数签名向后兼容
    script = build_install_virtual_printer_script(
        printer_name,
        tcp_host=tcp_host,
        tcp_port=tcp_port,
    )
    return _run_elevated_powershell(script)


def uninstall_virtual_printer(
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    tcp_port: int | None = None,
) -> tuple[bool, str]:
    """卸载虚拟打印机「聚合单打印助手」并同步清理其专属 ShunDan_TCP_* 端口。"""
    runtime.require_formal()
    script = build_uninstall_virtual_printer_script(printer_name, tcp_port=tcp_port)
    return _run_elevated_powershell(script)


# ---------------------------------------------------------------------------
# 打印队列查询、删除与离线积压作业唤醒
# ---------------------------------------------------------------------------
@dataclass
class PrintQueueJob:
    job_id: int
    document: str
    status: int
    total_pages: int
    submitted_key: str
    datatype: str = ""


def list_queue_jobs(printer_name: str = VIRTUAL_PRINTER_NAME) -> list[PrintQueueJob]:
    """通过 EnumJobsW 列出虚拟打印机队列中的所有作业（含 pDatatype 与完整状态位）。"""
    h = _open_printer(printer_name, administer=False)
    try:
        needed = DWORD(0)
        returned = DWORD(0)
        first_ok = _api().EnumJobsW(h, 0, 256, 1, None, 0, ctypes.byref(needed), ctypes.byref(returned))
        if not first_ok:
            err = ctypes.get_last_error()
            if err != ERROR_INSUFFICIENT_BUFFER:
                if err == 0:
                    return []
                raise ctypes.WinError(err)
        if needed.value == 0:
            return []
        buf = ctypes.create_string_buffer(needed.value)
        ok = _api().EnumJobsW(
            h, 0, 256, 1, buf, needed.value, ctypes.byref(needed), ctypes.byref(returned)
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == 0:
                return []
            raise ctypes.WinError(err)
        if returned.value == 0:
            return []
        arr = ctypes.cast(buf, ctypes.POINTER(JOB_INFO_1W * returned.value)).contents
        jobs: list[PrintQueueJob] = []
        for j in arr:
            st = j.Submitted
            sub_key = (
                f"{st.wYear:04d}{st.wMonth:02d}{st.wDay:02d}"
                f"{st.wHour:02d}{st.wMinute:02d}{st.wSecond:02d}{st.wMilliseconds:03d}"
            )
            jobs.append(
                PrintQueueJob(
                    job_id=int(j.JobId),
                    document=j.pDocument or "",
                    status=int(j.Status),
                    total_pages=int(j.TotalPages),
                    submitted_key=sub_key,
                    datatype=j.pDatatype or "",
                )
            )
        jobs.sort(key=lambda item: (item.submitted_key, item.job_id))
        return jobs
    finally:
        _api().ClosePrinter(h)


def delete_queue_job(printer_name: str, job_id: int) -> bool:
    """删除队列作业。"""
    for admin_flag in (False, True):
        try:
            h = _open_printer(printer_name, administer=admin_flag)
        except OSError:
            continue
        try:
            if _api().SetJobW(h, int(job_id), 0, None, JOB_CONTROL_DELETE):
                return True
        finally:
            _api().ClosePrinter(h)
    return False


def restart_queue_job(printer_name: str, job_id: int) -> bool:
    """调用 Win32 SetJobW(..., JOB_CONTROL_RESTART) 唤醒挂起/离线积压作业。"""
    for admin_flag in (True, False):
        try:
            h = _open_printer(printer_name, administer=admin_flag)
        except OSError:
            continue
        try:
            if _api().SetJobW(h, int(job_id), 0, None, JOB_CONTROL_RESTART):
                return True
        finally:
            _api().ClosePrinter(h)
    return False


@dataclass
class SpoolVerificationResult:
    """后台渲染与打印 Spooler 核验结果（严格零 PII）。"""

    ok: bool
    state: str  # verified | verified_printing | verified_by_submit | printer_fault | spooler_error | job_cancelled | render_failed
    detail: str
    spool_job_ids: tuple[int, ...] = ()
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "state": self.state,
            "detail": self.detail,
            "spool_job_ids": list(self.spool_job_ids),
            "elapsed_ms": round(float(self.elapsed_ms), 1),
        }


def _parse_int_job_ids(job_ids: Any) -> list[int]:
    raw_list: list[Any]
    if job_ids is None:
        raw_list = []
    elif isinstance(job_ids, (list, tuple, set)):
        raw_list = list(job_ids)
    else:
        raw_list = [job_ids]
    out: list[int] = []
    seen: set[int] = set()
    for item in raw_list:
        if item is None or isinstance(item, bool):
            continue
        try:
            val = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def verify_spool_jobs_completion(
    printer_name: str,
    job_ids: Any,
    *,
    timeout_sec: float = 4.0,
    poll_interval_sec: float = 0.25,
    list_jobs_fn: Callable[[str], list[PrintQueueJob]] | None = None,
    inspect_printer_fn: Callable[[str], PhysicalPrinterStatus] | None = None,
) -> SpoolVerificationResult:
    """后台轮询 Windows Print Spooler 作业状态与物理机状态，给出明确的渲染打印核验结论。

    规则：
    1. 若目标物理打印机出现缺纸/开盖/卡纸/离线/暂停/硬件报错，立即判定 printer_fault；
    2. 若跟踪的作业出现 ERROR/OFFLINE/BLOCKED_DEVQ/PAUSED，判定 spooler_error；
    3. 若跟踪的作业出现 DELETED/DELETING，判定 job_cancelled；
    4. 若所有跟踪作业均已出队或到达 PRINTED/COMPLETE，判定 verified（核验完成）；
    5. 若超时后作业仍在正常 SPOOLING/PRINTING 且打印机无故障，判定 verified_printing（仍在队列，需要人工核实）。
    """
    t0 = time.monotonic()
    pname = (printer_name or "").strip()
    tracked = _parse_int_job_ids(job_ids)
    list_fn = list_jobs_fn or list_queue_jobs
    inspect_fn = inspect_printer_fn or inspect_physical_printer_status

    if not pname:
        return SpoolVerificationResult(
            ok=False,
            state="printer_fault",
            detail="未指定目标打印机",
            spool_job_ids=tuple(tracked),
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
        )

    # 先快速检测一次物理打印机状态（仅当打印机真实可达时判故障；单测模拟打印机不可达时优雅放行）
    try:
        pstat = inspect_fn(pname)
    except Exception:
        pstat = None
    if pstat is not None and pstat.reachable and pstat.has_fault:
        faults = "、".join(pstat.fault_labels) if pstat.fault_labels else pstat.detail
        return SpoolVerificationResult(
            ok=False,
            state="printer_fault",
            detail=f"打印机状态异常：{faults}",
            spool_job_ids=tuple(tracked),
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
        )

    if not tracked:
        return SpoolVerificationResult(
            ok=True,
            state="verified_by_submit",
            detail="仅收到提交结果，缺少作业号",
            spool_job_ids=(),
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
        )

    deadline = t0 + max(0.05, float(timeout_sec))
    interval = max(0.02, float(poll_interval_sec))
    tracked_set = set(tracked)

    while True:
        try:
            jobs = list_fn(pname)
        except OSError:
            # 模拟或不支持 EnumJobs 的驱动：提交已成功且无故障
            return SpoolVerificationResult(
                ok=True,
                state="verified_by_submit",
                detail="仅收到提交结果，无法读取队列",
                spool_job_ids=tuple(tracked),
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        by_id = {j.job_id: j for j in jobs}
        still_active: list[PrintQueueJob] = []

        for jid in tracked:
            job = by_id.get(jid)
            if job is None:
                # 作业已成功从假脱机队列出队
                continue
            st = int(job.status or 0)
            if st & (JOB_STATUS_DELETED | JOB_STATUS_DELETING):
                return SpoolVerificationResult(
                    ok=False,
                    state="job_cancelled",
                    detail=f"作业 JobId={jid} 已被取消或删除",
                    spool_job_ids=tuple(tracked),
                    elapsed_ms=(time.monotonic() - t0) * 1000.0,
                )
            if st & STALLED_JOB_STATUS_MASK:
                reasons: list[str] = []
                if st & JOB_STATUS_ERROR:
                    reasons.append("作业错误")
                if st & JOB_STATUS_OFFLINE:
                    reasons.append("打印机离线")
                if st & JOB_STATUS_PAUSED:
                    reasons.append("作业暂停")
                if st & JOB_STATUS_BLOCKED_DEVQ:
                    reasons.append("驱动队列阻塞")
                return SpoolVerificationResult(
                    ok=False,
                    state="spooler_error",
                    detail=f"作业 JobId={jid} 打印异常（{'、'.join(reasons) or f'status=0x{st:x}'}）",
                    spool_job_ids=tuple(tracked),
                    elapsed_ms=(time.monotonic() - t0) * 1000.0,
                )
            if st & (JOB_STATUS_PRINTED | JOB_STATUS_COMPLETE):
                continue
            still_active.append(job)

        # 再次确认打印机未在打印中途报缺纸/开盖/卡纸
        try:
            pstat_now = inspect_fn(pname)
        except Exception:
            pstat_now = None
        if pstat_now is not None and pstat_now.reachable and pstat_now.has_fault:
            faults = "、".join(pstat_now.fault_labels) if pstat_now.fault_labels else pstat_now.detail
            return SpoolVerificationResult(
                ok=False,
                state="printer_fault",
                detail=f"打印中途设备异常：{faults}",
                spool_job_ids=tuple(tracked),
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        if not still_active:
            return SpoolVerificationResult(
                ok=True,
                state="verified",
                detail=f"渲染与打印核验完成（作业 {', '.join(f'#{j}' for j in sorted(tracked_set))} 已结束或不在队列，请核对实际出纸）",
                spool_job_ids=tuple(tracked),
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        if time.monotonic() >= deadline:
            active_ids = ", ".join(f"#{j.job_id}" for j in still_active)
            return SpoolVerificationResult(
                ok=True,
                state="verified_printing",
                detail=f"渲染与提交核验通过，设备无故障（作业 {active_ids} 仍在队列，出纸待核）",
                spool_job_ids=tuple(tracked),
                elapsed_ms=(time.monotonic() - t0) * 1000.0,
            )

        time.sleep(min(interval, max(0.01, deadline - time.monotonic())))


def cancel_batch_spool_jobs(
    printer_name: str,
    job_ids: Any,
    *,
    list_jobs_fn: Callable[[str], list[PrintQueueJob]] | None = None,
    delete_job_fn: Callable[[str, int], bool] | None = None,
) -> dict[str, Any]:
    """错打回退时尽力取消 Windows 打印队列中该批次尚未出纸完毕的残留作业。"""
    runtime.require_formal()
    pname = (printer_name or "").strip()
    tracked = _parse_int_job_ids(job_ids)
    if not pname or not tracked:
        return {"attempted": [], "cancelled": [], "already_done": tracked}

    list_fn = list_jobs_fn or list_queue_jobs
    del_fn = delete_job_fn or delete_queue_job

    active_ids: set[int] | None = None
    try:
        jobs = list_fn(pname)
        active_ids = {j.job_id for j in jobs}
    except OSError:
        active_ids = None

    cancelled: list[int] = []
    already_done: list[int] = []
    attempted: list[int] = []
    for jid in tracked:
        if active_ids is not None and jid not in active_ids:
            already_done.append(jid)
            continue
        attempted.append(jid)
        try:
            if del_fn(pname, jid):
                cancelled.append(jid)
        except Exception:
            pass

    return {
        "attempted": attempted,
        "cancelled": cancelled,
        "already_done": already_done,
    }


def wake_stalled_queue_jobs(
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    include_printing: bool = False,
    throttle_map: dict[tuple[int, str], Any] | None = None,
    cooldown_sec: float = 10.0,
    max_retries: int = 5,
    max_backoff_sec: float = 120.0,
    logger: logging.Logger | None = None,
) -> list[int]:
    """扫描队列中因软件关闭而滞留 Error/Offline/Paused（及启动时退避重试中的 PRINTING）作业并唤醒重推。

    防死循环与指数退避保障：
    - 同一 (job_id, submitted_key) 最多触发 max_retries 次 JOB_CONTROL_RESTART（默认 5 次）；
    - 每次重试采用指数退避：cooldown_sec * 2^(attempts-1)（封顶 max_backoff_sec）；
    - 耗尽重试后记录一次 offline_job_wake_exhausted 告警并停止唤醒，避免坏作业无限重启。
    """
    try:
        jobs = list_queue_jobs(printer_name)
    except OSError as exc:
        if logger is not None:
            logger.debug("wake_list_jobs_failed printer=%s err=%s", printer_name, exc)
        return []

    now = time.monotonic()
    woken: list[int] = []
    present_keys: set[tuple[int, str]] = set()
    retry_cap = max(1, int(max_retries))
    base_cd = max(0.05, float(cooldown_sec))
    cap_cd = max(base_cd, float(max_backoff_sec))

    for job in jobs:
        key = (job.job_id, job.submitted_key)
        present_keys.add(key)

        if job.status & (JOB_STATUS_DELETED | JOB_STATUS_DELETING | JOB_STATUS_SPOOLING):
            continue

        is_stalled = bool(job.status & STALLED_JOB_STATUS_MASK)
        if not is_stalled and include_printing and (job.status & JOB_STATUS_PRINTING):
            is_stalled = True
        if not is_stalled:
            continue

        attempts = 0
        exhausted_logged = False
        if throttle_map is not None and key in throttle_map:
            entry = throttle_map[key]
            if isinstance(entry, dict):
                attempts = int(entry.get("attempts", 0))
                last_ts = float(entry.get("last_ts", 0.0))
                exhausted_logged = bool(entry.get("exhausted_logged", False))
            elif isinstance(entry, tuple) and len(entry) >= 2:
                attempts = int(entry[0])
                last_ts = float(entry[1])
                exhausted_logged = bool(entry[2]) if len(entry) >= 3 else False
            else:
                attempts = 1
                last_ts = float(entry)

            if attempts >= retry_cap:
                if not exhausted_logged:
                    throttle_map[key] = (attempts, last_ts, True)
                    if logger is not None:
                        logger.warning(
                            "offline_job_wake_exhausted printer=%s job_id=%d status=0x%x attempts=%d",
                            printer_name,
                            job.job_id,
                            job.status,
                            attempts,
                        )
                continue

            backoff = min(cap_cd, base_cd * (2 ** max(0, attempts - 1)))
            if (now - last_ts) < backoff:
                continue

        ok = restart_queue_job(printer_name, job.job_id)
        next_attempts = attempts + 1
        if throttle_map is not None:
            throttle_map[key] = (next_attempts, now, False)
        if logger is not None:
            logger.info(
                "offline_job_wake printer=%s job_id=%d status=0x%x pages=%d attempt=%d/%d ok=%s",
                printer_name,
                job.job_id,
                job.status,
                job.total_pages,
                next_attempts,
                retry_cap,
                ok,
            )
        if ok:
            woken.append(job.job_id)

    if throttle_map is not None:
        for stale in list(throttle_map.keys()):
            if stale not in present_keys:
                throttle_map.pop(stale, None)

    return woken


# ---------------------------------------------------------------------------
# 负载识别与零 PII 诊断日志器
# ---------------------------------------------------------------------------
def _is_complete_xps_bytes(data: bytes) -> bool:
    if len(data) < 128 or not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = zf.namelist()
            return any(".fpage" in n.lower() for n in names)
    except (zipfile.BadZipFile, OSError):
        return False


def _is_emf_spool_bytes(data: bytes, datatype: str = "") -> bool:
    """识别 Windows GDI EMF / NT EMF 假脱机流，避免被误标为 .raw 热敏指令。"""
    if "EMF" in (datatype or "").upper():
        return True
    if len(data) >= 44 and data[:4] == b"\x01\x00\x00\x00" and data[40:44] == b" EMF":
        return True
    if len(data) >= 64 and data[:4] == b"\x00\x00\x01\x00" and b" EMF" in data[:256]:
        return True
    return False


def _classify_spool_payload(raw: bytes, datatype: str, status: int) -> tuple[str | None, str]:
    """判定假脱机负载格式与落盘后缀，返回 (suffix_or_None, reason)。"""
    if _is_complete_xps_bytes(raw):
        return ".xps", "complete_xps"
    if raw.startswith(b"PK"):
        return None, "incomplete_xps_wait"
    if _is_emf_spool_bytes(raw, datatype):
        return None, "emf_not_xps_skip"
    terminal_mask = JOB_STATUS_PRINTED | JOB_STATUS_COMPLETE | JOB_STATUS_RETAINED
    if (status & terminal_mask) and len(raw) >= 4:
        return ".raw", "completed_raw"
    return None, "not_ready_wait"


def _build_harvester_logger(
    log_path: Path, *, scope: str = "harvester"
) -> tuple[logging.Logger, RotatingFileHandler | None]:
    """创建独立轮转的收单诊断日志器（严格零 PII，绝不传播至 root logger）。"""
    logger_name = f"shundan.{scope}.{hashlib.sha1(str(log_path).encode('utf-8')).hexdigest()[:10]}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
        logger.removeHandler(h)

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            str(log_path),
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)
        return logger, handler
    except OSError:
        return logger, None


# ---------------------------------------------------------------------------
# 本地 TCP 拦截接收器（127.0.0.1:19000 RAW -> inbox\*.xps）
# ---------------------------------------------------------------------------
class LocalTcpPrintReceiver:
    """监听 127.0.0.1:<port> 拦截 Windows Standard TCP/IP Port 推送的 MXDC XPS 字节流。

    安全与可靠性保证：
    - 仅绑定本机回环 127.0.0.1，绝不转发到任何真实热敏打印机；
    - Windows 上启用 SO_EXCLUSIVEADDRUSE，确保端口冲突立即暴露清晰诊断，绝不静默丢单；
    - 校验 PK\\x03\\x04 魔数与 XPS 完整性：合法 XPS 原子落盘 inbox\\*.tmp -> *.xps 并立刻回调 UI；
      0 字节探针/重启断连静默忽略；非 XPS 或截断流留档至 logs/non_xps/ 并记录零 PII 日志与告警；
    - 监听就绪后自动唤醒离线积压队列（Error/Offline/Paused/退避 PRINTING），支持优雅停止与 0 残留释放。
    """

    def __init__(
        self,
        inbox_dir: Path,
        *,
        tcp_host: str = VIRTUAL_TCP_HOST,
        tcp_port: int = VIRTUAL_TCP_PORT,
        printer_name: str = VIRTUAL_PRINTER_NAME,
        log_dir: Path | None = None,
        non_xps_dir: Path | None = None,
        on_job_received: Callable[[Path, str], None] | None = None,
        on_non_xps_alert: Callable[[str], None] | None = None,
        on_status_error: Callable[[str], None] | None = None,
        client_timeout_sec: float = 30.0,
        max_payload_bytes: int = 256 * 1024 * 1024,
        wake_cooldown_sec: float = 10.0,
        wake_max_retries: int = 5,
        wake_max_backoff_sec: float = 120.0,
        auto_wake_queue: bool = True,
    ):
        self.inbox_dir = Path(inbox_dir).resolve()
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.tcp_host = normalize_tcp_host(tcp_host)
        # 允许单测传入 port=0 申请临时端口，其余按合法范围校验
        self.tcp_port = 0 if int(tcp_port) == 0 else normalize_tcp_port(tcp_port)
        self.printer_name = printer_name

        resolved_log_dir = Path(log_dir).resolve() if log_dir else (self.inbox_dir.parent / "logs")
        self.log_path = resolved_log_dir / "harvester.log"
        self.non_xps_dir = Path(non_xps_dir).resolve() if non_xps_dir else (resolved_log_dir / "non_xps")

        self._on_job_received = on_job_received
        self._on_non_xps_alert = on_non_xps_alert
        self._on_status_error = on_status_error
        self._client_timeout_sec = max(1.0, float(client_timeout_sec))
        self._max_payload_bytes = max(65536, int(max_payload_bytes))
        self._wake_cooldown_sec = max(1.0, float(wake_cooldown_sec))
        self._wake_max_retries = max(1, int(wake_max_retries))
        self._wake_max_backoff_sec = max(self._wake_cooldown_sec, float(wake_max_backoff_sec))
        self._auto_wake_queue = bool(auto_wake_queue)

        self._logger, self._log_handler = _build_harvester_logger(self.log_path, scope="tcp")
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._wake_thread: threading.Thread | None = None
        self._client_slots = threading.Condition(self._lock)
        self._client_limit = 8  # 未接入的连接留在内核队列，避免大量同时解包
        self._client_threads: set[threading.Thread] = set()
        self._client_sockets: set[socket.socket] = set()
        self._active_transfers: int = 0
        self._seq_counter: int = 0
        self._conn_counter: int = 0
        self._wake_throttle: dict[tuple[int, str], float] = {}

        self.is_listening: bool = False
        self.bound_port: int = self.tcp_port
        self.listen_error: str = ""
        self.listen_generation = 0
        self._confirmed = 0.0
        self._probe: tuple[socket.socket, threading.Event, tuple[str, int]] | None = None

    def _listening_locked(self) -> bool:
        return bool(self.is_listening and not self._stop_event.is_set()
                    and self._server_sock is not None and self._server_sock.fileno() >= 0
                    and self._accept_thread and self._accept_thread.is_alive())

    @property
    def channel_verified(self) -> bool:
        """Only a connection accepted by this listener can establish readiness."""
        with self._lock:
            return bool(self._listening_locked() and self._confirmed
                        and time.monotonic() - self._confirmed < 15)

    def _clear_probe_locked(self) -> None:
        if self._probe:
            peer, event, _ = self._probe
            self._probe = None
            peer.close()
            event.set()

    def check_channel(self) -> bool:
        """Check from a worker. No print data, queue access, or receipt numbers.

        Keep the ephemeral client bound until our accept loop identifies it,
        even on a slow check. No magic payload that could match a real job.
        """
        with self._lock:
            if not self._listening_locked() or self.tcp_host != "127.0.0.1":
                return False
            if self._client_sockets and time.monotonic() - self._confirmed < 5:
                return True
            generation = self.listen_generation
            if self._probe is None:
                try:
                    peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    try:
                        peer.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                        peer.bind(("127.0.0.1", 0))
                        endpoint = peer.getsockname()
                        peer.setblocking(False)
                        try:
                            peer.connect((self.tcp_host, self.bound_port))
                        except BlockingIOError:
                            pass  # Asynchronous connect. Only accept() confirms it.
                    except Exception:
                        peer.close()
                        raise
                except OSError:
                    self._confirmed = 0.0
                    return False
                self._probe = (peer, threading.Event(), endpoint)
            peer, event, _ = self._probe
        completed = event.wait(1.5)
        with self._lock:
            if generation != self.listen_generation or not self._listening_locked():
                return False
            if not completed and self._probe and self._probe[0] is peer:
                # An overloaded listener can accept later. Never turn a late probe
                # into a business connection by forgetting its endpoint early.
                if peer.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                    self._clear_probe_locked()
                if not self._client_sockets:
                    self._confirmed = 0.0
                return False
            return bool(self._confirmed)

    @property
    def has_active_transfer(self) -> bool:
        with self._lock:
            return bool(self._active_transfers or self._client_sockets)

    def prepare_update_shutdown(self) -> bool:
        """At normal exit only. Refuse rather than interrupt an accepted or waiting job."""
        import select
        with self._lock:
            if self._active_transfers or self._client_sockets:
                return False
            if self._server_sock and select.select([self._server_sock], [], [], 0)[0]:
                return False
            self._stop_event.set()
            return True

    def _next_file_path(self, target_dir: Path, prefix: str, suffix: str) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        ext = suffix if suffix.startswith(".") else f".{suffix}"
        with self._lock:
            while True:
                self._seq_counter += 1
                name = f"{prefix}{ts}_{self._seq_counter:03d}{ext}"
                candidate = target_dir / name
                if not candidate.exists():
                    return candidate

    def start(self) -> tuple[bool, str]:
        """绑定本地回环 TCP 端口并启动监听线程，就绪后自动触发离线积压队列唤醒。"""
        runtime.require_formal()
        with self._lock:
            if self.is_listening and self._server_sock is not None:
                return True, f"{self.tcp_host}:{self.bound_port}"

        self._stop_event.clear()
        sock = None
        try:
            if runtime.root():
                if (self.tcp_host, self.tcp_port) != ("127.0.0.1", runtime.PORT):
                    raise PermissionError("端口与本次授权不符")
                sock = runtime.take_reservation() or runtime.reserve()
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((self.tcp_host, self.tcp_port))
            sock.listen(32)
            sock.settimeout(0.25)
            actual_port = int(sock.getsockname()[1])
        except OSError as exc:
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass
            err_msg = (
                f"无法监听 {self.tcp_host}:{self.tcp_port}（端口可能被其他程序占用：{exc}）。"
                "已停止接单，请在设备与设置中核对占用程序。"
            )
            self.is_listening = False
            self.listen_error = err_msg
            self._logger.error(
                "tcp_listen_failed host=%s port=%d err=%s",
                self.tcp_host,
                self.tcp_port,
                exc,
            )
            if self._on_status_error is not None:
                try:
                    self._on_status_error(err_msg)
                except Exception:
                    pass
            return False, err_msg

        with self._lock:
            self._server_sock = sock
            self.listen_generation += 1
            self._confirmed = 0.0
            self.bound_port = actual_port
            self.is_listening = True
            self.listen_error = ""

        self._logger.info(
            "tcp_receiver_started host=%s port=%d inbox=%s",
            self.tcp_host,
            actual_port,
            self.inbox_dir,
        )

        try:
            self._accept_thread = threading.Thread(
                target=self._accept_loop, args=(sock,),
                name=f"TcpPrintReceiver-{actual_port}", daemon=True,
            )
            self._accept_thread.start()
        except (RuntimeError, OSError) as exc:
            self._listener_failed(sock, exc)
            return False, self.listen_error

        if self._auto_wake_queue:
            self._wake_thread = threading.Thread(
                target=self._wake_loop,
                name=f"TcpQueueWaker-{actual_port}",
                daemon=True,
            )
            self._wake_thread.start()

        return True, f"{self.tcp_host}:{actual_port}"

    def stop(self, timeout: float = 3.0) -> None:
        """优雅关闭监听 Socket 与所有活跃连接线程，保证端口与句柄 0 残留。"""
        self._stop_event.set()
        with self._lock:
            srv = self._server_sock
            self._server_sock = None
            self.is_listening = False
            self._clear_probe_locked()
            active_socks = list(self._client_sockets)
            active_threads = list(self._client_threads)
            self._client_slots.notify_all()

        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass

        for cs in active_socks:
            try:
                cs.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                cs.close()
            except OSError:
                pass

        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=timeout)
        self._accept_thread = None

        if self._wake_thread is not None and self._wake_thread.is_alive():
            self._wake_thread.join(timeout=timeout)
        self._wake_thread = None

        for t in active_threads:
            if t.is_alive():
                t.join(timeout=min(timeout, 1.5))

        self._logger.info("tcp_receiver_stopped host=%s port=%d", self.tcp_host, self.bound_port)

    def close(self) -> None:
        """停止监听并关闭日志文件句柄。"""
        self.stop()
        if self._log_handler is not None:
            try:
                self._logger.removeHandler(self._log_handler)
                self._log_handler.close()
            except Exception:
                pass
            self._log_handler = None

    def wake_offline_jobs(self, *, include_printing: bool = False) -> list[int]:
        """触发一次防抖节流的离线积压队列唤醒（有活跃 TCP 收单时跳过以防打断正常流）。"""
        runtime.require_formal()
        if not self.is_listening or self.has_active_transfer:
            return []
        return wake_stalled_queue_jobs(
            self.printer_name,
            include_printing=include_printing,
            throttle_map=self._wake_throttle,
            cooldown_sec=self._wake_cooldown_sec,
            max_retries=self._wake_max_retries,
            max_backoff_sec=self._wake_max_backoff_sec,
            logger=self._logger,
        )

    def _wake_loop(self) -> None:
        """启动就绪立即唤醒一次（含退避重试中的 PRINTING 作业），之后周期巡检 Error/Offline/Paused 作业。"""
        # 稍等 0.15s 确保 accept 循环进入就绪态
        if self._stop_event.wait(0.15):
            return
        try:
            self.wake_offline_jobs(include_printing=True)
        except Exception:  # noqa: BLE001
            self._logger.exception("tcp_startup_wake_exception")

        while not self._stop_event.wait(5.0):
            try:
                self.wake_offline_jobs(include_printing=False)
            except Exception:  # noqa: BLE001
                self._logger.exception("tcp_periodic_wake_exception")

    def _listener_failed(self, srv: socket.socket, exc: Exception) -> None:
        # 只处理本次绑定，旧线程退出不能关闭新监听。
        with self._lock:
            if self._server_sock is not srv or self._stop_event.is_set():
                return
            self._server_sock = None
            self.is_listening = False
            self._clear_probe_locked()
            code = getattr(exc, "winerror", None) or getattr(exc, "errno", None) or type(exc).__name__
            self.listen_error = f"收单监听已停止（{code}），请核对系统队列和设备与设置"
        try:
            srv.close()
        except OSError:
            pass
        self._logger.error("tcp_listener_stopped code=%s", code)
        if self._on_status_error:
            self._on_status_error(self.listen_error)

    def _accept_loop(self, srv: socket.socket) -> None:
        try:
            self._serve(srv)
        except Exception as exc:
            self._listener_failed(srv, exc)
        finally:
            # An unexpected return must not leave an orphaned, apparently live socket.
            self._listener_failed(srv, RuntimeError("accept loop ended"))

    def _serve(self, srv: socket.socket) -> None:
        import select
        from . import vault
        from .receipt_order import for_store
        order = for_store(vault.active) if vault.active else None
        failures = 0
        while not self._stop_event.is_set():
            with self._client_slots:
                self._client_slots.wait_for(lambda: (
                    self._stop_event.is_set() or self._server_sock is not srv
                    or len(self._client_sockets) < self._client_limit))
                if self._stop_event.is_set() or self._server_sock is not srv:
                    return
            if not select.select([srv], [], [], .25)[0]:
                continue
            try:
                with self._lock:
                    if self._stop_event.is_set() or self._server_sock is not srv:
                        return
                    conn, addr = srv.accept()
                    self._confirmed = time.monotonic()
                    if self._probe and addr == self._probe[2]:
                        conn.close()
                        self._clear_probe_locked()
                        failures = 0
                        continue
                    self._client_sockets.add(conn)
            except socket.timeout:
                continue
            except OSError as exc:
                code = getattr(exc, "winerror", None) or exc.errno
                # 对端在接入前撤回、暂时无连接、系统调用中断都不代表监听失效。
                if code not in (10054, 10035, 10004) and (
                        code not in (10024, 10055) or failures >= 5):
                    raise
                failures = min(failures + 1, 5)
                self._logger.warning("tcp_accept_retry code=%s attempt=%s", code, failures)
                self._stop_event.wait(.05 * 2**(failures - 1))
                continue

            failures = 0
            with self._lock:
                self._conn_counter += 1
                cid = self._conn_counter
                ticket = order.reserve() if order else None
                t = None
                try:
                    t = threading.Thread(target=self._handle_client, args=(conn, addr, cid, ticket),
                                         name=f"TcpPrintConn-{cid}", daemon=True)
                    self._client_threads.add(t)
                    t.start()
                    continue
                except (RuntimeError, OSError):
                    self._client_threads.discard(t)
            # 当前连接已经交给应用。仅本次在接收线程同步落盘，不能丢弃或重复提交。
            self._logger.warning("tcp_thread_start_failed id=%s fallback=serial", cid)
            self._handle_client(conn, addr, cid, ticket)

    def _handle_client(self, conn: socket.socket, addr: tuple[str, int], conn_id: int,
                       ticket: int | None = None) -> None:
        t0 = time.monotonic()
        chunks: list[bytes] = []
        total_len = 0
        read_err = ""
        overflowed = False

        with self._lock:
            self._active_transfers += 1
        try:
            from . import vault
            if vault.active:
                from .receive18 import receive
                receive(self, conn, ticket)
                return
            conn.settimeout(self._client_timeout_sec)
            while not self._stop_event.is_set():
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    read_err = "recv_timeout"
                    break
                except ConnectionResetError as exc:
                    read_err = f"recv_reset:{exc.errno or 'rst'}"
                    break
                except OSError as exc:
                    read_err = f"recv_oserror:{exc.errno or exc}"
                    break
                if not data:
                    break
                total_len += len(data)
                if total_len > self._max_payload_bytes:
                    overflowed = True
                    read_err = "payload_too_large"
                    break
                chunks.append(data)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            cur_t = threading.current_thread()
            with self._lock:
                self._active_transfers = max(0, self._active_transfers - 1)
                self._client_sockets.discard(conn)
                self._client_threads.discard(cur_t)
                self._client_slots.notify()

        duration_ms = round((time.monotonic() - t0) * 1000.0, 1)
        raw = b"".join(chunks)

        # Windows Standard TCP/IP Port Monitor 探针或 JOB_CONTROL_RESTART 重连时会产生 0 字节连接，静默忽略
        if len(raw) == 0:
            self._logger.info(
                "tcp_empty_connection conn_id=%d peer_port=%d duration_ms=%.1f err=%s",
                conn_id,
                addr[1] if len(addr) >= 2 else 0,
                duration_ms,
                read_err or "eof",
            )
            return

        # 若对端在完整发完 XPS 后发 TCP RST（无优雅 FIN），仍以完整 ZIP/XPS 校验为准安全收单
        tolerable_reset = read_err.startswith("recv_reset:")
        if not overflowed and (not read_err or tolerable_reset) and _is_complete_xps_bytes(raw):
            dest = self._next_file_path(self.inbox_dir, "tcp_", ".xps")
            tmp_dest = dest.with_suffix(".tmp")
            try:
                tmp_dest.write_bytes(raw)
                tmp_dest.replace(dest)
            except OSError as exc:
                if tmp_dest.exists():
                    tmp_dest.unlink(missing_ok=True)
                self._logger.error(
                    "tcp_inbox_write_failed conn_id=%d bytes=%d dest=%s err=%s",
                    conn_id,
                    len(raw),
                    dest.name,
                    exc,
                )
                return

            self._logger.info(
                "tcp_xps_received conn_id=%d bytes=%d magic=%s saved=%s duration_ms=%.1f",
                conn_id,
                len(raw),
                raw[:8].hex(),
                dest.name,
                duration_ms,
            )
            if self._on_job_received is not None:
                try:
                    self._on_job_received(dest, f"TCP收单_{dest.stem}")
                except Exception:  # noqa: BLE001
                    self._logger.exception("tcp_on_job_received_exception conn_id=%d", conn_id)
            return

        # 非 XPS 字节流或断流残包：严禁丢弃或转发至真机，留档 logs/non_xps 并告警（超限流仅留前 1MB 样本防撑爆磁盘）
        reason = read_err or ("incomplete_xps" if raw.startswith(b"PK") else "non_xps_payload")
        archive_bytes = raw[: 1024 * 1024] if overflowed else raw
        archive_dest = self._next_file_path(self.non_xps_dir, "non_xps_", ".bin")
        tmp_archive = archive_dest.with_suffix(".tmp")
        saved_name = ""
        try:
            tmp_archive.write_bytes(archive_bytes)
            tmp_archive.replace(archive_dest)
            saved_name = archive_dest.name
        except OSError as exc:
            if tmp_archive.exists():
                tmp_archive.unlink(missing_ok=True)
            self._logger.error("tcp_non_xps_archive_failed conn_id=%d err=%s", conn_id, exc)

        self._logger.warning(
            "tcp_non_xps_received conn_id=%d bytes=%d magic=%s reason=%s archived=%s duration_ms=%.1f",
            conn_id,
            len(raw),
            raw[:8].hex(),
            reason,
            saved_name or "failed",
            duration_ms,
        )
        if self._on_non_xps_alert is not None:
            try:
                self._on_non_xps_alert(
                    f"本地 TCP 拦截通道收到非标准 XPS 字节流（{len(raw)} bytes，原因：{reason}），"
                    f"已安全留档至 logs/non_xps/{saved_name or 'archive'}，未转发至任何物理打印机。"
                )
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 假脱机作业收割器（SpoolHarvester：兼容旧版 NUL 与启动孤儿 .SPL 兜底补收）
# ---------------------------------------------------------------------------
class SpoolHarvester:
    """旧版 NUL 队列收割与升级过渡期专属 spool\\ 孤儿 .SPL 兜底扫描器。"""

    def __init__(
        self,
        inbox_dir: Path,
        fallback_spool_dir: Path | None = None,
        printer_name: str = VIRTUAL_PRINTER_NAME,
        *,
        log_dir: Path | None = None,
        on_retention_alert: Callable[[str], None] | None = None,
        auto_heal_retention: bool = True,
    ):
        self.inbox_dir = Path(inbox_dir).resolve()
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.fallback_spool_dir = Path(fallback_spool_dir).resolve() if fallback_spool_dir else None
        self.printer_name = printer_name
        self._on_retention_alert = on_retention_alert
        self._auto_heal_retention = bool(auto_heal_retention)

        self._processed_keys: set[tuple[int, str]] = set()
        self._skip_log_cache: dict[tuple[int, str], str] = {}
        self._orphan_seen: dict[str, tuple[int, int, int]] = {}
        self._orphan_hashes: set[str] = set()
        self._seq_counter = 0
        self._last_alert_ts: float = 0.0
        self._last_heal_err_ts: float = 0.0

        resolved_log_dir = Path(log_dir).resolve() if log_dir else (self.inbox_dir.parent / "logs")
        self.log_path = resolved_log_dir / "harvester.log"
        self._logger, self._log_handler = _build_harvester_logger(self.log_path, scope="harvester")

    def close(self) -> None:
        """关闭诊断日志文件句柄（Windows 测试清理与程序退出时调用）。"""
        if self._log_handler is not None:
            try:
                self._logger.removeHandler(self._log_handler)
                self._log_handler.close()
            except Exception:
                pass
            self._log_handler = None

    def reset(self) -> None:
        """重置已处理队列键与孤儿缓存（在虚拟打印机修复/重装或模式切换后调用）。"""
        self._processed_keys.clear()
        self._skip_log_cache.clear()
        self._orphan_seen.clear()
        self._logger.info("harvester_reset printer=%s", self.printer_name)

    def _log_skip_once(self, key: tuple[int, str], reason: str, detail: str) -> None:
        if self._skip_log_cache.get(key) != reason:
            self._skip_log_cache[key] = reason
            self._logger.info("job_skip job_id=%s reason=%s %s", key[0], reason, detail)

    def heal_retention_if_needed(self) -> tuple[bool, bool, str]:
        """检查并自愈旧版 NUL 队列的 KeepPrintedJobs 属性位。"""
        if not self._auto_heal_retention:
            return True, False, "disabled"
        ok, repaired, detail = ensure_keep_printed_jobs(self.printer_name)
        if repaired:
            self._logger.warning(
                "retention_healed printer=%s detail=%s", self.printer_name, detail
            )
            return True, True, detail
        if not ok:
            now = time.monotonic()
            if "open_admin_failed" in detail or "set_printer_failed" in detail or "verify_failed" in detail:
                attrs = get_printer_attributes(self.printer_name)
                if attrs is not None and not (attrs & PRINTER_ATTRIBUTE_KEEPPRINTEDJOBS):
                    if now - self._last_heal_err_ts >= 10.0:
                        self._last_heal_err_ts = now
                        self._logger.error(
                            "retention_heal_failed printer=%s attrs=0x%x detail=%s",
                            self.printer_name,
                            attrs,
                            detail,
                        )
                    if self._on_retention_alert is not None and (now - self._last_alert_ts >= 15.0):
                        self._last_alert_ts = now
                        try:
                            self._on_retention_alert(
                                "检测到外部程序关闭了旧版虚拟打印机的「保留打印作业」属性，建议点击「一键安装 / 修复」升级至本地 TCP 拦截通道彻底免疫。"
                            )
                        except Exception:
                            pass
        return ok, repaired, detail

    def _dedicated_spool_dirs(self) -> list[Path]:
        """仅返回本程序专属假脱机目录（绝不包含系统共享 System32\\spool\\PRINTERS 或全局 DefaultSpoolDirectory）。"""
        shared_spools: set[str] = set()
        for sp in (
            Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\spool\PRINTERS",
            get_system_default_spool_dir(),
        ):
            try:
                shared_spools.add(os.path.normcase(str(sp.resolve())))
            except OSError:
                shared_spools.add(os.path.normcase(str(sp)))
        dirs: list[Path] = []
        for d in (get_configured_spool_dir(self.printer_name), self.fallback_spool_dir):
            if d is None:
                continue
            try:
                rd = Path(d).resolve()
            except OSError:
                continue
            if os.path.normcase(str(rd)) in shared_spools:
                continue
            if rd not in dirs:
                dirs.append(rd)
        return dirs

    def _candidate_spool_files(self, job_id: int) -> list[Path]:
        dirs: list[Path] = []
        reg_dir = get_configured_spool_dir(self.printer_name)
        dirs.append(reg_dir)
        if self.fallback_spool_dir and self.fallback_spool_dir != reg_dir:
            dirs.append(self.fallback_spool_dir)
        for sp in (
            get_system_default_spool_dir(),
            Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\spool\PRINTERS",
        ):
            if sp not in dirs:
                dirs.append(sp)

        candidates: list[Path] = []
        names = [
            f"{job_id:05d}.SPL",
            f"FP{job_id:05d}.SPL",
            f"{job_id:05d}.spl",
            f"FP{job_id:05d}.spl",
            f"{job_id}.SPL",
        ]
        for d in dirs:
            for nm in names:
                candidates.append(d / nm)
        return candidates

    def _next_inbox_path(self, suffix: str = ".xps") -> Path:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        ext = suffix if suffix.startswith(".") else f".{suffix}"
        while True:
            self._seq_counter += 1
            candidate = self.inbox_dir / f"spl_{ts}_{self._seq_counter:03d}{ext}"
            if not candidate.exists():
                return candidate

    def scan_orphan_spl_files(
        self,
        *,
        active_job_ids: set[int] | None = None,
        min_stable_hits: int = 2,
    ) -> list[tuple[Path, str]]:
        """专属 spool 目录孤儿 .SPL 安全兜底扫描（兼容升级前历史残留作业）。"""
        runtime.require_formal()
        active_ids = active_job_ids or set()
        harvested: list[tuple[Path, str]] = []
        present_keys: set[str] = set()
        required_hits = max(1, int(min_stable_hits))

        for sdir in self._dedicated_spool_dirs():
            if not sdir.is_dir():
                continue
            try:
                entries = sorted(sdir.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for fpath in entries:
                if not fpath.is_file() or fpath.suffix.lower() != ".spl":
                    continue
                stem_digits = "".join(ch for ch in fpath.stem if ch.isdigit())
                if stem_digits and int(stem_digits) in active_ids:
                    continue
                key = str(fpath)
                present_keys.add(key)
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size < 128:
                    continue
                prev = self._orphan_seen.get(key)
                if prev is not None and prev[0] == st.st_size and prev[1] == st.st_mtime_ns:
                    hits = prev[2] + 1
                else:
                    hits = 1
                self._orphan_seen[key] = (st.st_size, st.st_mtime_ns, hits)
                if hits < required_hits:
                    continue

                try:
                    raw = read_file_shared(fpath)
                except OSError:
                    continue
                if not _is_complete_xps_bytes(raw):
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                if digest in self._orphan_hashes:
                    continue

                dest = self._next_inbox_path(suffix=".xps")
                tmp_dest = dest.with_suffix(".tmp")
                try:
                    tmp_dest.write_bytes(raw)
                    tmp_dest.replace(dest)
                except OSError as exc:
                    if tmp_dest.exists():
                        tmp_dest.unlink(missing_ok=True)
                    self._logger.error(
                        "orphan_write_failed spl=%s err=%s", fpath.name, exc
                    )
                    continue

                self._orphan_hashes.add(digest)
                self._orphan_seen.pop(key, None)
                self._logger.info(
                    "orphan_harvested spl=%s size=%d magic=%s saved=%s",
                    fpath.name,
                    len(raw),
                    raw[:8].hex(),
                    dest.name,
                )
                try:
                    fpath.unlink(missing_ok=True)
                    shd = fpath.with_suffix(".SHD")
                    if shd.is_file():
                        shd.unlink(missing_ok=True)
                except OSError:
                    pass
                harvested.append((dest, f"孤儿补收_{fpath.stem}"))

        for stale in list(self._orphan_seen.keys()):
            if stale not in present_keys:
                self._orphan_seen.pop(stale, None)
        return harvested

    def poll_once(self) -> list[tuple[Path, str]]:
        """执行一次旧版队列收割与孤儿 .SPL 扫描（TCP 模式下仅作旧版/孤儿兼容兜底）。"""
        runtime.require_formal()
        if self._auto_heal_retention:
            try:
                self.heal_retention_if_needed()
            except Exception as exc:  # noqa: BLE001
                self._logger.debug("heal_retention_exception err=%s", exc)

        try:
            jobs = list_queue_jobs(self.printer_name)
        except OSError as exc:
            self._logger.debug("list_queue_jobs_oserror printer=%s err=%s", self.printer_name, exc)
            return self.scan_orphan_spl_files(active_job_ids=set())

        harvested: list[tuple[Path, str]] = []
        active_job_ids: set[int] = set()
        has_in_progress = False

        for job in jobs:
            active_job_ids.add(job.job_id)
            key = (job.job_id, job.submitted_key)
            if key in self._processed_keys:
                del_ok = delete_queue_job(self.printer_name, job.job_id)
                self._logger.info(
                    "job_retry_delete job_id=%d status=0x%x delete_ok=%s",
                    job.job_id,
                    job.status,
                    del_ok,
                )
                continue
            if job.status & JOB_STATUS_DELETED:
                self._log_skip_once(key, "deleted", f"status=0x{job.status:x} datatype={job.datatype}")
                continue
            if (job.status & JOB_STATUS_SPOOLING) or (job.status & JOB_STATUS_PRINTING):
                has_in_progress = True
                self._log_skip_once(
                    key,
                    "spooling_or_printing",
                    f"status=0x{job.status:x} datatype={job.datatype} pages={job.total_pages}",
                )
                continue

            spl_path = None
            for cand in self._candidate_spool_files(job.job_id):
                if cand.is_file():
                    spl_path = cand
                    break
            if spl_path is None:
                self._log_skip_once(
                    key,
                    "no_spl_found",
                    f"status=0x{job.status:x} datatype={job.datatype} pages={job.total_pages}",
                )
                continue

            try:
                raw = read_file_shared(spl_path)
            except OSError as exc:
                self._log_skip_once(key, "read_failed", f"spl={spl_path.name} err={exc}")
                continue
            if not raw:
                self._log_skip_once(key, "empty_spl", f"spl={spl_path.name}")
                continue

            suffix, reason = _classify_spool_payload(raw, job.datatype, job.status)
            if suffix is None:
                self._log_skip_once(
                    key,
                    reason,
                    f"status=0x{job.status:x} datatype={job.datatype} spl={spl_path.name} "
                    f"size={len(raw)} magic={raw[:8].hex()}",
                )
                continue

            dest = self._next_inbox_path(suffix=suffix)
            tmp_dest = dest.with_suffix(".tmp")
            try:
                tmp_dest.write_bytes(raw)
                tmp_dest.replace(dest)
            except OSError as exc:
                if tmp_dest.exists():
                    tmp_dest.unlink(missing_ok=True)
                self._logger.error(
                    "inbox_write_failed job_id=%d dest=%s err=%s", job.job_id, dest.name, exc
                )
                continue

            self._processed_keys.add(key)
            self._skip_log_cache.pop(key, None)
            del_ok = delete_queue_job(self.printer_name, job.job_id)
            self._logger.info(
                "job_harvested job_id=%d status=0x%x datatype=%s pages=%d spl=%s size=%d "
                "magic=%s kind=%s saved=%s delete_ok=%s",
                job.job_id,
                job.status,
                job.datatype,
                job.total_pages,
                spl_path.name,
                len(raw),
                raw[:8].hex(),
                reason,
                dest.name,
                del_ok,
            )
            harvested.append((dest, job.document or dest.stem))

        if not has_in_progress:
            harvested.extend(self.scan_orphan_spl_files(active_job_ids=active_job_ids))

        return harvested

    def watch_loop(
        self,
        stop_event: threading.Event,
        on_harvested: Callable[[Path, str], None],
        *,
        poll_interval: float = 0.3,
    ) -> None:
        """事件驱动 + 轮询循环（供旧版 NUL 队列兼容收割使用）。"""
        runtime.require_formal()
        wait_ms = max(50, int(poll_interval * 1000))
        watch_flags = (
            PRINTER_CHANGE_SET_PRINTER
            | PRINTER_CHANGE_ADD_JOB
            | PRINTER_CHANGE_SET_JOB
            | PRINTER_CHANGE_WRITE_JOB
        )
        self._logger.info(
            "watch_loop_started printer=%s poll_interval=%.2fs inbox=%s",
            self.printer_name,
            poll_interval,
            self.inbox_dir,
        )

        h_printer = None
        h_change = None

        def _close_watch_handles() -> None:
            nonlocal h_printer, h_change
            if h_change is not None:
                try:
                    _api().FindClosePrinterChangeNotification(h_change)
                except Exception:
                    pass
                h_change = None
            if h_printer is not None:
                try:
                    _api().ClosePrinter(h_printer)
                except Exception:
                    pass
                h_printer = None

        try:
            while not stop_event.is_set():
                if h_change is None:
                    try:
                        h_printer = _open_printer(self.printer_name, administer=False)
                        chg = _api().FindFirstPrinterChangeNotification(h_printer, watch_flags, 0, None)
                        if chg and chg != INVALID_HANDLE_VALUE:
                            h_change = chg
                            self._logger.info("change_notification_attached printer=%s", self.printer_name)
                        else:
                            _close_watch_handles()
                    except OSError:
                        _close_watch_handles()

                try:
                    items = self.poll_once()
                    for inbox_path, doc_name in items:
                        on_harvested(inbox_path, doc_name)
                except Exception:  # noqa: BLE001
                    self._logger.exception("poll_once_unhandled_exception")

                if stop_event.is_set():
                    break

                if h_change is not None:
                    try:
                        w = _kernel32_api().WaitForSingleObject(h_change, wait_ms)
                        if w == WAIT_OBJECT_0:
                            changed = DWORD(0)
                            ok = _api().FindNextPrinterChangeNotification(
                                h_change, ctypes.byref(changed), None, None
                            )
                            if not ok:
                                self._logger.warning(
                                    "change_notification_reset winerr=%d", ctypes.get_last_error()
                                )
                                _close_watch_handles()
                            elif changed.value & PRINTER_CHANGE_SET_PRINTER:
                                self.heal_retention_if_needed()
                        elif w != WAIT_TIMEOUT:
                            self._logger.warning("wait_object_abnormal code=0x%x", w)
                            _close_watch_handles()
                    except Exception:  # noqa: BLE001
                        self._logger.exception("change_notification_wait_exception")
                        _close_watch_handles()
                        stop_event.wait(poll_interval)
                else:
                    stop_event.wait(poll_interval)
        finally:
            _close_watch_handles()
            self._logger.info("watch_loop_stopped printer=%s", self.printer_name)


def harvest_completed_jobs(
    inbox_dir: Path,
    fallback_spool_dir: Path | None = None,
    printer_name: str = VIRTUAL_PRINTER_NAME,
    *,
    log_dir: Path | None = None,
) -> list[tuple[Path, str]]:
    """一次性收割历史假脱机/孤儿作业的便捷入口（供 AsyncJobManager 默认分支调用）。"""
    runtime.require_formal()
    harvester = SpoolHarvester(
        inbox_dir=inbox_dir,
        fallback_spool_dir=fallback_spool_dir,
        printer_name=printer_name,
        log_dir=log_dir,
        auto_heal_retention=False,
    )
    try:
        return harvester.poll_once()
    finally:
        harvester.close()
