"""Offline synthetic fault witnesses. Use the guarded runner only. No real device or receiver."""
from pathlib import Path
import os,sys,io,json,hashlib,re,threading,zipfile,traceback
from copy import deepcopy
import pytest
from PySide6.QtWidgets import QMessageBox,QApplication,QDialog
from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from src.ui.dialogs import PrintVerificationDialog,ReprintConfirmDialog
from tests.conftest import formal_session
from tests.test_live091 import win,create,idle,output,BatchPrintConfirmDialog,pick_current
from src.incoming import Arrival
from src.ui.accept091 import wait,until
from src import runtime,isolated_guard,manifest,printer_manager
from src.mdparse import parse_file
from src.print_settings import PrinterPrintSettings
from src.dispatch import DEFAULT

ART=Path(os.environ['ARC_EVIDENCE'])
RUN=os.environ["ARC_RUN"]
TAG=os.environ["ARC_TAG"]
assert ART.is_relative_to(Path(os.environ["V08ROOT"])) and isolated_guard.active()
assert printer_manager.LocalTcpPrintReceiver.start.__name__=="forbidden" and not runtime.formal()
assert Path(os.environ["TEMP"]).is_relative_to(Path(os.environ["V08ROOT"]))
PR="隔离输出"
ok=dict(ok=True,job_id=48)
def save(name,data):
    assert isolated_guard.active()
    path=ART/RUN
    path.mkdir(exist_ok=True)
    (path/(name+".json")).write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),"utf8")

def file(n):
    return Path(f"assets/drill/{n}.xps").read_bytes()

def tn(r):return r.tracking_no.removeprefix("YT").lstrip("0")
def insert(w,ns):
    for i,n in enumerate(ns):
        raw=n=="raw"
        data=(('SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"YT0000000004151"\r\n'
             'TEXT 30,410,"TSS24.BF2",0,1,1,"商品名称：帆布袋(米白) ×2"\r\nPRINT 1,1\r\n').encode("gb18030") if raw else file(n))
        p=w.intake.folder/(f"synthetic-{i}-{n}."+("raw" if raw else "xps"))
        assert p.is_relative_to(Path(os.environ["V08ROOT"]))
        p.write_bytes(data)
        w.intake.push(Arrival(p,"合成故障回放","演练收单"))
    until(lambda:len(w.records)>0 and not w.intake.busy,12)
    until(lambda:not w.home.feedback.rounds.pending and not w.async_jobs.recognition_depth()
          and not w.home.dirty and not w.home.projection and not w.home.timer.isActive()
          and not w.intake.link and not w.intake.relink_timer.isActive()
          and not w.intake.advanced.isActive(),15)
    wait(50)
    assert not w.intake.error and all(Path(r.source_path).is_relative_to(Path(os.environ["V08ROOT"])) for r in w.records)

