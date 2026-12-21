"""The date panel lives in the existing print ledger navigation slot."""
from datetime import datetime
from PySide6.QtCore import QAbstractTableModel,QDate,QModelIndex,Qt,QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView,QComboBox,QDateEdit,QFrame,QHeaderView,
    QLabel,QLineEdit,QStackedWidget,QTableView,QVBoxLayout,QWidget,QSizePolicy)
from .. import book, runtime
from .queue_side import action,row


def caption(text,role="secondary"):
    b=QLabel(text)
    b.setTextFormat(Qt.PlainText)
    b.setProperty("role",role)
    return b


class Lines(QAbstractTableModel):
    labels=("首打时间","店铺","快递","运单号","商品 / 规格","件数","补打","状态","发货时间","批次")
    def __init__(self,parent):
        super().__init__(parent)
        self.data_rows=[]

    def rowCount(self,p=QModelIndex()):return 0 if p.isValid() else len(self.data_rows)
    def columnCount(self,p=QModelIndex()):return len(self.labels)
    def headerData(self,i,d,role):
        if d==Qt.Horizontal:
            if role==Qt.DisplayRole:return self.labels[i]
            if role==Qt.TextAlignmentRole:return int(Qt.AlignVCenter|(Qt.AlignRight if i in (5,6) else Qt.AlignLeft))

    def data(self,index,role):
        if not index.isValid():return
        j=index.column()
        r=self.data_rows[index.row()]
        if role in (Qt.DisplayRole,Qt.ToolTipRole):
            return (r["at"][5:] or "—",r["shop"] or "—",r["carrier"] or "—",r["tracking"] or "无号 · "+r["pid"][-6:],
                    book.detail(r["goods"]),str(r["qty"] or "—"),str(r["count"] or "—"),r["state"],
                    r["sent"][5:] or "—",r["wave"] or r["run"])[j]
        if role==Qt.TextAlignmentRole:return int(Qt.AlignVCenter|(Qt.AlignRight if j in (5,6) else Qt.AlignLeft))
        if role==Qt.ForegroundRole:
            if j==3:return QColor("#1856BA")
            if j==7:return QColor("#AA5009" if r["issue"] else "#057A72" if r["sent"] else "#192B43")


