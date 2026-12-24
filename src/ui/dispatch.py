"""发货工作台。所有改动必须经过本地业务服务；不调用打印或平台发货。"""
from __future__ import annotations
from .. import runtime, __version__

from copy import deepcopy
from pathlib import Path
import json
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
from ..dispatch import (COLUMNS, LABEL, FIELDS, DEFAULT, RULES, ShippingDesk, export_batch, export_label_preview, map_rows,
    read_tabular_file, sort_parcels, suggest, summarize, translate_rule, valid_rule, item_key, digest)
from ..batch_plan import GROUP_FIELDS, group_key, rule_stats
from ..catalog import set_alias
from ..order_tables import OrderTable, import_tables, scopes, scope_text
from .workflow import DeskFlow
from .review import ReviewActions, menu_action, fit
from .proof import Proof
from .desk_actions import DeskActions
from ..work_tasks import reason

def label(text,role=""):
    w=QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        w.setProperty("role",role)
    return w

def button(layout,text,fn,primary=False):
    b=QPushButton(text)
    b.setAutoDefault(False)
    b.setMinimumHeight(32)
    if primary:
        b.setProperty("dispatchPrimary",True)
    b.clicked.connect(lambda _=False:fn())
    layout.addWidget(b)
    return b

def row(layout):
    line=QHBoxLayout()
    line.setSpacing(7)
    layout.addLayout(line)
    return line

def grid(layout,columns):
    table=QTableWidget(0,len(columns))
    table.setHorizontalHeaderLabels(columns)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(42)
    table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    table.horizontalHeader().setStretchLastSection(True)
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.setWordWrap(False)
    layout.addWidget(table,1)
    return table

def populate(table,values,checked=None,*,autosize=True):
    table.setUpdatesEnabled(False)
    table.setRowCount(len(values))
    for i,cols in enumerate(values):
        for j,v in enumerate(cols):
            item=QTableWidgetItem(str(v))
            item.setToolTip(str(v))
            if checked is not None and j==0:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if checked[i] else Qt.CheckState.Unchecked)
            table.setItem(i,j,item)
    if not autosize:
        table.setUpdatesEnabled(True)
        return
    table.horizontalHeader().setStretchLastSection(False)
    table.horizontalHeader().setResizeContentsPrecision(50)
    table.resizeColumnsToContents()
    for j in range(table.columnCount()):
        table.setColumnWidth(j,min(max(table.columnWidth(j)+14,65),320))
    table.horizontalHeader().setStretchLastSection(True)
    table.setUpdatesEnabled(True)

def selected(table):
    return [i for i in range(table.rowCount()) if table.item(i,0).checkState()==Qt.CheckState.Checked]

def tick(table,state):
    for i in range(table.rowCount()):
        table.item(i,0).setCheckState(Qt.CheckState.Checked if state else Qt.CheckState.Unchecked)

