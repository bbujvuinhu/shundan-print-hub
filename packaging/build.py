"""Produce one Windows x64 bundle in a fresh directory. Never modify a running install."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import uuid

from prepare_ocr import stage
from runtime_check import check_environment, read_gui, stage_gui


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--qt-gui", type=Path, default=os.environ.get("SHUNDAN_QT_GUI"),
                        help="Approved Qt6Gui.dll for the desktop package")
    options = parser.parse_args()
    if not options.qt_gui:
        parser.error("Pass --qt-gui or set SHUNDAN_QT_GUI (see CONTRIBUTING.md)")
    gui = read_gui(options.qt_gui)
    if sys.platform != "win32" or struct.calcsize("P") != 8 or sys.version_info[:2] != (3, 11):
        raise SystemExit("请使用 Windows x64 与 Python 3.11 x64。")
    version = runpy.run_path(str(root / "src/__init__.py"))["__version__"]
    folder = (options.output or root / "release_pkg" / (version + "-" + uuid.uuid4().hex[:8])).resolve()
    folder.mkdir(parents=True, exist_ok=False)
    tmp = folder / "temp"
    tmp.mkdir()
    os.environ.update(TEMP=str(tmp), TMP=str(tmp), PYINSTALLER_CONFIG_DIR=str(folder / "pyi-cache"),
                      PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    check_environment("main")
    pack = stage(folder / "dependency", options.archive)
    dist = folder / "dist"
    subprocess.run([sys.executable, "-B", "-m", "PyInstaller", "--noconfirm",
                    "--distpath", str(dist), "--workpath", str(folder / "obj"),
                    "顺单聚合打印台.spec"], cwd=root, check=True)
    stage_gui(dist / "顺单打印工作台", gui)
    subprocess.run([sys.executable, "-B", "packaging/release18.py", str(dist), str(pack)],
                   cwd=root, check=True)
    print(dist / f"shundan-{version}-x64.exe")


if __name__ == "__main__":
    main()
