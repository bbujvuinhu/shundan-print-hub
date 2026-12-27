"""Session-only permission for bounded, evidence-checked arrivals. Opening an image grants nothing."""
import threading
from collections import Counter
from weakref import ref

from .. import arrival_goods, xps_profile, reader

from .. import goods_review as cloud
from ..review_edit import candidate
from ..recognition_cloud import MAX_GROUP
from PySide6.QtCore import QObject, QTimer


def run_batch(db,api,versions,gen,mode,stop):
    out=[]
    held=0
    for ver in versions:
        if stop.is_set() or api.auto_generation!=gen or api.generation!=gen: break
        try:
            row = arrival_goods.inspect_row(db, ver)
            if not row or not row.page.crop:
                continue
            page = row.page
            if stop.is_set() or api.auto_generation!=gen: break
            _,product,_=candidate(db,ver,api,page,False,stop,gen,mode)
            if cloud.match_line(page.visible)["qty"].isdigit():
                out.append((ver,product))
        except Exception:
            held+=1
    return out,held,{}


class Automatic(QObject):
    """One queue per window. Neither opening a view nor restoring a library grants access."""

    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.waiting = {}
        self.settling = False
        self.inflight = {}
        self.closed = False
        self.learned = xps_profile.has_examples(window.history_db)
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.offer)
        self.delayed = None
        self.retry = QTimer(self, singleShot=True)
        self.retry.timeout.connect(self.finish_when_idle)
        window.async_jobs.job_finished.connect(self.done)
        window.async_jobs.job_failed.connect(self.failed)

    def _session(self):
        if self.w.print_settings_store.ocr_enabled:
            token = arrival_goods.grant(self.w._recognition)
            if token or self.learned:
                return token

    def receive(self, records, cid=""):
        gen = self._session()
        if gen is None or self.closed or (not gen and self.w.side.ai.can_receive()):
            return False
        for rec in records:
            if rec.source_format == "XPS" and not rec.is_duplicate and not rec.manual_verified:
                self.waiting[rec.page_id] = (cid, gen)
        if self.waiting:
            self.settling = True
            self.timer.start(220)
        return True

    def active(self, cid):
        return (any(cid == c for c, _ in self.waiting.values()) or
                any(cid in cohorts for cohorts, *_ in self.inflight.values()))

    def wake(self):
        if self.waiting and not self.timer.isActive() and not self.closed:
            self.timer.start(160)

    def offer(self):
        w = self.w
        if not self.waiting or self.closed or self.inflight:
            return
        if (w.async_jobs.recognition_depth() or w._ocr_rows or w.intake.busy or w.intake.drilling
                or w.intake.link or w.intake.relink_timer.isActive() or w.reader.busy() or w.reader.job):
            self.settling = True
            self.wake()
            return
        if self.settling:
            # The worker can finish before its queued Qt callbacks update the table.
            # Give those callbacks a turn and recheck all queue and consent fences.
            self.settling = False
            self.timer.start(1)
            return
        api = w._recognition
        gen = self._session()
        home = getattr(w, "home", None)
        ids = []
        cohorts = set()
        rounds = {}
        identities = Counter(r.tracking_no.upper() for r in w.records if r.tracking_no)
        for pid, (cid, expected) in list(self.waiting.items()):
            rec = w.table_model.get_record(pid)
            if (gen != expected or pid in w.reader.claims or not cloud.eligible(rec)
                    or reader.protected(rec) or identities[rec.tracking_no.upper()] != 1):
                self.waiting.pop(pid)
                continue
            if cid and home:
                decision = home.feedback.auto_candidate(cid, pid, rounds)
                if decision is None:
                    continue
                if not decision:
                    self.waiting.pop(pid)
                    continue
            self.waiting.pop(pid)
            ids.append(pid)
            cohorts.add(cid)
            if len(ids) == MAX_GROUP:
                break
        if not ids:
            self.wake()
            return
        try:
            mode = api.meter.status()[0].mode if gen else 0
            versions = w.history_db.pending_document_pages(ids) if (mode or not gen) else []
            if not versions:
                self.wake()
                return
            stop = threading.Event()
            if gen and not gen[1]:
                # Earlier clients granted only the original single-picture protocol.
                jid = w.async_jobs.submit_dispatch(
                    lambda: run_batch(w.history_db, api, versions, gen[0], mode, stop))
            else:
                jid = w.async_jobs.submit_dispatch(
                    lambda: arrival_goods.resolve(w.history_db, api, versions, gen, stop))
        except Exception:
            w.lbl_status_left.setText("自动补读暂不可用，保留本机结果")
            self.wake()
            return
        w.reader.claims.update(v.page_id for v in versions)
        self.inflight[jid] = (cohorts, gen, versions, stop)
        for ver in versions:
            rec = w.table_model.get_record(ver.page_id)
            if rec:
                w.table_model.reading[rec.page_id] = (ref(rec),"正在识别","自动","blue")
        w.table_view.viewport().update()

    def done(self, jid, kind, result):
        if jid in self.inflight:
            self.delayed = (jid, result)
            self.finish_when_idle()

    def finish_when_idle(self):
        if self.closed or not self.delayed:
            return
        w = self.w
        jid, result = self.delayed
        cohorts, gen, versions, stop = self.inflight[jid]
        if not stop.is_set() and gen == self._session() and (w.reader.busy() or w.reader.job):
            # Keep ownership. Changing a row prevents writing that row only.
            self.retry.start(160)
            return
        self.delayed = None
        self.inflight.pop(jid)
        w.reader.claims.difference_update(v.page_id for v in versions)
        if self.closed:
            return
        rows, failed, proofs = result
        for ver in versions:
            mark = w.table_model.reading.get(ver.page_id)
            if mark and mark[1:3] == ("正在识别", "自动"):
                w.table_model.reading.pop(ver.page_id, None)
        if not stop.is_set() and gen == self._session():
            changed = w.reader.accept_external(rows, "DeepSeek · 裁片与本地一致", observations=proofs)
            if changed:
                self.learned |= any(rec.page_id in proofs for rec in changed)
                for rec in changed:
                    source = "版式" if "版式" in rec.product_source else "云端"
                    w.table_model.reading[rec.page_id] = (ref(rec),"识别完成",source,"green")
                w.lbl_status_left.setText(f"自动补齐商品 {len(changed)} 张")
                w._update_counters_and_badges()
            elif failed:
                w.lbl_status_left.setText("补读未取得一致结果，保留本机读数")
        w.table_view.viewport().update()
        if hasattr(w, "home"):
            w.home.feedback.auto_finished(cohorts)
        self.wake()

    def failed(self, jid, kind, error):
        if jid in self.inflight:
            self.done(jid, kind, ([], 1, {}))

    def stop(self, cid):
        for pid, (cohort, _) in list(self.waiting.items()):
            if cohort == cid:
                self.waiting.pop(pid)
        for cohorts, _, _, stop in self.inflight.values():
            if cid in cohorts:
                stop.set()

    def reset_profiles(self):
        self.learned = False
        self.cancel()

    def cancel(self):
        self.timer.stop()
        self.waiting.clear()
        for _, _, _, stop in self.inflight.values():
            stop.set()

    def shutdown(self):
        self.closed = True
        self.retry.stop()
        self.delayed = None
        self.cancel()
        for _, _, versions, _ in self.inflight.values():
            self.w.reader.claims.difference_update(v.page_id for v in versions)
        self.inflight.clear()
