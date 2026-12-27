"""Guard-only regression and contract tests for the 0.16 workbench."""
from copy import deepcopy
from datetime import datetime, timedelta
import ctypes,json,os,threading
from pathlib import Path
from time import perf_counter
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt,QPoint,QPointF,QMimeData,QUrl
from PySide6.QtGui import QDropEvent,QDragEnterEvent
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import QApplication
from src import isolated_guard, runtime, arrange, arrange_demo, book, intent, manifest, desk_queue, batch_printer
from src import thermal_print as thermal
from src.thermal_document import Paper,Drawing,Stroke,TextMark,read_draft,save_draft,render_raster,save_pdf
from src.dispatch import ShippingDesk,digest,dump
from src.history_db import HistoryDB
from src.recognition_cloud import Gateway,Policy
from src.ui.accept091 import until,wait
from src.ui.dialogs import BatchPrintConfirmDialog
from tests.test_queue015 import desk,ui,click,select,settle,header
from tests.test_thermal_board import app,art,printer
from tests.test_shipped081 import row,put

assert isolated_guard.active() and not runtime.formal()
out=Path(os.environ["ARC_EVIDENCE"])/"book"
out.mkdir(exist_ok=True)
assert out.is_relative_to(Path(os.environ["V08ROOT"]))


def save(name,v):
    (out/f"{name}.json").write_text(json.dumps(v,ensure_ascii=False,indent=2,default=str),"utf8")


def remove_dup(w):
    click(w._status_pills["duplicate"])
    header(w)
    click(w.btn_remove)
    click(w._status_pills["all"])


def test_mixed_direct_copies_reversal_reopen(desk):
    w=desk
    remove_dup(w)
    db=w.history_db
    from src.print_settings import PrinterPrintSettings
    w.print_settings_store.set("QR-368BT",PrinterPrintSettings(copies=2,paper_preset="76x130"))
    before=list(w.records)
    select(w,4)
    click(w.btn_direct)
    settle(w)
    assert w.book.isVisible() and len(w.records)==4
    p=w.book
    assert p.totals["printed"]==1 and p.totals["excluded"]==1 and p.rows[0]["copies"]==2,p.rows
    p.table.selectRow(0)
    click(p.txt)
    assert p.last_export.read_text().strip()==before[4].tracking_no
    click(p.back)
    w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
    select(w,4)
    select(w,1)
    wait(700)
    click(w.btn_direct)
    settle(w)
    click(w.side.proceed)
    settle(w)
    assert p.isVisible()
    click(p.quick[3])
    assert p.totals["printed"]==2 and p.totals["repeat"]==1 and p.totals["goods"]==1,p.rows
    assert [r["pid"] for r in p.rows]==[before[1].page_id,before[4].page_id]
    assert db.count_completed_tasks()==2
    initial=deepcopy(p.rows)
    click(p.all)
    click(p.send)
    assert p.totals["sent"]==2 and p.totals["units"]==1
    from src.shipped import read_today
    summary=read_today(db)
    assert summary.packages==2 and summary.units==1 and summary.orders==0
    with pytest.raises(ValueError):book.mark(w.shipping,initial)
    old=deepcopy(p.rows)
    click(p.excel)
    assert w.book.rows==old
    report=load_workbook(p.last_export,read_only=True)
    try:
        assert list(report["汇总"].values)[1][1:]==(2,0,2,1,1,1,1)
    finally:
        report.close()
    p.axis.setCurrentIndex(1)
    click(p.quick[0])
    click(p.excel)
    report=load_workbook(p.last_export,read_only=True)
    try:
        assert report["汇总"]["B1"].value=="其中已打印包"
        assert list(report["汇总"].values)[1][1:]==(2,0,2,1,1,1,1)
    finally:
        report.close()
    p.axis.setCurrentIndex(0)
    click(p.quick[3])
    click(p.all)
    click(p.reverse)
    assert p.totals["sent"]==0
    with HistoryDB(db.db_path) as other:
        assert book.select(book.snapshot(other))==p.rows
    save("mixed",p.rows)


