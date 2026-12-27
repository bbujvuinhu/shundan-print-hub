"""Exercise the real gateway controls with isolated loopback ports and synthetic jobs."""
import ctypes
import socket
import time
import threading

import pytest
from PySide6.QtWidgets import QApplication

from src.printer_manager import VirtualPrinterStatus
from src.receipt_order import for_store
from src import main_window, vault, printer_manager as pm
from src.ui.intake import source_status
from src.ui.main_window import MainWindow
from tests.test_gateway_continuity import lab, connect, send, wait_for, xps
from src.ui.dialogs import DeploymentWizardDialog


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def status(port=19000, *, ready=True, listening=True):
    return VirtualPrinterStatus(
        installed=ready, driver_ok=ready, keep_printed_jobs=False, port_name=f"ShunDan_TCP_{port}",
        spool_dir=None, detail="就绪" if ready else "未部署", tcp_port=port, tcp_port_ok=ready,
        listener_alive=listening, state="tcp_ready" if ready else "not_installed",
    )


def test_wizard_never_promises_consent_before_listener_is_verified(app, tmp_path):
    requests = []
    wizard = DeploymentWizardDialog(tmp_path, on_install_clicked=lambda: requests.append(True))
    try:
        wizard.btn_next.click()
        wizard.btn_run_install.click()
        assert not requests and not wizard.btn_run_install.isEnabled()
        assert "检测" in wizard.lbl_install_feedback.text()
        wizard.apply_status(status(ready=False, listening=False))
        assert not wizard.btn_run_install.isEnabled() and "接收" in wizard.lbl_install_feedback.text()
        wizard.apply_status(status(ready=False))
        assert wizard.btn_run_install.isEnabled()
        wizard.btn_run_install.click()
        assert requests == [True]
        assert "授权窗口" not in wizard.lbl_install_feedback.text()
        wizard.apply_status(status())
        assert wizard.stack.currentIndex() == 1  # Background check during setup
        wizard.notify_install_result(True, "配置完成")
        assert not wizard.btn_run_install.isEnabled()
        wizard.apply_status(status())
        assert wizard.stack.currentIndex() == 2
        wizard.apply_status(status(ready=False, listening=False))
        assert wizard.stack.currentIndex() != 2 and not wizard.btn_run_install.isEnabled()
    finally:
        wizard.close()

def test_idle_heartbeat_crosses_own_socket_without_occupying_a_receipt(lab):
    receiver, paths, errors = lab
    counter = for_store(vault.active)
    before = counter.snapshot()
    for _ in range(3):
        assert receiver.check_channel()
        assert receiver.channel_verified
    assert counter.snapshot() == before and not paths and not errors
    assert not receiver.has_active_transfer
    receiver.stop()
    assert not receiver.check_channel() and not receiver.channel_verified
    assert receiver.start()[0]
    assert not receiver.channel_verified
    packet = xps(101)
    with connect(receiver) as stream:
        stream.sendall(packet)
        wait_for(lambda: receiver.has_active_transfer)
        assert receiver.check_channel()
        assert counter.snapshot()["accepted"] == 1
        stream.shutdown(socket.SHUT_WR)
        assert not stream.recv(1)
    wait_for(lambda: not receiver.has_active_transfer)
    assert [vault.active.read(p) for p in paths] == [packet]
    assert not errors

def until(app, predicate, timeout=7):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    assert predicate()


@pytest.fixture
def gateway(app, tmp_path, monkeypatch, local_gateway, formal_session):
    reserved = socket.socket()
    reserved.bind(("127.0.0.1", 0))
    port = reserved.getsockname()[1]
    reserved.listen(1)
    calls = []

    def queue(name, **options):
        calls.append(options)
        return status(port, listening=options["listener_alive"])

    monkeypatch.setattr(main_window, "get_virtual_printer_status", queue)
    monkeypatch.setattr(main_window, "list_printers", lambda **kw: [])
    windows = []

    def open_window(autostart=True):
        win = MainWindow(base_dir=tmp_path / "store", enable_tray=False,
                         auto_check_devices=autostart, enable_harvester=autostart,
                         read_autostart=False, tcp_port=port)
        windows.append(win)
        return win
    try:
        yield reserved, port, open_window, calls
    finally:
        reserved.close()
        for win in windows:
            if not win.gateway.closed:
                win.force_quit()
        app.processEvents()


