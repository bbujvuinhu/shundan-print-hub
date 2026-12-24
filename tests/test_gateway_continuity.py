"""Offline TCP regression. conftest restricts sockets to our own ephemeral loopback ports."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import ctypes
from io import BytesIO
import secrets
import socket
import threading
import time
from types import SimpleNamespace
from zipfile import ZipFile, ZIP_DEFLATED

import pytest

from src import incoming, printer_manager as pm, receive18, vault
from src.ui.intake import source_status
from src.ui.main_window import MainWindow


def xps(i):
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        archive.writestr("Documents/1/Pages/1.fpage",
                         '<FixedPage Width="287" Height="491">'
                         f'<Glyphs UnicodeString="YT{i:013d}" OriginX="20" OriginY="40" '
                         'FontRenderingEmSize="12"/></FixedPage>')
        archive.writestr("[Content_Types].xml", "<Types/>")
    return out.getvalue()


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end
        time.sleep(.005)


@pytest.fixture
def lab(tmp_path, monkeypatch, local_gateway, formal_session):
    (tmp_path / "inbox/在途").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    (tmp_path / vault.KEY).write_bytes(b"synthetic")
    store = vault.Store(tmp_path, "lab", secrets.token_bytes(64))
    monkeypatch.setattr(vault, "active", store)
    paths, errors = [], []
    receiver = pm.LocalTcpPrintReceiver(
        tmp_path / "inbox", tcp_port=0, auto_wake_queue=False,
        on_job_received=lambda path, label: paths.append(path),
        on_status_error=errors.append,
    )
    try:
        ok, detail = receiver.start()
        assert ok, detail
        assert receiver.bound_port not in (0, 19000)
        yield receiver, paths, errors
    finally:
        receiver.close()


def connect(receiver):
    return socket.create_connection(("127.0.0.1", receiver.bound_port), timeout=5)


def send(receiver, data):
    with connect(receiver) as sock:
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        assert sock.recv(1) == b""


@pytest.mark.parametrize("code", [10054, 10024, 10055])
def test_accept_retries_without_double_delivery(lab, monkeypatch, code):
    r, paths, errors = lab
    native = socket.socket.accept
    attempts = []

    def fail_once(sock):
        if sock is r._server_sock and not attempts:
            attempts.append(code)
            raise ctypes.WinError(code)
        return native(sock)

    monkeypatch.setattr(socket.socket, "accept", fail_once)
    pair = [xps(104), xps(105)]
    for data in pair:
        send(r, data)
    assert attempts == [code] and not errors
    assert [vault.active.read(p) for p in paths] == pair
    assert r.is_listening and r._accept_thread.is_alive()


@pytest.mark.parametrize("code", [10050, 10055])
def test_fatal_or_exhausted_error_releases_listener(lab, monkeypatch, code):
    r, paths, errors = lab
    listener = r._server_sock
    attempts = []

    def fail(sock):
        attempts.append(code)
        raise ctypes.WinError(code)

    monkeypatch.setattr(socket.socket, "accept", fail)
    try:
        with connect(r):
            wait_for(lambda: errors)
    except ConnectionResetError:
        wait_for(lambda: errors)
    r._accept_thread.join(2)
    assert len(attempts) == (6 if code == 10055 else 1)
    assert len(errors) == 1 and str(code) in errors[0]
    assert not paths and not r.is_listening and not r._accept_thread.is_alive()
    assert listener.fileno() == -1 and r._server_sock is None


def test_thread_failure_keeps_current_and_next_job(lab, monkeypatch):
    r, paths, errors = lab
    start = threading.Thread.start
    attempts = []

    def fail_once(t):
        if t.name.startswith("TcpPrintConn-") and not attempts:
            attempts.append(t.name)
            raise RuntimeError("synthetic worker failure")
        return start(t)

    monkeypatch.setattr(threading.Thread, "start", fail_once)
    pair = [xps(104), xps(105)]
    for data in pair:
        send(r, data)
    wait_for(lambda: not r.has_active_transfer)
    assert attempts and not errors and not r._client_threads
    assert r.is_listening and r._accept_thread.is_alive()
    assert [vault.active.read(p) for p in paths] == pair


def test_initial_listener_thread_failure_releases_port(lab, monkeypatch):
    r, paths, errors = lab
    r.stop()

    def fail(t):
        raise RuntimeError("synthetic listener thread failure")

    monkeypatch.setattr(threading.Thread, "start", fail)
    assert not r.start()[0]
    assert len(errors) == 1 and not r.is_listening and r._server_sock is None


def test_210_encrypted_jobs_replay_and_duplicate(lab):
    from PySide6.QtWidgets import QApplication
    from src.async_jobs import AsyncJobManager
    from src.dispatch import ShippingDesk
    from src.history_db import HistoryDB

    app = QApplication.instance() or QApplication([])
    r, paths, errors = lab
    data = [xps(i) for i in range(1, 211)]
    data[6], data[103] = data[103], data[6]
    start = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for end in (99, 100, 103, 104, 105, 200, 210):
            list(pool.map(lambda b: send(r, b), data[start:end]))
            wait_for(lambda: not r.has_active_transfer)
            assert len(paths) == end and not errors and r._accept_thread.is_alive()
            start = end
    send(r, data[6])
    assert Counter(vault.active.read(p) for p in paths) == Counter(data + [data[6]])
    file = vault.active.root / vault.DB
    with HistoryDB(file) as db:
        desk = ShippingDesk(db)
        tasks = AsyncJobManager()
        result = []
        try:
            tasks.submit_import([], history_db=db, arrivals=incoming.replay(r.inbox_dir, desk),
                                inbox=r.inbox_dir, defer_ocr=True, on_done=result.append)
            assert tasks.wait_for_done(30000)
            app.processEvents()
            assert result and not result[0]["errors"]
        finally:
            tasks.shutdown()
    with HistoryDB(file) as db:
        assert len(db.load_active_pages()) == 210
        assert not incoming.replay(r.inbox_dir, ShippingDesk(db))


def test_packed_jobs_preserved_and_following_job_received(lab):
    r, paths, errors = lab
    payload = b"".join(xps(i) for i in range(1, 105))
    with pytest.raises(ConnectionResetError):
        send(r, payload)
    wait_for(lambda: not r.has_active_transfer)
    assert not paths and len(errors) == 1
    part, = (r.inbox_dir / "在途").glob("*.part")
    assert receive18.unpack(part) == payload
    assert len(receive18.recover()) == 1 and part.exists()
    good = xps(105)
    send(r, good)
    assert [vault.active.read(p) for p in paths] == [good]


def test_bounded_clients_and_busy_tray_restart(lab):
    r, paths, errors = lab
    r._client_limit = 2
    warnings = []
    host = SimpleNamespace(_tcp_receiver=r, toast=SimpleNamespace(warning=warnings.append))
    with connect(r) as one, connect(r) as two, connect(r) as three:
        wait_for(lambda: len(r._client_sockets) == 2)
        MainWindow.restart_harvester(host)
        assert warnings and r.is_listening and not r._stop_event.is_set()
        for idx, sock in enumerate((one, two, three)):
            sock.sendall(xps(idx))
            sock.shutdown(socket.SHUT_WR)
            assert sock.recv(1) == b""
    wait_for(lambda: not r.has_active_transfer)
    assert len(paths) == 3 and not errors


@pytest.mark.parametrize("attr, label", [(pm.PRINTER_ATTRIBUTE_WORK_OFFLINE, "虚拟队列脱机"),
                                         (None, "队列状态未知"),
                                         (pm.PRINTER_ATTRIBUTE_ENABLE_BIDI, "检查队列配置")])
def test_virtual_queue_is_distinct_from_listener(lab, monkeypatch, attr, label):
    r, _, _ = lab
    port = r.bound_port
    reg = {"Printer Driver": (pm.VIRTUAL_DRIVER_NAME, 1),
           "Port": (f"ShunDan_TCP_{port}", 1), "Attributes": (0, 1)}
    monkeypatch.setattr(pm.winreg, "OpenKey", lambda *a: nullcontext(reg))
    monkeypatch.setattr(pm, "_read_tcp_port_registry", lambda _: dict(
        host="127.0.0.1", port_number=port, protocol=1, snmp_enabled=False))
    monkeypatch.setattr(pm, "get_printer_attributes", lambda _: attr)
    st = pm.check_virtual_printer_status(expected_port=port, listener_alive=r.is_listening)
    host = SimpleNamespace(_tcp_receiver=r, _last_virtual_status=st, intake=object())
    text, ready = source_status(host)
    assert not ready and "正在监听" in text and label in text
    assert r._accept_thread.is_alive()
