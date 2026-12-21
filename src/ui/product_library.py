"""店铺商品映射及人工纠正建议的审核界面。"""
from __future__ import annotations

import json
from PySide6.QtWidgets import (QComboBox, QDialog, QVBoxLayout,
                               QLineEdit, QTabWidget, QWidget)

from ..catalog import approve, set_alias, suggestions
from ..dispatch import FIELDS, alias_key
from .dispatch import ask, editor, grid, label, populate, row


class ProductLibrary(QDialog):
    def __init__(self, owner, show_suggestions=False):
        super().__init__(owner)
        self.setWindowTitle("店铺商品库")
        self.resize(min(owner.width(),1120),min(owner.height(),670))
        self.owner=owner
        self.desk=owner.desk
        root=QVBoxLayout(self)
        root.addWidget(label("只更新同平台、同店铺的精确别名。人工核正、留空及已锁定批次保留。","numbers"))
        line=row(root)
        self.shop=QComboBox()
        self.shop.setMinimumWidth(180)
        self.shop.currentIndexChanged.connect(self.render)
        self.search=QLineEdit()
        self.search.setPlaceholderText("查原名称、标准商品、编码、规格")
        self.search.textChanged.connect(self.render)
        line.addWidget(self.shop)
        line.addWidget(self.search,1)
        owner.action(line,"撤销上次变更",self.undo)
        self.tabs=QTabWidget()
        root.addWidget(self.tabs,1)
        for title in ["标准商品与别名","人工修正建议"]:
            page=QWidget()
            self.tabs.addTab(page,title)
            body=QVBoxLayout(page)
            if self.tabs.count()==1:
                self.table=grid(body,["状态","平台","店铺","原编码","别名","原规格","标准编码","标准商品","规格"])
                bar=row(body)
                owner.action(bar,"新建映射",lambda:self.edit(True),True)
                owner.action(bar,"编辑标准商品",self.edit)
                owner.action(bar,"停用 / 启用",self.toggle)
                bar.addStretch()
            else:
                self.proposals=grid(body,["平台","店铺","原商品 / 规格","建议编码","标准商品","规格","依据","影响","冲突"])
                self.proposals.itemSelectionChanged.connect(self.describe)
                self.sample=label("选择一项查看修正记录","note")
                self.sample.setWordWrap(True)
                body.addWidget(self.sample)
                bar=row(body)
                owner.action(bar,"审核并启用",self.accept_proposal,True)
                bar.addStretch()
                bar.addWidget(label("有冲突时须回到商品管理逐行核对，建议不会自动采用。","note"))
        self.refresh()
        self.tabs.setCurrentIndex(int(show_suggestions))

    def refresh(self):
        self.active=self.desk.settings("alias")
        self.disabled=self.desk.settings("inactive_alias")
        self.memories=self.desk.settings("memory")
        self.offers=suggestions(self.desk)
        shops={tuple(json.loads(k)[:2]) for k in [*self.active,*self.disabled,*(x["key"] for x in self.offers)]}
        old=self.shop.currentData()
        self.shop.blockSignals(True)
        self.shop.clear()
        self.shop.addItem("全部店铺")
        for pair in sorted(shops):
            self.shop.addItem(" / ".join(pair),list(pair))
        self.shop.setCurrentIndex(max(0,self.shop.findData(old)))
        self.shop.blockSignals(False)
        self.render()

    def render(self,*_):
        if not hasattr(self,"active"):
            return
        pair=self.shop.currentData()
        def visible(k,v):
            origin=json.loads(k)
            return (not pair or pair==origin[:2]) and self.search.text().strip().casefold() in (
                " ".join([*origin,*v.values()]).casefold())
        self.keys=[]
        values=[]
        for state,source in (("启用",self.active),("停用",self.disabled)):
            for k,v in source.items():
                if visible(k,v):
                    self.keys.append(k)
                    values.append([("记忆" if state=="启用" and k in self.memories else state),*json.loads(k),v.get("sku",""),v.get("product",""),v.get("spec","")])
        from .review import fit
        populate(self.table,values)
        fit(self.table,[63,72,90,80,0,80,85,0,80])
        self.items=[x for x in self.offers if visible(x["key"],x["value"])]
        proposals=[]
        for x in self.items:
            platform,shop,code,product,spec=json.loads(x["key"])
            v=x["value"]
            proposals.append([platform,shop," / ".join(filter(None,[product or code,spec])),v["sku"],v["product"],
                v["spec"],f'{len(x["samples"])} 次修正',f'{len(x["impact"])} 行',x["conflict"] or "无"])
        self.tabs.setTabText(1,f"人工修正建议 · {len(proposals)}")
        populate(self.proposals,proposals)
        fit(self.proposals,[70,87,0,86,0,80,89,65,0])
        if self.items:
            self.proposals.selectRow(0)
        self.describe()

    def describe(self):
        i=self.proposals.currentRow()
        if i<0 or i>=len(self.items):
            self.sample.setText("尚无可审核建议。核正商品名、规格、编码后，可在此查看。")
            return
        x=self.items[i]
        examples=["订单 "+order+" → "+" / ".join(v[k] or "—" for k in FIELDS)
                  for _,order,v in x["samples"][:4]]
        self.sample.setText("修正样本    "+"；".join(examples)+"\n受影响订单    "+
                            ("、".join(x["impact"][:8]) or "仅以后导入的相同别名"))

    def apply(self,key,value,candidate=None):
        if key in self.memories and value is not None:
            from ..goods_memory import validate
            validate(json.loads(key),value)
        count=sum((r.get("_alias")==key or r.get("_memory",{}).get("key")==key) and not r.get("_manual") for p in self.owner.parcels for r in p["items"])
        description="停用" if value is None else " / ".join(value.get(f) or "—" for f in FIELDS)
        if not ask(self,"核对影响"," / ".join(json.loads(key))+"\n→ "+description+
                   f"\n当前匹配 {count} 行及后续相同来源。确认变更？"):
            return
        with self.desk.db.batch_transaction():
            before=(approve(self.desk,candidate) if candidate else
                    set_alias(self.desk,key,value,expected=(self.active.get(key),self.disabled.get(key))))
            after=(self.desk.settings("alias").get(key),self.desk.settings("inactive_alias").get(key))
        self.owner.alias_prior=key,before,after
        self.changed()

    def changed(self):
        self.owner.sync()
        self.owner.refresh()
        self.refresh()

    def undo(self):
        if not self.owner.alias_prior:
            raise ValueError("没有可撤销的商品库操作")
        key,before,after=self.owner.alias_prior
        if not ask(self,"撤销变更","恢复上一次变更前的映射？已确认批次不受影响。"):
            return
        with self.desk.db.batch_transaction():
            set_alias(self.desk,key,before[0],expected=after)
            self.desk.save("inactive_alias",key,before[1])
        self.owner.alias_prior=None
        self.changed()

    def accept_proposal(self):
        item=self.owner.current(self.proposals,self.items)
        if item["conflict"]:
            raise ValueError(item["conflict"])
        self.apply(item["key"],item["value"],item)

    def edit(self,new=False):
        if new:
            raw=editor(self,"原商品别名",("platform","shop","sku","product","spec"),{})
            if raw is None:
                return
            key=alias_key(raw)
            if key in self.active or key in self.disabled:
                raise ValueError("已有此别名，请选择后编辑")
            value=raw
        else:
            key=self.owner.current(self.table,self.keys)
            value=self.active.get(key) or self.disabled[key]
        revised=editor(self,"标准商品 · 保存后启用",FIELDS,value)
        if revised is not None:
            self.apply(key,revised)

    def toggle(self):
        key=self.owner.current(self.table,self.keys)
        self.apply(key,self.disabled.get(key))
