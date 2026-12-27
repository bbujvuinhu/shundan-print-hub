"""A bounded worker queue and a single GUI writer. No operation targets a row number."""
from collections import Counter
from copy import deepcopy
import json
import re
from threading import Event
from uuid import uuid4
from time import monotonic
from weakref import ref as weakref

from PySide6.QtCore import QObject,QTimer,Qt,QModelIndex,Signal
from PySide6.QtWidgets import QComboBox,QPlainTextEdit,QPushButton,QSizePolicy
from .. import reader as core,runtime,reading_memory as memory
from .queue_side import row,action


def quick_images(rows):
    """One crop may help multiple pages. Count the actual filtered request."""
    sent=sum(d.batch_crops for d in rows if d.attempts)
    cached=sum(d.batch_crops for d in rows if d.cache_hits and not d.attempts)
    covered=sum(d.batch_image for d in rows)
    text=f"附图核对 {sent} 张"
    if cached:
        text+=f" · 缓存 {cached} 张"
    if covered and covered!=sent+cached:
        text+=f"，覆盖 {covered} 页"
    return text


def owner(r):
    return r.tracking_no.upper()


def checked(w):
    w.flush_pending_search()
    return list(dict.fromkeys(r.page_id for r in w.proxy_model.visible_records() if r.selected))


def chat_scope(w,text,wave,q):
    w.flush_pending_search()
    rows=w.proxy_model.visible_records()
    if wave:rows=[r for r in rows if r.label_wave==wave]
    if re.search("当前这张|本张|这一张|这张面单|当前面单|当前行|当前这单|这单",text):
        rows=[r for r in rows if r.page_id==w.table_view.current_page_id()]
    elif "勾选" in text or "选中" in text or any(r.selected for r in w.records):
        rows=[r for r in rows if r.selected]
    elif not q.only_pending and not (q.three and re.search("全部|全选|所有",text)) and not re.search("可见|本批|这批|当前筛选",text):
        rows=[r for r in rows if r.page_id==w.table_view.current_page_id()]
    if q.only_pending:rows=[r for r in rows if r.goods_review or r.needs_review]
    if "尾号" in text:
        m=re.search(r"尾号\s*([a-zA-Z0-9]+)",text)
        rows=[r for r in rows if m and r.tracking_no.endswith(m[1])]
        if len(rows)!=1:raise ValueError("尾号不能唯一定位，先勾选明确的面单")
    return [r.page_id for r in rows]


def short_issue(reason):
    for name in ("商品不一致","数量不一致","规格不一致","SKU不一致","SKU 不一致","数量冲突","同号多页","未匹配","数量未确定","已保护"):
        if name in reason:return name
    return "待核原件" if reason else ""


def title_value(d):
    # Display only the existing title and recorded quantity. Never infer a colour or quantity.
    items=d.stamp[0][-1]
    if d.record_text and len(items)==1 and items[0][2]:
        left,sep,_=d.record_text.partition(f"【{items[0][2]}件】")
        if sep and left.strip():return f"{left.strip()} · {items[0][2]} 件"
    return ""


def summary(d,source):
    head=f"尾号 {d.tail or '未读'} · "
    pair=re.search(r"(商品|规格|数量|SKU)不一致（(.+?) / (.+?)）",d.reason)
    if pair:
        unit=" 件" if pair[1]=="数量" else ""
        left,right=("原件",source) if source!="原件" and "参考" in d.reason else ("记录","原件")
        return head+f"{left} {pair[2]}{unit}，{right} {pair[3]}{unit} · 未改"
    if d.reason:
        return head+d.reason+(" · 已部分补充" if d.changed else "" if "未改" in d.reason else " · 未改")
    values=[v for v in d.evidence[1:]
            if not v.startswith(("仅核对","原文","分区","广告","未见"))]
    value=values[-1] if d.changed and source!="原件" and values else values[0] if values else "已核对"
    if not d.changed and value.startswith("原记录"):
        value="沿用原记录 · "+(title_value(d) or value.removeprefix("原记录 · "))
    return head+value+(" · 已补齐" if d.changed else " · 未改")


