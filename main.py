"""顺单聚合打印台启动入口（最早期重定向 TEMP/TMP 至数据盘，确保零 C 盘临时写入）。"""

from __future__ import annotations

import sys

from src.paths import configure_runtime_temp_dir

# 在导入 Qt 及任何业务模块前，将进程 TEMP/TMP 与 tempfile.tempdir 重定向至当前数据根目录\tmp
configure_runtime_temp_dir()

from src.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
