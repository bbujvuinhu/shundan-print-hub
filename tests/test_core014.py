"""D 盘合成闭环。共用原 78 项的控件、真实数据库和设备前替身。"""
import csv
import os
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog
from tests.conftest import formal_session
from tests.test_live091 import win, create, idle,pick_current
from tests import compare014 as lab
from src import manifest, print_plan, isolated_guard, runtime, upgrade
from src.history_db import HistoryDB
from src.print_settings import PrinterPrintSettings
from src.ui.dialogs import ReprintConfirmDialog, MisprintRecoveryDialog
from src.ui.accept091 import wait

assert isolated_guard.active() and not runtime.formal()
PR=lab.PR


def submit(w,d,route="home"):
    lab.press(w,d,route)
    lab.drain(w)
    return lab.state(w)


def test_real_parent_mix(win,monkeypatch):
    w=win
    d,opt=lab.setup(w,monkeypatch,"parent-mix",(7,))
    for i,r in enumerate(w.records):
        r.selected=i==1
    first=submit(w,d,"legacy")
    assert d["calls"][0]["tracking"]==["YT0000000003067"]
    db=w.history_db
    bid=first["batches"][0]["batch_id"]
    assert w.book.isVisible() and db.count_completed_tasks()==1 and len(w.records)==3
    w.book.back.click()
    w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    for r in w.records:
        r.selected=lab.tn(r)!="3075"
        if lab.tn(r)=="3073":
            r.add_review_reason("待核页")
    w.table_model.selection_state_changed.emit()
    opt["skip_review"]=True
    now=submit(w,d,"legacy")
    d.update(before=first,after=now)
    lab.save("parent-mix",d)
    assert len(d["calls"])==2 and d["calls"][1]["tracking"]==["YT0000000003062","YT0000000003067"]
    assert [a["reprint_flag"] for a in now["attempts"]]==[0,0,1]
    assert now["batches"][1]["is_reprint"]==0
    assert [p["units"] for p in now["picking"]]==[1,2] and not now["events"]
    assert sorted(h["count"] for h in now["history"])==[0,0,1,2]
    with db.batch_transaction() as c:
        assert list(map(tuple,c.execute("SELECT kind,parent FROM print_evidence ORDER BY rowid")))==[
            ("first",""),("first",""),("reprint",first["attempts"][0]["attempt_id"])]
    log=list(csv.reader(w.log_path.open(encoding="utf-8-sig")))
    assert [r[3] for r in log[-2:]]==["1","2"]
    assert "首打" in log[-2][-1] and "补打" in log[-1][-1]


@pytest.mark.parametrize("yes",[True,False])
def test_cancel_first_requires_manual_result(win,monkeypatch,yes):
    w=win
    d,opt=lab.setup(w,monkeypatch,"withdraw-"+str(yes))
    pick_current(w.home)
    lab.reprint_controls(w,d,opt,monkeypatch)
    current=submit(w,d)
    bid=current["batches"][0]["batch_id"]
    w.revert_batch_as_misprint(bid)
    w.start_workbench()
    idle(w)
    db=w.history_db
    assert not w.home.selected() and db.unresolved()[0]["batch_id"]==bid
    assert manifest.load(db,bid)["units"]==0
    dlg=w.open_unknown_recovery_dialog(auto_exec=False)
    dlg.show()
    wait(40)
    (dlg.btn_confirm_printed if yes else dlg.btn_not_printed).click()
    dlg.close()
    idle(w)
    assert db.list_recent()[0]["print_count"]==int(yes)
    assert manifest.load(db,bid)["units"]==(2 if yes else 0)
    assert not db.unresolved()
    if not yes:
        w.records[0].selected=True
        submit(w,d,"legacy")
    assert len(d["calls"])==(1 if yes else 2)
    d.update(after=lab.state(w))
    lab.save(d["case"],d)


