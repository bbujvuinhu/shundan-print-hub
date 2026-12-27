# -*- mode: python ; coding: utf-8 -*-
"""顺单聚合打印台PyInstaller Windows x64 目录打包配置。"""

from __future__ import annotations

import importlib.util
import os
import sys
from runpy import run_path
from pathlib import Path

from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).resolve()
base = Path(sys.base_prefix)
windows = Path(os.environ["SystemRoot"])
os.environ["PATH"] = os.pathsep.join(map(str, (
    base / "DLLs", base, Path(sys.executable).parent, windows / "System32", windows,
)))
app_info = run_path(str(ROOT / "src" / "__init__.py"))
app_name = app_info["APP_NAME"]
app_display_name = app_info["APP_DISPLAY_NAME"]
version_parts = tuple(int(part) for part in app_info["__version__"].split("."))
file_version = (version_parts + (0, 0, 0, 0))[:4]
file_version_text = ".".join(str(part) for part in file_version)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=file_version, prodvers=file_version, OS=0x40004, fileType=0x1),
    kids=[
        StringFileInfo([StringTable("080404B0", [
            StringStruct("FileDescription", app_display_name),
            StringStruct("FileVersion", file_version_text),
            StringStruct("OriginalFilename", f"{app_name}.exe"),
            StringStruct("ProductName", app_display_name),
            StringStruct("ProductVersion", file_version_text),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
    ],
)

# ---------------------------------------------------------------------------
# 1. 内嵌只读静态资源 + 首次运行可释放的默认外部配置/规则模板
# ---------------------------------------------------------------------------
public_files = run_path(str(ROOT / "packaging" / "public_files.py"))
datas = list(public_files["assets"](ROOT))

# ---------------------------------------------------------------------------
# 2. 动态收集 zxing-cpp 与 PySide6 QtSvg 插件（杜绝单文件丢失 SVG 勾选/箭头图标）
# ---------------------------------------------------------------------------
# Resolve same-name native libraries from the verified interpreter only.
binaries: list[tuple[str, str]] = [
    (str(base / "DLLs" / name), ".")
    for name in ("libcrypto-3-x64.dll", "libssl-3-x64.dll", "libexpat.dll", "sqlite3.dll")
]
binaries += [(str(base / name), ".") for name in ("vcruntime140.dll", "vcruntime140_1.dll")]
qt_dir = Path(importlib.util.find_spec("PySide6").origin).parent
binaries += [(str(qt_dir / name), ".") for name in ("MSVCP140.dll", "MSVCP140_1.dll", "MSVCP140_2.dll")]
hiddenimports: list[str] = [
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "zxingcpp.zxingcpp",
    "openpyxl",
]

z_datas, z_bins, z_hidden = collect_all("zxingcpp")
datas += z_datas
binaries += z_bins
hiddenimports += z_hidden

# zxing_cpp.libs 外部运行库
zxing_spec = importlib.util.find_spec("zxingcpp")
if zxing_spec and zxing_spec.origin:
    site_packages = Path(zxing_spec.origin).resolve().parent.parent
    zxing_libs_dir = site_packages / "zxing_cpp.libs"
    if zxing_libs_dir.is_dir():
        for dll in sorted(zxing_libs_dir.glob("*")):
            if dll.is_file():
                binaries.append((str(dll), "zxing_cpp.libs"))

# 显式纳入 PySide6 QtSvg 运行库与 imageformats/qsvg.dll、iconengines/qsvgicon.dll
pyside_spec = importlib.util.find_spec("PySide6")
if pyside_spec and pyside_spec.origin:
    pyside_dir = Path(pyside_spec.origin).resolve().parent
    qsvg_img = pyside_dir / "plugins" / "imageformats" / "qsvg.dll"
    qsvg_ico = pyside_dir / "plugins" / "iconengines" / "qsvgicon.dll"
    if qsvg_img.is_file():
        binaries.append((str(qsvg_img), "PySide6/plugins/imageformats"))
    if qsvg_ico.is_file():
        binaries.append((str(qsvg_ico), "PySide6/plugins/iconengines"))
    for qt_dll in ("Qt6Svg.dll", "Qt6SvgWidgets.dll"):
        dll_p = pyside_dir / qt_dll
        if dll_p.is_file():
            binaries.append((str(dll_p), "PySide6"))

# ---------------------------------------------------------------------------
# 3. 排除无用重型依赖，控制单文件体积
# ---------------------------------------------------------------------------
excludes: list[str] = [
    "PIL.ImageMath",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "numpy",
    "scipy",
    "cv2",
    "onnxruntime",
    "playwright",
    "selenium",
    "frida",
    "pytest",
    "_pytest",
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSql",
    "PySide6.QtCharts",
    "PySide6.QtPdfWidgets",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtPositioning",
    "PySide6.QtRemoteObjects",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtWebSockets",
    "PySide6.QtNetwork",
]

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(ROOT / "packaging/qt_fonts.py")],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# A physical keyboard and native Windows IMEs are supported. Qt's separate
# virtual-keyboard plugin and its QML runtime are not used by this desktop UI.
def bundled(entry):
    path = entry[0].replace(chr(92), "/").lower()
    return not any(token in path for token in ("qtvirtualkeyboard", "qt6virtualkeyboard", "qt6qml", "qt6quick"))

a.binaries = [entry for entry in a.binaries if bundled(entry)]
a.datas = [entry for entry in a.datas if bundled(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=app_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    contents_directory="_internal",
    console=False,
    version=version_info,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "shundan_icon.ico"),
)

# The installed application uses its immutable local runtime directly.
# Only the setup program is a self-extracting single executable.
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=app_name)
