"""Only through run_isolated081. Click the real default workbench and intercept before devices."""
from copy import deepcopy
import ctypes
from hashlib import sha256
from io import BytesIO
import json,os
from pathlib import Path
import threading
from time import perf_counter
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PySide6.QtCore import Qt,QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialog,QMessageBox
from src import runtime,isolated_guard,manifest,batch_printer,desk_queue
from src.ui.accept091 import wait,until
from src.ui.main_window import MainWindow
from src.ui.theme import apply_app_theme, build_stylesheet
from src.ui.table_model import COL_TRACKING,COL_SELECT
from src.models import make_page_id
from src.history_db import check_record_duplicate_detail
from src.incoming import Arrival

assert isolated_guard.active() and not runtime.formal()
out=Path(os.environ["ARC_EVIDENCE"])/"desk"
out.mkdir(exist_ok=True)
assert out.is_relative_to(Path(os.environ["V08ROOT"]))


def save(name,obj):
    (out/(name+".json")).write_text(json.dumps(obj,ensure_ascii=False,indent=2,default=str),"utf8")


def click(b,pos=None):
    assert b.isEnabled() and b.isVisible(),b.objectName()
    QTest.mouseClick(b,Qt.LeftButton,pos=pos or b.rect().center())
    wait(30)


