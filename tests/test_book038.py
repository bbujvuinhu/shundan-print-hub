"""Offscreen controls, simulated device and independent original / dispatch evidence."""
from threading import Event

import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QMessageBox
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest

from src import book, book_local, book_scan, manifest, shipped
from src.history_db import HistoryDB
from tests.test_book016 import remove_dup
from tests.test_queue015 import desk, click, select, settle, until


_exec = QMessageBox.exec


def reply_to_correction(monkeypatch, *, approve=False, cancel=Qt.Key_Return):
    """Exercise the actual localized buttons and the safe default, not a yes/no stub."""
    def show(box):
        assert box.windowTitle() == "更正已发明细"
        yes, no = box.button(QMessageBox.Yes), box.button(QMessageBox.No)
        assert (yes.text(), no.text()) == ("确认更正", "取消")
        assert box.defaultButton() == no and box.escapeButton() == no
        assert "不改变登记时间，不打印" in box.text()
        if approve:
            QTimer.singleShot(0, box, lambda: QTest.mouseClick(yes, Qt.LeftButton))
        else:
            QTimer.singleShot(0, box, lambda: QTest.keyClick(box, cancel))
        code = _exec(box)
        assert code == (QMessageBox.Yes if approve else QMessageBox.No)
        return code
    monkeypatch.setattr(QMessageBox, "exec", show)


def printed(w):
    remove_dup(w)
    select(w, 4)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1
    return w.book, w.side, w.history_db


def open_row(b):
    b.table.clearSelection()
    b.table.selectRow(0)
    assert len(b.choice()) == 1
    click(b.show_page)


def enter(s, sku, name, spec, qty, unit):
    for field, value in zip(s.inputs, (name, spec, str(qty))):
        field.setText(value)
    s.book_sku.setText(sku)
    s.book_unit.setText(unit)
    click(s.save)


def test_add_missing_product_and_keep_first_receipt(desk, tmp_path):
    w = desk
    b, s, db = printed(w)
    first, = book.snapshot(db)
    frozen = manifest.load(db, first["run"])
    open_row(b)
    click(s.fix)
    assert hasattr(s, "book_sku") and s.book_sku.isVisible()
    enter(s, "B82", "手套", "大号", 3, "双")
    old, = book.snapshot(db)
    assert old["qty"] == 3
    _, version = book_local.source(db, old)
    open_row(b)
    click(s.fix)
    assert s.add_goods.isVisible()
    click(s.add_goods)
    assert not s.book_sku.text() and not s.inputs[0].text()
    enter(s, "A26", "毛巾", "蓝色", 2, "件")
    row, = book.snapshot(db)
    assert row["qty"] == 5 and row["at"] == first["at"]
    assert [(g["sku"], g["name"], g["qty"], g["unit"]) for g in row["goods"]] == [
        ("B82", "手套", 3, "双"), ("A26", "毛巾", 2, "件")]
    assert book.select([row], search="a26") == book.select([row], search="手套") == [row]
    assert len(row["changes"]) == 2 and not book_scan.eligible(row)
    assert book_local.supplement(db, row, Event()) == "保留"
    with pytest.raises(ValueError):
        book_local.correct(db, old, version, 0, ("毛巾", "蓝色", "2"))
    assert manifest.load(db, first["run"]) == frozen and frozen["units"] == 0
    report = manifest.current(db, frozen)
    assert report["units"] == 5 and len(report["pages"]) == 1
    for source, target in (("book", tmp_path / "book.xlsx"), ("batch", tmp_path / "batch.xlsx")):
        if source == "book":
            book.export([row], target, "全簿")
        else:
            manifest.export(db, frozen, target)
        excel = load_workbook(target, read_only=True)
        try:
            sheet = excel["商品汇总" if source == "book" else "备货汇总"]
            data = list(sheet.values)[1:]
            assert {(x[1 if source == "book" else 2], x[5], x[-1]) for x in data} == {
                ("A26", 2, "件"), ("B82", 3, "双")}
            assert "印后更正" in excel.sheetnames
        finally:
            excel.close()
    click(b.all)
    click(b.send)
    with HistoryDB(db.db_path) as other:
        current, = book.snapshot(other)
        assert current["goods"] == row["goods"] and current["state"] == "已发"
        d = shipped.read_today(other)
        assert (d.packages, d.units) == (1, 5)
        assert {(x.sku, x.units, x.unit) for x in d.lines} == {("B82", 3, "双"), ("A26", 2, "件")}
    assert len(w.sent) == db.count_completed_tasks() == 1


