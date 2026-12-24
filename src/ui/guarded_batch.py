"""Isolated release checks. Accept only the exact synthetic fixtures, never an arbitrary directory."""
from hashlib import sha256
from io import BytesIO
import json
import logging
from threading import Thread
import time
from types import SimpleNamespace

from PySide6.QtCore import QEventLoop, QTimer
from .. import isolated_guard, receive18, vault, __version__

FIXTURES = {2:"5039025be826ec7fb718b79983cc8e9a441e39dffb59cfb33d3134817ade67c2",
            104:"85496770305ba87683a110ca12e20383834af043f5709949ec18f0cfcda061f9",
            120:"287fe0d46563214dc578abfcf936abe8e909f7e5cb8dbafecafc0d8ddd4dfe45"}


def exercise(w, app, out, take):
    if not isolated_guard.active() or w._tcp_receiver or w.records:
        raise PermissionError("仅允许空白隔离库")
    n = 2 if (out/"count.test").exists() else 120 if (out/"stream.test").exists() else 104
    samples = [(out/"synthetic"/f"img-{i:03d}.xps").read_bytes() for i in range(n)]
    assert sha256(b"".join(samples)).hexdigest() == FIXTURES[n]
    truth = {sha256(b).hexdigest():(f"YT{3000000000001+i:013d}",("茶杯","毛巾","雨衣","手套")[i%4],i%3+1)
             for i,b in enumerate(samples)}
    assert w.fast.isVisible() and not w.fast.isChecked()
    if (out/"fast.test").exists():
        w.fast.click()
    assert w.fast.isChecked()==w.async_jobs.scanner.fast
    def good(r):
        number,name,qty=truth[r.file_sha256]
        return len(r.items)==1 and (r.items[0].name,r.items[0].specification,r.items[0].quantity)==(name,"白",qty)

    class Pipe(BytesIO):
        def settimeout(self,*args):
            pass
        def recv(self,n):
            return self.read(n)
        def setsockopt(self,*args):
            pass

    errors,receipts,marks = [],[],{}
    start=time.perf_counter()
    def mark(name):
        marks.setdefault(name,round(time.perf_counter()-start,3))
    def accepted(path,job):
        receipts.append(path)
        mark("seal_first")
        if len(receipts)==n:
            mark("seal_last")
        w._harvester_bridge.job_arrived.emit(str(path),job,"隔离收单")

    receiver=SimpleNamespace(_client_timeout_sec=10,_max_payload_bytes=16<<20,
            _on_job_received=accepted,_on_status_error=errors.append,_logger=logging.getLogger("isolated"))
    def send():
        for data in samples:
            receive18.receive(receiver, Pipe(data))
            if n>104:
                time.sleep(.055)
        mark("sent")

    loop=QEventLoop()
    timer=QTimer()
    def tick():
        rows=w.records
        if w.receipt.isVisible() and "receipt" not in marks:
            mark("receipt")
            take("收件回执")
        if rows:
            mark("first_row")
        if len(rows)==n:
            mark("all_rows")
        if any(r.tracking_no==truth[r.file_sha256][0] for r in rows[:8]) and "first_tn" not in marks:
            mark("first_tn")
            QTimer.singleShot(160, w, lambda:take("首个单号"))
        if len(rows)==n and all(r.tracking_no==truth[r.file_sha256][0] for r in rows):
            mark("all_tn")
            if "numbers_screen" not in marks and f"已出单号 {n}" in w.receipt.text():
                mark("numbers_screen")
                take("单号到齐")
        if "receipt104" not in marks and len(receipts)>=104:
            mark("receipt104")
        if any(good(r) for r in rows):
            mark("first_goods")
        if len(rows)==n and all(good(r) for r in rows):
            mark("all_goods")
        if "sent" in marks and not w.intake.busy and not w.async_jobs.recognition_depth() and not w._ocr_rows:
            mark("finished")
            if time.perf_counter()-start-marks["finished"]>.6:
                loop.quit()
        if time.perf_counter()-start>900:
            loop.quit()
    timer.timeout.connect(tick)
    timer.start(20)
    producer=Thread(target=send,daemon=True)
    producer.start()
    loop.exec()
    timer.stop()
    producer.join(3)
    take("完成队列")
    from ..ocr_benchmark import diagnostic
    (out/"批次诊断.json").write_text(json.dumps(diagnostic(w),indent=2,ensure_ascii=False),"utf8")
    def score(rows):
        return dict(rows=len(rows),unique=len({r.page_id for r in rows}),
                    ordered=[r.file_sha256 for r in rows]==list(truth),
                    tracking=sum(r.tracking_no==truth[r.file_sha256][0] for r in rows),
                    goods=sum(good(r) for r in rows),review=sum(bool(r.goods_review) for r in rows),
                    wrong=sum(bool(r.tracking_no) and r.tracking_no!=truth[r.file_sha256][0] for r in rows),
                    wrong_goods=sum(bool(r.items) and not good(r) for r in rows))
    with w.history_db.batch_transaction() as con:
        history=list(con.execute("SELECT page_id,tracking_no FROM waybill_history"))
    assert len(history)==n and {tuple(row) for row in history}=={(r.page_id,r.tracking_no) for r in w.records}
    result=dict(history=len(history),version=__version__,times=marks,received=len(receipts),errors=len(errors),
            fingerprint=FIXTURES[n],fast=w.fast.isChecked(),ui=score(w.records),
            db=score(w.history_db.load_active_pages()),batch=w.intake.batch.measure()[0],
            encrypted=all(p.read_bytes()[:2]!=b"PK" and vault.active.read(p)==b for p,b in zip(receipts,samples)))
    (out/"result.json").write_text(json.dumps(result,indent=2,ensure_ascii=False),"utf8")
    assert result["ui"]==result["db"] and result["encrypted"] and not errors
    assert result["ui"]["ordered"] and result["ui"]["tracking"]==result["ui"]["goods"]==n
