"""Guarded UX and transaction tests. All originals are synthetic."""
from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from pathlib import Path
import os
import threading
from copy import deepcopy
from tests.test_live091 import win,create,idle,deliver,confirmation,output,pick_current
from tests.test_read012 import settle
from src.ui.accept091 import wait,until
from src.incoming import Arrival
from src import isolated_guard, review_edit as edits
from src.ui.check_queue import selected_rows
from src.history_db import compute_file_sha256
from unittest.mock import Mock
assert isolated_guard.active()
left=Qt.MouseButton.LeftButton


def load(w):
    root=Path(os.environ["V08ROOT"])/"review1"
    for i in range(2):
        p=w.intake.folder/f"synthetic-pick-{i}.xps"
        p.write_bytes((root/p.name).read_bytes())
        w.intake.push(Arrival(p,"合成测试","演练收单"))
    settle(w)
    assert len(w.records)==8 and len(selected_rows(w.home))==6
    return w.home


def ready(x):
    until(lambda:not x.awaiting and not x.job)
    assert not x.pid or x.page, (x.why.text(),x.note.text(),x.pid)
    return x


def open_queue(h):
    QTest.mouseClick(h.held,left)
    return ready(h.quick)


def test_review_resume_undo_multiclick_and_skip(win):
    h=load(win)
    x=open_queue(h)
    first=x.pid
    assert (x.name.text(),x.spec.text(),x.qty.text())==("手套","藏青","")
    assert x.view=="area" and not x.reveal.isChecked()
    x.toggle.click()
    assert x.view=="whole"
    x.toggle.click()
    assert x.view=="area"
    QTest.keyClicks(x.qty,"4")
    QTest.keyClick(x.qty,Qt.Key.Key_Return)
    assert x.pid==first and x.save.isEnabled()
    for k in (Qt.Key.Key_Return, Qt.Key.Key_Space):
        QApplication.sendEvent(x.save,QKeyEvent(QEvent.Type.KeyPress,k,Qt.KeyboardModifier.NoModifier,"",True,2))
        QApplication.sendEvent(x.save,QKeyEvent(QEvent.Type.KeyRelease,k,Qt.KeyboardModifier.NoModifier,"",True,2))
    assert not x.awaiting
    QTest.mouseClick(x.save,left)
    x.save.click()
    ready(x)
    assert x.pid!=first and x.name.text()=="帆布袋" and not x.qty.text(),(x.pid,x.note.text(),x.why.text())
    QTest.mouseDClick(x.save,left)
    assert not x.awaiting and len(selected_rows(h))==5
    x.back.click()
    ready(x)
    assert x.pid==first and x.qty.text()=="4" and x.undo.isEnabled()
    x.undo.click()
    ready(x)
    assert x.pid==first and x.qty.text()=="" and len(selected_rows(h))==6
    x.qty.setText("4")
    x.save.click()
    ready(x)
    x.skip.click()
    ready(x)
    assert not x.name.text() and "无法判断" in x.why.text() and not x.save.isEnabled()
    assert "空白" not in x.why.text()
    x.skip.click()
    ready(x)
    assert x.rec.shop_name=="云集店"
    next_pid=x.pid
    x.qty.setText("9")
    x.end.click()
    assert not h.feedback.prompt.isVisible()
    base=win.base_dir
    win.force_quit()
    w=create(base)
    try:
        h=w.home
        x=open_queue(h)
        assert x.pid==next_pid and not x.qty.text() and not h.feedback.prompt.isVisible()
        assert w.table_model.get_record(first).items[0].quantity==4
        for _ in range(3):
            x.skip.click()
            ready(x)
        assert not x.pid and "还剩 5 包" in x.stats.text() and not x.skip.isEnabled()
        x.end.click()
        assert len(selected_rows(h))==5
    finally:
        w.force_quit()


def test_scope_and_drafts(win):
    h=load(win)
    h.batch.setCurrentIndex(h.batch.findData("wave:晚班"))
    h.search.setText("6101")
    assert len(selected_rows(h))==1
    x=open_queue(h)
    assert x.rec.shop_name=="云集店"
    x.qty.setText("7")
    x.name.setText("帆布袋")
    assert "商品、件数" in x.save.text()
    x.save.click()
    ready(x)
    assert not x.pid and not h.held.isEnabled(),x.note.text()
    assert win.records[0].items[0].quantity is None
    assert win.records[4].items[0].name=="帆布袋" and win.records[4].items[0].quantity==7
    x.end.click()
    h.search.clear()
    h.batch.setCurrentIndex(h.batch.findData("*"))
    assert len(selected_rows(h))==5


