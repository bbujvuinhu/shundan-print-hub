"""Public synthetic inputs only. Never start the listener, spooler or a live session."""
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from src import batch_printer, book, isolated_guard, live_queue, printer_manager, runtime, shipped
from src.history_db import HistoryDB
from src.ui.accept091 import wait
from tests.test_book016 import remove_dup
from tests.test_queue015 import click, desk, select, settle, ui

assert isolated_guard.active() and not runtime.formal()


def print_rows(w, *indices):
    for index in indices:
        select(w, index)
    click(w.btn_direct)
    settle(w)


def test_first_print_auto_archive_preserves_both_receipts(desk):
    w = desk
    remove_dup(w)
    db = w.history_db
    first, second = w.records[:2]
    print_rows(w, 0, 1)
    bid = first.last_batch_id
    before = db.get_print_batch(bid)
    assert len(w.sent) == 1 and before["verify_status"] == "verified"
    assert [a["status"] for a in before["attempts"]] == ["submitted"] * 2
    assert w.book.isVisible() and db.count_completed_tasks() == 2
    assert book.counts(book.snapshot(db))["pending"] == 2
    assert not {first.page_id,second.page_id}.intersection(r.page_id for r in w.records)
    assert not w.finish_book(bid)
    assert db.count_completed_tasks() == 2
    assert db.get_print_batch(bid) == before
    assert db.get_page(first.page_id)["batch_state"] == "submitted"
    assert second.page_id not in {r.pid for r in live_queue.project(w.shipping, w.records)}
    rows = book.snapshot(db)
    assert len(rows) == 2 and all(r["proof"] == "提交通过" for r in rows)
    assert book.mark(w.shipping, rows) == 2
    with pytest.raises(ValueError):
        book.mark(w.shipping, rows)
    assert shipped.read_today(db).packages == 2
    assert len(w.sent) == 1
    with HistoryDB(db.db_path) as reopened:
        assert book.counts(book.snapshot(reopened))["sent"] == 2


@pytest.mark.parametrize("mode", ["no_id", "enum_error", "busy", "paused", "deleted", "zero"])
def test_insufficient_evidence_requires_reconciliation(desk, monkeypatch, mode):
    w = desk
    remove_dup(w)
    db = w.history_db
    if mode == "no_id":
        def device(data, printer, **kw):
            w.sent.append(data)
            return {"ok": True, "job_id": 0}
        monkeypatch.setattr(batch_printer, "print_xps_bytes", device)

    def jobs(printer):
        if mode == "enum_error":
            raise OSError("synthetic queue unavailable")
        bits = {"busy": printer_manager.JOB_STATUS_PRINTING,
                "paused": printer_manager.JOB_STATUS_PAUSED,
                "deleted": printer_manager.JOB_STATUS_DELETED}
        return [SimpleNamespace(job_id=48, status=bits.get(mode, 0))]

    def verifier(printer, ids, **kwargs):
        return printer_manager.verify_spool_jobs_completion(
            printer, ids, timeout_sec=.05, poll_interval_sec=.02, list_jobs_fn=jobs,
            inspect_printer_fn=lambda p: SimpleNamespace(reachable=True, has_fault=False))

    monkeypatch.setattr(batch_printer, "verify_spool_jobs_completion", verifier)
    print_rows(w, 0)
    bid = w.records[0].last_batch_id
    rows = book.snapshot(db)
    assert len(w.sent) == 1 and len(rows) == 1
    batch = db.get_print_batch(bid)
    assert batch["status"] == "unknown" and batch["verify_status"]
    assert rows[0]["issue"] == "待核实" and rows[0]["proof"] != "提交通过"
    assert not book.counts(rows)["printed"] and not book.mark(w.shipping, rows)
    dialog = w.open_unknown_recovery_dialog(auto_exec=False)
    dialog.reconcile_batch_at(0, "confirmed")
    dialog.reconcile_batch_at(0, "confirmed")
    assert len(dialog.reconciled_results) == 1
    assert not db.reconcile_batch(bid, "confirmed")["reconciled_page_ids"]
    assert book.counts(book.snapshot(db))["printed"] == 1
    assert shipped.read_today(db).packages == 0 and len(w.sent) == 1


