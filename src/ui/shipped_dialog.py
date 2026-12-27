"""只读本机整批发货登记。临时查看，不写入文档会话和对话历史。"""
from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,QTimer
from PySide6.QtWidgets import (QDialog,QLabel,QPushButton,QLineEdit,QVBoxLayout,QHBoxLayout,
                              QHeaderView,QTableView,QComboBox,QAbstractItemView)
from ..shipped import read_today


class Rows(QAbstractTableModel):
    def __init__(self, header, rows):
        super().__init__()
        self.header=header
        self.rows=rows

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.header)

    def headerData(self,n,direction,role):
        if direction==Qt.Orientation.Horizontal and role==Qt.ItemDataRole.DisplayRole:
            return self.header[n]

    def data(self,index,role):
        if not index.isValid():
            return
        if role in (Qt.ItemDataRole.DisplayRole,Qt.ItemDataRole.ToolTipRole):
            return str(self.rows[index.row()][index.column()])
        if role==Qt.ItemDataRole.TextAlignmentRole and self.header[index.column()] in ("件数","数量"):
            return Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter


def caption(text, *, title=False):
    label=QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setStyleSheet("font-size:19px;font-weight:700;color:#163754" if title else "color:#435c75;font-size:13px")
    return label


class TodayDialog(QDialog):
    def __init__(self,parent,db):
        super().__init__(parent)
        self.setWindowTitle("今日发货汇总 · 本地只读")
        self.setObjectName("todayDispatch")
        self.setStyleSheet("QDialog#todayDispatch {background:white} QTableView {font-size:14px; gridline-color:#e5ebf4}")
        self.db=db
        self.snapshot=None
        self.drill_key=""
        self.resize(min(970,max(660,parent.window().width()-66)),min(585,parent.window().height()-30))
        root=QVBoxLayout(self)
        root.setSpacing(10)
        root.setContentsMargins(20,16,20,16)
        self.scope=caption("正在读取当前库…")
        self.headline=caption("核对已发登记与批次明细",title=True)
        root.addWidget(self.scope)
        root.addWidget(self.headline)
        root.addWidget(caption("按本机发货日期统计有效登记。锁定批次用装箱明细，独立包裹用发货簿最新明细。印后更正归原登记日。"))
        self.tools=QHBoxLayout()
        root.addLayout(self.tools)
        self.kind=QComboBox()
        self.kind.addItems(["商品汇总","追溯订单与包裹"])
        self.kind.setMinimumWidth(190)
        self.kind.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.tools.addWidget(self.kind)
        self.find=QLineEdit()
        self.find.setClearButtonEnabled(True)
        self.find.setPlaceholderText("查商品、编码、订单号、运单或店铺")
        self.tools.addWidget(self.find,1)
        self.table=QTableView()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(35)
        self.table.horizontalHeader().setMinimumSectionSize(38)
        self.table.setMinimumHeight(75)
        root.addWidget(self.table,1)
        self.detail=caption("")
        self.detail.setFixedHeight(54)
        root.addWidget(self.detail)
        self.foot=caption("导入、确认、打印、预检和导出均不算发货。补打或重导不重复计算。")
        root.addWidget(self.foot)
        bottom=QHBoxLayout()
        root.addLayout(bottom)
        self.status=caption("不包含打印发货簿或独立文档。")
        bottom.addWidget(self.status,1)
        self.again=QPushButton("重新查询")
        self.again.setAutoDefault(False)
        self.again.clicked.connect(self.load)
        bottom.addWidget(self.again)
        back=QPushButton("返回")
        back.setAutoDefault(False)
        back.clicked.connect(self.accept)
        bottom.addWidget(back)
        self.find.textEdited.connect(self.reset_drill)
        self.find.textChanged.connect(self.display)
        self.kind.currentIndexChanged.connect(self.display)
        self.table.activated.connect(self.drill)
        QTimer.singleShot(0,self.load)

    def load(self):
        self.again.setEnabled(False)
        self.snapshot=s=read_today(self.db)
        self.scope.setText(f"{s.date}　今日发货汇总　·　{s.scope}　·　全部批次")
        self.headline.setText(s.headline)
        self.drill_key=""
        self.find.clear()
        self.kind.setCurrentIndex(0)
        self.kind.setItemText(0,f"商品汇总（{s.kind_count} 款）")
        if s.warnings and self.kind.count()<3:
            self.kind.addItem("无法核实")
        if not s.warnings and self.kind.count()==3:
            self.kind.removeItem(2)
        if s.warnings:
            self.kind.setItemText(2,f"无法核实（{len(s.warnings)} 项）")
            if not s.lines:
                self.kind.setCurrentIndex(2)
        self.display()
        self.again.setEnabled(True)
        if not s.lines and not s.warnings:
            self.layout().activate()
            width=min(self.width(),760)
            self.resize(width,max(194,self.layout().totalHeightForWidth(width)+4))
        else:
            n=max(len(s.lines),len(s.warnings))
            self.resize(self.width(),min(self.parentWidget().window().height()-30,585,301+35*max(n,3)))

    def display(self,*_):
        if not self.snapshot:
            return
        s=self.snapshot
        kind=self.kind.currentIndex()
        present=bool(s.lines or s.warnings)
        for w in (self.kind,self.find,self.table,self.detail):
            w.setVisible(present)
        if not present:
            self.status.setText("仅查本机登记，无法据此判断仓库实际发货量。")
            return
        label="数量" if any(x.unit!="件" for x in s.lines) else "件数"
        if kind==0:
            header=["商品编码","商品名称","规格",label,"单位"]
            data=[(*k[:3],q or "待核",k[3] if q else "") for k,q in s.goods_by_unit.most_common()]
            if s.has_placeholders:
                data.append(("", "待补", "", "待核", ""))
            sizes=[160,0,145,75,60]
            hint="双击商品或按回车追溯订单。"
            self.find.setPlaceholderText("按商品名、规格或编码筛选")
        elif kind==1:
            header=["登记时间","批次","平台 / 店铺","订单号","运单号","商品 / 规格",label,"单位"]
            data=[(x.at[11:19],x.batch,x.platform+" / "+x.shop,x.order,x.tracking,
                   "　".join((x.product,x.spec,x.sku)),x.units or "待核",x.unit if x.units else "") for x in s.lines]
            sizes=[88,0,0,0,150,0,58,58]
            hint="选中一行可查看完整值。"
            self.find.setPlaceholderText("按批次、订单、运单、店铺或商品筛选")
        else:
            header=["未计入的登记和原因"]
            data=[(note,) for note in s.warnings]
            sizes=[0]
            hint="请核对本地登记和原始批次。"
            self.find.setPlaceholderText("筛选未核实原因")
        needle=self.find.text().strip().casefold()
        if needle and kind==1 and self.drill_key and needle==self.drill_key.strip().casefold():
            data=[r for r in data if r[5]==self.drill_key and r[7]==self.drill_unit]
        elif needle:
            data=[r for r in data if any(needle in str(v).casefold() for v in r)]
        self.rows=Rows(header,data)
        self.table.setModel(self.rows)
        for i,width in enumerate(sizes):
            self.table.horizontalHeader().setSectionResizeMode(i,QHeaderView.ResizeMode.Interactive if width
                                                             else QHeaderView.ResizeMode.Stretch)
            if width:
                self.table.setColumnWidth(i,width)
        self.table.selectionModel().currentRowChanged.connect(self.describe)
        self.status.setText(f"显示 {len(data)} 行　{hint}筛选不改变上方总数。")
        self.detail.setText("没有匹配行，请清除筛选。")
        if data:
            self.table.setCurrentIndex(self.rows.index(0,0))

    def describe(self,index,*_):
        if index.isValid():
            row=self.rows.rows[index.row()]
            text="　".join(f"{k} {v}" for k,v in zip(self.rows.header,row))
            self.detail.setText(text)
            self.detail.setToolTip(text)

    def reset_drill(self,*_):
        self.drill_key=""

    def drill(self,index):
        if self.kind.currentIndex()==0 and index.isValid():
            sku,name,spec,_,self.drill_unit=self.rows.rows[index.row()]
            self.drill_key="　".join((name,spec,sku))
            self.kind.setCurrentIndex(1)
            self.find.setText(self.drill_key)
            self.table.setFocus()


def show_today(owner,db):
    dialog=TodayDialog(owner,db)
    dialog.exec()
    result=dialog.snapshot
    dialog.deleteLater()
    return result