def test_foreign_edit_and_missing_original(win):
    h=load(win)
    x=open_queue(h)
    pid=x.pid
    x.qty.setText("6")
    other=x.editor.save(x.ver,x.page,"数量","8",0,win.records)[0]
    x.save.click()
    assert not x.awaiting and not x.save.isEnabled() and x.png.isNull()
    assert next(r for r in win.history_db.load_active_pages() if r.page_id==pid).items[0].quantity==8
    win._on_async_ocr_backfill_page_ready("",pid,other)
    h.schedule()
    settle(win)
    x.end.click()
    x=open_queue(h)
    original=Path(x.rec.source_path)
    data=original.read_bytes()
    original.write_bytes(b"not an xps")
    x.qty.setText("2")
    x.save.click()
    assert x.png.isNull() and not x.save.isEnabled()
    x.retry.click()
    until(lambda:not x.job)
    assert x.png.isNull() and x.retry.isVisible() and not x.undo.isEnabled()
    original.write_bytes(data)
    x.retry.click()
    ready(x)
    assert not x.png.isNull()
    x.end.click()


def test_late_picture_new_arrival_and_reorder(win,monkeypatch):
    h=load(win)
    gate=threading.Event()
    original=edits.picture
    def pause(r):
        if r.page_id==win.records[0].page_id:
            assert gate.wait(15)
        return original(r)
    monkeypatch.setattr(edits,"picture",pause)
    h.held.click()
    x=h.quick
    prev=x.job
    x.skip.click()
    gate.set()
    ready(x)
    second=x.pid
    assert second==win.records[1].page_id and x.name.text()=="帆布袋"
    x.done(prev,"dispatch",None)
    assert x.pid==second and x.page
    h.sort()
    settle(win)
    deliver(win,5,[("×2",""),("3078","6108")])
    settle(win)
    assert len(x.order)==6 and x.pid==second
    x.end.click()


def test_no_review_and_missing_page(win):
    deliver(win,7)
    settle(win)
    h=win.home
    assert not h.held.isEnabled() and not h.quick
    h.check_now()
    assert not h.quick
    Path(win.records[0].source_path).rename(Path(win.records[0].source_path).with_suffix(".missing"))
    h.schedule()
    settle(win)
    h.held.click()
    x=h.quick
    until(lambda:not x.job)
    assert x.png.isNull() and not x.save.isEnabled() and not x.reveal.isEnabled()
    assert x.skip.isEnabled() and x.retry.isVisible()
    x.end.click()

def test_multiple_products_and_rollback(win,monkeypatch):
    h=load(win)
    r=deepcopy(win.records[0])
    r.items.append(edits.ProductItem(name="短袖",specification="蓝"))
    win.history_db.upsert_page(r,sort_order=0)
    assert win.table_model.update_record_in_place(r)
    h.schedule()
    settle(win)
    x=open_queue(h)
    assert x.item.count()==2
    x.qty.setText("4")
    original=x.editor.save
    def fail(*a,**kw):
        original(*a,**kw)
        raise RuntimeError("模拟中断")
    with monkeypatch.context() as patch:
        patch.setattr(x.editor,"save",fail)
        x.save.click()
        assert x.current() and not x.awaiting and "模拟中断" in x.note.text()
        assert not next(a for a in win.history_db.load_active_pages() if a.page_id==r.page_id).items[0].quantity
    x.save.click()
    ready(x)
    assert x.pid==r.page_id and x.item.currentIndex()==1 and x.name.text()=="短袖",x.note.text()
    x.qty.setText("3")
    x.save.click()
    ready(x)
    assert x.pid!=r.page_id
    assert [(a.name,a.specification,a.quantity) for a in win.table_model.get_record(r.page_id).items]==[("手套","藏青",4),("短袖","蓝",3)]
    x.end.click()


def test_rebatch_and_hold(win):
    h=load(win)
    x=open_queue(h)
    r=deepcopy(x.rec)
    r.label_wave="改批"
    win.history_db.upsert_page(r,sort_order=0)
    assert win.table_model.update_record_in_place(r)
    h.schedule()
    settle(win)
    assert x.png.isNull() and not x.save.isEnabled()
    x.end.click()
    h.alert.click()
    assert h.checking and not h.selected() and not h.cta.isEnabled()


def test_partial_failure(win,monkeypatch):
    deliver(win,3)
    settle(win)
    pick_current(win.home)
    f=win.dirs["inbox"]/"spl_20261201_101010_018.raw"
    f.write_bytes(('SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"YT0000000004151"\r\n'
             'TEXT 30,410,"TSS24.BF2",0,1,1,"商品名称：帆布袋(米白) ×2"\r\nPRINT 1,1\r\n').encode("gb18030"))
    win._harvester_bridge.job_arrived.emit(str(f),"合成RAW","补收")
    settle(win)
    xps=Mock(return_value=dict(ok=True,job_id=12))
    raw=Mock(return_value=dict(ok=False,detail="模拟拒绝"))
    monkeypatch.setattr(output,"print_xps_bytes",xps)
    monkeypatch.setattr(output,"print_raw_bytes",raw)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**kw:dict(ok=True,state="verified"))
    confirmation(monkeypatch)
    h=win.home
    assert len(h.selected())==1
    pick_current(h)
    assert len(h.selected())==2
    h.preview()
    h.preview()
    idle(win)
    assert xps.call_count==raw.call_count==1
    assert win.book.isVisible() and len(win.records)==1 and not h.selected() and win.records[0].batch_state=="failed",[(r.batch_state,r.tracking_no) for r in win.records]
    assert len(win.history_db.list_print_batches())==1