def state(w):
    db=w.history_db
    with db.batch_transaction() as con:
        def rows(sql):return [dict(r) for r in con.execute(sql)]
        tables={r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        facts=dict(pages=rows("SELECT page_id,batch_state,last_attempt_id,last_batch_id,selected,field_version,is_active FROM pages ORDER BY sort_order"),
          batches=rows("SELECT batch_id,status,verify_status,is_reprint,reprint_of_batch_id,total_pages FROM print_batches ORDER BY rowid"),
          attempts=rows("SELECT attempt_id,batch_id,page_id,status,spool_job_id,reprint_flag FROM print_attempts ORDER BY rowid"),
          events=rows("select batch,kind,count(*) as n from dispatch_event group by batch,kind"),
          dispatch=rows("select id,status from dispatch_batch"),
          ledger=rows("select count(*) as n from completed_tasks")[0]["n"],
          history=[dict(tn=r["tracking_no"],count=r["print_count"]) for r in db.list_recent()],
          credit=rows("select run,seq,pid,credited from run_source order by rowid") if "run_source" in tables else [])
        runs=rows("select run from print_manifest order by rowid") if "print_manifest" in tables else []
    facts["picking"]=[]
    for r in runs:
        try:
            doc=manifest.load(db,r["run"])
            facts["picking"].append({k:doc[k] for k in ("run","title","sheets","units","states")})
        except Exception as e:facts["picking"].append({"error":str(e)[:120]})
    facts.update(home=[x.pid for x in w.home.selected()],issues=[(x.pid,x.issue) for x in w.home.lines if x.issue],
        view="home" if w.on_home() else "legacy",visible=[r.page_id for r in w.proxy_model.visible_selected_records()[0]],
        recs=[(tn(r),r.page_id,r.batch_state,r.print_status,r.selected) for r in w.records],
        msg=w.lbl_status_left.text()[:180],hint=w.home.hint.text()[:140],
        unresolved=[b['batch_id'] for b in getattr(w,"pending_unknown_batches",[])])
    return facts

def attach(w,data):
    w._auto_show_print_verify_dialog=True
    w.async_jobs.print_finished.connect(lambda jid,res:data["jobs"].append([jid,res.get('batch_id'),res.get('ok'),res.get('partial_ok'),(res.get('verification') or {}).get('state')]))
    w.async_jobs.job_failed.connect(lambda jid,kind,err:data["errors"].append([jid,kind,err[:140]]))

def setup(w,mp,case,ns=(5,)):
    data={"case":case,"tag":TAG,"calls":[],"dialogs":[],"events":[],"jobs":[],"errors":[],"ui":[]}
    opt=dict(db=w.history_db,change=None,answer=None,action=None,verify=dict(ok=True,state="verified"))
    # Freeze only the ZIP container writer's local clock, never the OS or product time.
    from types import SimpleNamespace
    import sqlite3,time
    mp.setattr(zipfile,"time",SimpleNamespace(time=lambda:1700000000,localtime=lambda *args:time.gmtime(1700000000)))
    opt["local"]=threading.local()
    def device(kind,payload,printer,**kwargs):
        assert printer==PR and isolated_guard.active()
        numbers=[]
        if kind=="RAW":
            numbers=[n.decode() for n in re.findall(rb'YT\d{13}',payload)]
        else:
            with zipfile.ZipFile(io.BytesIO(payload)) as z:
                for name in z.namelist():
                    if name.endswith(".fpage"):
                        numbers.extend(re.findall(r'YT\d{13}',z.read(name).decode("utf8")))
        db=getattr(opt["local"],"db",opt["db"])
        path=Path(db.db_path).resolve()
        assert path.is_relative_to(Path(os.environ["V08ROOT"]).resolve())
        check=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)
        try: durable=[list(row) for row in check.execute("select batch_id,page_id,attempt_id from print_attempts where status='submitting' order by rowid")]
        finally:check.close()
        data["calls"].append(dict(kind=kind,tracking=numbers,durable=durable,owner_tx=db._lock._is_owned() and db._conn.in_transaction,sha256=hashlib.sha256(payload).hexdigest(),copies=getattr(kwargs.get("settings"),"copies",None),in_transaction=opt['db']._conn.in_transaction))
        if opt["action"]:return opt["action"](kind)
        return dict(opt["answer"] or ok)
    for symbol,name in [("print_xps_bytes","XPS"),("print_xps_via_gdi","GDI"),("print_raw_bytes","RAW")]:
        mp.setattr(output,symbol,lambda *a,k=name,**kw:device(k,*a,**kw))
    mp.setattr(output,"verify_spool_jobs_completion",lambda *a,**kw:dict(opt["verify"]))
    def ack(d):
        item=dict(live=bool(d.live),order=[tn(r) for r in d._locked_records],shipping=len(d._shipping_ids),
                 unknown=len(d._unknown_recs),dups=len(d._dup_recs),review=len(d._review_recs),
                 pre=d.btn_confirm.isEnabled(),pos=[d.preview_table.item(i,2).text() for i in range(d.preview_table.rowCount())])
        data["dialogs"].append(item)
        for c in (d.chk_skip_shipping,d.chk_skip_duplicates,d.chk_skip_unknown,d.chk_skip_review):
            if c is d.chk_skip_review and opt.get("skip_review"):continue
            if c.isChecked() and c.isVisible():c.click()
        if not opt.get("deny") and d.chk_authorize_risk.isEnabled() and not d.chk_authorize_risk.isChecked():d.chk_authorize_risk.click()
        item.update(allowed=d.btn_confirm.isEnabled(),result=[tn(r) for r in d.get_confirmed_records()],reprint=d.has_reprint_override())
        if opt["change"]:opt["change"](d)
        return d.DialogCode.Accepted if item["allowed"] else d.DialogCode.Rejected
    def modal(d,fn):
        errors=[]
        def choose():
            try:fn(d)
            except Exception:errors.append(traceback.format_exc())
            finally:
                if d.isVisible():d.reject()
        QTimer.singleShot(25,d,choose)
        choice=QDialog.exec(d)
        assert not errors,errors
        return choice
    def preview(d):
        ack(d)
        card=data["dialogs"][-1]
        card["buttons"]=[d.btn_confirm.isEnabled(),d.btn_confirm.isVisible()]
        card["displayed"]=[d.preview_table.item(i,2).text() for i in range(d.preview_table.rowCount())]
        card["source"]=[d.preview_table.item(i,4).text() for i in range(d.preview_table.rowCount())]
        if card["allowed"] and d.btn_confirm.isVisible():
            QTest.mouseClick(d.btn_confirm,Qt.MouseButton.LeftButton)
    def verdict(d):
        button=d.btn_keep if hasattr(d,"btn_keep") else (d.btn_revert if opt.get("revert") else d.btn_close)
        data["events"].append(["verdict",button.text(),button.isVisible(),button.isEnabled()])
        QTest.mouseClick(button,Qt.MouseButton.LeftButton)
    w._auto_show_print_verify_dialog=True
    mp.setattr(BatchPrintConfirmDialog,"exec",lambda d:modal(d,preview))
    mp.setattr(PrintVerificationDialog,"exec",lambda d:modal(d,verdict))
    opt["modal"]=modal
    for k in ("information","warning","critical"):
        mp.setattr(QMessageBox,k,lambda *a,**kw:data["ui"].append(str(a[2])[:120]) or QMessageBox.StandardButton.Ok)
    attach(w,data)
    if ns:insert(w,ns)
    data["initial"]=state(w)
    return data,opt

def press(w,d,route):
    if route=="legacy":
        if w.on_home():w.switch_page(0)
        control=w.btn_print
    else:
        if not w.on_home():
            w.start_workbench()
            idle(w)
        control=w.home.cta
    QApplication.processEvents()
    d["ui"].append([route,control.text(),control.isVisible(),control.isEnabled()])
    if not control.isVisible() or not control.isEnabled():return False
    QTest.mouseClick(control,Qt.MouseButton.LeftButton)
    QApplication.processEvents()

