"""Inline utilities for the existing queue. Every reference uses the full immutable page id."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, QModelIndex
from PySide6.QtGui import QPixmap,QPainter,QShortcut,QKeySequence
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QLabel, QPushButton, QComboBox,
    QGraphicsView, QGraphicsScene, QTableWidget,QTableWidgetItem,QHeaderView,
    QAbstractItemView, QLineEdit, QSizePolicy, QStackedWidget,QCheckBox)
from .. import desk_queue as queue, runtime, manifest, review_edit
from ..history_db import compute_file_sha256
from ..models import ProductItem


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


class Original(QGraphicsView):
    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setMinimumSize(130,70)
        self.setDragMode(self.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorUnderMouse)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setAccessibleName("完整原件，滚轮缩放，拖动平移")
        self.full=True

    def fit(self):
        self.full=True
        if self.scene().items():
            self.fitInView(self.sceneRect(),Qt.AspectRatioMode.KeepAspectRatio)

    def zoom(self,k):
        self.full=False
        if .055<self.transform().m11()*k<6:
            self.scale(k,k)

    def wheelEvent(self,e):
        self.zoom(1.22 if e.angleDelta().y()>0 else 1/1.22)
        e.accept()

    def resizeEvent(self,e):
        super().resizeEvent(e)
        if self.full:
            self.fit()


def render(r):
    path=runtime.local(Path(r.source_path))
    if not path.is_file() or compute_file_sha256(path)!=r.file_sha256:
        return b""
    if r.source_format=="XPS":
        from ..preview_worker import get_default_preview_worker
        out=get_default_preview_worker().render_file_page(path,r.page_index,page_id=r.page_id,
            dpi=300,max_width=1440,trim_margins=False,timeout_sec=15)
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
        self.setFixedWidth(390)
        self.setSizePolicy(QSizePolicy.Policy.Fixed,QSizePolicy.Policy.Ignored)
        root=QVBoxLayout(self)
        root.setContentsMargins(9,6,9,7)
        root.setSpacing(5)
        line=row(root)
        self.title=QLabel()
        self.title.setProperty("role","section-title")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setMinimumWidth(40)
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
        r=row(v)
        self.less=action(r,"－",lambda:self.view.zoom(.8))
        self.more=action(r,"＋",lambda:self.view.zoom(1.25))
        self.fit=action(r,"适配",lambda:self.view.fit())
        self.fix=action(r,"改商品",self.edit)
        self.view=Original()
        v.addWidget(self.view,1)
        self.edit_box=QWidget()
        f=QVBoxLayout(self.edit_box)
        f.setContentsMargins(0,0,0,0)
        f.setSpacing(4)
        self.items=QComboBox()
        self.items.currentIndexChanged.connect(self.fill)
        f.addWidget(self.items)
        fields=row(f)
        self.inputs=[]
        for hint,n in (("品名",3),("规格",2),("件数",1)):
            inp=QLineEdit()
            inp.setPlaceholderText(hint)
            inp.setAccessibleName(hint)
            inp.setMinimumWidth(36)
            fields.addWidget(inp,n)
            self.inputs.append(inp)
        self.save=action(fields,"保存",self.commit,True)
        v.addWidget(self.edit_box)
        self.edit_box.hide()
        self.message=QLabel()
        self.message.setWordWrap(True)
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
        self.stats.setStyleSheet("color:#06776B;font-weight:600")
        v.addWidget(self.stats)
        self.list=grid(v,["店铺","商品","规格","包","件"])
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
        self.w.set_drawer_visible(False,user_action=False)

        self.back.setVisible(back)
        self.stack.setCurrentWidget(widget)
        self.title.setText(title)
        self.title.setToolTip(title)
        self.show()
        self.adapt()

    def adapt(self):
        w=self.w
        self.setFixedWidth(max(338,min(453,int(w.width()*.325))))
        tight=not self.isHidden() and w.width()<1320
        small=not self.isHidden() and w.width()<1180
        compact_sort=not self.isHidden() and w.width()<1460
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
        for x in (w.btn_proof,w.btn_dispatch,w.list_label,w.btn_group_carrier):
            x.setVisible(not small)
        w.btn_toggle_drawer.setVisible(not small)
        w.cb_rules.setVisible(not small)
        w.summary.setVisible(not small)
        w.intro.setVisible(not small)
        for x in w.workbench_export_rule_buttons:
            x.setVisible(not tight)
        if not w.workbench_export_rule_buttons: w.btn_export_xlsx.setVisible(not tight)

    def dismiss(self):
        if self.isHidden():
            return
        self.hide()
        if hasattr(self,'assistant'):
            self.assistant.cancel.set()
            self.assistant.clear_ref()
        if self.print_flow.snapshot is not None:
            self.print_flow.invalidate()
        self.adapt()
        self.job=self.pid=""
        self.request=None
        self.view.scene().clear()
        self.w.table_view.setFocus()
        self.w.table_view.horizontalScrollBar().setValue(getattr(self,"saved_x",0))

    def original(self,pid,back=False,ledger=False):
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
        self.view.scene().clear()
        self.message.setText("正在读取原件…")
        name=r.tracking_no or f"原件 {pid[3:9]} · 第 {r.page_index} 页"
        if back:
            if not self.w.table_view.select_page_id(pid,scroll=True):
                self.w.table_view.clearSelection()
                self.w.table_view.setCurrentIndex(QModelIndex())
                name=("历史 · " if self.report["run"] else "筛选外 · ")+name
            elif self.report["run"]:
                name="历史 · "+name
        self.open(self.image,name,back)
        self.history=self.report if back and self.report["run"] else None
        self.amendment=queue.live_notes(self.db,self.history).get(pid) if self.history else None
        self.fix.setText("印后更正" if self.history else "改商品")
        self.fix.setVisible((not r.is_duplicate and not r.is_multi_piece and not r.erp_product)
            and ((not archived and not self.history and not r.needs_review and not getattr(r,"_trial","")
                  and bool(self.db.pending_document_page(pid))) or (self.history is not None and
                  any(p["pid"]==pid and p.get("seq") and p.get("reason")!="补打不新增备货"
                      and p.get("status") in ("已提交","人工确认","模拟") and not p.get("lock")
                      and len(p.get("goods",()))<=1 for p in self.history["pages"]+self.history["excluded"]))))
        self.request=self.source
        self.render_next()

    def render_next(self):
        if self.busy or not self.request:
            return
        target,self.request=self.request,None
        self.job=self.busy=self.w.async_jobs.submit_dispatch(lambda:render(target))

    def done(self,jid,kind,data):
        if jid!=self.busy:
            return
        self.busy=""
        if jid==self.job and self.pid and not self.isHidden():
            pm=QPixmap()
            self.view.scene().clear()
            rec=self.w.table_model.get_record(self.pid)
            if rec and (rec.file_sha256,rec.page_index,rec.source_path)!=(self.source.file_sha256,
                    self.source.page_index,self.source.source_path):
                data=b""
            if data and pm.loadFromData(data):
                self.view.scene().addPixmap(pm)
                self.view.setSceneRect(self.view.scene().itemsBoundingRect())
                self.view.fit()
                if getattr(self,"read_y",0):
                    self.view.zoom(min(4,self.view.viewport().width()/max(1,pm.width()*self.view.transform().m11())*.97))
                    self.view.centerOn(pm.width()/2,pm.height()*self.read_y/1000)
                self.message.setText("原件 · 滚轮缩放，适配看全图")
                if self.amendment:
                    n=self.amendment
                    self.message.setText(f"印后更正 · {n['name']} {n['spec']} × {n['qty']}，印时记录不变")
            else:
                self.message.setText("原件缺失、已变或格式不能完整预览")
        self.render_next()

    def failed(self,jid,kind,error):
        if jid==self.busy:
            self.done(jid,kind,b"")

    def edit(self):
        if self.w.reader.box.isVisible() and not self.w.reader.focus_page(self.pid):
            self.edit_box.hide()
            self.message.setText("当前筛选外，请切回原件所在范围后修改")
            return
        if self.edit_box.isVisible():
            self.edit_box.hide()
            return
        self.ver=self.db.pending_document_page(self.pid)
        self.values=self.source.items or [ProductItem()]
        if self.amendment:
            n=self.amendment
            self.values=[ProductItem(name=n["name"],specification=n["spec"],quantity=n["qty"])]
        self.items.clear()
        self.items.addItems([x.name or "待补" for x in self.values])
        self.items.setVisible(len(self.values)>1)
        self.fill(0)
        self.edit_box.show()
        self.inputs[0].setFocus()

    def fill(self,i):
        if i<0:
            return
        x=self.values[i]
        for box,s in zip(self.inputs,[x.name,x.specification,str(x.quantity or "")]):
            box.setText(s)

    def commit(self):
        try:
            from ..page_evidence import inspect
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
            self.edit_box.hide()
            self.message.setText("商品已保存，原件不变")
            self.w.reader.corrected(rec)
        except Exception as exc:
            self.message.setText(str(exc)[:60])

    def batch(self):
        prev=self.waves.currentData()
        self.open(self.goods,"批次商品")
        self.pid=self.job=""
        self.view.scene().clear()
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
            doc=self.report=(manifest.load(self.db,scope[4:]) if scope.startswith("run:")
                             else queue.current_report(self.w,scope)[0])
            self.stats.setText(f"{doc['title']}   {len(doc['pages'])} 包   {doc['units']} 件   未计 {len(doc['excluded'])} 张")
            ids={p["seq"]:p["pid"] for p in doc["pages"]}
            for g in doc["groups"]:
                add(self.list,[g["shop"] or "未标",g["name"],g["spec"],len(g["positions"]),g["units"]])
                self.refs.append([ids[i] for i in g["positions"]])
            for p in doc["excluded"]:
                reprint=p["reason"]=="补打不新增备货"
                label="补打" if reprint else "未计" if doc["run"] else "商品待补"
                add(self.list,[p["shop"] or "未标",label,"不加件" if reprint else p["reason"][:10],"—","—"])
                self.refs.append([p["pid"]])
                self.list.item(self.list.rowCount()-1,2).setToolTip(p["reason"])
            if doc["run"]:
                amendments=queue.live_notes(self.db,doc)
                if amendments:
                    self.stats.setText(f"印时 {len(doc['pages'])} 包 {doc['units']} 件 · 另有更正 {len(amendments)} 张")
                    for pid,n in amendments.items():
                        add(self.list,["印后更正",n["name"],n["spec"],"—",n["qty"]])
                        self.refs.append([pid])
            self.export.setEnabled(True)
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
                table=sheet("待打商品",["平台","店铺","商品","规格","编码","包数","件数","队列序号"])
                for g in latest["groups"]:
                    append(table,[g["platform"],g["shop"],g["name"],g["spec"],g["sku"],len(g["positions"]),
                                  g["units"],"、".join(map(str,g["positions"]))])
                missing=sheet("未计",["原批","店铺","序号","原因"])
                for p in latest["excluded"]:
                    append(missing,[p["wave"],p["shop"],p["seq"],p["reason"]])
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