def outcome(d,readonly=False):
    if "商品详单另出" in d.reason or "详单待补" in d.reason:return "详单另出","等待详单","gold"
    if d.failed:return "识别失败","未改","red"
    if re.search("不一致|冲突|同号多页",d.reason):
        return "有冲突",("云端未采纳" if d.attempts else "缓存未采纳" if d.cache_hits else "本机未改"),"red"
    if "已有回执" in d.reason:return "待核对","未重发","gold"
    if re.search("归属|未匹配",d.reason):return "待核对","未改","gold"
    if d.skipped:return "已跳过","未改","gold"
    if d.rechecked and d.changed:return "识别完成","原件核对一致","green"
    if d.expanded and d.changed:return "识别完成","本机补行","green"
    if d.batch_image and d.blocked:return "待核对","合并未采纳","gold"
    source="参考" if "参考" in d.method else "本机"
    if d.cloud_token:
        source="缓存" if (d.batch_cached if d.batch_image else not d.attempts) else "云端"
    if d.blocked:
        return ("本机补齐" if d.changed and not d.reason else "待核对" if d.reason else "本机核对"),"未调用","gold"
    if d.attempts and not d.cloud_token:
        return ("本机补齐" if d.changed and not d.reason else "待核对" if d.reason else "本机核对"),"云端未采纳","gold"
    if d.reason:return "未读全",("部分补充" if d.changed else source),"gold"
    if readonly:return "识别完成","仅查看","green"
    if d.memory:return "识别完成","本店记忆" if d.changed else "本店确认","green"
    if d.method in ("本地","沿用记录") and not d.changed:return "识别完成","沿用记录","green"
    return "识别完成",source+("补齐" if d.changed else "核对"),"green"


def response(d,rec):
    title,hint,_=outcome(d)
    head=f"{title} · {d.tail or '本单'} "
    if d.failed:return head+"未能读取，已保留原值"
    if d.skipped or title=="有冲突":return head+d.reason.removesuffix("，未改")+"，未改"
    if d.reason and not d.changed:return head+d.reason+"，请核对原件"
    goods="、".join(core.display(i,core.GAPS) for i in rec.items) if rec else ""
    if d.changed:return head+hint+("补充 " if d.memory else " ")+goods
    return head+hint+" "+(title_value(d) or goods)+"，未改"