def test_original_preflight_sorted_output(desk,monkeypatch):
    w=desk
    remove_dup(w)
    for i in (0,1,2):select(w,i)
    click(w.btn_proof)
    b=w.side.assistant
    b.line.setText("浴巾排第一")
    b.go.click()
    if b.pending:b.apply.click()
    assert w.records[0].items[0].name=="浴巾",b.messages.toPlainText()
    order=[r.page_id for r in w.records if r.selected]
    sources=list(w.records)
    preview=[]
    def ack(d):
        for c in (d.chk_skip_shipping,d.chk_skip_duplicates,d.chk_skip_unknown,d.chk_skip_review):
            if c.isChecked():c.click()
        if d.chk_authorize_risk.isEnabled() and not d.chk_authorize_risk.isChecked():d.chk_authorize_risk.click()
        preview.extend(r.page_id for r in d.get_confirmed_records())
        return d.DialogCode.Accepted
    monkeypatch.setattr(BatchPrintConfirmDialog,"exec",ack)
    w._auto_show_print_verify_dialog=False
    click(w.btn_print)
    until(lambda:len(w.sent)==1 and book.counts(book.snapshot(w.history_db))["printed"]==3,20)
    wait(120)
    import zipfile,io
    def images(blob):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            return [sha256(z.read(p)).hexdigest() for p in z.namelist() if p.endswith(".png")]
    original=[images(Path(r.source_path).read_bytes())[0] for r in sources if r.page_id in order]
    assert w.book.isVisible() and not set(order).intersection(r.page_id for r in w.records)
    receipt=book.select(book.snapshot(w.history_db))
    assert preview==order==[r["pid"] for r in receipt]
    output=images(w.sent[0])
    assert original==output,(original,output)
    save("preflight",dict(order=order,preview=preview,receipt=receipt,original=original,output=output))


def test_unknown_and_late(desk,monkeypatch):
    w=desk
    db=w.history_db
    monkeypatch.setattr(batch_printer,"verify_spool_jobs_completion",lambda *a,**kw:dict(ok=False,state="job_cancelled"))
    select(w,4)
    click(w.btn_direct)
    settle(w)
    rows=book.snapshot(db)
    assert len(rows)==1 and rows[0]["issue"]=="待核实" and not book.counts(rows)["printed"]
    bid=rows[0]["run"]
    db.update_batch_verification(bid,verify_status="verified",verify_detail="late",spool_job_ids=[])
    assert not book.counts(book.snapshot(db))["printed"]
    result=db.reconcile_batch(bid,"confirmed")
    assert len(result["reconciled_page_ids"])==1
    assert not db.reconcile_batch(bid,"confirmed")["reconciled_page_ids"]
    assert book.counts(book.snapshot(db))["printed"]==1
    save("late",[rows,book.snapshot(db)])


def test_locked_legacy_and_partial(desk):
    db=desk.history_db
    at=(datetime.now()-timedelta(days=1)).isoformat(timespec="seconds")
    put(db,11,[[row(qty=2)],[row(qty=3),row("02","手套",qty=1)]],[("已发",at),("补打",at),("已发",at)])
    choice=book.select(book.snapshot(db),at[:10],at[:10],"sent")
    assert len(choice)==2 and book.counts(choice)["units"]==6 and all(r["carrier"]=="圆通" for r in choice)
    from src import book_local
    assert all(not book_local.registered_entry(r) and not book_local.eligible(r) for r in choice)
    with pytest.raises(ValueError):
        book_local.correct(db,choice[0],"",0,("茶杯","白","5","0001","件"),registered=True)
    assert book.counts(book.snapshot(db))["units"]==6
    assert book.mark(desk.shipping,choice[:1],True)==0
    assert book.mark(desk.shipping,choice,True)==2
    assert not book.select(book.snapshot(db),axis="sent")
    save("old",choice)