def drain(w):
    assert w.async_jobs.wait_for_done(9000)
    wait(80)
    if w.on_home():idle(w)

def reopen(w,d):
    base=w.base_dir
    w.force_quit()
    x=create(base)
    try:
        wait(80)
        idle(x)
        d["reopened"]=state(x)
        dlg=x.open_unknown_recovery_dialog(auto_exec=False)
        d["unknown_dialog"]=bool(dlg)
        if dlg:dlg.close()
    finally:x.force_quit()

def done(w,d):
    drain(w)
    d["after"]=state(w)
    reopen(w,d)
    save(d["case"],d)
    print("WITNESS",d["case"],[c["tracking"] for c in d["calls"]],[(b["status"],b['verify_status']) for b in d["reopened"]["batches"]],d["unknown_dialog"],flush=True)

@pytest.mark.parametrize("route",["home","legacy"])
@pytest.mark.parametrize("mode",["replace","receipt","repeat"])
def test_arch_basic(win,monkeypatch,route,mode):
    w=win
    d,opt=setup(w,monkeypatch,mode+"-"+route)
    pick_current(w.home)
    if mode=="replace":
        def swap(dlg):
            r=dlg._locked_records[0]
            p=Path(r.source_path)
            assert p.is_relative_to(w.intake.folder)
            p.write_bytes(file(7))
        opt["change"]=swap
    if mode=="receipt":
        def drop(*a,**k):
            d["events"].append("verification omitted")
        monkeypatch.setattr(w.history_db,"update_batch_verification",drop)
    press(w,d,route)
    if mode=="repeat":
        drain(w)
        d["middle"]=state(w)
        press(w,d,route)
    done(w,d)
    assert d["dialogs"] and d["dialogs"][0]["allowed"]
    if route=="legacy" and mode!="replace":assert any(a[0]=="verdict" for a in d["events"]), d["events"]
    if mode=="replace":assert len(d["calls"])==0, "changed source reached output"
    if mode=="receipt":assert d["unknown_dialog"], "receipt not recovered"
    if mode=="repeat":assert len(d["calls"])==1, "normal submission repeated"

def reprint_controls(w,d,opt,mp):
    from src.ui import main_window as mw
    from src.ui.dialogs import MisprintRecoveryDialog
    from types import SimpleNamespace
    mp.setattr(w,"_resolve_list_printers",lambda:[PR])
    normal=mw._compat_symbol
    def safe(name,default):
        if name=="inspect_physical_printer_status":return lambda p:SimpleNamespace(ok=True,detail="隔离预检")
        if name=="cancel_batch_spool_jobs":return lambda p,ids:d["events"].append(["cancel-stub",ids]) or {"cancelled":[]}
        return normal(name,default)
    mp.setattr(mw,"_compat_symbol",safe)
    def text(x):
        assert not x.btn_confirm.isEnabled()
        d["events"].append(["reprint",x.selected_printer(),x.btn_confirm.isEnabled(),x.btn_confirm.isVisible()])
        x.edt_confirm_text.setText("确认")
        assert x.btn_confirm.isEnabled() and x.selected_printer()==PR
        d["events"].append(["typed",x.btn_confirm.isEnabled()])
        QTest.mouseClick(x.btn_confirm,Qt.MouseButton.LeftButton)
    def choice(x):
        btn=x.btn_revert if opt.get("withdraw") else x.btn_reprint
        d["events"].append(["choice",btn.isVisible(),btn.isEnabled(),btn.text()])
        if btn.isVisible() and btn.isEnabled():QTest.mouseClick(btn,Qt.MouseButton.LeftButton)
    mp.setattr(ReprintConfirmDialog,"exec",lambda x:opt["modal"](x,text))
    mp.setattr(MisprintRecoveryDialog,"exec",lambda x:opt["modal"](x,choice))

def misprint(w,d):
    if w.on_home():w.switch_page(0)
    wait(35)
    from PySide6.QtWidgets import QApplication,QMenu
    if w.book.isVisible():w.book.back.click()
    def choose_recent():
        menu=QApplication.activePopupWidget()
        assert isinstance(menu,QMenu)
        action,=[x for x in menu.actions() if "最近批次错打" in x.text()]
        d["events"].append(["recent",action.isVisible(),action.isEnabled(),w._latest_batch_id])
        assert action.isVisible() and action.isEnabled()
        menu.close()
        action.trigger()
    QTimer.singleShot(65,choose_recent)
    QTest.mouseClick(w.btn_more,Qt.MouseButton.LeftButton)
    drain(w)

