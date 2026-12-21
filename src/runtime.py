"""进程级权限与数据目录。默认无业务副作用，正式权限只在显式启动的独立进程内有效。"""
from __future__ import annotations

import ctypes
import os
import socket
import stat
import struct
import sys
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path

from . import APP_NAME, __version__

TRIAL = f"AI试用数据-v{__version__}"
LIVE = f"正式数据-v{__version__}"
MARK = ".shundan-mode"
PORT = 19000
_root: Path | None = None
_formal = False
_reservation: socket.socket | None = None


def formal() -> bool:
    return _formal


def require_formal():
    if not formal():
        raise PermissionError("安全试用禁止收单、打印和登记发货。可预览或导出文件。")


def root():
    return _root


def local(path: Path | str, *, tree=False) -> Path:
    """拒绝别名、Win32 截尾/流、硬链接和沿途的重解析点，包括失效的联接。"""
    path = Path(path)
    if (not path.is_absolute() or (os.name == "nt" and (len(path.drive) != 2 or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3))
            or any(s in (".", "..") or s.endswith((" ", ".")) or ":" in s or "~" in s
                   or Path(s).is_reserved() for s in path.parts[1:])):
        raise ValueError(f"请选择本地固定盘普通绝对路径，不能使用路径别名：{path}")

    def inspect(p):
        st = p.lstat()
        if (getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or stat.S_ISLNK(st.st_mode) or (not stat.S_ISDIR(st.st_mode) and st.st_nlink != 1)):
            raise ValueError(f"发现联接、软链接或硬链接，未写入：{p}")

    for item in (*reversed(path.parents), path):
        try:
            inspect(item)
        except FileNotFoundError:
            break
    if path.resolve() != path:
        raise ValueError(f"目录归属不明，已停止：{path}")
    if tree and path.is_dir():
        def check(folder):
            for child in folder.iterdir():
                inspect(child)
                if child.is_dir():
                    check(child)
        check(path)
    return path


def distinct(*paths):
    for i, a in enumerate(paths):
        for b in paths[:i]:
            if a.is_relative_to(b) or b.is_relative_to(a):
                raise ValueError(f"目录重叠，请分开选择：{a} 和 {b}")


def marker(path, mode):
    # Storage compatibility is independent of the launcher patch number.
    version = __version__
    if mode == "formal" and path.name == "xps专用目录":
        version = "0.2"  # Public storage generation, independent of patch releases.
    return f"ShunDan {version} {mode}\n{os.path.normcase(str(path))}"


def check_owned(path, mode):
    path = local(path, tree=True)
    for parent in path.parents:
        if (parent / MARK).exists() or (parent / "data/history.sqlite").exists():
            raise ValueError("数据目录不能嵌套在其他版本或现有数据目录中")
    tag = path / MARK
    if path.exists() and any(path.iterdir()):
        if not tag.is_file() or tag.read_text("utf-8") != marker(path, mode):
            raise ValueError(f"目录有其他数据或版本标记不符，请换用新的空目录：{path}")
    return path


def claim(path, mode):
    path = check_owned(path, mode)
    path.mkdir(parents=True, exist_ok=True)
    tag = path / MARK
    if not tag.exists():
        with tag.open("x", encoding="utf-8") as f:
            f.write(marker(path, mode))
    return check_owned(path, mode)


@dataclass(frozen=True)
class Ownership:
    listeners: tuple[tuple[int, str], ...] = ()
    others: tuple[tuple[int, str], ...] = ()
    unknown: bool = False

    @property
    def blocked(self):
        return bool(self.listeners or self.others or self.unknown)

    @property
    def summary(self):
        if self.listeners:
            return "19000 已占用 · " + "、".join(f"PID {pid}" for pid, _ in self.listeners)
        if self.unknown:
            return "19000 归属未确定"
        return "19000 空闲" + (" · 检出其他顺单" if self.others else "")

    @property
    def detail(self):
        lines = [self.summary]
        for kind, group in (("监听", self.listeners), ("其他顺单实例", self.others)):
            lines.extend(f"{kind} PID {pid}　{exe or '权限不足，无法确认程序'}" for pid, exe in group)
        if self.unknown:
            lines.append("进程或端口信息不完整，禁止切换。请核实权限后重试。")
        return "\n".join(lines)


