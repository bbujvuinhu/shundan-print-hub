"""Receipt counters on the workbench and in receiving details, no sockets or OCR."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget, QPushButton

from src.incoming import Arrival
from src.ui.receiving import Batch, attach


class Surface(QWidget):
    changed = Signal()
    records_changed = Signal()

    def get_record(self, pid):
        return self.by_id.get(pid)


def page(pid, path, index=1, waiting=False):
    return SimpleNamespace(page_id=pid, source_path=str(path), page_index=index,
                           tracking_no="YT0000000003078", manual_verified=False,
                           product_issue="待补识别" if waiting else "", items=[], detail={}, goods_review=False)


@pytest.fixture
def panel(tmp_path):
    app = QApplication.instance() or QApplication([])
    ui = Surface()
    ui.queue_layout = QVBoxLayout(ui)
    ui.by_id = {}
    ui.records = []
    ui.table_model = ui
    ui.active = set()
    ui.async_jobs = SimpleNamespace(pending_recognition=lambda: ui.active, failed_pages=set(),
                                    scanner=SimpleNamespace(actual=None))
    ui.intake = SimpleNamespace(active=[], changed=ui.changed, busy=False, scan="", order=None, paused=False)

    def open_with(*rows):
        ui.records[:] = rows
        ui.by_id.update((r.page_id, r) for r in rows)
        batch = ui.intake.batch = Batch(ui)
        batch.resume(rows)
        attach(ui, primary=True)
        ui.resize(560, 190)
        ui.show()
        app.processEvents()
        return batch
    ui.open_with = open_with
    ui.folder = tmp_path
    yield ui
    ui.receipt_timer.stop()
    ui.close()
    ui.deleteLater()
    app.processEvents()


def commit(ui, kind, *rows):
    batch = ui.intake.batch
    source = Path(rows[0].source_path)
    event = Arrival(source, "合成原件", kind)
    batch.push(event)
    for rec in rows:
        if rec.page_id not in ui.by_id:
            ui.by_id[rec.page_id] = rec
            ui.records.append(rec)
    batch.finish([event], {"receipt_pages": {source: [r.page_id for r in rows]}})
    return event


def refresh(ui):
    ui.receipt_timer.timeout.emit()
    QApplication.processEvents()
    print(ui.receipt.text())
    return ui.receipt.text()


def test_mixed_receipt_has_explicit_page_scope(panel):
    old = page("old", panel.folder/"old.xps", waiting=True)
    batch = panel.open_with(old)
    commit(panel, "启动补收", page("saved", panel.folder/"saved.xps"))
    commit(panel, "TCP", page("new", panel.folder/"new.xps"))
    old.product_issue = ""
    text = refresh(panel)
    metric, _ = batch.measure()
    assert (metric["received"], metric["queued"], metric["tracking"]) == (2, 2, 3)
    assert "新收 1 份 · 入队 1 页 · 已出单号 1" in text
    assert "补收 1 份 · 入队 1 页 · 已出单号 1" in text
    assert "旧页续识 1 页 · 仅补商品 1" in text
    assert "已出单号 3" not in text


def test_resume_without_a_number_and_finished_stock(panel):
    ready = page("ready", panel.folder/"ready.xps")
    old = page("old", panel.folder/"old.xps", waiting=True)
    old.tracking_no = ""
    panel.open_with(ready, old)
    text = refresh(panel)
    assert "旧页续识 1 页" in text and "待识别 1" in text and "仅补商品" not in text
    assert "入队" not in text and "新收" not in text
    old.tracking_no = ready.tracking_no
    old.product_issue = ""
    commit(panel, "启动补收", page("one", panel.folder/"one.xps"))
    text = refresh(panel)
    assert "补收 1 份 · 入队 1 页 · 已出单号 1" in text
    assert "旧页续识 1 页 · 补出单号 1" in text
    assert "新收" not in text and "仅补商品" not in text


def test_multipage_repeated_callback_and_retirement(panel):
    batch = panel.open_with()
    path = panel.folder/"two.xps"
    event = commit(panel, "TCP", page("a", path), page("b", path, 2))
    assert "新收 1 份 · 入队 2 页 · 已出单号 2" in refresh(panel)
    batch.push(event)
    batch.finish([event], {"skipped_files": [path]})
    assert "新收 1 份 · 入队 2 页 · 已出单号 2" in refresh(panel)
    batch.retire({"a"})
    batch.finish([event], {"receipt_pages": {path: ["a", "b"]}})
    assert list(batch.rows) == ["b"]
    text = refresh(panel)
    assert "入队 1 页 · 已出单号 1" in text
    button, = panel.findChildren(QPushButton)
    button.click()
    assert any("第 2 页" in row for row in panel.receipt_list.model().rows)
    batch.retire({"b"})
    assert not refresh(panel)


def test_previous_page_progress_and_failures_not_added_to_live(panel):
    old = page("old", panel.folder/"a.xps", waiting=True)
    old.tracking_no = ""
    batch = panel.open_with(old)
    panel.async_jobs.failed_pages.add("old")
    commit(panel, "TCP", page("new", panel.folder/"new.xps"))
    missing = Arrival(panel.folder/"bad.xps", "合成原件", "启动补收")
    batch.push(missing)
    batch.finish([missing], {"errors": ["synthetic failure"]})
    text = refresh(panel)
    metric, _ = batch.measure()
    assert (metric["failed"], metric["pending"], metric["import_errors"]) == (2, 1, 1)
    assert "解析待核 1 份" in text
    new, = [line for line in text.splitlines() if line.startswith("新收")]
    prior, = [line for line in text.splitlines() if line.startswith("旧页续识")]
    assert "失败 1" not in new and "待识别 1" not in new
    assert "失败 1" in prior and "待识别 1" in prior
    old.tracking_no = "YT0000000003078"
    old.product_issue = ""
    assert "失败 1" not in refresh(panel)


def test_no_ghost_on_retire_or_next_batch(panel):
    old = page("old", panel.folder/"old.xps", waiting=True)
    batch = panel.open_with(old)
    old.product_issue = ""
    batch.retire({"old"})
    panel.records.clear()
    panel.by_id.clear()
    assert not refresh(panel)
    commit(panel, "TCP", page("a", panel.folder/"first.xps"))
    refresh(panel)
    batch.last -= 5
    commit(panel, "TCP", page("b", panel.folder/"second.xps"))
    text = refresh(panel)
    assert "新收 1 份 · 入队 1 页 · 已出单号 1" in text
    assert not any(t in text for t in ("旧页", "补收", "恢复"))


def test_duplicate_in_same_group_and_after_idle_keeps_first_commit(panel):
    batch = panel.open_with()
    for pid in ("a", "b"):
        commit(panel, "TCP", page(pid, panel.folder/f"{pid}.xps"))
    rec = page("c", panel.folder/"c.xps")
    event = Arrival(Path(rec.source_path), "合成原件", "TCP")
    batch.push(event)
    batch.push(event)
    panel.records.append(rec)
    panel.by_id["c"] = rec
    batch.finish([event, event], {"receipt_pages": {event.path: ["c"]}, "skipped_files": [event.path]})
    assert "新收 3 份 · 入队 3 页 · 已出单号 3" in refresh(panel)
    assert batch.skips == 1
    other = Arrival(panel.folder/"again.xps", "合成原件", "TCP")
    batch.push(other)
    batch.finish([other], {"skipped_files": [other.path]})
    text = refresh(panel)
    assert "新收 4 份 · 入队 3 页 · 已出单号 3" in text and "重复跳过 2 次" in text
    batch.last -= 5
    batch.push(event)
    batch.finish([event], {"skipped_files": [event.path]})
    assert "新收 4 份 · 入队 3 页 · 已出单号 3" in refresh(panel)
    assert list(batch.rows) == ["a", "b", "c"]
    assert batch.skips == 3
    later = Arrival(panel.folder/"later.xps", "合成原件", "TCP")
    batch.push(later)
    batch.finish([later], {"skipped_files": [later.path]})
    assert refresh(panel).splitlines() == ["新收 1 份 · 入队 0 页 · 已出单号 0", "重复跳过 1 次"]


def test_mixed_120_pages_by_identity_including_multipage_recovery(panel):
    rows = [page(str(i), panel.folder/f"old{i}.xps", waiting=True) for i in range(64)]
    for r in rows[30:]:
        r.tracking_no = ""
    batch = panel.open_with(*rows)
    batch.resume(rows)
    for r in rows:
        r.tracking_no = "YT0000000003078"
        r.product_issue = ""
    for i in range(20):
        path = panel.folder/f"saved{i}.xps"
        commit(panel, "启动补收", page(f"a{i}", path), page(f"b{i}", path, 2))
    for i in range(16):
        commit(panel, "TCP", page(f"c{i}", panel.folder/f"{i}.xps"))
    assert refresh(panel).splitlines() == [
        "新收 16 份 · 入队 16 页 · 已出单号 16",
        "补收 20 份 · 入队 40 页 · 已出单号 40",
        "旧页续识 64 页 · 仅补商品 30 · 补出单号 34"]
    info, lines = batch.measure(True)
    assert (info["received"], info["queued"], info["tracking"]) == (36, 56, 120)
    assert len(batch.rows) == len(lines) == 120
    assert sum("补收" in line and "第 2 页" in line for line in lines) == 20


def test_failed_parse_can_later_commit_and_clear_pending(panel):
    batch = panel.open_with()
    source = panel.folder/"saved.xps"
    event = Arrival(source, "合成原件", "启动补收")
    batch.push(event)
    batch.finish([event], {"errors": ["synthetic failure"]})
    assert "解析待核 1 份" in refresh(panel)
    commit(panel, "启动补收", page("a", source), page("b", source, 2))
    assert refresh(panel) == "补收 1 份 · 入队 2 页 · 已出单号 2"
    assert not batch.unparsed


def test_saved_multipage_xps_and_new_arrival_keep_file_and_page_units(tmp_path, formal_session):
    from io import BytesIO
    from zipfile import ZipFile, ZIP_DEFLATED
    from src.ui.accept091 import until
    from src.ui.main_window import MainWindow
    from tests.test_live091 import data

    base = tmp_path / "multi"
    folder = base / "inbox"
    folder.mkdir(parents=True)
    old = folder / "tcp_20261216_010101_001.xps"
    # One actual two-page file, with the existing font referenced by both pages.
    with ZipFile(BytesIO(data(5))) as template, ZipFile(old, "w", ZIP_DEFLATED) as out:
        for name in template.namelist():
            body = template.read(name)
            if name.endswith(".fdoc"):
                line = next(v for v in body.splitlines() if b"<PageContent " in v)
                body = body.replace(line, line + b"\n" + line.replace(b"1.fpage", b"2.fpage"))
            if name.endswith(("1.fpage", "1.fpage.rels")):
                out.writestr(name.replace("1.fpage", "2.fpage"), body.replace(b"3078", b"4179"))
            out.writestr(name, body)
    app = QApplication.instance() or QApplication([])
    w = MainWindow(base, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                   read_autostart=False, auto_prompt_unknown=False)
    try:
        w.show()
        until(lambda: not w.intake.busy and len(w.records) == 2)
        fresh = folder / "tcp_20261216_010101_002.xps"
        fresh.write_bytes(data(5, [("3078", "5280")]))
        w._harvester_bridge.job_arrived.emit(str(fresh), "new", "TCP")
        until(lambda: not w.intake.busy and len(w.records) == 3)
        w.receipt_timer.timeout.emit()
        info, lines = w.intake.batch.measure(True)
        assert (info["received"], info["queued"], info["tracking"]) == (2, 3, 3)
        assert [r.tracking_no[-4:] for r in w.records] == ["3078", "4179", "5280"]
        assert len({r.page_id for r in w.records}) == 3 and not any(r.selected for r in w.records)
        assert "补收 1 份 · 入队 2 页 · 已出单号 2" in w.receipt.text()
        assert "新收 1 份 · 入队 1 页 · 已出单号 1" in w.receipt.text()
        assert "第 2 页" in lines[1] and not w.history_db.list_print_batches()
        # Legacy inbox senders may reuse a name for different content.
        before = [r.page_id for r in w.records]
        fresh.write_bytes(data(5, [("3078", "6391")]))
        w._harvester_bridge.job_arrived.emit(str(fresh), "changed", "TCP")
        until(lambda: not w.intake.busy and len(w.records) == 4)
        w.receipt_timer.timeout.emit()
        assert [r.page_id for r in w.records[:3]] == before
        assert "新收 2 份 · 入队 2 页 · 已出单号 2" in w.receipt.text()
        assert len(w.intake.batch.measure(True)[1]) == 4
        assert not w.history_db.list_print_batches()
    finally:
        w.force_quit()
        app.processEvents()


def test_mixed_progress_and_long_warnings_scroll_in_small_area(panel):
    from PySide6.QtWidgets import QScrollArea
    old = page("old", panel.folder/"first.xps", waiting=True)
    batch = panel.open_with(old)
    commit(panel, "启动补收", page("saved", panel.folder/"saved.xps"))
    commit(panel, "TCP", page("new", panel.folder/"new.xps"))
    panel.resize(365, 145)
    batch.isolated = 2
    panel.intake.paused = True
    text = refresh(panel)
    assert all(word in text for word in ("入队暂停", "隔离待核 2 份", "补收", "新收", "旧页续识"))
    bar = panel.findChild(QScrollArea).verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert panel.receipt.visibleRegion().boundingRect().bottom() == panel.receipt.rect().bottom()