@pytest.mark.parametrize("mode",["same","swap","ledger","undo","pending"])
def test_arch_reprint(win,monkeypatch,mode):
    w=win
    d,opt=setup(w,monkeypatch,"reprint-"+mode)
    pick_current(w.home)
    reprint_controls(w,d,opt,monkeypatch)
    if mode=="pending":opt["verify"]=dict(ok=False,state="timeout",detail="no final result")
    press(w,d,"home")
    drain(w)
    d["middle"]=state(w)
    bid=d["middle"]["batches"][0]["batch_id"]
    assert len(d["calls"])==1
    if mode=="ledger":
        assert len(w.archive_batch_to_completed(bid,w.records[:],PR))==1
        tasks=w.history_db.list_completed_tasks()
        r=w.history_db.completed_task_to_waybill_record(tasks[0])
    else:r=w.records[0]
    p=Path(r.source_path)
    assert p.is_relative_to(Path(os.environ["V08ROOT"]))
    d["events"].append(["historical",tn(r),p.name,hashlib.sha256(p.read_bytes()).hexdigest()==r.file_sha256])
    if mode in ("swap","ledger"):p.write_bytes(file(7))
    opt["verify"]=dict(ok=True,state="verified")
    if mode=="ledger":
        w.switch_page(2)
        wait(35)
        w._on_reprint_completed_tasks_requested([tasks[0]["id"]])
        drain(w)
    else:misprint(w,d)
    if mode=="undo":
        d["after_reprint"]=state(w)
        opt["withdraw"]=True
        misprint(w,d)
    done(w,d)
    if mode in ("swap","ledger"):
        assert all(x["tracking"]==["YT0000000003078"] for x in d["calls"]),"reprint used a new original"
    else:
        assert len(d["calls"])==2 and d["after"]["batches"][1]["is_reprint"]
        assert d["after"]["batches"][1]["reprint_of_batch_id"]==bid
        assert len(d["after"]["picking"])==1
    if mode=="undo":assert not d["reopened"]["home"],"reverting reprint resurrected original"
    if mode=="pending":assert not d["unknown_dialog"] or not d["reopened"]["home"]

@pytest.mark.parametrize("case",["old-home","home-old","old-old","old-home-during"])
def test_arch_barrier(win,monkeypatch,case):
    from src import async_jobs
    w=win
    d,opt=setup(w,monkeypatch,case)
    pick_current(w.home)
    first,second=case.split("-")[:2]
    entered=threading.Event()
    release=threading.Event()
    real=async_jobs.execute_batch_print
    def gap(*args,**kwargs):
        if not entered.is_set():
            d["events"].append("pause before intent")
            entered.set()
            assert release.wait(18)
            d["events"].append("resume before intent")
        return real(*args,**kwargs)
    def pause(kind):
        entered.set()
        assert release.wait(18)
        return ok
    if case.endswith("during"):opt["action"]=pause
    else:monkeypatch.setattr(async_jobs,"execute_batch_print",gap)
    try:
        press(w,d,"legacy" if first=="old" else "home")
        until(entered.is_set,6)
        d["paused"]=state(w)
        press(w,d,"legacy" if second=="old" else "home")
        if len(d["dialogs"])>=2:until(lambda:len(d["jobs"])+len(d["errors"])>=1,8)
        d["middle"]=state(w)
    finally:release.set()
    done(w,d)
    assert len(d["calls"])==1,"one page was submitted twice via competing entry points"

@pytest.mark.parametrize("step",["before","intent","sent","partial","after-validate","after-read","omit","order","reorder","render"])
def test_arch_windows(win,monkeypatch,step):
    from src import xps_rewriter as xr
    w=win
    ns=(7,"raw",5) if step=="partial" else (7,) if step in ("omit","order","reorder") else (5,)
    d,opt=setup(w,monkeypatch,step,ns)
    pick_current(w.home)
    db=w.history_db
    class StopHere(Exception):pass
    def cut(*a,**kw):raise StopHere("synthetic interruption at "+step)
    if step=="before":monkeypatch.setattr(db,"begin_print_batch",cut)
    if step=="render":monkeypatch.setattr(output,"build_reordered_xps_bytes",cut)
    if step=="intent":
        from src import label_output
        monkeypatch.setattr(label_output,"output_spec",cut)
    if step=="sent":monkeypatch.setattr(db,"record_printed_batch",cut)
    if step=="partial":
        d["expected_first"]=sum(r.quantity for r in w.home.selected() if r.tracking[-4:] in ("3062","3067","3073","3075"))
        opt["action"]=lambda k:ok if k=="XPS" else dict(ok=False,error="synthetic RAW rejected")
    if step in ("after-validate","after-read"):
        read=xr.read_file_shared
        def swap(path):
            p=Path(path)
            assert p.is_relative_to(w.intake.folder)
            if step=="after-validate":p.write_bytes(file(7))
            body=read(path)
            if step=="after-read":p.write_bytes(file(7))
            d["events"].append(["bytes",hashlib.sha256(body).hexdigest()[:16]])
            return body
        monkeypatch.setattr(xr,"read_file_shared",swap)
    if step=="omit":
        w.home.queue.focus(1)
        opt["change"]=lambda x:w.home.toggle()
    if step=="order":
        def move(dlg):
            old=[r.pid for r in w.home.selected()]
            w.home.move(0,2)
            d["events"].append(["order remained",old==[r.pid for r in w.home.selected()]])
        opt["change"]=move
    if step=="reorder":
        def reorder(dlg):
            old=[r.pid for r in w.home.selected()]
            d["events"].append(["DB reorder",db.reorder_document_pages(old,list(reversed(old)))])
        opt["change"]=reorder
    press(w,d,"home")
    done(w,d)
    expected=dict(before=0,intent=0,sent=1,partial=2,omit=0,order=1,reorder=0,render=0)
    expected.update({"after-validate":0,"after-read":1})
    assert len(d["calls"])==expected[step]
    if step in ("intent","sent"):assert d["unknown_dialog"] and not d["reopened"]["home"]
    if step=="after-read":assert d["calls"][0]["tracking"]==["YT0000000003078"]
    if step=="partial":assert d["reopened"]["picking"][0]["units"]==d["expected_first"]