def test_generations_archive_and_concurrent_reversal(win,monkeypatch):
    w=win
    d,opt=lab.setup(w,monkeypatch,"generations")
    pick_current(w.home)
    lab.reprint_controls(w,d,opt,monkeypatch)
    first=submit(w,d)
    bid=first["batches"][0]["batch_id"]
    w.archive_batch_to_completed(bid,w.records[:],PR)
    db=w.history_db
    for i in range(2):
        assert w.open_reprint_batch_dialog(lab.state(w)["batches"][-1]["batch_id"])
        lab.drain(w)
    now=lab.state(w)
    d["after_reprint"]=now
    assert len(d["calls"])==3 and db.list_completed_tasks()[0]["print_count"]==3
    second,last=now["batches"][1:]
    assert last["reprint_of_batch_id"]==second["batch_id"]
    with HistoryDB(db.db_path) as peer, ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda x:x.revert_print_batch(last["batch_id"]),[db,peer]))
    assert sum(r["reverted_count"] for r in results)==1
    assert db.list_completed_tasks()[0]["print_count"]==2
    assert lab.state(w)["pages"][0]["last_batch_id"]==second["batch_id"]
    db.revert_print_batch(second["batch_id"])
    after=lab.state(w)
    assert after["pages"][0]["last_batch_id"]==bid and not after["pages"][0]["is_active"]
    assert db.list_completed_tasks()[0]["print_count"]==1 and after["history"][0]["count"]==1
    assert manifest.load(db,bid)["units"]==2
    d["after"]=after
    lab.save("generations",d)


def test_definite_failure_retry_and_partial_boundary(win,monkeypatch):
    w=win
    d,opt=lab.setup(w,monkeypatch,"retry",(7,"raw",5))
    pick_current(w.home)
    lab.reprint_controls(w,d,opt,monkeypatch)
    opt["action"]=lambda k:dict(ok=False,error="拒绝") if k=="RAW" else lab.ok
    first=submit(w,d)
    assert [x["kind"] for x in d["calls"]]==["XPS","RAW"]
    assert first["picking"][0]["units"]==8
    assert not w.open_reprint_batch_dialog(first["batches"][0]["batch_id"])
    assert w.book.isVisible() and w.history_db.count_completed_tasks()==4
    w.book.back.click()
    # Each deliberately retried segment receives a distinct spooler receipt.
    ids = iter((49, 50))
    opt["action"] = lambda k: dict(ok=True, job_id=next(ids))
    for r in w.records:
        r.selected=r.batch_state=="failed"
    w.table_model.selection_state_changed.emit()
    assert w.btn_print.isEnabled()
    after=submit(w,d,"legacy")
    d.update(first=first,after=after)
    lab.save("retry",d)
    assert [x["kind"] for x in d["calls"]]==["XPS","RAW","RAW","XPS"]
    assert [p["units"] for p in after["picking"]]==[8,4]
    assert all(a["count"]==1 for a in after["history"])
    from src import book
    receipts = book.snapshot(w.history_db)
    assert book.counts(receipts)["goods"] == 12
    assert sum(r["qty"] for r in receipts if r["run"] == after["batches"][-1]["batch_id"]) == 4


def test_more_than_300_and_manual_not_sent(win,monkeypatch):
    w=win
    d,opt=lab.setup(w,monkeypatch,"over300")
    pick_current(w.home)
    opt["verify"]=dict(ok=False,state="timeout")
    bid=submit(w,d)["batches"][0]["batch_id"]
    db=w.history_db
    with db.batch_transaction() as c:
        for i in range(335):
            key=f"new{i}"
            c.execute("""INSERT INTO print_batches(batch_id,idempotency_key,printer_name,locked_page_ids_json,
                total_pages,status,verify_status,created_at,updated_at) VALUES(?,?,?,'[]',0,'submitted',
                'verified','2099-01-01','2099-01-01')""",(key,key,PR))
            db.add_operation_log("print_submit",batch_id=key,item_count=1,created_at="2099-01-01")
    w.page_settings.refresh_operation_logs()
    assert any(x["batch_id"]==bid for x in w.page_settings._op_logs)
    assert w.page_settings.btn_open_unknown.isEnabled()
    dlg=w.open_unknown_recovery_dialog(auto_exec=False)
    assert len(dlg._batches)==1
    dlg.reconcile_batch_at(0,"not_printed")
    assert db.list_recent()[0]["print_count"]==0 and not db.unresolved()
    d.update(general=len(w.page_settings._op_logs),after=db.get_print_batch(bid))
    lab.save("over300",d)


