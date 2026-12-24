"""Real application entry points, synthetic files and pre-device interception only."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock
import pytest
from tests.test_live091 import win,deliver,idle,create,confirmation,output,parse_file,pick_current
from src.print_settings import PrinterPrintSettings
from src import adaptive,isolated_guard
from src.page_evidence import inspect

assert isolated_guard.active()


def test_shop_boundary():
    r=parse_file(Path("assets/drill/4.xps"),enable_ocr=False)[0]
    sheet=inspect(r)
    other=deepcopy(r)
    other.shop_name="同平台隔壁店"
    key=inspect(other).shape
    print("SHOP",r.shop_name,sheet.shape,other.shop_name,key)
    assert key!=sheet.shape


def test_frozen_after_restart(win,monkeypatch,tmp_path):
    w=win
    deliver(w,5)
    idle(w)
    h=w.home
    pick_current(h)
    w.print_settings_store.set("隔离输出",PrinterPrintSettings(copies=2,paper_preset="76x130"))
    confirmation(monkeypatch)
    send=Mock(return_value=dict(ok=True,job_id=88))
    monkeypatch.setattr(output,"print_xps_bytes",send)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=True,state="verified"))
    h.preview()
    idle(w)
    assert send.call_count==1
    with w.history_db.batch_transaction() as c:
        print("RUN_SOURCE",list(map(tuple,c.execute("SELECT * FROM run_source"))))
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='print_manifest'").fetchone()
    from src import manifest
    run=manifest.recent(w.history_db)[0][0]
    report=manifest.load(w.history_db,run)
    print("PRINT",json.dumps(report,ensure_ascii=False))
    assert report["units"]==2 and report["copies"]==2 and report["sheets"]==2
    assert not w.records and w.book.isVisible()
    rec=w.history_db.get_batch_records(run)[0]
    base=w.base_dir
    w.force_quit()
    x=create(base)
    try:
        assert manifest.load(x.history_db,run)==report
        from tests.approval014 import reviewed
        output.execute_batch_print([rec],"隔离输出",history_db=x.history_db,
                         approval=reviewed(x.history_db,[rec],original=run),is_reprint=True,reprint_of_batch_id=run)
        assert send.call_count==2
        assert manifest.load(x.history_db,run)==report
        Path(rec.source_path).write_bytes(b"changed")
        assert manifest.load(x.history_db,run)==report and not x.home.selected()
    finally:
        x.force_quit()


from src import manifest
from tests import test_live091, test_check0122


def test_mixed_segments_and_double_click(win,monkeypatch):
    test_check0122.test_partial_failure(win,monkeypatch)
    db=win.history_db
    run=manifest.recent(db)[0][0]
    result=manifest.load(db,run)
    print("PARTIAL",json.dumps(result,ensure_ascii=False))
    assert result["title"]=="部分提交" and result["sheets"]==1 and result["units"]==2
    assert result["pages"][0]["seq"]==1 and result["excluded"][0]["seq"]==2
    win.force_quit()
    x=create(win.base_dir)
    try:
        assert manifest.load(x.history_db,run)==result and not x.home.selected()
    finally:
        x.force_quit()


@pytest.mark.parametrize("status",["failed","unknown","unverified"])
def test_conservative_recovery(win,monkeypatch,status):
    test_live091.test_no_silent_retry(win,monkeypatch,status)
    db=win.history_db
    run=manifest.recent(db)[0][0]
    result=manifest.load(db,run)
    print("UNSURE",status,result["title"],result["units"],result["states"])
    assert result["units"]==result["sheets"]==0
    if status=="failed":
        assert result["title"]=="未提交成功"
        return
    assert result["title"]=="结果未明"
    db.reconcile_batch(run,"confirmed")
    db.reconcile_batch(run,"confirmed")
    assert manifest.load(db,run)["units"]==2
    assert db.list_recent()[0]["print_count"]==1


def test_interrupted_after_handoff(win,monkeypatch):
    deliver(win,5)
    idle(win)
    pick_current(win.home)
    confirmation(monkeypatch)
    monkeypatch.setattr(output,"print_xps_bytes",Mock(return_value=dict(ok=True,job_id=88)))
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=True,state="verified"))
    db=win.history_db
    monkeypatch.setattr(db,"update_batch_verification",lambda *a,**k:None)
    win.home.preview()
    idle(win)
    run=manifest.recent(db)[0][0]
    assert manifest.load(db,run)["units"]==0
    win.force_quit()
    w=create(win.base_dir)
    try:
        db=w.history_db
        db.recover_interrupted_batches()
        assert db.get_print_batch(run)["status"]=="unknown" and not w.home.selected()
        assert not db.recover_interrupted_batches()
        db.reconcile_batch(run,"confirmed")
        assert db.list_recent()[0]["print_count"]==1 and manifest.load(db,run)["units"]==2
    finally:
        w.force_quit()

def test_combined_delivery(win,monkeypatch,tmp_path):
    from src.dispatch import DEFAULT
    from src.shipped import read_today
    from openpyxl import load_workbook
    from datetime import datetime,timedelta
    w=win
    desk=w.shipping
    rows=[]
    for no,shop,order,name,sku,spec,qty in [
            ("1007123","岚河店","L-001","水瓶","P","青",4),
            ("1007123","岚河店","L-002","水瓶","R","红",3),
            ("1007123","岚河店","L-002","瓶盖","T","青",1),
            ("2007123","北山店","B-001","水瓶","P","青",5),
            ("1007124","岚河店","L-001","水瓶","P","青",2)]:
        rows.append(dict(platform="淘宝",shop=shop,order=order,tracking="YT000000"+no,carrier="圆通",
                        product=name,sku=sku,spec=spec,qty=str(qty),packing="1",line=sku,wave="早班"))
    assert desk.ingest(rows)==5 and desk.ingest(rows)==0
    for no in ("1007123","2007123","1007124"):
        deliver(w,2,[("0003076",no)])
    test_check0122.settle(w)
    h=w.home
    pick_current(h)
    assert len(h.selected())==3,[(x.tracking,x.issue,x.batch) for x in h.lines]
    h.move(0,2)
    idle(w)
    ids=[p.pid for p in h.selected()]
    parts=sorted(desk.pending(w.records),key=lambda p:ids.index(p["page_id"]))
    bid=desk.confirm("西线第二批",parts,DEFAULT)
    h.schedule()
    idle(w)
    assert all(p.locked for p in h.selected())
    confirmation(monkeypatch)
    sent=Mock(return_value=dict(ok=True,job_id=41))
    monkeypatch.setattr(output,"print_xps_bytes",sent)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=True,state="verified"))
    h.preview()
    idle(w)
    assert sent.call_count==1
    db=w.history_db
    run=manifest.recent(db)[0][0]
    r=manifest.load(db,run)
    print("COMBINED",json.dumps(r,ensure_ascii=False))
    assert [p["pid"] for p in r["pages"]]==ids
    assert r["units"]==15 and [g["units"] for g in r["groups"]]==[6,5,3,1]
    assert r["groups"][0]["positions"]==[2,3] and len(r["pages"][2]["goods"])==3
    assert "未查到" in manifest.shipment(db,r)
    assert desk.event(bid,"已发",event_id="synthetic-ev") and not desk.event(bid,"已发",event_id="synthetic-ev")
    assert "3 包" in manifest.shipment(db,r)
    now=datetime.now()
    assert read_today(db,now).units==15 and not read_today(db,now+timedelta(days=1)).lines
    path=tmp_path/"明细.xlsx"
    manifest.export(db,r,path)
    with pytest.raises(ValueError):manifest.export(db,r,path)
    book=load_workbook(path,read_only=True)
    assert sum(row[11] for row in list(book["逐页明细"].values)[1:])==15
    assert sum(row[5] for row in list(book["备货汇总"].values)[1:])==15
    book.close()
    import os
    if os.getenv("SD013_EVIDENCE") and isolated_guard.active():
        folder=Path(os.environ["V08ROOT"])/"check"/os.environ["SD013_EVIDENCE"]
        assert folder.parent==Path(os.environ["V08ROOT"])/"check"
        folder.mkdir()
        (folder/path.name).write_bytes(path.read_bytes())
        for rec in w.records:
            (folder/(rec.tracking_no+".xps")).write_bytes(Path(rec.source_path).read_bytes())
        (folder/"rows.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2),"utf8")
        (folder/"frozen.json").write_text(json.dumps(r,ensure_ascii=False,indent=2),"utf8")
    w.force_quit()
    x=create(w.base_dir)
    try:
        assert manifest.load(x.history_db,run)==r
        assert "3 包" in manifest.shipment(x.history_db,r) and read_today(x.history_db,now).units==15
        assert not x.home.selected()
    finally:x.force_quit()


def test_legacy_scope_and_holdout(tmp_path):
    from src.history_db import HistoryDB
    samples=adaptive.demo_samples()
    pkg=adaptive.design(samples,1)
    key=pkg["layout"]
    with HistoryDB(tmp_path/"trial.sqlite") as db:
        store=adaptive.Store(db)
        store.install(pkg)
        store.choose(key,1)
        with db.batch_transaction() as c:
            old=store.history(key)[0][1]
            old.pop("merchant")
            c.execute("UPDATE recipes SET report=?",(json.dumps(old),))
        assert not store.active(key)
        with pytest.raises(ValueError):store.choose(key,1)
        with pytest.raises(ValueError):store.add(dict(samples[0],merchant=""),"bad")
        assert store.history(key)[0][0]==pkg
        other=deepcopy(pkg)
        other["layout"]="9"*20
        other["digest"]=adaptive.digest({k:v for k,v in other.items() if k!="digest"})
        with pytest.raises(ValueError):store.install(other)
        crossed=deepcopy(samples)
        crossed[-1]["merchant"]="unknown"
        with pytest.raises(ValueError):adaptive.design(crossed,1)
        for field in ("uid","group","variant","family"):
            leak=deepcopy(samples)
            leak[-1][field]=leak[0][field]
            with pytest.raises(ValueError):adaptive.benchmark(pkg,leak)


def test_explicit_evidence_only(win,monkeypatch):
    from src.review_edit import Corrections
    w=win
    deliver(w,5)
    test_check0122.settle(w)
    db=w.history_db
    r=w.records[0]
    page=inspect(r)
    editor=Corrections(db)
    cid=w.home.feedback.rounds.active
    ver=db.pending_document_page(r.page_id)
    assert not editor.store.samples(page.shape)
    print("TRAIN",page.goods(),editor.training_reason(r,page))
    assert "演练单" in editor.training_reason(r,page)
    with pytest.raises(ValueError):editor.teach(ver,page,cid,r)
    from src import runtime
    monkeypatch.setattr(runtime,"formal",lambda:False)
    assert not editor.training_reason(r,page)
    with pytest.raises(ValueError):editor.teach(ver,page,"not-this-batch",r)
    assert editor.teach(ver,page,cid,r)
    assert not editor.teach(ver,page,cid,r)
    changed,_=editor.save(ver,page,"商品","门店别名",0,w.records)
    with pytest.raises(ValueError):editor.teach(db.pending_document_page(r.page_id),page,cid,r)
    assert editor.training_reason(changed,page) and not editor.store.samples(page.shape)
    editor.undo(db.pending_document_page(r.page_id))
    assert not editor.store.samples(page.shape)


def test_export_denied_and_no_evidence(win,monkeypatch,tmp_path):
    db=win.history_db
    assert not manifest.recent(db)
    with pytest.raises(ValueError,match="旧批次"):manifest.load(db,"legacy")
    test_check0122.test_partial_failure(win,monkeypatch)
    r=manifest.load(db,manifest.recent(db)[0][0])
    path=tmp_path/"受限.xlsx"
    monkeypatch.setattr(manifest,"_save_book",Mock(side_effect=PermissionError("写入失败")))
    with pytest.raises(PermissionError):manifest.export(db,r,path)
    assert not path.exists() and manifest.load(db,r["run"])==r
    with db.batch_transaction() as c:c.execute("UPDATE print_manifest SET checksum='broken'")
    with pytest.raises(ValueError):manifest.load(db,r["run"])

@pytest.mark.parametrize("case",["disk","selection","copies","cancel"])
def test_no_unapproved_handoff(win,monkeypatch,case):
    from src.ui.dialogs import BatchPrintConfirmDialog
    deliver(win,5)
    idle(win)
    h=win.home
    pick_current(h)
    send=Mock(return_value=dict(ok=True,job_id=12))
    monkeypatch.setattr(output,"print_xps_bytes",send)
    if case=="disk":
        confirmation(monkeypatch)
        monkeypatch.setattr(manifest,"freeze",Mock(side_effect=PermissionError("模拟写盘权限不足")))
    elif case=="selection":
        confirmation(monkeypatch,lambda:h.search.setText("范围变化"))
    elif case=="copies":
        confirmation(monkeypatch,lambda:win.print_settings_store.set("隔离输出",PrinterPrintSettings(copies=3)))
    else:
        monkeypatch.setattr(BatchPrintConfirmDialog,"exec",lambda d:d.DialogCode.Rejected)
    h.preview()
    idle(win)
    assert not send.called and not win.history_db.list_print_batches()
    assert not manifest.recent(win.history_db)
    assert win.history_db.load_active_pages()[0].batch_state=="pending"


def test_two_unknowns_are_independent(win,monkeypatch):
    deliver(win,5)
    deliver(win,5,[("3078","4078")])
    idle(win)
    pick_current(win.home)
    assert len(win.home.selected())==2
    confirmation(monkeypatch)
    send=Mock(return_value=dict(ok=True,job_id=24))
    monkeypatch.setattr(output,"print_xps_bytes",send)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=False,state="timeout"))
    win.home.preview()
    idle(win)
    db=win.history_db
    run=manifest.recent(db)[0][0]
    dlg=win.open_unknown_recovery_dialog(auto_exec=False)
    assert dlg.table.rowCount()==2 and manifest.load(db,run)["units"]==0
    dlg.reconcile_batch_at(0,"confirmed")
    assert manifest.load(db,run)["units"]==2
    assert dlg.reconcile_batch_at(0,"not_printed") is None
    dlg.reconcile_batch_at(1,"not_printed")
    assert manifest.load(db,run)["units"]==2 and send.call_count==1
    assert [p["status"] for p in db.get_print_batch(run)["attempts"]]==["confirmed","failed"]
    # Both handoffs remain auditable. Only the page confirmed on paper keeps its credit.
    assert {r["tracking_no"][-4:]:r["print_count"] for r in db.list_recent()}=={"3078":1,"4078":0}
    assert [a["spool_job_id"] for a in db.get_print_batch(run)["attempts"]]==["24","24"]


def test_keyboard_and_long_values(win,monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from src.ui.manifest_view import fill
    from src.ui.accept091 import wait
    deliver(win,7)
    idle(win)
    h=win.home
    pick_current(h)
    q=h.queue
    q.focus(0,True)
    original=[p.pid for p in h.selected()]
    assert len(original)>1
    QTest.keyClick(q,Qt.Key.Key_Down,Qt.KeyboardModifier.AltModifier)
    idle(win)
    assert h.selected()[1].pid==original[0]
    h.undo.click()
    idle(win)
    q.focus(0,True)
    QTest.keyClick(q,Qt.Key.Key_Space)
    assert [p.pid for p in h.selected()]==original[1:]
    assert list(q.ordinals.values())==list(range(1,len(original)))
    QTest.keyClick(q,Qt.Key.Key_Space)
    assert [p.pid for p in h.selected()]==original
    # Fixed paint colours under a high-contrast local palette, no OS changes.
    from PySide6.QtGui import QColor,QPalette
    v=h.result
    palette=v.palette()
    palette.setColor(QPalette.ColorRole.Window,QColor("black"))
    palette.setColor(QPalette.ColorRole.WindowText,QColor("white"))
    v.setPalette(palette)
    title="户外耐热保温收纳水瓶"*9
    table=v.table
    fill(table,[(title,"深海蓝特别加长款","独立演练店",12,309)])
    assert table.item(0,0).toolTip()==title and table.item(0,4).text()=="309"
    fill(table,[])
    assert not table.rowCount()
