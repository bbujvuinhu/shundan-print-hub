"""Operator-driven failure, repeat and workbook checks using the isolated print fixture."""
from openpyxl import load_workbook
import pytest
from time import monotonic
from src.ui.accept091 import until
from src import batch_printer, book, manifest, shipped
from tests.test_book016 import remove_dup
from tests.test_queue015 import click, desk, select, settle


def stats(rows, path, run=""):
    book.export(rows, path, "隔离核对", run=run)
    wb = load_workbook(path, read_only=True)
    try:
        header, values = list(wb["汇总"].values)
        return dict(zip(header, values))
    finally:
        wb.close()


@pytest.mark.parametrize("pages", [1, 2])
def test_rejected_then_one_success_counts_only_accepted_pages(desk, monkeypatch, tmp_path, pages):
    w = desk
    remove_dup(w)
    ids = [row.page_id for row in w.records if sum(x.quantity for x in row.items) == 2][:pages]
    assert len(ids) == pages
    def choose():
        for i, row in enumerate(w.proxy_model.visible_records()):
            if row.selected != (row.page_id in ids):
                select(w, i)
        assert [r.page_id for r in w.records if r.selected] == ids
    choose()
    rejected = []
    def refuse(data, *args, **kwargs):
        rejected.append(data)
        return dict(ok=False, error="隔离队列明确拒绝")
    with monkeypatch.context() as refused:
        refused.setattr(batch_printer, "print_xps_bytes", refuse)
        refused.setattr(batch_printer, "print_xps_via_gdi", refuse)
        click(w.btn_direct)
        settle(w)
    db = w.history_db
    assert rejected and not w.sent and not db.unresolved()
    assert not book.counts(book.snapshot(db))["printed"]
    assert not db.count_completed_tasks()
    assert [r.page_id for r in w.records if r.batch_state == "failed"] == ids
    choose()
    # Wait for the existing 650 ms double-click guard before a new deliberate request.
    until(lambda: monotonic() >= w.side.print_flow.until, 2)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1 and db.count_completed_tasks() == pages
    assert w.book.isVisible()
    rows = book.snapshot(db)
    assert [(r["pid"], r["qty"], r["state"]) for r in rows if r["printed"] and not r["issue"]] == [
        (pid, 2, "待发") for pid in ids]
    assert manifest.load(db, w.book.run)["units"] == 2 * pages
    assert book.mark(w.shipping, w.book.rows) == pages
    day = shipped.read_today(db)
    assert (day.packages, day.units) == (pages, 2 * pages)
    report = stats(book.snapshot(db), tmp_path/"重试.xlsx")
    assert (report["首打包"], report["已发件"], report["关联补打次数"]) == (pages, 2 * pages, 0)


def test_repeat_only_distinguishes_full_ledger_from_repeat_run(desk, tmp_path):
    w = desk
    remove_dup(w)
    db = w.history_db
    original = w.records[0].page_id
    select(w, 0)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1 and db.count_completed_tasks() == 1
    previous = w.book.run
    click(w.book.back)
    w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    rows = w.proxy_model.visible_records()
    select(w, next(i for i, r in enumerate(rows) if r.page_id == original))
    until(lambda: monotonic() >= w.side.print_flow.until, 2)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1
    click(w.side.proceed)
    settle(w)
    assert len(w.sent) == 2 and db.count_completed_tasks() == 1
    run = w.book.run
    assert run and run != previous
    ledger = book.snapshot(db)
    assert len(ledger) == 1 and ledger[0]["pid"] == original
    for batch, firsts in (("", 1), (run, 0)):
        report = stats(ledger, tmp_path/f"核对{firsts}.xlsx", batch)
        assert (report["首打包"], report["关联补打次数"]) == (firsts, 1)


def test_duplicate_peer_is_not_a_product_warning(desk):
    """Two distinct original XPS pages carry the same full tracking number."""
    w = desk
    rows = w.proxy_model.visible_records()
    first, second = rows[1], rows[6]
    assert first.tracking_no == second.tracking_no and first.tracking_no
    assert first.page_id != second.page_id and first.file_sha256 != second.file_sha256
    assert not first.goods_review and not second.goods_review
    select(w, 1)
    select(w, 6)
    click(w.btn_direct)
    settle(w)
    assert not w.sent and not w.history_db.list_print_batches()
    assert not book.snapshot(w.history_db)
    assert set(w.side.print_flow.issues) == {first.page_id, second.page_id}
    assert not w.side.proceed.isEnabled()
    assert w.side.checks.rowCount() == 2