@pytest.mark.parametrize("change",["settings","device","no-approval","page","layout","old-callback"])
def test_frozen_scope(win,monkeypatch,change):
    w=win
    d,opt=lab.setup(w,monkeypatch,"frozen-"+change)
    db=w.history_db
    cfg=PrinterPrintSettings()
    rows=deepcopy(w.records)
    reviewed,_=print_plan.capture(db,rows,"queue")
    plan=print_plan.approve("queue",reviewed,rows,PR,cfg,authorized=True)
    if change=="settings":cfg.copies=4
    if change=="no-approval":plan=None
    if change=="page":rows[0].page_index=2
    if change=="layout":
        with db.batch_transaction() as c:
            c.execute("INSERT INTO dispatch_setting VALUES('ad_page',?,'{}')",(rows[0].page_id,))
    if change=="old-callback":
        r=rows[0]
        r.tracking_no="YT0000000000000"
        for fn in (w._on_async_reprocess_finished,w._on_async_ocr_backfill_page_ready):
            fn("stale",r.page_id,r)
            assert w.records[0].tracking_no!="YT0000000000000"
    result=lab.output.execute_batch_print(rows,"else" if change=="device" else PR,
                    history_db=db,print_settings=cfg,approval=plan)
    assert not result["ok"] and not d["calls"] and not db.list_print_batches()


@pytest.mark.parametrize("change",["valid","missing","digest","archived"])
def test_legacy_replay(win,monkeypatch,change):
    w=win
    d,opt=lab.setup(w,monkeypatch,"prior-"+change)
    pick_current(w.home)
    lab.reprint_controls(w,d,opt,monkeypatch)
    db=w.history_db
    bid=submit(w,d)["batches"][0]["batch_id"]
    if change=="archived":
        w.archive_batch_to_completed(bid,w.records[:],PR)
    with db.batch_transaction() as c:
        c.execute("DELETE FROM print_evidence")
        c.execute("DELETE FROM run_source")
        if change=="missing":c.execute("DELETE FROM print_attempts")
        if change=="digest":c.execute("UPDATE print_batches SET pre_print_snapshot_json='{}'")
        if change=="archived":c.execute("DELETE FROM pages WHERE is_active=0")
    if change=="archived":
        w._on_reprint_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    else:
        w.open_reprint_batch_dialog(bid)
    lab.drain(w)
    assert len(d["calls"])==(2 if change in ("valid","archived") else 1)
    d.update(after=lab.state(w))
    lab.save(d["case"],d)


def test_upgrade_current_and_no_stale_snapshot(win,monkeypatch,tmp_path):
    w=win
    d,opt=lab.setup(w,monkeypatch,"rollback")
    pick_current(w.home)
    src=w.base_dir
    db=w.history_db
    pid=w.records[0].page_id
    assert submit(w,d)["picking"][0]["units"]==2
    w.force_quit()
    folder=tmp_path/"preflight"
    report=upgrade.rehearse(src,folder)
    assert not report["differences"]
    with HistoryDB(folder/upgrade.WORK/upgrade.DB) as cp:
        cp.begin_print_batch("pending",[pid],PR,is_reprint=True)
    with pytest.raises(ValueError):
        upgrade.rollback(folder,tmp_path/"unsafe")
    assert not (tmp_path/"unsafe").exists()
    again=tmp_path/"again"
    upgrade.rehearse(src,again)
    out=upgrade.rollback(again,tmp_path/"safe")
    with HistoryDB(out/upgrade.DB) as cp:
        assert cp.get_page(pid)["batch_state"]=="submitted"
    lab.save("rollback",dict(unchanged_verified=True,changed_blocked=True))