def _ports():
    # OWNER_PID_LISTENER。仅查内核表，不连接、试绑或发送任何探测请求。
    fn = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    owners = set()
    for family, size, offset in ((socket.AF_INET, 24, 8), (socket.AF_INET6, 56, 20)):
        length = wt.DWORD()
        for _ in range(4):
            buf = ctypes.create_string_buffer(length.value) if length.value else None
            rc = fn(buf, ctypes.byref(length), False, family, 3, 0)
            if rc == 122:
                continue
            if rc or not buf:
                raise OSError(rc)
            for i in range(struct.unpack_from("I", buf)[0]):
                pos = 4 + i * size
                if struct.unpack_from("!H", buf, pos + offset)[0] == PORT:
                    owners.add(struct.unpack_from("I", buf, pos + size - 4)[0])
            break
        else:
            raise OSError("端口表正在变化")
    return owners


def _instances():
    class Entry(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
                    ("parent", wt.DWORD), ("pri", wt.LONG), ("flags", wt.DWORD),
                    ("exe", wt.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snapshot = wt.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))
    if snapshot.value == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    found = set()
    try:
        e = Entry()
        e.size = ctypes.sizeof(e)
        ok = kernel.Process32FirstW(snapshot, ctypes.byref(e))
        while ok:
            if "顺单聚合打印台" in e.exe or "顺单 AI 研究版" in e.exe or e.exe == APP_NAME + ".exe" or "shundan-print-hub" in e.exe.lower():
                found.add(e.pid)
            ok = kernel.Process32NextW(snapshot, ctypes.byref(e))
        if ctypes.get_last_error() != 18:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _image(pid):
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wt.HANDLE
    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    if not handle.value:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = wt.DWORD(len(buf))
        return buf.value if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(n)) else ""
    finally:
        kernel.CloseHandle(handle)


def inspect_owner():
    if getattr(sys, "_shundan_guard",False):
        return Ownership(unknown=True)
    listeners, others = [], []
    try:
        ports = _ports()
        for pid in sorted(ports):
            listeners.append((pid, _image(pid)))
        for pid in sorted(_instances() - ports - {os.getpid()}):
            path = _image(pid)
            if not path or Path(path) != Path(sys.executable):
                others.append((pid, path))
        return Ownership(tuple(listeners), tuple(others), any(not x[1] for x in listeners + others))
    except Exception:
        return Ownership(tuple(listeners), tuple(others), True)


def require_free():
    status = inspect_owner()
    if status.blocked:
        raise PermissionError(status.detail + "\n请保留原程序，暂停切换。")


def reserve():
    require_free()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", PORT))
        return sock
    except Exception:
        sock.close()
        raise


def take_reservation():
    global _reservation
    require_formal()
    sock, _reservation = _reservation, None
    return sock


def prepare(app_dir: Path, trial_dir: Path, request: str | None, confirm):
    global _root, _formal, _reservation
    if _root:
        raise RuntimeError("运行模式已经确定")
    if request is None:
        _root = claim(trial_dir, "trial")
        return
    if os.environ.get("SHUNDAN_ISOLATED_SMOKE_TEST") == "1":
        raise PermissionError("隔离自测不能授权正式运行")
    require_free()
    candidate = local(request, tree=True)
    distinct(candidate, local(trial_dir))
    migrated = candidate != app_dir / LIVE
    if migrated:
        from .upgrade import check_activation
        check_activation(candidate)
    else:
        check_owned(candidate, "formal")
    if not confirm(candidate):
        raise SystemExit(0)
    # 确认后重新查归属，再原子地独占端口。此时仍未 listen、打开业务库或扫描队列。
    sock = reserve()
    try:
        if migrated:
            check_activation(candidate, activate=True)
        _root = claim(candidate, "formal")
        _reservation = sock
        _formal = True
    except Exception:
        sock.close()
        raise