@pytest.mark.parametrize("route",["legacy","home"])
def test_arch_unknown_confirm(win,monkeypatch,route):
    w=win
    d,opt=setup(w,monkeypatch,"confirm-"+route)
    pick_current(w.home)
    opt["verify"]=dict(ok=False,state="timeout",detail="synthetic verifier timeout")
    press(w,d,route)
    drain(w)
    d["middle"]=state(w)
    dlg=w.open_unknown_recovery_dialog(auto_exec=False)
    assert dlg and len(dlg._batches)==1
    dlg.show()
    wait(40)
    QTest.mouseClick(dlg.btn_confirm_printed,Qt.MouseButton.LeftButton)
    dlg.close()
    done(w,d)
    assert d["reopened"]["history"][0]["count"]==1,"one acceptance then manual confirmation counted twice"

@pytest.mark.parametrize("case",["late-old","undo-next","late-verifier","late-success"])
def test_arch_timeline(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,case)
    pick_current(w.home)
    reprint_controls(w,d,opt,monkeypatch)
    if case in ("late-old","late-success"):
        opt["verify"]=dict(ok=False,state="timeout",detail="synthetic timeout")
    entered=threading.Event()
    release=threading.Event()
    if case=="late-verifier":
        def delay(*a,**kw):
            entered.set()
            assert release.wait(15)
            return dict(ok=False,state="timeout",detail="forced late timeout")
        monkeypatch.setattr(output,"verify_spool_jobs_completion",delay)
    try:
        press(w,d,"home")
        if case=="late-verifier":
            until(entered.is_set,6)
            d["middle"]=state(w)
            # At this point there may be no 'recent batch' in UI. Inject only the DB writer.
            bid=d["middle"]["batches"][0]["batch_id"]
            w.history_db.revert_print_batch(bid)
            d["after_reversal"]=state(w)
        else:
            drain(w)
            d["middle"]=state(w)
            bid=d["middle"]["batches"][0]["batch_id"]
            opt["verify"]=dict(ok=True,state="verified")
            misprint(w,d)
            d["after_reprint"]=state(w)
            if case=="undo-next":
                opt["withdraw"]=True
                misprint(w,d)
                w.start_workbench()
                idle(w)
                if w.home.result.back.isVisible():QTest.mouseClick(w.home.result.back,Qt.MouseButton.LeftButton)
                idle(w)
                d["before_retry"]=state(w)
                press(w,d,"home")
            elif case=="late-old":
                dlg=w.open_unknown_recovery_dialog(auto_exec=False)
                assert dlg and len(dlg._batches)==1
                dlg.show()
                wait(40)
                QTest.mouseClick(dlg.btn_not_printed,Qt.MouseButton.LeftButton)
                dlg.close()
            else:
                # Replay the DB call of a delayed attempt only, without any device.
                a=d["middle"]["attempts"][0]
                w.history_db.update_batch_attempts(bid,[dict(attempt_id=a["attempt_id"],page_id=a["page_id"],status="submitted",spool_job_id=471)])
    finally:release.set()
    done(w,d)
    if case=="late-verifier":assert d["reopened"]["batches"][0]["status"]=="reverted"
    else:
        assert len(d["calls"])==2
        assert d["reopened"]["pages"][0]["batch_state"]!="pending"
        assert d["reopened"]["pages"][0]["last_batch_id"]==d["after_reprint"]["batches"][1 if case!="undo-next" else 0]["batch_id"]

@pytest.mark.parametrize("case",["same-path","manual","copies","raw","old-missing","legacy-raw","legacy-during"])
def test_arch_positive(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,case,("raw",) if "raw" in case else (5,))
    pick_current(w.home)
    r=w.records[0]
    if case=="same-path":
        from src.incoming import freeze
        original=Path(r.source_path)
        insert(w,(5,))
        p=w.intake.folder/"synthetic-0-5.xps"
        p.write_bytes(file(7))
        other,h,_=freeze(p,w.intake.folder)
        d["events"].append(["duplicate receipt pages",len(w.records),"changed name isolated",original!=other and original.read_bytes()==file(5) and other.read_bytes()==file(7)])
    if case=="manual":
        from src.reprocess import apply_manual_override
        stale=deepcopy(r)
        stale._committed_field_version=d["initial"]["pages"][0]["field_version"]
        apply_manual_override(r,dict(items=[dict(name="核正品",specification="青",quantity=7,text="核正品 青 ×7")]),w.history_db)
        for fn in (w._on_async_reprocess_finished,w._on_async_ocr_backfill_page_ready):
            fn("stale",r.page_id,stale)
            d["events"].append([fn.__name__,w.table_model.get_record(r.page_id).items[0].quantity,w.history_db.get_page(r.page_id)["field_version"]])
    if case=="copies":
        w.print_settings_store.set(PR,PrinterPrintSettings(compat_gdi=True,copies=2,paper_preset="76x130"))
    if case=="old-missing":
        reprint_controls(w,d,opt,monkeypatch)
        press(w,d,"home")
        drain(w)
        d["middle"]=state(w)
        original=w.history_db.get_batch_records
        def missing(*args):
            items=original(*args)
            for rec in items:rec.file_sha256=rec.source_hash=""
            return items
        monkeypatch.setattr(w.history_db,"get_batch_records",missing)
        misprint(w,d)
    elif case=="legacy-during":
        from src import xps_rewriter as xr
        read=xr.read_file_shared
        def swap(path):
            p=Path(path)
            assert p.is_relative_to(w.intake.folder)
            p.write_bytes(file(7))
            return read(path)
        monkeypatch.setattr(xr,"read_file_shared",swap)
        press(w,d,"legacy")
    elif case!="manual":press(w,d,"legacy" if case.startswith("legacy") else "home")
    done(w,d)
    if case=="manual":
        assert all(row[1]==7 and row[2]!=stale._committed_field_version for row in d["events"])
    elif case=="legacy-during":assert not d["calls"]
    else:
        assert len(d["calls"])==1
        if case=="same-path":assert d["events"][0][1:]==[1,"changed name isolated",True]
        if case=="copies":assert d["calls"][0]["copies"]==2 and d["reopened"]["picking"][0]["units"]==2
        if "raw" in case:assert d["calls"][0]["tracking"]==["YT0000000004151"]