def test_reprint_widgets(win,monkeypatch):
    w=win
    d,opt=lab.setup(w,monkeypatch,"reprint-video")
    pick_current(w.home)
    lab.reprint_controls(w,d,opt,monkeypatch)
    first=submit(w,d)
    folder=lab.ART/lab.RUN
    folder.mkdir(exist_ok=True)
    def snap(widget,name):
        assert isolated_guard.active() and widget.isVisible()
        assert widget.grab().save(str(folder/(name+".png")))
    def choose(x):
        snap(x,"choice")
        x.btn_reprint.click()
    def typed(x):
        assert not x.btn_confirm.isEnabled()
        x.edt_confirm_text.setText("确认")
        wait(80)
        snap(x,"typed")
        assert x.btn_confirm.isEnabled()
        x.btn_confirm.click()
    monkeypatch.setattr(MisprintRecoveryDialog,"exec",lambda x:opt["modal"](x,choose))
    monkeypatch.setattr(ReprintConfirmDialog,"exec",lambda x:opt["modal"](x,typed))
    assert w.book.isVisible() and not w.records
    w.book.back.click()
    lab.misprint(w,d)
    assert len(d["calls"])==2 and d["calls"][0]["sha256"]==d["calls"][1]["sha256"]
    assert len(manifest.recent(w.history_db))==1
    d.update(first=first,after=lab.state(w))
    lab.save("reprint-video",d)

@pytest.mark.parametrize("text",["","欢迎再来"])
def test_layout_is_frozen_for_reprint(win,monkeypatch,tmp_path,text):
    from tests.demo_labels09 import generate,CASES
    from src.ad_footer import Reader,bind,compose,render
    from src.label_output import publish,versions,output_spec
    from src.xps_rewriter import PageSpec
    from src.models import WaybillRecord
    from src.history_db import compute_file_sha256
    from tests.approval014 import reviewed
    source=generate(tmp_path/"labels",CASES[:1])
    rec=WaybillRecord(source_path=str(source),file_sha256=compute_file_sha256(source),
                      page_index=1,seq=1,carrier="圆通",tracking_no="YT0000000005001")
    db=win.history_db
    db.record_received_batch([rec])
    found=Reader().find(rec)
    plan=bind(rec,compose(found,text=text,points=8,box=found.box))
    publish(win.shipping,versions(db,[rec]),[(rec,plan)])
    expected=render(output_spec(db,rec)).tobytes()
    assert render(PageSpec(source,1)).tobytes()!=expected
    calls=[]
    def catch(payload,printer,**kw):
        assert isolated_guard.active() and printer==PR
        calls.append(payload)
        return dict(ok=True,job_id=123)
    monkeypatch.setattr(lab.output,"print_xps_bytes",catch)
    monkeypatch.setattr(lab.output,"print_xps_via_gdi",catch)
    parent=""
    for turn in range(2):
        cfg=PrinterPrintSettings(paper_preset="76x130",compat_gdi=not turn)
        approval=reviewed(db,[rec],original=parent,settings=cfg)
        result=lab.output.execute_batch_print([rec],PR,history_db=db,print_settings=cfg,approval=approval)
        assert result["ok"]
        parent=result["batch_id"]
        path=tmp_path/f"out-{turn}.xps"
        path.write_bytes(calls[-1])
        assert render(PageSpec(path,1)).tobytes()==expected
        with db.batch_transaction() as con:
            con.execute("DELETE FROM dispatch_setting WHERE kind='ad_page'")
    assert len(calls)==2


def test_different_requests_two_connections(win,monkeypatch):
    from threading import Barrier
    from tests.approval014 import reviewed
    w=win
    d,opt=lab.setup(w,monkeypatch,"two-requests")
    db=w.history_db
    gate=Barrier(2)
    with HistoryDB(db.db_path) as other,ThreadPoolExecutor(2) as pool:
        def contend(owner):
            rows=deepcopy(w.records)
            plan=reviewed(owner,rows)
            opt["local"].db=owner
            gate.wait(timeout=8)
            return lab.output.execute_batch_print(rows,PR,history_db=owner,approval=plan,idempotency_key=plan.request)
        results=list(pool.map(contend,[db,other]))
    assert sum(r["ok"] for r in results)==len(d["calls"])==len(db.list_print_attempts())==1
    d.update(results=results,after=lab.state(w))
    lab.save("two-requests",d)


