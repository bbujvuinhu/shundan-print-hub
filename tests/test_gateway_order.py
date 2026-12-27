"""Receipt and restart order at the loopback / workbench boundary. No devices."""
from hashlib import sha256
from threading import Event
import socket

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src import incoming, receive18, vault
from src.ui import intake
from src.ui.main_window import MainWindow
from src.ui.accept091 import until
from tests.test_gateway_continuity import lab, connect, send, wait_for, xps
from tests.test_live091 import data, idle, win


def test_restore_precedes_live_arrival_even_if_scan_sees_both(tmp_path, formal_session, monkeypatch):
    app = QApplication.instance() or QApplication([])
    base = tmp_path / "restoring"
    folder = base / "inbox"
    folder.mkdir(parents=True)
    old = folder / "tcp_20261216_010101_001.xps"
    old.write_bytes(data(5))
    started, release = Event(), Event()
    original = intake.replay

    def scan(*args, **kwargs):
        started.set()
        assert release.wait(8)
        return original(*args, **kwargs)

    monkeypatch.setattr(intake, "replay", scan)
    w = MainWindow(base, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                   read_autostart=False, auto_prompt_unknown=False)
    try:
        assert started.wait(3)
        live = folder / "tcp_20261216_010102_002.xps"
        live.write_bytes(data(5, [("3078", "3062")]))
        w._harvester_bridge.job_arrived.emit(str(live), "new", "TCP")
        QTest.qWait(250)
        before = len(w.records)
        release.set()
        until(lambda: not w.intake.busy)
        assert [r.file_sha256 for r in w.records] == [
            sha256(f.read_bytes()).hexdigest() for f in (old, live)]
        assert before == 0
        assert w.intake.batch.measure()[0]["skipped"] == 0
        info = w.intake.batch.measure()[0]
        assert (info["restored"], info["replayed"], info["new_pages"]) == (0, 1, 1)
        assert list(w.intake.batch.files) == [old, live]
    finally:
        release.set()
        w.force_quit()