@pytest.mark.parametrize("constraint", ["archive", "date", "sent", "search"])
def test_next_ledger_visit_shows_new_print_once(desk, constraint):
    w = desk
    remove_dup(w)
    click(w.nav_btn_ledger)
    p = w.book
    if constraint == "archive":
        click(p.legacy)
    elif constraint == "date":
        click(p.quick[1])
    elif constraint == "sent":
        p.axis.setCurrentIndex(1)
    else:
        p.search.setText("无匹配")
    click(w.nav_btn_workbench)
    print_rows(w, 0, 4)
    assert p.isVisible() and p.run and len({r["run"] for r in p.rows}) == 1
    assert p.stack.currentIndex() == p.axis.currentIndex() == 0 and p.mode == 3
    assert not p.search.text() and p.model.rowCount() == 2
    assert p.totals["pending"] == 2 and p.totals["excluded"] == 1
    click(p.excel)
    wb = load_workbook(p.last_export, read_only=True)
    try:
        assert list(wb["汇总"].values)[1][1:4] == (2, 2, 0)
        assert len(list(wb["纯单号"].values)) == 3
    finally:
        wb.close()
    p.axis.setCurrentIndex(1)
    assert not p.rows
    click(w.nav_btn_workbench)
    click(w.nav_btn_ledger)
    assert p.axis.currentIndex() == 1  # no new print, retain deliberate selection


def test_default_work_filter_survives_restart_and_keeps_exceptions(desk):
    w = desk
    remove_dup(w)
    print_rows(w, 0, 4)
    path = w.base_dir
    w.force_quit()
    other = ui(path)
    try:
        assert other.proxy_model.status_filter == "work"
        assert len(other.records) == 3 and other.proxy_model.rowCount() == 3
        assert other.history_db.count_completed_tasks() == 2
        assert book.counts(book.snapshot(other.history_db))["pending"] == 2
        click(other._status_pills["submitted"])
        assert other.proxy_model.rowCount() == 0
        click(other._status_pills["all"])
        assert other.proxy_model.rowCount() == 3
    finally:
        other.force_quit()
        wait(10)


def test_related_copy_requires_explicit_confirmation_and_never_counts_twice(desk):
    w = desk
    remove_dup(w)
    original = w.records[2]
    print_rows(w, 2)
    click(w.book.back)
    click(w._status_pills["all"])
    click(w.btn_undo)
    assert original.page_id not in {r.page_id for r in w.records}
    assert original.tracking_no == w.records[6].tracking_no
    wait(680)
    print_rows(w, 6)
    assert len(w.sent) == 1 and w.side.proceed.isEnabled()
    assert w.side.checks.item(0, 1).text() == "补打"
    click(w.side.proceed)
    settle(w)
    assert len(w.sent) == 2
    rows = book.snapshot(w.history_db)
    assert len(rows) == 1 and rows[0]["count"] == 1
    assert book.mark(w.shipping, rows) == 1
    assert shipped.read_today(w.history_db).packages == 1


@pytest.mark.parametrize("verified", [True, False])
def test_failed_raw_does_not_validate_earlier_xps(desk, monkeypatch, tmp_path, verified):
    w = desk
    remove_dup(w)
    sample = tmp_path / "synthetic.raw"
    sample.write_bytes(b'SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"YT0000000004151"\r\nPRINT 1,1\r\n')
    assert w.load_xps_files([sample], allow_duplicate_prompt=False) == 1
    assert w.records[-1].source_format == "RAW"
    checks = []

    def verify(printer, jobs, **kw):
        checks.append(jobs)
        return dict(ok=verified, state="verified" if verified else "spooler_error")

    monkeypatch.setattr(batch_printer, "verify_spool_jobs_completion", verify)
    monkeypatch.setattr(batch_printer, "print_raw_bytes", lambda *a, **kw: dict(ok=False, error="simulated"))
    original = w.records[0].page_id
    print_rows(w, 0, len(w.records)-1)
    assert len(w.sent) == 1 and checks == [[48]]
    assert w.records[-1].batch_state == "failed"
    assert w.history_db.get_page(original)["batch_state"] == ("submitted" if verified else "unknown")
    assert (original in {r.page_id for r in w.records}) == (not verified)
    assert w.history_db.count_completed_tasks() == int(verified)
    rows = book.snapshot(w.history_db)
    assert book.counts(rows)["printed"] == int(verified)
    assert not shipped.read_today(w.history_db).packages


def test_reused_job_id_for_two_segments_cannot_prove_both(desk, monkeypatch, tmp_path):
    w = desk
    remove_dup(w)
    sample = tmp_path / "synthetic.raw"
    sample.write_bytes(b'SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"YT0000000004151"\r\nPRINT 1,1\r\n')
    assert w.load_xps_files([sample], allow_duplicate_prompt=False) == 1
    monkeypatch.setattr(batch_printer, "print_raw_bytes", lambda *a, **kw: dict(ok=True, job_id=48))
    print_rows(w, 0, len(w.records) - 1)
    assert [w.records[i].batch_state for i in (0, -1)] == ["unknown", "unknown"]
    batch = w.history_db.get_print_batch(w.records[0].last_batch_id)
    assert batch["verify_status"] == "unresolved_missing_or_reused_job_id"
    assert not book.counts(book.snapshot(w.history_db))["printed"]
