"""本地 TCP 19000 拦截收单通道、离线队列唤醒、状态判定、脚本校验与状态栏恢复专项单元测试。

全程使用本地回环临时端口与 mock Windows Print Spooler，绝不触碰本机真实打印队列或注册表。
"""

from __future__ import annotations

import io
import os
import socket
import tempfile
import threading
import time
import unittest
import pytest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["JUHE_MUTE_BEEP"] = "1"

from PySide6.QtWidgets import QApplication

from src import main_window as compat_main_window
from src import printer_manager as pm
from src.async_jobs import AsyncJobManager
from src.config import (
    DEFAULT_TCP_HOST,
    DEFAULT_TCP_PORT,
    GatewaySettings,
    load_gateway_settings,
    make_tcp_port_name,
    save_gateway_settings,
)
from src.models import WaybillRecord
from src.printer_manager import (
    JOB_CONTROL_RESTART,
    JOB_STATUS_BLOCKED_DEVQ,
    JOB_STATUS_COMPLETE,
    JOB_STATUS_DELETED,
    JOB_STATUS_ERROR,
    JOB_STATUS_OFFLINE,
    JOB_STATUS_PAUSED,
    JOB_STATUS_PRINTED,
    JOB_STATUS_PRINTING,
    JOB_STATUS_RETAINED,
    JOB_STATUS_SPOOLING,
    LocalTcpPrintReceiver,
    PRINTER_CHANGE_SET_PRINTER,
    PrintQueueJob,
    SpoolHarvester,
    VIRTUAL_DRIVER_NAME,
    VirtualPrinterStatus,
    WAIT_OBJECT_0,
    _classify_spool_payload,
    _is_emf_spool_bytes,
    build_install_virtual_printer_script,
    build_uninstall_virtual_printer_script,
    check_virtual_printer_status,
    wake_stalled_queue_jobs,
)
from src.ui.dialogs import DeploymentWizardDialog
from src.ui.main_window import MainWindow
from src.ui.theme import apply_app_theme


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_app_theme(app)
    return app


def _make_minimal_xps_bytes(tracking_no: str = "YT1000000000249") -> bytes:
    buf = io.BytesIO()
    fpage = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">\n'
        f'  <Glyphs FontUri="/f.odttf" FontRenderingEmSize="12" OriginX="10" OriginY="20" UnicodeString="圆通速递 {tracking_no}" />\n'
        "</FixedPage>"
    ).encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Documents/1/Pages/1.fpage", fpage)
        zf.writestr("[Content_Types].xml", "<Types />")
    return buf.getvalue()


def _wait_async(win: MainWindow, app: QApplication, timeout_ms: int = 8000) -> None:
    win.async_jobs.wait_for_done(timeout_ms)
    end = time.monotonic() + timeout_ms / 1000
    for _ in range(5):
        app.processEvents()
    while win.gateway.request and time.monotonic() < end:
        app.processEvents()
        time.sleep(.005)
    assert not win.gateway.request


def _send_tcp_payload(port: int, payload: bytes) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
        if payload:
            s.sendall(payload)


class TestGatewayConfig(unittest.TestCase):
    def test_load_save_normalize_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config" / "settings.json"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("JUHE_TCP_PORT", None)
                default_cfg = load_gateway_settings(cfg_path)
                self.assertEqual(default_cfg.tcp_host, DEFAULT_TCP_HOST)
                self.assertEqual(default_cfg.tcp_port, DEFAULT_TCP_PORT)
                self.assertEqual(default_cfg.port_name, "ShunDan_TCP_19000")

                # 非回环主机自动收敛到 127.0.0.1，非法端口自动回退默认
                custom = GatewaySettings(tcp_host="0.0.0.0", tcp_port=19123)
                self.assertEqual(custom.tcp_host, "127.0.0.1")
                self.assertEqual(custom.tcp_port, 19123)
                self.assertEqual(custom.port_name, "ShunDan_TCP_19123")
                save_gateway_settings(cfg_path, custom)

                reloaded = load_gateway_settings(cfg_path)
                self.assertEqual(reloaded.tcp_port, 19123)

                bad = GatewaySettings(tcp_host="192.0.2.10", tcp_port=80)
                self.assertEqual(bad.tcp_host, "127.0.0.1")
                self.assertEqual(bad.tcp_port, DEFAULT_TCP_PORT)

            with mock.patch.dict(os.environ, {"JUHE_TCP_PORT": "19222"}, clear=False):
                env_cfg = load_gateway_settings(cfg_path)
                self.assertEqual(env_cfg.tcp_port, 19222)