class Book(QWidget):
    def __init__(self,w):
        super().__init__()
        self.w=w
        self.db=w.history_db
        self.rows=[]
        self.cached=[]
        self.last_export=None
        v=QVBoxLayout(self)
        v.setContentsMargins(16,12,16,12)
        v.setSpacing(9)
        h=row(v)
        h.addWidget(caption("发货簿","view-title"))
        self.tip=caption("演练簿 · 不出纸，不联网" if not runtime.formal() else "核验后自动入簿 · 发货单独登记")
        h.addWidget(self.tip)
        h.addStretch()
        if not runtime.formal():
            self.demo=action(h,"试用跨日样例",self.seed)
        self.legacy=action(h,"打印记录",self.toggle)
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
        self.search.setClearButtonEnabled(True)
        h.addWidget(self.search,1)
        self.excel=action(h,"导出当前结果",lambda:self.export("xlsx"),True)
        self.txt=action(h,"纯单号",lambda:self.export("txt"))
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

    def hideEvent(self,e):
        self.timer.stop()
        super().hideEvent(e)

    def stamp(self):
        with self.db.batch_transaction(read_only=True) as c:
            return (c.total_changes,c.execute("pragma data_version").fetchone()[0],QDate.currentDate())

    def poll(self):
        if self.stack.currentIndex()==0 and self.stamp()!=getattr(self,"last",None):
            self.refresh()

    def resizeEvent(self,e):
        super().resizeEvent(e)
        tight=self.width()<1090
        for i,width in enumerate([126,75,60,162,180,50,50,80,126,95]):
            self.table.setColumnWidth(i,width)
        self.table.setColumnHidden(9,tight)
        self.table.setColumnHidden(8,tight and not self.axis.currentIndex())
        self.table.setColumnHidden(0,tight and bool(self.axis.currentIndex()))
        self.table.horizontalHeader().setSectionResizeMode(4,QHeaderView.Stretch)

    def toggle(self):
        self.stack.setCurrentIndex(1-self.stack.currentIndex())
        self.legacy.setText("返回发货簿" if self.stack.currentIndex() else "打印记录")
        if not self.stack.currentIndex():self.refresh()

    def seed(self):
        book.seed(self.db)
        self.search.clear()
        self.axis.setCurrentIndex(0)
        self.period(3)
        self.w.lbl_status_left.setText("演练 · 昨天茶杯首打 1 包，今天补打并登记发出 2 件。切换「按发货时间」查看。")

    def period(self,i):
        self.mode=i
        for j,b in enumerate(self.quick):
            b.setChecked(i==j)
            b.setStyleSheet("background:#1856BA;color:white;border-color:#1856BA" if i==j else "")
        self.custom.setVisible(i==4)
        self.refresh()

    def refresh(self):
        self.last=self.stamp()
        self.cached=book.snapshot(self.db)
        self.filter()

    def filter(self,*args):
        now=QDate.currentDate()
        fmt="yyyy-MM-dd"
        if self.mode==3:a=b=""
        elif self.mode==4:a,b=(d.date().toString(fmt) for d in self.date)
        else:
            a=now.addDays((0,-1,-6)[self.mode]).toString(fmt)
            b=now.addDays(-int(self.mode==1)).toString(fmt)
        shipped=bool(self.axis.currentIndex())
        self.rows=book.select(self.cached,a,b,"sent" if shipped else "at",self.search.text())
        self.model.beginResetModel()
        self.model.data_rows=self.rows
        self.model.endResetModel()
        self.table.scrollToTop()
        self.table.setColumnHidden(8,self.width()<1090 and not shipped)
        self.table.setColumnHidden(0,self.width()<1090 and shipped)
        self.totals=t=book.counts(self.rows)
        for i,title in enumerate(("其中已打印","待发","期间已发","已发商品","缺件数") if shipped else
                                 ("首打","待发","其中已发","已发商品","异常或缺件数")):
            self.labels[i].setText(title)
            self.labels[i].setVisible(i!=1 or not shipped)
            self.figures[i].setVisible(i!=1 or not shipped)
        for val,key,unit in zip(self.figures,("printed","pending","sent","units","excluded"),("包","包","包","件","行")):
            val.setText(f"{t[key]} {unit}")
        self.scope="  ·  ".join(x for x in (self.axis.currentText(),(a+(" 至 "+b if a!=b else "")) or "全部日期",self.search.text()) if x)
        self.period_label.setText(("开始日期应早于或等于截止日期" if a>b else
            f"{self.scope[:62]}    /    {len(self.rows)} 行，关联补打 {t['repeat']} 次，不增加包件    ·    缺件数仍计包，异常不计"))
        self.excel.setEnabled(bool(self.rows))
        self.txt.setEnabled(bool(self.rows))
        self.details()

    def choice(self):
        return [self.rows[i.row()] for i in self.table.selectionModel().selectedRows() if i.row()<len(self.rows)]

    def details(self,*args):
        rows=self.choice()
        self.selected.setText(f"已选 {len(rows)} 行")
        self.send.setEnabled(any(r["state"]=="待发" for r in rows))
        self.reverse.setEnabled(any(r["state"]=="已发" for r in rows))
        self.show_page.setEnabled(len(rows)==1 and bool(rows[0]["file"]))
        text="暂无匹配记录，可更换日期或清空搜索。" if not self.rows else "选择一行看货品与回执，按住 Ctrl 或 Shift 多选。登记仅写本机，锁定批次须整批选择。"
        if len(rows)==1:
            r=rows[0]
            text=f"{r['tracking'] or r['pid']}　{r['wave']}  {book.detail(r['goods'])}　{r['proof']} ×{r['copies']} 份　{r['run']}　首打 {r['at'] or '—'}"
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
        self.w.side.original(r["pid"],ledger=True)

    def export(self,ext):
        try:
            target=self.w.dirs["exports"]/("发货簿-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"."+ext)
            target.parent.mkdir(exist_ok=True,parents=True)
            n=book.export(self.rows,target,self.tip.text()+"  "+self.scope,"sent" if self.axis.currentIndex() else "at")
            self.last_export=target
            self.w.lbl_status_left.setText(f"已导出 {n} 行 · {target}")
            self.info.setText(str(target))
            self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        except (OSError,ValueError) as e:
            self.info.setText("未导出 · "+str(e))
