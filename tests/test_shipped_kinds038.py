"""Count real unit-specific products, while keeping incomplete parcels traceable."""
from dataclasses import replace
from datetime import datetime, timedelta

from openpyxl import load_workbook
from src import book, book_local, manifest, shipped
from src.ui.shipped_dialog import TodayDialog
from tests.test_book038 import printed, open_row, enter, reply_to_correction
from tests.test_queue015 import desk, click, until


def test_empty_registration_and_next_day_correction(desk, monkeypatch, tmp_path):
    b, side, db = printed(desk)
    click(b.all)
    click(b.send)
    original, = book.snapshot(db)
    frozen = manifest.load(db, original["run"])
    day = shipped.read_today(db)
    assert (day.orders, day.packages, day.units) == (0, 1, 0)
    assert day.warnings and "0 款" in day.headline and "待核" in day.headline
    assert not day.goods and not day.goods_by_unit and len(day.lines) == 1
    dialog = TodayDialog(desk, db)
    try:
        dialog.show()
        until(lambda: dialog.snapshot is not None, 4)
        assert dialog.kind.itemText(0) == "商品汇总（0 款）"
        assert dialog.rows.rows == [("", "待补", "", "待核", "")]
        dialog.drill(dialog.rows.index(0, 0))
        assert dialog.rows.rowCount() == 1
        assert dialog.rows.rows[0][4] == original["tracking"]
    finally:
        dialog.close()

    now = datetime.now()
    tomorrow = now + timedelta(days=1)

    class NextDay(datetime):
        @classmethod
        def now(cls):
            return tomorrow

    monkeypatch.setattr(book_local, "datetime", NextDay)
    open_row(b)
    click(side.edit_sent)
    reply_to_correction(monkeypatch, approve=True)
    enter(side, "A26", "茶壶", "青", 2, "套")
    corrected, = book.snapshot(db)
    assert corrected["sent"] == original["sent"] and corrected["aid"] == original["aid"]
    day = shipped.read_today(db, now)
    assert not day.warnings and day.packages == 1 and "1 款" in day.headline
    assert "2 套" in day.headline and not shipped.read_today(db, tomorrow).lines
    assert manifest.load(db, original["run"]) == frozen
    assert len(desk.sent) == db.count_completed_tasks() == 1
    book.export([corrected], tmp_path/"day.xlsx", "全簿")
    wb = load_workbook(tmp_path/"day.xlsx", read_only=True)
    try:
        assert list(wb["商品汇总"].values)[1:] == [(original["shop"], "A26", "茶壶", "青", "已发", 2, "套")]
    finally:
        wb.close()


def test_same_product_in_more_parcels_and_unknown_quantity(desk, monkeypatch):
    from src.ui import shipped_dialog
    b, _, db = printed(desk)
    click(b.all)
    click(b.send)
    day = shipped.read_today(db)
    empty, = day.lines
    # Even the word used by the fallback label can be a real product name.
    known = shipped.Line("batch", "", "parcel-2", "t2", "", "", "", "S1", "待补", "", 0, "1")
    other = replace(known, parcel="parcel-3", tracking="t3", units=2)
    together = replace(day, lines=(empty, known))
    assert "1 款" in together.headline and "待核" in together.headline
    assert together.goods_by_unit == {("S1", "待补", "", "件"): 0}
    with_more = replace(day, lines=(empty, known, other))
    assert "1 款" in with_more.headline and "2 件" in with_more.headline
    assert with_more.packages == 3 and len(with_more.lines) == 3
    solo = replace(day, lines=(other,), warnings=())
    assert "1 款" in solo.headline and "2 件" in solo.headline
    split = replace(with_more, lines=with_more.lines + (replace(other, unit="套"),))
    assert "2 款" in split.headline and "2 件、2 套" in split.headline
    monkeypatch.setattr(shipped_dialog, "read_today", lambda _: split)
    d = TodayDialog(desk, db)
    try:
        d.show()
        until(lambda: d.snapshot is not None, 4)
        assert d.headline.text() == split.headline and d.kind.itemText(0) == "商品汇总（2 款）"
        assert d.rows.rowCount() == 3 and d.rows.rows[-1][3] == "待核"
        d.kind.setCurrentIndex(1)
        assert d.rows.rowCount() == 4 and d.rows.rows[1][6] == "待核"
    finally:
        d.close()