@pytest.mark.usefixtures("formal_session")
@pytest.mark.usefixtures("local_gateway")
class TestLocalTcpPrintReceiver(unittest.TestCase):
    def test_01_single_and_concurrent_xps_delivery_and_zero_pii_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            logs = root / "logs"
            received: list[tuple[Path, str]] = []
            received_ev = threading.Event()
            lock = threading.Lock()

            def _on_job(path: Path, doc: str) -> None:
                with lock:
                    received.append((path, doc))
                    if len(received) >= 5:
                        received_ev.set()

            receiver = LocalTcpPrintReceiver(
                inbox_dir=inbox,
                tcp_port=0,
                log_dir=logs,
                on_job_received=_on_job,
                auto_wake_queue=False,
            )
            try:
                ok, ep = receiver.start()
                self.assertTrue(ok, ep)
                self.assertTrue(receiver.is_listening)
                self.assertGreater(receiver.bound_port, 0)

                # 单笔收单
                p0 = _make_minimal_xps_bytes("YT1111111111110")
                _send_tcp_payload(receiver.bound_port, p0)

                # 并发 4 笔同时推流
                payloads = [_make_minimal_xps_bytes(f"YT111111111111{i}") for i in range(1, 5)]
                threads = [
                    threading.Thread(target=_send_tcp_payload, args=(receiver.bound_port, pl))
                    for pl in payloads
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)

                self.assertTrue(received_ev.wait(timeout=8.0), f"仅收到 {len(received)} 笔")
                self.assertEqual(len(received), 5)
                saved_paths = [p for p, _ in received]
                self.assertEqual(len(set(saved_paths)), 5, "并发收单文件名不可覆盖冲突")
                for sp in saved_paths:
                    self.assertTrue(sp.is_file())
                    self.assertEqual(sp.suffix, ".xps")
                    self.assertTrue(sp.read_bytes().startswith(b"PK\x03\x04"))
                # 无残留 .tmp 临时文件
                self.assertEqual(list(inbox.glob("*.tmp")), [])

                # 诊断日志零 PII 且包含完整字节与魔数记录
                log_txt = receiver.log_path.read_text(encoding="utf-8")
                self.assertIn("tcp_receiver_started", log_txt)
                self.assertIn("tcp_xps_received", log_txt)
                self.assertIn("magic=504b0304", log_txt)
                self.assertNotIn("YT1111111111110", log_txt)
            finally:
                receiver.close()

            # 优雅退出后端口立刻释放可重新绑定
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind(("127.0.0.1", receiver.bound_port))
            finally:
                probe.close()

    def test_02_empty_connection_ignored_and_truncated_or_non_xps_archived_and_alerted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            logs = root / "logs"
            received: list[tuple[Path, str]] = []
            alerts: list[str] = []
            alert_ev = threading.Event()

            def _on_alert(msg: str) -> None:
                alerts.append(msg)
                if len(alerts) >= 2:
                    alert_ev.set()

            receiver = LocalTcpPrintReceiver(
                inbox_dir=inbox,
                tcp_port=0,
                log_dir=logs,
                on_job_received=lambda p, d: received.append((p, d)),
                on_non_xps_alert=_on_alert,
                auto_wake_queue=False,
            )
            try:
                ok, _ = receiver.start()
                self.assertTrue(ok)

                # 1. 0 字节探针 / JOB_CONTROL_RESTART 重置连接 -> 静默忽略，不告警不落盘
                _send_tcp_payload(receiver.bound_port, b"")
                time.sleep(0.15)
                self.assertEqual(received, [])
                self.assertEqual(alerts, [])

                # 2. 截断 XPS 残包 -> 留档 logs/non_xps 并告警
                _send_tcp_payload(receiver.bound_port, b"PK\x03\x04truncated_stream_bytes")

                # 3. 非 XPS 字节流 -> 留档 logs/non_xps 并告警
                _send_tcp_payload(receiver.bound_port, b"SIZE 76 mm,130 mm\r\nCLS\r\nPRINT 1,1\r\n")

                self.assertTrue(alert_ev.wait(timeout=5.0), f"仅收到 {len(alerts)} 条告警")
                self.assertEqual(received, [])
                self.assertEqual(list(inbox.glob("*.xps")), [])
                archived = sorted(receiver.non_xps_dir.glob("non_xps_*.bin"))
                self.assertEqual(len(archived), 2)

                log_txt = receiver.log_path.read_text(encoding="utf-8")
                self.assertIn("tcp_empty_connection", log_txt)
                self.assertIn("tcp_non_xps_received", log_txt)
                self.assertIn("incomplete_xps", log_txt)
                self.assertIn("non_xps_payload", log_txt)
            finally:
                receiver.close()

    def test_03_port_conflict_reports_clear_error_without_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 先占用一个本地回环端口模拟端口冲突
            blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]

            status_errors: list[str] = []
            receiver = LocalTcpPrintReceiver(
                inbox_dir=root / "inbox",
                tcp_port=busy_port,
                log_dir=root / "logs",
                on_status_error=status_errors.append,
                auto_wake_queue=False,
            )
            try:
                ok, msg = receiver.start()
                self.assertFalse(ok)
                self.assertFalse(receiver.is_listening)
                self.assertIn(str(busy_port), msg)
                self.assertIn("核对占用程序", msg)
                self.assertEqual(len(status_errors), 1)
                log_txt = receiver.log_path.read_text(encoding="utf-8")
                self.assertIn("tcp_listen_failed", log_txt)
            finally:
                receiver.close()
                blocker.close()


