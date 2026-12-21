"""Single production entry. Guarded acceptance uses the same encrypted workspace."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys

from src import APP_DISPLAY_NAME, runtime, vault
from src.paths import configure_runtime_temp_dir


def launch():
    isolated = os.environ.get("SHUNDAN_ISOLATED_SMOKE_TEST") == "1"
    try:
        if isolated:
            from src.isolated_guard import enable
            enable()
            base = runtime.local(os.environ["JUHE_BASE_DIR"])
            os.environ["LOCALAPPDATA"] = str(base / "用户")
        for name in ("DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "JUHE_TCP_PORT", "SHUNDAN_OCR_PACK_DIR"):
            os.environ.pop(name, None)
        from src.updates import Client, forward
        vault.exclusive()
        updates = Client()
        redirected = forward(updates, isolated)
        if redirected is not None:
            return redirected
        runtime._root = vault.start(locked=True)
        from src.protection import lock_directory
        lock_directory()
        runtime._formal = True
        runtime.check_owned(runtime.root(), "formal")
        configure_runtime_temp_dir()
        from src.receive18 import recover
        runtime.interrupted = recover()
        from src.app import main
        return main([])
    except Exception as exc:
        if isolated:
            Path(os.environ["JUHE_BASE_DIR"], "fault.txt").write_text(str(exc), "utf8")
        else:
            ctypes.windll.user32.MessageBoxW(None, f"启动未完成，未切换到其他库。\n{exc}\n"
                "请检查原磁盘、用户权限与组件，保留原目录后重试。", APP_DISPLAY_NAME, 0x30)
        return 2


if __name__ == "__main__":
    sys.exit(launch())