def test_sent_is_read_only_until_explicit_dated_correction(desk, monkeypatch):
    w = desk
    b, s, db = printed(w)
    click(b.all)
    click(b.send)
    previous, = book.snapshot(db)
    assert not book_local.eligible(previous)
    with pytest.raises(ValueError):
        book_local.source(db, previous)
    open_row(b)
    assert not s.fix.isVisible()
    click(s.edit_sent)
    reply_to_correction(monkeypatch)
    enter(s, "0007", "茶杯", "白", 2, "个")
    assert book.snapshot(db) == [previous]
    reply_to_correction(monkeypatch, cancel=Qt.Key_Escape)
    click(s.save)
    assert book.snapshot(db) == [previous] and s.inputs[0].text() == "茶杯"
    reply_to_correction(monkeypatch, approve=True)
    click(s.save)
    after, = book.snapshot(db)
    assert after["sent"] == previous["sent"] and after["log"] == previous["log"]
    assert after["revision"] == previous["revision"] and after["qty"] == 2
    assert after["goods"][0]["sku"] == "0007" and len(after["changes"]) == 1
    assert (shipped.read_today(db).packages, shipped.read_today(db).units) == (1, 2)
    assert len(w.sent) == db.count_completed_tasks() == 1


def test_stale_sku_and_duplicate_line_do_not_overwrite(desk):
    b, s, db = printed(desk)
    row, = book.snapshot(db)
    _, version = book_local.source(db, row)
    book_local.correct(db, row, version, 0, ("手套", "大号", "3", "B82", "双"))
    current, = book.snapshot(db)
    with pytest.raises(ValueError):
        book_local.correct(db, current, version, 0, ("毛巾", "蓝色", "2"))
    with pytest.raises(ValueError):
        book_local.correct(db, current, version, 1, ("手套", "大号", "3", "B82", "双"), append=True)
    assert book.snapshot(db) == [current]
    with pytest.raises(ValueError):
        book_local.correct(db, row, version, 0, ("毛巾", "蓝色", "2", "A26", "件"))
    assert book.snapshot(db) == [current]


def test_late_first_preview_keeps_book_edit_help(desk, monkeypatch):
    b, s, db = printed(desk)
    with monkeypatch.context() as hold:
        hold.setattr(s, "render_next", lambda: None)
        open_row(b)
        click(s.fix)
        assert s.request and s.edit_box.isVisible() and "先保存第一行" in s.message.text()
    s.render_next()
    until(lambda: s.view.item is not None and not s.busy, 8)
    assert "先保存第一行" in s.message.text()
    assert len(desk.sent) == 1 and book.snapshot(db)[0]["qty"] == 0
    monkeypatch.setattr("src.ui.queue_side.render", lambda *_: b"")
    s.request = (s.source, s.view.target())
    s.render_next()
    until(lambda: not s.busy, 8)
    assert "原件缺失" in s.message.text() and s.edit_box.isVisible()


def test_other_original_actions_use_cancel_and_escape(desk, monkeypatch):
    from src import detail_links, runtime, xps_print
    w, s = desk, desk.side
    s.pid = w.records[0].page_id
    s.main_source = w.records[0]
    s.pages = [w.records[1]]
    monkeypatch.setattr(runtime, "require_formal", lambda: None)
    def unexpected(*a, **kw):
        pytest.fail("未确认，不应拆分或提交")
    monkeypatch.setattr(detail_links, "separate", unexpected)
    monkeypatch.setattr(xps_print, "print_xps_bytes", unexpected)
    monkeypatch.setattr(w, "_preflight_physical_printer", unexpected)
    expected = []
    def dismiss(box):
        yes, no = box.button(QMessageBox.Yes), box.button(QMessageBox.No)
        expected.append((yes.text(), no.text()))
        assert box.defaultButton() == box.escapeButton() == no
        QTimer.singleShot(0, box, lambda: QTest.keyClick(box, key))
        return _exec(box)
    monkeypatch.setattr(QMessageBox, "exec", dismiss)
    for key in (Qt.Key_Return, Qt.Key_Escape):
        s.detach()
        s.print_attachment()
    assert expected == [("确认拆分", "取消"), ("仅打印详单", "取消")] * 2
    assert not s.attachment_job and not w.sent
