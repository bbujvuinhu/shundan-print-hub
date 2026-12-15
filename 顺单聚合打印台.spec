# -*- mode: python ; coding: utf-8 -*-
"""顺单聚合打印台（旗舰版）PyInstaller Windows x64 单文件打包配置。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve()

# ---------------------------------------------------------------------------
# 1. 内嵌只读静态资源 + 首次运行可释放的默认外部配置/规则模板
# ---------------------------------------------------------------------------
datas: list[tuple[str, str]] = [
    (str(ROOT / "assets" / "shundan_icon.png"), "assets"),
    (str(ROOT / "assets" / "shundan_icon.ico"), "assets"),
    (str(ROOT / "carriers.json"), "."),
    (str(ROOT / "config" / "settings.json"), "config"),
    (str(ROOT / "config" / "sort_presets.json"), "config"),
]

for svg_file in sorted((ROOT / "assets" / "icons").glob("*.svg")):
    datas.append((str(svg_file), "assets/icons"))

for rule_name in (
    "00_sku_cluster_default.json",
    "01_carrier_priority_zone.json",
    "02_province_order_city.json",
    "03_product_style_size.json",
    "example_sku_plugin.py",
    "README.md",
):
    rule_path = ROOT / "rules" / rule_name
    if rule_path.is_file():
        datas.append((str(rule_path), "rules"))

# ---------------------------------------------------------------------------
# 2. 动态收集 zxing-cpp 与 PySide6 QtSvg 插件（杜绝单文件丢失 SVG 勾选/箭头图标）
# ---------------------------------------------------------------------------
binaries: list[tuple[str, str]] = []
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
    "PySide6.QtPdf",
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
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="顺单聚合打印台",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir="runtime_tmp",
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "shundan_icon.ico"),
)
