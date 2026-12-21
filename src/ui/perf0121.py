"""Opt-in synthetic replay inside the real trial window. Never available in live mode."""
import json
from hashlib import sha256
from time import perf_counter
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication
from .. import runtime, isolated_guard
from ..adaptive import Store
from ..incoming import Arrival
from ..ocr_engine import get_default_ocr_manager
from ..page_evidence import inspect
from ..paths import get_resource_path
from .accept091 import wait, until


def exercise(win, material, folder, order_first=False):
    if not isolated_guard.active() or runtime.formal() or not runtime.root() or win.records or win.recognition.key():
        raise PermissionError("仅限空白隔离试用库、无密钥的本机演练")
    root = runtime.local(material)
    if any((x/"data/history.sqlite").exists() for x in (root, *root.parents)):
        raise PermissionError("不可读取业务目录")
    cfg = json.loads((root/"speed.sample").read_text("utf8"))
    home = win.start_workbench()
    db = win.history_db
    mgr = get_default_ocr_manager()
    book = home.feedback.rounds
    store = Store(db)
    pkg = json.loads(get_resource_path("assets/drill/recipe.json").read_text("utf8"))
    assert pkg["trial"]
    if cfg.get("trained"):
        examples=json.loads(runtime.local(root/"teaching.sample").read_text("utf8"))
        assert len(examples)==20 and all(s["synthetic"] for s in examples)
        for s in examples:
            store.add(s,"replay-"+s["uid"])
        pkg,metrics=store.create(examples[0]["layout"])
        assert metrics["passed"]
        store.choose(pkg["layout"],pkg["version"])
    elif not cfg.get("fresh"):
        store.install(pkg)
        if not cfg.get("plain"):
            store.choose(pkg["layout"], pkg["version"])
    now = perf_counter
    start = now()
    ticks, commits, jobs, results = [], {}, [], []
    timer = QTimer()
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(16)
    timer.timeout.connect(lambda: ticks.append(now()))

    def imported(jid, data):
        stamp = now()
        pending = {r.page_id for r in data["ocr_pending_records"]}
        for rec in data["records"]:
            if rec.page_id not in pending:
                commits[rec.page_id] = stamp

    def written(jid, pid, rec):
        commits[pid] = now()

    def completed(jid, data):
        jobs.append(data)

    win.async_jobs.import_finished.connect(imported)
    win.async_jobs.ocr_backfill_page_ready.connect(written)
    win.async_jobs.ocr_backfill_finished.connect(completed)
    result = {"ready": start, "waves": results, "jobs": jobs, "timer_ms": 16}
    target = 0
    timer.start()

    def stable():
        return (len(home.lines) == len(win.records) == target and not win.intake.busy
                and not book.pending and not win.async_jobs.recognition_depth()
                and not home.dirty and not home.projection and not home.timer.isActive()
                and not win.intake.link and not win.intake.relink_timer.isActive()
                and not win.intake.advanced.isActive())

    def fields(r):
        return [r.tracking_no, r.carrier, r.shop_platform, r.shop_name, r.province, r.city,
                r.label_wave, r.three_seg_code, r.order_remark, r.product_source,
                [[x.name,x.specification,x.quantity,x.sku] for x in r.items], r.goods_review]

    for wave in cfg["waves"]:
        files = []
        for name, digest, count in wave["files"]:
            if Path(name).name != name or not name.startswith("synthetic-") or not name.endswith((".xps",".raw")):
                raise ValueError("演练文件名无效")
            data = runtime.local(root/name).read_bytes()
            assert sha256(data).hexdigest() == digest
            p = runtime.local(win.intake.folder/name)
            with p.open("xb") as out:
                out.write(data)
            files.append(Arrival(p, "合成压测", "演练收单"))
            target += count
        n = len(win.records)
        initial = mgr.detect_engine().call_count
        refreshes = home.refreshes
        begin = now()
        for event in files:
            win.intake.push(event)
        until(lambda: stable() or win.intake.error, 120)
        assert not win.intake.error, win.intake.error
        QApplication.processEvents()
        end = now()
        lookup = {x.page_id:x for x in db.load_active_pages()}
        by_id = {x.pid:x for x in home.lines}
        partial = {"group":wave["group"], "start":begin, "end":end,
                   "ocr":mgr.detect_engine().call_count-initial, "refreshes":home.refreshes-refreshes}
        rows = partial["rows"] = []
        for rec in win.records[n:]:
            pid = rec.page_id
            assert fields(rec) == fields(lookup[pid]), (pid,fields(rec),fields(lookup[pid]))
            assert rec.product_issue != "待补识别"
            rows.append({"pid":pid,"fields":fields(rec),"hash":rec.file_sha256,"page":rec.page_index,
                         "commit":commits.get(pid),"review":by_id[pid].issue})
        results.append(partial)
    result["finished"] = results[-1]["end"]
    result["calls"] = mgr.detect_engine().call_count
    result["ticks"] = list(ticks)
    timer.stop()
    result["idle_start"] = now()
    wait(int(cfg.get("idle_ms",1500)))
    result["idle_end"] = now()
    result["after_idle_worker"] = mgr.detect_engine().worker_running
    # Separate explicit open/reopen measurements from ingestion. All original
    # asynchronous recognition, writes and visible updates have already finished.
    held = [r for r in win.records if by_id[r.page_id].issue]
    audit = result["audit"] = []
    if cfg.get("work"):
        result["workflow"] = check_fields(win, home, root, held, stable)
    result["view_start"] = now()
    for rec in ([] if cfg.get("work") else held if cfg.get("held") else win.records):
        before = mgr.detect_engine().call_count
        t = now()
        sheet = inspect(rec)
        done = now()
        count = mgr.detect_engine().call_count
        again = inspect(rec)
        after = now()
        assert sheet.words == again.words
        audit.append(dict(pid=rec.page_id, shape=sheet.shape, words=[
            [w.role,w.text,w.box,w.score,w.source] for w in sheet.words],note=sheet.note,
            open_ms=(done-t)*1000, repeat_ms=(after-done)*1000, open_calls=count-before,
            repeat_calls=mgr.detect_engine().call_count-count))
    assert not db.list_print_batches() and not win.recognition.key() and not win._tcp_receiver
    result["view_end"] = now()
    final = mgr.detect_engine().call_count
    wait(350)
    assert stable() and final == mgr.detect_engine().call_count
    result.update(stable=True, final_calls=final, pending=win.async_jobs.recognition_depth())
    result["done"] = now()
    if cfg.get("reconcile"):
        result["reconcile"]=cross_check(win,home,root)
    return result