def ask(parent,caption,prompt):
    return QMessageBox.question(parent,caption,prompt,QMessageBox.StandardButton.Yes|
        QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes

def editor(parent,title,fields,values):
    dlg=QDialog(parent)
    dlg.setWindowTitle(title)
    form=QGridLayout(dlg)
    columns=2 if len(fields)>8 else 1
    fixed={}
    for i,k in enumerate(fields):
        fixed[k]=QLineEdit(str(values.get(k,"")))
        fixed[k].setMinimumWidth(290)
        form.addWidget(label(LABEL[k]),i//columns,2*(i%columns))
        form.addWidget(fixed[k],i//columns,2*(i%columns)+1)
    box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    box.accepted.connect(dlg.accept)
    box.rejected.connect(dlg.reject)
    form.addWidget(box,(len(fields)+columns-1)//columns,0,1,columns*2)
    if dlg.exec():
        return {k:w.text().strip() for k,w in fixed.items()}

class MappingDialog(QDialog):
    def __init__(self,parent,path,headers,rows,defaults,stored,options=()):
        super().__init__(parent)
        self.setWindowTitle("核对导入列 · "+path.name)
        self.resize(min(1020,parent.width()),min(670,parent.height()))
        root=QVBoxLayout(self)
        root.addWidget(label(f"{len(rows)} 行    ·    仅在件数为每包实装量时选「装箱表」。长编号请用文本列。","numbers"))
        templates=row(root)
        self.templates=QComboBox()
        self.templates.addItem("当前匹配" if stored.get("headers") else "按列名识别")
        for profile in options:
            self.templates.addItem(profile["scope"]+" · "+profile["source"])
        self.templates.setMaximumWidth(360)
        templates.addWidget(self.templates)
        self.scope=label("","note")
        templates.addWidget(self.scope,1)
        self.rows=rows
        top=row(root)
        self.source=QComboBox()
        self.source.addItems(["订单表","装箱表"])
        self.source.setCurrentText(stored.get("source","订单表"))
        top.addWidget(self.source)
        self.defaults={}
        for field in ("platform","shop","wave"):
            control=QLineEdit(defaults.get(field,""))
            control.setPlaceholderText("缺列时填写"+LABEL[field])
            top.addWidget(control)
            self.defaults[field]=control
        columns=QGridLayout()
        root.addLayout(columns)
        self.inputs={}
        mapping=stored.get("mapping",suggest(headers))
        for i,key in enumerate(k for k in COLUMNS if k!="location"):
            combo=QComboBox()
            combo.addItems([""]+headers)
            combo.setCurrentText(mapping.get(key,""))
            combo.setMinimumWidth(145)
            self.inputs[key]=combo
            columns.addWidget(label(LABEL[key]),i//3,2*(i%3))
            columns.addWidget(combo,i//3,2*(i%3)+1)
        self.sample=grid(root,["平台","店铺","订单号","运单号","包裹号","商品编码","商品名","规格","件数","明细号"])
        for widget in self.inputs.values():
            widget.currentIndexChanged.connect(self.render)
        for widget in self.defaults.values():
            widget.editingFinished.connect(self.render)
        self.source.currentIndexChanged.connect(self.render)
        self.profiles=[stored,*options]
        self.templates.activated.connect(self.use_template)
        self.render()
        self.remember=QCheckBox("按表头、平台和店铺保存模板。缺平台或店铺时需手选来源。")
        self.remember.setChecked(True)
        root.addWidget(self.remember)
        box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("确认列与来源")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        root.addWidget(box)

    def use_template(self,index):
        profile=self.profiles[index]
        for key,widget in self.inputs.items():
            widget.blockSignals(True)
            widget.setCurrentText(profile["mapping"].get(key,""))
            widget.blockSignals(False)
        for key,widget in self.defaults.items():
            widget.setText(profile.get("defaults",{}).get(key,""))
        self.source.setCurrentText(profile["source"])
        self.render()

    def render(self,*_):
        profile,defaults=self.mapped()
        self.scope.setText(scope_text(scopes(self.rows,profile["mapping"],defaults)))
        try:
            rows=list(map_rows(self.rows[:8],profile["mapping"],defaults,profile["source"]))
        except ValueError as exc:
            self.scope.setText(str(exc))
            rows=[]
        keys=("platform","shop","order","tracking","parcel","sku","product","spec","qty","line")
        populate(self.sample,[[r[k] for k in keys] for r in rows])
        fit(self.sample,[65,83,0,151,68,78,0,76,54,67])

    def mapped(self):
        return ({"source":self.source.currentText(),"mapping":{k:w.currentText() for k,w in self.inputs.items()}},
                {k:w.text().strip() for k,w in self.defaults.items()})

class DispatchWindow(DeskActions,ReviewActions,QDialog):
    def __init__(self,host):
        super().__init__(host)
        self.host=host
        self.desk=host.shipping
        self.remote=None
        self.setWindowTitle(f"顺单 v{__version__} · 装箱分单 · " + ("正式" if runtime.formal() else "安全试用"))
        area=self.screen().availableGeometry()
        width=min(1360,max(720,area.width()-32))
        height=min(850,max(382,area.height()-58))
        if host.isVisible():
            width=min(width,max(720,host.width()))
            height=min(height,max(382,host.height()-16))
        self.setMinimumSize(710,375)
        self.resize(width,height)
        self.setStyleSheet("""
        QDialog { background:#f3f6f8; color:#173549; }
        QLabel, QComboBox, QLineEdit, QPushButton {font-family:"Microsoft YaHei UI";font-size:14px;}
        QDialog QPushButton {min-height:28px;border-radius:5px;padding:1px 11px;}
        QDialog QPushButton:hover {border-color:#17726b;background:#eaf5f4;color:#095b55;}
        QDialog QPushButton[metric="true"] {background:white;border:none;font-weight:600;color:#20475d;font-size:15px;padding:0 12px;}
        QDialog QPushButton[metric="true"]:hover {background:#e7f4f1;color:#075e56;}
        QTableWidget::item {padding:0 5px;}
        QTableWidget::item:hover:!selected {background:#e8f3f3;}
        QWidget#dropArea {background:white;}
        QDialog QPushButton[dispatchPrimary="true"] {background:#087265;color:white;border:1px solid #087265;font-weight:600;}
        QDialog QPushButton[dispatchPrimary="true"]:hover {background:#06594f;color:white;}
        QDialog QPushButton[dispatchPrimary="true"]:disabled {background:#dce4ef;color:#536983;border-color:#dce4ef;}
        QLabel[role='dispatch-title'] {color:#122f51;font-size:21px;font-weight:700;}
        QLabel[role='numbers'] {color:#162b42;background:#e9f2fc;padding:8px 12px;font-size:15px;font-weight:600;border-radius:6px;}
        QLabel[role='note'] {color:#516885;font-size:12px;}
        QTabWidget::pane {border:1px solid #d8e2ee;border-radius:6px;background:white;}
        QTabBar::tab {padding:10px 22px; border-bottom:3px solid transparent; color:#4c637e;font-size:14px;font-weight:600;}
        QTabBar::tab:selected {color:#185abc;border-bottom:3px solid #2265c5;background:white;}
        QPushButton[dispatchPrimary='true'] {background:#1755B8;color:white;font-weight:600;border:1px solid #1755B8;}
        QPushButton[dispatchPrimary='true']:hover {background:#124794;}
        QPushButton[dispatchPrimary='true']:disabled {background:#dce4ef;color:#536983;border-color:#dce4ef;}
        QPushButton:focus, QLineEdit:focus, QTableWidget:focus {border:2px solid #1755b8;}
        QTableWidget {font-size:14px;background:white;alternate-background-color:#f6f9fc;border:1px solid #dce5ef;border-radius:5px;color:#233a55;selection-color:#143b71;selection-background-color:#daebff;}
        QHeaderView::section {background:#ecf2f8;color:#425a79;padding:9px 6px;font-weight:600;border:0px;}
        """)
        self.rule=list(DEFAULT)
        self.prior=None
        self.preview=[]
        self._visible_rows=[]
        self._wave_scope=None
        self.catalog=[]
        self.logs=[]
        self.tabs=QTabWidget()
        root=QVBoxLayout(self)
        if height<540 or width<900:
            self.setStyleSheet(self.styleSheet()+"""
                QDialog QPushButton {padding:1px 5px;font-size:13px}
                QTabBar::tab {padding:5px 10px}
                QHeaderView::section {padding:4px}
                QLabel[role='numbers'] {padding:4px;font-size:13px}
            """)
            root.setContentsMargins(8,6,8,6)
            root.setSpacing(4)
        else:
            root.setContentsMargins(16,12,16,10)
        head=row(root)
        self.back_home=self.action(head,"返回发货台",lambda:self.tabs.setCurrentIndex(0))
        self.headline=label("顺单   /   发货台","dispatch-title")
        head.addWidget(self.headline)
        head.addWidget(label("正式运行" if runtime.formal() else "安全试用 · 收单关闭","note"))
        head.addStretch()
        self.build_tasks(head)
        self.import_button=self.action(head,"导入文件",self.import_mixed)
        imports=[self.command,self.task_menu,self.import_button,self.back_home]
        self.flow=DeskFlow(self,root,imports)
        self.alias_prior=None
        root.addWidget(self.tabs,1)
        self.status=label("仅在本机处理。确认批次不会发送订单或打印面单。","note")
        self.status.setWordWrap(True)
        self.status.setMaximumHeight(42)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.status)
        self.build_queue()
        self.build_products()
        self.build_batches()
        self.build_tools()
        self.build_labels()
        self.setup_home()
        self.tabs.currentChanged.connect(self.tab_changed)
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)
        self.refresh()

    def tab_changed(self,index):
        self.sync_home()
        if index in (1,2,4):
            self.refresh()
        elif index==0:
            self.render_queue()

    def reject(self):
        if hasattr(self,"flow") and self.flow.job:
            self.flow.cancel()
            return
        super().reject()

    def action(self,line,title,fn,primary=False):
        def call():
            try:
                fn()
            except Exception as exc:
                self.status.setText(f"操作未完成 · {exc}")
                self.status.setToolTip(str(exc))
        return button(line,title,call,primary)

    def tab(self,name):
        page=QWidget()
        self.tabs.addTab(page,name)
        root=QVBoxLayout(page)
        root.setContentsMargins(12,10,12,9)
        root.setSpacing(7)
        return root

    def build_queue(self):
        root=self.tab("包裹分单")
        self.totals=label("","numbers")
        root.addWidget(self.totals)
        self.home_bar(root)
        line=row(root)
        self.wave=QComboBox()
        self.wave.setMinimumWidth(112)
        self.wave.setMaximumWidth(175)
        self.wave.currentIndexChanged.connect(self.wave_changed)
        line.addWidget(self.wave)
        self.issue_kind=""
        self.filter=QComboBox()
        self.filter.addItems(["全部包裹","只看异常","仅看正常"])
        self.filter.currentIndexChanged.connect(self.reset_issue)
        line.addWidget(self.filter)
        self.categories=QComboBox()
        self.categories.setMaximumWidth(170)
        self.categories.activated.connect(lambda i:self.issue_filter(self.categories.itemData(i)))
        line.addWidget(self.categories)
        self.search=QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索运单、订单、店铺、商品或编码")
        self.search.textChanged.connect(self.render_queue)
        line.addWidget(self.search,1)
        self.inspect_issues=self.action(line,"核对异常",lambda:self.task("这批还有什么问题"))

        self.more=menu_action(self,line,"包裹操作",[
            ("查看两份证据",lambda:self.proof_for_row(force=True)),("核正并记住商品",self.remember_goods),("核对明细",self.edit_row),
            ("面单建包",self.from_label),("回到原页",self.locate),("重试识别",self.retry),
            ("全选正常包裹",self.choose_valid),("清空勾选",self.uncheck_all),
            ("同步面单顺序",self.order_labels),("确认发货批次" if runtime.formal() else "模拟确认批次",self.confirm)])
        body=row(root)
        self.body_index=root.count()-1
        self.table=grid(body,["选入","核对结果","运单号","店铺","批次","商品 / 规格","件数","明细号","原序 → 批内","订单号"])
        self.omitted=set()
        self.table.itemChanged.connect(self.remember_check)
        self.proof=Proof(self)
        body.addWidget(self.proof,1)
        root.setStretch(root.count()-1,1)
        self.table.currentCellChanged.connect(self.proof_for_row)
        self.table.itemClicked.connect(self.proof_for_row)
        self.table.itemActivated.connect(lambda *_:self.proof_for_row(force=True))
        self.empty=label("将面单和表格拖到这里，或点击右上方「导入文件」。","note")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.empty)
        self.rule_panel=QWidget()
        panel=QVBoxLayout(self.rule_panel)
        panel.setContentsMargins(0,0,0,0)
        self.hits=label("","note")
        self.hits.setWordWrap(True)
        panel.addWidget(self.hits)
        rules=row(panel)
        self.preset=QComboBox()
        self.preset.setMaximumWidth(165)
        self.preset.activated.connect(self.pick_rule)
        rules.addWidget(self.preset)
        self.prompt=QLineEdit("加急优先，单品优先，再按商品编码、规格、同组合")
        rules.addWidget(self.prompt,1)
        self.action(rules,"预览分单",self.preview_rule)
        self.action(rules,"保存方案",self.save_rule)
        self.action(rules,"同步面单顺序",self.order_labels)
        root.addWidget(self.rule_panel)
        self.rule_panel.hide()
        tail=row(root)
        self.grouping=QComboBox()
        self.grouping.addItems(list(GROUP_FIELDS))
        self.grouping.currentIndexChanged.connect(self.render_queue)
        tail.addWidget(self.grouping)
        self.rule_toggle=self.action(tail,"分单规则",lambda:self.rule_panel.setVisible(self.rule_panel.isHidden()))
        self.rule_toggle.hide()
        self.undo_button=self.action(tail,"撤销",self.undo)
        tail.addStretch()
        self.selection_note=label("","note")
        tail.addWidget(self.selection_note)
        self.ad_button=self.action(tail,"面单去广告",self.edit_layout)
        self.export_button=self.action(tail,"预览并按批导出",self.flow.confirm_export,True)
        self.fit_queue()

    def edit_layout(self):
        from .ad_editor import open_editor
        label_mode=self.tabs.currentIndex()==4
        parts=self.labels if label_mode else self.preview
        row=(self.label_table if label_mode else self.table).currentRow()
        target=parts[row]["page_id"] if 0<=row<len(parts) else ""
        by_id={r.page_id:r for r in self.host.records}
        records=[by_id[p["page_id"]] for p in parts if p["page_id"] in by_id]
        idx=next((i for i,r in enumerate(records) if r.page_id==target),0)
        open_editor(self.host,records,idx,self)

    def build_labels(self):
        root=self.tab("仅面单整理")
        self.label_totals=label("","numbers")
        root.addWidget(self.label_totals)
        hint=label("按相同品名、规格、编码和商品组合归组。缺少的外部字段留空，待核只列原因。导入订单或装箱表后，唯一匹配的面单自动转到「包裹分单」。","note")
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.label_table=grid(root,["分组","状态","运单号","商品 / 规格 × 件数","编码","明细号","平台 / 店铺","原页号"])
        bar=row(root)
        self.action(bar,"共同来源",self.common_source)
        self.action(bar,"撤回来源",lambda:self.common_source(True))
        self.action(bar,"确认映射",self.map_label)
        self.action(bar,"撤回映射",lambda:self.map_label(True))
        bar.addStretch()
        self.action(bar,"面单去广告",self.edit_layout)
        self.action(bar,"同步分组顺序",self.order_preview)
        self.action(bar,"撤销",self.undo)
        self.action(bar,"导出整理表",self.export_preview,True)

    def prefer_labels(self):
        if self.labels and len(self.labels)==len(self.parcels):
            self.tabs.setCurrentIndex(4)

    def render_labels(self):
        ready=[p for p in self.labels if not p["issue"]]
        groups={p["group"] for p in ready}
        qty=sum(int(r["qty"]) for p in ready for r in p["items"])
        self.label_totals.setText(f"可整理   {len(ready)} 张   /   {len(groups)} 组   /   {qty} 件      ·      待核   {len(self.labels)-len(ready)} 张      ·      仅供整理，未入批、未发货")
        values=[]
        for p in self.labels:
            lines=p["items"]
            x=lines[0]
            combo="  /  ".join((r["product"] or "缺品名")+" "+r["spec"]+" ×"+(r["qty"] or "?") for r in lines)
            values.append([p["group"] or "待核",p["issue"] or "待补表",x["tracking"],combo,
                           " / ".join(r["sku"] or "—" for r in lines),
                           " / ".join(r.get("line","") or "—" for r in lines),
                           " / ".join(filter(None,[x["platform"],x["shop"]])),p["page"]])
        populate(self.label_table,values)
        fit(self.label_table,[72,146,170,0,94,70,115,70])
        for i,p in enumerate(self.labels):
            self.label_table.item(i,1).setForeground(QColor("#ac480e" if p["issue"] else "#087564"))

    def common_source(self,remove=False):
        if remove:
            sources=self.desk.settings("label_source")
            ids={p["page_id"] for p in self.parcels if p["page_id"] in sources}
            values=dict(platform="",shop="")
            msg=f"撤回当前未入批的 {len(ids)} 张面单的共同来源，重新核对订单？"
        else:
            ids={p["page_id"] for p in self.labels}
            values=editor(self,"仅适用于同一平台、同一家店的待关联面单",("platform","shop"),{})
            if values is None:
                return
            if not all(values.values()):
                raise ValueError("请同时填写平台和店铺")
            msg=f"全部 {len(ids)} 张未关联面单均来自 {values['platform']} / {values['shop']}？混合店铺请取消，直接导入装箱表。"
        if not ids:
            raise ValueError("当前没有适用的面单")
        if ask(self,"核对共同来源",msg):
            self.desk.assign_source(ids,**values)
            self.sync()
            self.refresh()
            self.status.setText(f"已更新 {len(ids)} 张面单的共同来源。")

    def map_label(self,remove=False):
        lines=self.current(self.label_table,self.labels)["items"]
        i=0
        if len(lines)>1:
            choices=[f'{j+1} · {r["_raw"]}' for j,r in enumerate(lines)]
            choice,ok=QInputDialog.getItem(self,"商品映射","选择商品原文",choices,0,False)
            if not ok:
                return
            i=choices.index(choice)
        self.change_alias(lines[i],remove)

    def checked_preview(self):
        if self.labels!=self.desk.label_preview(self.desk.db.load_active_pages()):
            self.refresh()
            raise ValueError("面单已变化，请重新核对")
        return [p["page_id"] for p in self.labels if not p["issue"]]

    def order_preview(self):
        ordered=self.checked_preview()
        if not ordered:
            raise ValueError("没有可整理的面单")
        self.apply_order(ordered)
        self.status.setText(f"已按分组排列 {len(ordered)} 张面单，其余位置保持不变。可撤销，未入批。")

    def export_preview_to(self,path):
        self.checked_preview()
        export_label_preview(self.labels,path)
        self.status.setText(f"已导出整理表 · {Path(path).name}，待核单独列示。")

    def export_preview(self):
        path,_=QFileDialog.getSaveFileName(self,"导出整理资料（未入批）","仅整理-待补表.xlsx","Excel (*.xlsx)")
        if path:
            self.export_preview_to(path)

    def build_products(self):
        root=self.tab("商品管理")
        root.addWidget(label("按平台与店铺确认别名。原始商品保留，撤销映射只影响未确认的包裹。","note"))
        self.catalog_table=grid(root,["平台","店铺","商品原文","原规格","统一编码","商品名","规格","明细号","来源","订单号","原表","原行","明细号"])
        tail=row(root)
        self.action(tail,"店铺商品库",self.library,True)
        self.action(tail,"修正建议",self.suggestions)
        self.action(tail,"确认商品映射",self.alias)
        self.action(tail,"撤回映射",lambda:self.alias(True))
        tail.addStretch()
        self.action(tail,"修订明细",self.edit_line)
        menu_action(self,tail,"明细操作",[("恢复原文",lambda:self.edit_line(True)),("排除重复行",self.exclude),("找回排除行",self.restore_excluded)])

    def build_batches(self):
        root=self.tab("批次记录")
        self.report_note=label("批次确认时锁定顺序和商品。可核对导出或按快照重导。","numbers")
        root.addWidget(self.report_note)
        self.history=grid(root,["选中","批次","状态","订单","包裹","件数","补打","确认时间","分单顺序"])
        top=row(root)
        self.action(top,"全选",lambda:tick(self.history,True))
        self.action(top,"取消全选",lambda:tick(self.history,False))
        self.action(top,"核对导出",lambda:self.task("这个批次导出齐了吗"))
        self.action(top,"查看明细",self.inspect)
        self.action(top,"选中面单",self.select_labels)
        if runtime.formal():
            self.action(top,"标记已打印",lambda:self.mark("已打印"))
            self.action(top,"登记补打",lambda:self.mark("补打"))
            self.action(top,"标记已发",lambda:self.mark("已发"))
        top.addStretch()
        menu_action(self,top,"单项导出",[("按批导出 Excel",self.export),("顺序面单",self.export_labels)])
        self.action(top,"整批导出",self.export_all,True)
        root.addWidget(label("每批一个文件，含运单清单、发货明细、拣货汇总和纯运单。试用仅做模拟，正式登记仅保存在本地。","note"))

    def build_tools(self):
        root=self.tab("工具")
        for title,desc,fn in [
            ("排单与原件核验","返回面单列表，检查商品待核、人工核正或手动打印。",lambda:self.open_page(0)),
            ("排序与规则","可用优先级："+ "、".join(RULES.values())+"。在包裹分单页预览并保存。",lambda:self.tabs.setCurrentIndex(0)),
            ("本地读商品","框选一行，离线 OCR 只读字。结果经核对后手动录入。",lambda:self.read_image(False)),
            ("DeepSeek 读商品","打开识别设置，核对脱敏裁片、用量和候选。",lambda:self.host.open_recognition(self)),
            ("DeepSeek 核规则","可选。仅发送已通过本地白名单的分单句子，核对后预览。",self.cloud_rule),
            ("AI 文档助手","原有运单读取与审查。商品候选需另行核对。",lambda:self.open_page(4)),
            ("热敏画板","使用原有纸型和打印设置。",lambda:self.open_page(5)),
            ("打印发货簿","查看旧打印归档和历史记录。",lambda:self.open_page(2)),
            ("设备与设置","查看本机 OCR 和设备状态。",lambda:self.open_page(3)),
        ]:
            bar=row(root)
            self.action(bar,title,fn)
            bar.addWidget(label(desc,"note"),1)
        root.addStretch()

    def open_page(self,index):
        if self.flow.job:
            return
        self.host.show()
        self.host.activateWindow()
        self.accept()
        self.host.switch_page(index)

    def sync(self):
        changed=self.desk.reconcile(self.host.records)
        return self.show_committed(changed)

    def show_committed(self,changed):
        model=self.host.table_model
        if len(changed)>30 and not model.mutations_paused:
            replacements={r.page_id:r for r in changed}
            for rec in changed:
                old=model.get_record(rec.page_id)
                rec.selected=bool(old and old.selected and not rec.needs_review and rec.batch_state=="pending")
            model.set_records([replacements.get(r.page_id,r) for r in self.host.records])
        else:
            for rec in changed:
                model.update_record_in_place(rec)
        return len(changed)

    def plan_tables(self,tables,interactive):
        saved=self.desk.settings("template")
        planned=[]
        for table in tables:
            stored=table.propose(saved)
            defaults={}
            remember=False
            reuse=(stored.get("headers")==table.headers and stored.get("scope")
                   and not self.recheck.isChecked() and not getattr(self.flow,"supplement",False)
                   and not any(stored.get("defaults",{}).values()))
            if interactive and not reuse:
                dialog=MappingDialog(self,table.path,table.headers,table.rows,defaults,stored,table.options(saved))
                result=dialog.exec()
                dialog.deleteLater()
                if not result:
                    return []
                profile,defaults=dialog.mapped()
                remember=dialog.remember.isChecked()
                if remember:
                    key,value=table.profile(profile,defaults)
                    if key:
                        saved[key]=value
            else:
                profile=stored
            planned.append((table,profile,defaults,remember))
        return planned

    def ingest_paths(self,paths,interactive=False):
        planned=self.plan_tables([OrderTable.read(p) for p in paths],interactive)
        if not planned:
            return 0
        count,changed=import_tables(self.desk,planned,self.host.records)
        n=self.show_committed(changed)
        self.refresh()
        self.status.setText(f"新增 {count} 条订单明细，更新 {n} 张面单。相同明细不会重复计入。")
        return count

    def import_files(self):
        paths,_=QFileDialog.getOpenFileNames(self,"选择订单或装箱表","","Excel / CSV (*.csv *.xlsx *.xlsm)")
        if paths:
            self.flow.start(paths)

    def import_mixed(self):
        paths,_=QFileDialog.getOpenFileNames(self,"一起选择面单、订单表和装箱表","",
            "订单与面单 (*.csv *.xlsx *.xlsm *.xps *.oxps *.prn *.raw *.spl *.tspl *.zpl *.epl *.cpcl)")
        if paths:
            self.flow.start(paths)

    def locate(self):
        page=self.current(self.table,self.preview)["page_id"]
        if not page:
            raise ValueError("尚未唯一关联面单，请先核对运单、包裹及店铺")
        self.open_page(0)
        self.host.edt_search.clear()
        self.host.proxy_model.reset_filters()
        self.host._sync_status_pills_ui("all")
        self.host.set_drawer_visible(True,user_action=True)
        if not self.host.table_view.select_page_id(page,scroll=True):
            self.host.toast.warning("页面已变化，请重新定位")

    def export_all(self):
        ids=[self.logs[i]["id"] for i in selected(self.history)]
        if not ids:
            raise ValueError("请勾选批次")
        dest=QFileDialog.getExistingDirectory(self,"选择按批导出目录",str(self.host.dirs["exports"]))
        if dest:
            self.flow.export(ids,dest)

    def import_labels(self):
        paths,_=QFileDialog.getOpenFileNames(self,"选择面单","","面单 (*.xps *.oxps *.prn *.raw *.spl *.tspl *.zpl *.epl *.cpcl)")
        if paths:
            self.flow.start(paths)

    def refresh(self,*_):
        self.parcels=self.desk.pending(self.host.records)
        if hasattr(self.host,"refresh_goods_review"):
            self.host.refresh_goods_review(self.parcels)
        self.logs=self.desk.batches()
        self.refresh_counts()
        self.labels=self.desk.label_preview(self.host.records,self.parcels)
        ids={p["page_id"] for p in self.labels}
        self.unlinked=[r for r in self.host.records if r.page_id in ids]
        self.parcels.extend(dict(p,issue=p["issue"] or "待关联订单，可仅面单整理") for p in self.labels)
        self.tabs.setTabText(4,f"仅面单整理 · {len(self.labels)}" if self.labels else "仅面单整理")
        if self.tabs.currentIndex()==4:
            self.render_labels()
        wave=self.wave.currentText()
        self.wave.blockSignals(True)
        self.wave.clear()
        self.wave.addItems(["全部批次"]+sorted({r["wave"] for p in self.parcels for r in p["items"] if r["wave"]}))
        self.wave.setCurrentText(wave)
        self.wave.blockSignals(False)
        preset=self.preset.currentText()
        self.preset.clear()
        self.preset.addItems(["默认分单"]+list(self.desk.settings("rule")))
        self.preset.setCurrentText(preset)
        self.render_queue()
        if self.tabs.currentIndex()==1:
            self.catalog=[r for p in self.parcels if not p.get("orphan") for r in p["items"]]
            with self.desk.db.batch_transaction() as con:
                raw={r["id"]:json.loads(r["raw"]) for r in con.execute("SELECT id,raw FROM dispatch_input WHERE disabled=0")}
            populate(self.catalog_table,[[r["platform"],r["shop"],raw[r["_id"]]["product"],raw[r["_id"]]["spec"],
                     r["sku"],r["product"],r["spec"],r.get("line",""),r["source"],r["order"],
                     r.get("_origin",{}).get("file",""),r.get("_origin",{}).get("row",""),r["line"]] for r in self.catalog])
            fit(self.catalog_table,[75,98,0,91,88,0,90,72,89,None,None,68,None])
            for n,r in enumerate(self.catalog):
                self.catalog_table.item(n,11).setToolTip(r.get("_origin",{}).get("file","")+"　订单 "+r["order"])
        if self.tabs.currentIndex()==2:
            populate(self.history,[["",b["name"],b["status"],*summarize(b["parcels"]),
                      sum(p["reprints"] for p in b["parcels"]),b["created"].replace("T"," "),
                      " › ".join(RULES[k] for k in b["rule"] if k in RULES)] for b in self.logs],[False]*len(self.logs))
            fit(self.history,[52,0,77,70,70,70,70,177,0])

    def render_queue(self,*_):
        old_index=self.table.currentRow()
        old_key=self.preview[old_index]["key"] if 0<=old_index<len(self.preview) else ""
        keep=not self.proof.isHidden()
        scroll=self.table.verticalScrollBar().value()
        wave=self.wave.currentText() if self.wave.currentIndex()>0 else ""
        term=self.search.text().strip().casefold()
        parts=[p for p in self.parcels if (not wave or any(r["wave"]==wave for r in p["items"]))
            and (not term or any(term in str(r[k]).casefold() for r in p["items"] for k in COLUMNS if k!="location"))]
        n,m,q=summarize(parts)
        fields=GROUP_FIELDS[self.grouping.currentText()]
        batches={group_key(p,fields) for p in parts if not p["issue"]}
        self.totals.setText(f"当前范围　{len(parts)} 包　　 可入批　{m} 包 / {q} 件　 共 {len(batches)} 批　　 待核　{len(parts)-m} 包")
        self.update_overview(parts,m,q,batches)
        self.hits.setText(rule_stats(parts,self.rule))
        f=self.filter.currentIndex()
        original={r.page_id:r.orig_order or i for i,r in enumerate(self.host.records,1)}
        parts.sort(key=lambda p:original.get(p["page_id"],len(original)+1))
        self.preview=sort_parcels([p for p in parts if (f==0 or bool(p["issue"])==(f==1))
            and (not self.issue_kind or reason(p)==self.issue_kind)],self.rule)
        if self.priority:
            order={k:n for n,k in enumerate(self.priority)}
            ordered=iter(sorted((p for p in self.preview if p["key"] in order),key=lambda p:order[p["key"]]))
            self.preview=[next(ordered) if p["key"] in order else p for p in self.preview]
        self.categories.setVisible(f==1)
        if f==1:
            from collections import Counter
            counts=Counter(reason(p) for p in parts if p["issue"])
            self.categories.clear()
            self.categories.addItem(f"全部原因（{sum(counts.values())}）","")
            if self.issue_kind:
                counts.setdefault(self.issue_kind,0)
            for kind,num in counts.items():
                self.categories.addItem(f"{kind}（{num}）",kind)
            self.categories.setCurrentIndex(max(0,self.categories.findData(self.issue_kind)))
        self.empty.setVisible(not self.preview)
        self.empty.setText("没有符合条件的包裹，请调整筛选。" if self.parcels else
            "待处理已清空。可到批次记录核对导出。" if self.logs else "拖入面单与表格，或点击右上方「导入文件」。")
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self.preview))
        offsets={}
        target=-1
        visible=[]
        for i,p in enumerate(self.preview):
            if p["key"]==old_key:
                target=i
            items=p["items"]
            first=items[0]
            unique=lambda k:"、".join(dict.fromkeys(r[k] for r in items))
            combo="  /  ".join((r["product"] or "缺品名")+" "+r["spec"]+" ×"+(r["qty"] or "?") for r in items)
            if len(items)==1:
                combo=(first["product"] or "缺品名")+"   "+first["spec"]
            if first.get("_memory"):
                combo+="  ·  记忆"
            qty=str(sum(int(r["qty"]) for r in items)) if all(re.fullmatch(r"[1-9]\d{0,7}",r["qty"]) for r in items) else "待核"
            key=group_key(p,fields)
            offsets[key]=offsets.get(key,0)+int(not p["issue"] and p["key"] not in self.omitted)
            before=original.get(p["page_id"],"—")
            after=offsets[key] if not p["issue"] and p["key"] not in self.omitted else "—"
            values=["",reason(p),first["tracking"],unique("shop"),first["wave"] or "未分批",combo,qty,
                    unique("line"),f"{before}  →  {after}",unique("order")]
            stamp=(tuple(values),p["key"],p["issue"],p["key"] in self.omitted,first["carrier"],unique("order"))
            visible.append(stamp)
            if i<len(self._visible_rows) and stamp==self._visible_rows[i]:
                continue
            for j,v in enumerate(values):
                cell=self.table.item(i,j)
                if cell is None:
                    cell=QTableWidgetItem()
                    self.table.setItem(i,j,cell)
                    if j==6:
                        cell.setTextAlignment(Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter)
                if cell.text()!=v:
                    cell.setText(v)
                    cell.setToolTip(v)
                if j==0:
                    if p["issue"]:
                        cell.setData(Qt.ItemDataRole.CheckStateRole,None)
                        cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                    else:
                        cell.setFlags(cell.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                        cell.setCheckState(Qt.CheckState.Unchecked if p["key"] in self.omitted else Qt.CheckState.Checked)
                if j==1:
                    cell.setForeground(QColor("#914209" if p["issue"] else "#086859"))
                    cell.setToolTip(p["issue"] or "通过核对")
                if j==5:
                    font=cell.font()
                    font.setWeight(font.Weight.DemiBold)
                    cell.setFont(font)
                    if first.get("_memory"):
                        cell.setToolTip(f'{v}　同店记忆　{first["platform"]} / {first["shop"]}　人工核正 #{first["_memory"]["example"]}')
                if j==2:
                    cell.setToolTip(v+"　"+first["carrier"]+"　订单 "+unique("order"))
        self._visible_rows=visible
        if target<0 and keep and self.preview:
            target=min(max(old_index,0),len(self.preview)-1)
        self.table.setCurrentCell(target,1)
        self.table.verticalScrollBar().setValue(scroll)
        self.table.setUpdatesEnabled(True)
        self.table.blockSignals(False)
        if keep and target>=0:
            self.proof_for_row()
        else:
            self.close_proof(False)
        self.update_selection()
        self.sync_home()

    def update_selection(self):
        checked=[p for p in self.preview if not p["issue"] and p["key"] not in self.omitted]
        count=len(checked)
        self.selection_note.setText(f"已选 {count} 包　{summarize(checked)[2]} 件")
        self.export_button.setEnabled(bool(count))
        self.export_button.setToolTip("仅导出勾选的正常包" if count else "请切换到全部或正常，勾选已通过核对的包裹")

    def remember_check(self,item):
        if item.column()!=0 or not 0<=item.row()<len(self.preview):
            return
        p=self.preview[item.row()]
        if not p["issue"]:
            self._visible_rows[item.row()]=None
            if item.checkState()==Qt.CheckState.Checked:
                self.omitted.discard(p["key"])
            else:
                self.omitted.add(p["key"])
            self.update_selection()
            if not hasattr(self,"check_refresh"):
                from PySide6.QtCore import QTimer
                self.check_refresh=QTimer(self)
                self.check_refresh.setSingleShot(True)
                self.check_refresh.timeout.connect(self.render_queue)
            self.check_refresh.start(100)

    def uncheck_all(self):
        self.omitted.update(p["key"] for p in self.preview if not p["issue"])
        self.render_queue()

    def choose_valid(self):
        self.omitted.difference_update(p["key"] for p in self.preview if not p["issue"])
        self.render_queue()

    def current(self,table,rows):
        if table.currentRow()<0 or table.currentRow()>=len(rows):
            raise ValueError("请先点选一行")
        return rows[table.currentRow()]

    def remember_goods(self):
        from .goods_fix import open_fix
        open_fix(self)

    def edit_row(self):
        p=self.current(self.table,self.preview)
        if p.get("orphan"):
            self.from_label(p["page_id"])
            return
        rows=p["items"]
        i=0
        if len(rows)>1:
            choices=[f'{i+1} · {r["order"]} · {r["product"]} {r["spec"]} × {r["qty"]}' for i,r in enumerate(rows)]
            choice,ok=QInputDialog.getItem(self,"包裹内有多行商品","选择要核正的明细",choices,0,False)
            if not ok:
                return
            i=choices.index(choice)
        self.edit_line(ident=rows[i]["_id"])

    def edit_line(self,restore=False,ident=None):
        if ident is None:
            ident=self.current(self.catalog_table,self.catalog)["_id"]
        raw,current=self.desk.source(ident)
        if restore:
            if not ask(self,"恢复原文","确认恢复为导入时的整行数据？"):
                return
            changes=None
        else:
            changes=editor(self,"按原件核正 · 件数须为本包装入量",[k for k in COLUMNS if k not in ("source","location")],current)
            if changes is None:
                return
            changes={k:v for k,v in changes.items() if current.get(k)!=v}
            if not changes:
                self.status.setText("没有变更，保留原始数量依据。")
                return
            if "qty" in changes and changes["qty"] and not ask(self,"核对数量","确认新件数来自此包的实际装箱记录？"):
                return
            if self.desk.source(ident)[1]!=current:
                raise ValueError("明细已变化，请重新核对")
        self.desk.revise(ident,changes)
        self.sync()
        self.refresh()

    def from_label(self,page_id=None):
        if not self.unlinked:
            raise ValueError("没有待关联的面单")
        labels=[f"{i+1} · {r.carrier} · {r.tracking_no} · {r.product_info or '缺商品'}" for i,r in enumerate(self.unlinked)]
        if page_id:
            rec=next(r for r in self.unlinked if r.page_id==page_id)
        else:
            choice,ok=QInputDialog.getItem(self,"从面单建包","优先导入订单表。仅补录可核对的面单。",labels,0,False)
            if not ok:
                return
            rec=self.unlinked[labels.index(choice)]
        preview=next(p for p in self.labels if p["page_id"]==rec.page_id)
        first=preview["items"][0]
        defaults={k:first[k] for k in ("carrier","tracking","platform","shop","parcel")}
        lines=[]
        for i,item in enumerate(preview["items"],1):
            defaults.update({k:item[k] for k in (*FIELDS,"qty")})
            values=editor(self,f"核实本包装入量 · 第 {i} 行",("platform","shop","order","tracking","carrier",
                "parcel","sku","product","spec","qty","wave","urgent"),defaults)
            if values is None:
                return
            if values["tracking"]!=rec.tracking_no:
                raise ValueError("请先在面单列表核正运单号")
            defaults.update(values)
            lines.append(dict(values,source="面单核正",packing="1"))
        self.desk.ingest(lines)
        self.sync()
        self.refresh()

    def exclude(self):
        ident=self.current(self.catalog_table,self.catalog)["_id"]
        if ask(self,"排除明细","核对过原始数量后再排除这一行。确认排除？"):
            self.desk.revise(ident,disable=True)
            self.sync()
            self.refresh()

    def restore_excluded(self):
        with self.desk.db.batch_transaction() as con:
            raw={r["id"]:json.loads(r["raw"]) for r in con.execute("SELECT id,raw FROM dispatch_input WHERE disabled=1")}
        if not raw:
            raise ValueError("没有被排除的明细")
        options=[f'{ident} · {r["shop"]} · {r["order"]} · {r["product"]}' for ident,r in raw.items()]
        value,ok=QInputDialog.getItem(self,"恢复排除行","恢复为原始导入明细",options,0,False)
        if ok:
            self.desk.revise(list(raw)[options.index(value)])
            self.sync()
            self.refresh()

    def alias(self,remove=False):
        rec=self.current(self.catalog_table,self.catalog)
        self.change_alias(rec,remove)

    def change_alias(self,rec,remove):
        if not rec["platform"] or not rec["shop"] or not (rec["sku"] or rec["product"]):
            raise ValueError("先核对平台、店铺与商品")
        values=None if remove else editor(self,"确认此店铺同名、同编码和规格的映射",FIELDS,rec)
        if not remove and not values:
            return
        if not remove and not values.get("product"):
            raise ValueError("商品名不能为空")
        count=sum(r["_alias"]==rec["_alias"] for p in self.parcels for r in p["items"])
        if ask(self,"影响范围",f"更新当前 {count} 行及以后相同商品的映射？"):
            key=rec["_alias"]
            before=set_alias(self.desk,key,values)
            self.alias_prior=(key,before,(self.desk.settings("alias").get(key),self.desk.settings("inactive_alias").get(key)))
            self.sync()
            self.refresh()

    def library(self):
        from .product_library import ProductLibrary
        ProductLibrary(self).exec()

    def suggestions(self):
        from .product_library import ProductLibrary
        ProductLibrary(self,show_suggestions=True).exec()

    def retry(self):
        page=self.current(self.table,self.preview)["page_id"]
        if not page:
            raise ValueError("该包裹没有唯一关联面单，请先检查订单或导入面单")
        if self.host.reprocess_page_by_id(page):
            self.status.setText("已提交本地识别，结束后将刷新。")

    def pick_rule(self,*_):
        self.set_rule(self.desk.settings("rule").get(self.preset.currentText(),DEFAULT))

    def set_rule(self,fields,save_undo=True):
        fields=valid_rule(fields)
        if save_undo:
            self.prior=("rule",self.rule)
        self.priority=()
        self.rule=list(fields)
        self.prompt.setText("、".join(RULES[k] for k in fields))
        self.render_queue()
        self.status.setText("预览优先级  ·  "+" → ".join(RULES[k] for k in fields)+"    待核不入批。")

    def preview_rule(self):
        self.set_rule(translate_rule(self.prompt.text()))

    def save_rule(self):
        self.preview_rule()
        name,ok=QInputDialog.getText(self,"保存分单方案","请输入名称")
        if ok and name.strip():
            if name.strip()=="默认分单":
                raise ValueError("请换一个名称")
            if name.strip() in self.desk.settings("rule") and not ask(self,"重名","覆盖原方案？"):
                return
            self.desk.save("rule",name.strip(),self.rule)
            self.refresh()
            self.preset.setCurrentText(name.strip())

    def undo(self):
        if not self.prior:
            self.status.setText("当前没有可撤销的修订或排序。")
            return
        kind,value=self.prior
        if kind=="priority":
            self.priority=value
            self.render_queue()
            self.status.setText("已撤销商品优先顺序。")
        elif kind=="goods":
            from ..goods_memory import undo
            self.show_committed(undo(self.desk,value))
            self.refresh()
            self.status.setText("已撤销同类修订与本次新增记忆。")
        elif kind=="scope":
            self._wave_scope=None
            fields,wave,mode,search,kind=value
            self.wave.setCurrentIndex(wave)
            self.filter.setCurrentIndex(mode)
            self.search.setText(search)
            self.issue_kind=kind
            self.set_rule(fields,False)
            self.status.setText("已恢复原筛选和规则。")
        elif kind=="rule":
            self.set_rule(value,False)
        else:
            self.reorder(*value)
        self.prior=None
        self.sync_home()

    def checked_parcels(self):
        if self.rule!=translate_rule(self.prompt.text()):
            raise ValueError("分单方案已修改，请先预览")
        parcels=[self.preview[i] for i in selected(self.table)]
        if not parcels or any(p["issue"] or not p["page_id"] for p in parcels):
            raise ValueError("请只勾选已通过核对的包裹")
        return parcels

    def reorder(self,expected,ordered):
        ids=set(expected)
        by_id={r.page_id:r for r in self.host.records}
        if self.host.table_model.mutations_paused or [k for k in by_id if k in ids]!=expected or not (
                self.desk.db.reorder_document_pages(expected,ordered)):
            raise ValueError("面单已变化、锁定或在处理中，请刷新核对")
        swapped=iter(by_id[k] for k in ordered)
        self.host.table_model.reorder_records([next(swapped) if r.page_id in ids else r
                                               for r in self.host.records],emit_order=False)

    def order_labels(self):
        ordered=[p["page_id"] for p in self.checked_parcels()]
        if not all(ordered):
            raise ValueError("有包裹缺少关联面单，请先导入或取消勾选。")
        self.apply_order(ordered)

    def apply_order(self,ordered):
        ids=set(ordered)
        expected=[r.page_id for r in self.host.records if r.page_id in ids]
        self.reorder(expected,ordered)
        self.prior=("order",(ordered,expected))
        self.status.setText(f"已同步 {len(ids)} 张面单，可以撤销。")

    def confirm_named(self,name):
        parcels=self.checked_parcels()
        bid=self.desk.confirm(name,parcels,self.rule)
        self.host.table_model.set_page_ids_selected([p["page_id"] for p in parcels if p["page_id"]],False)
        self.prior=None
        self.refresh()
        self.tabs.setCurrentIndex(2)
        self.history.item(0,0).setCheckState(Qt.CheckState.Checked)
        self.status.setText(f"已固定批次「{name}」。可按快照导出清单和顺序面单。")
        return bid

    def confirm(self):
        parcels=self.checked_parcels()
        n,m,q=summarize(parcels)
        msg=f"确认后锁定 {n} 单 {m} 包 {q} 件。"
        name,ok=QInputDialog.getText(self,"确认发货批次" if runtime.formal() else "模拟确认批次",msg+"\n请输入唯一批次名",text=self.wave.currentText() if self.wave.currentIndex()>0 else "")
        if ok:
            if parcels!=self.checked_parcels():
                raise ValueError("核对结果已变化，请重新确认")
            self.confirm_named(name)

    def select_labels(self):
        batch=self.current(self.history,self.logs)
        ids=[p["page_id"] for p in batch["parcels"]]
        active={r.page_id:r for r in self.host.records}
        if any(k not in active or not active[k].is_printable for k in ids):
            raise ValueError("有面单未关联或已归档，请核对原件和发货簿")
        if batch["status"]!="待发" and not ask(self,"补打提醒","该批次已登记打印或发货，仍选中以供补打？"):
            return
        self.host.table_model.set_page_ids_selected(list(active),False)
        self.host.table_model.set_page_ids_selected(ids,True)
        self.open_page(0)
        self.host.toast.info("已单独选中本批面单。请清除搜索和状态筛选后核对张数。")

    def inspect(self):
        batch=self.current(self.history,self.logs)
        dlg=QDialog(self)
        dlg.resize(925,490)
        dlg.setWindowTitle(batch["name"]+" · 确认时明细")
        root=QVBoxLayout(dlg)
        lines=grid(root,["序","平台","店铺","订单","运单","明细号","商品编码","品名","规格","件数","来源"])
        populate(lines,[[i]+[r[k] for k in ("platform","shop","order","tracking","line","sku","product","spec","qty","source")]
                        for i,p in enumerate(batch["parcels"],1) for r in p["items"]])
        dlg.exec()

    def mark(self,kind):
        batch=self.current(self.history,self.logs)
        key=""
        if kind=="补打":
            options=[f'{i} · {p["items"][0]["tracking"]}' for i,p in enumerate(batch["parcels"],1)]
            value,ok=QInputDialog.getItem(self,"登记补打","指定本次已补打的包裹",options,0,False)
            if not ok:
                return
            key=batch["parcels"][options.index(value)]["key"]
        if ask(self,"仅本地登记",f"确认登记「{batch['name']}」{kind}？不会触发打印或发货。"):
            self.desk.event(batch["id"],kind,key)
            self.refresh()

    def export_to(self,folder,labels=False):
        ids={self.logs[i]["id"] for i in selected(self.history)}
        batches=[b for b in self.desk.batches() if b["id"] in ids]
        if not batches:
            raise ValueError("请勾选要导出的批次")
        paths=[]
        for batch in batches:
            base=re.sub(r'[\\/:*?"<>|\x00-\x1f]',"_",batch["name"])[:60]+"-"+batch["id"][:8]
            suffix=".xps" if labels else ".xlsx"
            path=Path(folder)/(base+suffix)
            i=1
            while path.exists():
                i+=1
                path=Path(folder)/(base+f"-{i}"+suffix)
            if labels:
                self.desk.export_labels(batch,path)
            else:
                export_batch(batch,path)
            paths.append(path)
            self.status.setText(f"已导出 {len(paths)} / {len(batches)} 批到 {folder}")
        return paths

    def export(self,labels=False):
        folder=QFileDialog.getExistingDirectory(self,"选择按批保存的文件夹")
        if folder:
            self.export_to(folder,labels)

    def export_labels(self):
        self.export(True)

    def request_once(self,what,request):
        from ..dispatch_ai import DeepSeek
        from PySide6.QtCore import QTimer
        from threading import Thread
        if self.remote is None:
            self.remote=DeepSeek(gateway=self.host.recognition)
        if not ask(self,"本次允许外发至 DeepSeek？",what+f"\n将消耗 API 额度。剩余 {self.remote.remaining} 次，12 秒超时，失败不重试。"):
            return None
        result=[]
        def run():
            try:
                result.append(request(self.remote))
            except Exception as exc:
                result.append(exc)
        wait=QDialog(self)
        wait.setWindowTitle("核对中")
        QVBoxLayout(wait).addWidget(label("正在请求候选。关闭窗口仅丢弃本次结果。"))
        timer=QTimer(wait)
        timer.timeout.connect(lambda:wait.accept() if result else None)
        timer.start(100)
        QTimer.singleShot(12500,wait,wait.reject)
        Thread(target=run,daemon=True).start()
        ok=wait.exec()
        timer.stop()
        wait.deleteLater()
        if not ok or not result:
            self.status.setText("请求已超时或取消，已保留原值。")
            return None
        if isinstance(result[0],Exception):
            raise result[0]
        return result[0]

    def cloud_rule(self):
        text=self.prompt.text()
        local=translate_rule(text)
        fields=self.request_once("仅发送规则文字\n"+text,lambda api:api.rule(text,confirmed=True))
        if fields:
            self.status.setText("模型与本地解析一致，仍需手动预览。" if fields==local else
                                "模型与本地规则不一致，不采用模型输出。请手动核对。")

    def read_image(self,remote,rec=None):
        from ..document_source import LocalBook
        from .document_assistant import _CropDialog
        from ..mdparse import _is_non_product_line
        from ..ocr_engine import get_default_ocr_manager
        from PIL import Image
        from io import BytesIO
        recs=[r for r in self.host.records if r.source_path and r.batch_state=="pending" and not r.is_archived_reloaded]
        if not recs:
            raise ValueError("请先导入待核面单")
        if rec is None:
            choices=[f"{i} · {r.tracking_no or '缺单号'} · 页 {r.page_index}" for i,r in enumerate(recs,1)]
            choice,ok=QInputDialog.getItem(self,"选择原件","商品候选只供人工核对",choices,0,False)
            if not ok:
                return
            rec=recs[choices.index(choice)]
        with LocalBook(Path(rec.source_path)) as source:
            if source.digest!=rec.file_sha256:
                raise ValueError("面单文件已变化，请重新导入")
            image=source.preview(rec.page_index)
        if image is None:
            raise ValueError("此原件无法渲染")
        dialog=_CropDialog(image,self,goods=True,offline=not remote)
        if not dialog.exec() or dialog.evidence is None:
            dialog.deleteLater()
            return
        crop=dialog.evidence
        dialog.deleteLater()
        if remote:
            text=self.request_once("仅发送刚确认的商品裁片。",lambda api:api.read_goods(crop,confirmed=True))
        else:
            with Image.open(BytesIO(crop.payload)) as image:
                candidate=get_default_ocr_manager().recognize_pil(image,verbatim=True)
            if not candidate.ok:
                raise ValueError("本地 OCR 不可用，请核对订单表")
            text=" ".join(r.text for r in candidate.items if r.score>=.83)
            if not text or _is_non_product_line(text):
                raise ValueError("未读到清晰商品，请核对原件")
        if text:
            QInputDialog.getText(self,"候选 · 不自动写入","请对照原件核实后复制到核对明细。",text=text)