def marker(case):
    return Path(os.environ["V08ROOT"])/(TAG+"-"+case+".json")

@pytest.mark.parametrize("case",["intent","sent","receipt-home","receipt-legacy","partial","timeout"])
def test_arch_stage(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,"stage-"+case,(7,"raw",5) if case=="partial" else (5,))
    pick_current(w.home)
    def cut(*a,**kw):raise RuntimeError("cut-"+case)
    if case=="intent":
        from src import label_output
        monkeypatch.setattr(label_output,"output_spec",cut)
    if case=="sent":monkeypatch.setattr(w.history_db,"record_printed_batch",cut)
    if case.startswith("receipt"):monkeypatch.setattr(w.history_db,"update_batch_verification",lambda *a,**kw:None)
    if case=="partial":opt["action"]=lambda k:ok if k=="XPS" else dict(ok=False,error="synthetic RAW rejected")
    if case=="timeout":opt["verify"]=dict(ok=False,state="timeout",detail="forced")
    press(w,d,"legacy" if case.endswith("legacy") else "home")
    drain(w)
    d["after"]=state(w)
    d["pid"]=os.getpid()
    base=Path(w.base_dir).resolve()
    assert base.is_relative_to(Path(os.environ["V08ROOT"]).resolve()) and base.name=="trial"
    w.force_quit()
    marker(case).write_text(json.dumps([str(base),os.getpid()]))
    save(d["case"],d)

@pytest.mark.parametrize("case",["intent","sent","receipt-home","receipt-legacy","partial","timeout"])
def test_arch_boot(formal_session,monkeypatch,case):
    def forbidden(*a,**kw):
        d["calls"].append("unexpected")
        raise AssertionError("no restart output")
    for name in ("print_xps_bytes","print_xps_via_gdi","print_raw_bytes","verify_spool_jobs_completion"):
        monkeypatch.setattr(output,name,forbidden)
    base,pid=json.loads(marker(case).read_text())
    base=Path(base).resolve()
    assert base.is_relative_to(Path(os.environ["V08ROOT"]).resolve()) and base.name=="trial" and pid!=os.getpid()
    app=QApplication.instance() or QApplication([])
    d=dict(case="boot-"+case,tag=TAG,pid=os.getpid(),previous_pid=pid,calls=[])
    w=create(base)
    try:
        wait(80)
        idle(w)
        d["reopened"]=state(w)
        dlg=w.open_unknown_recovery_dialog(auto_exec=False)
        d["unknown_dialog"]=bool(dlg)
        if dlg:dlg.close()
    finally:w.force_quit()
    save(d["case"],d)
    assert not d["calls"] and d["reopened"]["batches"]
    if case!="partial":assert d["unknown_dialog"] and not d["reopened"]["home"]

@pytest.mark.parametrize("case",["denied","cross","timeout-next","reopen-next","stale-fields","order-legacy","success-legacy","late-after-fail"])
def test_arch_change(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,case,(7,) if case=="order-legacy" else (5,))
    pick_current(w.home)
    if case=="denied":opt["deny"]=True
    if case=="cross":
        r=w.records[0]
        row=dict(platform="平台",shop="甲",carrier=r.carrier,order="001",tracking=r.tracking_no,sku="K1",product="帆布袋",qty="2",location="A1",source="装箱表")
        assert w.shipping.ingest([row,dict(row,shop="乙",order="002")])==2
        d["events"].append(["issue",w.shipping.pending(w.records)[0]["issue"]])
    if case in ("reopen-next","timeout-next"):
        reprint_controls(w,d,opt,monkeypatch)
        if case=="timeout-next":opt["verify"]=dict(ok=False,state="timeout",detail="synthetic timeout")
        press(w,d,"home")
        drain(w)
        if case=="reopen-next":
            misprint(w,d)
            opt["withdraw"]=True
            misprint(w,d)
        d["middle"]=state(w)
        base=w.base_dir
        w.force_quit()
        w=create(base)
        opt["db"]=w.history_db
        attach(w,d)
        idle(w)
        d["before_retry"]=state(w)
        press(w,d,"home")
    elif case=="late-after-fail":
        opt["answer"]=dict(ok=False,error="synthetic definitive failure")
        press(w,d,"home")
        drain(w)
        d["middle"]=state(w)
        a=d["middle"]["attempts"][0]
        assert a["status"]=="failed"
        w.history_db.update_batch_attempts(a["batch_id"],[dict(attempt_id=a["attempt_id"],page_id=a["page_id"],status="submitted",spool_job_id=471)])
        w.history_db.update_batch_verification(a["batch_id"],verify_status="verified",verify_detail="synthetic contradictory callback",spool_job_ids=[471])
    else:
        if case=="stale-fields":
            from src.reprocess import apply_manual_override
            def change(dlg):
                r=deepcopy(w.records[0])
                apply_manual_override(r,dict(items=[dict(name="核正品",specification="青",quantity=7,text="核正品 青 ×7")]),w.history_db)
            opt["change"]=change
        if case=="order-legacy":
            def reorder(dlg):
                old=[r.page_id for r in dlg._locked_records]
                d["events"].append(["DB reorder",w.history_db.reorder_document_pages(old,list(reversed(old)))])
            opt["change"]=reorder
        press(w,d,"legacy")
    done(w,d)
    if case=="late-after-fail":assert d["reopened"]["picking"][0]["units"]==0
    elif case=="success-legacy":assert len(d["calls"])==1 and d["reopened"]["history"][0]["count"]==1
    elif case=="reopen-next":assert len(d["calls"])==2 and len(d["reopened"]["picking"])==1
    elif case=="timeout-next":assert len(d["calls"])==1
    else:assert not d["calls"]

