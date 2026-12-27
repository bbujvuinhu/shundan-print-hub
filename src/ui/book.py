"""The date panel lives in the existing print ledger navigation slot."""
from datetime import datetime
from PySide6.QtCore import QAbstractTableModel,QDate,QModelIndex,Qt,QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView,QComboBox,QDateEdit,QFrame,QHeaderView,
    QLabel,QLineEdit,QStackedWidget,QTableView,QVBoxLayout,QWidget,QSizePolicy)
from .. import book, runtime, book_local, book_scan, quantities
from threading import Event
from ..models import original_caption
from .queue_side import action,row


def caption(text,role="secondary"):
    b=QLabel(text)
    b.setTextFormat(Qt.PlainText)
    b.setProperty("role",role)
    return b


class Lines(QAbstractTableModel):
    labels=("首打时间","店铺","快递","运单号","商品 / 规格","件数","补打","状态","发货时间","批次")
    quantity_label="件数"
    quantity_width=50
    def __init__(self,parent):
        super().__init__(parent)
        self.data_rows=[]

    def rowCount(self,p=QModelIndex()):return 0 if p.isValid() else len(self.data_rows)
    def columnCount(self,p=QModelIndex()):return len(self.labels)
    def headerData(self,i,d,role):
        if d==Qt.Horizontal:
            if role==Qt.DisplayRole:return self.quantity_label if i==5 else self.labels[i]
            if role==Qt.TextAlignmentRole:return int(Qt.AlignVCenter|(Qt.AlignRight if i in (5,6) else Qt.AlignLeft))

    def data(self,index,role):
        if not index.isValid():return
        j=index.column()
        r=self.data_rows[index.row()]
        if role in (Qt.DisplayRole,Qt.ToolTipRole):
            if j==4 and r.get("quantity_issue"):
                return r["quantity_issue"] if role==Qt.ToolTipRole else "旧单数量待核 · 看原件更正"
            if j==5:
                if not r["qty"]:return "—"
                if self.quantity_label=="件数":return str(r["qty"])
                return quantities.text(quantities.goods(r["goods"]))
            return (r["at"][5:] or "—",r["shop"] or "—",r["carrier"] or "—",r["tracking"] or original_caption(r["pid"],r.get("page")),
                    book.detail(r["goods"]),None,str(r["count"] or "—"),r["state"],
                    r["sent"][5:] or "—",r["wave"] or r["run"])[j]
        if role==Qt.TextAlignmentRole:return int(Qt.AlignVCenter|(Qt.AlignRight if j in (5,6) else Qt.AlignLeft))
        if role==Qt.ForegroundRole:
            if j==4 and not r["goods"]:return QColor("#AA5009")
            if j==7:return QColor("#AA5009" if r["issue"] else "#057A72" if r["sent"] else "#192B43")


