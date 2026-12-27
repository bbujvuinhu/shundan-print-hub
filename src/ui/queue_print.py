"""One visible selection -> one approval. No per-row dialogs, implicit retry or automatic print."""
from copy import deepcopy
from time import monotonic
from pathlib import Path
from PySide6.QtCore import QObject
from .. import print_plan, runtime, desk_queue, manifest
from ..history_db import compute_file_sha256
from ..mdparse import load_xps_pages_with_parts
from .queue_side import add
from ..models import original_caption


def check_source(r,cache):
    if r.batch_state in ("submitting","unknown"):
        raise ValueError("提交中或回执未明，先核实")
    if not r.tracking_no and r.batch_state in ("submitted","confirmed"):
        raise ValueError("无号页已提交，请按原页核对，不能重复送打")
    if not r.is_printable:
        raise ValueError("缺少原件或页载荷")
    path=runtime.local(Path(r.source_path))
    if not path.is_file():
        raise ValueError("找不到原件")
    if path not in cache:
        h=compute_file_sha256(path)
        indices=None
        if r.source_format=="XPS":
            from ..vault import read
            indices={i for i,_,_ in load_xps_pages_with_parts(read(path))}
        cache[path]=(h,indices)
    h,indices=cache[path]
    if h!=r.file_sha256:
        raise ValueError("原件版本已变")
    if r.source_format=="RAW":
        list(print_plan.raw_pages([r]))
    elif indices is None or r.page_index not in indices:
        raise ValueError("缺少对应原页")


def review(db,records,printer,cfg):
    issues={}
    cache={}
    valid=[]
    pages={}
    for r in records:
        try:
            check_source(r,cache)
            valid.append(r)
        except Exception as exc:
            issues[r.page_id]=str(exc)[:60] if isinstance(exc,ValueError) else "原件损坏或无法读取"

    def capture(items):
        if not items:
            return
        parents={r.page_id:r.last_batch_id for r in items if r.batch_state in ("submitted","confirmed")}
        try:
            result,_=print_plan.capture(db,items,"queue",parents=parents)
        except Exception as exc:
            if len(items)==1:
                issues[items[0].page_id]=str(exc)[:80]
            else:
                mid=len(items)//2
                capture(items[:mid])
                capture(items[mid:])
            return
        for p,r in zip(result,items):
            try:
                if p.prior and (p.prior[2] in ("submitting","unknown") or
                        p.prior[2]=="submitted" and p.prior[3] not in ("verified","verified_by_submit")):
                    raise ValueError("提交中或回执未明，先核实")
                if p.parent and p.parent[2]=="unknown":
                    raise ValueError("原批回执未明")
                if p.lock and not p.parent and p.lock[3]!="待发":
                    raise ValueError("批次已变，先核对")
                if p.conflict:
                    raise ValueError("同号归属冲突，核对原批或先移除复收页")
                if runtime.formal():
                    print_plan.check_queue_page(p, r, printer, cfg)
                elif not p.line:
                    raise ValueError("不在当前队列")
                pages[r.page_id]=p
            except ValueError as exc:
                issues[r.page_id]=str(exc)
    capture(valid)
    return pages,issues


