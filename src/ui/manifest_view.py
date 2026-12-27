"""A read-only page of LiveDesk. No new queue, intake, printer or shipment actions."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap, QShortcut, QKeySequence
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QComboBox, QFileDialog, QCheckBox, QScrollArea, QLabel, QSizePolicy)

from .. import manifest, review_edit, quantities
from ..history_db import compute_file_sha256
from .read_center import OriginalView
from .live import button, label, bar

STYLE="""
QTableWidget {background:#FFFFFF;color:#152F40;border:1px solid #DDE5EA;
    border-radius:6px;font:14px "Microsoft YaHei UI";outline:0;}
QTableWidget::item {padding:3px 5px;border-bottom:1px solid #E4EBEE;}
QTableWidget::item:selected {background:#DDF2EC;color:#004B40;}
QTableWidget:focus {border-color:#006958;}
QHeaderView::section {font:600 13px "Microsoft YaHei UI";padding:7px 5px;background:#EEF4F6;
    color:#3A5666;border:0;border-bottom:1px solid #DDE5EA;}
QScrollArea {background:white;border:1px solid #DDE5EA;}
"""


def grid(root, names, widths):
    table=QTableWidget(0,len(names))
    table.setAccessibleName("、".join(names))
    table.setHorizontalHeaderLabels(names)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(34)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setShowGrid(False)
    table.setWordWrap(False)
    for i,w in enumerate(widths):
        if w:
            table.setColumnWidth(i,w)
        else:
            table.horizontalHeader().setSectionResizeMode(i,QHeaderView.ResizeMode.Stretch)
    root.addWidget(table,1)
    return table


def fill(table,rows):
    table.blockSignals(True)
    table.setRowCount(0)
    table.setRowCount(len(rows))
    for i,values in enumerate(rows):
        for j,val in enumerate(values):
            cell=QTableWidgetItem(str(val))
            cell.setToolTip(str(val))
            if isinstance(val,int):
                cell.setTextAlignment(Qt.AlignmentFlag.AlignVCenter|Qt.AlignmentFlag.AlignRight)
                f=cell.font()
                f.setBold(True)
                cell.setFont(f)
            table.setItem(i,j,cell)
    if rows:
        table.setCurrentCell(0,0)
    table.blockSignals(False)


def original(db,p):
    with db.batch_transaction() as con:
        row=con.execute("SELECT * FROM pages WHERE page_id=?",(p["pid"],)).fetchone()
        if row:
            rec=db._row_to_waybill_record(row)
        else:
            task=con.execute("SELECT * FROM completed_tasks WHERE page_id=?",(p["pid"],)).fetchone()
            if not task:
                raise ValueError("已清理原件，保留提交时的明细。")
            rec=db.completed_task_to_waybill_record(dict(task))
    if (rec.page_index!=p["page"] or rec.file_sha256!=p["file"] or
        compute_file_sha256(rec.source_path)!=p["file"]):
        raise ValueError("原件已变化，不能展示替换页。")
    if rec.source_format=="RAW" and not rec.raw_payload:
        from ..mdparse import parse_file
        match=next((v for v in parse_file(Path(rec.source_path),enable_ocr=False)
                    if v.page_index==rec.page_index),None)
        if not match:
            raise ValueError("找不到原始指令页")
        rec.raw_payload,rec.raw_init_header=match.raw_payload,match.raw_init_header
    sheet,png=review_edit.picture(rec)
    return rec,sheet,png


class ResultView(OriginalView,QWidget):
    def __init__(self,home):
        super().__init__()
        self.home=home
        self.w=home.host
        self.db=self.w.history_db
        self.setStyleSheet(STYLE)
        self.report=self.page=None
        self.job=""
        self.trace=[]
        root=QVBoxLayout(self)
        root.setContentsMargins(0,0,0,0)
        root.setSpacing(7)
        head=bar(root)
        self.back=button("‹  返回出纸顺序",self.close_result)
        head.addWidget(self.back)
        self.reconcile=button("核对出纸与归档",self.verify)
        self.reconcile.hide()
        head.addWidget(self.reconcile)
        head.addStretch()
        self.history=QComboBox()
        self.history.setAccessibleName("最近三十批印后清单")
        self.history.setMinimumWidth(246)
        self.history.activated.connect(self.reload)
        head.addWidget(self.history)
        self.download=button("导出脱敏清单",self.save,"cta")
        head.addWidget(self.download)
        self.headline=label("","title")
        root.addWidget(self.headline)
        self.summary=label("")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        body=bar(root)
        root.setStretchFactor(body,1)
        body.setSpacing(18)
        left=QVBoxLayout()
        right=QVBoxLayout()
        body.addLayout(left,11)
        body.addLayout(right,10)
        tabs=bar(left)
        self.goods=button("按商品备货",lambda:self.display("goods"))
        self.packages=button("按包裹",lambda:self.display("packages"))
        self.missing=button("未计入",lambda:self.display("missing"))
        for b in (self.goods,self.packages,self.missing):
            tabs.addWidget(b)
        tabs.addStretch()
        self.table=grid(left,["商品","规格","店铺","包数","数量"],[0,96,109,61,65])
        self.table.currentCellChanged.connect(self.choose)
        self.table.cellDoubleClicked.connect(lambda *_:self.open_page())
        self.title=label("","total")
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        self.title.setMinimumHeight(34)
        right.addWidget(self.title)
        self.pages=grid(right,["序号","原批 / 尾号","来源","数量"],[65,141,0,64])
        self.pages.currentCellChanged.connect(self.describe)
        self.pages.cellDoubleClicked.connect(lambda *_:self.open_page())
        for table in (self.table,self.pages):
            QShortcut(QKeySequence("Return"),table,activated=self.open_page,context=Qt.ShortcutContext.WidgetShortcut)
        self.scroll=QScrollArea()
        self.canvas=QLabel()
        self.scroll.setWidget(self.canvas)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.scroll,1)
        self.text=label("")
        self.text.setWordWrap(True)
        self.text.setMaximumHeight(64)
        self.text.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        right.addWidget(self.text)
        line=bar(right)
        self.reveal=QCheckBox("显示原文")
        self.reveal.toggled.connect(lambda:self.draw("whole"))
        line.addWidget(self.reveal)
        self.focus_area=button("看商品区",lambda:self.draw("whole" if self.view=="area" else "area"))
        line.addWidget(self.focus_area)
        line.addStretch()
        self.inspect=button("查看原页  ›",self.open_page)
        line.addWidget(self.inspect)
        self.note=label("")
        self.note.setWordWrap(True)
        self.note.setMaximumHeight(46)
        root.addWidget(self.note)
        self.w.async_jobs.job_finished.connect(self.done)
        self.w.async_jobs.job_failed.connect(self.failed)
        QShortcut(QKeySequence("Escape"),self,activated=self.escape,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.reset_page()

    def verify(self):
        from .. import runtime
        if self.report and runtime.formal() and not self.report["trial"]:
            batch=self.db.get_print_batch(self.report["run"])
            if not batch:
                return self.reload()
            if any(a["status"]=="unknown" for a in batch["attempts"]):
                self.w.open_unknown_recovery_dialog()
            elif batch["status"]=="submitted" and batch["verify_status"]=="verified":
                self.w.show_print_verification_dialog(dict(batch,ok=True,page_count=batch["total_pages"],
                        verification=dict(ok=True,detail=batch["verify_detail"])))
            else:
                self.w.switch_page(2)
            self.reload()

    def escape(self):
        if not self.scroll.isHidden():
            self.reset_page()
        else:
            self.close_result()

    def close_result(self):
        self.reset_page()
        self.home.stack.setCurrentWidget(self.home.workspace)
        self.home.queue.setFocus()
        self.home.render(False)

    def show_run(self,run=""):
        try:
            recent=manifest.recent(self.db)
            if not recent:
                return self.home.message("尚无印后商品快照。旧批请查原打印记录。")
            self.history.clear()
            for key,stamp in recent:
                self.history.addItem(f"{'模拟' if key.startswith('sim_') else '提交记录'}   {stamp}   ·   {key[-4:]}",key)
            self.history.setCurrentIndex(self.history.findData(run) if run else 0)
            self.home.stack.setCurrentWidget(self)
            self.reload()
        except Exception as exc:
            self.home.message(f"请先查打印记录，读取清单失败。{exc}")

    def reload(self):
        self.reset_page()
        self.report=None
        self.reconcile.hide()
        self.trace=[]
        self.entries=[]
        self.table.setRowCount(0)
        self.pages.setRowCount(0)
        self.summary.clear()
        self.title.clear()
        self.text.clear()
        self.download.setEnabled(False)
        self.inspect.setEnabled(False)
        try:
            r=self.report=manifest.current(self.db,manifest.load(self.db,self.history.currentData()))
            self.reconcile.setVisible(not r["trial"])
            self.headline.setStyleSheet("color:#A22C24;" if r["title"] in ("结果未明","未提交成功","部分提交") else "")
            self.headline.setText(f"{r['title']}    /    备货 {quantities.text(quantities.grouped(r),'—')}　·　分店统计 {len(r['groups'])} 项　·　{len(r['pages'])} 包")
            self.summary.setText(f"预览 {r['planned']} 页　{r['copies']} 份　{'模拟' if r['trial'] else '提交或确认'} {r['sheets']} 张"
                 f"　　 {r['paper'].split(' · ')[0]}　　 {manifest.shipment(self.db,r)}　　 范围外 {r['hidden']} 页")
            self.missing.setText(f"未计入  {len(r['excluded'])}")
            self.missing.setEnabled(bool(r["excluded"]))
            self.download.setEnabled(True)
            self.display("goods" if r["groups"] else "missing")
            self.table.setFocus()
        except Exception as exc:
            self.headline.setText("无法核实这一批")
            self.note.setText(str(exc)+"。请查原打印记录，勿直接重打。")

    def display(self,mode):
        r=self.report
        if not r:
            return
        self.reset_page()
        self.mode=mode
        for b,key in [(self.goods,"goods"),(self.packages,"packages"),(self.missing,"missing")]:
            b.setStyleSheet(("background:#D9F0EA;color:#005246;" if mode==key else "") if key!="missing"
                            else ("color:#834200;background:#FFEBCB;" if mode==key else "color:#995000;"))
        self.note.setText("序号按单份预览顺序。多份、补打不增加件数。"+("仅模拟，未发送设备。" if r["trial"] else
                          "提交不能证明已出纸。结果未明时请先查原排单和设备。"))
        self.positions={p["seq"]:p for p in r["pages"]}
        if "original_units" in r:
            self.note.setText(f"当前明细已按发货簿核对。印时 {quantities.text(r['original_amounts'],'—')}，原记录不变。")
        if mode=="goods":
            columns=["商品","规格","店铺","包数","数量"]
            self.entries=r["groups"]
            rows=[(g["name"],g["spec"] or "—",g["shop"] or "未注",len(g["positions"]),
                   str(g["units"])+(g.get("unit") or "件")) for g in self.entries]
        elif mode=="packages":
            columns=["商品","尾号","店铺","行数","数量"]
            self.entries=sorted(r["pages"],key=lambda p:(-len(p["goods"]),-sum(i["qty"] for i in p["goods"])))
            rows=[("、".join(i["name"] for i in p["goods"]),p["tail"],p["shop"],len(p["goods"]),quantities.cell(quantities.goods(p["goods"]))) for p in self.entries]
        else:
            columns=["未计原因","尾号","店铺","原批","序号"]
            self.entries=r["excluded"]
            rows=[(p["reason"],p["tail"],p["shop"],p["wave"],p["seq"] or "—") for p in self.entries]
        wide=len(quantities.grouped(r))>1
        self.table.setColumnWidth(4,104 if wide and mode=="packages" else 65)
        self.pages.setColumnWidth(3,104 if wide and mode=="packages" else 64)
        self.table.setHorizontalHeaderLabels(columns)
        fill(self.table,rows)
        self.choose(0)

    def choose(self,i,*_):
        self.reset_page()
        self.text.clear()
        self.trace=[]
        if i<0 or i>=len(getattr(self,"entries",[])):
            self.title.setText("此范围没有可核商品")
            self.inspect.setEnabled(False)
            fill(self.pages,[])
            return
        item=self.entries[i]
        if self.mode=="goods":
            self.title.setText("  ".join(filter(None,(item["name"],item["spec"],item["sku"],"·",item["platform"],item["shop"]))))
            self.trace=[self.positions[n] for n in item["positions"]]
            def qty(p):
                n=sum(g["qty"] for g in p["goods"] if all(item[k]==g[k] for k in ("name","sku","spec","shop","platform"))
                           and (item.get("unit") or "件")==(g.get("unit") or "件")
                           and (not item["local"] or item["row"]==g["row"]))
                return quantities.cell({item.get("unit") or "件":n})
        else:
            self.title.setText(item["reason"] or f"第 {item['seq']} 张　·　{item['shop']}　·　{len(item['goods'])} 行商品")
            self.trace=[item]
            def qty(p):
                return "—" if p["reason"] else quantities.cell(quantities.goods(p["goods"]))
        self.title.setToolTip(self.title.text())
        fill(self.pages,[(p["seq"] or "—",p["wave"]+"  ·  "+p["tail"],p["source"] or "面单",qty(p)) for p in self.trace])
        self.inspect.setEnabled(True)
        self.describe(0)

    def describe(self,i,*_):
        self.reset_page()
        if 0<=i<len(self.trace):
            p=self.trace[i]
            from ..book import detail as goods_detail
            detail=p["reason"] or goods_detail(p["goods"])
            where=f"出纸第 {p['seq']} 张" if p["seq"] else "未选入"
            text=f"{where}　·　原件第 {p['page']} 页　·　{p['shop']} {p['wave']}　·　尾号 {p['tail']}\n{detail}"
            self.text.setText(text)
            self.text.setToolTip(text)

    def reset_page(self):
        self.job=""
        self.page=None
        self.png=QPixmap()
        self.reveal.setChecked(False)
        for widget in (self.scroll,self.reveal,self.focus_area):
            widget.hide()
        self.pages.show()
        self.inspect.setText("查看原页  ›")

    def open_page(self):
        if not self.scroll.isHidden():
            self.reset_page()
            return
        idx=self.pages.currentRow()
        if not 0<=idx<len(self.trace):
            return
        p=self.trace[idx]
        self.canvas.clear()
        self.canvas.setText("正在核验原件…")
        self.canvas.adjustSize()
        self.pages.hide()
        self.scroll.show()
        self.inspect.setText("‹  返回明细")
        self.job=self.w.async_jobs.submit_dispatch(lambda:original(self.db,p))

    def done(self,jid,kind,result):
        if not self.job or self.job!=jid or self.home.retired:
            return
        self.job=""
        self.rec,self.page,png=result
        if not self.png.loadFromData(png):
            self.canvas.setText("此格式没有原图预览。请对照下方原页和商品明细。")
            self.canvas.adjustSize()
            return
        self.reveal.show()
        self.focus_area.show()
        self.draw("whole")

    def draw(self,mode):
        super().draw(mode)
        self.focus_area.setText("看整张" if mode=="area" else "看商品区")

    def failed(self,jid,kind,reason):
        if jid==self.job:
            self.job=""
            self.canvas.setText("原件不可用或已变化，保留原清单。")
            self.canvas.adjustSize()

    def save(self):
        if not self.report:
            return
        try:
            r=self.report
            path,_=QFileDialog.getSaveFileName(self,"导出脱敏清单",str(self.w.get_exports_dir()/
                (("模拟" if r["trial"] else "")+"备货清单-"+r["run"][-6:]+".xlsx")),"Excel 工作簿 (*.xlsx)")
            if path:
                manifest.export(self.db,r,Path(path))
                self.note.setText("已导出汇总、逐页明细与未计原因　"+path)
        except Exception as exc:
            self.note.setText(f"导出失败，原清单保留。{exc}")