def test_packing_and_export_headers(desk,tmp_path):
    now=datetime.now().isoformat(timespec="seconds")
    db=desk.history_db
    put(db,24,[[dict(row(),packing="0")],[row()]],[("已发",now)])
    rows=book.select(book.snapshot(db),axis="sent")
    assert len(rows)==2 and all(r["issue"]=="装包待核" for r in rows)
    assert not book.counts(rows)["sent"]
    from openpyxl import load_workbook
    for axis,title in (("at","首打包"),("sent","其中已打印包")):
        f=tmp_path/(axis+".xlsx")
        book.export(rows,f,"test",axis)
        wb=load_workbook(f,read_only=True)
        assert wb["汇总"]["B1"].value==title
        wb.close()


def test_concurrent_delivery(desk):
    w=desk
    select(w,4)
    click(w.btn_direct)
    settle(w)
    db=w.history_db
    rows=book.snapshot(db)
    result=[]
    barrier=threading.Barrier(2)
    def worker():
        with HistoryDB(db.db_path) as other:
            service=ShippingDesk(other)
            barrier.wait(timeout=5)
            try:result.append(book.mark(service,rows))
            except ValueError:result.append("stale")
    jobs=[threading.Thread(target=worker) for _ in range(2)]
    for t in jobs:t.start()
    for t in jobs:t.join(10)
    assert len(result)==2 and set(result)=={1,"stale"}
    assert book.counts(book.snapshot(db))["sent"]==1
    save("race",result)


def test_day_range_and_bulk_export(tmp_path):
    with HistoryDB(tmp_path/"demo.sqlite") as db:
        ShippingDesk(db)
        desk_queue.install(db)
        book.seed(db)
        book.seed(db)
        initial=book.snapshot(db)
        assert len(initial)==5 and book.counts(initial)["repeat"]==1
        assert manifest.load(db,initial[0]["run"])["units"]==2
        with db.batch_transaction() as c:
            for i,at in enumerate(("2026-11-30T23:59:59","2026-12-01T00:00:00","2026-12-01T23:59:59","2026-12-02T00:00:00","2026-12-01T23:59:59")):
                n=1000 if i==2 else 1
                pages=[dict(pid=f"p{i}-{j}",carrier="快递",tracking=f"000{i}{j:06}",piece=1,total=1,shop="=1+2",platform="A",
                      seq=j+1,goods=[dict(name="=cmd",spec="@test",qty=2)]) for j in range(n)]
                data=dict(pages=pages,copies=3)
                c.execute("INSERT INTO print_manifest VALUES(?,1,?,?,?)",(str(i),at,dump(data),digest([str(i),True,at,data])))
        start=perf_counter()
        rows=book.select(book.snapshot(db),"2026-12-01","2026-12-01")
        elapsed=perf_counter()-start
        assert len(rows)==1002 and [r["run"] for r in rows[:2]]==["4","2"] and rows[-1]["run"]=="1"
        assert [r["seq"] for r in rows[1:-1]]==list(range(1,1001))
        before=book.counts(rows)
        start=perf_counter()
        book.export(rows,out/"thousand.xlsx","day")
        book.export(rows,out/"thousand.txt","day")
        export=perf_counter()-start
        codes=[r["tracking"] for r in rows]
        wb=load_workbook(out/"thousand.xlsx",read_only=True)
        assert list(wb["汇总"].values)[1][1:6]==(1002,1002,0,0,2004)
        assert codes==[r[3] for r in list(wb.worksheets[0].values)[1:]]==(out/"thousand.txt").read_text().splitlines()
        assert not any(c.data_type=="f" for ws in wb for line in ws for c in line)
        wb.close()
        assert book.counts(rows)==before
        save("1002",dict(seconds=elapsed,export=export,totals=before,mask=5))


