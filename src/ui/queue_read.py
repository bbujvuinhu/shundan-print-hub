"""Single-purpose, session-only consent for the original merchandise reader."""
import threading
from hashlib import sha256
from PySide6.QtCore import QObject,QTimer
from .. import runtime, goods_review as cloud
from ..page_evidence import inspect
from ..review_edit import candidate


def read(db,versions,api,generation,mode,cancel,trial,automatic=False):
    # No writes here. Only the GUI thread can accept a suggestion between print jobs.
    results=[]
    visited={}
    for ver in versions:
        if cancel.is_set() or api.generation!=generation:
            break
        try:
            if automatic:
                from ..arrival_goods import inspect_row
                row = inspect_row(db, ver)
                if not row:
                    continue
                page = row.page
            else:
                page = inspect(cloud.verified(db,ver))
            if not page.crop or page.note or len(page.goods())!=1 or not cloud.match_line(page.visible):
                continue
            key=(sha256(page.crop).digest(),page.visible)
            if key not in visited:
                visited[key]=None
                _,product,_=candidate(db,ver,api,page,trial,cancel,generation,mode)
                visited[key]=product
            product=visited[key]
            local=cloud.match_line(page.visible)
            if product and local["qty"].isdigit() and not cancel.is_set():
                results.append((ver,product))
        except Exception:
            continue
    return results


class Fill(QObject):
    def __init__(self,side):
        super().__init__(side)
        self.side=side
        self.w=side.w
        self.db=side.db
        self.generation=None
        self.job=""
        self.automatic=False
        side.auto.toggled.connect(self.toggle_auto)
        self.cancel=threading.Event()
        self.pending=set()
        self.timer=QTimer(side,singleShot=True)
        self.timer.timeout.connect(self.offer)
        self.w.async_jobs.job_finished.connect(self.done)
        self.w.async_jobs.job_failed.connect(self.failed)

    def toggle_auto(self, enabled):
        if not enabled:
            self.stop_pending()

    def stop_pending(self):
        self.timer.stop()
        self.pending.clear()
        if self.job and self.automatic:
            self.cancel.set()

    def can_receive(self):
        return (self.w.print_settings_store.ocr_enabled and self.generation is not None
                and self.side.grant.isChecked() and self.side.auto.isChecked())

    def authorize(self,enabled):
        self.cancel.set()
        self.stop_pending()
        self.generation=None
        self.side.note.setText("未授权 · 仅本地处理")
        if enabled:
            try:
                api=self.w.recognition
                if runtime.formal() and (not api.key() or not api.meter.status()[0].mode):
                    self.side.grant.setChecked(False)
                    self.side.note.setText("未启用模型 · 留空也能打印")
                    return
                self.generation=api.generation
                self.side.note.setText("仅商品裁片 · 按当前批次补读" if runtime.formal() else "模型替身 · 不联网")
            except Exception:
                self.side.grant.setChecked(False)
                self.side.note.setText("识别不可用，已保留本地结果")

    def arrival(self,records):
        if self.can_receive():
            self.pending.update(r.page_id for r in records if not r.is_duplicate and not r.manual_verified)
            self.timer.start(500)

    def offer(self):
        if not self.can_receive():
            self.stop_pending()
        elif self.job or self.side.print_flow.locked or self.w.async_jobs.recognition_depth():
            self.timer.start(500)
        elif self.pending:
            ids,self.pending=self.pending,set()
            self.start(ids)

    def start(self,ids=None):
        s=self.side
        if self.job:
            self.cancel.set()
            s.note.setText("已中止，未采用返回结果")
            return
        if self.generation is None or not s.grant.isChecked():
            s.note.setText("仅本机 · 请先勾选授权，缺项可直接打印")
            return
        api=self.w.recognition
        if self.generation!=api.generation:
            s.grant.setChecked(False)
            s.note.setText("识别设置已变化，请重新授权")
            return
        self.automatic = ids is not None
        if self.automatic and not self.can_receive():
            return
        if ids is None:
            ids={p["pid"] for p in s.report["excluded"]}
        self.versions=self.db.pending_document_pages([r.page_id for r in self.w.records
            if r.page_id in ids and r.page_id not in self.w.reader.claims and cloud.eligible(r) and not getattr(r,"_trial","")])
        if not self.versions:
            s.note.setText("当前范围无可补的商品漏项")
            return
        self.w.reader.claims.update(v.page_id for v in self.versions)
        gen=self.generation
        mode=api.meter.status()[0].mode
        trial=not runtime.formal()
        self.cancel=threading.Event()
        self.job=self.w.async_jobs.submit_dispatch(
            lambda:read(self.db,self.versions,api,gen,mode,self.cancel,trial,self.automatic))
        s.read.setText("中止")
        s.note.setText(f"正在补读 {len(self.versions)} 张 · 打印优先")

    def failed(self,jid,kind,error):
        if jid==self.job:
            self.done(jid,kind,[])

    def done(self,jid,kind,results):
        if jid!=self.job:
            return
        self.job=""
        s=self.side
        s.read.setText("AI 补漏")
        self.w.reader.claims.difference_update(v.page_id for v in self.versions)
        changed=0
        if (not self.cancel.is_set() and self.generation==self.w.recognition.generation
                and (not self.automatic or self.can_receive())):
            changed=len(self.w.reader.accept_external(results,"DeepSeek · 本地裁片一致" if runtime.formal() else "演练 · 模型替身"))
        if not s.isHidden() and s.stack.currentWidget() is s.goods:
            s.refresh()
        s.note.setText("已中止" if self.cancel.is_set() else
            f"已补 {changed} 张" if changed==len(self.versions) else
            f"已补 {changed} 张 · 其余 {len(self.versions)-changed} 张保留原值")