def test_arch_cap(win,monkeypatch):
    from datetime import datetime,timedelta
    w=win
    d,opt=setup(w,monkeypatch,"limit")
    pick_current(w.home)
    opt["verify"]=dict(ok=False,state="timeout",detail="forced")
    press(w,d,"home")
    drain(w)
    db=w.history_db
    target=db.list_print_batches()[0]
    bid=target["batch_id"]
    assert target["status"]=="unknown"
    d["limit"]=[]
    d["after"]=state(w)
    with db.batch_transaction() as con:
        for n in range(1,202):
            ts=(datetime.fromisoformat(target["created_at"])+timedelta(seconds=n)).isoformat(timespec="seconds")
            ref=f"fill_{n}"
            con.execute("""INSERT INTO print_batches(batch_id,idempotency_key,printer_name,locked_page_ids_json,total_pages,status,verify_status,created_at,updated_at)
                           VALUES(?,?,?,?,1,'submitted','verified',?,?)""",(ref,ref,PR,json.dumps([ref]),ts,ts))
            con.execute("""INSERT INTO print_attempts(attempt_id,batch_id,page_id,seq_in_batch,status,created_at,updated_at)
                           VALUES(?,?,?,1,'submitted',?,?)""",(ref,ref,ref,ts,ts))
            db.add_operation_log("print_submit",item_count=1,batch_id=ref,status="submitted",created_at=ts)
            if n<199:continue
            p=w.page_settings
            p.refresh_operation_logs()
            dlg=w.open_unknown_recovery_dialog(auto_exec=False)
            rows=[i for i,x in enumerate(p._op_logs) if x["batch_id"]==bid]
            d["limit"].append(dict(newer=n,table_rows=len(p._op_logs),general_hits=rows,
                labels=[p.tbl_op_logs.item(i,3).text() for i in rows],recovery=bool(dlg),button=p.btn_open_unknown.isEnabled(),
                summary=p.lbl_log_summary.text(),first200=bid in [b["batch_id"] for b in db.list_print_batches(limit=200)],
                first1000=bid in [b["batch_id"] for b in db.list_print_batches(limit=1000)]))
            if dlg:dlg.close()
    w.force_quit()
    save("limit",d)
    assert all(x["recovery"] and x["button"] and x["general_hits"] for x in d["limit"])

def test_arch_mixed_auth(win,monkeypatch):
    w=win
    d,opt=setup(w,monkeypatch,"mixed",(7,))
    pick_current(w.home)
    for i,r in enumerate(w.records):
        r.selected=i<3
        if i==1:r.is_duplicate=True
        if i==2:r.add_review_reason("合成待核")
        w.history_db.upsert_page(r,sort_order=i+1)
    opt["skip_review"]=True
    d["seed"]=[[tn(r),r.is_duplicate,r.needs_review,r.selected] for r in w.records]
    press(w,d,"legacy")
    done(w,d)
    a=d["after"]["attempts"]
    assert d["dialogs"][0]["result"]==["3062","3067"] and len(a)==2
    assert [r["reprint_flag"] for r in a]==[0,1]