def test_identity_and_partial(desk):
    w=desk
    remove_dup(w)
    for i in (0,1,2):select(w,i)
    click(w.btn_direct)
    settle(w)
    db=w.history_db
    rows=book.snapshot(db)
    assert len(rows)==3 and rows[0]["tracking"][-4:]==rows[1]["tracking"][-4:]
    a=rows[0]
    assert len({book.identity(dict(a,shop=s,piece=p)) for s in ("A","B") for p in (1,2)})==4
    assert book.identity(dict(a,tracking="",pid="A"))!=book.identity(dict(a,tracking="",pid="B"))
    assert book.identity(dict(a,pid="another",file="changed"))==book.identity(a)
    with db.batch_transaction() as c:
        c.execute("UPDATE print_batches SET status='partial_failed',verify_status='render_failed'")
        c.execute("UPDATE print_attempts SET status='failed' WHERE seq_in_batch=2")
        c.execute("UPDATE print_attempts SET status='unknown' WHERE seq_in_batch=3")
        c.execute("UPDATE pages SET parsed_snapshot_json='{}'")
    partial=book.snapshot(db)
    assert [r["state"] for r in partial]==["待发","失败","待核实"]
    assert partial[0]["tracking"]==a["tracking"] and partial[0]["qty"]==2
    save("partial",partial)


@pytest.mark.parametrize("dpi",[203,300])
def test_paper_job(app,printer,tmp_path,dpi):
    backend,stack=printer
    backend.stock=Paper()
    w=ui(tmp_path/"paper")
    w.switch_page(5)
    p=w.page_thermal
    try:
        old=Drawing(Paper(150,80),(Stroke(((1,1),(149,79)),1.8),TextMark(30,25,"等比",20)))
        f=tmp_path/"legacy.json"
        save_draft(f,old)
        data=f.read_bytes()
        p.open_from(f)
        assert p.path is None and p.drawing.paper==Paper(76,130)
        with pytest.raises(ValueError):p.save_to(f)
        assert f.read_bytes()==data
        p.save_to(tmp_path/"new.json")
        a=read_draft(tmp_path/"new.json")
        (x,y),(xx,yy)=a.marks[0].points
        assert (xx-x)/(yy-y)==pytest.approx(148/78)
        assert a.marks[1].points/20==pytest.approx(a.marks[0].width/1.8)
        raster=render_raster(a,dpi,dpi)
        width,height=raster.image.size
        assert (width,height)==((607,1039) if dpi==203 else (898,1535))
        assert raster.image.mode=="1" and not raster.objects_beyond_paper
        stack.page=thermal.DevicePage("标签机替身",dpi,dpi,width,height,(0,0,width,height))
        p.printer=backend
        dlg=p.open_preview()
        until(lambda:dlg.raster is not None and dlg.target.count()==2)
        dlg.target.setCurrentIndex(1)
        until(lambda:dlg.raster is not None and dlg.device is not None)
        assert dlg.raster.image.tobytes()==raster.image.tobytes() and dlg.action.isEnabled()
        dlg.action.click()
        until(lambda:dlg.outcome is not None)
        assert dlg.outcome.state=="submitted" and stack.spy.pages==1
        assert all(item[1]==Paper(76,130) for item in stack.connects)
        info=stack.spy.transfers[0]
        assert info[2:4]==(width,height) and info[-1].header.biBitCount==1
        buf=ctypes.create_string_buffer(ctypes.sizeof(thermal.DEVMODEW_PARTIAL))
        thermal._set_job_mode(buf,stack.connects[-1][1],thermal.DMPAPER_USER)
        mode=thermal.DEVMODEW_PARTIAL.from_buffer(buf)
        ticket=(mode.dmPaperWidth,mode.dmPaperLength,mode.dmOrientation)
        assert ticket==(760,1300,thermal.DMORIENT_PORTRAIT)
        pdf=out/f"{dpi}.pdf"
        save_pdf(pdf,a.paper,raster)
        doc=QPdfDocument()
        assert doc.load(str(pdf))==QPdfDocument.Error.None_
        size=doc.pagePointSize(0)
        mm=[k*25.4/72 for k in (size.width(),size.height())]
        assert mm==pytest.approx([76,130],abs=.001)
        doc.close()
        save(str(dpi),dict(mm=mm,ticket=ticket,pixels=raster.image.size,one_bit=True,
                    output_sha256=sha256(info[-2]).hexdigest(),unchanged=data==f.read_bytes()))
        dlg.close()
        wait(60)
    finally:
        w.force_quit()