def header(w):
    h=w.table_view.horizontalHeader()
    click(h.viewport(),QPoint(16,h.height()//2))


def select(w,index):
    v=w.table_view
    cell=w.proxy_model.index(index,COL_SELECT)
    v.scrollTo(cell)
    click(v.viewport(),v._delegate.checkbox_rect(v.visualRect(cell)).center())


def settle(w):
    until(lambda:not w.side.print_flow.locked,30)
    wait(80)


def ui(path):
    w=MainWindow(path,enable_harvester=False,enable_tray=False,auto_check_devices=False,read_autostart=False)
    w.resize(1366,720)
    w.show()
    wait(60)
    return w


@pytest.fixture
def desk(tmp_path,monkeypatch):
    a=QApplication.instance() or QApplication([])
    # Reapplying identical QSS restyles every retained top-level window in this process.
    if a.styleSheet() != build_stylesheet():
        apply_app_theme(a)
    w=ui(tmp_path/"local")
    assert w.page_stack.currentIndex()==0 and not w.on_home() and w.side.isHidden()
    click(w.demo)
    assert len(w.records)==9
    w.sent=[]
    w.errors=[]
    def device(payload,printer,**args):
        assert isolated_guard.active() and printer=="QR-368BT"
        w.sent.append(payload)
        return dict(ok=True,job_id=48)
    def forbidden(*a,**kw):
        w.errors.append("unexpected dialog or channel")
        raise AssertionError(w.errors)
    monkeypatch.setattr(batch_printer,"print_xps_bytes",device)
    monkeypatch.setattr(batch_printer,"print_xps_via_gdi",forbidden)
    monkeypatch.setattr(batch_printer,"print_raw_bytes",forbidden)
    monkeypatch.setattr(batch_printer,"verify_spool_jobs_completion",lambda *a,**kw:dict(ok=True,state="verified"))
    monkeypatch.setattr(QDialog,"exec",forbidden)
    for op in ("question","critical","information","warning"):
        monkeypatch.setattr(QMessageBox,op,forbidden)
    monkeypatch.setattr(runtime,"formal",lambda:True)
    import src.main_window,src.ui.main_window
    for m in (src.main_window,src.ui.main_window):
        monkeypatch.setattr(m,"inspect_physical_printer_status",lambda p:SimpleNamespace(has_fault=False),raising=False)
    yield w
    assert not w.errors
    w.force_quit()
    a.processEvents()


def test_direct_four(desk):
    w=desk
    click(w._status_pills["duplicate"])
    header(w)
    rows=w.proxy_model.visible_records()
    assert [r.duplicate_count for r in rows]==[3,2,2,2]
    assert w.side.isHidden() and w.btn_direct.text()=="直接打印（4 张）"
    click(w.btn_direct)
    settle(w)
    assert len(w.side.print_flow.issues) == 4 and not w.sent
    assert not w.side.proceed.isEnabled()
    w.side.dismiss()
    click(w.btn_remove)
    click(w._status_pills["all"])
    for i in range(4):
        select(w, i)
    rows = w.records[:4]
    w.btn_direct.click()
    w.btn_direct.click()
    settle(w)
    print(w.lbl_status_left.text(),w.side.print_flow.issues)
    assert len(w.sent)==1 and w.side.isHidden()
    payload=w.sent[0]
    (out/"four.xps").write_bytes(payload)
    def digest(b):return sha256(b).hexdigest()
    expected=[digest(ZipFile(r.source_path).read("Documents/1/Resources/goods.png")) for r in rows]
    with ZipFile(BytesIO(payload)) as z:
        from xml.etree import ElementTree as E
        from posixpath import normpath,dirname,join
        def resolve(ref,base):return normpath(join(dirname(base),ref)).lstrip("/")
        fd=next(x for x in z.namelist() if x.endswith(".fdoc"))
        pages=[resolve(x.attrib["Source"],fd) for x in E.fromstring(z.read(fd)) if x.tag.endswith("PageContent")]
        actual=[digest(z.read(resolve(next(x.attrib["ImageSource"] for x in E.fromstring(z.read(p)).iter()
                     if x.tag.endswith("ImageBrush")),p))) for p in pages]
    assert expected==actual and len(actual)==4
    db=w.history_db
    with db.batch_transaction() as c:
        kinds=[r[0] for r in c.execute("select kind from print_evidence order by rowid")]
        assert kinds==["first"]*4 and not c.execute("select * from dispatch_event").fetchall()
    assert len(manifest.recent(db)) == 1 and len(w.records) == 1 and db.count_completed_tasks()==4
    save("direct",dict(clicks=3,dialogs=w.errors,kinds=kinds,ids=[r.page_id for r in rows],
         original=expected,output=actual,physical=0,sha=digest(payload)))


def test_remove_late_restart(desk):
    w=desk
    ids=[r.page_id for r in w.records]
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_remove)
    assert len(w.records)==5 and [r.page_id for r in w.history_db.load_active_pages()]==ids[:5]
    r=deepcopy(w.records[0])
    path=Path(r.source_path).with_name("late.xps")
    path.write_bytes(Path(r.source_path).read_bytes()+b"late")
    r.source_path=str(path)
    r.file_sha256=sha256(path.read_bytes()).hexdigest()
    r.page_id=make_page_id(r.file_sha256,0)
    r.is_duplicate,r.duplicate_count,r.duplicate_info,r.duplicate_kind=check_record_duplicate_detail(
        r.tracking_no,existing_table_records=w.records,history_db=w.history_db)
    assert r.is_duplicate
    r.seq=10
    r.selected=True
    w.history_db.record_received_batch([r])
    w._on_async_import_finished("late",dict(records=[r],live=True))
    assert not r.selected
    before=w.base_dir
    w.force_quit()
    x=ui(before)
    try:
        assert x.btn_undo.isVisible() and len(x.records)==6
        click(x.btn_undo)
        assert [v.page_id for v in x.records]==ids+[r.page_id]
        assert len(x.history_db.load_active_pages())==10
        assert all(Path(z.source_path).exists() and not z.selected for z in x.records)
        click(x._status_pills["duplicate"])
        header(x)
        click(x.btn_keep)
        assert len(x.records)==5
        save("removal",dict(initial=9,clicks=3,after=5,late=r.duplicate_count,restart=6,
             restored=10,keep=5,dialogs=w.errors,printed=len(w.sent)))
    finally:
        x.force_quit()


def test_mixed_print(desk):
    w=desk
    db=w.history_db
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_remove)
    click(w._status_pills["all"])
    select(w,4)
    click(w.btn_direct)
    settle(w)
    print(w.lbl_status_left.text(),w.side.print_flow.issues)
    assert len(w.sent)==1 and not w.book.rows[0]["goods"] and len(w.records)==4
    first=w.book.run
    click(w.book.back)
    w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    assert manifest.load(db,first)["units"]==0
    select(w,4)
    select(w,1)
    wait(700)
    click(w.btn_direct)
    settle(w)
    assert w.side.proceed.isVisible() and first==w.side.checks.item(1,2).toolTip() and not w.btn_direct.isEnabled()
    assert w.grab().save(str(out/"mixed.png"))
    click(w.side.proceed)
    settle(w)
    assert len(w.sent)==2,w.lbl_status_left.text()
    with db.batch_transaction() as c:
        recs=list(c.execute("SELECT attempt,kind,parent FROM print_evidence ORDER BY rowid"))
        assert [r[1] for r in recs]==["first","first","reprint"] and recs[2][2]==recs[0][0]
        assert not c.execute("select * from dispatch_event").fetchall()
    run=w.book.run
    click(w.book.back)
    hist=manifest.load(db,run)
    assert hist["units"]==1 and len(hist["excluded"])==1
    click(w.btn_goods)
    w.side.waves.setCurrentIndex(w.side.waves.findData("run:"+run))
    click(w.side.export)
    import openpyxl
    book=openpyxl.load_workbook(w.side.last_export)
    assert book["备货汇总"]["F2"].value==1
    save("mixed",dict(first=first,attempts=list(map(list,recs)),units=hist["units"],dialogs=w.errors))


