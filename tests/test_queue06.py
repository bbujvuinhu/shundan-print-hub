"""Deterministic tests for backfill ordering, cancellation, edits and rollback."""
from threading import Event

from src.async_jobs import AsyncJobManager
from src.history_db import HistoryDB
from src.mdparse import parse_file
from src.ocr_engine import OcrRunResult, OcrTextItem, get_default_ocr_manager
from tests.bench_cpu06 import fixture


def test_priority_order_dedup_and_held_name(tmp_path,monkeypatch):
    files=[fixture(tmp_path,i,"普通图","品名：测试瓷勺") for i in range(1,5)]
    records=[parse_file(path,enable_ocr=True,defer_ocr=True)[0] for path in files]
    worker=AsyncJobManager()
    manager=get_default_ocr_manager()
    manager.clear_cache()
    calls=[]
    def ocr(image,**kwargs):
        calls.append((image.size, kwargs.get("verbatim", False), kwargs.get("allow_winrt_fallback")))
        return OcrRunResult(True,[OcrTextItem("品名：测试瓷勺",14,22,200,36)],engine_id="stub")
    monkeypatch.setattr(manager,"recognize_pil",ocr)
    with HistoryDB(tmp_path/"test.sqlite") as db:
        db.record_received_batch(records)
        observed=[]
        worker.prioritize_page(records[2].page_id)
        worker.submit_ocr_backfill(records+records,history_db=db,existing_records=records,
                                   on_page_ready=lambda pid,r:observed.append(pid))
        assert worker.wait_for_done()
        assert observed==[records[i].page_id for i in (2,0,1,3)]
        # Each page has one product ROI pass and one verbatim scan for a separate
        # goods sheet. Repeating the input must not schedule either pass twice.
        assert calls == [((600, 146), False, None), ((600, 146), True, False)] * 4
        assert all(not r.items for r in records)
        for row in db.load_active_pages():
            assert row.items[0].name=="测试瓷勺" and row.items[0].quantity is None and row.goods_review
    worker.shutdown(shutdown_ocr=False)


def test_cancel_edit_then_write_error(tmp_path,monkeypatch):
    records=[parse_file(fixture(tmp_path,i,"普通图","茶杯【2件】"),enable_ocr=True,defer_ocr=True)[0]
             for i in range(510,512)]
    manager=get_default_ocr_manager()
    manager.clear_cache()
    worker=AsyncJobManager()
    started,release=Event(),Event()
    def ocr(*args,**kwargs):
        started.set()
        assert release.wait(8)
        return OcrRunResult(True,[OcrTextItem("茶杯【2件】",12,22,200,36)],engine_id="stub")
    monkeypatch.setattr(manager,"recognize_pil",ocr)
    events=[]
    with HistoryDB(tmp_path/"test.sqlite") as db:
        db.record_received_batch(records)
        def schedule():
            return worker.submit_ocr_backfill(records,history_db=db,existing_records=records,
                  on_page_ready=lambda pid,r:events.append(pid))
        schedule()
        assert started.wait(8)
        schedule()
        assert worker.recognition_depth()==2
        worker.cancel_recognition()
        release.set()
        assert worker.wait_for_done() and not events and not worker.recognition_depth()
        assert not any(r.items for r in db.load_active_pages())
        db.update_page_manual_overrides(records[0].page_id,{"manual_verified":True,"product_info":""})
        real=db.upsert_page
        def fail_after_write(*args,**kwargs):
            real(*args,**kwargs)
            raise OSError("forced transaction rollback")
        monkeypatch.setattr(db,"upsert_page",fail_after_write)
        schedule()
        assert worker.wait_for_done() and not events
        assert not any(r.items for r in db.load_active_pages())
        monkeypatch.setattr(db,"upsert_page",real)
        schedule()
        assert worker.wait_for_done() and events==[records[1].page_id]
        saved=db.load_active_pages()
        assert saved[0].manual_verified and not saved[0].items and saved[1].items[0].quantity==2
    worker.shutdown(shutdown_ocr=False)
