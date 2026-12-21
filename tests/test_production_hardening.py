"""生产细节打磨回归测试（严格零 PII，全部采用合成脱敏样本与隔离临时目录）。

覆盖：
1. 单实例命名管道跨进程唤醒（SingleInstanceWakeServer + notify_existing_instance）；
2. 拼多多真实面单结构特征回归：20 字硬折行 + 跨行括号合拢 + 【N件】数量解析 + 多款【N件】拆分 + 地址备注零 PII 泄露；
3. 子母件（1/2、2/2）防误拦识别与同件号重复严格拦截；
4. HistoryDB.reconcile_batch(submitted -> confirmed) 防 print_count 双重累加修复；
5. 物理热敏机 Win32 GetPrinterW(Level 2) 状态位解码与打印前预检拦截；
6. TCP 19000 通道硬化：离线唤醒最大重试次数+指数退避、虚拟队列漂移检测（SNMP/EnableBIDI/脱机）、超限流安全截断归档；
7. 受控过期已确认原件瘦身清理（dry_run / 永不误删未确认或未打印原件 / 严限 inbox 目录）；
8. 开机自启读写（内存替身）；
9. 外部 rules/*.py 插件安全默认关闭与设置页显式开启切换。
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import pytest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("JUHE_MUTE_BEEP", "1")

from PySide6.QtWidgets import QApplication

from src import main_window as compat_main_window
from src.autostart import (
    build_autostart_command,
    get_autostart_command,
    get_autostart_enabled,
    set_autostart_enabled,
)
from src.history_db import HistoryDB, check_record_duplicate_detail
from src.mdparse import GlyphItem, parse_page, parse_product_items
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    WaybillRecord,
    apply_safety_review_policy,
)
from src.printer_manager import (
    JOB_STATUS_ERROR,
    PRINTER_ATTRIBUTE_ENABLE_BIDI,
    PRINTER_ATTRIBUTE_WORK_OFFLINE,
    PRINTER_STATUS_DOOR_OPEN,
    PRINTER_STATUS_ERROR,
    PRINTER_STATUS_OFFLINE,
    PRINTER_STATUS_PAPER_JAM,
    PRINTER_STATUS_PAPER_OUT,
    PRINTER_STATUS_PAUSED,
    PRINTER_STATUS_USER_INTERVENTION,
    VIRTUAL_DRIVER_NAME,
    VIRTUAL_PRINTER_NAME,
    LocalTcpPrintReceiver,
    PhysicalPrinterStatus,
    PrintQueueJob,
    decode_printer_status_flags,
    get_virtual_printer_status,
    inspect_physical_printer_status,
    wake_stalled_queue_jobs,
)
from src.privacy import project_safe_record
from src.single_instance import (
    SingleInstanceGuard,
    SingleInstanceWakeServer,
    notify_existing_instance,
)
from src.ui.main_window import MainWindow
from src.ui.table_model import is_record_safe_printable, resolve_record_status


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestSingleInstancePipeWakeup(unittest.TestCase):
    def test_wake_server_receives_activate_and_files_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_pipe_") as tmp:
            received: list[list[str]] = []
            ev = threading.Event()

            def _on_act(files: list[str]) -> None:
                received.append(files)
                ev.set()

            guard1 = SingleInstanceGuard(tmp)
            self.assertTrue(guard1.acquire())
            srv = SingleInstanceWakeServer(tmp, on_activate=_on_act)
            try:
                self.assertTrue(srv.start())
                time.sleep(0.08)

                # 同目录第二实例抢锁失败后通过命名管道唤醒主实例
                guard2 = SingleInstanceGuard(tmp)
                self.assertFalse(guard2.acquire())
                ok = notify_existing_instance(tmp, files=[r"C:\demo\a.xps"], timeout_ms=1500)
                self.assertTrue(ok)
                self.assertTrue(ev.wait(timeout=2.0))
                self.assertEqual(received, [[r"C:\demo\a.xps"]])
            finally:
                srv.stop()
                guard1.release()
            self.assertFalse(srv.is_running)


class TestPddRealLayoutAndPrivacyFixes(unittest.TestCase):
    def test_pdd_wrapped_20char_lines_and_bracket_quantity(self) -> None:
        # 复现拼多多 76x130mm 热敏面单 20 字硬折行 + 跨行括号 + 【1件】结构（纯合成脱敏样本）
        raw_lines = [
            "春季新款儿童纯棉透气圆领长袖打底衫套装",
            "休闲运动风 蓝白拼色（加厚柔",
            "软款）,120/60 【1件】",
        ]
        items, remark = parse_product_items(raw_lines)
        self.assertEqual(remark, "")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it.quantity, 1)
        self.assertEqual(it.unit, "件")
        self.assertEqual(it.specification, "加厚柔软款")
        self.assertIn("春季新款儿童纯棉透气圆领长袖打底衫套装", it.text)
        self.assertNotIn("（加厚柔;", it.text)

    def test_pdd_split_closing_paren_and_multi_bracket_qty(self) -> None:
        # 折行刚好切在右括号前 + 同单多款【N件】
        raw_single = [
            "秋冬男童保暖加绒防风连帽卫衣外套新款",
            "运动款 浅灰-深蓝,130cm/140cm （130/64",
            "） 【2件】",
        ]
        items1, _ = parse_product_items(raw_single)
        self.assertEqual(len(items1), 1)
        self.assertEqual(items1[0].quantity, 2)
        self.assertEqual(items1[0].unit, "件")
        self.assertEqual(items1[0].specification, "130/64")

        raw_multi = [
            "纯棉短袖T恤 白色/XL 【1件】 休闲长裤 黑色/L 【3条】",
        ]
        items2, _ = parse_product_items(raw_multi)
        self.assertEqual(len(items2), 2)
        self.assertEqual((items2[0].quantity, items2[0].unit), (1, "件"))
        self.assertEqual((items2[1].quantity, items2[1].unit), (3, "条"))

    def test_address_remark_never_leaks_raw_street_address(self) -> None:
        glyphs = [
            GlyphItem("圆通速递 95554", 15, 22, 10),
            GlyphItem("2026/12/15 00:51:52 第1/4个", 0, 51, 9.4),
            GlyphItem("YT9988776655443", 81, 108, 16.4),
            GlyphItem("646-T06-00-229", 43, 138, 28.3),
            GlyphItem("17012345678转8899", 83, 185, 14.1),
            GlyphItem("赵测试 13800138000", 50, 208, 13.1),
            GlyphItem("浙江省杭州市西湖区示范路88号3栋502室勿放快递柜", 50, 221, 13.1),
            GlyphItem("寄", 12, 250, 11.7),
            GlyphItem("测试仓 13900001111", 36, 252, 8.0),
            GlyphItem("纯棉长袖针织衫 米白色（均码） 【1件】", 9.4, 316, 13.1),
        ]
        rec = parse_page(glyphs, "synth_pdd.xps", 1, page_width=816.0, page_height=1056.0)
        # 打印时间行的 第1/4个 绝不误判为子母件
        self.assertFalse(rec.is_multi_piece)
        self.assertEqual(rec.piece_label, "")
        # remark 只保留安全派送提示词，绝不包含门牌街道
        self.assertIn("勿放快递柜", rec.remark)
        self.assertNotIn("示范路88号", rec.remark)
        self.assertNotIn("3栋502室", rec.remark)

        safe = project_safe_record(rec, reveal_pii=False)
        for field in ("remark", "order_remark", "product_info", "address", "recipient", "privacy_phone"):
            val = str(safe.get(field) or "")
            self.assertNotIn("示范路88号", val)
            self.assertNotIn("3栋502室", val)
            self.assertNotIn("13800138000", val)
            self.assertNotIn("17012345678", val)


class TestMultiPieceParcelsAndPrintCountFix(unittest.TestCase):
    def test_child_mother_parcel_not_blocked_as_duplicate_but_same_piece_blocked(self) -> None:
        g1 = [
            GlyphItem("顺丰速运 95338", 15, 22, 10),
            GlyphItem("SF1234567890123", 15, 52, 12),
            GlyphItem("755-A02-01", 15, 115, 26),
            GlyphItem("子母件 1/2", 200, 115, 14),
            GlyphItem("收", 15, 205, 10),
            GlyphItem("钱测试 13700001111", 36, 205, 10),
            GlyphItem("广东省深圳市南山区科技园测试路1号", 36, 225, 10),
            GlyphItem("寄", 15, 305, 10),
            GlyphItem("测试仓", 36, 305, 9),
            GlyphItem("工业配件套装 主箱 【1件】", 15, 365, 10),
        ]
        g2 = [
            GlyphItem("顺丰速运 95338", 15, 22, 10),
            GlyphItem("SF1234567890123", 15, 52, 12),
            GlyphItem("755-A02-01", 15, 115, 26),
            GlyphItem("子母件 2/2", 200, 115, 14),
            GlyphItem("收", 15, 205, 10),
            GlyphItem("钱测试 13700001111", 36, 205, 10),
            GlyphItem("广东省深圳市南山区科技园测试路1号", 36, 225, 10),
            GlyphItem("寄", 15, 305, 10),
            GlyphItem("测试仓", 36, 305, 9),
            GlyphItem("工业配件套装 辅箱 【1件】", 15, 365, 10),
        ]
        r1 = parse_page(g1, "mp.xps", 1, source_path="mp.xps")
        r2 = parse_page(g2, "mp.xps", 2, source_path="mp.xps")
        self.assertTrue(r1.is_multi_piece)
        self.assertEqual(r1.piece_label, "1/2")
        self.assertTrue(r2.is_multi_piece)
        self.assertEqual(r2.piece_label, "2/2")

        # 2/2 相对 1/2 合法放行，不标重复
        is_dup2, _, info2, kind2 = check_record_duplicate_detail(
            r2.tracking_no,
            existing_table_records=[r1],
            history_db=None,
            piece_index=r2.piece_index,
            piece_total=r2.piece_total,
        )
        self.assertFalse(is_dup2)
        self.assertEqual(kind2, "none")
        self.assertEqual(info2, "子母件 2/2")
        self.assertTrue(is_record_safe_printable(r2))
        self.assertEqual(resolve_record_status(r2), ("multi_piece", "子母件 2/2"))

        # 同件号 1/2 再次出现仍严格按重复拦截
        is_dup_same, _, _, kind_same = check_record_duplicate_detail(
            r1.tracking_no,
            existing_table_records=[r1, r2],
            history_db=None,
            piece_index=1,
            piece_total=2,
        )
        self.assertTrue(is_dup_same)
        self.assertEqual(kind_same, "session")

    def test_reconcile_submitted_to_confirmed_does_not_double_count_print_count(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_db_") as tmp:
            db = HistoryDB(Path(tmp) / "history.sqlite")
            try:
                rec = WaybillRecord(
                    source_file="demo.xps",
                    source_path=str(Path(tmp) / "demo.xps"),
                    page=1,
                    page_index=1,
                    carrier="圆通",
                    tracking_no="YT1234567890123",
                    file_sha256="a" * 64,
                )
                db.record_received_batch([rec])

                # 正常提交打印：print_count 变为 1，attempt 状态置为 submitted
                b1 = db.begin_print_batch("idem_1", [rec.page_id], "QR-368BT", channel="gdi")
                db.record_printed_batch([rec], "QR-368BT")
                db.update_batch_attempts(
                    b1["batch_id"],
                    [{"attempt_id": b1["attempts"][0]["attempt_id"], "page_id": rec.page_id, "status": BATCH_STATE_SUBMITTED}],
                    batch_status=BATCH_STATE_SUBMITTED,
                )
                s_after_submit = db.query_tracking_summary("YT1234567890123")
                self.assertIsNotNone(s_after_submit)
                self.assertEqual(s_after_submit.print_count, 1)

                # 在打印台账点击「确认出纸」：状态变为 confirmed，但 print_count 仍应严格保持 1（绝不双算为 2！）
                db.reconcile_batch(b1["batch_id"], "confirmed")
                s_after_confirm = db.query_tracking_summary("YT1234567890123")
                self.assertEqual(s_after_confirm.print_count, 1)

                # 旧批次没有 run_source 逐页凭据，人工确认不再推测历史计数。
                b2 = db.begin_print_batch("idem_2", [rec.page_id], "QR-368BT", channel="gdi")
                db.recover_interrupted_batches()
                db.reconcile_batch(b2["batch_id"], "confirmed")
                s_after_unk = db.query_tracking_summary("YT1234567890123")
                self.assertEqual(s_after_unk.print_count, 1)
                self.assertEqual(db.get_print_batch(b2["batch_id"])["attempts"][0]["status"], "confirmed")
                # In the current format an attempt with page-level evidence
                # is counted once on manual confirmation, even after a retry.
                b3 = db.begin_print_batch("idem_3", [rec.page_id], "OFFLINE", channel="gdi")
                with db.batch_transaction() as conn:
                    conn.execute("INSERT INTO run_source(run,seq,pid,wave,origin,channel) VALUES(?,?,?,?,?,?)",
                                 (b3["batch_id"], 1, rec.page_id, "合成", "demo.xps", "gdi"))
                db.recover_interrupted_batches()
                for _ in range(2):
                    db.reconcile_batch(b3["batch_id"], "confirmed")
                    self.assertEqual(db.query_tracking_summary(rec.tracking_no).print_count, 2)
            finally:
                db.close()


@pytest.mark.usefixtures("formal_session")
class TestPhysicalPrinterPreflightAndTcpHardening(unittest.TestCase):
    def test_decode_printer_status_flags(self) -> None:
        self.assertEqual(decode_printer_status_flags(0, 0), [])
        faults = decode_printer_status_flags(
            PRINTER_STATUS_PAPER_OUT | PRINTER_STATUS_DOOR_OPEN | PRINTER_STATUS_PAUSED,
            PRINTER_ATTRIBUTE_WORK_OFFLINE,
        )
        codes = [c for c, _ in faults]
        labels = [l for _, l in faults]
        self.assertIn("WORK_OFFLINE", codes)
        self.assertIn("PAPER_OUT", codes)
        self.assertIn("DOOR_OPEN", codes)
        self.assertIn("PAUSED", codes)
        self.assertIn("缺纸", labels)
        self.assertIn("舱盖/机门打开", labels)

        faults2 = decode_printer_status_flags(
            PRINTER_STATUS_OFFLINE | PRINTER_STATUS_PAPER_JAM | PRINTER_STATUS_ERROR | PRINTER_STATUS_USER_INTERVENTION,
            0,
        )
        self.assertEqual(
            {c for c, _ in faults2},
            {"OFFLINE", "PAPER_JAM", "ERROR", "USER_INTERVENTION"},
        )

        empty_st = inspect_physical_printer_status("")
        self.assertFalse(empty_st.ok)
        self.assertTrue(empty_st.has_fault)

    def test_wake_stalled_queue_jobs_max_retries_and_exponential_backoff(self) -> None:
        bad_job = PrintQueueJob(
            job_id=99,
            document="bad.xps",
            status=JOB_STATUS_ERROR,
            total_pages=1,
            submitted_key="20261215010000000",
        )
        throttle: dict = {}
        log_records: list[str] = []

        class _ListHandler(logging.Handler):
            def emit(self, record):
                log_records.append(record.getMessage())

        logger = logging.getLogger("test_wake_backoff")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.addHandler(_ListHandler())

        fake_clock = [100.0]

        with (
            mock.patch("src.printer_manager.list_queue_jobs", return_value=[bad_job]),
            mock.patch("src.printer_manager.restart_queue_job", return_value=True) as m_restart,
            mock.patch("src.printer_manager.time.monotonic", side_effect=lambda: fake_clock[0]),
        ):
            # 第 1 次立即唤醒
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [99],
            )
            # 5s 后未过第 1 档退避 (10s) -> 跳过
            fake_clock[0] = 105.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [],
            )
            # 11s 后达到第 2 次唤醒
            fake_clock[0] = 111.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [99],
            )
            # 15s 后未过第 2 档指数退避 (20s) -> 跳过
            fake_clock[0] = 126.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [],
            )
            # 21s 后达到第 3 次（最后一次）唤醒
            fake_clock[0] = 132.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [99],
            )
            # 之后无论隔多久都不再唤醒，且仅记录一次 exhausted 告警
            fake_clock[0] = 500.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [],
            )
            fake_clock[0] = 900.0
            self.assertEqual(
                wake_stalled_queue_jobs("P", throttle_map=throttle, cooldown_sec=10.0, max_retries=3, logger=logger),
                [],
            )
            self.assertEqual(m_restart.call_count, 3)
            exhausted_logs = [m for m in log_records if "offline_job_wake_exhausted" in m]
            self.assertEqual(len(exhausted_logs), 1)

    def test_virtual_printer_status_detects_snmp_and_bidi_drift(self) -> None:
        fake_reg = {
            "Printer Driver": (VIRTUAL_DRIVER_NAME, 1),
            "Port": ("ShunDan_TCP_19000", 1),
            "Attributes": (0x40, 4),
        }

        class _FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake_query(_key, name):
            if name in fake_reg:
                return fake_reg[name]
            raise OSError("missing")

        with (
            mock.patch("src.printer_manager.winreg.OpenKey", return_value=_FakeKey()),
            mock.patch("src.printer_manager.winreg.QueryValueEx", side_effect=_fake_query),
            mock.patch(
                "src.printer_manager._read_tcp_port_registry",
                return_value={"host": "127.0.0.1", "port_number": 19000, "protocol": 1, "snmp_enabled": True},
            ),
            mock.patch("src.printer_manager.get_printer_attributes", return_value=PRINTER_ATTRIBUTE_ENABLE_BIDI),
        ):
            st = get_virtual_printer_status(VIRTUAL_PRINTER_NAME, listener_alive=True)
            self.assertEqual(st.state, "needs_repair")
            self.assertIn("SNMP", st.detail)
            self.assertIn("EnableBIDI", st.detail)

    @pytest.mark.usefixtures("local_gateway")
    def test_tcp_receiver_overflow_caps_archive_size(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_ovf_") as tmp:
            t = Path(tmp)
            alerts: list[str] = []
            recv = LocalTcpPrintReceiver(
                inbox_dir=t / "inbox",
                tcp_port=0,
                log_dir=t / "logs",
                max_payload_bytes=70_000,
                auto_wake_queue=False,
                on_non_xps_alert=alerts.append,
            )
            ok, _ = recv.start()
            self.assertTrue(ok)
            try:
                with socket.create_connection(("127.0.0.1", recv.bound_port), timeout=2.0) as cli:
                    cli.sendall(b"X" * 140_000)
                time.sleep(0.25)
                self.assertTrue(alerts)
                self.assertIn("payload_too_large", alerts[0])
                archived = list((t / "logs" / "non_xps").glob("*.bin"))
                self.assertEqual(len(archived), 1)
                self.assertLessEqual(archived[0].stat().st_size, 1024 * 1024)
            finally:
                recv.close()


@pytest.mark.usefixtures("formal_session")
class TestCleanupAutostartAndPluginSwitch(unittest.TestCase):
    def test_cleanup_confirmed_originals_strictly_protects_unconfirmed_and_recent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="shundan_clean_") as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            inbox.mkdir()
            outside = root / "outside.xps"
            outside.write_bytes(b"OUTSIDE" * 100)

            old_confirmed = inbox / "old_confirmed.xps"
            old_confirmed.write_bytes(b"A" * 4096)

            old_mixed = inbox / "old_mixed.xps"
            old_mixed.write_bytes(b"B" * 4096)

            old_submitted = inbox / "old_submitted.xps"
            old_submitted.write_bytes(b"C" * 4096)

            recent_confirmed = inbox / "recent_confirmed.xps"
            recent_confirmed.write_bytes(b"D" * 4096)

            now = datetime(2026, 12, 15, 12, 0, 0)
            old_dt = now - timedelta(days=20)
            recent_dt = now - timedelta(days=2)
            old_ts = old_dt.timestamp()
            recent_ts = recent_dt.timestamp()
            for f in (old_confirmed, old_mixed, old_submitted, outside):
                os.utime(f, (old_ts, old_ts))
            os.utime(recent_confirmed, (recent_ts, recent_ts))

            db = HistoryDB(root / "history.sqlite")
            try:
                def _add_file(f: Path, h: str, states: list[str], upd_str: str) -> None:
                    db.register_source_file(h, f.name, str(f), received_at=upd_str, status="printed")
                    with db.batch_transaction() as conn:
                        for idx, st in enumerate(states, 1):
                            rec = WaybillRecord(
                                source_file=f.name,
                                source_path=str(f),
                                page=idx,
                                page_index=idx,
                                file_sha256=h,
                                batch_state=st,
                            )
                            pid = db.upsert_page(rec, is_active=True)
                            conn.execute("UPDATE pages SET updated_at = ? WHERE page_id = ?", (upd_str, pid))

                old_s = old_dt.strftime("%Y-%m-%d %H:%M:%S")
                rec_s = recent_dt.strftime("%Y-%m-%d %H:%M:%S")
                _add_file(old_confirmed, "1" * 64, [BATCH_STATE_CONFIRMED, BATCH_STATE_CONFIRMED], old_s)
                _add_file(old_mixed, "2" * 64, [BATCH_STATE_CONFIRMED, BATCH_STATE_PENDING], old_s)
                _add_file(old_submitted, "3" * 64, [BATCH_STATE_SUBMITTED], old_s)
                _add_file(recent_confirmed, "4" * 64, [BATCH_STATE_CONFIRMED], rec_s)
                _add_file(outside, "5" * 64, [BATCH_STATE_CONFIRMED], old_s)

                dry = db.cleanup_confirmed_originals(inbox, retention_days=14, dry_run=True, now=now)
                self.assertEqual(dry["candidate_count"], 1)
                self.assertEqual(dry["deleted_count"], 0)
                self.assertEqual(dry["freed_bytes"], 4096)
                self.assertTrue(old_confirmed.is_file())

                real = db.cleanup_confirmed_originals(inbox, retention_days=14, dry_run=False, now=now)
                self.assertEqual(real["deleted_count"], 1)
                self.assertEqual(real["deleted_files"], ["old_confirmed.xps"])
                self.assertEqual(real["freed_bytes"], 4096)

                self.assertFalse(old_confirmed.exists())
                # 其余全部严格保留！
                self.assertTrue(old_mixed.is_file())
                self.assertTrue(old_submitted.is_file())
                self.assertTrue(recent_confirmed.is_file())
                self.assertTrue(outside.is_file())
            finally:
                db.close()

    def test_autostart_registry_isolated_subkey(self) -> None:
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        from contextlib import nullcontext

        test_subkey = "test-only"
        val_name = "ShunDanTestRun"
        values = {}

        def query(key, name):
            if name not in key:
                raise FileNotFoundError(name)
            return key[name]

        # 不依赖外层隔离脚本。单独跑本用例也不接触宿主注册表。
        with mock.patch("src.autostart.winreg") as registry:
            registry.OpenKey.return_value = nullcontext(values)
            registry.CreateKeyEx.return_value = nullcontext(values)
            registry.QueryValueEx.side_effect = query
            registry.SetValueEx.side_effect = lambda key, name, _, kind, value: key.update({name: (value, kind)})
            registry.DeleteValue.side_effect = lambda key, name: key.pop(name)
            cmd = build_autostart_command(Path(r"D:\demo\顺单聚合打印台.exe"), minimized=True)
            self.assertIn("--minimized", cmd)
            ok, _ = set_autostart_enabled(
                True,
                exe_path=Path(r"D:\demo\顺单聚合打印台.exe"),
                minimized=True,
                value_name=val_name,
                reg_subkey=test_subkey,
            )
            self.assertTrue(ok)
            self.assertTrue(get_autostart_enabled(value_name=val_name, reg_subkey=test_subkey))
            self.assertIn("--minimized", get_autostart_command(value_name=val_name, reg_subkey=test_subkey))

            ok2, _ = set_autostart_enabled(False, value_name=val_name, reg_subkey=test_subkey)
            self.assertTrue(ok2)
            self.assertFalse(get_autostart_enabled(value_name=val_name, reg_subkey=test_subkey))
            self.assertEqual(values, {})

    def test_mainwindow_python_plugins_opt_in_and_preflight_guard(self) -> None:
        _get_app()
        with tempfile.TemporaryDirectory(prefix="shundan_ui_optin_") as tmp:
            base = Path(tmp)
            rules_dir = base / "rules"
            rules_dir.mkdir(parents=True, exist_ok=True)
            (rules_dir / "01_test.json").write_text(
                '{"name": "测试JSON规则", "levels": [{"field": "carrier"}]}',
                encoding="utf-8",
            )
            (rules_dir / "custom_plugin.py").write_text(
                'name = "测试PY插件"\ndef sort_key(r): return (r.orig_order,)\n',
                encoding="utf-8",
            )

            win = MainWindow(
                base_dir=base,
                enable_tray=False,
                enable_harvester=False,
                auto_check_devices=False,
                auto_prompt_unknown=False,
            )
            try:
                # 默认仅加载 JSON 规则，安全跳过 .py 插件
                self.assertEqual([r.name for r in win.external_rules], ["测试JSON规则"])
                self.assertFalse(win._prefs["allow_python_plugins"])
                self.assertFalse(win.page_rules.lbl_py_plugins_notice.isHidden())

                # 在偏好中显式启用 Python 插件后立刻热加载
                win._on_preferences_changed({"allow_python_plugins": True})
                self.assertEqual(
                    sorted(r.name for r in win.external_rules),
                    ["测试JSON规则", "测试PY插件"],
                )
                self.assertTrue(win.page_rules.lbl_py_plugins_notice.isHidden())

                # 打印前物理热敏机状态预检：缺纸/开盖拦截，正常放行
                fault_st = PhysicalPrinterStatus(
                    printer_name="QR-368BT",
                    reachable=True,
                    ok=False,
                    fault_codes=("PAPER_OUT", "DOOR_OPEN"),
                    fault_labels=("缺纸", "舱盖/机门打开"),
                    detail="检测到异常状态：缺纸、舱盖/机门打开",
                )
                ok_st = PhysicalPrinterStatus(
                    printer_name="QR-368BT",
                    reachable=True,
                    ok=True,
                    detail="就绪",
                )
                with mock.patch.object(compat_main_window, "inspect_physical_printer_status", return_value=fault_st):
                    self.assertFalse(win._preflight_physical_printer("QR-368BT"))
                with mock.patch.object(compat_main_window, "inspect_physical_printer_status", return_value=ok_st):
                    self.assertTrue(win._preflight_physical_printer("QR-368BT"))
            finally:
                win.force_quit()
                win.close()


if __name__ == "__main__":
    unittest.main()