class Direct(QObject):
    def __init__(self,side):
        super().__init__(side)
        self.side=side
        self.w=side.w
        self.db=side.db
        self.locked=False
        self.job=self.check=""
        self.snapshot=None
        self.until=0
        self.revision=0
        for signal in (self.w.proxy_model.filter_changed,self.w.table_model.selection_state_changed,
                       self.w.table_model.order_changed,self.w.cb_printer.currentTextChanged,
                       self.w.edt_search.textChanged,self.w.page_stack.currentChanged,
                       self.w.btn_group_carrier.toggled):
            signal.connect(self.invalidate)
        self.w.async_jobs.job_finished.connect(self.done)
        self.w.async_jobs.job_failed.connect(self.failed)

    def invalidate(self,*args):
        self.revision+=1
        if self.snapshot is not None:
            self.snapshot=None
            self.side.proceed.setEnabled(False)
            self.side.hint.setText("选择或设置已变，请按当前勾选重新打印")
            self.w.lbl_status_left.setText(print_plan.CHANGED)
            self.w._update_counters_and_badges()

    def busy(self):
        home=getattr(self.w,"home",None)
        return bool(self.locked or getattr(home,"print_job","") or getattr(home,"previewing",False))

    def available(self, rows):
        return bool(rows and self.snapshot is None and not self.busy()
                    and self.w.cb_printer.currentText().strip())

    def acquire(self):
        if self.busy():
            return False
        self.locked=True
        self.resume=not self.w.async_jobs.recognition_paused()
        if self.resume:self.w.async_jobs.pause_recognition(True)
        self.w._update_counters_and_badges()
        return True

    def unlock(self):
        self.locked=False
        self.check=self.job=""
        if getattr(self,"resume",False):self.w.async_jobs.pause_recognition(False)
        self.w._update_counters_and_badges()

    def selected(self):
        w=self.w
        w.flush_pending_search()
        picked,hidden=w.proxy_model.selection()
        printer=w.cb_printer.currentText().strip()
        return (w.shipping.print_order(picked),hidden,
                printer,deepcopy(w._get_current_print_settings(printer)))

    def unavailable(self):
        reserved = {}
        with self.db.batch_transaction(read_only=True) as con:
            for r in self.rows:
                if not r.is_printable:
                    reserved[r.page_id] = "缺少原件或页载荷"
                elif r.batch_state in ("submitting", "unknown") or print_plan.unresolved_page(con, r.page_id):
                    reserved[r.page_id] = "提交中或回执未明"
        return reserved

    def exclusions(self, issues):
        return [dict(pid=r.page_id, reason=issues[r.page_id], seq=0, shop="", wave="",
                     page=r.page_index, tail=r.tracking_no[-4:])
                for r in self.rows if r.page_id in issues]

    def isolate_numbers(self, pages):
        """The default queue will not ask a user to choose between two shipment IDs."""
        from ..models import NUMBER_CONFLICT
        return {r.page_id: "同页异号已隔离" for r in self.rows
                if r.page_id in pages and pages[r.page_id].check_number
                and r.detail_warning == NUMBER_CONFLICT}

    def freeze(self):
        self.rows,self.hidden,self.printer,self.cfg=self.selected()
        if not self.rows or not self.printer:
            raise ValueError("请勾选面单并选择打印机")
        self.version=self.revision
        self.screen=[r.page_id for r in self.w.proxy_model.selection()[0]]
        self.reordered=self.screen!=[r.page_id for r in self.rows]
        self.rows=deepcopy(self.rows)

    def matches(self):
        rows,hidden,printer,cfg=self.selected()
        def key(items):
            return [(r.page_id,print_plan.identity(r),r.last_attempt_id,r.batch_state,getattr(r,"_trial","")) for r in items]
        return (self.version==self.revision
                and self.screen==[r.page_id for r in self.w.proxy_model.selection()[0]]
                and (hidden,printer,cfg)==(self.hidden,self.printer,self.cfg) and key(rows)==key(self.rows)
                and self.w.page_stack.currentWidget() is self.w.page_workbench and not self.w.on_home())

    def send(self,confirmed):
        w=self.w
        if not confirmed and (monotonic()<self.until or self.snapshot is not None):
            return
        if not self.acquire():return
        try:
            if confirmed:
                if not self.snapshot or not self.matches():
                    raise ValueError(print_plan.CHANGED)
                self.submit(confirmed=True)
                return
            self.freeze()
            self.snapshot=None
            self.side.proceed.setEnabled(False)
            w.btn_direct.setEnabled(False)
            w.lbl_status_left.setText("正在核对原件和回执…")
            self.check=w.async_jobs.submit_dispatch(lambda:review(self.db,self.rows,self.printer,self.cfg))
        except Exception as exc:
            self.stop(exc)

    def done(self,jid,kind,result):
        if jid!=self.check:
            return
        self.check=""
        try:
            if not self.matches():
                raise ValueError(print_plan.CHANGED)
            pages,self.issues=result
            held = self.isolate_numbers(pages)
            self.ready=[r for r in self.rows if r.page_id in pages and r.page_id not in held]
            other_issues = bool(self.issues)
            if other_issues and self.ready and runtime.formal():
                other_issues = bool(self.issues.keys() - self.unavailable().keys())
            self.issues.update(held)
            for pid in held:
                pages.pop(pid, None)
            if held and not self.ready and not other_issues:
                # A direct click on an entirely held selection needs an explanation
                # but must not expose any action that can release the originals.
                side = self.side
                side.open(side.review, "本次未送打")
                side.checks.setRowCount(0)
                for r in self.rows:
                    add(side.checks, [r.tracking_no or original_caption(r.page_id,r.page_index),
                                      "已隔离", "原页有不同的运单号"])
                side.proceed.hide()
                reason = f"主单号不唯一，已隔离 {len(held)} 张。原件留队，其他单可继续打印。"
                side.hint.setText(reason)
                self.stop(reason)
                return
            self.snapshot=tuple(pages[r.page_id] for r in self.ready)
            if self.reordered or other_issues or any(not r.tracking_no or r.detail_warning or p.parent or p.related or getattr(r, "_trial", "")
                                  for p, r in zip(self.snapshot, self.ready)):
                self.inline(pages)
                self.unlock()
            else:
                self.submit()
        except Exception as exc:
            self.stop(exc)

    def inline(self,pages):
        side=self.side
        side.proceed.show()
        side.open(side.review,"本次打印")
        side.checks.setRowCount(0)
        reprint=0
        with self.db.batch_transaction(read_only=True) as c:
            stamps=dict(c.execute("SELECT batch_id,created_at FROM print_batches")) if runtime.formal() else dict(manifest.recent(self.db))
        for r in self.rows:
            p=pages.get(r.page_id)
            source = (p.parent[0] if p and p.parent else
                      p.related[1] if p and p.related else getattr(r, "_trial", ""))
            reprint+=int(bool(p and source))
            label="留队" if not p else "补打" if source else "无号原件" if not r.tracking_no else "重复" if p.risk[1] else "首打"
            ref=source or (p.related[1] if p and p.related else "")
            stamp=stamps.get(ref,"").replace("T"," ")
            summary=("原批 "+stamp[5:19] if stamp else "原批记录") if ref else "所选原件"
            if p and r.detail_warning:
                summary = "先核对主单号"
            add(side.checks,[r.tracking_no or original_caption(r.page_id,r.page_index),label,self.issues.get(r.page_id) or summary])
            if ref:
                side.checks.item(side.checks.rowCount()-1,2).setToolTip(ref)
        n=len(self.ready)
        detail=f"共打 {n} 张" + (f"，其中补打 {reprint} 张" if reprint else "")
        if self.issues: detail+=f" · 留队 {len(self.issues)} 张"
        if self.reordered:detail="按锁定批次顺序，请核对下表 · "+detail
        blank=sum(not r.tracking_no for r in self.ready)
        if blank:detail+=f" · 含无号 {blank} 张，不计发货，提交后留待核"
        disputed=sum(bool(r.detail_warning) for r in self.ready)
        if disputed:
            from ..models import NUMBER_CONFLICT
            kind="运单号不一致" if any(r.detail_warning==NUMBER_CONFLICT for r in self.ready) else "详单关联待核"
            detail+=f" · {kind} {disputed} 张，请对照原件核对主单号，不确定请取消"
        side.hint.setText(detail)
        side.proceed.setText(f"确认含补打 {reprint} 张" if reprint else "仅打可用原件")
        if blank and not reprint:side.proceed.setText(f"确认含无号 {blank} 张")
        if disputed:
            side.proceed.setText("已核主单号，"+side.proceed.text() if blank or reprint else "已核对主单号，按原件打印")
        side.proceed.setEnabled(bool(n))
        self.w.lbl_status_left.setText("逐页来源和留队原因见右栏")

    def submit(self,confirmed=False):
        w=self.w
        pages=self.snapshot
        self.snapshot=None
        self.side.proceed.setEnabled(False)
        if not pages:
            raise ValueError("没有可打印的原件")
        if self.side.stack.currentWidget() is self.side.review:
            self.side.dismiss()
        self.until=monotonic()+.65
        if runtime.formal():
            from .main_window import _compat_symbol,inspect_physical_printer_status
            inspect=_compat_symbol("inspect_physical_printer_status",inspect_physical_printer_status)
            status=inspect(self.printer)
            if status.has_fault:
                raise ValueError("打印机异常，已暂停 · "+status.detail)
            if not self.matches():
                raise ValueError(print_plan.CHANGED)
            excluded = self.exclusions(self.issues)
            plan=print_plan.approve("queue",pages,self.ready,self.printer,self.cfg,
                authorized=True,excluded=excluded,hidden=self.hidden,
                checked_numbers=tuple(p.pid for p in pages if p.check_number) if confirmed else ())
            w.lbl_status_left.setText(f"正在提交 {len(pages)} 张原件…")
            self.job=w._submit_print(self.ready,self.printer,approval=plan,print_settings=self.cfg,
                log_path=w.log_path,history_db=self.db,verify_spooler=True)
            self.rows=self.ready=[]
        else:
            run=desk_queue.simulate(self.db,pages,self.ready,self.cfg,self.hidden)
            for r in self.ready:
                active=w.table_model.get_record(r.page_id)
                active._trial=run
                active.selected=False
            w.proxy_model._refresh_filter()
            w.table_view.viewport().update()
            self.last_sim=run
            if w.page_stack.currentIndex()==2: w.book.refresh()
            w.lbl_status_left.setText(f"模拟完成 · {len(pages)} 张 × {self.cfg.copies} 份 · 已入演练簿，未发送设备")
            self.unlock()

    def failed(self,jid,kind,error):
        if jid and jid in (self.job,self.check):
            self.stop(error)

    def stop(self,error):
        self.side.proceed.setEnabled(False)
        self.snapshot=None
        self.rows=self.ready=[]
        self.unlock()
        self.w.lbl_status_left.setText("已停止 · "+str(error)[:90])
