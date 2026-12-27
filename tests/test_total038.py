"""A printed total can justify two real rows, never two reads of a single row."""
import json
from threading import Event
from time import monotonic

import pytest

from src import batch_printer, book, book_local, label_rows, manifest, page_evidence, shipped
from src.mdparse import parse_product_items
from src.models import WaybillRecord
from src.ui.accept091 import until
from tests.test_book016 import remove_dup
from tests.test_dispatch038 import stats
from tests.test_ocr_rows038 import FIRST
from tests.test_queue015 import click, desk, select, settle


def label(rec, second=640, total="合计4件", score=.999):
    rec.product_issue = ""
    rec.product_source = "局部识别"
    rec.items = [parse_product_items([FIRST])[0][0] for _ in range(2)]
    rec.sku = rec.items[0].sku
    rec.product_info = "; ".join(it.text for it in rec.items)
    rows = [(FIRST, 560, 591, .998), (FIRST, second, second+31, .999)]
    if total:
        rows.append((total, 725, 760, score))
    assert label_rows.reconcile(rec, rows)


@pytest.mark.parametrize("bad", [
    dict(second=560), dict(second=585), dict(total=""), dict(total="合计3件"), dict(score=.91),
])
def test_repeated_position_or_missing_or_weak_total_invalidates_prior_proof(bad):
    rec = WaybillRecord(file_sha256="a"*64, page_index=1)
    label(rec)
    assert label_rows.checked_total(rec) == 4
    label(rec, **bad)
    assert rec.goods_review and not label_rows.checked_total(rec)
    assert "repeat_proof" not in rec.detail


def test_repeated_item_total_only_applies_to_original_page_and_exact_rows():
    rec = WaybillRecord(file_sha256="a"*64, page_index=1)
    label(rec)
    for field, value in [("file_sha256", "b"*64), ("page_index", 2), ("manual_verified", True)]:
        old = getattr(rec, field)
        setattr(rec, field, value)
        assert not label_rows.checked_total(rec)
        setattr(rec, field, old)
    assert label_rows.checked_total(rec) == 4
    rec.items[1].sku = "002-A"
    assert not label_rows.checked_total(rec)


@pytest.mark.parametrize("y,weak", [(560, False), (635, True)])
def test_no_supplement_from_overlapping_rows_or_weak_total(monkeypatch, y, weak):
    sheet = page_evidence.Sheet(600, 1000, "XPS", totals=[4], uncertain_total=weak)
    for top in [560, y]:
        sheet.add(FIRST, (20, top, 580, top+30), .999, "CPU", role="商品/数量")
    monkeypatch.setattr(book_local.runtime, "require_formal", lambda: None)
    monkeypatch.setattr(book_local, "source", lambda db, row: (WaybillRecord(source_format="XPS"), "v1"))
    monkeypatch.setattr(page_evidence, "inspect", lambda rec: sheet)
    monkeypatch.setattr(book_local, "write", lambda *a, **k: pytest.fail("不应写入"))
    assert book_local.supplement(None, {"goods": []}, Event()) == "待核"


def test_two_real_rows_count_once_across_retry_supplement_repeat_and_registration(desk, monkeypatch, tmp_path):
    w = desk
    remove_dup(w)
    db = w.history_db
    rec = w.records[0]
    label(rec)
    assert label_rows.checked_total(rec) == 4
    db.upsert_pages_batch(w.records)
    select(w, 0)
    with monkeypatch.context() as refused:
        for p in ("print_xps_bytes", "print_xps_via_gdi"):
            refused.setattr(batch_printer, p, lambda *a, **kw: dict(ok=False, error="测试队列拒绝"))
        click(w.btn_direct)
        settle(w)
    assert not w.sent and rec.batch_state == "failed" and not db.unresolved()
    assert not book.counts(book.snapshot(db))["printed"]
    if not rec.selected:
        select(w, 0)
    until(lambda: monotonic() >= w.side.print_flow.until, 2)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1 and db.count_completed_tasks() == 1
    assert manifest.load(db, w.book.run)["units"] == 4
    def primary():
        rows = [r for r in book.snapshot(db) if r["printed"] and not r["issue"]]
        assert len(rows) == 1 and rows[0]["pid"] == rec.page_id and rows[0]["qty"] == 4
        return rows[0]
    row = primary()
    with db.batch_transaction(read_only=True) as c:
        facts = json.loads(c.execute("SELECT facts FROM print_evidence WHERE attempt=?", (row["aid"],)).fetchone()[0])
    assert [(g["row"], g["qty"]) for g in facts["goods"]["goods"]] == [(1, 2), (2, 2)]
    assert book_local.supplement(db, row, Event()) == "保留"
    click(w.book.back)
    w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    select(w, next(i for i, r in enumerate(w.proxy_model.visible_records()) if r.page_id == rec.page_id))
    until(lambda: monotonic() >= w.side.print_flow.until, 2)
    click(w.btn_direct)
    settle(w)
    assert len(w.sent) == 1
    click(w.side.proceed)
    settle(w)
    assert len(w.sent) == 2 and db.count_completed_tasks() == 1
    assert primary()["aid"] == row["aid"]
    assert book.mark(w.shipping, [primary()]) == 1
    day = shipped.read_today(db)
    assert (day.packages, day.units) == (1, 4)
    report = stats(book.snapshot(db), tmp_path/"同页两行.xlsx")
    assert (report["首打包"], report["已发件"], report["关联补打次数"]) == (1, 4, 1)
