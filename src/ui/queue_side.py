"""Inline utilities for the existing queue. Every reference uses the full immutable page id."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, QModelIndex
from PySide6.QtGui import QPixmap,QShortcut,QKeySequence
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QLabel, QPushButton, QComboBox,
    QTableWidget,QTableWidgetItem,QHeaderView,
    QAbstractItemView, QLineEdit, QSizePolicy, QStackedWidget,QCheckBox)
from .. import desk_queue as queue, runtime, manifest, review_edit, quantities
from ..history_db import compute_file_sha256
from ..models import ProductItem,original_caption
from .verification import build_tools


def confirm_action(parent, title, prompt, action_text):
    from PySide6.QtWidgets import QMessageBox
    box = QMessageBox(parent)
    box.setOption(QMessageBox.Option.DontUseNativeDialog)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Question)
    box.setTextFormat(Qt.PlainText)
    box.setText(prompt)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.button(QMessageBox.Yes).setText(action_text)
    box.button(QMessageBox.No).setText("取消")
    box.setDefaultButton(QMessageBox.No)
    box.setEscapeButton(QMessageBox.No)
    try:
        return box.exec() == QMessageBox.Yes
    finally:
        box.deleteLater()


def action(layout,label,fn,primary=False):
    b=QPushButton(label)
    b.setFixedHeight(28)
    b.setAccessibleName(label)
    if primary:
        b.setProperty("variant","primary")
    b.clicked.connect(lambda:fn())
    layout.addWidget(b)
    return b


def row(layout):
    x=QHBoxLayout()
    x.setSpacing(5)
    layout.addLayout(x)
    return x


def grid(layout,cols):
    t=QTableWidget(0,len(cols))
    t.setHorizontalHeaderLabels(cols)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    t.horizontalHeader().setStretchLastSection(True)
    t.horizontalHeader().setDefaultAlignment(Qt.AlignLeft|Qt.AlignVCenter)
    t.verticalHeader().hide()
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setMinimumHeight(66)
    layout.addWidget(t,1)
    return t


def add(t,values):
    i=t.rowCount()
    t.insertRow(i)
    for j,v in enumerate(values):
        cell=QTableWidgetItem(str(v))
        cell.setToolTip(str(v))
        t.setItem(i,j,cell)


def render(r, width):
    path=runtime.local(Path(r.source_path))
    if not path.is_file() or compute_file_sha256(path)!=r.file_sha256:
        return b""
    if r.source_format=="XPS":
        from ..preview_worker import get_default_preview_worker
        out=get_default_preview_worker().render_file_page(path,r.page_index,page_id=r.page_id,
            display_width=width,trim_margins=False,timeout_sec=15)
        png=out.png_bytes if out.ok else b""
    else:
        # Only a known, self-contained raster can be displayed as an original.
        from ..raw_parser import _iter_tspl_chunks
        if r.raw_lang!="TSPL" or any(not bitmap and chunk.strip() and
                chunk.strip().split()[0].upper() not in (b"CLS",b"PRINT",b"GAP",b"SIZE",b"DIRECTION")
                for _,_,bitmap,chunk in _iter_tspl_chunks(r.raw_payload)):
            return b""
        _,png=review_edit.picture(r)
    return png if compute_file_sha256(path)==r.file_sha256 else b""


class Side(QFrame):
    def __init__(self,w,body):
        super().__init__()
        self.w=w
        self.db=w.history_db
        queue.install(self.db)
        self.setObjectName("QueueSummary")
        self.setMinimumWidth(306)
        self.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Ignored)
        root=QVBoxLayout(self)
        root.setContentsMargins(9,6,9,7)
        root.setSpacing(5)
        line=row(root)
        self.title=QLabel()
        self.title.setProperty("role","section-title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setMinimumWidth(40)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        line.addWidget(self.title,1)
        self.back=action(line,"返回批次",self.batch)
        self.collapse=action(line,"收起",self.dismiss)
        self.stack=QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Ignored)
        root.addWidget(self.stack,1)
        self.pid=self.job=""
        self.busy=""
        self.request=None
        self.build_image()
        self.build_goods()
        self.build_review()
        QShortcut(QKeySequence("Esc"),self,activated=self.dismiss).setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        from .queue_print import Direct
        from .queue_read import Fill
        self.print_flow=Direct(self)
        self.ai=Fill(self)
        body.addWidget(self)
        self.hide()
        w.async_jobs.job_finished.connect(self.done)
        w.async_jobs.job_failed.connect(self.failed)

    def pane(self):
        page=QWidget()
        self.stack.addWidget(page)
        v=QVBoxLayout(page)
        v.setContentsMargins(0,0,0,0)
        v.setSpacing(5)
        return page,v

    def build_image(self):
        self.image,v=self.pane()
        self.link_bar=QWidget()
        bar=QHBoxLayout(self.link_bar)
        bar.setContentsMargins(0,0,0,0)
        bar.setSpacing(4)
        self.origin=QComboBox()
        self.origin.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.origin.setMinimumContentsLength(5)
        self.origin.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
        self.origin.currentIndexChanged.connect(self.open_link)
        bar.addWidget(self.origin,1)
        self.print_sheet=action(bar,"单打详单",self.print_attachment)
        self.split_sheet=action(bar,"拆分",self.detach)
        self.split_sheet.setToolTip("恢复为独立待核页，保留主单人工修订，停止自动关联")
        self.attachment_job=""
        v.addWidget(self.link_bar)
        self.link_bar.hide()
        r=build_tools(self,v)
        self.fix=action(r,"改商品",self.edit)
        self.edit_sent=action(r,"更正已发",self.edit)
        self.edit_sent.hide()
        self.edit_sent.setToolTip("只更正明细，保留发货日期和更正记录，不打印")
        self.view.enlarge.connect(lambda:self.w.split.toggle_large(self.view))
        self.view.sharper.connect(self.sharpen)
        self.edit_box=QWidget()
        f=QVBoxLayout(self.edit_box)
        f.setContentsMargins(0,0,0,0)
        f.setSpacing(4)
        self.items=QComboBox()
        self.items.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.items.currentIndexChanged.connect(self.fill)
        choices=row(f)
        self.items.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
        choices.addWidget(self.items,1)
        self.add_goods=action(choices,"新增商品",self.new_item)
        self.book_fields=QWidget()
        line=QHBoxLayout(self.book_fields)
        line.setContentsMargins(0,0,0,0)
        line.setSpacing(4)
        self.book_sku=QLineEdit()
        self.book_unit=QLineEdit()
        for label,field,n in (("货号",self.book_sku,3),("单位",self.book_unit,1)):
            field.setAccessibleName(label)
            field.setPlaceholderText(label)
            field.setMinimumWidth(44)
            field.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Fixed)
            line.addWidget(QLabel(label))
            line.addWidget(field,n)
        f.addWidget(self.book_fields)
        fields=row(f)
        self.inputs=[]
        for hint,n in (("品名",3),("规格",2),("件数",1)):
            inp=QLineEdit()
            inp.setAccessibleName(hint)
            inp.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            if hint == "件数":
                self.qty_label = QLabel(hint)
                self.qty_label.setBuddy(inp)
                fields.addWidget(self.qty_label)
                inp.setMinimumWidth(52)
                inp.setStyleSheet("QLineEdit { padding-left:3px; padding-right:3px; }")
            else:
                inp.setPlaceholderText(hint)
                inp.setMinimumWidth(54)
            fields.addWidget(inp,n)
            self.inputs.append(inp)
        self.save=action(fields,"保存",self.commit,True)
        self.inputs[0].textEdited.connect(self.renamed)
        self.book_sku.textEdited.connect(self.confirm_sku)
        for field in [*self.inputs,self.book_sku,self.book_unit]:
            field.textEdited.connect(self.dirty)
        v.addWidget(self.edit_box)
        self.edit_box.hide()
        self.message=QLabel()
        self.message.setWordWrap(True)
        self.message.setMaximumHeight(40)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.message)

    def build_goods(self):
        self.goods,v=self.pane()
        r=row(v)
        self.waves=QComboBox()
        self.waves.setMinimumWidth(120)
        self.waves.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.waves.currentIndexChanged.connect(self.refresh)
        r.addWidget(self.waves,1)
        self.export=action(r,"导出 Excel",self.write)
        self.stats=QLabel()
        self.stats.setTextFormat(Qt.PlainText)
        self.stats.setWordWrap(True)
        self.stats.setStyleSheet("color:#06776B;font-weight:600")
        v.addWidget(self.stats)
        self.list=grid(v,["店铺","商品","规格","包","数量","货号"])
        self.list.cellClicked.connect(self.trace)
        self.list.cellActivated.connect(self.trace)
        self.sources=QComboBox()
        self.sources.activated.connect(self.from_source)
        self.sources.hide()
        v.addWidget(self.sources)
        self.ai_bar=QWidget()
        r=QHBoxLayout(self.ai_bar)
        r.setContentsMargins(0,0,0,0)
        r.setSpacing(3)
        self.grant=QCheckBox("授权本次会话上传商品裁片" if runtime.formal() else "本次演练 · 模型替身")
        self.grant.toggled.connect(self.consent)
        r.addWidget(self.grant)
        self.read=action(r,"AI 补漏",self.supplement)
        self.cfg=action(r,"设置",lambda:self.w.open_recognition(self.w))
        self.cfg.setVisible(runtime.formal())
        v.addWidget(self.ai_bar)
        self.auto=QCheckBox("授权后自动补新单")
        self.auto.setVisible(runtime.formal())
        v.addWidget(self.auto)
        self.note=QLabel("仅本机 · 选择商品可查原单")
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        v.addWidget(self.note)

    def build_review(self):
        self.review,v=self.pane()
        self.hint=QLabel()
        self.hint.setWordWrap(True)
        v.addWidget(self.hint)
        self.checks=grid(v,["运单","处理","来源 / 原因"])
        self.proceed=action(v,"按本次选择打印",lambda:self.print_flow.send(True),True)

    def open(self,widget,title,back=False):
        if widget is not self.review and self.print_flow.snapshot is not None:
            self.print_flow.invalidate()
        if self.isHidden():
            self.saved_x=self.w.table_view.horizontalScrollBar().value()
        if not self.w.detail_drawer.isHidden():
            self.w.set_drawer_visible(False,user_action=False)
        if widget is not self.image:
            self.release_original()
            self.w.split.expanded = False
        self.setMinimumWidth(306 if widget is self.image or self.w.width() < 840 else 364)
        self.back.setVisible(back)
        self.stack.setCurrentWidget(widget)
        self.title.setText(title)
        self.title.setToolTip(title)
        self.show()
        self.w.split.place()

    def adapt(self):
        w=self.w
        target=306 if self.stack.currentWidget() is self.image or w.width() < 840 else 364
        if self.minimumWidth()!=target:
            self.setMinimumWidth(target)
        left=w.split.queue.width()
        compact_sort=left<810 and (not self.isHidden() or not w.detail_drawer.isHidden())
        if compact_sort and not hasattr(self,"saved_columns"):
            self.saved_columns=w.table_view.export_column_config()
            w.table_view.expanded_widths=self.saved_columns.widths
            from .table_model import (COL_THREE_SEG,COL_REGION,COL_SOURCE,COL_REMARK,
                COL_SELECT,COL_CARRIER,COL_TRACKING,COL_PRODUCTS,COL_AI,COL_STATUS)
            sizes={COL_SELECT:64,COL_CARRIER:52,COL_TRACKING:150,COL_PRODUCTS:100,COL_AI:69,COL_STATUS:68}
            for col,width in sizes.items():
                w.table_view.setColumnWidth(col,width)
            for col in (COL_THREE_SEG,COL_REGION,COL_REMARK,COL_SOURCE):
                w.table_view.set_column_visible(col,False,emit_change=False)
        elif not compact_sort and hasattr(self,"saved_columns"):
            w.table_view.apply_column_config(self.saved_columns)
            del self.saved_columns,w.table_view.expanded_widths
        w.fit_queue_controls(left)

    def release_original(self):
        # Invalidate late renders, then discard both copies and any edit controls.
        self.pid=self.job=""
        self.request=self.source=self.main_source=None
        self.entry=self.entry_version=self.ver=self.history=self.amendment=None
        self.pages=[]
        self.values=[]
        self.can_fix=False
        self.view.clear_page()
        self.edit_box.hide()
        self.items.clear()
        self.origin.clear()
        for box in [*self.inputs,self.book_sku,self.book_unit]:
            box.setText("")
        self.edit_sent.hide()
        self.message.clear()
        self.title.clear()
        self.title.setToolTip("")

    def dismiss(self):
        if self.isHidden():
            return
        self.hide()
        if hasattr(self,'assistant'):
            self.assistant.cancel.set()
            self.assistant.clear_ref()
        if self.print_flow.snapshot is not None:
            self.print_flow.invalidate()
        self.w.split.place()
        self.release_original()
        self.w.table_view.setFocus()
        self.w.table_view.horizontalScrollBar().setValue(getattr(self,"saved_x",0))

    def original(self,pid,back=False,ledger=False,entry=None):
        self.read_y=0
        if hasattr(self.w,"reader"):self.w.reader.box.hide()
        r=self.w.table_model.get_record(pid)
        archived=False
        if not r and (back or ledger):
            p=self.db.get_page(pid)
            if p:
                r=self.db._row_to_waybill_record(p)
                archived=True
        if not r:
            self.note.setText("该页已归档且没有可用原件")
            return
        self.pid=pid
        self.source=deepcopy(r)
        self.job=""
        self.edit_box.hide()
        self.view.clear_page()
        self.message.setText("正在读取原件…")
        name=r.tracking_no or original_caption(pid,r.page_index)
        if back:
            if not self.w.table_view.select_page_id(pid,scroll=True):
                self.w.table_view.clearSelection()
                self.w.table_view.setCurrentIndex(QModelIndex())
                name=("历史 · " if self.report["run"] else "筛选外 · ")+name
            elif self.report["run"]:
                name="历史 · "+name
        self.open(self.image,name,back)
        self.history=self.report if back and self.report["run"] else None
        self.book_notice=""
        self.entry=None
        formal_history=self.history is not None and not self.history["trial"]
        if formal_history and archived:
            from .. import book
            entry=next((item for item in book.snapshot(self.db) if item["pid"]==pid
                        and item["run"]==self.history["run"] and not item["issue"]),None)
        if entry and archived:
            from ..book_local import source
            try:
                _,self.entry_version=source(self.db,entry,registered=bool(entry["sent"]),for_edit=True)
                self.entry=entry
                if entry.get("quantity_issue"):
                    self.book_notice="旧单未计数量 · 核对原件后整单更正"
                elif entry["sent"]:
                    self.book_notice=f"已发 {entry['sent']} · 更正仅影响原日明细，不重打"
            except ValueError as exc:
                self.book_notice=str(exc)
        self.amendment=queue.live_notes(self.db,self.history).get(pid) if self.history and not formal_history else None
        self.edit_sent.setVisible(bool(self.entry and self.entry["sent"]))
        self.fix.setText(("印后更正" if self.entry["goods"] or self.history else "补录商品") if self.entry
                         else "印后更正" if self.history else "改商品")
        if self.entry and self.entry.get("quantity_issue"):
            self.fix.setText("整单核正")
        self.fix.setVisible(bool(self.entry and not self.entry["sent"]) or (not formal_history and not (self.history and r.manual_verified) and not r.is_duplicate and not r.is_multi_piece and not r.erp_product)
            and ((not archived and not ledger and not self.history and not r.needs_review and not getattr(r,"_trial","")
                  and bool(self.db.pending_document_page(pid))) or (self.history is not None and
                  any(p["pid"]==pid and p.get("seq") and p.get("reason")!="补打不新增备货"
                      and p.get("status") in ("已提交","人工确认","模拟") and not p.get("lock")
                      and len(p.get("goods",()))<=1 for p in self.history["pages"]+self.history["excluded"]))))
        from ..detail_links import members
        self.main_source=deepcopy(r)
        self.can_fix=not self.fix.isHidden()
        self.pages=members(self.db,pid) if r.detail.get("pages") else []
        self.link_bar.setVisible(bool(self.pages))
        self.split_sheet.setVisible(not archived and not self.history and r.batch_state=="pending")
        self.origin.blockSignals(True)
        self.origin.clear()
        self.origin.addItem(f"主面单 · 原页 {r.page_index}")
        for i,page in enumerate(self.pages,1):
            kind="同作业" if page.file_sha256==r.file_sha256 else "另作业"
            self.origin.addItem(f"详单 {i}/{len(self.pages)} · {kind} P{page.page_index}")
            self.origin.setItemData(i,f"{kind} · 原件 {page.file_sha256[:8]} · 第 {page.page_index} 页",Qt.ToolTipRole)
        self.origin.blockSignals(False)
        self.print_sheet.setEnabled(runtime.formal() and not self.attachment_job)
        self.request=(self.source,self.view.target())
        if self.book_notice:self.message.setText(self.book_notice)
        self.render_next()

    def open_link(self,index):
        if index<0 or index>len(self.pages): return
        self.source=deepcopy(self.pages[index-1] if index else self.main_source)
        self.fix.setVisible(not index and self.can_fix)
        self.edit_box.hide()
        self.job=""
        self.view.clear_page()
        self.message.setText("正在核对关联原件…")
        self.request=(self.source,self.view.target())
        self.render_next()

    def detach(self):
        from ..detail_links import separate
        if self.print_flow.locked or self.attachment_job: return
        pid=self.pid
        pages=[r.page_id for r in self.pages]
        if not confirm_action(self,"拆分商品详单",
                "恢复独立待核页并停止自动合并？人工修订保留，自动补入的商品还原。","确认拆分"):
            return
        try:
            self.w.refresh_links(separate(self.db,pid,pages))
            self.w.toast.success("已恢复独立待核页，未改变打印记录")
        except Exception:
            self.w.toast.warning("已锁定或原件变化，未拆分")

    def print_attachment(self):
        from .. import detail_links,xps_print
        runtime.require_formal()
        printer=self.w.cb_printer.currentText().strip()
        if self.attachment_job or self.print_flow.locked: return
        pid=self.pid
        ids=[r.page_id for r in self.pages]
        if not printer or not ids:
            self.w.toast.warning("请选择目标打印机并打开已合并的原件")
            return
        if not confirm_action(self,"仅打印商品详单",
                f"向 {printer} 单独发送尾号 {self.main_source.tracking_no[-4:]} 的 {len(ids)} 页详单一份？不重打主面单，不计发货数。",
                "仅打印详单"):
            return
        if printer!=self.w.cb_printer.currentText().strip() or pid!=self.pid or not self.w._preflight_physical_printer(printer):
            return
        def work():
            output=detail_links.bundle(self.db,pid,ids)
            self.db.add_operation_log("detail",item_count=0,status="requested",summary=f"用户单独请求打印详单 {len(ids)} 页，未重打主面单")
            result=xps_print.print_xps_bytes(output,printer,job_name="顺单 · 单独商品详单")
            ok=bool(result.get("ok"))
            self.db.add_operation_log("detail",item_count=0,status="submitted" if ok else "unknown",
                summary="详单已提交" if ok else "详单未确认，请核对设备")
            return ok
        self.print_sheet.setEnabled(False)
        self.attachment_job=self.w.async_jobs.submit_dispatch(work)

    def sharpen(self, width):
        if self.pid and self.source.source_format=="XPS" and self.view.isVisible():
            self.request=(self.source,width)
            self.render_next()

    def render_next(self):
        if self.busy or not self.request:
            return
        (target,width),self.request=self.request,None
        self.pending_width=width
        self.job=self.busy=self.w.async_jobs.submit_dispatch(lambda:render(target,width))

    def done(self,jid,kind,data):
        if jid==self.attachment_job:
            self.attachment_job=""
            self.print_sheet.setEnabled(runtime.formal())
            if data: self.w.toast.success("仅详单已提交，未重复发货")
            else: self.w.toast.warning("详单未确认，请检查原件和设备，未自动重试")
            return
        if jid!=self.busy:
            return
        self.busy=""
        if jid==self.job and self.pid and not self.isHidden() and self.stack.currentWidget() is self.image:
            pm=QPixmap()
            rec=self.w.table_model.get_record(self.pid)
            if self.source.page_id!=self.pid:
                from ..detail_links import members
                rec=next((r for r in members(self.db,self.pid) if r.page_id==self.source.page_id),None)
                if not rec: data=b""
            if rec and (rec.file_sha256,rec.page_index,rec.source_path)!=(self.source.file_sha256,
                    self.source.page_index,self.source.source_path):
                data=b""
            if data and pm.loadFromData(data):
                first=self.view.item is None
                self.view.display(pm,self.pending_width)
                if first:
                    if getattr(self,"read_y",0):
                        self.view.fit_width()
                        self.view.centerOn(pm.width()/2,pm.height()*self.read_y/1000)
                    caption = "滚轮缩放 · 拖动平移 · 双击大图"
                    if self.pages:
                        caption = self.origin.currentText()+" · "+self.source.file_sha256[:8]
                    elif "等待详单" in self.source.product_issue:
                        caption = "等待同号详单 · 主面单可照常打印"
                    # A first preview may finish after the operator has started editing.
                    if self.source.detail_warning or not (self.entry and self.edit_box.isVisible()):
                        self.message.setText(self.source.detail_warning or caption)
                    if self.amendment:
                        n=self.amendment
                        self.message.setText(f"印后更正 · {n['name']} {n['spec']} × {n['qty']}，印时记录不变")
            else:
                self.view.clear_page()
                self.message.setText("原件缺失、已变或格式不能完整预览")
            if self.book_notice and self.view.item is not None and not self.edit_box.isVisible():
                self.message.setText(self.book_notice)
        self.render_next()

    def failed(self,jid,kind,error):
        if jid==self.busy or jid==self.attachment_job:
            self.done(jid,kind,b"")

    def edit(self):
        if not self.pid or self.pid!=self.source.page_id:return
        if self.w.reader.box.isVisible() and not self.w.reader.focus_page(self.pid):
            self.edit_box.hide()
            self.message.setText("当前筛选外，请切回原件所在范围后修改")
            return
        if self.edit_box.isVisible():
            self.edit_box.hide()
            self.message.setText(self.book_notice or "已取消本行修改")
            return
        if self.entry and self.entry.get("quantity_issue"):
            from .legacy_quantities import correct_book
            correct_book(self)
            return
        if not self.entry and self.source.quantity_issue:
            self.message.setText("旧单数量待核，请在排单行右键「人工核正字段」整单核对")
            return
        self.ver=self.db.pending_document_page(self.pid)
        self.values=self.source.items or [ProductItem()]
        if self.entry:
            book=self.w.book
            if book.scan_stop and book.manual and self.entry["aid"] in book.scan_pages:
                book.scan_stop.set()
            self.values=[ProductItem(name=x["name"],sku=x.get("sku",""),unit=x.get("unit") or "件",
                         specification=x.get("spec",""),quantity=x["qty"]) for x in self.entry["goods"]] or [ProductItem(unit="件")]
        if self.amendment:
            n=self.amendment
            self.values=[ProductItem(name=n["name"],specification=n["spec"],quantity=n["qty"])]
        self.items.clear()
        self.items.setEnabled(True)
        self.book_fields.setVisible(bool(self.entry))
        self.add_goods.setVisible(bool(self.entry and self.entry["goods"]))
        self.add_goods.setEnabled(True)
        self.items.addItems([" ".join(filter(None,(x.name or "待补",x.sku,x.specification))) for x in self.values])
        self.items.setVisible(len(self.values)>1 or bool(self.entry and self.entry["goods"]))
        if self.entry:
            self.message.setText("每次保存一行。漏款点新增商品，保留已有行。" if self.entry["goods"]
                                 else "先保存第一行，再从更正里新增商品。")
        self.fill(0)
        self.edit_box.show()
        self.inputs[0].setFocus()

    def fill(self,i):
        if i<0:
            return
        x=self.values[i]
        self.sku_confirmed=False
        self.book_sku.setText(x.sku)
        self.book_unit.setText(x.unit or "件")
        for box,s in zip(self.inputs,[x.name,x.specification,str(x.quantity or "")]):
            box.setText(s)

    def dirty(self):
        if self.entry:
            self.items.setEnabled(False)
            self.add_goods.setEnabled(False)
            self.message.setText("请先保存本行，或再点更正按钮取消修改")

    def renamed(self):
        if self.entry:
            self.sku_confirmed=False

    def confirm_sku(self):
        self.sku_confirmed=True

    def new_item(self):
        if not self.entry or not self.entry["goods"] or len(self.values)!=len(self.entry["goods"]):
            return
        self.values.append(ProductItem(unit="件"))
        self.items.addItem("新增商品 · 原有行保留")
        self.items.setCurrentIndex(len(self.values)-1)
        self.dirty()
        self.book_sku.setFocus()

    def commit(self):
        if not self.pid:return
        try:
            from ..page_evidence import inspect
            if self.entry:
                from .. import book_local
                entry=self.entry
                version=self.entry_version
                index=self.items.currentIndex()
                fields=tuple(x.text().strip() for x in [*self.inputs,self.book_sku,self.book_unit])
                registered=bool(entry["sent"])
                confirmed=self.sku_confirmed
                if registered:
                    prompt=(f"运单 {entry['tracking']}，发货时间 {entry['sent']}。\n"
                            f"本行改为 {fields[3]} {fields[0]} {fields[1]} ×{fields[2]}{fields[4]}。\n"
                            "将更新原发货日汇总并留痕，不改变登记时间，不打印。确认保存？")
                    if not confirm_action(self,"更正已发明细",prompt,"确认更正"):
                        return
                    if self.entry is not entry or not self.edit_box.isVisible():
                        raise ValueError("已切换原件，请重新核对")
                book_local.correct(self.db,entry,version,index,fields,registered=registered,
                                   append=bool(entry["goods"] and index==len(entry["goods"])),
                                   sku_confirmed=confirmed)
                self.edit_box.hide()
                run=entry["run"]
                if self.history:
                    from .. import book
                    self.entry=next(r for r in book.snapshot(self.db) if r["aid"]==entry["aid"])
                    self.message.setText("已保存印后明细，返回批次查看。印时记录不变")
                    return
                self.w.switch_page(2)
                if registered:self.w.book.refresh()
                else:self.w.book.focus_run(run)
                self.w.lbl_status_left.setText("已保存印后明细，印时记录不变")
                self.dismiss()
                return
            if self.history:
                fields=tuple(x.text().strip() for x in self.inputs)
                queue.annotate(self.db,self.history,self.source,fields,self.amendment)
                self.amendment=queue.live_notes(self.db,self.history).get(self.pid)
                self.edit_box.hide()
                self.message.setText("已保存印后更正 · 印时记录不变，导出单独列示")
                return
            if self.print_flow.locked or getattr(self.source,"_trial",""):
                raise ValueError("打印期间或已模拟的原件不能改动")
            rec,_=review_edit.Corrections(self.db).save(self.ver,inspect(self.source),"商品","",
                self.items.currentIndex(),self.w.records,learn=True,product=tuple(x.text().strip() for x in self.inputs))
            rec.selected=self.w.table_model.get_record(self.pid).selected
            self.w.table_model.update_record_in_place(rec)
            self.source=deepcopy(rec)
            self.main_source=deepcopy(rec)
            self.edit_box.hide()
            self.message.setText("商品已保存，原件不变")
            self.w.reader.corrected(rec)
        except Exception as exc:
            self.message.setText(str(exc)[:60])

    def batch(self):
        prev=self.waves.currentData()
        self.open(self.goods,"批次商品")
        self.pid=self.job=""
        self.view.clear_page()
        self.waves.blockSignals(True)
        self.waves.clear()
        self.waves.addItem("当前队列 · 全部待打","")
        _,names=queue.current_report(self.w)
        for group,name in names.items():
            self.waves.addItem("当前 · "+name,group)
        for run,stamp in manifest.recent(self.db):
            self.waves.addItem("历史 · "+stamp[5:]+" "+run[-5:],"run:"+run)
        self.waves.setCurrentIndex(max(0,self.waves.findData(prev)))
        self.waves.blockSignals(False)
        self.refresh()

    def refresh(self,*args):
        self.sources.hide()
        self.list.setRowCount(0)
        self.refs=[]
        scope=self.waves.currentData() or ""
        self.export.setEnabled(False)
        self.ai_bar.setVisible(not scope.startswith("run:"))
        try:
            doc=self.report=(manifest.current(self.db,manifest.load(self.db,scope[4:])) if scope.startswith("run:")
                             else queue.current_report(self.w,scope)[0])
            self.stats.setText(f"{doc['title']}   {len(doc['pages'])} 包   {quantities.text(quantities.grouped(doc),'—')}   未计 {len(doc['excluded'])} 张")
            ids={p["seq"]:p["pid"] for p in doc["pages"]}
            for g in doc["groups"]:
                add(self.list,[g["shop"] or "未标",g["name"],g["spec"],len(g["positions"]),
                               str(g["units"])+(g.get("unit") or "件"),g.get("sku","")])
                self.refs.append([ids[i] for i in g["positions"]])
            for p in doc["excluded"]:
                reprint=p["reason"]=="补打不新增备货"
                label="补打" if reprint else "未计" if doc["run"] else "商品待补"
                add(self.list,[p["shop"] or "未标",label,"不加件" if reprint else p["reason"][:10],"—","—",""])
                self.refs.append([p["pid"]])
                self.list.item(self.list.rowCount()-1,2).setToolTip(p["reason"])
            if doc["run"] and doc["trial"]:
                amendments=queue.live_notes(self.db,doc)
                if amendments:
                    self.stats.setText(f"印时 {len(doc['pages'])} 包 {quantities.text(quantities.grouped(doc),'—')} · 另有更正 {len(amendments)} 张")
                    for pid,n in amendments.items():
                        add(self.list,["印后更正",n["name"],n["spec"],"—",n["qty"],""])
                        self.refs.append([pid])
            self.export.setEnabled(True)
            if "original_units" in doc:
                self.note.setText(f"发货簿当前明细 · 印时 {quantities.text(doc['original_amounts'],'—')}，印时记录不变")
            else:
                self.note.setText("按打印时快照 · 选择商品查原单" if doc["run"] else "选择商品查原单 · 重复、补打不加件")
        except Exception as exc:
            self.stats.setText("无法核对该批")
            self.note.setText(str(exc)[:60])

    def trace(self,i,*_):
        ids=self.refs[i]
        if len(ids)==1:
            return self.original(ids[0],True)
        self.sources.clear()
        self.sources.addItem("选择原单…","")
        for pid in ids:
            r=self.w.table_model.get_record(pid)
            self.sources.addItem(r.tracking_no if r else "原页 "+pid[:10],pid)
        self.sources.show()
        self.sources.setFocus()

    def from_source(self,i):
        if i:
            self.original(self.sources.itemData(i),True)

    def write(self):
        try:
            path=self.w.dirs["exports"]/("批次商品-"+datetime.now().strftime("%m%d-%H%M%S")+"-"+uuid4().hex[:4]+".xlsx")
            if self.report["run"]:
                manifest.export(self.db,self.report,path)
            else:
                from ..dispatch import _workbook,_save_book
                latest,_=queue.current_report(self.w,self.waves.currentData())
                if any(latest[k]!=self.report[k] for k in ("groups","pages","excluded")):
                    raise ValueError("队列已变，请重开批次")
                book,sheet,append=_workbook()
                counts=quantities.grouped(latest)
                show_unit=not quantities.standard(counts)
                table=sheet("待打商品",["平台","店铺","商品","规格","编码","包数",
                                     "数量" if show_unit else "件数","队列序号"]+(["单位"] if show_unit else []))
                for g in latest["groups"]:
                    append(table,[g["platform"],g["shop"],g["name"],g["spec"],g["sku"],len(g["positions"]),
                                  g["units"],"、".join(map(str,g["positions"]))]+([g.get("unit") or "件"] if show_unit else []))
                missing=sheet("未计",["原批","店铺","序号","原因"])
                for p in latest["excluded"]:
                    append(missing,[p["wave"],p["shop"],p["seq"],p["reason"]])
                if show_unit:
                    split=sheet("分单位数量",["单位","备货数量"])
                    for unit,n in counts.items():append(split,[unit,n])
                _save_book(book,runtime.local(path))
            self.last_export=path
            self.note.setText("已导出到 exports · "+path.name)
            self.w.lbl_status_left.setText(str(path))
        except Exception as exc:
            self.note.setText(str(exc)[:64])

    def consent(self,enabled):
        self.ai.authorize(enabled)

    def supplement(self):
        self.ai.start()
