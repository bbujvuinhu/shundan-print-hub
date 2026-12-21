"""隔离模式的安全边界，仅操作临时样本。"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from src import runtime as rt
from src.paths import get_base_dir, save_storage_root


@pytest.mark.parametrize("override", [False, True])
def test_double_click_ignores_old_storage_before_any_write(tmp_path, monkeypatch, override):
    monkeypatch.delenv("SHUNDAN_ISOLATED_SMOKE_TEST", raising=False)
    monkeypatch.delenv("JUHE_BASE_DIR", raising=False)
    app = tmp_path / "app"
    old = tmp_path / "original"
    save_storage_root(old, app_dir=app)
    if override:
        monkeypatch.setenv("JUHE_BASE_DIR", str(old))
    with patch("src.paths.get_app_dir", return_value=app):
        assert get_base_dir() == app / rt.TRIAL
    assert not old.exists()


def test_plain_window_stays_offline_even_when_restarted(tmp_path):
    from PySide6.QtWidgets import QApplication
    from src.ui.main_window import MainWindow
    app = QApplication.instance() or QApplication([])
    with (patch("src.ui.main_window.get_autostart_enabled", return_value=False) as auto,
          patch("src.printer_manager.LocalTcpPrintReceiver.start", return_value=(True, "fake")) as start,
          patch.object(MainWindow, "_start_harvester_thread") as scan,
          patch.object(MainWindow, "refresh_target_printers_async") as devices,
          patch.object(MainWindow, "refresh_virtual_printer_status_async") as virtual):
        win = MainWindow(tmp_path, enable_tray=False)
        try:
            win.restart_harvester()
            assert [f.call_count for f in (auto, start, scan, devices, virtual)] == [0] * 5
            assert "试用" in win.windowTitle() and "未接入正式收单" in win.windowTitle()
        finally:
            win.force_quit()
            app.processEvents()


def test_marker_link_and_alias_rejected_before_write(tmp_path):
    from src import runtime as rt
    old = tmp_path/"old"
    src = old/"data/history.sqlite"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"untouched")
    with pytest.raises(ValueError):
        rt.claim(old,"trial")
    with pytest.raises(ValueError):
        rt.claim(tmp_path/"trial"/".."/"old","trial")
    with pytest.raises(ValueError):
        rt.claim(tmp_path/"old.","trial")
    root = rt.claim(tmp_path/"new","trial")
    with pytest.raises(ValueError):
        rt.claim(root,"formal")
    if os.name=="nt":
        import subprocess
        junction = root/"data"
        subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",
                        "New-Item -ItemType Junction -Path $env:TEST_LINK -Target $env:TEST_TARGET"],
                       check=True, env=dict(os.environ,TEST_LINK=str(junction),TEST_TARGET=str(src.parent)),
                       creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            with pytest.raises(ValueError,match="联接"):
                rt.claim(root,"trial")
        finally:
            junction.rmdir()
    (root/"data").mkdir()
    (root/"data/history.sqlite").hardlink_to(src)
    with pytest.raises(ValueError,match="硬链接"):
        rt.claim(root,"trial")
    assert src.read_bytes()==b"untouched" and not (old/rt.MARK).exists()


def test_formal_denied_when_occupied_unknown_or_cancelled(tmp_path, monkeypatch, mock_reservation):
    from src import runtime as rt
    monkeypatch.delenv("SHUNDAN_ISOLATED_SMOKE_TEST",raising=False)
    from unittest.mock import Mock
    ask = Mock(return_value=False)
    def launch():
        rt.prepare(tmp_path,tmp_path/rt.TRIAL,str(tmp_path/rt.LIVE),ask)
    with patch("socket.socket") as sock:
        for state in [rt.Ownership(unknown=True),rt.Ownership(((131,"old.exe"),)),
                      rt.Ownership(others=((132,"old.exe"),))]:
            with patch.object(rt,"inspect_owner",return_value=state), pytest.raises(PermissionError):
                launch()
        ask.assert_not_called()
        with patch.object(rt,"inspect_owner",return_value=rt.Ownership()),pytest.raises(SystemExit):
            launch()
        ask.return_value=True
        with patch.object(rt,"inspect_owner",side_effect=[rt.Ownership(),rt.Ownership(unknown=True)]):
            with pytest.raises(PermissionError):
                launch()
        sock.assert_not_called()
    assert not (tmp_path/rt.LIVE).exists() and not rt.formal()


def test_free_port_requires_confirmation_and_exclusive_reservation(tmp_path, monkeypatch, mock_reservation):
    from src import runtime as rt
    import socket
    monkeypatch.delenv("SHUNDAN_ISOLATED_SMOKE_TEST",raising=False)
    with (patch.object(rt,"_root",None),patch.object(rt,"_formal",False), patch.object(rt,"_reservation",None),
          patch.object(rt,"inspect_owner",return_value=rt.Ownership()),patch("socket.socket") as sock):
        rt.prepare(tmp_path,tmp_path/rt.TRIAL,None,None)
        assert not rt.formal()
        sock.assert_not_called()
    with (patch.object(rt,"_root",None),patch.object(rt,"_formal",False),patch.object(rt,"_reservation",None),
          patch.object(rt,"inspect_owner",return_value=rt.Ownership()),patch("socket.socket") as sock):
        sock.return_value.bind.side_effect=OSError("race")
        with pytest.raises(OSError):
            rt.prepare(tmp_path,tmp_path/rt.TRIAL,str(tmp_path/rt.LIVE),lambda p:True)
        assert not (tmp_path/rt.LIVE).exists()
        sock.return_value.bind.side_effect=None
        rt.prepare(tmp_path,tmp_path/rt.TRIAL,str(tmp_path/rt.LIVE),lambda p:True)
        assert rt.formal() and rt.take_reservation() is sock.return_value and rt.take_reservation() is None
        sock.return_value.setsockopt.assert_called_with(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        sock.return_value.bind.assert_called_with(("127.0.0.1",19000))
        sock.return_value.listen.assert_not_called()


def test_trial_blocks_native_shortcuts_workers_reprint_and_shipment(tmp_path, local_gateway, synthetic_spool):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from PySide6.QtCore import Qt
    from src.ui.main_window import MainWindow
    from src.ui.dialogs import BatchPrintConfirmDialog
    from src.batch_printer import execute_batch_print
    from src.thermal_print import PrintRejected
    from src.ui.dispatch_smoke import _synthetic
    from src.printer_manager import SpoolHarvester, LocalTcpPrintReceiver
    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path/"trial")
    win.show()
    win.activateWindow()
    app.processEvents()
    try:
        assert win._harvester is win._tcp_receiver is None and not win.page_thermal.printer.enabled
        path, _ = _synthetic(tmp_path/"demo")
        win.load_xps_files([path],allow_duplicate_prompt=False)
        win.table_view.select_all_visible()
        with (patch.object(BatchPrintConfirmDialog,"exec",return_value=BatchPrintConfirmDialog.DialogCode.Accepted) as pre,
              patch.object(BatchPrintConfirmDialog,"get_confirmed_records",return_value=win.records),
              patch.object(win,"_preflight_physical_printer") as probe,
              patch.object(win.async_jobs,"submit_print") as submit):
            QTest.keyClick(win.table_view,Qt.Key.Key_P,Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            pre.assert_called_once()
            submit.assert_not_called()
            probe.assert_not_called()
        for action in (lambda:win.shipping.event("fake","已发"),lambda:win.shipping.registered_print("x",["a"]),
                       lambda:win.async_jobs.submit_print(win.records,"fake"),
                       lambda:win.async_jobs.submit_printer_task("harvest_jobs"),
                       lambda:execute_batch_print(win.records,"fake"),
                       lambda:win.print_selected_to("fake"),
                       lambda:win.execute_reprint_records(win.records,target_printer="fake"),
                       lambda:win.print_calibration_page("fake",None),
                       lambda:win.change_storage_root(tmp_path/"danger"),
                       lambda:LocalTcpPrintReceiver.start(None),lambda:SpoolHarvester.poll_once(None),
                       lambda:SpoolHarvester.scan_orphan_spl_files(None, active_job_ids=set())):
            with pytest.raises(PermissionError):
                action()
        with pytest.raises(PrintRejected):
            win.page_thermal.printer.discover()
        assert not win.history_db.list_print_batches() and not (tmp_path/"danger").exists()
    finally:
        win.force_quit()
        app.processEvents()


def test_formal_receiver_losing_race_returns_error(tmp_path, local_gateway):
    from src.printer_manager import LocalTcpPrintReceiver
    from src import runtime
    with patch.object(runtime,"_formal",True),patch.object(runtime,"_root",tmp_path),\
         patch.object(runtime,"reserve",side_effect=PermissionError("归属未知")):
        receiver = LocalTcpPrintReceiver(tmp_path)
        ok, reason=receiver.start()
        assert not ok and "归属未知" in reason and not receiver.is_listening
