"""真窗口视觉验收截图脚本：主表格三态全选、表头右键菜单、列头丝滑拖拽悬浮态、重排列后视图与设置页列显隐卡片。

严格红线：
- 全程使用 tempfile.TemporaryDirectory 隔离临时目录，绝不触碰项目真实 inbox/ 与 data/history.sqlite；
- 全程使用 100% 合成脱敏演示数据（复用 bench_and_capture_ui.build_demo_records），零 PII；
- 全程 mock 打印机与虚拟网关探测，绝不触碰真实打印机与 Spooler。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

os.environ["JUHE_MUTE_BEEP"] = "1"
if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
    os.environ.pop("QT_QPA_PLATFORM", None)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QScrollArea

from src import main_window as compat_main_window
from src.printer_manager import VirtualPrinterStatus
from src.ui.main_window import MainWindow
from src.ui.table_model import (
    COL_CARRIER,
    COL_REMARK,
    COL_SOURCE,
    COL_STATUS,
    COL_TRACKING,
)
from src.ui.theme import apply_app_theme
from tests.bench_and_capture_ui import build_demo_records

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots_m4"


def _flush(app: QApplication, rounds: int = 8, sleep_s: float = 0.025) -> None:
    for _ in range(rounds):
        app.processEvents()
        time.sleep(sleep_s)
    app.processEvents()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication.instance() or QApplication(sys.argv)
    apply_app_theme(app)

    with tempfile.TemporaryDirectory(prefix="shundan_ux_shots_") as tmp:
        base_dir = Path(tmp) / "appdata"
        mock_st = VirtualPrinterStatus(
            installed=True,
            driver_ok=True,
            keep_printed_jobs=False,
            port_name="ShunDan_TCP_19000",
            spool_dir=base_dir / "spool",
            state="tcp_ready",
            tcp_host="127.0.0.1",
            tcp_port=19000,
            detail="已安装 · 本地 TCP 19000 收单中",
        )
        with (
            mock.patch.object(compat_main_window, "get_virtual_printer_status", return_value=mock_st),
            mock.patch.object(compat_main_window, "list_printers", return_value=["模拟热敏机 GP-1324D", "模拟标签机 N41"]),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ):
            win = MainWindow(
                base_dir=base_dir,
                enable_tray=False,
                enable_harvester=False,
                auto_check_devices=True,
            )
            win.async_jobs.wait_for_done(8000)
            recs = build_demo_records()
            win.table_model.set_records(recs)
            win.resize(1440, 900)
            win.show()
            win.table_view.select_page_id(recs[0].page_id, scroll=False)
            _flush(app)

            # 1. 表头三态复选框（半选 [-]） + 表头右键菜单
            hdr = win.table_view.horizontalHeader()
            menu = win.table_view.build_header_context_menu(COL_SOURCE)
            hdr_pos = QPoint(hdr.sectionViewportPosition(COL_SOURCE) + 20, hdr.height() - 2)
            menu.popup(hdr.viewport().mapToGlobal(hdr_pos))
            _flush(app, rounds=6)
            base_pix = win.grab()
            if menu.isVisible():
                m_pix = menu.grab()
                rel = menu.mapToGlobal(QPoint(0, 0)) - win.mapToGlobal(QPoint(0, 0))
                p = QPainter(base_pix)
                p.drawPixmap(rel, m_pix)
                p.end()
            menu.close()
            _flush(app, rounds=3)
            shot1 = OUT_DIR / "11_table_header_tristate_and_context_menu.png"
            base_pix.save(str(shot1), "PNG")

            # 2. 正在拖动「状态」列向左跨越的悬浮列头 + 钴蓝插入定位线
            src_col = COL_STATUS
            start_x = hdr.sectionViewportPosition(src_col) + hdr.sectionSize(src_col) // 2
            dst_x = hdr.sectionViewportPosition(COL_TRACKING) + 12
            y = max(4, hdr.height() // 2)
            hdr.mousePressEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonPress,
                    QPointF(float(start_x), float(y)),
                    QPointF(float(start_x), float(y)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            for i in range(1, 7):
                cx = start_x + (dst_x - start_x) * i / 6
                hdr.mouseMoveEvent(
                    QMouseEvent(
                        QEvent.Type.MouseMove,
                        QPointF(float(cx), float(y)),
                        QPointF(float(cx), float(y)),
                        Qt.MouseButton.NoButton,
                        Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                )
            _flush(app, rounds=4)
            shot2 = OUT_DIR / "12_table_column_drag_ghost_and_indicator.png"
            win.grab().save(str(shot2), "PNG")

            # 松手完成重排，同时隐藏「备注」与「来源」，验证重排+隐藏后界面渲染无错位
            hdr.mouseReleaseEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonRelease,
                    QPointF(float(dst_x), float(y)),
                    QPointF(float(dst_x), float(y)),
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            win.table_view.set_column_visible(COL_REMARK, False)
            win.table_view.set_column_visible(COL_SOURCE, False)
            # 顺便演示全选态（[✓]）
            win.table_view.select_all_visible()
            _flush(app, rounds=6)
            shot3 = OUT_DIR / "13_table_reordered_hidden_all_selected.png"
            win.grab().save(str(shot3), "PNG")

            # 3. 切到设置页并滚动展示「表格列显示与顺序」卡片（与上述隐藏状态双向实时同步）
            win.switch_page(3)
            _flush(app, rounds=5)
            scroll = win.page_settings.findChild(QScrollArea)
            if scroll is not None:
                scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum() // 2)
                _flush(app, rounds=4)
            shot4 = OUT_DIR / "14_settings_table_columns_card.png"
            win.grab().save(str(shot4), "PNG")

            win.force_quit()
            _flush(app, rounds=3)

            for s in (shot1, shot2, shot3, shot4):
                print(f"SAVED: {s} ({s.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
