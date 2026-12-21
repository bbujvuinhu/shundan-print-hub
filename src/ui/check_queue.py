"""Modeless, explicit review of a finite set of page versions."""
from copy import deepcopy
import re
from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QLabel,
                              QScrollArea, QCheckBox, QComboBox)
from .. import review_edit as edits
from ..dispatch import digest
from ..live_queue import project
from ..manifest import shop
from ..queue_metrics import numbers
from .read_center import OriginalView, STYLE, btn, label, row, edit
from .feedback import EXIT, normalize


def reason(rec, issue):
    if re.search("原件缺失|无原件|缺页", issue):
        return "缺原件。请找回原文件，恢复后点「重试」。", False
    if rec.batch_state != "pending" or re.search("提交中|未明|已打印|打印失败|重复", issue):
        return "请先查打印记录和实际出纸。不要重复提交。", False
    if (rec.is_multi_piece or rec.erp_product or rec.needs_review or not rec.tracking_no
            or re.search("冲突|多页|同号|不一致|分配|归属|表格保护|锁定",issue)):
        return "请核对运单、分拆和订单归属。冲突须从原单或发货工作台处理。", False
    if "待补识别" in issue:
        return "本地还在读这张，请稍后重试。", False
    if re.search("未印|空白|留空",issue):
        return "已有未印或留空标记。请对照装箱表，无依据就跳过。", False
    if re.search("置信|漏读|看不清|没读清|失败", issue):
        return "部分文字没读清。请看原图，仍不确定可去原单补读或跳过。", True
    if not rec.items or any(not i.name.strip() for i in rec.items):
        return "没有可靠品名，无法判断是否印出。请查全图或装箱表，勿用广告数字。", True
    if any(not i.quantity for i in rec.items):
        return "件数没读全。请对照本页，只补缺项。", True
    return "请在原单逐项核对，暂不放行。", False


def selected_rows(home):
    group = home.batch.currentData()
    query = home.search.text().strip().casefold()
    return [x for x in home.lines if x.issue
            and (home.checking or not group or (not x.locked if group == "*" else x.group == group))
            and query in " ".join((x.title,x.tracking,x.batch,x.issue,shop(x))).casefold()]