def cross_check(win,h,root):
    from .dialogs import BatchPrintConfirmDialog
    from .. import manifest
    assert isolated_guard.active() and not runtime.formal()
    def series():
        return [(x.pid,x.title,x.quantity) for x in h.selected()]
    def changes(lines):
        return sum(a[1]!=b[1] for a,b in zip(lines,lines[1:]))
    before=series()
    h.order.click()
    wait(200)
    after=series()
    assert sorted(before)==sorted(after)
    def confirm():
        d=QApplication.activeModalWidget()
        if not isinstance(d,BatchPrintConfirmDialog):
            return
        if d.chk_authorize_risk.isVisible():
            d.chk_authorize_risk.click()
        if d.btn_confirm.isEnabled():
            d.btn_confirm.click()
        else:
            d.reject()
    def read(name):
        proof=series()
        QTimer.singleShot(180,confirm)
        h.cta.click()
        v=h.result
        assert v.isVisible(),h.hint.text()
        r=v.report
        assert r["trial"] and [p["pid"] for p in r["pages"]]==[n[0] for n in proof]
        assert r["units"]==sum(x[2] for x in proof)
        manifest.export(win.history_db,r,root/(name+".xlsx"))
        v.back.click()
        assert series()==proof
        h.last_run.click()
        assert v.report==r
        v.back.click()
        return r
    full=read("全范围")
    pos=h.batch.findData("wave:早班")
    assert pos>=0
    h.batch.setCurrentIndex(pos)
    h.search.setText("围巾")
    wait(150)
    subset=read("筛选")
    h.search.clear()
    h.batch.setCurrentIndex(h.batch.findData("*"))
    assert after==series()
    h.undo.click()
    assert before==series() and not win.history_db.list_print_batches()
    return dict(before=before,after=after,changes=[changes(before),changes(after)],full=full,subset=subset)