def test_devices_and_claim_reuse(win,monkeypatch):
    from tests.approval014 import reviewed
    w=win
    d,opt=lab.setup(w,monkeypatch,"reuse")
    cfg=w.print_settings_store
    assert cfg.get("QR-368BT").effective_paper_mm()==(76.,130.)
    cfg.set(PR,PrinterPrintSettings(paper_preset="100x150",copies=3,compat_gdi=True))
    assert cfg.get(PR).effective_paper_mm()==(100.,150.)
    db=w.history_db
    rows=deepcopy(w.records)
    plan=reviewed(db,rows,settings=cfg.get(PR))
    for _ in range(2):
        lab.output.execute_batch_print(rows,PR,history_db=db,approval=plan,print_settings=cfg.get(PR))
    assert len(d["calls"])==1 and d["calls"][0]["copies"]==3
    assert lab.state(w)["picking"][0]["units"]==2
    lab.save("reuse",d)

@pytest.mark.parametrize("case",["same","another-shop","same-tail","pieces"])
def test_reexport(win,monkeypatch,case):
    from tests.test_live091 import deliver
    from tests.test_read012 import settle
    w=win
    d,opt=lab.setup(w,monkeypatch,"reexport-"+case,ns=())
    db=w.history_db
    lab.reprint_controls(w,d,opt,monkeypatch)
    if case=="pieces":
        for i in (1,2):
            deliver(w,3,[("3078","3199"),("批次：早班",f"子母件 {i}/2")])
        settle(w)
        pick_current(w.home)
        assert len(w.home.selected())==2
        now=submit(w,d)
        assert len(d["calls"])==1 and len(d["calls"][0]["tracking"])==2
        assert len(now["attempts"])==2 and not any(x["reprint_flag"] for x in now["attempts"])
        assert now["picking"][0]["units"]==0  # no packing evidence
    else:
        deliver(w,5)
        settle(w)
        pick_current(w.home)
        original=w.records[0]
        assert original.shop_name and original.shop_platform
        first=submit(w,d)
        bid=first["batches"][0]["batch_id"]
        assert not w.records and w.book.isVisible() and db.count_completed_tasks()==1
        w.book.back.click()
        change={"same":("A01","Z01"),"another-shop":("栖川店","雪松店"),
                "same-tail":("YT0000000003078","YT0000001003078")}[case]
        deliver(w,5,[change])
        settle(w)
        assert len(w.records)==1
        new=w.records[0]
        assert new.page_id!=original.page_id and new.file_sha256!=original.file_sha256
        new.selected=True
        w.table_model.selection_state_changed.emit()
        assert w.btn_print.isEnabled()
        now=submit(w,d,"legacy")
        d.update(first=first,old=[original.page_id,original.tracking_no,original.shop_name],
                 new=[new.page_id,new.tracking_no,new.shop_name])
        if case=="same":
            assert new.tracking_no==original.tracking_no and new.is_duplicate
            assert len(d["calls"])==2 and d["dialogs"][-1]["dups"]==1
            assert new._print_source==bid
            with db.batch_transaction() as c:
                link=c.execute("SELECT kind,parent FROM print_evidence ORDER BY rowid DESC LIMIT 1").fetchone()
                assert tuple(link)==("duplicate",first["attempts"][0]["attempt_id"])
            assert now["attempts"][-1]["reprint_flag"]==1 and len(now["picking"])==1
            assert not w.records and not w.book.unfinished and db.count_completed_tasks()==2
            assert len(w.book.rows)==1 and w.book.rows[0]["count"]==1
        elif case=="another-shop":
            assert new.tracking_no==original.tracking_no and new.shop_name!=original.shop_name
            assert len(d["calls"])==1 and len(now["attempts"])==1
        else:
            assert new.tracking_no!=original.tracking_no and new.tracking_no[-4:]==original.tracking_no[-4:]
            assert len(d["calls"])==2 and not now["attempts"][-1]["reprint_flag"]
        assert sum(x["units"] for x in now["picking"])==(4 if case=="same-tail" else 2)
    d.update(after=now)
    lab.save(d["case"],d)
