"""紧凑工作台的筛选、仓库查询与可撤销优先级。"""
from collections import defaultdict
import re
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QDialogButtonBox,QPushButton,QHBoxLayout,
                               QWidget,QLabel,QSizePolicy)
from PySide6.QtGui import QKeySequence,QShortcut
from ..dispatch import summarize
from .review import fit,guard


def norm(value):
    return re.sub(r"[\s，,、/()（）·-]","",value).casefold()


def choices(parts,term):
    found=defaultdict(set)
    for p in parts:
        for r in p["items"]:
            options=[r["spec"],r["product"],r["sku"],r["product"]+r["spec"]]
            for name in options:
                if term and norm(term) in norm(name):
                    found[name].add(p["key"])
    exact=[name for name in found if norm(name)==norm(term)]
    if exact:
        hit=found[exact[0]]
        if all(found[n]==hit for n in exact):
            return exact[0],hit,[]
    return "",set(),list(found)[:6]


class DeskActions:
    def setup_home(self):
        from .dispatch import label
        self.priority=()
        self.tabs.tabBar().hide()
        self.task_menu.setText("更多")
        self.task_menu.setToolTip("排单、批次、商品库、文档、画板与设置")
        self.task_menu.menu().clear()
        for text,fn in [
            ("排单与打印预检    Alt+1",lambda:self.open_page(0)),
            ("仅面单整理",lambda:self.tabs.setCurrentIndex(4)),
            ("批次记录",lambda:self.tabs.setCurrentIndex(2)),
            ("商品库与记忆",self.library),
            ("商品明细管理",lambda:self.tabs.setCurrentIndex(1)),
            ("独立文档    Alt+3",lambda:self.open_page(4)),
            ("热敏画板    Alt+4",lambda:self.open_page(5)),
            ("今日发货汇总",lambda:self.task("今天发了多少货")),
            ("核对导出",self.check_exports),
            ("识别、规则与设备",lambda:self.tabs.setCurrentIndex(3))]:
            self.task_menu.menu().addAction(text,lambda checked=False,f=fn:guard(self,f))
        self.recheck=self.task_menu.menu().addAction("每次都核对导入列")
        self.recheck.setCheckable(True)
        self.command.setPlaceholderText("问本批 · 只看缺商品的 / 黑色大号排在前面")
        self.command.setMaximumWidth(390)
        self.more.setText("操作")
        self.more.menu().addSeparator()
        for title,fn in [("补表预览",self.supplement),("分单规则",lambda:self.rule_panel.setVisible(self.rule_panel.isHidden())),
                          ("按批试排",self.choose_wave),("撤销",self.undo)]:
            self.more.menu().addAction(title,lambda checked=False,f=fn:guard(self,f))
        self.table.horizontalHeader().moveSection(5,1)
        self.table.horizontalHeader().moveSection(6,2)
        self.table.setHorizontalHeaderLabels(["选入","核对结果","运单号","店铺","批次","商品 / 规格","件数","明细号","原序 → 批内","订单号"])
        self.table.horizontalHeader().moveSection(9,5)
        self.table.verticalHeader().setDefaultSectionSize(43)
        self.table.setMouseTracking(True)
        self.search.setPlaceholderText("查运单 / 订单 / 商品　Ctrl+F")
        self.search.setMinimumWidth(95)
        self.home_empty=QWidget()
        self.home_empty.setObjectName("dropArea")
        layout=QVBoxLayout(self.home_empty)
        layout.addStretch(1)
        from PySide6.QtGui import QPixmap
        from ..paths import get_resource_path
        icon=QLabel()
        icon.setPixmap(QPixmap(str(get_resource_path("assets/shundan_icon.png"))).scaledToWidth(74,Qt.TransformationMode.SmoothTransformation))
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon)
        layout.addSpacing(14)
        for text,style in [("拖入面单和订单表","font-size:26px;color:#15354b;font-weight:700"),
                           ("可一次选多个平台的文件，也可以先导入其中一种。","font-size:15px;color:#526a79")]:
            l=label(text)
            l.setStyleSheet(style)
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(l)
        layout.addSpacing(15)
        self.hero=QPushButton("导入文件")
        self.hero.setProperty("dispatchPrimary",True)
        self.hero.setFixedSize(170,46)
        self.hero.setStyleSheet("font-size:16px")
        self.hero.setAutoDefault(False)
        self.hero.clicked.connect(lambda:guard(self,self.import_mixed))
        layout.addWidget(self.hero,0,Qt.AlignmentFlag.AlignCenter)
        layout.addSpacing(9)
        formats=label("XPS  /  OXPS  /  PRN  /  Excel  /  CSV","note")
        layout.addWidget(formats,0,Qt.AlignmentFlag.AlignCenter)
        layout.addStretch(1)
        self.tabs.widget(0).layout().addWidget(self.home_empty,1)
        for i,page in enumerate((0,2,4,5,1,3),1):
            QShortcut(QKeySequence(f"Alt+{i}"),self,activated=lambda n=page:self.open_page(n))
        QShortcut(QKeySequence("Ctrl+P"),self,activated=self.preflight)
        QShortcut(QKeySequence("Ctrl+Z"),self,activated=lambda:guard(self,self.undo))

    def preflight(self):
        if not self.flow.job:
            self.open_page(0)
            self.host._on_print_shortcut()

    def home_bar(self,root):
        from .dispatch import button
        self.overview=QWidget()
        line=QHBoxLayout(self.overview)
        line.setContentsMargins(0,0,0,0)
        self.open_count=button(line,"待处理",self.show_pending)
        self.stock_count=button(line,"备货",lambda:guard(self,self.stock))
        self.print_count=button(line,"待打印",lambda:guard(self,self.wait_print))
        self.today_count=button(line,"今日已发",lambda:guard(self,lambda:self.task("今天发了多少货")))
        for b in (self.open_count,self.stock_count,self.print_count,self.today_count):
            b.setProperty("metric",True)
        line.addStretch()
        self.scoped=QLabel()
        self.scoped.setStyleSheet("color:#5c7081;font-size:13px")
        line.addWidget(self.scoped)
        root.addWidget(self.overview)

    def sync_home(self):
        if not hasattr(self,"home_empty"):
            return
        active=bool(self.parcels)
        home=self.tabs.currentIndex()==0
        self.headline.setText("顺单   /   发货台" if home else self.tabs.tabText(self.tabs.currentIndex()))
        self.back_home.setVisible(not home)
        self.tabs.widget(0).layout().setStretch(self.body_index,int(active))
        self.home_empty.setVisible(not active)
        self.import_button.setVisible(not home or active)
        self.command.setVisible(active or bool(self.logs))
        self.overview.setVisible(active or bool(self.logs))
        self.status.setVisible(active or bool(self.logs) or not home or bool(self.flow.job) or
                               any(s in self.status.text() for s in ("失败","未完成","停止","未找到","错误")))
        for c in [self.wave,self.filter,self.more,self.search,self.grouping,self.ad_button,self.selection_note,
                  self.export_button]:
            c.setVisible(active)
        self.undo_button.setVisible(active and bool(self.prior))
        self.inspect_issues.setVisible(active and any(p["issue"] for p in self.scope_parts) and self.filter.currentIndex()!=1)
        self.categories.setVisible(active and self.filter.currentIndex()==1)
        self.table.setVisible(bool(self.preview) and (self.proof.isHidden() or self.width()>=970))
        if not self.preview and active:
            self.tabs.widget(0).layout().setStretch(self.body_index,0)
        self.empty.setVisible(active and not self.preview)
        if not active:
            self.rule_panel.hide()
        self.totals.hide()

    def update_overview(self,parts,n,q,batches):
        self.scope_parts=parts
        count=len(parts)-n
        self.open_count.setText(f"待处理   {len(parts)} 包")
        self.open_count.setToolTip("当前批次和搜索范围，点此取消异常筛选")
        self.stock_count.setText(f"备货   {q} 件")
        self.stock_count.setToolTip("当前范围可入批的商品合计，点击追溯订单")
        self.print_count.setText(f"待打印   {len(self.waiting)} 包")
        self.print_count.setToolTip("本库待发批次中未登记打印的包裹")
        self.scoped.setText(f"可入批  {n} 包 / {len(batches)} 批     待核  {count} 包")
        for b,on in ((self.inspect_issues,count>0),(self.export_button,count==0 and n>0)):
            if b.property("dispatchPrimary")!=on:
                b.setProperty("dispatchPrimary",on)
                b.style().unpolish(b)
                b.style().polish(b)

    def refresh_counts(self):
        from ..shipped import read_today
        with self.desk.db.batch_transaction() as con:
            printed={(r[0],r[1]) for r in con.execute(
                "SELECT batch,parcel FROM dispatch_event WHERE kind IN ('核验打印','补打')")}
        self.waiting=[(b,p) for b in self.logs if b["status"]=="待发" for p in b["parcels"]
                      if (b["id"],p["key"]) not in printed]
        self.today_count.setText("今日已发   查看")
        try:
            report=read_today(self.desk.db)
            self.today_count.setText("今日已发   "+(f"{report.packages} 包" if report.lines and not report.warnings else
                                     "待核实" if report.warnings else "无登记"))
            self.today_count.setToolTip(report.headline)
        except (OSError,ValueError,RuntimeError):
            self.today_count.setToolTip("点击核对本库整批已发登记")

    def show_pending(self):
        self.filter.setCurrentIndex(0)
        self.table.setFocus()
        if self.preview:
            self.table.setCurrentCell(0,1)
            self.table.scrollToTop()
        self.status.setText(f"当前范围 {len(self.preview)} 包，点行核对异常，按回车查看原页和订单依据。")

    def wait_print(self):
        from .dispatch import grid,populate,label
        d=QDialog(self)
        d.setWindowTitle("本库待打印包裹")
        d.resize(840,445)
        root=QVBoxLayout(d)
        root.addWidget(label("待发批次中尚无核验打印或补打登记的包裹。仅导出仍会显示在这里。","note"))
        t=grid(root,["批次","运单","平台 / 店铺","订单","商品 / 规格"])
        populate(t,[[b["name"],p["items"][0]["tracking"],p["items"][0]["platform"]+" / "+p["items"][0]["shop"],
            "、".join(dict.fromkeys(r["order"] for r in p["items"])),
            "、".join(r["product"]+" "+r["spec"] for r in p["items"])] for b,p in self.waiting],autosize=False)
        fit(t,[95,165,140,0,0])
        d.exec()
        d.deleteLater()

    def stock(self):
        from .dispatch import grid,populate,label
        d=QDialog(self)
        d.setWindowTitle("备货明细")
        d.resize(min(980,self.width()-40),min(590,self.height()-38))
        root=QVBoxLayout(d)
        root.addWidget(label("当前批次与搜索范围内的可入批商品，不含待核。选择一款查看订单。","note"))
        table=grid(root,["平台 / 店铺","商品","规格","货号","备货件数"])
        trace=grid(root,["订单","运单","批次","实装件数"])
        groups=defaultdict(list)
        for p in self.scope_parts:
            if not p["issue"]:
                for r in p["items"]:
                    groups[tuple(r[k] for k in ("platform","shop","product","spec","sku"))].append(r)
        populate(table,[[k[0]+" / "+k[1],*k[2:],sum(int(r["qty"]) for r in rows)] for k,rows in groups.items()],autosize=False)
        fit(table,[170,0,140,115,98])
        lines=list(groups.values())
        def choose(i,*_):
            if i>=0:
                populate(trace,[[r["order"],r["tracking"],r["wave"],r["qty"]] for r in lines[i]],autosize=False)
                fit(trace,[0,200,150,100])
        table.currentCellChanged.connect(choose)
        if groups:table.selectRow(0)
        d.exec()
        d.deleteLater()

    def priority_dialog(self,term):
        from .dispatch import grid,label,populate
        chosen=self.checked_parcels()
        exact,hits,candidates=choices(chosen,term)
        if not hits:
            self.status.setText("没有唯一精确条件，未改动。"+("可选　"+"、".join(candidates) if candidates else "请核对已勾选的商品、货号与规格。"))
            return
        new=sorted(chosen,key=lambda p:p["key"] not in hits)
        d=QDialog(self)
        d.setWindowTitle("优先顺序预览")
        d.resize(min(900,self.width()-40),min(555,self.height()-40))
        root=QVBoxLayout(d)
        root.addWidget(label(f"优先 {exact}　命中 {len(hits)} 包　仅调整勾选范围，各批内其余包保留顺序。","numbers"))
        t=grid(root,["原序","试排","批次","商品 / 规格","运单","依据"])
        before={p["key"]:i for i,p in enumerate(chosen,1)}
        populate(t,[[before[p["key"]],i,p["items"][0]["wave"],
                " / ".join(r["product"]+" "+r["spec"] for r in p["items"]),p["items"][0]["tracking"],
                "精确命中" if p["key"] in hits else "保留相对次序"] for i,p in enumerate(new,1)],autosize=False)
        fit(t,[62,62,95,0,165,142])
        box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("采用顺序")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        box.accepted.connect(d.accept)
        box.rejected.connect(d.reject)
        root.addWidget(box)
        try:
            if d.exec():
                latest={p["key"]:p for p in self.desk.pending(self.desk.db.load_active_pages())}
                if self.checked_parcels()!=chosen or any(latest.get(p["key"])!=p for p in chosen):
                    raise ValueError("范围或资料已变化，请重新预览")
                self.prior=("priority",self.priority)
                self.priority=tuple(p["key"] for p in new)
                self.render_queue()
                self.status.setText(f"已优先安排 {exact}，共 {len(hits)} 包。可撤销，尚未锁批。")
        finally:
            d.deleteLater()