@pytest.mark.usefixtures("formal_session")
class TestOfflineWakeAndStatusAndScripts(unittest.TestCase):
    def test_01_wake_stalled_queue_jobs_filters_and_debounces(self) -> None:
        jobs = [
            PrintQueueJob(1, "doc_err", JOB_STATUS_ERROR, 1, "20261215000001000", "RAW"),
            PrintQueueJob(2, "doc_off", JOB_STATUS_OFFLINE, 1, "20261215000002000", "RAW"),
            PrintQueueJob(3, "doc_pause", JOB_STATUS_PAUSED, 1, "20261215000003000", "RAW"),
            PrintQueueJob(4, "doc_blk", JOB_STATUS_BLOCKED_DEVQ, 1, "20261215000004000", "RAW"),
            PrintQueueJob(5, "doc_prt", JOB_STATUS_PRINTING | JOB_STATUS_RETAINED, 1, "20261215000005000", "RAW"),
            PrintQueueJob(6, "doc_spl", JOB_STATUS_SPOOLING, 1, "20261215000006000", "RAW"),
            PrintQueueJob(7, "doc_del", JOB_STATUS_DELETED | JOB_STATUS_ERROR, 1, "20261215000007000", "RAW"),
        ]
        throttle: dict[tuple[int, str], float] = {}
        with (
            mock.patch.object(pm, "list_queue_jobs", return_value=jobs),
            mock.patch.object(pm, "restart_queue_job", return_value=True) as mock_restart,
        ):
            # 普通巡检：唤醒 ERROR/OFFLINE/PAUSED/BLOCKED，不唤醒正常 PRINTING / SPOOLING / DELETED
            woken1 = wake_stalled_queue_jobs(
                "MockPrinter",
                include_printing=False,
                throttle_map=throttle,
                cooldown_sec=30.0,
            )
            self.assertEqual(woken1, [1, 2, 3, 4])

            # 冷却期内重复调用：防抖拦截 1..4；开启 include_printing 后仅补唤醒 5
            woken2 = wake_stalled_queue_jobs(
                "MockPrinter",
                include_printing=True,
                throttle_map=throttle,
                cooldown_sec=30.0,
            )
            self.assertEqual(woken2, [5])
            self.assertEqual(mock_restart.call_count, 5)

    def test_02_restart_queue_job_calls_setjobw_restart(self) -> None:
        fake_api = mock.MagicMock()
        fake_api.SetJobW.return_value = 1
        with (
            mock.patch.object(pm, "_open_printer", return_value=777),
            mock.patch.object(pm, "_api", return_value=fake_api),
        ):
            ok = pm.restart_queue_job("MockPrinter", 42)
        self.assertTrue(ok)
        fake_api.SetJobW.assert_called_once_with(777, 42, 0, None, JOB_CONTROL_RESTART)
        fake_api.ClosePrinter.assert_called_once_with(777)

    def test_03_virtual_printer_status_distinguishes_tcp_nul_listener_error_and_uninstalled(self) -> None:
        class _FakeRegKey:
            def __init__(self, vals: dict[str, object]):
                self._vals = vals

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _make_reg_mocks(vals: dict[str, object]):
            def _open_key(_hkey, _subkey):
                return _FakeRegKey(vals)

            def _query_val(key, name):
                if name not in key._vals:
                    raise OSError("missing")
                return key._vals[name], 1

            return _open_key, _query_val

        # 1. TCP 19000 正常就绪（KeepPrintedJobs=False 仍 100% 就绪）
        ok_open, ok_q = _make_reg_mocks({
            "Printer Driver": VIRTUAL_DRIVER_NAME,
            "Port": "ShunDan_TCP_19000",
            "Attributes": 0x40,  # KeepPrintedJobs=False
        })
        with (
            mock.patch.object(pm.winreg, "OpenKey", side_effect=ok_open),
            mock.patch.object(pm.winreg, "QueryValueEx", side_effect=ok_q),
            mock.patch.object(pm, "get_printer_attributes", return_value=0x40),
            mock.patch.object(
                pm,
                "_read_tcp_port_registry",
                return_value={"host": "127.0.0.1", "port_number": 19000, "protocol": 1, "snmp_enabled": False},
            ),
        ):
            st_ready = check_virtual_printer_status(expected_port=19000, listener_alive=True)
            self.assertEqual(st_ready.state, "tcp_ready")
            self.assertTrue(st_ready.is_tcp_ready)
            self.assertFalse(st_ready.keep_printed_jobs)
            self.assertIn("127.0.0.1:19000", st_ready.detail)

            # 2. TCP 端口正常但本地监听异常/被占用
            st_err = check_virtual_printer_status(
                expected_port=19000, listener_alive=False, listener_error="端口 19000 被占用"
            )
            self.assertEqual(st_err.state, "listener_error")
            self.assertIn("端口 19000 被占用", st_err.detail)

        # 3. 旧版 NUL 通道（建议升级至 TCP 19000）
        nul_open, nul_q = _make_reg_mocks({
            "Printer Driver": VIRTUAL_DRIVER_NAME,
            "Port": "NUL",
            "Attributes": 0x140,
        })
        with (
            mock.patch.object(pm.winreg, "OpenKey", side_effect=nul_open),
            mock.patch.object(pm.winreg, "QueryValueEx", side_effect=nul_q),
            mock.patch.object(pm, "get_printer_attributes", return_value=0x140),
        ):
            st_nul = check_virtual_printer_status(expected_port=19000, listener_alive=True)
            self.assertEqual(st_nul.state, "legacy_nul")
            self.assertEqual(st_nul.mode, "legacy_nul")
            self.assertIn("旧版 NUL", st_nul.detail)
            self.assertIn("19000", st_nul.detail)

        # 4. 只有键不存在才能判为未安装。查询失败不应触发安装。
        for error in (OSError("query failed"), PermissionError("denied")):
            with mock.patch.object(pm.winreg, "OpenKey", side_effect=error):
                unknown = check_virtual_printer_status(expected_port=19000, listener_alive=True)
                self.assertEqual(unknown.state, "queue_error")
                self.assertFalse(unknown.can_configure)
        with mock.patch.object(pm.winreg, "OpenKey", side_effect=FileNotFoundError("not found")):
            st_none = check_virtual_printer_status(expected_port=19000, listener_alive=True)
            self.assertFalse(st_none.installed)
            self.assertEqual(st_none.state, "not_installed")

    def test_04_install_and_uninstall_scripts_use_tcp_19000_and_protect_real_printers(self) -> None:
        inst_script = build_install_virtual_printer_script(tcp_host="127.0.0.1", tcp_port=19000)
        self.assertIn("ShunDan_TCP_19000", inst_script)
        self.assertIn("Add-PrinterPort -Name $portName -PrinterHostAddress $tcpHost -PortNumber $tcpPort", inst_script)
        self.assertIn("Set-Printer -Name $printerName -PortName $portName", inst_script)
        self.assertIn("Set-Printer -Name $printerName -KeepPrintedJobs $false", inst_script)
        self.assertIn("EnableBIDI = $false", inst_script)
        self.assertIn("SNMPEnabled = $false", inst_script)
        self.assertIn("SetDefaultPrinter", inst_script)
        # 不再依赖自定义 SpoolDirectory ACL 或强制重启 Spooler
        self.assertNotIn("Restart-Service Spooler", inst_script)
        self.assertNotIn("icacls", inst_script)

        uninst_script = build_uninstall_virtual_printer_script(tcp_port=19000)
        self.assertIn("ShunDan_TCP_19000", uninst_script)
        self.assertIn("Remove-Printer -Name $printerName", uninst_script)
        self.assertIn("Remove-PrinterPort -Name $pName", uninst_script)
        # 严格正则保护，仅清理 ShunDan_TCP_<数字> 端口，绝不触动 USB001 等真机端口
        self.assertIn("ShunDan_TCP_\\d+$", uninst_script)
        self.assertNotIn("USB001", uninst_script)
        self.assertNotIn("QR-368BT", uninst_script)

        with mock.patch.object(pm, "_run_elevated_powershell", return_value=(True, "OK")) as mock_ps:
            ok, msg = pm.install_or_repair_virtual_printer(Path("spool"), tcp_port=19000)
            self.assertTrue(ok)
            self.assertEqual(msg, "OK")
            mock_ps.assert_called_once()

    def test_05_async_jobs_default_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / "spool"
            app = _get_qapp()
            mgr = AsyncJobManager()
            results: list[tuple[str, object]] = []
            mgr.printer_task_finished.connect(lambda _jid, act, res: results.append((act, res)))
            try:
                with (
                    mock.patch.object(pm, "install_or_repair_virtual_printer", return_value=(True, "repaired")) as m_inst,
                    mock.patch.object(pm, "harvest_completed_jobs", return_value=[]) as m_harv,
                ):
                    mgr.submit_printer_task("install_virtual", kwargs={"spool_dir": spool})
                    mgr.submit_printer_task("harvest_jobs", kwargs={"inbox_dir": Path(tmp) / "inbox"})
                    mgr.wait_for_done(5000)
                    for _ in range(5):
                        app.processEvents()
                m_inst.assert_called_once()
                m_harv.assert_called_once()
                self.assertEqual(dict(results)["install_virtual"], (True, "repaired"))
                self.assertEqual(dict(results)["harvest_jobs"], [])
            finally:
                mgr.shutdown()


