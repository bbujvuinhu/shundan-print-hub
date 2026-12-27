"""Do not reorder already-arranged pages when a recovery scan sees a new arrival."""
from hashlib import sha256
from threading import Event

from PySide6.QtWidgets import QApplication

from src.ui import intake
from src.ui.accept091 import until
from src.ui.main_window import MainWindow
from tests.test_live091 import data


def test_saved_manual_order_then_recovered_then_live(tmp_path, formal_session, monkeypatch):
    app = QApplication.instance() or QApplication([])
    base = tmp_path / "manual-order"
    folder = base / "inbox"
    folder.mkdir(parents=True)

    def original(number):
        path = folder / f"tcp_20261216_010101_{number:03d}.xps"
        path.write_bytes(data(5, [("3078", str(7010-number))]))
        return path

    def open_window():
        return MainWindow(base, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                          read_autostart=False, auto_prompt_unknown=False)

    def check(window, paths):
        expected = [sha256(path.read_bytes()).hexdigest() for path in paths]
        until(lambda: not window.intake.busy and len(window.records) == len(paths))
        assert [r.file_sha256 for r in window.records] == expected
        assert [r.file_sha256 for r in window.history_db.load_active_pages()] == expected
        assert not any(r.selected for r in window.records)
        assert not window.history_db.list_print_batches()

    a, b = original(1), original(2)
    w = open_window()
    try:
        check(w, [a, b])
        w.table_model.reorder_records(w.records[::-1], emit_order=True)
        check(w, [b, a])
    finally:
        w.force_quit()
    app.processEvents()
    saved = original(3)
    started, resume = Event(), Event()
    replay = intake.replay

    def hold_scan(*args, **kwargs):
        started.set()
        assert resume.wait(8)
        return replay(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(intake, "replay", hold_scan)
        w = open_window()
        try:
            assert started.wait(3)
            latest = original(4)
            w._harvester_bridge.job_arrived.emit(str(latest), "new", "TCP")
            assert [r.file_sha256 for r in w.records] == [
                sha256(path.read_bytes()).hexdigest() for path in (b, a)]
            resume.set()
            check(w, [b, a, saved, latest])
        finally:
            resume.set()
            w.force_quit()
    app.processEvents()
    w = open_window()
    try:
        check(w, [b, a, saved, latest])
    finally:
        w.force_quit()
