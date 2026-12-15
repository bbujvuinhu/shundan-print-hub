"""向后兼容主窗口导出层（统一指向旗舰版 src.ui.main_window.MainWindow）。

保留历史测试与脚本引用的模块级符号，支持 monkeypatch 注入。
"""

from __future__ import annotations

from .gdi_print import print_xps_via_gdi
from .printer_manager import (
    VIRTUAL_PRINTER_NAME,
    LocalTcpPrintReceiver,
    SpoolHarvester,
    check_virtual_printer_status,
    get_virtual_printer_status,
    inspect_physical_printer_status,
    install_or_repair_virtual_printer,
    uninstall_virtual_printer,
)
from .queue_controller import record_matches_query
from .ui.main_window import MainWindow
from .xps_preview import render_xps_file_page_png
from .xps_print import list_printers, print_xps_bytes

__all__ = [
    "MainWindow",
    "VIRTUAL_PRINTER_NAME",
    "LocalTcpPrintReceiver",
    "SpoolHarvester",
    "check_virtual_printer_status",
    "get_virtual_printer_status",
    "inspect_physical_printer_status",
    "install_or_repair_virtual_printer",
    "uninstall_virtual_printer",
    "list_printers",
    "print_xps_bytes",
    "print_xps_via_gdi",
    "render_xps_file_page_png",
    "record_matches_query",
]