@pytest.mark.usefixtures("formal_session")
class TestHarvesterLegacyAndOrphanFallback(unittest.TestCase):
    def test_01_classify_spool_payload_xps_emf_raw_and_retained(self) -> None:
        xps_bytes = _make_minimal_xps_bytes()
        self.assertEqual(_classify_spool_payload(xps_bytes, "RAW", JOB_STATUS_PRINTED), (".xps", "complete_xps"))
        self.assertEqual(_classify_spool_payload(b"PK\x03\x04partial", "RAW", JOB_STATUS_PRINTED), (None, "incomplete_xps_wait"))

        emf_bytes = b"\x01\x00\x00\x00" + (b"\x00" * 36) + b" EMF" + (b"\x00" * 32)
        self.assertTrue(_is_emf_spool_bytes(emf_bytes, "RAW"))
        self.assertEqual(_classify_spool_payload(emf_bytes, "RAW", JOB_STATUS_PRINTED), (None, "emf_not_xps_skip"))
        self.assertEqual(_classify_spool_payload(b"ANYDATA", "NT EMF 1.008", JOB_STATUS_PRINTED), (None, "emf_not_xps_skip"))

        tspl = b"SIZE 76 mm,130 mm\r\nCLS\r\nPRINT 1,1\r\n"
        self.assertEqual(_classify_spool_payload(tspl, "RAW", JOB_STATUS_RETAINED), (".raw", "completed_raw"))
        self.assertEqual(_classify_spool_payload(tspl, "RAW", JOB_STATUS_COMPLETE), (".raw", "completed_raw"))
        self.assertEqual(_classify_spool_payload(tspl, "RAW", 0), (None, "not_ready_wait"))

    @pytest.mark.usefixtures("synthetic_spool")
    def test_02_orphan_spl_fallback_harvests_after_two_stable_observations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            spool = root / "spool"
            spool.mkdir()
            xps_bytes = _make_minimal_xps_bytes("YT1000000000243")
            spl_file = spool / "00009.SPL"
            shd_file = spool / "00009.SHD"
            spl_file.write_bytes(xps_bytes)
            shd_file.write_bytes(b"SHD_DUMMY")

            harvester = SpoolHarvester(
                inbox_dir=inbox,
                fallback_spool_dir=spool,
                printer_name="MockVirtualPrinter",
                log_dir=root / "logs",
                auto_heal_retention=False,
            )
            try:
                with (
                    mock.patch.object(pm, "list_queue_jobs", return_value=[]),
                    mock.patch.object(pm, "get_configured_spool_dir", return_value=spool),
                ):
                    first = harvester.poll_once()
                    self.assertEqual(first, [])
                    second = harvester.poll_once()
                    self.assertEqual(len(second), 1)
                    self.assertTrue(second[0][0].is_file())
                    self.assertFalse(spl_file.exists())
                    self.assertFalse(shd_file.exists())
                log_txt = harvester.log_path.read_text(encoding="utf-8")
                self.assertIn("orphan_harvested", log_txt)
            finally:
                harvester.close()

    def test_03_legacy_watch_loop_still_logs_exceptions_and_heals_if_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            harvester = SpoolHarvester(
                inbox_dir=root / "inbox",
                fallback_spool_dir=root / "spool",
                printer_name="MockVirtualPrinter",
                log_dir=root / "logs",
                auto_heal_retention=True,
            )
            stop = threading.Event()
            heal_calls = 0

            def _fake_heal():
                nonlocal heal_calls
                heal_calls += 1
                if heal_calls >= 2:
                    stop.set()
                return True, heal_calls == 2, "repaired"

            fake_api = mock.MagicMock()
            fake_api.FindFirstPrinterChangeNotification.return_value = 12345

            def _fake_next(_chg, changed_ptr, _opt, _info):
                changed_ptr._obj.value = PRINTER_CHANGE_SET_PRINTER
                return 1

            fake_api.FindNextPrinterChangeNotification.side_effect = _fake_next
            fake_k32 = mock.MagicMock()
            fake_k32.WaitForSingleObject.return_value = WAIT_OBJECT_0

            try:
                with (
                    mock.patch.object(pm, "_api", return_value=fake_api),
                    mock.patch.object(pm, "_kernel32_api", return_value=fake_k32),
                    mock.patch.object(pm, "_open_printer", return_value=999),
                    mock.patch.object(harvester, "heal_retention_if_needed", side_effect=_fake_heal),
                    mock.patch.object(harvester, "poll_once", side_effect=RuntimeError("boom_test_err")),
                ):
                    harvester.watch_loop(stop, lambda _p, _d: None, poll_interval=0.05)

                self.assertGreaterEqual(heal_calls, 1)
                log_txt = harvester.log_path.read_text(encoding="utf-8")
                self.assertIn("poll_once_unhandled_exception", log_txt)
                self.assertIn("boom_test_err", log_txt)
            finally:
                harvester.close()


