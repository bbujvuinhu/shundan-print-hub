"""任务三（item 34）、任务四（item 35）与扩展需求（item 36）全覆盖自动化单元与 GUI 测试套件。

严格零真实数据与零真实打印机触碰（全部使用隔离临时目录 + 匿名合成数据 + mock Win32 打印/队列接口）：
1. SQLite 旧库无损平滑迁移 + operation_logs 严格零 PII 持久化 + 全部排序/分组/拖排/列重排/勾选操作 0 写入操作日志；
2. 全局「已提交」→「已打印」文案统一与旧状态 `submitted` 兼容；
3. 后台渲染打印核验（正常出队 / 缺纸故障 / 作业取消 / 队列异常）+ PrintVerificationDialog（移动至完成任务 / 暂留 / 错打恢复）；
4. 错打批次双选项恢复：「这次打印不算」无损回退（取消残留队列、从打印台账迁回工作台、还原状态顺序、print_count 回滚与查重标记撤销）
   与「重新打印本批次」选机 + Win32 体检 + 打字输入「确认」解锁按钮；
5. 打印台账双层级视图：发货簿日期时间节点总览、大页面跨批次全局快搜（标注所属发货时间）、点击下钻单发货簿明细、
   页内局部搜索严格限定「仅当前发货簿 + 仅当前页面可见文本」、单/多选右键重打、按保留天数清理保护活跃工作台；
6. 多发货簿时间节点合并导出为单张 .xlsx 表格 + 设置页自定义导出规则（最多 2 套、名称 ≤ 5 字、14 项零 PII 安全字段）、
   原界面主工作台与打印台账按钮即时同步、规则变更与导出操作全部记入操作日志。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from tests.approval014 import reviewed
import pytest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import openpyxl

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["JUHE_MUTE_BEEP"] = "1"

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from src import main_window as compat_main_window
from src.batch_printer import execute_batch_print
from src.config import (
    ExportRule,
    load_export_rules,
    save_export_rules,
    validate_export_rule_name,
    validate_export_rules,
)
from src.history_db import HistoryDB, check_record_duplicate_detail, compute_file_sha256
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    BATCH_STATE_REVERTED,
    BATCH_STATE_SUBMITTED,
    ProductItem,
    WaybillRecord,
    ensure_record_page_id,
)
from src.printer_manager import (
    JOB_STATUS_DELETED,
    JOB_STATUS_ERROR,
    VIRTUAL_PRINTER_NAME,
    PhysicalPrinterStatus,
    PrintQueueJob,
    VirtualPrinterStatus,
    verify_spool_jobs_completion,
)
from src.ui.dialogs import MisprintRecoveryDialog, PrintVerificationDialog, ReprintConfirmDialog
from src.ui.main_window import MainWindow
from src.ui.table_model import COL_REMARK, resolve_record_status
from src.ui.theme import STATUS_STYLES, apply_app_theme
import zipfile
from xml.sax.saxutils import escape as xml_escape

from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    _build_content_types_xml,
    _build_rels_xml,
)


def generate_synthetic_xps(output_path: Path) -> Path:
    """生成 3 页完全匿名的标准 MS XPS 测试面单（零 PII）。"""
    pages = [
        [
            (20, 40, 14, "中通快递 95311"),
            (20, 80, 14, "78100000000001"),
            (20, 120, 18, "571-A01-01"),
            (20, 180, 12, "浙江省杭州市西湖区测试路1号"),
            (20, 260, 12, "品名: 纯棉短袖T恤 白色 L *1"),
        ],
        [
            (20, 40, 14, "顺丰速运 95338"),
            (20, 80, 14, "SF1000000000002"),
            (20, 120, 18, "755-B02-02"),
            (20, 180, 12, "广东省深圳市南山区测试大道2号"),
            (20, 260, 12, "品名: 休闲卫衣 黑色 XL *2"),
        ],
        [
            (20, 40, 14, "圆通速递 95554"),
            (20, 80, 14, "YT1000000000003"),
            (20, 120, 18, "021-C03-03"),
            (20, 180, 12, "上海市浦东新区测试街3号"),
            (20, 260, 12, "品名: 帆布手提包 米白 *1"),
        ],
    ]
    width_dip, height_dip = "287.24", "491.34"
    parts: dict[str, bytes] = {}
    ct: dict[str, str] = {}
    fdoc_lines = ['<?xml version="1.0" encoding="UTF-8"?>', f'<FixedDocument xmlns="{MSXPS_NS}">']
    for idx, lines in enumerate(pages, start=1):
        glyphs = [
            f'  <Glyphs FontUri="/Documents/1/Resources/Fonts/sim.odttf" FontRenderingEmSize="{fs}" '
            f'OriginX="{x}" OriginY="{y}" UnicodeString="{xml_escape(txt)}" />'
            for x, y, fs, txt in lines
        ]
        p_key = f"Documents/1/Pages/{idx}.fpage"
        parts[p_key] = (
            f'<FixedPage Width="{width_dip}" Height="{height_dip}" xmlns="{MSXPS_NS}" xml:lang="zh-CN">\n'
            + "\n".join(glyphs)
            + "\n</FixedPage>"
        ).encode("utf-8")
        ct[p_key] = CONTENT_TYPE_BY_EXT[".fpage"]
        fdoc_lines.append(f'  <PageContent Source="/{p_key}" Width="{width_dip}" Height="{height_dip}" />')
    fdoc_lines.append("</FixedDocument>")
    parts["Documents/1/FixedDocument.fdoc"] = "\n".join(fdoc_lines).encode("utf-8")
    ct["Documents/1/FixedDocument.fdoc"] = CONTENT_TYPE_BY_EXT[".fdoc"]
    parts["FixedDocumentSequence.fdseq"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        "</FixedDocumentSequence>"
    ).encode("utf-8")
    ct["FixedDocumentSequence.fdseq"] = CONTENT_TYPE_BY_EXT[".fdseq"]
    parts["_rels/.rels"] = _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)])
    ct["_rels/.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return output_path


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_app_theme(app)
    return app


def _mock_virtual_status(spool_dir: Path) -> VirtualPrinterStatus:
    return VirtualPrinterStatus(
        installed=True,
        driver_ok=True,
        keep_printed_jobs=False,
        port_name="ShunDan_TCP_19000",
        spool_dir=spool_dir,
        state="tcp_ready",
        tcp_host="127.0.0.1",
        tcp_port=19000,
        detail="已安装 · 本地 TCP 19000 收单中",
    )


def _mock_ok_printer(name: str) -> PhysicalPrinterStatus:
    return PhysicalPrinterStatus(
        printer_name=name,
        reachable=True,
        ok=True,
        port_name="USB001",
        driver_name="Thermal-Test",
        detail="就绪（端口 USB001 · 队列 0 个作业）",
    )


def _mock_fault_printer(name: str) -> PhysicalPrinterStatus:
    return PhysicalPrinterStatus(
        printer_name=name,
        reachable=True,
        ok=False,
        fault_codes=("PAPER_OUT",),
        fault_labels=("缺纸",),
        detail="检测到异常状态：缺纸（队列积压 1 个作业）",
    )


def _make_record(
    idx: int,
    *,
    carrier: str = "中通",
    tracking_no: str = "",
    three_seg: str = "",
    province: str = "浙江省",
    city: str = "杭州市",
    product_info: str = "",
    items: list[ProductItem] | None = None,
    order_remark: str = "",
    source_path: str = "",
    source_file: str = "batch_test.xps",
    file_sha256: str = "",
    batch_state: str = BATCH_STATE_PENDING,
    selected: bool = True,
) -> WaybillRecord:
    sha = file_sha256 or f"{idx:064x}"
    tn = tracking_no or f"780000000000{idx:02d}"
    rec = WaybillRecord(
        seq=idx,
        orig_order=idx,
        carrier=carrier,
        tracking_no=tn,
        three_seg_code=three_seg or f"571-A0{idx}-01",
        province=province,
        city=city,
        product_info=product_info or f"测试商品{idx} 黑色 L",
        items=items
        if items is not None
        else [ProductItem(name=f"测试商品{idx}", sku=f"SKU00{idx}", specification="黑色 L", quantity=idx, unit="件")],
        order_remark=order_remark,
        source_file=source_file,
        source_path=source_path,
        page_index=idx,
        page=idx,
        file_sha256=sha,
        source_hash=sha,
        batch_state=batch_state,
        selected=selected,
    )
    ensure_record_page_id(rec)
    return rec


def _make_window(tmp_path: Path) -> MainWindow:
    _get_qapp()
    win = MainWindow(
        base_dir=tmp_path,
        enable_tray=False,
        enable_harvester=False,
        auto_check_devices=False,
        auto_prompt_unknown=False,
    )
    win._apply_virtual_status(_mock_virtual_status(win.dirs["spool"]))
    win._apply_printer_list(["测试热敏机A", "测试热敏机B"])
    return win


class TestTask3OperationLogsAndMigration(unittest.TestCase):
    """任务三（item 34）：SQLite 平滑迁移、零 PII 操作日志、绝对不记录排序日志。"""

    def test_01_old_sqlite_smooth_migration_and_zero_pii_operation_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_t3_mig_") as tmp:
            db_path = Path(tmp) / "history.sqlite"
            # 构造旧版数据库（无 operation_logs / completed_tasks / print_batches 新列）
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE source_files (
                    file_hash TEXT PRIMARY KEY,
                    file_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    received_at TEXT NOT NULL
                );
                CREATE TABLE print_batches (
                    batch_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    printer_name TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'xps',
                    locked_page_ids_json TEXT NOT NULL DEFAULT '[]',
                    total_pages INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'submitted',
                    is_reprint INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_message TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO source_files VALUES ('abc123', 'legacy.xps', 'C:/legacy.xps', '2026-12-01 10:00:00');
                INSERT INTO print_batches VALUES (
                    'bat_legacy01', 'idem_1', '旧热敏机', 'xps', '["pg_1"]', 1, 'submitted', 0,
                    '2026-12-01 10:05:00', '2026-12-01 10:05:00', ''
                );
                """
            )
            conn.commit()
            conn.close()

            with HistoryDB(db_path) as db:
                # 历史记录零丢失
                sf = db.get_source_file_by_hash("abc123")
                self.assertIsNotNone(sf)
                old_batch = db.get_print_batch("bat_legacy01")
                self.assertIsNotNone(old_batch)
                self.assertEqual(old_batch["status"], "submitted")

                # 写入操作日志：自动剥离 PII 键并脱敏手机号
                log_id = db.add_operation_log(
                    "capture",
                    item_count=5,
                    status="captured",
                    summary="捕捉 5 单，备注夹带 13812345678",
                    meta={
                        "channel": "TCP 19000",
                        "recipient": "严禁落盘姓名",
                        "privacy_phone": "13900001111",
                        "address": "某省某市某街道88号",
                    },
                )
                self.assertGreater(log_id, 0)
                logs = db.list_operation_logs()
                self.assertEqual(len(logs), 1)
                self.assertNotIn("13812345678", logs[0]["summary"])
                self.assertIn("138****5678", logs[0]["summary"])
                self.assertNotIn("recipient", logs[0]["meta"])
                self.assertNotIn("privacy_phone", logs[0]["meta"])
                self.assertNotIn("address", logs[0]["meta"])

    def test_02_capture_logged_and_all_sorting_operations_write_zero_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_t3_nosort_") as tmp:
            tmp_path = Path(tmp)
            win = _make_window(tmp_path)
            try:
                xps_path = tmp_path / "inbox" / "sample_capture.xps"
                generate_synthetic_xps(xps_path)

                loaded = win.load_xps_files([xps_path], capture_channel="TCP 19000 自动收单")
                self.assertGreater(loaded, 0)

                cap_logs = win.history_db.list_operation_logs(category="capture")
                self.assertEqual(len(cap_logs), 1)
                self.assertEqual(cap_logs[0]["item_count"], loaded)
                self.assertRegex(cap_logs[0]["created_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

                count_before_sorting = win.history_db.count_operation_logs()

                # 执行全套排序 / 分组 / 拖排 / 表头列拖排 / 勾选交互，断言 operation_logs 严格 0 增长！
                win.apply_sku_cluster_default_sort(persist_default=True, show_toast=False)
                if win.presets:
                    win.apply_preset_by_name(win.presets[0].name, persist_default=True)
                if win.external_rules:
                    win.apply_rule_by_name(win.external_rules[0].name, persist_default=False)
                win.btn_group_carrier.setChecked(True)
                win.btn_group_carrier.setChecked(False)
                if len(win.records) >= 2:
                    p0 = win.records[0].page_id
                    p1 = win.records[1].page_id
                    win.proxy_model.reorder_visible_drag(p0, p1)
                    win._on_context_move_page(p1, "up")
                    win._on_context_move_page(p1, "down")
                win.table_view.toggle_select_all_visible()
                win.table_view.set_column_visible(COL_REMARK, False)
                win.table_view.set_column_visible(COL_REMARK, True)
                win.table_view.reset_column_layout()

                self.assertEqual(
                    win.history_db.count_operation_logs(),
                    count_before_sorting,
                    "铁律违背：排序/分组/拖排/列重排/勾选操作绝不允许写入 operation_logs！",
                )
            finally:
                win.force_quit()

    def test_03_settings_operation_logs_tab_shows_batch_reconcile_and_filters(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_t3_ui_") as tmp:
            win = _make_window(Path(tmp))
            try:
                r1 = _make_record(1, tracking_no="SF1000000000001")
                win.history_db.upsert_pages_batch([r1])
                b = win.history_db.begin_print_batch("idem_ui_1", [r1.page_id], "测试热敏机A")
                bid = b["batch_id"]
                win.history_db.update_batch_attempts(
                    b["batch_id"],
                    [{"attempt_id": b["attempts"][0]["attempt_id"],
                      "page_id": r1.page_id, "status": "submitted"}],
                    batch_status="submitted",
                )
                win.history_db.update_batch_verification(
                    bid,
                    verify_status="verified",
                    verify_detail="作业 #88 已正常出队",
                    spool_job_ids=[88],
                    log_event=True,
                )
                win.history_db.add_operation_log("capture", item_count=3, status="captured", summary="自动收单 3 单")
                win.history_db.add_operation_log("cleanup", item_count=2, status="cleaned", summary="按保留天数清理 2 条")

                win.switch_page(3)
                win.page_settings.switch_tab(1)
                _get_qapp().processEvents()

                self.assertEqual(win.page_settings.tbl_op_logs.columnCount(), 6)
                self.assertEqual(win.page_settings.tbl_op_logs.rowCount(), 3)
                # 批次行自带行内「刷新对账」与「错打处理」按钮容器
                has_action_widget = any(
                    win.page_settings.tbl_op_logs.cellWidget(r, 5) is not None
                    for r in range(win.page_settings.tbl_op_logs.rowCount())
                )
                self.assertTrue(has_action_widget)

                # 分类筛选：仅看捕捉收单
                win.page_settings._on_log_category_selected("capture")
                self.assertEqual(win.page_settings.tbl_op_logs.rowCount(), 1)
                self.assertEqual(win.page_settings.tbl_op_logs.item(0, 2).text(), "3 单")

                # 分类筛选：仅看打印与批次对账
                win.page_settings._on_log_category_selected("print")
                self.assertEqual(win.page_settings.tbl_op_logs.rowCount(), 1)
                self.assertIn(bid[:12], win.page_settings.tbl_op_logs.item(0, 3).text())
            finally:
                win.force_quit()


@pytest.mark.usefixtures("formal_session")
class TestTask4PrintedArchiveRecoveryAndCleanup(unittest.TestCase):
    """任务四（item 35）：已打印文案、核验归档弹窗、错打双选项恢复与按天清理。"""

    def test_04_submission_and_confirmation_have_distinct_labels(self) -> None:
        self.assertEqual(STATUS_STYLES["submitted"].label, "已提交")
        rec_sub = _make_record(1, batch_state=BATCH_STATE_SUBMITTED)
        st_key, st_text = resolve_record_status(rec_sub)
        self.assertEqual(st_key, "submitted")
        self.assertEqual(st_text, "已提交")

        rec_conf = _make_record(2, batch_state=BATCH_STATE_CONFIRMED)
        _, st_text2 = resolve_record_status(rec_conf)
        self.assertEqual(st_text2, "已确认")

        with tempfile.TemporaryDirectory(prefix="shundan_t4_copy_") as tmp:
            win = _make_window(Path(tmp))
            try:
                self.assertEqual(win._status_pills["submitted"].text(), "提交历史")
            finally:
                win.force_quit()

    def test_05_spool_verification_and_archive_or_keep_dialog_flow(self) -> None:
        # 1. Spooler 核验判定逻辑
        res_ok = verify_spool_jobs_completion(
            "测试热敏机A",
            [101],
            timeout_sec=0.1,
            poll_interval_sec=0.02,
            list_jobs_fn=lambda _p: [],  # 已出队
            inspect_printer_fn=_mock_ok_printer,
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.state, "verified")

        res_fault = verify_spool_jobs_completion(
            "测试热敏机A",
            [102],
            timeout_sec=0.1,
            list_jobs_fn=lambda _p: [],
            inspect_printer_fn=_mock_fault_printer,
        )
        self.assertFalse(res_fault.ok)
        self.assertEqual(res_fault.state, "printer_fault")
        self.assertIn("缺纸", res_fault.detail)

        res_err = verify_spool_jobs_completion(
            "测试热敏机A",
            [103],
            timeout_sec=0.1,
            list_jobs_fn=lambda _p: [PrintQueueJob(103, "doc", JOB_STATUS_ERROR, 1, "20261215")],
            inspect_printer_fn=_mock_ok_printer,
        )
        self.assertFalse(res_err.ok)
        self.assertEqual(res_err.state, "spooler_error")

        res_cancel = verify_spool_jobs_completion(
            "测试热敏机A",
            [104],
            timeout_sec=0.1,
            list_jobs_fn=lambda _p: [PrintQueueJob(104, "doc", JOB_STATUS_DELETED, 1, "20261215")],
            inspect_printer_fn=_mock_ok_printer,
        )
        self.assertFalse(res_cancel.ok)
        self.assertEqual(res_cancel.state, "job_cancelled")

        # 2. 弹窗与归档 / 暂留流转
        with tempfile.TemporaryDirectory(prefix="shundan_t4_arch_") as tmp:
            tmp_path = Path(tmp)
            win = _make_window(tmp_path)
            try:
                xps = tmp_path / "inbox" / "arch_test.xps"
                generate_synthetic_xps(xps)
                win.load_xps_files([xps])
                recs = list(win.records)
                self.assertGreaterEqual(len(recs), 2)

                with mock.patch("src.batch_printer.print_xps_bytes", return_value={"ok": True, "status": "已打印", "job_id": 501, "error": ""}):
                    print_res = execute_batch_print(
                        recs,
                        "测试热敏机A",
                        history_db=win.history_db,
                        approval=reviewed(win.history_db, recs, printer="测试热敏机A"),
                        verify_spooler=True,
                        verify_fn=lambda _p, _j, **_kw: res_ok,
                    )
                self.assertTrue(print_res["ok"])
                self.assertEqual(print_res["status"], "已提交")
                self.assertTrue(print_res["verification"]["ok"])

                # 核验成功弹窗包含 3 个指定按钮
                dlg_ok = PrintVerificationDialog(
                    batch_id=print_res["batch_id"],
                    printer_name="测试热敏机A",
                    page_count=len(recs),
                    verified_ok=True,
                    verify_detail=res_ok.detail,
                    parent=win,
                )
                self.assertIn("归档并移出", dlg_ok.btn_archive.text())
                self.assertIn("保留在工作台", dlg_ok.btn_keep.text())
                self.assertIn("打印出错", dlg_ok.btn_misprint.text())
                dlg_ok.close()

                # 核验失败弹窗不提供归档按钮，直接引导回退/重打
                dlg_fail = PrintVerificationDialog(
                    batch_id=print_res["batch_id"],
                    printer_name="测试热敏机A",
                    page_count=len(recs),
                    verified_ok=False,
                    verify_detail="缺纸",
                    parent=win,
                )
                self.assertFalse(hasattr(dlg_fail, "btn_archive"))
                self.assertIn("撤回并核实出纸", dlg_fail.btn_revert.text())
                self.assertIn("重新打印", dlg_fail.btn_reprint.text())
                dlg_fail.close()

                # 选择「暂留在工作台」：仍留在工作台且状态为「已打印」
                print_res["locked_records"] = recs
                win.handle_print_verification_choice("keep", print_res)
                self.assertEqual(len(win.records), len(recs))
                self.assertEqual(win.history_db.count_completed_tasks(), 0)

                # 选择「移动至完成任务」：从工作台迁出并完整归档至打印台账
                win.handle_print_verification_choice("archive", print_res)
                self.assertEqual(len(win.records), 0)
                self.assertEqual(win.history_db.count_completed_tasks(), len(recs))
                arch_logs = [l for l in win.history_db.list_operation_logs() if l["event_type"] == "print_archive"]
                self.assertEqual(len(arch_logs), 1)
            finally:
                win.force_quit()

    def test_06_misprint_revert_restores_from_ledger_and_clears_duplicate_history(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_t4_rev_") as tmp:
            tmp_path = Path(tmp)
            win = _make_window(tmp_path)
            try:
                xps = tmp_path / "inbox" / "revert_test.xps"
                generate_synthetic_xps(xps)
                win.load_xps_files([xps])
                orig_ids = [r.page_id for r in win.records]
                first_tn = next(r.tracking_no for r in win.records if r.tracking_no)

                with mock.patch("src.batch_printer.print_xps_bytes", return_value={"ok": True, "status": "已打印", "job_id": 777, "error": ""}):
                    records = list(win.records)
                    res = execute_batch_print(
                        records, "测试热敏机A", history_db=win.history_db,
                        approval=reviewed(win.history_db, records, printer="测试热敏机A"),
                        verify_spooler=True,
                        verify_fn=lambda p, jobs, **kw: verify_spool_jobs_completion(
                            p, jobs, timeout_sec=0.1, poll_interval_sec=0.02,
                            list_jobs_fn=lambda _: [], inspect_printer_fn=_mock_ok_printer),
                    )
                bid = res["batch_id"]
                res["locked_records"] = list(win.records)
                win.handle_print_verification_choice("archive", res)

                # 归档后：工作台为空、台账有记录、历史打印计数为 1
                self.assertEqual(len(win.records), 0)
                self.assertEqual(win.history_db.count_completed_tasks(), len(orig_ids))
                summary_before = win.history_db.query_tracking_summary(first_tn)
                self.assertIsNotNone(summary_before)
                self.assertEqual(summary_before.print_count, 1)

                # 执行「这次打印不算」回退（mock 队列取消）
                with mock.patch.object(
                    compat_main_window,
                    "cancel_batch_spool_jobs",
                    return_value={"attempted": [777], "cancelled": [777], "already_done": []},
                    create=True,
                ):
                    rev = win.revert_batch_as_misprint(bid)

                self.assertFalse(rev["already_reverted"])
                # 首打已送出时，取消队列并不能证明没有出纸。
                self.assertEqual(rev["reverted_count"], 0)
                self.assertEqual(rev["pending"], len(orig_ids))
                self.assertEqual(rev["restored_from_completed_count"], 0)
                self.assertEqual(win.history_db.get_print_batch(bid)["status"], BATCH_STATE_REVERTED)
                self.assertEqual(win.history_db.query_tracking_summary(first_tn).print_count, 1)
                win.history_db.reconcile_batch(bid, "not_printed")
                win._on_unknown_batch_reconciled(bid, "not_printed")
                # 已迁回待打工作台并保留原顺序与待打状态
                self.assertEqual([r.page_id for r in win.records], orig_ids)
                self.assertEqual(win.history_db.count_completed_tasks(), 0)
                for r in win.records:
                    self.assertEqual(r.batch_state, BATCH_STATE_PENDING)
                    self.assertEqual(r.print_status, "待打印")

                # print_count 回滚为 0 且已撤销历史已打标记，重打/查重不会被误判重复！
                summary_after = win.history_db.query_tracking_summary(first_tn)
                self.assertIsNotNone(summary_after)
                self.assertEqual(summary_after.print_count, 0)
                self.assertEqual(summary_after.last_printed_at, "")
                is_dup, _, _, _ = check_record_duplicate_detail(
                    first_tn, existing_table_records=[], history_db=win.history_db
                )
                self.assertFalse(is_dup)

                # 人工核实未出纸后，批次状态为 failed，保留撤回日志
                b_after = win.history_db.get_print_batch(bid)
                self.assertEqual(b_after["status"], "failed")
                rev_logs = win.history_db.list_operation_logs(category="error_revert")
                self.assertTrue(any(l["event_type"] == "print_revert" and l["batch_id"] == bid for l in rev_logs))
            finally:
                win.force_quit()

    def test_07_reprint_confirm_dialog_printer_switch_and_exact_typing_guard(self) -> None:
        _get_qapp()
        inspected: list[str] = []

        def _inspect(name: str) -> PhysicalPrinterStatus:
            inspected.append(name)
            return _mock_fault_printer(name) if name == "故障机B" else _mock_ok_printer(name)

        dlg = ReprintConfirmDialog(
            printers=[VIRTUAL_PRINTER_NAME, "正常机A", "故障机B"],
            default_printer="正常机A",
            page_count=3,
            batch_id="bat_demo01",
            tracking_preview=["SF1111111111111", "ZT2222222222222"],
            inspect_printer_fn=_inspect,
        )
        try:
            # 严格排除虚拟打印机，默认选中原打印机
            items = [dlg.cb_printer.itemText(i) for i in range(dlg.cb_printer.count())]
            self.assertNotIn(VIRTUAL_PRINTER_NAME, items)
            self.assertEqual(items, ["正常机A", "故障机B"])
            self.assertEqual(dlg.selected_printer(), "正常机A")
            self.assertIn("就绪", dlg.lbl_printer_status.text())

            # 切换其他打印机触发实时 Win32 体检
            dlg.cb_printer.setCurrentText("故障机B")
            self.assertIn("缺纸", dlg.lbl_printer_status.text())

            # 按钮默认禁用，空/错字均保持禁用
            self.assertFalse(dlg.btn_confirm.isEnabled())
            for bad in ("", "   ", "确定", "确认1", "confirm", "已确认"):
                dlg.edt_confirm_text.setText(bad)
                self.assertFalse(dlg.btn_confirm.isEnabled(), f"输入 {bad!r} 不应解锁按钮")

            # 仅输入「确认」（允许首尾空格）解锁按钮
            dlg.edt_confirm_text.setText(" 确认 ")
            self.assertTrue(dlg.btn_confirm.isEnabled())
            self.assertTrue(dlg.is_confirmation_valid())
        finally:
            dlg.close()

        # 全部原件已清理时，即使输入「确认」也禁止重打
        dlg_missing = ReprintConfirmDialog(
            printers=["正常机A"],
            default_printer="正常机A",
            page_count=2,
            missing_original_count=2,
            inspect_printer_fn=_mock_ok_printer,
        )
        try:
            dlg_missing.edt_confirm_text.setText("确认")
            self.assertFalse(dlg_missing.btn_confirm.isEnabled())
            self.assertIn("已被清理", dlg_missing.missing_banner.text())
        finally:
            dlg_missing.close()

    def test_08_cleanup_completed_tasks_by_days_protects_active_and_recent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_t4_clean_") as tmp:
            tmp_path = Path(tmp)
            inbox = tmp_path / "inbox"
            inbox.mkdir()
            db = HistoryDB(tmp_path / "data" / "history.sqlite")
            try:
                now = datetime(2026, 12, 15, 12, 0, 0)
                f_old_done = inbox / "old_done.xps"
                f_recent_done = inbox / "recent_done.xps"
                f_old_active = inbox / "old_active.xps"
                for fp, content in (
                    (f_old_done, b"old-done-payload"),
                    (f_recent_done, b"recent-done-payload"),
                    (f_old_active, b"old-active-payload"),
                ):
                    fp.write_bytes(content)

                h_old_done = compute_file_sha256(f_old_done)
                h_recent_done = compute_file_sha256(f_recent_done)
                h_old_active = compute_file_sha256(f_old_active)

                r_old = _make_record(1, tracking_no="YT1000000000001", source_path=str(f_old_done), file_sha256=h_old_done)
                r_rec = _make_record(2, tracking_no="YT1000000000002", source_path=str(f_recent_done), file_sha256=h_recent_done)
                r_act = _make_record(3, tracking_no="YT1000000000003", source_path=str(f_old_active), file_sha256=h_old_active)

                db.register_source_file(h_old_done, f_old_done.name, str(f_old_done))
                db.register_source_file(h_recent_done, f_recent_done.name, str(f_recent_done))
                db.register_source_file(h_old_active, f_old_active.name, str(f_old_active))
                db.upsert_pages_batch([r_old, r_rec, r_act], is_active=True)

                # 归档 r_old（20 天前）与 r_rec（3 天前）；r_act 保留在待打工作台活跃态
                db.archive_pages_to_completed(
                    [r_old],
                    batch_id="bat_old20d",
                    printer_name="测试热敏机A",
                    completed_at=(now - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S"),
                )
                db.archive_pages_to_completed(
                    [r_rec],
                    batch_id="bat_rec3d",
                    printer_name="测试热敏机A",
                    completed_at=(now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),
                )

                # 先预演，再按保留 14 天执行清理
                dry = db.cleanup_completed_tasks_and_originals(inbox, retention_days=14, dry_run=True, now=now)
                self.assertEqual(dry["expired_task_count"], 1)
                self.assertEqual(dry["candidate_file_count"], 1)
                self.assertTrue(f_old_done.exists())

                real = db.cleanup_completed_tasks_and_originals(inbox, retention_days=14, dry_run=False, now=now)
                self.assertEqual(real["deleted_task_count"], 1)
                self.assertEqual(real["deleted_file_count"], 1)
                # 过期已完成原件与台账节点已删除
                self.assertFalse(f_old_done.exists())
                # 近期已完成与活跃工作台面单及原件 100% 受保护！
                self.assertTrue(f_recent_done.exists())
                self.assertTrue(f_old_active.exists())
                self.assertEqual(db.count_completed_tasks(), 1)
                self.assertEqual(len(db.list_shipping_books()), 1)
                self.assertEqual(len(db.load_active_pages()), 1)

                # 清理事件写入操作日志
                clean_logs = db.list_operation_logs(category="cleanup")
                self.assertTrue(any(l["event_type"] == "cleanup" for l in clean_logs))
            finally:
                db.close()


class TestItem36ShippingBooksAndCustomExportRules(unittest.TestCase):
    """item 36：发货簿日期时间总览、下钻页内可见搜索、多节点合并导出与双自定义导出规则（≤5字）。"""

    def test_09_shipping_books_global_search_and_strict_visible_only_drilldown_search(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_i36_books_") as tmp:
            tmp_path = Path(tmp)
            win = _make_window(tmp_path)
            try:
                f1 = tmp_path / "inbox" / "book1.xps"
                f2 = tmp_path / "inbox" / "book2.xps"
                f1.write_bytes(b"fake-xps-1")
                f2.write_bytes(b"fake-xps-2")

                r1 = _make_record(
                    1,
                    carrier="中通",
                    tracking_no="78111111111101",
                    three_seg="571-B01-01",
                    product_info="纯棉卫衣 白色 M",
                    items=[ProductItem(name="纯棉卫衣", sku="SKU-WY-01", specification="白色 M", quantity=1, unit="件")],
                    order_remark="早班加急",
                    source_path=str(f1),
                    file_sha256="1" * 64,
                )
                r2 = _make_record(
                    2,
                    carrier="顺丰",
                    tracking_no="SF222222222202",
                    three_seg="755-C09-02",
                    product_info="运动跑鞋 黑色 42",
                    items=[ProductItem(name="运动跑鞋", sku="SKU-PX-02", specification="黑色 42", quantity=2, unit="双")],
                    order_remark="午班优先发",
                    source_path=str(f2),
                    file_sha256="2" * 64,
                )
                r3 = _make_record(
                    3,
                    carrier="圆通",
                    tracking_no="YT333333333303",
                    three_seg="021-D05-03",
                    product_info="帆布托特包 米色",
                    items=[ProductItem(name="帆布托特包", sku="SKU-BB-03", specification="米色", quantity=1, unit="个")],
                    order_remark="防压打包",
                    source_path=str(f2),
                    file_sha256="2" * 64,
                )
                win.history_db.upsert_pages_batch([r1, r2, r3])

                # 归档为 2 个不同日期时间的发货簿节点
                win.history_db.archive_pages_to_completed(
                    [r1], batch_id="bat_morning", printer_name="测试热敏机A", completed_at="2026-12-14 09:30:00"
                )
                win.history_db.archive_pages_to_completed(
                    [r2, r3], batch_id="bat_noon", printer_name="测试热敏机B", completed_at="2026-12-15 11:40:22"
                )

                win.switch_page(2)
                _get_qapp().processEvents()

                # 1. 大页面总览列出 2 个发货簿节点（按时间倒序）
                self.assertEqual(win.page_ledger.view_stack.currentIndex(), 0)
                self.assertEqual(win.page_ledger.overview_body_stack.currentIndex(), 0)
                self.assertEqual(win.page_ledger.tbl_books.rowCount(), 2)
                self.assertEqual(win.page_ledger.tbl_books.item(0, 1).text(), "2026-12-15 11:40:22")
                self.assertEqual(win.page_ledger.tbl_books.item(1, 1).text(), "2026-12-14 09:30:00")

                # 2. 大页面全局快搜：搜早班运单号，跨发货簿秒中并显示发货日期时间
                win.page_ledger.edt_search.setText("78111111111101")
                _get_qapp().processEvents()
                self.assertEqual(win.page_ledger.overview_body_stack.currentIndex(), 1)
                self.assertEqual(win.page_ledger.tbl_completed.rowCount(), 1)
                self.assertEqual(win.page_ledger.tbl_completed.item(0, 0).text(), "2026-12-14 09:30:00")

                # 全局搜索结果右键菜单支持进入该时间发货簿 & 重打
                gmenu = win.page_ledger.build_context_menu(win.page_ledger._tasks[:1], allow_enter_book=True)
                g_labels = [a.text() for a in gmenu.actions() if a.text()]
                self.assertTrue(any("进入该时间发货簿" in t for t in g_labels))
                self.assertTrue(any("重新打印此面单" in t for t in g_labels))

                # 清空全局搜索回到发货簿总览
                win.page_ledger.edt_search.clear()
                self.assertEqual(win.page_ledger.overview_body_stack.currentIndex(), 0)

                # 3. 点击进入 2026-12-15 11:40:22 发货簿下钻视图
                win.page_ledger.open_shipping_book("bat_noon", "2026-12-15 11:40:22")
                self.assertEqual(win.page_ledger.view_stack.currentIndex(), 1)
                self.assertEqual(win.page_ledger.tbl_book_tasks.rowCount(), 2)
                self.assertIn("2026-12-15 11:40:22", win.page_ledger.lbl_book_breadcrumb.text())

                # 3a. 页内搜索严禁跨发货簿命中（搜 bat_morning 的单号与商品名 -> 0 命中）
                win.page_ledger.edt_book_search.setText("78111111111101")
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 0)
                win.page_ledger.edt_book_search.setText("纯棉卫衣")
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 0)

                # 3b. 页内搜索严禁命中未在当前页显示的内部字段（page_id / file_hash / source_path）
                win.page_ledger.edt_book_search.setText(r2.page_id)
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 0)
                win.page_ledger.edt_book_search.setText("book2.xps")
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 0)

                # 3c. 页内搜索仅命中当前页面实际可见文本（若隐藏备注列，搜备注词 -> 0 命中；显示后 -> 1 命中）
                win.page_ledger.tbl_book_tasks.setColumnHidden(6, True)
                win.page_ledger.edt_book_search.setText("午班优先发")
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 0)
                win.page_ledger.tbl_book_tasks.setColumnHidden(6, False)
                win.page_ledger._apply_book_local_filter("午班优先发")
                self.assertEqual(len(win.page_ledger.visible_book_task_rows()), 1)
                self.assertEqual(win.page_ledger.visible_book_task_rows()[0]["tracking_no"], "SF222222222202")

                # 多选右键菜单显示「重新打印选中的 2 张面单…」
                dmenu = win.page_ledger.build_context_menu(win.page_ledger._book_tasks, allow_enter_book=False)
                d_labels = [a.text() for a in dmenu.actions() if a.text()]
                self.assertTrue(any("重新打印选中的 2 张面单" in t for t in d_labels))
            finally:
                win.force_quit()

    def test_10_export_rules_constraints_ui_sync_merge_export_and_logging(self) -> None:
        # 1. 规则名称 ≤ 5 字与数量 ≤ 2 个严格校验
        self.assertEqual(validate_export_rule_name("揽收信息"), "揽收信息")
        self.assertEqual(validate_export_rule_name("导出发货单"), "导出发货单")  # 恰好 5 字
        with self.assertRaises(ValueError):
            validate_export_rule_name("")
        with self.assertRaises(ValueError):
            validate_export_rule_name("超长六字名称")  # 6 字拦截
        with self.assertRaises(ValueError):
            validate_export_rules(
                [
                    ExportRule("rule_1", "规则一", ["tracking_no"]),
                    ExportRule("rule_2", "规则二", ["tracking_no"]),
                    ExportRule("rule_3", "规则三", ["tracking_no"]),
                ]
            )
        with self.assertRaises(ValueError):
            validate_export_rules([ExportRule("rule_1", "空字段", [])])

        # 2. 原界面显示 + 持久化 + 多发货簿合并导出成单张 Excel + 操作日志留痕（排序仍 0 写入）
        with tempfile.TemporaryDirectory(prefix="shundan_i36_exp_") as tmp:
            tmp_path = Path(tmp)
            win = _make_window(tmp_path)
            try:
                # 默认预置 2 套规则（揽收信息、发货信息）直接显示在主工作台原界面与打印台账
                wb_btn_texts = [b.text() for b in win.workbench_export_rule_buttons]
                self.assertEqual(wb_btn_texts, ["导出·揽收信息", "导出·发货信息"])
                ov_btn_texts = [b.text() for b in win.page_ledger.overview_export_rule_buttons]
                self.assertEqual(ov_btn_texts, ["合并导出·揽收信息", "合并导出·发货信息"])
                self.assertFalse(win.page_settings.btn_add_export_rule.isEnabled())  # 已满 2 个

                # 修改规则名与字段并保存 -> 原界面与打印台账即时同步 + 持久化 + 写入操作日志
                new_rules = [
                    ExportRule("rule_1", "导出揽收", ["seq", "tracking_no", "carrier", "region", "ship_time"], True),
                    ExportRule(
                        "rule_2",
                        "导出发货",
                        ["seq", "tracking_no", "carrier", "product_info", "item_qty", "region", "order_remark", "ship_time"],
                        True,
                    ),
                ]
                win._on_export_rules_changed(new_rules)
                self.assertEqual([b.text() for b in win.workbench_export_rule_buttons], ["导出·导出揽收", "导出·导出发货"])
                self.assertEqual(
                    [b.text() for b in win.page_ledger.overview_export_rule_buttons],
                    ["合并导出·导出揽收", "合并导出·导出发货"],
                )
                reloaded_rules = load_export_rules(win.settings_path)
                self.assertEqual([r.name for r in reloaded_rules], ["导出揽收", "导出发货"])

                # 准备 2 个发货簿（含前导零 18 位运单号 + 一单多款 2 款商品）
                r_a = _make_record(
                    1,
                    carrier="中通",
                    tracking_no="001234567890123456",
                    province="广东省",
                    city="深圳市",
                    items=[
                        ProductItem(name="纯棉T恤", sku="001234", specification="白色 XL", quantity=2, unit="件"),
                        ProductItem(name="运动短裤", sku="005678", specification="黑色 L", quantity=1, unit="条"),
                    ],
                    order_remark="电话13911112222请放驿站",
                )
                r_b = _make_record(
                    2,
                    carrier="顺丰",
                    tracking_no="SF8888999900001",
                    province="江苏省",
                    city="苏州市",
                    items=[ProductItem(name="帆布双肩包", sku="009999", specification="藏青", quantity=1, unit="个")],
                    order_remark="次日达",
                )
                win.history_db.upsert_pages_batch([r_a, r_b])
                win.history_db.archive_pages_to_completed(
                    [r_a], batch_id="bat_t1", printer_name="测试热敏机A", completed_at="2026-12-14 18:00:00"
                )
                win.history_db.archive_pages_to_completed(
                    [r_b], batch_id="bat_t2", printer_name="测试热敏机A", completed_at="2026-12-15 10:15:00"
                )
                win.page_ledger.refresh()

                # 在打印台账大页面勾选 2 个时间节点并合并导出成同一张 .xlsx
                win.page_ledger.set_shipping_book_checked(0, True)
                win.page_ledger.set_shipping_book_checked(1, True)
                checked_books = win.page_ledger.checked_shipping_books()
                self.assertEqual(len(checked_books), 2)

                out_xlsx = tmp_path / "merged_shipping_books.xlsx"
                book_keys = [(b["completed_at"], b["batch_id"]) for b in checked_books]
                exp_res = win.export_shipping_books_with_rule(reloaded_rules[1], book_keys, out_xlsx)
                self.assertEqual(exp_res["total_orders"], 2)
                self.assertEqual(exp_res["total_rows"], 3)  # r_a 展开 2 款 + r_b 1 款 = 3 行
                self.assertTrue(out_xlsx.is_file())

                wb = openpyxl.load_workbook(str(out_xlsx))
                try:
                    self.assertEqual(len(wb.sheetnames), 1)
                    ws = wb.active
                    self.assertEqual(ws.title, "导出发货")
                    headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
                    self.assertEqual(
                        headers,
                        ["序号", "面单号", "快递", "发货商品", "商品数量", "地址（省/市）", "备注", "发货时间"],
                    )
                    # 前导零运单号严格文本不丢零
                    c_tn = ws.cell(2, 2)
                    self.assertEqual(c_tn.value, "001234567890123456")
                    self.assertEqual(c_tn.number_format, "@")
                    # 连续两行同一单号展开 2 款商品，第 3 行是第二批次顺丰
                    self.assertEqual(ws.cell(3, 2).value, "001234567890123456")
                    self.assertEqual(ws.cell(4, 2).value, "SF8888999900001")
                    # 严格零 PII：备注中明文手机号被脱敏，地址列仅省市
                    self.assertNotIn("13911112222", str(ws.cell(2, 7).value))
                    self.assertEqual(ws.cell(2, 6).value, "广东省深圳市")
                finally:
                    wb.close()

                # 校验操作日志记录了 export_rule 与 export_data
                exp_logs = win.history_db.list_operation_logs(category="export")
                etypes = {l["event_type"] for l in exp_logs}
                self.assertIn("export_rule", etypes)
                self.assertIn("export_data", etypes)

                # 重启窗口验证规则持久化回显
                win.force_quit()
                win2 = _make_window(tmp_path)
                try:
                    self.assertEqual([b.text() for b in win2.workbench_export_rule_buttons], ["导出·导出揽收", "导出·导出发货"])
                finally:
                    win2.force_quit()
            finally:
                if win.isVisible():
                    win.force_quit()


if __name__ == "__main__":
    unittest.main()