def test_exceptions(desk):
    w=desk
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_keep)
    click(w._status_pills["all"])
    for i in (0,1,2,3,4):select(w,i)
    Path(w.records[0].source_path).unlink()
    Path(w.records[1].source_path).write_bytes(b"synthetic bad")
    w.records[2].batch_state="unknown"
    w.records[3].batch_state="submitting"
    click(w.btn_direct)
    settle(w)
    reasons=w.side.print_flow.issues
    assert len(reasons)==4 and not w.sent
    click(w.side.proceed)
    settle(w)
    assert len(w.sent)==1 and len(w.records)==4 and w.history_db.count_completed_tasks()==1
    assert not any(r.selected for r in w.records)
    save("unsafe",dict(reasons=reasons,printed=1,dialogs=w.errors))


def test_thousand(desk):
    w=desk
    start=perf_counter()
    rows=[]
    for i in range(1000):
        r=deepcopy(w.records[5 if i%2 else 0])
        r.tracking_no=f"YT{i+540000:013d}"
        r.file_sha256=sha256(str(i).encode()).hexdigest()
        r.page_id=make_page_id(r.file_sha256,0)
        r.seq=i+1
        rows.append(r)
    w.history_db.clear_active_pages()
    w.history_db.record_received_batch(rows)
    w.table_model.set_records(rows)
    wait(100)
    load=perf_counter()-start
    start=perf_counter()
    click(w._status_pills["duplicate"])
    header(w)
    assert sum(r.selected for r in rows)==500 and len(w.proxy_model.visible_records())==500
    elapsed=perf_counter()-start
    w._on_async_import_finished("late",dict(records=[deepcopy(desk_template(w,rows))],live=True))
    assert not w.records[-1].selected and sum(r.selected for r in w.records)==500
    click(w.btn_remove)
    assert len(w.records)==501
    click(w.btn_undo)
    assert len(w.records)==1001
    save("1000",dict(affinity=5,load=load,select=elapsed,includingUndo=perf_counter()-start,visible=500,late=1))


def desk_template(w,rows):
    r=deepcopy(rows[-1])
    r.file_sha256=sha256(b"last").hexdigest()
    r.page_id=make_page_id(r.file_sha256,0)
    r.seq=1001
    w.history_db.record_received_batch([r])
    return r


def test_ai(desk,monkeypatch):
    from src.page_evidence import inspect
    from src.goods_review import match_line
    w=desk
    click(w.btn_goods)
    side=w.side
    r=w.records[4]
    assert not r.items
    api=w.recognition
    count=[]
    page=inspect(r)
    print("caption",page.visible,"crop",len(page.crop or b""),page.note)
    assert page.crop and page.visible
    def response(png,**kw):
        assert png==page.crop
        count.append(sha256(png).hexdigest())
        if len(count)==1:raise TimeoutError()
        return {"line":page.visible,"name":"茶杯","spec":"白","qty":2}
    monkeypatch.setattr(api,"verify",response)
    side.read.click()
    assert not count and not side.ai.job
    side.grant.click()
    assert not side.grant.isChecked()
    api.set_key("isolated-stub")
    side.grant.click()
    for i in (1,2):
        click(side.read)
        until(lambda:not side.ai.job,25)
        print(side.note.text())
        assert len(count)==i
        assert bool(w.records[4].items)==(i==2)
    click(side.read)
    assert not side.ai.job and len(count)==2 and w.records[4].items[0].quantity==2
    save("ai",dict(authorized=True,without_grant=0,timeout_retained=True,verified=1,
         calls=len(count),crop=count[0],network=0,model="替身"))