class Book(QWidget):
    def __init__(self,w):
        super().__init__()
        self.w=w
        self.db=w.history_db
        self.rows=[]
        self.cached=[]
        self.last_export=None
        self.run=""
        self.unfinished=set()
        v=QVBoxLayout(self)
        v.setContentsMargins(16,12,16,12)
        v.setSpacing(9)
        h=row(v)
        h.addWidget(caption("发货簿","view-title"))
        self.tip=caption("演练簿 · 不出纸，不联网" if not runtime.formal() else "提交记录不证明出纸 · 发货单独登记")
        h.addWidget(self.tip)
        h.addStretch()
        if not runtime.formal():
            self.demo=action(h,"试用跨日样例",self.seed)
        self.supplement=action(h,"补识别本批",self.scan_batch)
        self.supplement.hide()
        self.supplement.setToolTip("本机读取本批待发空明细原件，保留已发、人工值和不可核实的页。全簿中先选一行指定批次。")
        self.scan_stop=None
        self.scan_job=""
        self.scan_run=""
        self.scan_pages=[]
        self.scan_count=self.scan_errors=self.scan_added=0
        self.closing=False
        self.paused=book_scan.paused(self.db)
        self.w.async_jobs.job_finished.connect(self.scan_result)
        self.w.async_jobs.job_failed.connect(self.scan_result)
        self.idle=QTimer(self,singleShot=True)
        self.idle.timeout.connect(self.scan_next)
        self.idle.start(1400)
        self.retry=action(h,"重试入簿",self.retry_book)
        self.retry.setToolTip("只校验已保存的打印回执和归档，不会提交任何打印")
        self.retry.hide()
        self.back=action(h,"返回待处理",self.resume,True)
        self.legacy=action(h,"历史归档",self.toggle)
        self.stack=QStackedWidget()
        v.addWidget(self.stack,1)
        pane=QWidget()
        self.stack.addWidget(pane)
        self.stack.addWidget(w.page_ledger)
        v=QVBoxLayout(pane)
        v.setContentsMargins(0,0,0,0)
        v.setSpacing(9)
        h=row(v)
        self.axis=QComboBox()
        self.axis.addItems(["按打印时间","按发货时间"])
        h.addWidget(self.axis)
        self.quick=[]
        for i,label in enumerate(("今天","昨天","近 7 天","全部","自定义")):
            b=action(h,label,lambda i=i:self.period(i))
            b.setCheckable(True)
            self.quick.append(b)
        self.search=QLineEdit()
        self.search.setPlaceholderText("单号、店铺、商品、批次")
        self.search.setToolTip("按单号、店铺、货号、品名、规格或批次查询")
        self.search.setClearButtonEnabled(True)
        h.addWidget(self.search,1)
        self.excel=action(h,"导出当前结果",lambda:self.export("xlsx"),True)
        self.txt=action(h,"纯单号",lambda:self.export("txt"))
        self.txt.setToolTip("导出当前筛选结果的全部单号，忽略行选择")
        self.excel.setToolTip("导出当前筛选结果，忽略行选择")
        self.custom=QWidget()
        line=QVBoxLayout(self.custom)
        line.setContentsMargins(0,0,0,0)
        dates=row(line)
        self.date=[]
        for title in ("开始","截至"):
            dates.addWidget(caption(title))
            d=QDateEdit(QDate.currentDate())
            d.setDisplayFormat("yyyy-MM-dd")
            d.setCalendarPopup(True)
            dates.addWidget(d)
            self.date.append(d)
        action(dates,"查询",self.refresh,True)
        dates.addStretch()
        v.addWidget(self.custom)
        self.bar=QFrame()
        self.bar.setObjectName("QueueSummary")
        m=QVBoxLayout(self.bar)
        m.setContentsMargins(12,7,12,7)
        h=row(m)
        self.figures=[]
        self.labels=[]
        for name,color in zip(("已打印","待发","已发","已发商品","未计项"),("#192B43","#192B43","#057A72","#057A72","#AA5009")):
            self.labels.append(caption(name))
            h.addWidget(self.labels[-1])
            b=caption("0")
            b.setStyleSheet(f"color:{color};font-weight:600;font-size:18px")
            h.addWidget(b)
            h.addStretch()
            self.figures.append(b)
        v.addWidget(self.bar)
        self.period_label=caption("")
        self.period_label.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        v.addWidget(self.period_label)
        self.table=QTableView()
        self.model=Lines(self.table)
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(37)
        self.table.horizontalHeader().setMinimumHeight(34)
        self.table.horizontalHeader().setMinimumSectionSize(38)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft|Qt.AlignVCenter)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setShowGrid(False)
        self.table.setStyleSheet("QTableView{background:white;border:1px solid #cfdaea;border-radius:6px;selection-background-color:#e4edfc;selection-color:#192B43} QTableView::item{border-bottom:1px solid #e9edf4;padding:0 5px} QHeaderView::section{padding:0 5px}")
        self.table.selectionModel().selectionChanged.connect(self.details)
        self.table.doubleClicked.connect(self.original)
        self.table.setToolTip("单击选择，双击查看原件。按住 Ctrl 或 Shift 可多选。")
        v.addWidget(self.table,1)
        self.info=caption("")
        self.info.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        self.info.setWordWrap(True)
        self.info.setMaximumHeight(64)
        v.addWidget(self.info)
        h=row(v)
        self.selected=caption("")
        h.addWidget(self.selected)
        h.addStretch()
        self.all=action(h,"全选结果",self.table.selectAll)
        self.show_page=action(h,"看原件",self.original)
        self.reverse=action(h,"撤销发货登记",lambda:self.change(True))
        self.send=action(h,"登记已发",lambda:self.change(False),True)
        self.axis.currentIndexChanged.connect(self.leave_run)
        self.search.textChanged.connect(self.filter)
        self.axis.currentIndexChanged.connect(self.filter)
        self.mode=0
        self.custom.hide()
        self.quick[0].setChecked(True)
        self.quick[0].setStyleSheet("background:#1856BA;color:white;border-color:#1856BA")
        self.timer=QTimer(self,interval=1200)
        self.timer.timeout.connect(self.poll)

    def showEvent(self,e):
        super().showEvent(e)
        self.timer.start()
        self.scan_controls()

    def hideEvent(self,e):
        self.timer.stop()
        super().hideEvent(e)
        if not self.closing:self.scan_controls()

    def stamp(self):
        with self.db.batch_transaction(read_only=True) as c:
            return (c.total_changes,c.execute("pragma data_version").fetchone()[0],QDate.currentDate())

    def poll(self):
        if self.stack.currentIndex()==0 and self.stamp()!=getattr(self,"last",None):
            self.refresh(preserve=True)

    def resizeEvent(self,e):
        super().resizeEvent(e)
        self.fit_columns()

    def fit_columns(self):
        tight=self.width()<1090
        qty=self.model.quantity_width
        widths=([110,48,50,138,180,qty,46,70,110,95] if self.width()<720 and qty>50 else
                [126,75,60,162,180,qty,50,80,126,95])
        for i,width in enumerate(widths):
            self.table.setColumnWidth(i,width)
        self.table.setColumnHidden(9,tight)
        self.table.setColumnHidden(8,tight and not self.axis.currentIndex())
        self.table.setColumnHidden(0,tight and bool(self.axis.currentIndex()))
        self.table.horizontalHeader().setSectionResizeMode(4,QHeaderView.Stretch)

    def shutdown(self):
        self.closing=True
        self.idle.stop()
        self.timer.stop()
        if self.scan_stop:self.scan_stop.set()

    def wake(self):
        if not self.closing and not self.scan_stop and runtime.formal():
            self.idle.start(1000)

    def set_pause(self,value):
        if not runtime.formal():return
        if value and self.scan_stop:self.scan_stop.set()
        book_scan.pause(self.db,value)
        self.paused=value
        if not value:self.wake()
        self.details()

    def toggle_scan(self):
        self.set_pause(not self.paused)

    def scan_controls(self):
        stop=self.scan_stop
        active=bool(stop or self.paused)
        if self.paused:
            title="已暂停 · 继续补读"
        elif stop:
            title=f"暂停补读 {self.scan_count}/{len(self.scan_pages)}"
        else:
            title="补识别本批"
        buttons=[self.w.scan_toggle,getattr(getattr(self.w,"home",None),"scan_toggle",None)]
        for btn in buttons:
            if btn is None:continue
            btn.setText(title)
            btn.setVisible(active and not self.isVisible())
            btn.setToolTip("发货簿待发空明细，仅本机。暂停状态在重启后保留。")
        self.supplement.setText(title)
        self.supplement.setEnabled(not stop or not stop.is_set())
        if active:self.supplement.show()

    def scan_batch(self):
        if self.scan_stop or self.paused:
            self.toggle_scan()
            return
        selected={r["run"] for r in self.choice()}
        run=self.run or (next(iter(selected)) if len(selected)==1 else "")
        if not run or not runtime.formal():return
        self.begin_scan(run,True)

    def begin_scan(self,run,manual):
        if self.closing or self.scan_stop or self.paused:return
        self.scan_pages=book_scan.candidates(self.db,run,manual)
        if not self.scan_pages:
            if manual:self.w.lbl_status_left.setText("本批没有未读的待发空明细。已读空白页请查原件。")
            return
        self.scan_run=run
        self.manual=manual
        self.scan_stop=Event()
        self.scan_count=self.scan_added=self.scan_errors=0
        self.scan_controls()
        self.scan_next()

    def scan_progress(self,extra=""):
        if not self.scan_stop:return
        self.scan_controls()
        text=(f"本机补读 {self.scan_count}/{len(self.scan_pages)}　已补 {self.scan_added} 页　"
              f"待核 {self.scan_count-self.scan_added-self.scan_errors} 页　异常 {self.scan_errors} 页　{extra}")
        if self.run==self.scan_run:
            self.period_label.setText(text)
        self.supplement.setToolTip(text+" · "+self.scan_run)

    def scan_next(self):
        if self.closing or self.scan_job or not runtime.formal():return
        w=self.w
        jobs=w.async_jobs
        if self.scan_stop and (self.scan_stop.is_set() or self.scan_count>=len(self.scan_pages)):
            label="已暂停" if self.paused else "已停止本批补读" if self.scan_stop.is_set() else "本机补读完成"
            summary=f"{label} · 已补 {self.scan_added} 页，待核 {self.scan_count-self.scan_added-self.scan_errors} 页，异常 {self.scan_errors} 页"
            self.scan_stop=None
            self.scan_pages=[]
            self.scan_controls()
            if self.isVisible():
                self.refresh(preserve=True)
                self.details()
                if self.run==self.scan_run:
                    self.w.lbl_status_left.setText(summary)
                    self.filter_caption(summary)
            self.wake()
            return
        if self.paused:
            self.scan_controls()
            return
        if not self.scan_stop:
            if not w.print_settings_store.ocr_enabled:return
            run=book_scan.next_run(self.db)
            if run:self.begin_scan(run,False)
            return
        if (not self.manual and not w.print_settings_store.ocr_enabled):
            self.set_pause(True)
            self.idle.start(1)
            return
        if (w.intake.busy or w.intake.link or jobs.recognition_depth() or jobs.recognition_paused()
                or jobs.busy or w._ocr_rows or w.side.print_flow.busy() or w.side.print_flow.snapshot is not None
                or w.reader.job or getattr(w._tcp_receiver,"has_active_transfer",False)
                or not w.side.edit_box.isHidden() or w.table_model.mutations_paused):
            self.scan_progress("优先接单、核对和打印")
            self.idle.start(420)
            return
        self.scan_progress()
        aid=self.scan_pages[self.scan_count]
        stop=self.scan_stop
        self.scan_job=jobs.submit_dispatch(lambda:book_scan.read_one(self.db,aid,stop))

    def filter_caption(self,summary):
        first=[r for r in self.rows if r["printed"] and (not self.run or r["run"]==self.run)]
        self.period_label.setText(summary+f"　·　本批首打 {self.totals['printed']} 包 / 有明细 {quantities.text(book.amounts(first))}")

    def scan_result(self,jid,kind,result):
        if self.closing or not self.scan_job or jid!=self.scan_job:return
        self.scan_job=""
        if result not in ("已补","待核","保留","停止","异常"):
            # A worker failed before it could record the claim. Require explicit resume.
            self.set_pause(True)
        if result!="停止":
            self.scan_count+=1
            self.scan_added+=int(result=="已补")
            self.scan_errors+=int(result not in ("已补","待核","保留"))
        self.scan_progress()
        self.idle.start(180)

    def resume(self):
        w=self.w
        w.side.dismiss()
        w.set_drawer_visible(False,user_action=False)
        w.edt_search.clear()
        w.flush_pending_search()
        w.proxy_model.reset_filters()
        w.proxy_model.set_status_filter("work")
        w._sync_status_pills_ui("work")
        w.switch_page(0)
        w.table_view.setFocus()

    def retry_book(self):
        for bid in list(self.unfinished):
            self.w.finish_book(bid)

    def leave_run(self,*args):
        self.run=""
        self.quick[3].setText("全部")

    def focus_run(self,bid):
        self.stack.setCurrentIndex(0)
        self.legacy.setText("历史归档")
        self.axis.setCurrentIndex(0)
        self.search.clear()
        self.period(3)
        self.run=bid
        self.quick[3].setText("全簿")
        self.quick[3].setChecked(False)
        self.quick[3].setStyleSheet("")
        self.filter()
        self.table.setFocus()

    def show_prints(self):
        """After a new print, leave the legacy archive and clear stale constraints once."""
        self.stack.setCurrentIndex(0)
        self.legacy.setText("历史归档")
        self.axis.setCurrentIndex(0)
        self.search.clear()
        self.period(0)

    def toggle(self):
        self.stack.setCurrentIndex(1-self.stack.currentIndex())
        self.legacy.setText("返回发货簿" if self.stack.currentIndex() else "历史归档")
        if not self.stack.currentIndex():self.refresh()

    def seed(self):
        book.seed(self.db)
        self.search.clear()
        self.axis.setCurrentIndex(0)
        self.period(3)
        self.w.lbl_status_left.setText("演练 · 昨天茶杯首打 1 包，今天补打并登记发出 2 件。切换「按发货时间」查看。")

    def period(self,i):
        self.leave_run()
        self.mode=i
        for j,b in enumerate(self.quick):
            b.setChecked(i==j)
            b.setStyleSheet("background:#1856BA;color:white;border-color:#1856BA" if i==j else "")
        self.custom.setVisible(i==4)
        self.refresh()

    def refresh(self,preserve=False):
        # Only an unchanged, previously selected receipt can remain selected across a poll.
        picked={r["aid"]:r for r in self.choice()} if preserve else {}
        scroll=self.table.verticalScrollBar()
        offset=scroll.value()
        self.last=self.stamp()
        current=book.snapshot(self.db)
        if preserve and self.cached==current:return
        self.cached=current
        self.filter()
        if preserve:
            from PySide6.QtCore import QItemSelectionModel
            selection=self.table.selectionModel()
            selection.blockSignals(True)
            try:
                for i,r in enumerate(self.rows):
                    if picked.get(r["aid"])==r:
                        selection.select(self.model.index(i,0),QItemSelectionModel.Select|QItemSelectionModel.Rows)
            finally:
                selection.blockSignals(False)
            scroll.setValue(offset)
            self.details()

    def filter(self,*args):
        now=QDate.currentDate()
        fmt="yyyy-MM-dd"
        if self.mode==3:a=b=""
        elif self.mode==4:a,b=(d.date().toString(fmt) for d in self.date)
        else:
            a=now.addDays((0,-1,-6)[self.mode]).toString(fmt)
            b=now.addDays(-int(self.mode==1)).toString(fmt)
        shipped=bool(self.axis.currentIndex())
        scope=self.cached
        if self.run:
            scope=[r for r in scope if r["run"]==self.run or any(h[1]==self.run for h in r["history"])]
        self.rows=book.select(scope,a,b,"sent" if shipped else "at",self.search.text())
        self.model.beginResetModel()
        self.model.data_rows=self.rows
        all_qty=book.amounts(self.rows)
        sent_qty=book.amounts(self.rows,sent=True)
        self.model.quantity_label="件数" if quantities.standard(all_qty) else "数量"
        width=50 if quantities.standard(all_qty) else (96 if len(all_qty)>1 else 74)
        self.model.endResetModel()
        if self.model.quantity_width!=width:
            self.model.quantity_width=width
            self.fit_columns()
        self.table.scrollToTop()
        self.table.setColumnHidden(8,self.width()<1090 and not shipped)
        self.table.setColumnHidden(0,self.width()<1090 and shipped)
        self.totals=t=book.counts(self.rows,self.run)
        for i,title in enumerate(("其中已打印","待发","期间已发","已发商品","缺件数") if shipped else
                                 ("首打","待发","其中已发","已发商品","异常或缺件数")):
            self.labels[i].setText(title if quantities.standard(all_qty) else title.replace("件数","数量"))
            self.labels[i].setVisible(i!=1 or not shipped)
            self.figures[i].setVisible(i!=1 or not shipped)
        for val,key,unit in zip(self.figures,("printed","pending","sent","units","excluded"),("包","包","包","件","行")):
            value=f"{t[key]} {unit}"
            if key=="units":
                value=quantities.text(sent_qty,"待核" if t["sent"] else "—")
                val.setWordWrap(len(value)>14)
                val.setToolTip(value)
                val.setStyleSheet("color:#057A72;font-weight:600;font-size:"+("14px" if len(value)>6 else "18px"))
            val.setText(value)
        self.scope="  ·  ".join(x for x in (self.axis.currentText(),(a+(" 至 "+b if a!=b else "")) or "全部日期",self.search.text()) if x)
        self.period_label.setText(("开始日期应早于或等于截止日期" if a>b else
            f"{self.scope[:62]}    /    {len(self.rows)} 行，可核 {quantities.text(all_qty,'—')}，关联补打 {t['repeat']} 次，不增加包数    ·    缺明细仍计包，异常不计"))
        if self.run:
            good=[r for r in self.rows if not r["issue"] and r["printed"] and r["run"]==self.run]
            missing=sum(not r["goods"] for r in good)
            other=sum(bool(r["issue"] or not r["printed"]) for r in self.rows)
            units=quantities.text(book.amounts(good),"待核" if good else "—")
            self.scope="本批 "+self.run
            self.period_label.setText(f"本批首打 {len(good)} 包 / {units}　商品待补 {missing} 包　补打 {t['repeat']} 次　单据待核 {other} 页　·　{self.run}")
            self.period_label.setToolTip(self.period_label.text()+"\n商品待补表示明细空白，可核对原件。单据待核请先核对回执或归属。点全簿查看所有批次。")
        else:
            self.period_label.setToolTip(self.period_label.text())
        self.excel.setEnabled(bool(self.rows))
        self.txt.setEnabled(bool(self.rows))
        self.details()

    def choice(self):
        return [self.rows[i.row()] for i in self.table.selectionModel().selectedRows() if i.row()<len(self.rows)]

    def details(self,*args):
        rows=self.choice()
        self.selected.setText(f"已选 {len(rows)} 行")
        self.scan_controls()
        if self.scan_stop or self.paused:
            self.scan_progress()
        else:
            selected={r["run"] for r in rows}
            run=self.run or (next(iter(selected)) if len(selected)==1 else "")
            self.supplement.setVisible(bool(run and runtime.formal() and any(
                r["run"]==run and book_scan.eligible(r) for r in self.cached)))
        self.send.setEnabled(any(r["state"]=="待发" for r in rows) and not any(r.get("quantity_issue") for r in rows))
        self.reverse.setEnabled(any(r["state"]=="已发" for r in rows))
        self.show_page.setEnabled(len(rows)==1 and bool(rows[0]["file"]))
        missing=len(rows)==1 and not rows[0]["goods"] and rows[0]["state"]=="待发"
        self.show_page.setText("看原件 / 核数" if len(rows)==1 and rows[0].get("quantity_issue") else
                               "看原件 / 补录" if missing else "看原件")
        self.show_page.setToolTip("待发可补录商品。独立已发行须确认后才可更正，保留原发货时间。锁定批次只读。")
        text="暂无匹配记录，可更换日期或清空搜索。" if not self.rows else "单击选行，双击看原件。按住 Ctrl 或 Shift 多选。登记仅写本机，锁定批次须整批选择。"
        if len(rows)==1:
            r=rows[0]
            text=f"{r['tracking'] or r['pid']}　{r['wave']}  {book.detail(r['goods'])}　{r['proof']} ×{r['copies']} 份　{r['run']}　首打 {r['at'] or '—'}"
            if r.get("quantity_issue"):
                text=r["quantity_issue"]+"。该包商品暂不计数，请看原件并整单更正。"+text
            elif r["batch"]:
                text="装箱批次已锁定，只可核对原件。"+text
            elif r["sent"]:
                text=("可核对原件并更正明细，保留发货日期。" if book_local.registered_entry(r)
                      else "已发记录受保护，只可核对原件。")+text
            for method,stamp,_,after in reversed(r["changes"]):
                text+=f"　{method} {stamp} {book.detail(after)}"
            for when,bid,n,proof in r["history"][::-1]:
                text+=f"　补打 {when} ×{n} 份 {bid}"
            for kind,stamp in r["log"][::-1]:text+=f"　{kind} {stamp}"
        self.info.setText(text[:190])
        self.info.setToolTip(text)

    def change(self,reverse):
        rows=self.choice()
        try:
            n=book.mark(self.w.shipping,rows,reverse)
            text=f"{'冲正' if reverse else '登记已发'} {n} 包 · 跳过 {len(rows)-n} 行（状态不符或未选完整锁定批次）"
            self.w._refresh_dispatch()
        except ValueError as exc:text=str(exc)
        self.refresh()
        self.w.lbl_status_left.setText(text)

    def original(self,*args):
        rows=self.choice()
        if len(rows)!=1 or not rows[0]["file"]:return
        r=rows[0]
        page=self.db.get_page(r["pid"])
        if not page or page["file_hash"]!=r["file"] or page["page_index"]!=r["page"]:
            self.info.setText("原页已缺失或版本变化，无法回查。")
            return
        self.w.switch_page(0)
        self.w.side.original(r["pid"],ledger=True,entry=r)

    def export(self,ext):
        try:
            target=self.w.dirs["exports"]/("发货簿-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"."+ext)
            target.parent.mkdir(exist_ok=True,parents=True)
            n=book.export(self.rows,target,self.tip.text()+"  "+self.scope,"sent" if self.axis.currentIndex() else "at",self.run)
            self.last_export=target
            self.w.lbl_status_left.setText(f"已导出 {n} 行 · {target}")
            self.info.setText(str(target))
            self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        except (OSError,ValueError) as e:
            self.info.setText("未导出 · "+str(e))