def test_arch_dual(win,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from src.history_db import HistoryDB
    from src import async_jobs
    w=win
    d,opt=setup(w,monkeypatch,"dual")
    pick_current(w.home)
    origin=async_jobs.execute_batch_print
    barrier=threading.Barrier(2)
    d["races"]=[]
    def race(records,*args,**kwargs):
        def submit(db):
            cp=deepcopy(records)
            opts=dict(kwargs,history_db=db)
            opt["local"].db=db
            barrier.wait(6)
            try:
                result=origin(cp,*args,**opts)
                d["races"].append([db is w.history_db,result.get("ok"),result.get("batch_id")])
                return result
            except Exception as exc:
                d["races"].append([db is w.history_db,False,type(exc).__name__,str(exc)])
        with HistoryDB(w.history_db.db_path) as peer, ThreadPoolExecutor(max_workers=2) as workers:
            futures=[workers.submit(submit,db) for db in [w.history_db,peer]]
            results=[f.result() for f in futures]
        return next(x for x in results if x and x.get("ok"))
    monkeypatch.setattr(async_jobs,"execute_batch_print",race)
    press(w,d,"legacy")
    done(w,d)
    assert len(d["races"])==2 and len(d["calls"])==1 and len(d["after"]["batches"])==1

@pytest.mark.parametrize("case",["receipt-repeat","intent-repeat","after-ack","prior-legacy","legacy-omit","raw-guard","valid-ledger"])
def test_arch_checks(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,case,("raw",) if case=="raw-guard" else (5,))
    pick_current(w.home)
    db=w.history_db
    if case in ("receipt-repeat","prior-legacy"):
        monkeypatch.setattr(db,"update_batch_verification",lambda *a,**kw:None)
    if case=="intent-repeat":
        original=db.begin_print_batch
        def fail(*a,**kw):
            original(*a,**kw)
            raise RuntimeError("injected write failure immediately after begin")
        monkeypatch.setattr(db,"begin_print_batch",fail)
    if case=="after-ack":
        opt["answer"]=dict(ok=False,job_id=81,unknown=True,error="possibly delivered")
    if case=="raw-guard":
        w.records[0].raw_payload=w.records[0].raw_payload.replace(b"4151",b"5151")
    if case=="legacy-omit":
        opt["change"]=lambda dlg:setattr(w.records[0],"selected",False)
    if case=="valid-ledger":
        reprint_controls(w,d,opt,monkeypatch)
        press(w,d,"home")
        drain(w)
        bid=state(w)["batches"][0]["batch_id"]
        assert len(w.archive_batch_to_completed(bid,w.records[:],PR))==1
        tasks=w.history_db.list_completed_tasks()
        w.switch_page(2)
        wait(40)
        w._on_reprint_completed_tasks_requested([tasks[0]["id"]])
    else:press(w,d,"legacy")
    drain(w)
    d["middle"]=state(w)
    if case=="receipt-repeat":press(w,d,"legacy")
    if case=="prior-legacy":
        # Recreate the absence of run_source for pre-experiment records.
        with db.batch_transaction() as con:
            if db._table_columns("run_source"):con.execute("delete from run_source")
    done(w,d)
    if case=="intent-repeat":assert not d["calls"] and not d["after"]["batches"]
    if case=="after-ack":assert len(d["calls"])==1 and d["unknown_dialog"]
    if case=="receipt-repeat":assert len(d["calls"])==1
    if case=="prior-legacy":assert d["unknown_dialog"]
    if case in ("legacy-omit","raw-guard"):assert not d["calls"]
    if case=="valid-ledger":assert len(d["calls"])==2 and len(d["reopened"]["picking"])==1

@pytest.mark.parametrize("case",["declined","id","flag","timeout","unknown","submitted","accepted-timeout","moved","old-moved","prior-confirm"])
def test_arch_fallbacks(win,monkeypatch,case):
    w=win
    d,opt=setup(w,monkeypatch,"check-"+case,(7,) if "moved" in case else (5,))
    pick_current(w.home)
    if case=="prior-confirm":
        original=w.history_db.update_batch_verification
        monkeypatch.setattr(w.history_db,"update_batch_verification",lambda *a,**kw:None)
        press(w,d,"legacy")
        drain(w)
        with w.history_db.batch_transaction() as con:
            if w.history_db._table_columns("run_source"):con.execute("delete from run_source")
        base=w.base_dir
        w.force_quit()
        w=create(base)
        opt["db"]=w.history_db
        dlg=w.open_unknown_recovery_dialog(auto_exec=False)
        d["recovered"]=bool(dlg)
        if dlg:
            dlg.show()
            wait(30)
            QTest.mouseClick(dlg.btn_confirm_printed,Qt.MouseButton.LeftButton)
            dlg.close()
    elif "moved" in case:
        if case=="moved":
            w.home.move(0,2)
            idle(w)
        else:
            w.switch_page(0)
            wait(35)
            a,b=w.records[0].page_id,w.records[2].page_id
            assert w.proxy_model.reorder_visible_drag(a,b)
            wait(80)
        press(w,d,"legacy" if case.startswith("old") else "home")
    else:
        failure=dict(ok=False,error="injected device rejection")
        failure.update({"declined":{},"id":{"job_id":89},"flag":{"unknown":True},"timeout":{"state":"timeout"},
                        "unknown":{"state":"unknown"},"submitted":{"submitted":True},"accepted-timeout":dict(ok=True,job_id=47)}[case])
        d["reply"]=failure
        if case=="accepted-timeout":opt["verify"]=dict(ok=False,state="timeout",detail="forced")
        opt["action"]=lambda kind:failure if kind=="XPS" else ok
        press(w,d,"home")
    done(w,d)
    if case=="prior-confirm":assert d["recovered"] and d["reopened"]["history"][0]["count"]==1
    elif "moved" in case:
        order=d["dialogs"][0]["result"]
        assert order!=["3062","3067","3073","3075"] and len(d["calls"])==1 and [x[-4:] for x in d["calls"][0]["tracking"]]==order
    else:
        assert [c["kind"] for c in d["calls"]]==(["XPS","GDI"] if case=="declined" else ["XPS"])
        assert d["unknown_dialog"]==(case!="declined")