def test_reconnect_after_conflict_without_repair_or_false_green(app, gateway):
    other, port, open_window, calls = gateway
    win = open_window()
    until(app, lambda: win._last_virtual_status is not None)
    assert not source_status(win)[1]
    assert "收单中" not in win.lbl_hb_title.text()
    assert "重连" in win.lbl_hb_sub.text() + win.lbl_hb_title.text()
    assert not win.page_settings.btn_install_vp.isEnabled()
    other.close()
    until(app, lambda: source_status(win)[1])
    assert "心跳" in win.lbl_hb_sub.text()
    assert "收单中" in win.lbl_hb_title.text()
    assert calls and win._received_job_count == 0
    assert win._tcp_receiver.bound_port == port
    send(win._tcp_receiver, xps(104))
    until(app, lambda: len(win.records) == 1)
    assert win.records[0].tracking_no == "YT0000000000104"

def test_deploy_once_then_recheck_both_queue_and_listener(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    installed = threading.Event()
    started = threading.Event()
    release = threading.Event()
    requests = []

    def configure(*args, **kwargs):
        requests.append(1)
        started.set()
        assert release.wait(4)
        installed.set()
        return True, "配置已执行"

    def query(name, **kwargs):
        return status(port, ready=installed.is_set(), listening=kwargs["listener_alive"])

    monkeypatch.setattr(main_window, "get_virtual_printer_status", query)
    monkeypatch.setattr(main_window, "install_or_repair_virtual_printer", configure)
    win = open_window()
    try:
        until(app, lambda: win._last_virtual_status and win.page_settings.btn_install_vp.isEnabled())
        assert win.install_virtual_printer_async()
        until(app, started.is_set)
        assert not win.page_settings.btn_install_vp.isEnabled()
        assert not win.install_virtual_printer_async()
        assert not source_status(win)[1]
    finally:
        release.set()
    until(app, lambda: source_status(win)[1])
    assert "正在复核" not in win.lbl_status_left.text()
    assert not win.install_virtual_printer_async()
    assert requests == [1]


def test_two_live_ports_must_match_before_green(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    wrong = port + 1 if port < 65535 else port - 1
    monkeypatch.setattr(main_window, "get_virtual_printer_status", lambda *a, **kw: status(wrong))
    win = open_window()
    until(app, lambda: win._last_virtual_status is not None)
    assert not source_status(win)[1] and "收单中" not in win.lbl_hb_title.text()
    assert "不一致" in win.page_settings.lbl_vp_detail.text()
    assert not win.install_virtual_printer_async()


def test_disabled_window_never_takes_port_or_requests_setup(app, gateway):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window(False)
    assert "未启用" in win.lbl_hb_title.text()
    assert not win.install_virtual_printer_async()
    assert not win.page_settings.btn_install_vp.isEnabled()
    assert "未启用" in win.lbl_hb_title.text()
    with socket.socket() as contender:
        contender.bind(("127.0.0.1", port))


def test_old_probe_cannot_relight_a_replaced_listener(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window()
    until(app, lambda: source_status(win)[1])
    captured = threading.Event()
    release = threading.Event()
    result = [status(port)]
    def delayed(*args, **kw):
        snapshot = result[0]
        captured.set()
        assert release.wait(5)
        return snapshot
    monkeypatch.setattr(main_window, "get_virtual_printer_status", delayed)
    win.refresh_virtual_printer_status_async()
    try:
        until(app, captured.is_set)
        result[0] = status(port, ready=False)
        win.restart_harvester()
        assert "收单中" not in win.lbl_hb_title.text()
        assert not source_status(win)[1]
    finally:
        release.set()
    until(app, lambda: "未部署" in win.lbl_hb_title.text())
    assert not source_status(win)[1]
    assert not win.records


def test_card_expires_even_if_device_driver_stalls(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window()
    until(app, lambda: source_status(win)[1])
    monkeypatch.setattr(win.gateway, "MAX_AGE", .12)
    captured = threading.Event()
    release = threading.Event()

    def delayed(*args, **kw):
        captured.set()
        assert release.wait(4)
        return status(port)

    monkeypatch.setattr(main_window, "get_virtual_printer_status", delayed)
    win.refresh_virtual_printer_status_async()
    try:
        until(app, captured.is_set)
        until(app, lambda: "收单中" not in win.lbl_hb_title.text(), 2)
        assert not source_status(win)[1] and "在线" not in win.page_settings.lbl_vp_badge.text()
    finally:
        release.set()
    until(app, lambda: source_status(win)[1])

@pytest.mark.parametrize("problem,label", [("PAUSED","暂停"), ("OFFLINE","脱机"),
                                            ("OPEN_FAILED","无法"), ("WRONG_PORT","不一致"),
                                            ("WAITING_JOB","阻塞"), ("UNREADABLE_JOB","积压"),
                                            ("PAUSED_LEGACY","暂停")])
def test_bad_spooler_never_shows_green_or_reinstalls(app, gateway, monkeypatch, problem, label):
    from contextlib import nullcontext
    other, port, open_window, _ = gateway
    other.close()
    name = f"ShunDan_TCP_{port}"
    reg = {"Printer Driver": (pm.VIRTUAL_DRIVER_NAME, 1),
           "Port": (name, 1), "Attributes": (0, 1)}
    monkeypatch.setattr(pm.winreg, "OpenKey", lambda *a: nullcontext(reg))
    monkeypatch.setattr(pm, "_read_tcp_port_registry", lambda _: dict(
        host="127.0.0.1", port_number=port, protocol=1, snmp_enabled=False))
    monkeypatch.setattr(pm, "get_printer_attributes", lambda _: 0)
    healthy = threading.Event()

    def spooler(printer):
        assert printer == pm.VIRTUAL_PRINTER_NAME
        bad = not healthy.is_set()
        return pm.PhysicalPrinterStatus(
            printer, reachable=not (bad and problem == "OPEN_FAILED"),
            ok=not bad or problem in ("WRONG_PORT", "WAITING_JOB", "UNREADABLE_JOB"),
            driver_name=pm.VIRTUAL_DRIVER_NAME, queued_jobs=int(problem.endswith("_JOB")),
            port_name="NUL" if bad and problem == "WRONG_PORT" else reg["Port"][0],
            fault_codes=(problem.removesuffix("_LEGACY"),) if bad else (), detail=label)

    def jobs(printer):
        assert printer == pm.VIRTUAL_PRINTER_NAME
        if not healthy.is_set() and problem == "UNREADABLE_JOB":
            raise OSError("query failed")
        return [pm.PrintQueueJob(1, "", pm.JOB_STATUS_PRINTING if healthy.is_set() else pm.JOB_STATUS_ERROR, 1, "")]

    if problem == "PAUSED_LEGACY":
        reg["Port"] = ("NUL:", 1)
    monkeypatch.setattr(pm, "list_queue_jobs", jobs)
    monkeypatch.setattr(pm, "inspect_physical_printer_status", spooler)
    def system_queue(*args, **kw):
        kw["expected_port"] = port
        return pm.get_virtual_printer_status(*args, **kw)
    monkeypatch.setattr(main_window, "get_virtual_printer_status", system_queue)
    win = open_window()
    until(app, lambda: win._last_virtual_status is not None)
    assert not source_status(win)[1] and "收单中" not in win.lbl_hb_title.text()
    assert label in win.page_settings.lbl_vp_detail.text()
    assert not win.page_settings.btn_install_vp.isEnabled()
    reg["Port"] = (name, 1)
    healthy.set()
    win.refresh_virtual_printer_status_async()
    until(app, lambda: source_status(win)[1])
    assert win._tcp_receiver.bound_port == port

def test_listener_failure_keeps_partial_transfer_and_reconnects(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window()
    until(app, lambda: source_status(win)[1])
    receiver = win._tcp_receiver
    native_accept = socket.socket.accept
    failure = threading.Event()

    def fail_once(sock):
        if not failure.is_set() and sock.getsockname()[1] == port:
            failure.set()
            raise ctypes.WinError(10050)
        return native_accept(sock)

    data = xps(104)
    with connect(receiver) as first:
        first.sendall(data[:80])
        until(app, lambda: receiver.has_active_transfer)
        monkeypatch.setattr(socket.socket, "accept", fail_once)
        try:
            with connect(receiver):
                until(app, failure.is_set)
        except ConnectionResetError:
            pass
        until(app, lambda: not receiver.is_listening and "重连" in win.lbl_hb_sub.text())
        started = time.monotonic()
        until(app, lambda: time.monotonic() - started > 1.7)
        assert not receiver.is_listening and receiver.has_active_transfer
        assert not source_status(win)[1] and not win.records
        first.sendall(data[80:])
        first.shutdown(socket.SHUT_WR)
        assert first.recv(1) == b""
    until(app, lambda: source_status(win)[1])
    send(receiver, xps(105))
    until(app, lambda: len(win.records) == 2)
    assert [r.tracking_no for r in win.records] == ["YT0000000000104", "YT0000000000105"]
    assert win._received_job_count == 2
    assert not win.intake.error


def test_shutdown_cancels_retry_even_after_port_is_free(app, gateway):
    other, port, open_window, _ = gateway
    win = open_window()
    assert not source_status(win)[1]
    win.force_quit()
    other.close()
    begin = time.monotonic()
    until(app, lambda: time.monotonic() - begin > 1.6)
    with socket.socket() as new_owner:
        new_owner.bind(("127.0.0.1", port))
    assert not win._tcp_receiver.is_listening


def test_tray_and_previous_setup_message_follow_real_heartbeat(app, gateway):
    other, port, open_window, _ = gateway
    win = open_window()
    other.close()
    class Tray:
        text = ""
        def setToolTip(self, text):
            self.text = text
    tray = Tray()
    win.tray_icon = tray
    try:
        win.lbl_status_left.setText("已执行配置，正在复核队列和监听状态…")
        until(app, lambda: source_status(win)[1])
        assert "心跳" in tray.text and "在线收单" in win.lbl_status_left.text()
        win._tcp_receiver.stop()
        win.gateway.tick()
        assert "重连" in tray.text
        assert "在线收单" not in win.lbl_status_left.text()
        win._on_tcp_receiver_alert("非面单作业已加密隔离")
        assert win.intake.batch.isolated == 1
        until(app, lambda: source_status(win)[1])
        assert "心跳" in tray.text and "重连" not in tray.text
    finally:
        win.tray_icon = None


def test_short_window_keeps_whole_heartbeat_with_settings_open(app, gateway):
    from src.ui.theme import apply_app_theme
    other, port, open_window, _ = gateway
    apply_app_theme(app)
    win = open_window()
    win.resize(780, 360)
    win.show()
    win.switch_page(3)
    app.processEvents()
    paused = win.mode_label.styleSheet()
    other.close()
    until(app, lambda: source_status(win)[1])
    app.processEvents()
    assert win.lbl_hb_sub.height() >= 2 * win.lbl_hb_sub.fontMetrics().height()
    assert win.lbl_hb_title.height() >= win.lbl_hb_title.fontMetrics().height()
    assert not win.heartbeat_card.geometry().intersects(win.btn_upgrade.geometry())
    badge = win.page_settings.lbl_vp_badge
    assert win.rect().contains(badge.mapTo(win, badge.rect().bottomRight()))
    assert "心跳" in win.page_settings.lbl_vp_detail.text()
    assert win.mode_label.styleSheet() != paused


def test_stalled_check_can_be_replaced_without_waiting_or_overwriting(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window()
    until(app, lambda: source_status(win)[1])
    monkeypatch.setattr(win.gateway, "MAX_AGE", 1.2)
    first = threading.Event()
    release = threading.Event()
    complete = threading.Event()

    def blocked(*args, **kwargs):
        if not first.is_set():
            first.set()
            assert release.wait(8)
            complete.set()
            return status(port, ready=False)
        return status(port)
    monkeypatch.setattr(main_window, "get_virtual_printer_status", blocked)
    previous = win.gateway.last_check
    win.refresh_virtual_printer_status_async()
    try:
        until(app, first.is_set)
        until(app, lambda: win.gateway.last_check != previous and source_status(win)[1], 3.5)
        assert not release.is_set()
    finally:
        release.set()
    until(app, complete.is_set)
    until(app, lambda: not win.gateway.outstanding)
    assert source_status(win)[1] and not win.page_settings.btn_install_vp.isEnabled()


def test_sustained_spooler_stall_has_bounded_workers(app, gateway, monkeypatch):
    other, port, open_window, _ = gateway
    other.close()
    probes = []
    release = threading.Event()

    def stalled(*args, **kwargs):
        probes.append(len(probes))
        assert release.wait(9)
        return status(port)
    monkeypatch.setattr(main_window, "get_virtual_printer_status", stalled)
    win = open_window()
    monkeypatch.setattr(win.gateway, "MAX_AGE", .35)
    try:
        until(app, lambda: len(probes) == 2, 3)
        end = time.monotonic() + .9
        until(app, lambda: time.monotonic() > end)
        for _ in range(10):
            win.refresh_virtual_printer_status_async()
        assert len(probes) == 2 and not source_status(win)[1]
        assert not win.page_settings.btn_install_vp.isEnabled()
    finally:
        release.set()
    until(app, lambda: source_status(win)[1])
    assert len(probes) == 3


@pytest.mark.parametrize("fault", ["missing_value", "other_driver", "pending_repair", "pending_nul", "incomplete"])
def test_setup_and_green_require_a_safe_complete_queue(monkeypatch, fault):
    from contextlib import nullcontext
    port = "NUL:" if fault == "pending_nul" else "ShunDan_TCP_19000"
    driver = "unrelated" if fault == "other_driver" else pm.VIRTUAL_DRIVER_NAME
    attrs = pm.PRINTER_ATTRIBUTE_ENABLE_BIDI if fault == "pending_repair" else 0
    count = 257 if fault == "incomplete" else int(fault.startswith("pending"))
    values = {"Printer Driver": driver, "Port": port, "Attributes": attrs}
    if fault == "missing_value":
        del values["Port"]
    def read(key, name):
        if name not in key:
            raise FileNotFoundError(name)
        return key[name], 1
    monkeypatch.setattr(pm.winreg, "OpenKey", lambda *a: nullcontext(values))
    monkeypatch.setattr(pm.winreg, "QueryValueEx", read)
    monkeypatch.setattr(pm, "_read_tcp_port_registry", lambda _: dict(
        host="127.0.0.1", port_number=19000, protocol=1, snmp_enabled=False))
    monkeypatch.setattr(pm, "inspect_physical_printer_status", lambda name: pm.PhysicalPrinterStatus(
        name, reachable=True, ok=True, queued_jobs=count, attributes=attrs,
        port_name=port, driver_name=driver))
    monkeypatch.setattr(pm, "list_queue_jobs", lambda _: [pm.PrintQueueJob(1, "", 0, 1, "")] * min(count, 256))
    result = pm.get_virtual_printer_status(listener_alive=True, inspect_queue=True)
    assert not result.is_tcp_ready and not result.can_configure
    assert result.state == "queue_error"


def test_new_socket_needs_its_own_queue_check_even_between_ticks(app, gateway):
    other, port, open_window, _ = gateway
    other.close()
    win = open_window()
    until(app, lambda: source_status(win)[1])
    win.gateway.timer.stop()
    receiver = win._tcp_receiver
    receiver.stop()
    assert receiver.start()[0]
    assert receiver.check_channel()
    assert not win.gateway.current and not source_status(win)[1]
    win.refresh_virtual_printer_status_async()
    until(app, lambda: source_status(win)[1])


def test_late_idle_handshake_never_becomes_a_job(lab, monkeypatch):
    import select
    receiver, paths, errors = lab
    counts = for_store(vault.active)
    accepted = counts.snapshot()["accepted"]
    native = select.select
    waiting = threading.Event()
    held = threading.Event()
    release = threading.Event()

    def delay(read, write, error, timeout):
        if receiver._server_sock in read:
            waiting.set()
        current = native(read, write, error, timeout)
        if receiver._server_sock in current[0] and not release.is_set():
            held.set()
            assert release.wait(6)
        return current
    monkeypatch.setattr(select, "select", delay)
    try:
        assert waiting.wait(2)
        assert not receiver.check_channel() and held.is_set()
        assert not receiver.channel_verified and not receiver.has_active_transfer
    finally:
        release.set()
    wait_for(lambda: receiver.channel_verified)
    packet = xps(105)
    send(receiver, packet)
    wait_for(lambda: len(paths) == 1 and not receiver.has_active_transfer)
    assert vault.active.read(paths[0]) == packet
    assert counts.snapshot()["accepted"] == accepted + 1
    assert not errors