class Reader(QObject):
    quick_progress=Signal(object,int,int)

    def __init__(self,w):
        super().__init__(w)
        self.w=w
        self.db=w.history_db
        self.quick_progress.connect(self.progress_note)
        core.install(self.db)
        self.job=""
        self.cancel=Event()
        self.results=[]
        self.claims=set()
        self.last=core.latest(self.db)
        self.undo_mode=False
        def button(text,fn):
            b=QPushButton(text)
            b.setFixedHeight(24)
            b.setStyleSheet("QPushButton{padding:1px 9px;color:#145399;background:#f1f7ff;border:1px solid #c9dcf4;border-radius:4px} QPushButton:hover{background:#ddecff}")
            b.clicked.connect(lambda:fn())
            w.statusBar().insertPermanentWidget(0,b)
            b.hide()
            return b
        self.undo=button("撤销补充",self.rollback)
        self.check=button("查看未识别",lambda:self.show(True))
        self.detail=button("识别详情",lambda:self.show(False))
        self.stop=button("取消识别",lambda:self.cancel.set())
        self.undo.setVisible(bool(self.last))
        self.undo.setToolTip("仅撤销最近一轮补齐，已修改或打印的页会跳过")
        w.lbl_status_left.setMinimumWidth(10)
        w.lbl_status_left.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        w.async_jobs.job_finished.connect(self.done)
        w.async_jobs.job_failed.connect(self.failed)
        s=w.side
        self.box,v=s.pane()
        s.stack.removeWidget(self.box)
        h=row(v)
        self.pick=QComboBox()
        self.pick.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.pick.setMinimumContentsLength(5)
        h.addWidget(self.pick,1)
        self.next=action(h,"下一张",self.advance)
        self.remember=action(h,"确认记忆",self.toggle_memory)
        self.remember.setToolTip("只记同平台、同店、同商品规格和货号的人工确认，件数按本单。")
        self.explain=QPlainTextEdit()
        self.explain.setReadOnly(True)
        self.explain.setMinimumHeight(54)
        self.explain.setMaximumHeight(100)
        self.explain.setStyleSheet("QPlainTextEdit {background:#f3f8fe; color:#183957; padding:5px; border:1px solid #d1deeb; border-radius:6px}")
        v.addWidget(self.explain)
        self.pick.currentIndexChanged.connect(self.open_page)
        # Reuse the full, unmasked original and its manual correction controls.
        s.image.layout().insertWidget(0,self.box)
        self.box.hide()
        w.proxy_model.filter_changed.connect(self.sync_open)

    def focus_page(self,pid):
        v=self.w.table_view
        if v.select_page_id(pid):return True
        v.clearSelection()
        v.setCurrentIndex(QModelIndex())
        return False

    def sync_open(self,*_):
        s=self.w.side
        if self.box.isVisible() and s.pid:
            visible=self.focus_page(s.pid)
            if visible and getattr(self,"outside",False):
                self.open_page(self.pick.currentIndex())
                self.note("已回到原件所在行")
            elif not visible:
                self.outside=True
                s.edit_box.hide()
                s.fix.hide()
                self.remember.hide()
                self.note("原件在当前筛选外，请切回后再修改")

    def quick(self,ids):
        self.start(ids,core.Query(quick=True))

    def progress_note(self,stop,n,images):
        if self.job and self.cancel is stop and not stop.is_set() and self.targets:
            self.note(f"整批快读 · 本机 {n}/{len(self.targets)} 张 · 待核裁片 {images} 张")

    def three(self,ids,fill=False):
        self.start(ids,core.Query(fill=fill,bill=("运单号","地址"),three=True))

    def report(self,pending=False):
        from .. import three_lines
        from .three_lines import Results
        try:
            rows=getattr(self,"local_report",None) or three_lines.load(self.db)
        except Exception:
            rows=[]
            self.note("本机三行记录无法读回，请核对账户或重新读取")
        if pending:rows=[r for r in rows if r["state"]!="完整"]
        self.result_box=Results(self.w,rows)
        self.result_box.open()

    def show(self,pending):
        if self.q.three:
            return self.report(pending)
        self.view=[x for x in self.results if not pending or x.reason]
        if not self.view:return
        self.pick.blockSignals(True)
        self.pick.clear()
        for i,x in enumerate(self.view):
            self.pick.addItem(f"{i+1}/{len(self.view)}  尾号 {x.tail or '未读'}  ·  "+(short_issue(x.reason) or ("已补齐" if x.changed else "已读")))
        self.pick.blockSignals(False)
        self.open_page(0)

    def advance(self):
        self.pick.setCurrentIndex((self.pick.currentIndex()+1)%max(1,self.pick.count()))

    def open_page(self,i):
        if i<0:return
        d=self.view[i]
        r=self.w.table_model.get_record(d.pid)
        try:still_here=r and d.source_stat==core.version(r.source_path)
        except (OSError,ValueError):still_here=False
        if not still_here or (r.file_sha256,r.source_path,r.page_index)!=d.stamp[0][1:4]:
            self.w.side.dismiss()
            self.note("此页已移出或原件已变，请重新阅读")
            return
        visible=self.focus_page(d.pid)
        self.outside=not visible
        self.w.side.original(d.pid)
        self.box.show()
        self.w.side.read_y=d.position
        self.chain(d,r)
        self.explain.setToolTip("\n".join([*d.evidence[:1],*d.technical]))
        if not visible or getattr(r,"_trial","") or not self.db.pending_document_page(d.pid):
            self.w.side.fix.hide()
        self.next.setEnabled(len(self.view)>1)

    def chain(self,d,r):
        self.shown=d
        self.remember.hide()
        lines=[] if not self.outside else ["当前筛选外 · 只看原件"]
        if d.reason:lines.append(d.reason+(" · 未改" if not d.changed else ""))
        lines.append(d.trace()+" · "+d.cloud_status)
        lines.append("已补写商品" if d.changed else "未改动商品")
        if d.local_hint:lines.append(d.local_hint)
        with self.db.batch_transaction(read_only=True) as c:
            ver=self.db.pending_document_page(r.page_id)
            self.chain_version=ver
            taught=memory.current(c,r.page_id)
            active=memory.enabled(c)
            edit=None
            if ver and c.execute("SELECT 1 FROM sqlite_master WHERE name='read_edit'").fetchone():
                edit=c.execute("SELECT old FROM read_edit WHERE pid=? AND version=?",
                               (r.page_id,ver.field_version)).fetchone()
            if edit:
                old=json.loads(edit[0])
                prior="、".join(i.get("text") or i.get("name","") for i in old.get("items",[]))
                lines.append((old.get("product_source") or "原记录")+" · "+(prior or "空缺")+
                             " → 人工更正 · "+"、".join(core.display(i,core.GAPS) for i in r.items))
            elif d.memory and not d.memory.get("conflict"):
                source="本单原件" if d.changed else "本单原记录"
                qty=f" → {source} {r.items[0].quantity} 件" if not d.reason and len(r.items)==1 else ""
                lines.append(memory.describe(d.memory)+qty)
            elif not d.reason:
                lines.append((d.method if d.method!="本地" else "沿用原记录")+" → "+
                             ("已补充" if d.changed else "仅查看" if not self.q.fill else "未改"))
            if taught:
                lines.append("已确认并记住 · "+("同店同款可复用" if active else "已暂停"))
            elif not r.shop_platform or not r.shop_name:
                lines.append("店铺不明 · 只看本单")
            elif not active:lines.append("本机学习已关闭")
            expected=d.revision or (d.ver.field_version if d.ver else "")
            self.forget_target=(r.page_id,taught) if taught else None
            if not taught and d.memory and not d.memory.get("conflict"):
                pid=d.memory["pid"]
                current=memory.current(c,pid)
                if current and current["revision"]==d.memory["revision"]:
                    self.forget_target=(pid,current)
                elif not d.revoked:lines.append("此记忆已撤回或已变更，本次结果保留")
            if d.revoked and not taught:lines.append("此记忆已撤回，本次结果保留")
            eligible=(active and not d.reason and not d.memory and len(r.items)==1
                      and not (r.manual_verified or core.protected(r)) and memory.scope(r,r.items[0])
                      and sum(owner(x)==owner(r) for x in self.w.records)==1)
            if (ver and ver.field_version==expected and not self.outside and self.q.fill
                    and (self.forget_target or eligible)):
                self.remember.setText("撤回记忆" if self.forget_target else "确认记忆")
                self.remember.show()
            if ver and d.method=="本地" and not d.changed:
                previous=c.execute("SELECT evidence FROM reader_change WHERE pid=? AND revision=?",
                                   (r.page_id,ver.field_version)).fetchone()
                if previous:
                    lines.extend("上次 · "+x for x in json.loads(previous[0])[0] if x.startswith("原文"))
        if not edit:
            if title_value(d):lines.append("原文 · "+d.record_text)
            lines+=list(dict.fromkeys(v for v in d.evidence[1:] if not v.startswith("同店记忆")
                                     and not ((title_value(d) or d.memory and not d.reason) and v.startswith("原记录"))))
        self.explain.setPlainText("\n".join(lines) or "无可用依据")

    def toggle_memory(self):
        d=self.shown
        r=self.w.table_model.get_record(d.pid)
        s=self.w.side
        try:
            if (self.busy() or self.job or not r or s.pid!=d.pid or self.outside or not self.q.fill
                    or self.w.table_view.current_page_id()!=d.pid or core.identity(r)!=core.identity(s.source)
                    or core.version(r.source_path)!=d.source_stat):
                raise ValueError()
            with self.db.batch_transaction() as c:
                if not self.db.document_page_matches(self.chain_version):raise ValueError()
                if self.forget_target:
                    pid,data=self.forget_target
                    if memory.current(c,pid)!=data:raise ValueError()
                    memory.forget(c,pid)
                    d.revoked=True
                    note="这条记忆已撤回，本单不变"
                else:
                    if (d.reason or core.protected(r) or sum(owner(x)==owner(r) for x in self.w.records)!=1
                            or not memory.remember(c,r,r,self.chain_version.field_version)):raise ValueError()
                    note="本机已记住，本店同款下次可用"
            self.chain(d,r)
            self.note(note)
        except (OSError,ValueError):
            self.remember.hide()
            self.note("记录已变化，未修改记忆")

    def corrected(self,r):
        self.w.table_model.reading[r.page_id]=(weakref(r),"已更正","人工","green")
        self.w.table_view.viewport().update()
        if self.box.isVisible() and self.shown.pid==r.page_id:
            d=self.shown
            d.revision=r._committed_field_version
            self.chain(d,r)
            self.pick.setItemText(self.pick.currentIndex(),f"尾号 {d.tail} · 已更正")
        with self.db.batch_transaction(read_only=True) as c:
            taught=memory.current(c,r.page_id)
        note="已更正 · "+r.tracking_no[-4:]+" "+"、".join(core.display(i,core.GAPS) for i in r.items)
        self.note(note+(" · 本店已记住" if taught else " · 仅本单"))

    def note(self,text):
        self.w.lbl_status_left.setText(text)
        self.w.lbl_status_left.setToolTip(text)

    def ask(self,a,text,q):
        ref=a.ref
        a.clear_ref()
        if self.job:
            a.say("上一轮阅读进行中，可在底部取消。")
            return
        if not ref and re.search("这个表|这张表|这个图|这张图|附件|按表|按图|参考|表格",text):
            raise ValueError("请拖入本次图表，上次附件已移除")
        ids=chat_scope(self.w,text,a.scope.currentData(),q)
        if not ids and q.only_pending:
            self.note("当前范围没有待识别的面单。")
            a.say(self.w.lbl_status_left.text())
            return
        if not ids:raise ValueError("请先勾选可见面单，或点选当前行")
        if len(ids)==1 and self.w.table_view.current_page_id()!=ids[0]:self.focus_page(ids[0])
        self.channel="原件" if not ref else "图片" if ref.get("compare_only") else "PDF" if "PDF" in ref.get("source","") else "表格"
        a.messages.setPlainText(("正在核对" if not q.fill else "仅补空项")+f" · {len(ids)} 张 · "+self.channel)
        a.last_read=True
        self.start(ids,q,ref,a)

    def rollback(self):
        if self.job or not self.last:return
        with self.db.batch_transaction(read_only=True) as c:
            ids=[x[0] for x in c.execute("SELECT pid FROM reader_change WHERE op=?",(self.last,))]
        self.start(ids,undo=True)

    def start(self,ids,q=core.Query(),ref=None,chat=None,undo=False):
        if self.job:
            self.note("上一轮仍在阅读，已忽略重复操作")
            return
        w=self.w
        rows=[r for pid in dict.fromkeys(ids) if (r:=w.table_model.get_record(pid))]
        if not rows:
            self.note("没有可阅读的面单")
            return
        pages={r.page_id for r in rows}
        if pages & self.claims:
            self.note("这些页已在补读，未重复提交")
            return
        try:
            versions={v.page_id:v for v in self.db.pending_document_pages([r.page_id for r in rows])}
        except Exception:
            self.note("读取失败，未改动原记录")
            a=chat or getattr(w.side,"assistant",None)
            if a and a.isVisible():a.say(w.lbl_status_left.text())
            if not undo:
                for r in rows:w.table_model.reading[r.page_id]=(weakref(r),"识别失败","未改","red")
                w.table_view.viewport().update()
            return
        self.claims.update(pages)
        self.undo_mode=undo
        self.interactive=not undo
        self.visible_after=monotonic()+.65 if self.interactive else 0
        if self.interactive:
            marks=w.table_model.reading
            for r in rows:
                marks[r.page_id]=(weakref(r),"正在识别","","blue")
            w.table_view.viewport().update()
        self.q,self.ref,self.chat=q,ref,chat
        self.op=self.last if undo else uuid4().hex
        counts=Counter(owner(r) for r in w.records)
        self.targets=[(deepcopy(r),versions.get(r.page_id),counts[owner(r)]==1) for r in rows]
        self.cancel=Event()
        self.results=[]
        self.api=w.recognition_queue() if runtime.formal() and not ref and not q.three else None
        self.token=getattr(self.api,"reading_token",None)
        self.check.hide()
        self.detail.hide()
        self.undo.hide()
        self.stop.show()
        self.box.hide()
        self.stop.setText("停止撤销" if undo else "取消识别")
        self.schedule()

    def schedule(self):
        if not self.job and self.cancel.is_set():return
        offset=len(self.results)
        total=len(self.targets)
        self.note(("正在撤销" if self.undo_mode else "正在识别")+f"　{offset} / {total} 张")
        part=self.targets if self.q.quick else self.targets[offset:offset+24]
        if not part or self.cancel.is_set():
            self.finish()
            return
        q,ref,cancel,api,token,undo=self.q,self.ref,self.cancel,self.api,self.token,self.undo_mode
        def work():
            if q.quick:
                from ..quick_read import scan
                def progress(n,m):
                    if n==total or n%5==0 or total<5:self.quick_progress.emit(cancel,n,m)
                return scan(part,api,token,cancel,self.db,progress)
            out=[]
            for r,ver,unique in part:
                if cancel.is_set():break
                if undo:
                    d=core.Decision(r.page_id,r.tracking_no[-4:],ver,core.fingerprint(r))
                    try:
                        d.source_stat=core.version(r.source_path)
                        if core.goods_review.compute_file_sha256(r.source_path)!=r.file_sha256:raise ValueError()
                    except Exception:d.reject("原件已变",True)
                else:
                    d=core.read(r,ver,q,ref,total==1,cancel,api=api,token=token,unique=unique,db=self.db)
                if cancel.is_set():break
                out.append(d)
                if d.ocr:break
            return out
        try:self.job=self.w.async_jobs.submit_dispatch(work)
        except Exception:self.finish(error=True)

    def busy(self):
        w=self.w
        flow=w.side.print_flow
        h=getattr(w,"home",None)
        return bool(w.table_model.mutations_paused or flow.locked or flow.snapshot is not None
                    or (h and (h.print_job or h.previewing)) or getattr(w,"_printing",False))

    def accept_external(self,versions,method,*,observations=None):
        """An older, separately authorized entry still uses the same write/undo fence."""
        op=uuid4().hex
        changed=[]
        if self.busy():return []
        counts=Counter(owner(r) for r in self.w.records)
        for ver,item in versions:
            r=self.w.table_model.get_record(ver.page_id)
            if not r or counts[owner(r)]!=1 or not core.goods_review.eligible(r):continue
            try:
                with self.db.batch_transaction() as c:
                    core.goods_review.verified(self.db,ver)
                    proof = (observations or {}).get(ver.page_id)
                    if proof and not proof.current(c):
                        continue
                    origin = "本机版式 · 原图复读一致" if proof and proof.local else method
                    final,why=core.combine(r.items,[core.Line(item,"")],core.NAMES)
                    if why or not final or any(not it.quantity for it in final):continue
                    d=core.Decision(r.page_id,r.tracking_no[-4:],ver,core.fingerprint(r),
                        evidence=[origin,item.text],proposed=final,method=origin,source_stat=core.version(r.source_path))
                    rec=core.write(self.db,c,op,d,r)
                    if proof:
                        proof.remember(c,rec)
                changed.append(rec)
            except Exception:continue
        if changed:
            self.last=op
            self.undo.setVisible(True)
            self.w.table_model.apply_reading(changed)
            self.w.proxy_model._refresh_filter()
        return changed

    def accept(self,rows):
        targets=[d for d in rows if d.proposed or (self.undo_mode and not d.reason)]
        if not targets:return
        changes=[]
        try:
            counts=Counter(owner(r) for r in self.w.records)
            with self.db.batch_transaction() as c:
                linked=set()
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_input'").fetchone():
                    linked={json.loads(rev or raw).get("tracking","").upper() for raw,rev in
                            c.execute("SELECT raw,revised FROM dispatch_input WHERE disabled=0")}
                for d in targets:
                    r=self.w.table_model.get_record(d.pid)
                    if self.busy() or not r or counts[owner(r)]!=1 or owner(r) in linked:
                        d.reject("已占用或归属有变化",True)
                        continue
                    if d.cloud_token and d.cloud_token!=self.api.reading_token:
                        d.reject("授权已撤销",True)
                        continue
                    try:changes.append((d,core.write(self.db,c,self.op,d,r,self.undo_mode)))
                    except (ValueError,OSError) as e:d.reject("页已变化或受保护",True)
        except Exception:
            for d in targets:d.reject("未写入，旧值保留",True)
            return
        if changes:
            for d,r in changes:d.changed=True
            self.w.table_model.apply_reading([r for d,r in changes])
            self.w.proxy_model._refresh_filter()
            if not self.undo_mode:self.last=self.op

    def done(self,jid,kind,result):
        if not jid or jid!=self.job:return
        # A quick result stays cancellable until the first GUI commit. Neither thread sleeps.
        self.job=token=uuid4().hex
        delay=round((self.visible_after-monotonic())*1000)
        if delay>0 and not self.cancel.is_set():
            QTimer.singleShot(delay,self,lambda:self.commit_chunk(token,result))
        else:self.commit_chunk(token,result)

    def commit_chunk(self,token,result):
        if token!=self.job:return
        if self.cancel.is_set():return self.finish()
        offset=len(self.results)
        if self.q.quick and len(result)!=len(self.targets)-offset:
            return self.finish(error=True)
        tail=result[24:] if self.q.quick else []
        if tail:result=result[:24]
        if (not result or [d.pid for d in result]!=[r.page_id for r,_,_ in self.targets[offset:offset+len(result)]]):
            return self.finish(error=True)
        for d in result:
            r=self.w.table_model.get_record(d.pid)
            if not r or core.fingerprint(r)!=d.stamp:
                d.reject("面单已变化",True)
            elif d.cloud_token and d.cloud_token!=getattr(self.api,"reading_token",None):
                d.cloud_token=None
                d.cloud_status="授权已撤销，响应未采纳"
                d.reject("授权已撤销",True)
            elif self.q.three and not d.failed and not d.skipped and (
                    (d.ver and not self.db.document_page_matches(d.ver)) or
                    (r.tracking_no and sum(owner(x)==owner(r) for x in self.w.records)!=1)):
                d.reject("记录已变或同号冲突",True)
            elif not self.undo_mode and not d.proposed and not d.reason:
                try:
                    if (core.version(r.source_path)!=d.source_stat or (d.ver and not self.db.document_page_matches(d.ver))):
                        d.reject("面单已变化",True)
                    elif d.memory:
                        with self.db.batch_transaction(read_only=True) as c:
                            if memory.lookup(c,d.memory_key,d.pid)!=d.memory:d.reject("记忆已变化",True)
                except Exception:d.reject("原件或记录已变化",True)
        self.accept(result)
        self.results.extend(result)
        marks=self.w.table_model.reading
        for d in result:
            r=self.w.table_model.get_record(d.pid)
            if self.undo_mode:
                if d.changed:marks.pop(d.pid,None)
            elif r and core.identity(r)[1:4]==d.stamp[0][1:4]:
                marks[d.pid]=(weakref(r),*outcome(d,not self.q.fill))
            else:marks.pop(d.pid,None)
        self.w.table_view.viewport().update()
        if len(self.results)>=len(self.targets):self.finish()
        elif self.q.quick:QTimer.singleShot(1,self,lambda:self.commit_chunk(token,tail))
        else:QTimer.singleShot(1,self,self.schedule)

    def failed(self,jid,kind,why):
        if jid and jid==self.job:self.finish(error=not self.cancel.is_set())

    def finish(self,error=False):
        self.job=""
        rows=self.results
        total=len(self.targets)
        self.claims.difference_update(r.page_id for r,_,_ in self.targets)
        if self.interactive and len(rows)<total:
            marks=self.w.table_model.reading
            for old,_,_ in self.targets[len(rows):]:
                pid=old.page_id
                if pid in marks:
                    marks[pid]=(marks[pid][0],"识别失败" if error else "已取消","未改","red" if error else "gold")
            self.w.table_view.viewport().update()
        if self.q.three:
            from .. import three_lines
            for old,ver,_ in self.targets[len(rows):]:
                d=core.Decision(old.page_id,old.tracking_no[-4:],ver,core.fingerprint(old))
                d.failed=error
                rows.append(d.reject("读取失败" if error else "已取消，未处理",not error))
            self.local_report=three_lines.report(rows)
            msg=three_lines.summary(self.local_report)
            if self.cancel.is_set(): msg="已取消 · "+msg
            if runtime.formal():
                try:
                    three_lines.save(self.db,self.local_report)
                    self.local_report=three_lines.load(self.db)
                except Exception:
                    msg+=" · 本机保存失败，当前可查看"
            self.targets=self.ref=None
            self.stop.hide()
            self.undo.setVisible(bool(self.last))
            self.detail.setVisible(bool(rows))
            self.check.setVisible(any(x.reason for x in rows))
            self.check.setText("查看疑点")
            self.note(msg+" · 见识别详情")
            if self.chat:
                self.chat.messages.setPlainText(msg+"\n底部「识别详情」查看三行结果，默认遮罩。")
                self.chat.last_read=True
                self.chat=None
            if any(x.changed for x in rows):
                self.w._refresh_dispatch()
            return
        self.targets=self.ref=None
        self.stop.hide()
        changed=sum(x.changed for x in rows)
        pending=sum(bool(x.reason) for x in rows)
        skipped=sum(x.skipped for x in rows)
        failed=sum(x.failed for x in rows)+(total-len(rows) if error else 0)
        if error or self.cancel.is_set():
            msg=("撤销失败" if self.undo_mode else "识别失败") if error else "已取消"
            msg+=f" · 已处理 {len(rows)}/{total} 张，未完成的保留原值"
        elif self.undo_mode:
            msg=f"已撤销 {changed} 张" if changed else "未撤销"
            if skipped:msg+=f" · 跳过 {skipped} 张（已改或受保护）"
        elif self.chat and total==1:
            msg=summary(rows[0],self.channel)
            if rows[0].reason:msg=outcome(rows[0],not self.q.fill)[0]+" · "+msg
            elif not self.q.fill:msg="仅查看 · "+msg
        elif self.interactive and total==1:
            msg=response(rows[0],self.w.table_model.get_record(rows[0].pid))
        else:
            cloud_failed=any(x.blocked or ((x.attempts or x.cache_hits) and not x.cloud_token) for x in rows)
            msg=("核对完成" if not self.q.fill else "识别完成") if not pending and not cloud_failed else "已处理"
            msg+=f" {len(rows)} 张"
            if changed:msg+=f" · 补充 {changed} 张"
            kept=sum(outcome(x)[1]=="沿用记录" for x in rows)
            if kept:msg+=f" · 沿用 {kept} 张"
            if failed:msg+=f" · 失败 {failed} 张"
            if pending>failed:msg+=f" · 待核 {pending-failed} 张"
            if not self.q.fill:msg+=" · 只读"
        if self.undo_mode:
            self.last=core.latest(self.db) if self.cancel.is_set() or error else ""
        self.undo.setVisible(bool(self.last))
        self.detail.setVisible(bool(rows) and not self.undo_mode)
        self.check.setText("查看疑点" if any(re.search("冲突|不一致|归属|未匹配",x.reason) for x in rows) else "查看未识别")
        self.check.setVisible(bool(pending) and not self.undo_mode)
        if not self.undo_mode and rows and not error and not self.cancel.is_set():
            if self.q.quick:
                posted=sum(d.attempts for d in rows)
                responses=sum(d.responses for d in rows)
                cached=any(d.cache_hits for d in rows)
                msg=(f"整批快读 {len(rows)} 张 · 请求 {posted} 次 · 响应 {responses} 次 · {quick_images(rows)}"
                     + f" · 补充 {changed} 张 · 待核 {pending} 张")
                if not posted and not cached and pending and not self.token:
                    msg+=" · 仅本机，联网需在识别设置授权"
            elif total==1:
                msg=rows[0].trace()+" · "+rows[0].cloud_status+" · "+msg
            else:
                ok=sum(bool(d.cloud_token and d.attempts) for d in rows)
                cached=sum(bool(d.cache_hits) for d in rows)
                failed_cloud=sum(bool((d.attempts or d.cache_hits) and not d.cloud_token) for d in rows)
                local=sum(not (d.attempts or d.cache_hits) for d in rows)
                msg=f"请求 {sum(d.attempts for d in rows)} 次 · 响应 {sum(d.responses for d in rows)} 次 · "+msg
                msg+=f" · 云端通过 {ok} 张 · 未采纳 {failed_cloud} 张 · 缓存 {cached} 张 · 未调用 {local} 张"
        self.note(msg)
        self.w.lbl_status_left.setToolTip(msg+f"　跳过 {skipped}　失败 {failed}")
        assistant=getattr(self.w.side,"assistant",None)
        if self.interactive and not self.chat and assistant and assistant.isVisible():
            assistant.say(msg)
        if self.chat:
            display=sorted(rows,key=lambda x:not x.reason)[:8]
            lines=[summary(x,self.channel)+"\n"+x.trace()+" · "+x.cloud_status for x in display]
            if len(rows)>8:lines.append("其他面单见底部「识别详情」。")
            if error or self.cancel.is_set():lines.insert(0,msg)
            self.chat.messages.setPlainText("本次"+("补缺" if self.q.fill else "核对")+" · "+self.channel+
                "　"+str(len(rows))+" 张\n\n"+"\n\n".join(lines or [msg]))
            self.chat.last_read=True
            self.chat=None
        if changed:
            self.w._refresh_dispatch()
            if self.w.side.pid in {d.pid for d in rows if d.changed}:
                self.w.side.edit_box.hide()
                self.w.side.main_source=deepcopy(self.w.table_model.get_record(self.w.side.pid))
                if self.w.side.source.page_id==self.w.side.pid:
                    self.w.side.source=deepcopy(self.w.side.main_source)
