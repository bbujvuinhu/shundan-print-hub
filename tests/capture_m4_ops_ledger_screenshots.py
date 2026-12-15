"""真窗口视觉验收截图脚本（item 34 + item 35 + item 36）。

严格红线：
- 全程使用 tempfile.TemporaryDirectory 隔离临时目录，绝不触碰项目真实 inbox/ 与 data/history.sqlite；
- 全程使用 100% 合成匿名演示数据，零 PII；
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

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea

from src import main_window as compat_main_window
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    ProductItem,
    WaybillRecord,
    ensure_record_page_id,
)
from src.printer_manager import PhysicalPrinterStatus, VirtualPrinterStatus
from src.ui.dialogs import MisprintRecoveryDialog, PrintVerificationDialog, ReprintConfirmDialog
from src.ui.main_window import MainWindow
from src.ui.theme import apply_app_theme

OUT_DIR = PROJECT_ROOT / "docs" / "screenshots_m4"


def _flush(app: QApplication, rounds: int = 8, sleep_s: float = 0.025) -> None:
    for _ in range(rounds):
        app.processEvents()
        time.sleep(sleep_s)
    app.processEvents()


def _demo_rec(
    idx: int,
    *,
    carrier: str,
    tracking: str,
    seg: str,
    prov: str,
    city: str,
    items: list[ProductItem],
    remark: str = "",
    src_path: str = "",
    batch_state: str = BATCH_STATE_PENDING,
    last_batch_id: str = "",
) -> WaybillRecord:
    sha = f"{idx:064x}"
    r = WaybillRecord(
        seq=idx,
        orig_order=idx,
        carrier=carrier,
        tracking_no=tracking,
        three_seg_code=seg,
        province=prov,
        city=city,
        product_info="；".join(f"{it.name} {it.specification} ×{it.quantity}{it.unit}" for it in items),
        items=items,
        order_remark=remark,
        source_file=f"demo_job_{idx:02d}.xps",
        source_path=src_path,
        page=idx,
        page_index=idx,
        file_sha256=sha,
        source_hash=sha,
        batch_state=batch_state,
        last_batch_id=last_batch_id,
        selected=(batch_state == BATCH_STATE_PENDING),
    )
    ensure_record_page_id(r)
    return r


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication.instance() or QApplication(sys.argv)
    apply_app_theme(app)

    with tempfile.TemporaryDirectory(prefix="shundan_m4_ops_shots_") as tmp:
        base_dir = Path(tmp) / "appdata"
        inbox = base_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        dummy_xps = inbox / "demo_archived.xps"
        dummy_xps.write_bytes(b"PK\x03\x04demo")

        mock_st = VirtualPrinterStatus(
            installed=True,
            driver_ok=True,
            keep_printed_jobs=False,
            port_name="ShunDan_TCP_19000",
            spool_dir=base_dir / "spool",
            state="tcp_ready",
            tcp_host="127.0.0.1",
            tcp_port=19000,
            detail="本地 TCP 拦截通道就绪（127.0.0.1:19000 · 端口 ShunDan_TCP_19000）",
        )
        mock_ok_pr = PhysicalPrinterStatus(
            printer_name="模拟热敏机 QR-Demo",
            reachable=True,
            ok=True,
            port_name="USB001",
            driver_name="Thermal-Demo",
            detail="就绪（端口 USB001 · 驱动 Thermal-Demo · 队列 0 个作业）",
        )

        with (
            mock.patch.object(compat_main_window, "get_virtual_printer_status", return_value=mock_st),
            mock.patch.object(compat_main_window, "list_printers", return_value=["模拟热敏机 QR-Demo", "模拟备用机 GP-1324D"]),
            mock.patch.object(compat_main_window, "inspect_physical_printer_status", return_value=mock_ok_pr),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ):
            win = MainWindow(
                base_dir=base_dir,
                enable_tray=False,
                enable_harvester=False,
                auto_check_devices=True,
            )
            win.async_jobs.wait_for_done(8000)

            # 构造工作台演示数据（含已打印 + 待打印）
            wb_recs = [
                _demo_rec(
                    1,
                    carrier="中通",
                    tracking="78123456000001",
                    seg="571-A01-01",
                    prov="浙江省",
                    city="杭州市",
                    items=[ProductItem("纯棉短袖T恤", "SKU-TS-01", "白色 M", 1, "件")],
                    remark="加急发出",
                    src_path=str(dummy_xps),
                    batch_state=BATCH_STATE_SUBMITTED,
                    last_batch_id="bat_20261215_03",
                ),
                _demo_rec(
                    2,
                    carrier="中通",
                    tracking="78123456000002",
                    seg="571-A01-02",
                    prov="浙江省",
                    city="宁波市",
                    items=[
                        ProductItem("纯棉短袖T恤", "SKU-TS-01", "白色 L", 2, "件"),
                        ProductItem("运动短裤", "SKU-DK-02", "黑色 L", 1, "条"),
                    ],
                    remark="多款合包",
                    src_path=str(dummy_xps),
                    batch_state=BATCH_STATE_PENDING,
                ),
                _demo_rec(
                    3,
                    carrier="顺丰",
                    tracking="SF9988776600003",
                    seg="755-B09-05",
                    prov="广东省",
                    city="深圳市",
                    items=[ProductItem("休闲卫衣", "SKU-WY-08", "藏青 XL", 1, "件")],
                    src_path=str(dummy_xps),
                    batch_state=BATCH_STATE_PENDING,
                ),
                _demo_rec(
                    4,
                    carrier="圆通",
                    tracking="YT5566778800004",
                    seg="021-C03-08",
                    prov="上海市",
                    city="上海市",
                    items=[ProductItem("帆布托特包", "SKU-BG-03", "米白", 1, "个")],
                    remark="防压打包",
                    src_path=str(dummy_xps),
                    batch_state=BATCH_STATE_CONFIRMED,
                    last_batch_id="bat_20261215_03",
                ),
            ]
            win.history_db.upsert_pages_batch(wb_recs)
            win.table_model.set_records(wb_recs)

            # 构造 2 个历史发货簿（已完成任务）+ 丰富操作日志与批次对账记录
            b1_recs = [
                _demo_rec(
                    11,
                    carrier="中通",
                    tracking="78001122330011",
                    seg="571-A10-01",
                    prov="浙江省",
                    city="杭州市",
                    items=[ProductItem("冰丝防晒衣", "SKU-FS-11", "浅灰 L", 1, "件")],
                    remark="早班发",
                    src_path=str(dummy_xps),
                ),
                _demo_rec(
                    12,
                    carrier="圆通",
                    tracking="YT001122330012",
                    seg="021-B02-04",
                    prov="上海市",
                    city="上海市",
                    items=[ProductItem("冰丝防晒衣", "SKU-FS-11", "白色 M", 2, "件")],
                    src_path=str(dummy_xps),
                ),
            ]
            b2_recs = [
                _demo_rec(
                    21,
                    carrier="顺丰",
                    tracking="SF8899001122021",
                    seg="755-D01-03",
                    prov="广东省",
                    city="深圳市",
                    items=[
                        ProductItem("纯棉卫衣", "SKU-WY-21", "黑色 XL", 1, "件"),
                        ProductItem("帆布双肩包", "SKU-BG-22", "深蓝", 1, "个"),
                    ],
                    remark="午班加急",
                    src_path=str(dummy_xps),
                ),
                _demo_rec(
                    22,
                    carrier="中通",
                    tracking="7899001122022",
                    seg="320-E05-02",
                    prov="江苏省",
                    city="苏州市",
                    items=[ProductItem("运动跑鞋", "SKU-PX-22", "白色 42", 1, "双")],
                    remark="验货发出",
                    src_path=str(dummy_xps),
                ),
                _demo_rec(
                    23,
                    carrier="极兔",
                    tracking="JT520001122023",
                    seg="100-F08-06",
                    prov="北京市",
                    city="北京市",
                    items=[ProductItem("棒球帽", "SKU-MZ-23", "黑色 均码", 3, "顶")],
                    src_path=str(dummy_xps),
                ),
            ]
            win.history_db.upsert_pages_batch(b1_recs + b2_recs, is_active=False)

            # 写入操作日志：捕捉、提交打印、核验、归档、规则导出、错打回退、按天清理
            win.history_db.add_operation_log(
                "capture",
                item_count=5,
                status="captured",
                summary="通道：TCP 19000 自动收单 · 捕捉入库 5 单（2 个文件）",
                created_at="2026-12-14 09:15:10",
            )
            b1 = win.history_db.begin_print_batch("idem_shot_1", [r.page_id for r in b1_recs], "模拟热敏机 QR-Demo", batch_id="bat_20261214_01")
            win.history_db.update_batch_verification(
                b1["batch_id"],
                verify_status="verified",
                verify_detail="作业 #41 已正常出队出纸",
                spool_job_ids=[41],
                log_event=True,
            )
            win.history_db.archive_pages_to_completed(
                b1_recs,
                batch_id="bat_20261214_01",
                printer_name="模拟热敏机 QR-Demo",
                completed_at="2026-12-14 09:30:00",
            )

            b2 = win.history_db.begin_print_batch("idem_shot_2", [r.page_id for r in b2_recs], "模拟热敏机 QR-Demo", batch_id="bat_20261215_02")
            win.history_db.update_batch_verification(
                b2["batch_id"],
                verify_status="verified",
                verify_detail="作业 #52 已正常出队出纸",
                spool_job_ids=[52],
                log_event=True,
            )
            win.history_db.archive_pages_to_completed(
                b2_recs,
                batch_id="bat_20261215_02",
                printer_name="模拟热敏机 QR-Demo",
                completed_at="2026-12-15 11:40:22",
            )

            b3 = win.history_db.begin_print_batch("idem_shot_3", [wb_recs[0].page_id, wb_recs[3].page_id], "模拟热敏机 QR-Demo", batch_id="bat_20261215_03")
            win.history_db.update_batch_verification(
                b3["batch_id"],
                verify_status="verified",
                verify_detail="渲染与打印核验完成（作业 #63 已出队）",
                spool_job_ids=[63],
                log_event=True,
            )
            win.history_db.add_operation_log(
                "export_data",
                item_count=5,
                status="ok",
                summary="打印台账按规则「发货信息」导出（合并 2 个发货簿时间节点，共 5 单 / 6 行）",
                created_at="2026-12-15 11:45:00",
            )
            win.history_db.add_operation_log(
                "cleanup",
                item_count=8,
                status="cleaned",
                summary="按保留 14 天规则清理：删除 8 条超期已完成面单记录与 3 个关联原件（释放 1.84 MB）",
                created_at="2026-12-15 08:00:05",
            )

            win._latest_batch_id = "bat_20261215_03"
            win._update_counters_and_badges()
            win.resize(1360, 820)
            win.show()
            win.table_view.select_page_id(wb_recs[0].page_id, scroll=False)
            _flush(app)

            # 15. 主工作台：已打印状态 + 最近错打处理 + 原界面双自定义导出按钮
            win.grab().save(str(OUT_DIR / "15_workbench_printed_and_dual_export_buttons.png"), "PNG")

            # 16. 设置页 -> 操作日志与批次对账
            win.switch_page(3)
            win.page_settings.switch_tab(1)
            _flush(app)
            win.grab().save(str(OUT_DIR / "16_settings_operation_logs_and_batch_reconcile.png"), "PNG")

            # 17. 设置页 -> 设备与偏好设置（滚动展示自定义导出规则卡片 + 清理规则）
            win.page_settings.switch_tab(0)
            _flush(app)
            scroll = win.page_settings.findChild(QScrollArea)
            if scroll is not None:
                sb = scroll.verticalScrollBar()
                sb.setValue(int(sb.maximum() * 0.72))
                _flush(app)
            win.grab().save(str(OUT_DIR / "17_settings_export_rules_and_cleanup_card.png"), "PNG")

            # 18. 打印台账大页面：发货簿日期时间列表 + 勾选 2 个时间节点合并导出
            win.switch_page(2)
            win.page_ledger.back_to_overview()
            win.page_ledger.refresh()
            win.page_ledger.set_shipping_book_checked(0, True)
            win.page_ledger.set_shipping_book_checked(1, True)
            _flush(app)
            win.grab().save(str(OUT_DIR / "18_ledger_shipping_books_and_multi_export.png"), "PNG")

            # 19. 打印台账大页面：全局快搜运单号并显示所属发货日期时间
            win.page_ledger.edt_search.setText("78001122330011")
            _flush(app)
            win.grab().save(str(OUT_DIR / "19_ledger_global_search_with_datetime.png"), "PNG")
            win.page_ledger.edt_search.clear()
            _flush(app)

            # 20. 打印台账下钻视图：进入 2026-12-15 11:40:22 发货簿明细 + 页内局部搜索
            win.page_ledger.open_shipping_book("bat_20261215_02", "2026-12-15 11:40:22")
            _flush(app)
            win.grab().save(str(OUT_DIR / "20_ledger_shipping_book_drilldown.png"), "PNG")

            # 21. 渲染与打印核验后弹窗（询问是否移动至完成任务）
            dlg_ver = PrintVerificationDialog(
                batch_id="bat_20261215_03",
                printer_name="模拟热敏机 QR-Demo",
                page_count=4,
                verified_ok=True,
                verify_detail="渲染与打印核验完成（作业 #63 已正常出队出纸）",
                channel="XPS",
                spool_job_ids=[63],
                parent=win,
            )
            dlg_ver.show()
            _flush(app)
            dlg_ver.grab().save(str(OUT_DIR / "21_print_verification_archive_dialog.png"), "PNG")
            dlg_ver.close()

            # 22. 错打批次双选项应急恢复弹窗
            batch_info = win.history_db.get_print_batch("bat_20261215_03") or {}
            dlg_mis = MisprintRecoveryDialog(batch_info, parent=win)
            dlg_mis.show()
            _flush(app)
            dlg_mis.grab().save(str(OUT_DIR / "22_misprint_recovery_dual_options_dialog.png"), "PNG")
            dlg_mis.close()

            # 23. 重新打印本批次（选机 + Win32 体检 + 打字输入「确认」确认弹窗）
            dlg_rep = ReprintConfirmDialog(
                printers=["模拟热敏机 QR-Demo", "模拟备用机 GP-1324D"],
                default_printer="模拟热敏机 QR-Demo",
                page_count=3,
                batch_id="bat_20261215_02",
                tracking_preview=["SF8899001122021", "7899001122022", "JT520001122023"],
                inspect_printer_fn=lambda _p: mock_ok_pr,
                parent=win,
            )
            dlg_rep.show()
            _flush(app)
            dlg_rep.grab().save(str(OUT_DIR / "23_reprint_confirm_typing_guard_dialog.png"), "PNG")
            dlg_rep.close()

            win.force_quit()

    print("ALL_SCREENSHOTS_CAPTURED_OK")


if __name__ == "__main__":
    main()