def test_ai_during_print(desk,monkeypatch):
    from src.page_evidence import inspect
    w=desk
    click(w.btn_goods)
    s=w.side
    api=w.recognition
    page=inspect(w.records[4])
    entered,release=threading.Event(),threading.Event()
    def hold(png,**kw):
        entered.set()
        assert release.wait(20)
        return {"line":page.visible,"name":"茶杯","spec":"白","qty":2}
    api.set_key("isolated-stub")
    monkeypatch.setattr(api,"verify",hold)
    s.grant.click()
    click(s.read)
    until(entered.is_set,20)
    try:
        click(s.collapse)
        select(w,4)
        click(w.btn_direct)
        settle(w)
        assert len(w.sent)==1
        run=w.book.run
        assert manifest.load(w.history_db,run)["units"]==0
    finally:
        release.set()
    until(lambda:not s.ai.job)
    assert not w.history_db.get_batch_records(run)[0].items and manifest.load(w.history_db,run)["units"]==0
    save("late-ai",dict(blocked=True,units=0,sent=1,mode="模拟响应晚于交接"))


@pytest.mark.parametrize("undo",[False,True])
def test_first_receipt_preserves_new_click_only(desk,monkeypatch,undo):
    w=desk
    entered,release=threading.Event(),threading.Event()
    callbacks=[]
    def receipt(*args,**kw):
        entered.set()
        assert release.wait(20)
        return dict(ok=True,state="verified")
    w.async_jobs.print_finished.connect(lambda job,res:callbacks.append((job,res)))
    monkeypatch.setattr(batch_printer,"verify_spool_jobs_completion",receipt)
    a,b,c,d=(w.records[i].page_id for i in (4,0,1,2))
    def checked():return {r.page_id for r in w.records if r.selected}
    for i in (4,0,1):select(w,i)
    click(w._status_pills["goods"])
    assert checked()=={a,b,c} and w.btn_direct.text()=="直接打印（1 张）"
    try:
        click(w.btn_direct)
        until(entered.is_set,15)
        click(w._status_pills["all"])
        select(w,2)
        assert checked()=={a,b,c,d} and not w.btn_direct.isEnabled()
        if undo:select(w,2)
        assert len(w.sent)==1 and not callbacks
    finally:
        release.set()
    settle(w)
    assert len(callbacks)==1 and w.book.isVisible() and len(w.book.rows)==1
    click(w.book.back)
    expected=set() if undo else {d}
    assert checked()==expected
    assert {b,c,d}<={r.page_id for r in w.records}
    w.async_jobs.print_finished.emit(*callbacks[0])
    assert checked()==expected and len(w.sent)==1
    assert w.btn_direct.isEnabled()==bool(expected)
    assert w.btn_direct.text()==("直接打印" if undo else "直接打印（1 张）")


