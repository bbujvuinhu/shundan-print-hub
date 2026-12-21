"""Session-only permission for bounded, evidence-checked arrivals. Opening an image grants nothing."""
import threading

from .. import goods_review as cloud
from ..review_edit import candidate
from ..page_evidence import inspect
from ..reading import totals


def run_batch(db,api,versions,gen,mode,stop):
    out=[]
    held=0
    for ver in versions:
        if stop.is_set() or api.auto_generation!=gen or api.generation!=gen: break
        try:
            r=cloud.verified(db,ver)
            page=inspect(r)
            if not page.crop or page.note or len(page.goods())!=1: continue
            if stop.is_set() or api.auto_generation!=gen: break
            _,product,_=candidate(db,ver,api,page,False,stop,gen,mode)
            if cloud.match_line(page.visible)["qty"].isdigit():
                out.append((ver,product))
        except Exception:
            held+=1
    return out,held


class Automatic:
    def __init__(self,home,book):
        self.home=home
        self.book=book
        self.inflight={}
        self.waiting={}
        self.stops={}
        self.visited=set()
        home.host.async_jobs.job_finished.connect(self.done)
        home.host.async_jobs.job_failed.connect(self.failed)

    def offer(self):
        w=self.home.host
        if not hasattr(w,"recognition"): return
        api=w.recognition
        book=self.book
        for cid in tuple(book.fresh-self.visited-book.dismissed):
            if cid in book.pending.values() or w.intake.drilling: continue
            rows=book.rows(cid)
            if not rows: continue
            self.visited.add(cid)
            if api.auto_generation==api.generation and api.key():
                ids=[pid for pid,(_,a,b) in rows.items() if a["status"]!="已读" and a==b]
                if ids: self.waiting[cid]=(ids,api.generation)
        if self.inflight or not self.waiting: return
        cid=next(iter(self.waiting))
        ids,gen=self.waiting.pop(cid)
        if cid in book.dismissed or gen!=api.auto_generation: return
        mode=api.meter.status()[0].mode
        versions=w.history_db.pending_document_pages([pid for pid in ids if pid not in w.reader.claims])
        if not versions:return
        w.reader.claims.update(v.page_id for v in versions)
        self.stops[cid]=event=threading.Event()
        jid=w.async_jobs.submit_dispatch(lambda:run_batch(w.history_db,api,versions,gen,mode,event))
        self.inflight[jid]=(cid,gen,versions)

    def done(self,jid,kind,result):
        job=self.inflight.pop(jid,None)
        if not job:return
        cid,gen,versions=job
        stop=self.stops.pop(cid)
        self.book.scopes.add(cid)
        rows,failed=result
        w=self.home.host
        w.reader.claims.difference_update(v.page_id for v in versions)
        if not stop.is_set() and w.recognition.auto_generation==gen==w.recognition.generation:
            w.reader.accept_external(rows,"DeepSeek · 裁片与本地一致")
        if failed:
            self.home.message(f"本次有 {failed} 页未通过补读，保留本地结果，请查看待核。")
        self.home.schedule()

    def failed(self,jid,kind,error):
        if jid in self.inflight: self.done(jid,kind,([],1))

    def stop(self,cid):
        self.waiting.pop(cid,None)
        if cid in self.stops: self.stops[cid].set()