def test_second_connection_seals_immediately_but_cannot_overtake_first(lab):
    r, paths, errors = lab
    first, second = xps(750), xps(6)
    with connect(r) as slow:
        slow.sendall(first[:len(first)//2])
        wait_for(lambda: any((r.inbox_dir / "在途").glob("*.part")))
        send(r, second)
        assert [vault.active.read(p) for p in r.inbox_dir.glob("*.xps")] == [second]
        before = list(paths)
        slow.sendall(first[len(first)//2:])
        slow.shutdown(socket.SHUT_WR)
        assert slow.recv(1) == b""
    wait_for(lambda: not r.has_active_transfer)
    assert not before and not errors
    assert [vault.active.read(p) for p in paths] == [first, second]
    assert [incoming.sequence(p) for p in paths] == [1, 2]


def test_empty_and_quarantined_slots_release_ready_receipts(lab):
    r, paths, errors = lab
    with connect(r) as empty, connect(r) as broken:
        broken.sendall(xps(9)[:len(xps(9))//2])
        wait_for(lambda: len(r._client_sockets) == 2)
        send(r, xps(8))
        assert not paths
        empty.shutdown(socket.SHUT_WR)
        assert empty.recv(1) == b""
        broken.shutdown(socket.SHUT_WR)
        try:
            broken.recv(1)
        except ConnectionResetError:
            pass
    wait_for(lambda: not r.has_active_transfer)
    assert len(errors) == len(paths) == 1
    assert incoming.sequence(paths[0]) == 3
    assert len(receive18.recover()) == 1
    assert "待核" in errors[0] and "重新发送" not in errors[0]


def test_legacy_sources_and_new_receipts_have_stable_cross_restart_order(tmp_path):
    folder = tmp_path
    names = ["spl_20261211_110101_002.spl", "tcp_20261211_110102_1000.xps",
             "tcp_20261211_110102_101.xps", "20261211_110100_331.raw",
             "tcp_q00000000000000000008_" + "b"*32 + ".xps",
             "tcp_q00000000000000000002_" + "c"*32 + ".xps"]
    for name in reversed(names):
        (folder / name).write_bytes(b"test")
    class Desk:
        def settings(self, kind):
            return {names[3]: incoming.stamp(folder / names[3])}
    assert [ev.path.name for ev in incoming.replay(folder, Desk())] == [
        names[i] for i in (0, 2, 1, 5, 4)]
    assert [ev.path.name for ev in incoming.replay(folder, Desk(), through=2)] == [
        names[i] for i in (0, 2, 1, 5)]


def test_transient_read_failure_cannot_move_file_to_end(win):
    # One partial legacy write amidst good receipts. Keep the unsent tail
    # behind it, including another receipt which arrived during retry.
    folder = win.dirs["inbox"]
    entries = []
    for i in range(5):
        p = folder / f"spl_20261216_010102_{i:03d}.xps"
        b = data(5, [("3078", f"{7010-i}")])
        p.write_bytes(b if i != 2 else b[:300])
        entries.append((p, b))
    for p, _ in entries[:4]:
        win._harvester_bridge.job_arrived.emit(str(p), "synthetic", "SPL")
    until(lambda: win.intake.waiting)
    p, b = entries[2]
    p.write_bytes(b)
    win._harvester_bridge.job_arrived.emit(str(entries[4][0]), "synthetic", "SPL")
    idle(win)
    assert [r.file_sha256 for r in win.records] == [sha256(b).hexdigest() for _, b in entries]
    assert win.intake.batch.measure()[0]["saved_pending"] == 0


def test_progress_counts_saved_while_earlier_connection_is_in_flight(lab):
    r, paths, errors = lab
    first, good = xps(11), xps(12)
    with connect(r) as slow:
        slow.sendall(first[:150])
        wait_for(lambda: any((r.inbox_dir / "在途").glob("*.part")))
        send(r, good)
        from src.receipt_order import for_store
        stats = for_store(vault.active).snapshot()
        assert (stats["accepted"], stats["saved"], stats["waiting"]) == (2, 1, 1)
        slow.sendall(first[150:])
        slow.shutdown(socket.SHUT_WR)
        assert slow.recv(1) == b""
    wait_for(lambda: not r.has_active_transfer)
    assert for_store(vault.active).snapshot()["waiting"] == 0
    assert len(paths) == 2 and not errors


def test_restart_recovers_missing_complete_part_once_and_ignores_file_clock(lab, monkeypatch):
    """Simulate process loss after the last block, before its success callback."""
    import os
    from src.receipt_order import for_store
    r, paths, errors = lab
    first, second, third = xps(22), xps(11), xps(33)
    send(r, first)
    wait_for(lambda: not r.has_active_transfer)
    last = incoming.sequence(paths[0])
    old = vault.active
    # The new file's wall-clock timestamp is older than the first.
    name = f"tcp_q{last+1:020d}_" + "a"*32 + ".part"
    p = old.root / "inbox/在途" / name
    block = vault.encode(second, old.filekey, f"{name}/0".encode())
    p.write_bytes(receive18.BLOCK.pack(len(block)) + block)
    r.stop()
    fresh = vault.Store(old.root, old.identity, old.dbkey+old.filekey)
    monkeypatch.setattr(vault, "active", fresh)
    assert not receive18.recover()
    assert not receive18.recover()
    sealed = r.inbox_dir / (p.stem+".xps")
    assert not p.exists() and fresh.read(sealed) == second
    os.utime(sealed, (946684800, 946684800))
    assert r.start()[0]
    send(r, third)
    wait_for(lambda: not r.has_active_transfer)
    assert incoming.sequence(paths[-1]) == last+2
    assert for_store(fresh).snapshot()["saved"] == 1

    class Empty:
        def settings(self, kind):
            return {}
    actual = incoming.replay(r.inbox_dir, Empty())
    assert [fresh.read(ev.path) for ev in actual] == [first, second, third]


def test_scan_failure_does_not_let_new_arrival_jump_ahead(tmp_path, formal_session, monkeypatch):
    app = QApplication.instance() or QApplication([])
    base = tmp_path / "blocked"
    folder = base / "inbox"
    folder.mkdir(parents=True)
    old = folder / "tcp_20261216_010101_001.xps"
    old.write_bytes(data(5))
    def offline(*args, **kwargs):
        raise OSError("synthetic read failed")
    with monkeypatch.context() as patch:
        patch.setattr(intake, "replay", offline)
        w = MainWindow(base, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                       read_autostart=False, auto_prompt_unknown=False)
        try:
            live = folder / "tcp_20261216_010102_002.xps"
            live.write_bytes(data(5, [("3078", "3073")]))
            w._harvester_bridge.job_arrived.emit(str(live), "new", "TCP")
            until(lambda: not w.intake.busy)
            until(lambda: "入队暂停" in w.receipt.text())
            assert not w.records and not w.history_db.load_active_pages()
        finally:
            w.force_quit()
    w = MainWindow(base, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                   read_autostart=False, auto_prompt_unknown=False)
    try:
        until(lambda: not w.intake.busy)
        assert [r.file_sha256 for r in w.records] == [
            sha256(f.read_bytes()).hexdigest() for f in (old, live)]
    finally:
        w.force_quit()


def test_parse_error_retained_next_good_imported_and_duplicate_not_replayed(win, monkeypatch):
    from src import async_jobs
    original = async_jobs.parse_file
    bad = data(5)
    good = data(5, [("3078", "4321")])
    def parse(path, **kw):
        if sha256(path.read_bytes()).digest() == sha256(bad).digest():
            raise ValueError("synthetic parser failure")
        return original(path, **kw)
    monkeypatch.setattr(async_jobs, "parse_file", parse)
    files = []
    for i, b in enumerate([bad, good, good], 1):
        p = win.dirs["inbox"] / f"spl_20261216_010102_{i:03d}.xps"
        p.write_bytes(b)
        files.append(p)
        win._harvester_bridge.job_arrived.emit(str(p), "synthetic", "SPL")
    until(lambda: not win.intake.busy)
    assert [r.file_sha256 for r in win.records] == [sha256(good).hexdigest()]
    info = win.intake.batch.measure()[0]
    assert (info["received"], info["queued"], info["skipped"], info["saved_pending"]) == (3, 1, 1, 1)
    assert [ev.path for ev in incoming.replay(win.dirs["inbox"], win.shipping)] == [files[0]]
    assert files[0].read_bytes() == bad


def test_callback_failure_preserves_evidence_and_prevents_later_commit(lab):
    r, paths, errors = lab
    def fail(path, name):
        raise RuntimeError("synthetic callback failure")
    r._on_job_received = fail
    send(r, xps(1))
    wait_for(lambda: not r.has_active_transfer)
    r._on_job_received = lambda path, name: paths.append(path)
    send(r, xps(2))
    wait_for(lambda: not r.has_active_transfer)
    assert not paths and len(errors) == 1
    assert "已保存" in errors[0] and len(list(r.inbox_dir.glob("*.xps"))) == 2
    from src.receipt_order import for_store
    info = for_store(vault.active).snapshot()
    assert info["paused"] and info["waiting"] == 2 and info["in_flight"] == 0


def test_retired_duplicate_number_not_reused_after_new_process(lab, monkeypatch):
    from contextlib import closing
    r, paths, errors = lab
    r.stop()
    store = vault.active
    store.verify(init=True)
    # Older duplicate ciphertext may have been purged; its receipt is retained.
    archived = "tcp_q00000000000000000104_" + "a"*32 + ".xps"
    with closing(store.connect(store.root / vault.DB)) as db:
        db.execute("CREATE TABLE dispatch_setting(kind TEXT, name TEXT, payload TEXT, PRIMARY KEY(kind,name))")
        db.execute("INSERT INTO dispatch_setting VALUES('arrival',?,?)", (archived, "[]"))
        db.commit()
    fresh = vault.Store(store.root, store.identity, store.dbkey+store.filekey)
    fresh.verify()
    monkeypatch.setattr(vault, "active", fresh)
    assert not receive18.recover()
    assert r.start()[0]
    send(r, xps(1))
    wait_for(lambda: not r.has_active_transfer)
    assert not errors and incoming.sequence(paths[0]) == 105
