"""Ensure business units survive independent, mixed and corrected consignments."""
from datetime import datetime
from types import SimpleNamespace
from openpyxl import load_workbook
from PySide6.QtCore import Qt

from src import ai_goods, ai_snapshot, arrange, book, manifest, quantities, shipped
from src.history_db import HistoryDB
from tests.test_book038 import printed, open_row, enter
from tests.test_queue015 import click, desk


def test_units_are_never_converted():
    def item(spec, n, unit="件"):
        return shipped.Line("B", "", "p", "", "", "", "", "A26", "茶壶", spec, n, "1", unit)

    def day(*lines):
        return shipped.Day("", "", lines, (), False)

    assert "暂无" in day().headline
    assert "2 件" in day(item("青", 2)).headline
    assert "2 套" in day(item("青", 2, "套")).headline
    combined = day(item("青", 11), item("青", 2, "套"), item("白", 18))
    assert combined.orders == 0 and combined.packages == 1 and combined.units == 31
    assert len(combined.goods_by_unit) == 3
    assert "29 件、2 套" in combined.headline and "平台订单号" in combined.headline
    assert "0 件" not in day(item("", 0)).headline
    assert quantities.goods([{"qty": 3}, {"qty": 0, "unit": "套"}]) == {"件": 3}
    assert quantities.text(quantities.goods([])) == "待核"


def test_queue_preview_and_product_query_keep_units():
    item = ("平台", "甲店", "茶壶", "A26", "青", "")
    line = SimpleNamespace(items=[(*item, 29), (*item, 2)], item_units=("", "套"),
                           pid="p", tail="0012", source="商品行", issue="", locked=False)
    assert quantities.text(quantities.selection([line])) == "29 件、2 套"
    assert "2套" in manifest.describe(line)
    notes = ai_goods.describe([line], {"p": SimpleNamespace(page_index=1, is_duplicate=False)},
                              lambda: None, lambda *_: None)
    assert "29 件、2 套" in notes.headline
    assert {r[-1] for r in notes.tables[0][2]} == {"29 件", "2 套"}


def test_mixed_units_and_registered_quantity(desk, tmp_path):
    b, s, db = printed(desk)
    first, = book.snapshot(db)
    frozen = manifest.load(db, first["run"])
    open_row(b)
    click(s.fix)
    enter(s, "A26", "茶壶", "青", 2, "套")
    assert "2 套" in b.period_label.text()
    assert "2 套" in arrange.question("今天待发", db, [])
    single = tmp_path / "single.xlsx"
    book.export(book.snapshot(db), single, "全簿")
    wb = load_workbook(single, read_only=True)
    try:
        assert "套" in wb["汇总"]["F1"].value and wb["汇总"]["F2"].value == 2
    finally:
        wb.close()
    open_row(b)
    click(s.fix)
    click(s.add_goods)
    enter(s, "A26", "茶壶", "白", 29, "件")
    assert "29 件、2 套" in b.period_label.text()
    assert "29 件、2 套" == b.model.data(b.model.index(0, 5), Qt.DisplayRole)
    click(b.all)
    click(b.send)
    assert b.figures[3].text() == "29 件、2 套"
    answer = arrange.question("今天已发哪款最多", db, [])
    assert "29 件、2 套" in answer and "31 件" not in answer
    assert "茶壶" in answer and answer.count("2 套") == 2 and answer.count("29 件") == 2
    assert b.totals["sent"] == 1 and b.totals["units"] == 31
    with HistoryDB(db.db_path) as other:
        rows = book.snapshot(other)
        assert len(rows) == 1 and rows[0]["state"] == "已发"
        assert "29 件、2 套" in shipped.read_today(other).headline
        now = datetime.now()
        with other.batch_transaction(read_only=True) as connection:
            snap = ai_snapshot._aggregate(connection, now.date(), now, False, lambda: None)
        assert snap.sent == (0, 1, 31) and "29 件、2 套" in snap.shipping
        assert manifest.load(other, first["run"]) == frozen
        book.export(rows, tmp_path / "book.xlsx", "全簿")
        manifest.export(other, frozen, tmp_path / "batch.xlsx")
    wb = load_workbook(tmp_path / "book.xlsx", read_only=True)
    try:
        headers, data = list(wb["汇总"].values)
        assert data[1:] == (1, 0, 1, 31, 31, 0, 0)
        assert headers[4:6] == ("已发数量合计", "可核数量合计")
        assert list(wb["分单位数量"].values)[1:] == [("件", 29, 29), ("套", 2, 2)]
        assert "数量合计" in wb["发货明细"]["F1"].value
    finally:
        wb.close()
    wb = load_workbook(tmp_path / "batch.xlsx", read_only=True)
    try:
        notes = dict(wb["口径"].values)
        assert notes["备货数量合计"] == 31 and notes["分单位数量"] == "29 件、2 套"
        assert sorted((r[5], r[-1]) for r in list(wb["备货汇总"].values)[1:]) == [(2, "套"), (29, "件")]
    finally:
        wb.close()
    assert len(desk.sent) == db.count_completed_tasks() == 1


def test_unknown_keeps_numeric_compatibility_without_showing_zero(desk, tmp_path):
    b, _, db = printed(desk)
    click(b.all)
    click(b.send)
    assert b.figures[3].text() == "待核"
    assert "0 件" not in arrange.question("今天已发", db, [])
    path = tmp_path / "unknown.xlsx"
    book.export(book.snapshot(db), path, "全簿")
    wb = load_workbook(path, read_only=True)
    try:
        assert wb["发货明细"]["F2"].value is None
        for ref in ("E2", "F2"):
            cell = wb["汇总"][ref]
            assert cell.value == 0 and "待核" in cell.number_format
    finally:
        wb.close()
