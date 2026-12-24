"""Ordering, engine isolation and fault boundaries of automatic, post-commit OCR."""
from threading import Event, get_ident

from src import async_jobs, detail_sheet
from src.async_jobs import AsyncJobManager
from src.history_db import HistoryDB
from src.mdparse import parse_file
from src.models import ProductItem
from src.ocr_benchmark import recommend
from src.ocr_schedule import choose_plan, Plan, Pool, MAX_PROCESSES
from tests.bench_cpu06 import fixture


def test_capacity_limits_and_probe():
    assert choose_plan(True,2,30000)==Plan(1,1,"低核心保护")
    assert choose_plan(True,32,1234)==Plan(1,1,"内存保护")
    assert choose_plan(True,32,30000,failed=True)==Plan(1,1,"引擎降级")
    assert choose_plan(True,16,30000).workers>choose_plan(False,16,30000).workers>1
    for cpu in (3,4,6,8,10,12,16,32,64,96):
        for available in (1400,1800,1900,2500,32000):
            for fast in (True,False):
                plan=choose_plan(fast,cpu,available)
                assert 1<=plan.workers<=MAX_PROCESSES
                assert plan.workers*plan.threads<cpu
                assert plan.workers*500<=available-900
                assert choose_plan(fast,cpu,available,receiving=True).workers<=2
    normal=dict(workers=1,threads=2,cpu=True,correct=12,wrong=0,cold_ms=1000,rounds_ms=[900,920])
    fast=dict(normal,workers=2,rounds_ms=[790,800])
    assert "三轮全对" in recommend([normal,fast])
    for change in [dict(workers=1),dict(cpu=False),dict(wrong=1),dict(correct=11),
                   dict(rounds_ms=[520,910]),dict(cold_ms=1020)]:
        assert "均衡" in recommend([normal,dict(fast,**change)])


def test_cancelled_wave_does_not_reassign_pipe_early():
    pool=Pool()
    done=Event()
    def task(i):
        if i==1:
            assert done.wait(3)
        else:
            done.set()
        return i
    try:
        assert list(pool.ordered(task,[1,2],done.is_set,fixed=Plan(2,1,"test")))==[]
        assert done.is_set()
        assert list(pool.ordered(lambda x:x+1,[3,4],lambda:False,fixed=Plan(1,1,"test")))==[4,5]
    finally:
        pool.close()


def exercises(tmp_path,monkeypatch,action):
    rows=[parse_file(fixture(tmp_path,701+i,"整页位图","手套【2件】"),
                     enable_ocr=True,defer_ocr=True)[0] for i in range(4)]
    ids=[r.page_id for r in rows]
    assert all(not r.tracking_no and r.product_issue=="待补识别" for r in rows)
    code={pid:f"YT{701+i:013d}" for i,pid in enumerate(ids)}
    jobs=AsyncJobManager()
    monkeypatch.setattr(jobs.scanner,"plan",lambda:Plan(2,1,"test"))
    monkeypatch.setattr("src.ocr_schedule.cpu_masks",lambda:[0,0])
    first=Event()
    ready=Event()
    release=Event()
    calls=[]
    decoders=set()
    writer=set()
    committed=[]
    def decode(data,part,xml,rec,**kwargs):
        pid=rec.page_id
        decoders.add(get_ident())
        if kwargs.get("header_only"):
            if pid==ids[0]:
                assert first.wait(6)
            if pid==ids[1]:
                first.set()
            rec.tracking_no=code[pid]
            rec.carrier="圆通"
            return True
        ready.set()
        assert release.wait(8)
        calls.append(pid)
        rec.items=[ProductItem(name="手套",sku="001",quantity=ids.index(pid)+1)]
        return True
    monkeypatch.setattr(async_jobs,"enrich_xps_page_with_roi_ocr",decode)
    monkeypatch.setattr(detail_sheet,"read",lambda *a,**k:False)
    with HistoryDB(tmp_path/"burst.sqlite") as db:
        db.record_received_batch(rows)
        real=db.apply_document_tracking
        def write(page,*args,**kwargs):
            writer.add(get_ident())
            committed.append(page.page_id)
            return real(page,*args,**kwargs)
        monkeypatch.setattr(db,"apply_document_tracking",write)
        def submit(rs):
            return jobs.submit_ocr_backfill(rs,history_db=db,automatic=True,
                on_page_ready=lambda pid,r:writer.add(get_ident()))
        try:
            submit(rows+rows)
            assert ready.wait(10)
            assert committed==ids and len(decoders)==2 and len(writer)==1 and writer.isdisjoint(decoders)
            assert [r.tracking_no for r in db.load_active_pages()]==list(code.values())
            assert all(not r.items for r in db.load_active_pages())
            submit(rows)
            assert jobs.recognition_depth()==4
            if action=="sort":
                assert db.reorder_document_pages(ids,ids[::-1])
                with db.batch_transaction() as con:
                    con.execute("UPDATE pages SET is_active=0 WHERE page_id=?",(ids[0],))
                db.update_page_manual_overrides(ids[1],dict(manual_verified=True,product_info="人工核对"))
            else:
                jobs.cancel_recognition()
            release.set()
            assert jobs.wait_for_done() and not jobs.recognition_depth()
            saved=db.load_active_pages()
            if action=="sort":
                assert [r.page_id for r in saved]==ids[:0:-1]
                assert saved[-1].manual_verified and not saved[-1].items
                assert [r.items[0].quantity for r in saved[:-1]]==[4,3]
                assert sorted(calls)==sorted(ids)
            else:
                assert not any(r.items for r in saved)
                submit(saved)
                assert jobs.wait_for_done()
                assert [r.items[0].quantity for r in db.load_active_pages()]==[1,2,3,4]
                assert committed==ids
            with db.batch_transaction() as con:
                history=list(con.execute("SELECT page_id,tracking_no FROM waybill_history"))
                assert len(history)==4 and dict(history)==code
        finally:
            release.set()
            jobs.shutdown(shutdown_ocr=False)


def test_sorted_removed_edited_in_flight(tmp_path,monkeypatch):
    exercises(tmp_path,monkeypatch,"sort")


def test_header_cancel_resume_without_duplicate_history(tmp_path,monkeypatch):
    exercises(tmp_path,monkeypatch,"stop")
