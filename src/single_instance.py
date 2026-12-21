"""Windows 单实例互斥锁 + 命名管道跨进程唤醒（同目录防双开争抢 19000 端口，二次双击秒唤托盘主窗）。"""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Sequence

ERROR_ALREADY_EXISTS = 183
ERROR_PIPE_CONNECTED = 535
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3


def _base_dir_digest(app_base_dir: str | Path) -> str:
    normalized = str(Path(app_base_dir).resolve()).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def make_instance_mutex_name(app_base_dir: str | Path) -> str:
    """根据规范化后的应用根目录生成 Local\\ 命名互斥量名称。"""
    return f"Local\\ShunDanIndependent061_{_base_dir_digest(app_base_dir)}"


def make_instance_pipe_name(app_base_dir: str | Path) -> str:
    """根据规范化后的应用根目录生成 Windows 命名管道名称（供二次双击唤醒主窗）。"""
    return rf"\\.\pipe\ShunDanIndependent061_IPC_{_base_dir_digest(app_base_dir)}"


def _get_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.ConnectNamedPipe.restype = wintypes.BOOL
    k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    k32.DisconnectNamedPipe.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    k32.FlushFileBuffers.restype = wintypes.BOOL
    k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    k32.WaitNamedPipeW.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    return k32


class SingleInstanceGuard:
    """进程级单实例互斥锁。不同便携目录互不干扰，同一目录禁止双开。"""

    def __init__(self, app_base_dir: str | Path, *, mutex_name: str | None = None):
        self.app_base_dir = Path(app_base_dir).resolve()
        self.mutex_name = mutex_name or make_instance_mutex_name(self.app_base_dir)
        self.pipe_name = make_instance_pipe_name(self.app_base_dir)
        self._handle: int | None = None
        self._acquired: bool = False
        self._kernel32 = _get_kernel32() if sys.platform == "win32" else None

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        """尝试获取单实例锁。首次运行返回 True；同目录已有实例运行时返回 False。"""
        if self._acquired:
            return True
        if sys.platform != "win32" or self._kernel32 is None:
            self._acquired = True
            return True

        ctypes.set_last_error(0)
        handle = self._kernel32.CreateMutexW(None, True, self.mutex_name)
        last_err = ctypes.get_last_error()
        if not handle:
            raise OSError(last_err, f"CreateMutexW 失败: {self.mutex_name}")

        if last_err == ERROR_ALREADY_EXISTS:
            # 必须立即关闭打开的重复句柄，避免副实例持有内核对象
            self._kernel32.CloseHandle(handle)
            self._handle = None
            self._acquired = False
            return False

        self._handle = int(handle)
        self._acquired = True
        return True

    def release(self) -> None:
        """释放并关闭互斥量句柄（可重复安全调用）。"""
        if self._handle is not None and self._kernel32 is not None:
            try:
                if self._acquired:
                    self._kernel32.ReleaseMutex(wintypes.HANDLE(self._handle))
            finally:
                self._kernel32.CloseHandle(wintypes.HANDLE(self._handle))
                self._handle = None
        self._acquired = False

    def __enter__(self) -> "SingleInstanceGuard":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def notify_existing_instance(
    app_base_dir: str | Path,
    *,
    files: Sequence[str] = (),
    timeout_ms: int = 1500,
    pipe_name: str | None = None,
) -> bool:
    """向同目录已运行的主实例发送唤醒指令（并可附带待导入文件路径），收到 OK 返回 True。"""
    if sys.platform != "win32":
        return False
    k32 = _get_kernel32()
    target_pipe = pipe_name or make_instance_pipe_name(app_base_dir)

    # 先等待管道可用（处理主实例刚好在两次 Connect 之间轮转的毫秒窗口）
    k32.WaitNamedPipeW(target_pipe, max(200, int(timeout_ms)))
    h = k32.CreateFileW(
        target_pipe,
        GENERIC_READ | GENERIC_WRITE,
        0,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if not h or h == INVALID_HANDLE_VALUE:
        return False

    try:
        payload = json.dumps(
            {"action": "activate", "files": [str(f) for f in files if str(f).strip()]},
            ensure_ascii=False,
        ).encode("utf-8")
        written = wintypes.DWORD(0)
        ok = k32.WriteFile(h, payload, len(payload), ctypes.byref(written), None)
        if not ok or written.value == 0:
            return False
        k32.FlushFileBuffers(h)

        buf = ctypes.create_string_buffer(256)
        read_n = wintypes.DWORD(0)
        if k32.ReadFile(h, buf, len(buf), ctypes.byref(read_n), None) and read_n.value > 0:
            reply = buf.raw[: read_n.value].decode("utf-8", errors="ignore").strip()
            return reply == "OK"
        return False
    finally:
        k32.CloseHandle(h)


class SingleInstanceWakeServer:
    """主实例 Windows 命名管道唤醒监听服务（零 QtNetwork 依赖，退出秒释放）。"""

    def __init__(
        self,
        app_base_dir: str | Path,
        on_activate: Callable[[list[str]], None],
        *,
        pipe_name: str | None = None,
    ):
        self.app_base_dir = Path(app_base_dir).resolve()
        self.pipe_name = pipe_name or make_instance_pipe_name(self.app_base_dir)
        self._on_activate = on_activate
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._kernel32 = _get_kernel32() if sys.platform == "win32" else None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if sys.platform != "win32" or self._kernel32 is None:
            return False
        if self.is_running:
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._serve_loop,
            name="SingleInstanceWakeServer",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        if sys.platform == "win32" and self._kernel32 is not None and self.is_running:
            # 发起一次自连以立即唤醒阻塞在 ConnectNamedPipe 的服务线程
            try:
                h = self._kernel32.CreateFileW(
                    self.pipe_name,
                    GENERIC_READ | GENERIC_WRITE,
                    0,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )
                if h and h != INVALID_HANDLE_VALUE:
                    try:
                        stop_msg = b'{"action":"shutdown"}'
                        written = wintypes.DWORD(0)
                        self._kernel32.WriteFile(h, stop_msg, len(stop_msg), ctypes.byref(written), None)
                    finally:
                        self._kernel32.CloseHandle(h)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _serve_loop(self) -> None:
        k32 = self._kernel32
        if k32 is None:
            return
        while not self._stop_event.is_set():
            h_pipe = k32.CreateNamedPipeW(
                self.pipe_name,
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                4096,
                4096,
                1000,
                None,
            )
            if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
                if self._stop_event.wait(0.2):
                    break
                continue

            try:
                ctypes.set_last_error(0)
                connected = k32.ConnectNamedPipe(h_pipe, None)
                if not connected and ctypes.get_last_error() != ERROR_PIPE_CONNECTED:
                    continue
                if self._stop_event.is_set():
                    break

                buf = ctypes.create_string_buffer(4096)
                read_n = wintypes.DWORD(0)
                if k32.ReadFile(h_pipe, buf, len(buf), ctypes.byref(read_n), None) and read_n.value > 0:
                    raw_msg = buf.raw[: read_n.value].decode("utf-8", errors="ignore").strip()
                    action = "activate"
                    files: list[str] = []
                    try:
                        parsed = json.loads(raw_msg)
                        if isinstance(parsed, dict):
                            action = str(parsed.get("action") or "activate")
                            raw_files = parsed.get("files") or []
                            if isinstance(raw_files, list):
                                files = [str(x) for x in raw_files if str(x).strip()]
                    except ValueError:
                        pass

                    if action == "shutdown":
                        break

                    ack = b"OK"
                    written = wintypes.DWORD(0)
                    k32.WriteFile(h_pipe, ack, len(ack), ctypes.byref(written), None)
                    k32.FlushFileBuffers(h_pipe)

                    if action == "activate" and not self._stop_event.is_set():
                        try:
                            self._on_activate(files)
                        except Exception:
                            pass
            finally:
                try:
                    k32.DisconnectNamedPipe(h_pipe)
                except Exception:
                    pass
                k32.CloseHandle(h_pipe)