@pytest.mark.usefixtures("formal_session")
@pytest.mark.usefixtures("local_gateway")
class TestMainWindowTcpIntegrationAndStatusBar(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _get_qapp()
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name) / "appdata"
        # Match the isolated listener. A queue targeting a different port
        # must no longer be treated as ready or trigger a fresh installation.
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        self.ready_status = VirtualPrinterStatus(
            installed=True,
            driver_ok=True,
            keep_printed_jobs=False,
            port_name=make_tcp_port_name(self.port),
            spool_dir=None,
            detail="本地 TCP 拦截通道就绪（127.0.0.1:19000 · 端口 ShunDan_TCP_19000）",
            mode="tcp",
            tcp_host="127.0.0.1",
            tcp_port=self.port,
            tcp_port_ok=True,
            listener_alive=True,
            state="tcp_ready",
        )
        self.missing = VirtualPrinterStatus(False, False, False, "", None, "未部署",
                                            tcp_port=self.port, listener_alive=True, state="not_installed")
        self._patches = [
            mock.patch.object(compat_main_window, "get_virtual_printer_status", return_value=self.ready_status),
            mock.patch.object(compat_main_window, "list_printers", return_value=["Thermal_76x130"]),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_tcp_push_into_mainwindow_imports_waybill_and_releases_port_on_quit(self) -> None:
        win = MainWindow(
            base_dir=self.base_dir,
            enable_tray=False,
            enable_harvester=True,
            auto_check_devices=True,
            tcp_port=self.port,
        )
        bound_port = win._tcp_receiver.bound_port
        try:
            self.assertTrue(win._tcp_receiver.is_listening)
            self.assertGreater(bound_port, 0)
            _wait_async(win, self.app)
            self.assertIn(f"127.0.0.1:{self.port}", win.lbl_hb_sub.text())
            self.assertIn("TCP", win.lbl_hb_title.text())

            # 通过本地 TCP 推入一份标准 XPS -> Qt 跨线程信号自动异步导入表格
            _send_tcp_payload(bound_port, _make_minimal_xps_bytes("YT8899001122334"))
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and len(win.records) < 1:
                self.app.processEvents()
                time.sleep(0.05)
            _wait_async(win, self.app)

            self.assertEqual(len(win.records), 1)
            self.assertEqual(win.records[0].tracking_no, "YT8899001122334")
            self.assertEqual(win.records[0].carrier, "圆通")
        finally:
            win.force_quit()
            self.app.processEvents()

        # 退出后 TCP 监听彻底释放，0 残留
        self.assertFalse(win._tcp_receiver.is_listening)
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", bound_port))
        finally:
            probe.close()

    def test_02_install_virtual_rechecks_device_and_keeps_tcp_listener(self) -> None:
        with mock.patch.object(
            compat_main_window,
            "install_or_repair_virtual_printer",
            return_value=(True, "虚拟打印机已就绪 (TCP 127.0.0.1:19000)"),
        ):
            win = MainWindow(
                base_dir=self.base_dir,
                enable_tray=False,
                enable_harvester=True,
                auto_check_devices=True,
                tcp_port=self.port,
            )
            try:
                _wait_async(win, self.app)
                with mock.patch.object(win, "refresh_virtual_printer_status_async", wraps=win.refresh_virtual_printer_status_async) as refresh:
                    # An already-ready queue must never trigger another installation.
                    self.assertEqual(win.install_virtual_printer_async(), "")
                    with mock.patch.object(compat_main_window, "get_virtual_printer_status",
                                           side_effect=[self.missing, self.missing, self.ready_status]):
                        win.refresh_virtual_printer_status_async()
                        _wait_async(win, self.app)
                        refresh.reset_mock()
                        self.assertTrue(win.install_virtual_printer_async())
                        self.assertIn("正在后台安装/修复", win.lbl_status_left.text())
                        _wait_async(win, self.app)
                        self.assertNotIn("正在后台安装/修复", win.lbl_status_left.text())
                        refresh.assert_called()
                        _wait_async(win, self.app)  # queue & listener check launched by completion
                    self.assertNotIn("正在复核", win.lbl_status_left.text())
                    self.assertTrue(win._tcp_receiver.is_listening)
                    self.assertEqual(win._last_virtual_status.state, "tcp_ready")
                    self.assertIn(f"127.0.0.1:{self.port}", win.lbl_hb_sub.text())
            finally:
                win.force_quit()
                self.app.processEvents()

    def test_03_ui_renders_legacy_nul_and_listener_error_and_restores_async_status_bar(self) -> None:
        win = MainWindow(
            base_dir=self.base_dir,
            enable_tray=False,
            enable_harvester=True,
            tcp_port=self.port,
            auto_check_devices=True,
        )
        try:
            _wait_async(win, self.app)

            # 旧版 NUL 通道状态展示
            legacy_st = VirtualPrinterStatus(
                installed=True,
                driver_ok=True,
                keep_printed_jobs=True,
                port_name="NUL",
                spool_dir=self.base_dir / "spool",
                detail="旧版 NUL 通道（建议点击一键修复升级至 TCP 127.0.0.1:19000）",
                mode="legacy_nul",
                tcp_port=19000,
                state="legacy_nul",
            )
            win._apply_virtual_status(legacy_st)
            self.assertIn("旧版 NUL", win.lbl_hb_title.text())
            self.assertIn("旧版 NUL", win.page_settings.lbl_vp_badge.text())

            wiz = DeploymentWizardDialog(self.base_dir / "spool", initial_status=legacy_st)
            self.assertIn("旧版 NUL", wiz._badge_check_queue.text())
            self.assertIn("127.0.0.1:19000", wiz.lbl_check_spool.text())
            wiz.close()

            # 端口监听异常状态展示
            err_st = VirtualPrinterStatus(
                installed=True,
                driver_ok=True,
                keep_printed_jobs=False,
                port_name="ShunDan_TCP_19000",
                spool_dir=None,
                detail="端口监听异常（127.0.0.1:19000）：被占用",
                mode="tcp",
                tcp_port=19000,
                tcp_port_ok=True,
                listener_alive=False,
                listener_error="被占用",
                state="listener_error",
            )
            win._apply_virtual_status(err_st)
            self.assertIn("异常", win.lbl_hb_title.text())
            self.assertIn("监听异常", win.page_settings.lbl_vp_badge.text())

            # 安装失败与其它异步回调后状态栏正确复位
            with mock.patch.object(
                compat_main_window,
                "install_or_repair_virtual_printer",
                return_value=(False, "已取消管理员授权"),
            ):
                # A listener fault alone must not request Windows consent.
                self.assertEqual(win.install_virtual_printer_async(), "")
                _wait_async(win, self.app)
                with mock.patch.object(compat_main_window, "get_virtual_printer_status", return_value=self.missing):
                    win.refresh_virtual_printer_status_async()
                    _wait_async(win, self.app)
                    self.assertTrue(win.install_virtual_printer_async())
                    _wait_async(win, self.app)
                self.assertNotIn("正在后台安装/修复", win.lbl_status_left.text())
                self.assertIn("已取消管理员授权", win.lbl_status_left.text())

            win.lbl_status_left.setText("正在后台解析面单文件…")
            win._on_async_import_finished("imp_1", {"cancelled": False, "records": [], "skipped_files": [], "errors": []})
            self.assertNotIn("正在后台解析", win.lbl_status_left.text())
            self.assertIn("就绪", win.lbl_status_left.text())

            win.lbl_status_left.setText("正在后台重新识别 pg_001…")
            rec = WaybillRecord(page_id="pg_001", carrier="圆通", tracking_no="YT1000000000249")
            win._on_async_reprocess_finished("reproc_1", "pg_001", rec)
            self.assertNotIn("正在后台重新识别", win.lbl_status_left.text())
            self.assertIn("就绪", win.lbl_status_left.text())

            win.lbl_status_left.setText("正在后台提交 10 张面单…")
            win._on_async_reprocess_finished("reproc_1", "pg_001", rec)
            self.assertEqual(win.lbl_status_left.text(), "正在后台提交 10 张面单…")
            win._on_async_print_finished("prt_1", {"ok": True, "batch_id": "bat_test01"})
            self.assertNotIn("正在后台提交", win.lbl_status_left.text())
            self.assertIn("bat_test01", win.lbl_status_left.text())

            win._on_tcp_receiver_alert("端口 19000 被占用")
            self.assertIn("端口 19000 被占用", win.lbl_status_left.text())
            _wait_async(win, self.app)
        finally:
            win.force_quit()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