@pytest.mark.parametrize("route",["direct","preflight","cancel","preview-cancel","confirmed","not_printed"])
def test_missing_code_and_hidden(desk,monkeypatch,route):
    from src import book
    from src.ui.dialogs import BatchPrintConfirmDialog
    w=desk
    r=w.records[4]
    r.tracking_no=r.address=""
    r.needs_review=True
    r.review_reasons=["缺运单号"]
    w.history_db.upsert_page(r,sort_order=5)
    w.table_model.update_record_in_place(r)
    select(w,0)
    select(w,4)
    click(w._status_pills["goods"])
    assert w.btn_direct.text()=="直接打印（1 张）"
    initial={w.records[index].page_id for index in (0,4)}
    def checked():return {row.page_id for row in w.records if row.selected}
    assert checked()==initial and w.proxy_model.selection()[1]==1
    if route in ("confirmed","not_printed"):
        monkeypatch.setattr(batch_printer,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=False,state="timeout"))
    if route in ("preflight","preview-cancel"):
        def choose(d):
            assert [x.page_id for x in d._locked_records]==[r.page_id]
            assert d.chk_skip_review.isChecked() and not d.get_confirmed_records()
            if route=="preview-cancel":return d.DialogCode.Rejected
            d.chk_skip_review.click()
            d.chk_authorize_risk.click()
            assert [x.page_id for x in d.get_confirmed_records()]==[r.page_id]
            return d.DialogCode.Accepted
        monkeypatch.setattr(BatchPrintConfirmDialog,"exec",choose)
        w._preflight_physical_printer=lambda p:p=="QR-368BT"
        click(w.btn_print)
    else:
        click(w.btn_direct)
        settle(w)
        assert checked()==initial and not w.sent and "无号" in w.side.proceed.text()
        click(w.side.collapse if route=="cancel" else w.side.proceed)
    settle(w)
    if route in ("cancel","preview-cancel"):
        assert not w.sent and not w.history_db.list_print_batches() and checked()==initial
        assert w.btn_direct.text()=="直接打印（1 张）" and w.btn_direct.isEnabled()
        return
    assert len(w.sent)==1 and len(w.records)==9 and not w.book.isVisible()
    assert not w.history_db.count_completed_tasks()
    assert w.btn_direct.text()=="直接打印" and not w.btn_direct.isEnabled() and not w.btn_print.isEnabled()
    bid=r.last_batch_id
    assert [a["page_id"] for a in w.history_db.get_print_batch(bid)["attempts"]]==[r.page_id]
    other=w.records[1].page_id
    if route in ("confirmed","not_printed"):
        assert r.batch_state=="unknown" and checked()==initial-{r.page_id}
        w.table_model.set_record_selected(other,True)
        w.history_db.reconcile_batch(bid,route)
        w._on_unknown_batch_reconciled(bid,route)
        assert len(w.sent)==1 and not w.history_db.unresolved()
        if route=="not_printed":
            assert checked()==(initial-{r.page_id})|{other}
            assert r.batch_state=="pending"
            return
        assert r.batch_state=="confirmed" and checked()=={other}
    else:
        assert r.batch_state=="submitted" and not checked()
        w.table_model.set_record_selected(other,True)
    assert manifest.load(w.history_db,bid)["units"]==0
    assert book.counts(book.snapshot(w.history_db))["printed"]==0
    assert w.history_db.get_page(r.page_id)["is_active"]
    w._on_async_print_finished("duplicate",dict(batch_id=bid,ok=True,verification={"ok":True}))
    assert not w.finish_book(bid)
    if route=="confirmed":w._on_unknown_batch_reconciled(bid,route)
    assert checked()=={other} and len(w.sent)==1 and not w.history_db.count_completed_tasks()
    save("missing-"+route,dict(no_number=True,hidden_before=1,held=True,actual=1))


def test_confirm_change(desk):
    w=desk
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_remove)
    click(w._status_pills["all"])
    select(w,0)
    click(w.btn_direct)
    settle(w)
    wait(680)
    click(w.book.back)
    w._on_restore_completed_tasks_requested([w.history_db.list_completed_tasks()[0]["id"]])
    select(w,0)
    select(w,1)
    click(w.btn_direct)
    settle(w)
    assert w.side.proceed.isVisible()
    select(w,2)
    assert not w.side.proceed.isEnabled() and w.btn_direct.isEnabled()
    settle(w)
    assert len(w.sent)==1 and "已变" in w.lbl_status_left.text()


def test_history_correction(desk):
    import openpyxl
    w=desk
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_remove)
    click(w._status_pills["all"])
    select(w,4)
    click(w.btn_direct)
    settle(w)
    run=w.book.run
    click(w.book.back)
    db=w.history_db
    doc=manifest.load(db,run)
    before=deepcopy(doc)
    click(w.btn_goods)
    s=w.side
    s.waves.setCurrentIndex(s.waves.findData("run:"+run))
    click(s.list.viewport(),s.list.visualItemRect(s.list.item(0,1)).center())
    until(lambda:not s.busy,30)
    assert s.fix.text()=="印后更正"
    click(s.fix)
    for box,value in zip(s.inputs,("茶杯","白","2")):
        box.setText(value)
    click(s.save)
    assert "已保存" in s.message.text(),s.message.text()
    click(s.back)
    click(s.export)
    book=openpyxl.load_workbook(s.last_export)
    assert book["印后更正"]["D2"].value==2
    assert manifest.load(db,run)==before and before["units"]==0
    with pytest.raises(ValueError):
        desk_queue.annotate(db,doc,db.get_batch_records(run)[0],("茶杯","白","3"),None)
    save("note",dict(units=before["units"],appendix=2,originalUnchanged=True))