class CheckQueue(OriginalView, QDialog):
    def __init__(self,home):
        super().__init__(home.host,Qt.WindowType.Tool|Qt.WindowType.WindowTitleHint|Qt.WindowType.WindowCloseButtonHint)
        self.setWindowTitle("顺单   /   只核异常")
        self.home, self.w = home, home.host
        self.db = self.w.history_db
        self.editor = edits.Corrections(self.db)
        self.book = home.feedback.rounds
        self.setModal(False)
        self.setStyleSheet(STYLE+"""
        QLabel#why {color:#995000; background:#fff1d9; border-radius:5px; padding:6px 8px;}
        QLabel#bill {font-size:15px;font-weight:600;color:#152F40;}
        QLineEdit:focus {border:2px solid #006958; padding:4px 7px;}
        QPushButton:focus {border:1px solid #006958;}
        QPushButton#primary:focus {border:2px solid #102e44; padding:4px 7px;}
        """)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(13,9,13,9)
        layout.setSpacing(6)
        self.stats=label("待核","title")
        self.end=btn("就到这里，没时间",self.finish)
        self.back=btn("‹ 回看",self.previous)
        self.more=btn("原单与补读",self.original)
        row(layout,self.stats,self.back,self.more,self.end).setStretch(0,1)
        self.bill=label("","bill")
        layout.addWidget(self.bill)
        self.why=label("","why")
        self.why.setWordWrap(True)
        layout.addWidget(self.why)
        self.scroll=QScrollArea()
        self.canvas=QLabel()
        self.scroll.setWidget(self.canvas)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setMinimumHeight(86)
        layout.addWidget(self.scroll,1)
        self.toggle=btn("看全图",self.swap)
        self.zoom=btn("放大",lambda:self.draw("zoom"))
        self.reveal=QCheckBox("显示原文")
        self.reveal.toggled.connect(lambda:self.draw(self.view))
        self.retry=btn("重试",self.retry_current)
        self.item=QComboBox()
        self.item.currentIndexChanged.connect(self.fill)
        self.undo=btn("撤回修正",self.rollback)
        row(layout,self.toggle,self.zoom,self.reveal,self.retry,None,self.item,self.undo)
        self.name,self.spec,self.qty=edit("原件品名"),edit("未标可留空"),edit("件数")
        self.fields=[self.name,self.spec,self.qty]
        self.qty.setMaximumWidth(88)
        self.qty.setMaxLength(4)
        self.qty.setInputMethodHints(Qt.InputMethodHint.ImhDigitsOnly)
        for widget,title in zip(self.fields,("商品","规格","件数")):
            widget.setAccessibleName(title)
            widget.textChanged.connect(self.changed)
            widget.returnPressed.connect(self.on_return)
        row(layout,QLabel("商品"),self.name,QLabel("规格"),self.spec,QLabel("件数"),self.qty)
        self.note=label("","message")
        layout.addWidget(self.note)
        self.suggest=btn("用同店建议",self.use_hint)
        self.skip=btn("跳过，留待核",self.defer)
        self.save=btn("确认并继续",self.commit,True)
        self.save.installEventFilter(self)
        self.save.setDefault(False)
        self.save.setAutoRepeat(False)
        row(layout,self.suggest,None,self.skip,self.save)
        self.resize(685,480)
        self.job=self.pid=self.awaiting=""
        self.page=self.line=None
        self.seq=0
        self.press=None
        self.w.async_jobs.job_finished.connect(self.done)
        self.w.async_jobs.job_failed.connect(self.failed)

    def eventFilter(self,obj,event):
        if obj is self.save:
            kind=event.type()
            if kind in (QEvent.Type.KeyPress,QEvent.Type.KeyRelease):
                if event.isAutoRepeat() or event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Enter):
                    return True
            if kind==QEvent.Type.MouseButtonDblClick:
                self.press=None
                return True
            if kind==QEvent.Type.MouseButtonPress or (kind==QEvent.Type.KeyPress and event.key()==Qt.Key.Key_Space):
                self.press=self.seq
            if kind==QEvent.Type.MouseButtonRelease or (kind==QEvent.Type.KeyRelease and event.key()==Qt.Key.Key_Space):
                if self.press!=self.seq:
                    self.save.setDown(False)
                    return True
                self.press=None
        return super().eventFilter(obj,event)

    def keyPressEvent(self,event):
        if event.key() not in (Qt.Key.Key_Return,Qt.Key.Key_Enter):
            super().keyPressEvent(event)

    def on_return(self):
        if normalize(self.sender().text()) in EXIT:
            self.finish()
        else:
            self.note.setText("请核实后点确认。回车不会提交。")

    def launch(self,rows):
        if self.isVisible():
            self.raise_()
            self.activateWindow()
            return
        self.scope=digest([self.home.batch.currentData() if not self.home.checking else "",
                           self.home.search.text().strip().casefold()])
        self.lines={r.pid:r for r in rows}
        self.order=list(self.lines)
        self.cohorts=set()
        with self.db.batch_transaction() as c:
            for pid,cid in c.execute("SELECT pid,cohort FROM read_round"):
                if pid in self.lines:
                    self.cohorts.add(cid)
        self.deferred=set()
        self.history=[]
        self.finished=set()
        self.awaiting=""
        saved=self.editor.get("review-resume") or {}
        first=self.order[0]
        if saved.get("scope")==self.scope and saved.get("pid") in self.lines:
            first=saved["pid"]
            self.deferred={p for p,v in saved.get("skipped",[]) if p in self.lines and self.lines[p].version[0]==v}
            self.deferred.discard(first)
        bounds=self.w.screen().availableGeometry()
        self.resize(min(685,self.w.width()-16,bounds.width()-20),min(480,self.w.height()-35,bounds.height()-46))
        self.move(bounds.center()-self.rect().center())
        self.show()
        self.raise_()
        self.activateWindow()
        self.pick(first)

    def remember(self):
        self.editor.put("review-resume",dict(scope=self.scope,pid=self.pid,
            skipped=[[p,self.lines[p].version[0]] for p in self.deferred] if self.pid else []))

    def summary(self):
        remaining=numbers([x for p,x in self.lines.items() if p not in self.finished])
        count=numbers(list(self.lines.values()))
        self.stats.setText(f"还剩 {remaining} 包    ·    本轮已解决 {count-remaining} 包")
        self.back.setEnabled(bool(self.history))
        return remaining

    def reset(self):
        self.seq+=1
        self.job=""
        self.press=None
        self.save.setDown(False)
        self.page=self.ver=self.rec=None
        self.png=QPixmap()
        self.view="area"
        self.anchor=None
        self.reveal.setChecked(False)
        self.canvas.clear()
        self.item.clear()
        self.item.hide()
        self.hints=[]
        self.note.clear()
        self.suggest.hide()
        self.retry.hide()
        self.toggle.setText("看全图")
        for control in (*self.fields,self.item,self.undo,self.reveal,self.toggle,self.zoom,self.save):
            control.setEnabled(False)
        for field in self.fields:
            field.clear()
        self.save.setText("确认并继续")

    def message(self,what):
        self.canvas.setTextFormat(Qt.TextFormat.PlainText)
        self.canvas.setText(what)
        self.canvas.adjustSize()

    def pick(self,pid):
        self.reset()
        self.pid=pid
        left=self.summary()
        self.skip.setEnabled(bool(pid))
        self.more.setEnabled(bool(pid))
        self.remember()
        if not pid:
            self.bill.setText("本轮已看完")
            self.why.setText("跳过的包仍在待核，可回看或下次再办。" if left else "本轮已核完。请回首页另行预览打印。")
            self.message(f"还有 {left} 包待核" if left else "本轮没有剩余待核")
            self.note.setText("范围按打开时固定。新到或已变化的面单请回首页查看。")
            self.end.setFocus()
            return
        self.line=line=self.lines[pid]
        self.rec=r=deepcopy(self.w.table_model.get_record(pid))
        self.bill.setText(line.tracking or "单号未读")
        self.why.setText("正在核验原件与本页版本…")
        self.skip.setText("返回待核" if pid in self.finished else "跳过，留待核")
        if not r:
            return self.unavailable("此页已移出队列")
        self.bill.setText(f"{line.tracking or '单号未读'}   ·   {r.shop_name or '店铺未注'}   /   {line.batch}   ·   第 {r.page_index} 页")
        self.bill.setToolTip(self.bill.text()+"  ·  "+pid)
        self.message("正在打开原件…")
        self.ver=self.db.pending_document_page(pid)
        if not self.current():
            return self.unavailable("页状态、批次或版本已变，请回首页重新选择")
        self.why.setText(reason(r,line.issue)[0] if line.issue else "回看已确认的原件，可撤回本次更改。")
        self.job=self.w.async_jobs.submit_dispatch(lambda:edits.picture(r))

    def current(self):
        r=self.w.table_model.get_record(self.pid)
        v=self.ver
        return bool(v and r and v.field_version==self.line.version[0]
                    and (v.file_hash,v.page_index,v.source_path,v.tracking_no)==(
                        r.file_sha256,r.page_index,r.source_path,r.tracking_no)
                    and edits.identity(r)==edits.identity(self.rec)
                    and self.db.document_page_matches(v)
                    and self.line==next((x for x in self.home.lines if x.pid==self.pid),None))

    def unavailable(self,reason_text):
        self.reset()
        self.message("原图当前不可用")
        self.why.setText(str(reason_text)[:72])
        self.note.setText("请找回相同原件后重试，或跳过留待核。版本变化请重新打开待核。")
        self.retry.show()

    def retry_current(self):
        if self.pid:
            self.pick(self.pid)
            self.home.schedule()

    def failed(self,jid,kind,why):
        if jid and jid==self.job:
            self.unavailable(why)

    def done(self,jid,kind,result):
        if not jid or jid!=self.job:
            return
        self.job=""
        try:
            if not self.current() or edits.cloud.compute_file_sha256(self.ver.source_path)!=self.ver.file_hash:
                return self.unavailable("原件或版本已变")
            self.page,png=result
            if not png or not self.png.loadFromData(png):
                return self.unavailable("没有能显示的原图，不能在此写入")
            r=self.rec
            count=max(1,len(r.items))
            self.item.blockSignals(True)
            self.item.addItems([f"第 {i+1} / {count} 款" for i in range(count)])
            target=next((i for i,it in enumerate(r.items) if not it.name or not it.quantity),0)
            self.item.setCurrentIndex(target)
            self.item.blockSignals(False)
            self.item.setVisible(count>1)
            self.item.setEnabled(count>1)
            for widget in (self.reveal,self.toggle,self.zoom):
                widget.setEnabled(True)
            with self.db.batch_transaction() as c:
                self.undo.setEnabled(bool(c.execute("SELECT 1 FROM read_edit WHERE pid=? AND version=?",
                                      (self.pid,self.ver.field_version)).fetchone()))
            self.fill(target)
        except (ValueError,OSError) as exc:
            self.unavailable(exc)

    def fill(self,index):
        if index<0 or not self.page:
            return
        it=self.rec.items[index] if self.rec.items else edits.ProductItem()
        self.before=(it.name,it.specification,str(it.quantity or ""))
        issue=self.line.issue
        can=bool(issue and reason(self.rec,issue)[1])
        goods=[a for a in self.page.words if a.role=="商品/数量"]
        self.anchor=goods[index].box[1] if index<len(goods) else None
        self.draw("area" if self.anchor is not None else "whole")
        self.toggle.setText("看全图" if self.view=="area" else "看疑点")
        for ctrl,val in zip(self.fields,self.before):
            ctrl.setEnabled(can)
            ctrl.setText(val)
            ctrl.setCursorPosition(0)
            ctrl.setToolTip(val)
        self.hints=self.editor.hints(self.rec,self.page,index) if can else []
        self.suggest.setVisible(bool(self.hints and self.hints[0][0] in ("商品","规格")))
        if self.hints:
            field,value=self.hints[0]
            self.suggest.setText("建议"+field+" · "+value[:10])
            self.suggest.setToolTip("同店同版已确认建议，仅改"+field+"为"+value)
        if can:
            (self.qty if it.name else self.name).setFocus()
        self.changed()

    def changed(self):
        if not self.page or not hasattr(self,"before"):
            return
        values=tuple(x.text().strip() for x in self.fields)
        diff="、".join(k for k,x,y in zip(("商品","规格","件数"),values,self.before) if x!=y)
        valid=bool(self.name.isEnabled() and diff and values[0] and re.fullmatch("[1-9][0-9]{0,3}",values[2]))
        self.save.setEnabled(valid)
        self.save.setText("确认"+diff+"并继续" if diff else "确认并继续")
        self.note.setText(("将只修改本款的"+diff+"，请核实后确认。" if diff else
            "请核实本页文字。敏感区默认遮蔽，必要时勾选显示原文。") if self.name.isEnabled()
            else self.line.issue or "已写入，回看不会再次确认。")

    def use_hint(self):
        if self.hints:
            name,value=self.hints[0]
            if name in ("商品","规格"):
                (self.name if name=="商品" else self.spec).setText(value)

    def swap(self):
        self.draw("whole" if self.toggle.text()=="看全图" else "area")
        self.toggle.setText("看全图" if self.view=="area" else "看疑点")

    def next_pending(self):
        return next((pid for pid in self.order if pid not in self.finished|self.deferred),"")

    def defer(self):
        if self.pid and not self.awaiting:
            if self.pid not in self.finished:
                self.deferred.add(self.pid)
            self.history.append(self.pid)
            self.pick(self.next_pending())

    def previous(self):
        if self.history and not self.awaiting:
            pid=self.history.pop()
            self.deferred.discard(pid)
            self.pick(pid)

    def original(self):
        pid=self.pid
        if pid:
            self.finish()
            self.home.center(pid=pid)

    def commit(self):
        if self.save.isEnabled():
            self.write(False)

    def rollback(self):
        if self.undo.isEnabled():
            self.write(True)

    def write(self,undo):
        h=self.home
        if self.awaiting or not self.page or not self.pid:
            return
        if h.print_job or h.previewing or self.w.table_model.mutations_paused:
            self.note.setText("请先结束预览、调序或打印。")
            return
        try:
            if not self.current():
                raise ValueError("此页已变化，请重开待核")
            with self.db.batch_transaction():
                # Assignment and duplicate protection also depend on other rows.
                active=self.db.load_active_pages()
                check=next((x for x in project(self.w.shipping,active) if x.pid==self.pid),None)
                if check!=self.line:
                    raise ValueError("归属或数据已变，请重新核对")
                if undo:
                    rec=self.editor.undo(self.ver)
                else:
                    values=tuple(x.text().strip() for x in self.fields)
                    rec,_=self.editor.save(self.ver,self.page,"","",self.item.currentIndex(),self.w.records,product=values)
                if edits.cloud.compute_file_sha256(self.ver.source_path)!=self.ver.file_hash:
                    raise ValueError("原件已变化，未写入")
        except Exception as exc:
            if not self.current() or isinstance(exc,OSError) or "变化" in str(exc) or "已变" in str(exc):
                self.unavailable(exc)
            else:
                self.note.setText(str(exc))
            return
        self.awaiting=rec._committed_field_version
        rec.raw_payload,rec.raw_init_header=self.rec.raw_payload,self.rec.raw_init_header
        self.reset()
        self.message("已写入，正在核对队列…")
        self.skip.setEnabled(False)
        self.back.setEnabled(False)
        self.book.scopes.update(self.cohorts)
        self.w._on_async_ocr_backfill_page_ready("",rec.page_id,rec)
        self.w._refresh_current_drawer()
        self.w._refresh_dispatch()
        h.schedule()

    def projected(self):
        if not self.isVisible() or not self.pid or self.home.dirty:
            return
        live=next((x for x in self.home.lines if x.pid==self.pid),None)
        if self.awaiting:
            v,self.awaiting=self.awaiting,""
            if not live or live.version[0]!=v:
                self.skip.setEnabled(True)
                return self.unavailable("写入后版本再次变化，请重开待核")
            self.lines[self.pid]=live
            if live.issue:
                self.finished.discard(self.pid)
                self.pick(self.pid)
            else:
                self.finished.add(self.pid)
                self.history.append(self.pid)
                self.pick(self.next_pending())
        elif self.ver and (live!=self.line or not self.current()):
            self.unavailable("本页已变化，请回首页重新选择")

    def finish(self):
        if not self.isVisible():
            return
        self.remember()
        self.reset()
        self.hide()
        for cid in self.cohorts:
            self.home.feedback.auto.stop(cid)
            self.book.dismissed.add(cid)
        self.home.feedback.refresh()
        self.home.message("已确认的更改保留。点待核继续，跳过项仍拦截。")

    def reject(self):
        self.finish()