def check_fields(win, h, root, held, stable):
    """Same task for both shipped interfaces. Qt events and visible controls only."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    assert isolated_guard.active() and not runtime.formal()
    counts=json.loads((root/"manual.json").read_text("utf8"))
    assert len(counts)==5 and len(held)==6 and len(win.records)==9
    modern=hasattr(h,"quick")
    events=[]
    times=[]
    expected={r.page_id:[[it.name,it.specification,counts.get(r.tracking_no,it.quantity)]
                          for it in r.items] for r in win.records}
    def click(w,text="",pos=None):
        assert w.isVisible() and w.isEnabled(),(str(w),text)
        events.append(["click",text or w.text()])
        QTest.mouseClick(w,Qt.MouseButton.LeftButton,pos=pos if pos is not None else w.rect().center())
        wait(55)
    def type_count(w,q):
        assert w.hasFocus(), w
        events.append(["key",str(q)])
        QTest.keyClicks(w,str(q))
        wait(55)
    def opened():
        return not x.job and not getattr(x,"awaiting","")
    start=perf_counter()
    click(h.held)
    if not modern:
        click(h.queue.viewport(),"点首张尾号",QPoint(140,h.queue.height_row()//2))
    x=h.quick if modern else h.reader
    for i,r in enumerate(held):
        if not modern and i:
            idx=list(x.rows).index(r.page_id)
            item=x.list.item(idx)
            x.list.scrollToItem(item)
            wait(10)
            click(x.list.viewport(),"点本批下一待核",x.list.visualItemRect(item).center())
        until(opened)
        assert x.pid==r.page_id and x.page and not x.png.isNull(),(x.pid,x.msg.text() if not modern else x.note.text())
        if not modern:
            click(x.focus)
        assert x.view=="area" or not r.items
        times.append((perf_counter()-start)*1000)
        number=counts.get(r.tracking_no)
        if number:
            if modern:
                type_count(x.qty,number)
            else:
                click(x.field,"字段下拉")
                wait(450)  # Qt ignores the release immediately after the combo opens
                menu=x.field.view()
                idx=x.field.model().index(x.field.findText("数量"),0)
                click(menu.viewport(),"选数量",menu.visualRect(idx).center())
                assert x.field.currentText()=="数量"
                click(x.value,"输入框")
                type_count(x.value,number)
            click(x.save)
            until(lambda:opened() and stable())
            got=win.table_model.get_record(r.page_id)
            assert got.items[0].quantity==number,(got,x.note.text() if modern else x.msg.text())
        elif modern:
            click(x.skip)
        # On the old screen simply leave the uncertain page untouched.
    click(x.end)
    if not modern and h.checking:
        click(h.alert,"返回正常队列")
    until(stable)
    end=perf_counter()
    assert not x.isVisible() and not h.checking and len(h.selected())==8
    actual={r.page_id:[[it.name,it.specification,it.quantity] for it in r.items]
            for r in win.history_db.load_active_pages()}
    assert expected==actual
    return dict(start=start,end=end,events=events,pages=len(held),windows=1,
                page_ready_ms=times,fields=actual,ready=len(h.selected()),remaining=sum(bool(l.issue) for l in h.lines))
