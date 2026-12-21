"""Windows 用户级开机自启动管理（HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run）。

安全约束：
- 仅操作当前登录用户 HKCU 下的专属键名 ShunDanAggregator，无需管理员提权，不影响其他程序；
- 配合 --minimized 启动参数静默常驻系统托盘守候本地 TCP 19000 通道，彻底杜绝开机后漏收面单。
"""

from __future__ import annotations

from . import runtime

import sys
from pathlib import Path

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "ShunDanAggregator"


def build_autostart_command(
    exe_path: str | Path | None = None,
    *,
    minimized: bool = True,
) -> str:
    """构造 Windows Run 启动命令行（打包版直指 .exe，源码版使用 pythonw/python main.py）。"""
    flag = " --minimized" if minimized else ""
    if exe_path is not None:
        p = Path(exe_path).resolve()
        return f'"{p}"{flag}'
    if getattr(sys, "frozen", False):
        p = Path(sys.executable).resolve()
        return f'"{p}"{flag}'
    # 源码开发模式：优先使用 pythonw.exe 避免弹出黑框
    py_exe = Path(sys.executable).resolve()
    pyw = py_exe.with_name("pythonw.exe")
    launcher = pyw if pyw.is_file() else py_exe
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    return f'"{launcher}" "{main_py}"{flag}'


def get_autostart_enabled(
    *,
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_subkey: str = AUTOSTART_REG_PATH,
) -> bool:
    """查询当前用户是否已开启开机自启动。"""
    if sys.platform != "win32" or winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return bool(str(val or "").strip())
    except OSError:
        return False


def get_autostart_command(
    *,
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_subkey: str = AUTOSTART_REG_PATH,
) -> str:
    """读取注册表中已保存的自启动命令行（未启用返回空串）。"""
    if sys.platform != "win32" or winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val or "").strip()
    except OSError:
        return ""


def set_autostart_enabled(
    enabled: bool,
    *,
    exe_path: str | Path | None = None,
    minimized: bool = True,
    value_name: str = AUTOSTART_VALUE_NAME,
    reg_subkey: str = AUTOSTART_REG_PATH,
) -> tuple[bool, str]:
    """开启或关闭当前用户级开机自启动（支持 --minimized 静默进托盘）。"""
    runtime.require_formal()
    if sys.platform != "win32" or winreg is None:
        return False, "仅 Windows 支持开机自启动配置"

    try:
        if enabled:
            cmd = build_autostart_command(exe_path, minimized=minimized)
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            return True, f"已开启开机自启动（最小化到托盘）：{cmd}"
        else:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_SET_VALUE
                ) as key:
                    winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
            return True, "已关闭开机自启动"
    except OSError as exc:
        return False, f"写入注册表失败: {exc}"
