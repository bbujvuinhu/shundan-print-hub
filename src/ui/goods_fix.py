"""选中一条修订，核看同店同规格的影响。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog,QVBoxLayout,QLineEdit,QCheckBox,QDialogButtonBox,QFormLayout
from ..goods_memory import propose,commit
from ..dispatch import FIELDS,LABEL
from .review import fit


class GoodsFix(QDialog):
    def __init__(self, owner, parcel):
        from .dispatch import grid,label,populate,row,button,tick
        super().__init__(owner)
        self.plan=propose(owner.desk,parcel,[p["key"] for p in owner.preview])
        rows=self.plan["rows"]
        first=rows[0]
        self.resize(min(owner.width()-60,890),min(owner.height()-42,590))
        self.setWindowTitle("核正商品")
        root=QVBoxLayout(self)
        root.addWidget(label(f'{first["platform"]}  /  {first["shop"]}    {first["wave"]}　同类 {len(rows)} 包',"numbers"))
        left=row(root)
        self.fields={}
        for key in FIELDS:
            col=QFormLayout()
            edit=self.fields[key]=QLineEdit(parcel.get("suggested",first[key]) if key=="product" else first[key])
            edit.setReadOnly(key=="spec" or (key=="sku" and bool(first[key])))
            edit.textChanged.connect(self.update_diff)
            col.addRow(LABEL[key],edit)
            left.addLayout(col)
        self.summary=label("","note")
        root.addWidget(self.summary)
        self.table=grid(root,["应用","运单","订单","原商品 · 规格","原编码","明细号","件数"])
        populate(self.table,[["",r["tracking"],r["order"],(r["product"] or "缺品名")+" · "+r["spec"],
                    r["sku"],r.get("line",""),r["qty"]] for r in rows],[i==0 for i in range(len(rows))],autosize=False)
        fit(self.table,[58,158,0,0,88,88,60])
        opts=row(root)
        self.remember=QCheckBox("记住此商品 · 同平台、店铺、规格和版式")
        opts.addWidget(self.remember)
        opts.addStretch()
        if len(rows)>1:
            button(opts,"选中同类",lambda:tick(self.table,True))
            button(opts,"仅本包",lambda:(tick(self.table,False),self.table.item(0,0).setCheckState(Qt.CheckState.Checked)))
        root.addWidget(label("仅对以后导入的同平台、同店铺、同规格，凭唯一货号或精确别名补缺。跳过的包裹不变，不记件数。","note"))
        self.notice=label("")
        self.notice.setWordWrap(True)
        self.notice.setStyleSheet("color:#994200")
        root.addWidget(self.notice)
        box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.ok=box.button(QDialogButtonBox.StandardButton.Ok)
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        box.accepted.connect(self.apply)
        box.rejected.connect(self.reject)
        root.addWidget(box)
        self.table.itemChanged.connect(self.update_diff)
        self.remember.toggled.connect(self.update_diff)
        self.update_diff()
        next((e for e in self.fields.values() if not e.text()),self.fields["product"]).setFocus()

    def update_diff(self,*_):
        from .dispatch import selected
        first=self.plan["rows"][0]
        self.value={k:e.text().strip() for k,e in self.fields.items()}
        self.ids=[self.plan["rows"][i]["_id"] for i in selected(self.table)]
        diff=[f'{LABEL[k]}   {first[k] or "未填"} → {v or "未填"}' for k,v in self.value.items() if first[k]!=v]
        self.summary.setText("　".join(diff) or "根据原件填写，件数与订单归属保持不变。")
        self.ok.setText(f"确认 {len(self.ids)} 包")
        self.ok.setEnabled(bool(self.ids and all(self.value.values()) and (diff or self.remember.isChecked())))

    def apply(self):
        owner=self.parent()
        try:
            ticket,changes=commit(owner.desk,self.plan,self.ids,self.value,self.remember.isChecked())
        except (ValueError,RuntimeError,OSError) as exc:
            self.notice.setText(str(exc))
            return
        owner.prior=("goods",ticket)
        owner.show_committed(changes)
        owner.refresh()
        owner.status.setText(f"已核正 {len(self.ids)} 包"+("，已记住此商品" if ticket["memory"] else "")+"。可撤销。")
        self.accept()


def open_fix(owner):
    d=GoodsFix(owner,owner.current(owner.table,owner.preview))
    d.exec()
    d.deleteLater()
