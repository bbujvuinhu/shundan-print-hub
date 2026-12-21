"""补表预览按包勾选，冲突只允许在普通导入时保留全新的待核原文。"""
from collections import Counter
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QCheckBox, QVBoxLayout, QPushButton, QTextBrowser
from ..supplement import describe
from .review import fit


class SupplementDialog(QDialog):
    def __init__(self, owner, draft, *, standalone=False, labels=False):
        from .dispatch import grid, populate, label, row
        super().__init__(owner)
        self.draft=draft
        self.setWindowTitle("补表差异预览")
        self.resize(min(owner.width()-24,1140),min(owner.height()-16,670))
        root=QVBoxLayout(self)
        counts=Counter(d.state for d in draft.items)
        self.eligible=[n for n,d in enumerate(draft.items) if d.state=="可补"]
        held=sum(d.fresh and d.state in ("冲突","未匹配") for d in draft.items)
        root.addWidget(label("按包核对　　"+"　　".join(f"{k} {counts[k]}" for k in
                            ("可补","无变化","冲突","受保护","未匹配")),"numbers"))
        tip=("同次选择的面单将在收表后解析，目前只与已有面单比对。新表可先收录，匹配通过后才可入批。"
             if labels else "按整包勾选。只补有据的空值，确认时复查原件、人工核正和锁。")
        root.addWidget(label(tip,"note"))
        self.table=grid(root,["选入","状态","运单号","原记录","表格候选","依据"])
        values=[]
        for d in draft.items:
            r=d.rows[0]
            values.append(["",d.state,r["tracking"],d.previous,describe(d.rows),d.reason])
        populate(self.table,values,[d.state=="可补" and not standalone for d in draft.items],autosize=False)
        fit(self.table,[52,93,173,0,0,0])
        for n,d in enumerate(draft.items):
            if d.state!="可补":
                cell=self.table.item(n,0)
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                cell.setData(Qt.ItemDataRole.CheckStateRole,None)
            self.table.item(n,1).setForeground(QColor("#086859" if d.state=="可补" else
                                                      "#914209" if d.state=="冲突" else "#526782"))
        self.detail=QTextBrowser()
        self.detail.setMaximumHeight(108)
        self.detail.setMinimumHeight(63)
        self.detail.setOpenLinks(False)
        self.table.currentCellChanged.connect(self.show_item)
        root.addWidget(self.detail)
        self.hold=QCheckBox(f"收录 {held} 包新明细，未匹配或冲突时保留待核")
        self.hold.setChecked(bool(held and not standalone))
        self.hold.setVisible(bool(held and not standalone))
        self.hold.toggled.connect(self.update_button)
        root.addWidget(self.hold)
        bottom=row(root)
        select=QPushButton("全选可补")
        select.clicked.connect(lambda:self.choose(True))
        clear=QPushButton("取消全选")
        clear.clicked.connect(lambda:self.choose(False))
        for btn in (select,clear):
            btn.setEnabled(bool(self.eligible))
            bottom.addWidget(btn)
        bottom.addStretch()
        self.box=QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel|QDialogButtonBox.StandardButton.Ok)
        self.ok=self.box.button(QDialogButtonBox.StandardButton.Ok)
        self.ok.setProperty("dispatchPrimary",True)
        self.ok.setAutoDefault(False)
        self.box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.box.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.box.accepted.connect(self.accept)
        self.box.rejected.connect(self.reject)
        bottom.addWidget(self.box)
        self.has_labels=labels
        self.table.itemChanged.connect(self.update_button)
        self.table.setCurrentCell(0,1)
        self.update_button()

    def show_item(self,n,*args):
        if n<0:
            return
        d=self.draft.items[n]
        lines=[f"{d.state}　{d.reason}","原记录　"+d.previous]
        for r in d.rows:
            o=r["_origin"]
            lines.append(f'{o["file"]} 第 {o["row"]} 行　{r["platform"]} / {r["shop"]}　订单 {r["order"]}　包裹 {r["parcel"]}'
                         f'　{o["quantity_column"]}　{describe([r])}')
        self.detail.setPlainText("\n".join(lines))

    def choose(self,on):
        self.table.blockSignals(True)
        for n in self.eligible:
            self.table.item(n,0).setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self.update_button()

    def selected(self):
        return [n for n in self.eligible if self.table.item(n,0).checkState()==Qt.CheckState.Checked]

    def update_button(self,*_):
        n=len(self.selected())
        self.ok.setEnabled(bool(n or self.hold.isChecked() or self.has_labels))
        self.ok.setText((f"确认补 {n} 包" if n else ("收表并导入面单" if self.has_labels else "收录表格原文") if self.hold.isChecked()
                         else "继续导入面单" if self.has_labels else "未选可补项")+
                        ("并存待核" if n and self.hold.isChecked() else ""))