def test_stop_ai(desk,monkeypatch):
    w=desk
    click(w.btn_goods)
    s=w.side
    started=threading.Event()
    def wait_stop(png,cancel,generation):
        started.set()
        assert cancel.wait(20)
        raise TimeoutError()
    api=w.recognition
    api.set_key("isolated-stub")
    monkeypatch.setattr(api,"verify",wait_stop)
    s.grant.click()
    click(s.read)
    until(started.is_set,25)
    click(s.read)
    until(lambda:not s.ai.job)
    assert "中止" in s.note.text() and not w.records[4].items


def test_keyboard_and_reorder(desk):
    w=desk
    v=w.table_view
    s=w.side
    v.setFocus()
    v.select_page_id(w.records[0].page_id)
    QTest.keyClick(v,Qt.Key_Space)
    assert w.records[0].selected and s.isHidden()
    QTest.keyClick(v,Qt.Key_Return)
    original=s.pid
    QTest.keyClick(v,Qt.Key_Down,Qt.AltModifier)
    until(lambda:not s.busy,35)
    assert s.pid==original==w.records[1].page_id and w.records[1].selected
    assert s.view.scene().items()
    click(s.collapse)
    assert v.hasFocus() and s.isHidden()
    QTest.keyClick(v,Qt.Key_A,Qt.ControlModifier)
    assert all(r.selected for r in w.records) and s.isHidden()
    save("keyboard",dict(space=True,enter=True,alt_down=True,ctrl_a=True,focus=True))


def test_blank_originals(desk):
    from src.desk_sample import label
    w=desk
    db=w.history_db
    items=[]
    for i in (2,3):
        b=label(i,"","午班","青禾店","待补","",1,"合成市")
        path=w.dirs["inbox"]/f"blank-{i}.xps"
        path.write_bytes(b)
        rec=deepcopy(w.records[4])
        rec.source_path=str(path)
        rec.source_file=path.name
        rec.file_sha256=rec.source_hash=sha256(b).hexdigest()
        rec.page_id=make_page_id(rec.file_sha256,0)
        rec.seq=rec.orig_order=i+8
        rec.shop_name="青禾店"
        rec.label_wave="午班"
        rec.tracking_no=rec.parcel_ref=""
        rec.needs_review=True
        rec.review_reasons=["无号"]
        assert not check_record_duplicate_detail("",existing_table_records=w.records+items,history_db=db)[0]
        items.append(rec)
    db.record_received_batch(items)
    w._on_async_import_finished("fake",dict(records=items,live=True))
    click(w._status_pills["review"])
    w.edt_search.setText("blank")
    wait(100)
    assert len(w.proxy_model.visible_records())==2
    v=w.table_view
    hashes=[]
    for i in (0,1):
        click(v.viewport(),v.visualRect(w.proxy_model.index(i,COL_TRACKING)).center())
        until(lambda:not w.side.busy,30)
        assert w.side.pid==items[i].page_id
        im=w.side.view.scene().items()[0].pixmap().toImage()
        hashes.append(sha256(im.constBits()).hexdigest())
        assert w.grab().save(str(out/f"blank-{i}.png"))
    assert hashes[0]!=hashes[1]
    click(w.side.collapse)
    header(w)
    click(w.btn_remove)
    assert len(w.records)==9
    click(w.btn_undo)
    header(w)
    assert w.btn_direct.text()=="直接打印（2 张）"
    click(w.btn_direct)
    settle(w)
    assert not w.sent and "无号" in w.side.proceed.text()
    click(w.side.proceed)
    settle(w)
    assert len(w.sent)==1,w.lbl_status_left.text()
    with db.batch_transaction() as c:
        assert [r[0] for r in c.execute("SELECT page_id FROM print_attempts ORDER BY seq_in_batch")]==[r.page_id for r in items]
    run=manifest.recent(db)[0][0]
    info=manifest.load(db,run)
    assert info["units"]==0 and len(info["excluded"])==2
    (out/"blank.xps").write_bytes(w.sent[0])
    save("blank",dict(printed=2,dialogs=w.errors,distinct=hashes,goods=info["units"],pending=2))
