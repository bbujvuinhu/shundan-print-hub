"""One modeless inspector. A page token is invalidated before any asynchronous selection."""
from copy import deepcopy
from pathlib import Path
import json
import re
import threading

from PySide6.QtCore import Qt,QRect,QTimer
from PySide6.QtGui import QPixmap,QPainter,QColor,QGuiApplication
from PySide6.QtWidgets import (QDialog,QWidget,QVBoxLayout,QHBoxLayout,QLineEdit,QListWidget,QListWidgetItem,
    QMessageBox,QLabel,QPushButton,QComboBox,QCheckBox,QFileDialog,QScrollArea,QSizePolicy,QTabWidget,QTextBrowser)

from .. import review_edit as edits,adaptive,runtime
from ..ai_tasks import normalize
from ..reading import totals
from .feedback import EXIT

STYLE="""
QDialog,QWidget#page {background:#f6fafb;color:#1a3540;}
QWidget {font:13px "Microsoft YaHei UI";color:#153844;}
QLabel#title {font-size:16px;font-weight:600;color:#075a54;}
QLabel#message {color:#09665e;padding:4px 7px;background:#ddf4ed;border-radius:5px;}
QPushButton,QComboBox,QLineEdit {background:white;border:1px solid #c6d9dc;border-radius:6px;padding:5px 8px;}
QPushButton:hover {border-color:#129889;color:#0a736d;}
QPushButton:pressed {background:#d6eeea;}
QPushButton:disabled {color:#8ea6ac;background:#eef4f5;}
QPushButton#primary {background:#087d73;color:white;border:1px solid #087d73;font-weight:600;}
QPushButton#primary:disabled {background:#94b7b3;border-color:#94b7b3;}
QListWidget,QScrollArea,QTextBrowser {border:1px solid #d5e2e6;background:white;border-radius:6px;}
QListWidget::item {padding:8px 5px;border-bottom:1px solid #edf1f3;}
QListWidget::item:selected {background:#e0f5ef;color:#006960;border-left:3px solid #078576;}
QTabWidget::pane{background:white;border:1px solid #ccdde0;}
QTabBar::tab {padding:5px 14px;}
QTabBar::tab:selected {color:#08776e;background:#e2f2ef;border-radius:5px;}
"""

def row(root,*items):
    line=QHBoxLayout()
    line.setSpacing(5)
    root.addLayout(line)
    for item in items:
        if item is None: line.addStretch()
        else: line.addWidget(item,1 if isinstance(item,QLineEdit) else 0)
    return line


def btn(name,fn,primary=False):
    b=QPushButton(name)
    b.setAutoDefault(False)
    if primary: b.setObjectName("primary")
    b.clicked.connect(lambda:fn())
    return b


def label(text="",name=""):
    x=QLabel(text)
    x.setTextFormat(Qt.TextFormat.PlainText)
    x.setObjectName(name)
    x.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
    return x


def edit(placeholder):
    x=QLineEdit()
    x.setPlaceholderText(placeholder)
    x.setMaxLength(100)
    return x


class OriginalView:
    def draw(self,mode):
        if not self.page: return
        self.view=mode
        pix=self.png.copy()
        goods=self.page.goods()
        if mode=="crop" and self.page.crop: pix.loadFromData(self.page.crop)
        elif pix.isNull():
            self.canvas.setText("原件无可渲染图，见分区与依据")
            self.canvas.adjustSize()
            return
        else:
            w,h=pix.width(),pix.height()
            orig=pix.copy()
            if not self.reveal.isChecked():
                p=QPainter(pix)
                p.fillRect(pix.rect(),QColor("#e4ebef"))
                p.setPen(QColor("#536f80"))
                p.drawText(pix.rect().adjusted(0,0,0,-h//2),Qt.AlignmentFlag.AlignCenter,"敏感区域已遮蔽")
                if not runtime.formal() and (self.rec.source_job or "").startswith("合成") and any("合成样例" in a.text for a in self.page.words):
                    p.drawPixmap(0,0,orig)
                else:
                    for a in goods:
                        if a.score<.92 or not edits.adapt.parse(a,"compact"): continue
                        l,t,r,b=a.box
                        rect=QRect(l*w//1000,t*h//1000,(r-l)*w//1000,(b-t)*h//1000)
                        p.drawPixmap(rect,orig,rect)
                p.end()
            if mode=="area":
                y=getattr(self,'anchor',None) or (goods[0].box[1] if goods else 580)
                pix=pix.copy(0,max(0,(y-58)*h//1000),w,h//4)
        viewport=self.scroll.viewport()
        if mode=="zoom":
            self.factor=min(4.5,getattr(self,"factor",1)*1.5)
        else: self.factor=1
        img=pix.scaled(max(1,round((viewport.width()-6)*self.factor)),max(1,round((viewport.height()-6)*self.factor)),
            Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation)
        self.canvas.setPixmap(img)
        self.canvas.resize(img.size())


class Center(OriginalView,QDialog):
    def __init__(self,home):
        super().__init__(home.host,Qt.WindowType.Tool|Qt.WindowType.WindowCloseButtonHint|Qt.WindowType.WindowTitleHint)
        self.setWindowTitle("顺单   /   本批核对")
        self.setModal(False)
        self.home=home
        self.w=home.host
        self.book=home.feedback.rounds
        self.db=self.w.history_db
        self.editor=edits.Corrections(self.db)
        self.store=self.editor.store
        self.pid=self.cid=self.job=""
        self.busy=""
        self.armed=None
        self.cancel=threading.Event()
        self.page=self.ver=self.read=self.rec=None
        self.png=QPixmap()
        self.draft=""
        self.setStyleSheet(STYLE)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(12,10,12,10)
        layout.setSpacing(6)
        self.batch=QComboBox()
        self.batch.setMinimumWidth(185)
        self.batch.activated.connect(lambda:self.load(self.batch.currentText()))
        self.heading=label("本批核对","title")
        self.fold=btn("收起",self.collapse)
        self.end=btn("就到这里，没时间",self.finish)
        row(layout,self.batch,self.heading,self.fold,self.end).setStretch(1,1)
        self.stats=label()
        layout.addWidget(self.stats)
        self.question=label("这次识别结果满意吗？","title")
        self.typed=edit("可输入「否」或「尾号 3067 商品改为帆布拎袋」")
        self.typed.returnPressed.connect(self.respond)
        self.no=btn("否",self.disagree)
        self.yes=btn("满意",self.finish)
        answers=row(layout,self.question,self.yes,self.no,self.typed)
        answers.setStretch(0,3)
        answers.setStretch(3,4)
        self.tabs=QTabWidget()
        layout.addWidget(self.tabs,1)
        pane=QWidget()
        pane.setObjectName("page")
        self.tabs.addTab(pane,"面单与原件")
        body=QHBoxLayout(pane)
        body.setContentsMargins(7,7,7,7)
        left=QVBoxLayout()
        body.addLayout(left,3)
        self.search=edit("搜索单号、商品、批次")
        self.search.textChanged.connect(self.filter)
        self.search.returnPressed.connect(lambda:self.respond(self.search))
        left.addWidget(self.search)
        self.list=QListWidget()
        self.list.setMinimumWidth(155)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentRowChanged.connect(self.pick)
        left.addWidget(self.list)
        self.prev=btn("‹ 上一张",lambda:self.step(-1))
        self.nxt=btn("下一张 ›",lambda:self.step(1))
        row(left,self.prev,self.nxt)
        right=QVBoxLayout()
        body.addLayout(right,7)
        right.setSpacing(5)
        self.identity=label("选择运单核对原图","title")
        right.addWidget(self.identity)
        self.original=label()
        right.addWidget(self.original)
        self.canvas=QLabel("选择单号")
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll=QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setMinimumHeight(98)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.scroll,1)
        self.zoom=btn("放大",lambda:self.draw("zoom"))
        self.reset=btn("还原整张",lambda:self.draw("whole"))
        self.focus=btn("定位疑点",lambda:self.draw("area"))
        self.reveal=QCheckBox("显示原文")
        self.reveal.toggled.connect(lambda:self.draw(self.view))
        self.showcrop=btn("看裁片",lambda:self.draw("crop"))
        row(right,self.reset,self.zoom,self.focus,self.showcrop,None,self.reveal)
        self.memory=label()
        right.addWidget(self.memory)
        self.item=QComboBox()
        self.item.currentIndexChanged.connect(self.hint)
        self.item.activated.connect(lambda:self.value.clear())
        self.item.activated.connect(self.changed)
        self.field=QComboBox()
        self.field.addItems(list(edits.FIELDS))
        self.field.currentIndexChanged.connect(self.changed)
        self.field.activated.connect(lambda:self.value.clear())
        self.value=edit("正确结果是什么？")
        self.value.returnPressed.connect(lambda:self.respond(self.value))
        self.value.textEdited.connect(self.changed)
        self.save=btn("确认修正",self.commit,True)
        row(right,self.item,self.field,self.value,self.save)
        self.blank=btn("原件空白",lambda:self.mark("原件空白"))
        self.vague=btn("看不清",lambda:self.mark("看不清"))
        self.use=btn("填入建议",self.suggest)
        self.undo=btn("撤回修正",self.rollback)
        row(right,self.blank,self.vague,self.use,self.undo)
        self.cloud=btn("授权本页 Flash",self.supplement)
        self.cloud.setToolTip("仅发送已核实的单行裁片。按识别设置扣预算，低推理，不重试。")
        self.approve=QCheckBox("已核实裁片无隐私")
        self.config=btn("识别设置",self.w.open_recognition)
        row(right,self.approve,self.cloud,None,self.config)
        self.details=QTextBrowser()
        self.details.setOpenExternalLinks(False)
        self.tabs.addTab(self.details,"分区与依据")
        self.pack_tab()
        self.msg=label("仅本机查看。修正需要确认，打印仍需另行预览。","message")
        layout.addWidget(self.msg)
        self.w.async_jobs.job_finished.connect(self.done)
        self.w.async_jobs.job_failed.connect(self.error)
        self.resize(812,530)

    def say(self,text):
        self.msg.setText(str(text).replace("\n"," ")[:110])
        self.msg.setToolTip(str(text))

    def launch(self,cid="",review=False,text="",pid=""):
        if pid:
            with self.db.batch_transaction() as c:
                old=c.execute("SELECT cohort FROM read_round WHERE pid=? ORDER BY rowid DESC LIMIT 1",(pid,)).fetchone()
            if old: cid=old[0]
            else:
                rec=self.w.table_model.get_record(pid)
                if rec:
                    cid=self.book.start([rec],"","原有队列")
                    self.book.update(self.w.records,self.home.lines)
        cid=cid or self.book.active
        self.batch.blockSignals(True)
        self.batch.clear()
        self.batch.addItems(self.book.list())
        self.batch.setCurrentText(cid)
        self.batch.blockSignals(False)
        self.tabs.setCurrentIndex(0)
        self.tabs.show()
        self.fold.setText("收起")
        self.typed.clear()
        self.no.setText("否")
        self.question.setText("这次识别结果满意吗？")
        self.load(cid,pid)
        if review: self.disagree()
        rect=self.editor.get("frame")
        if rect and not self.isVisible(): self.setGeometry(QRect(*rect))
        rect=self.frameGeometry()
        screen=QGuiApplication.screenAt(rect.center()) or self.w.screen()
        if screen:
            bounds=screen.availableGeometry().adjusted(5,5,-5,-5)
            self.resize(min(self.width(),bounds.width()),min(self.height(),bounds.height()-38,self.w.height()-32))
            self.move(max(bounds.left(),min(self.x(),bounds.right()-self.width())),
                      max(bounds.top(),min(self.y(),bounds.bottom()-self.height()-32)))
        self.show()
        self.raise_()
        self.activateWindow()
        if text: self.respond(text)

    def load(self,cid,pid=""):
        self.cid=cid
        self.search.clear()
        self.book.scopes.add(cid)
        self.book.update(self.w.records,self.home.lines)
        self.refresh(pid or self.editor.get("last-"+cid) or "")
        if not self.rows: self.clear("本批还在本地识别，请稍候")

    def refresh(self,pid=""):
        self.rows=self.book.rows(self.cid)
        n=totals(self.rows)
        self.heading.setText(f"{n['total']} 单   ·   已读 {n['ok']}   疑似 {n['suspect']}   未读 {n['missing']}")
        self.stats.setText(f"本次收单   初读待核 {n['before']} 单    已解决 {n['resolved']} 单    当前待核 {n['review']} 单   ·   冲突 {n['conflict']} 单")
        self.question.setText("已读单有误可点「否」" if n["review"] else "这次识别结果满意吗？")
        self.yes.setVisible(not n["review"])
        self.list.blockSignals(True)
        self.list.clear()
        current=-1
        for j,(key,(_,a,b)) in enumerate(self.rows.items()):
            rec=self.w.table_model.get_record(key)
            ident=("•• "+b["tail"]) if b["tail"] else b["wave"]+f" 第 {rec.page_index if rec else j+1} 页"
            context=(rec.shop_name if rec else "") or b["wave"]
            line=QListWidgetItem(ident+"   "+b["status"]+"\n"+context+" · "+(b["goods"] or b["field"] or "缺少可核文字")[:15])
            line.setData(Qt.ItemDataRole.UserRole,key)
            line.setToolTip(b["wave"]+" · "+context+" · "+key[:8]+"\n"+b["field"])
            self.list.addItem(line)
            if key==pid: current=j
        self.list.blockSignals(False)
        if self.rows:
            self.list.setCurrentRow(max(0,current))
            self.filter(self.search.text())
        self.pack_info()

    def filter(self,text):
        for i,key in enumerate(self.rows):
            item=self.list.item(i)
            rec=self.w.table_model.get_record(key)
            item.setHidden(text.casefold() not in (item.text()+" "+(rec.tracking_no if rec else "")+" "+item.toolTip()).casefold())

    def step(self,delta):
        i=self.list.currentRow()+delta
        while 0<=i<self.list.count():
            if not self.list.item(i).isHidden():
                self.list.setCurrentRow(i)
                return
            i+=delta

    def clear(self,reason):
        self.suffix=""
        self.pack_key=""
        self.versions.clear()
        self.info.clear()
        self.cancel.set()
        self.job=self.busy=""
        self.cancel=threading.Event()
        self.page=self.read=self.ver=None
        self.png=QPixmap()
        self.canvas.clear()
        self.canvas.setText(reason)
        self.canvas.adjustSize()
        self.details.clear()
        self.approve.setChecked(False)
        self.view="whole"
        self.reveal.setChecked(False)
        self.memory.clear()
        self.value.clear()
        self.value.setReadOnly(False)
        self.field.show()
        self.item.show()
        self.field.setEnabled(True)
        self.item.setEnabled(True)
        self.save.setText("确认修正")
        self.draft=""
        self.identity.clear()
        self.original.clear()
        for w in (self.cloud,self.save,self.use,self.undo,self.showcrop,self.teach,self.blank,self.vague,self.focus,self.zoom,self.reset,self.reveal):
            w.setEnabled(False)

    def pick(self,i):
        if i<0 or i>=len(self.rows): return
        self.clear("正在打开原件…")
        self.pid=pid=self.list.item(i).data(Qt.ItemDataRole.UserRole)
        self.editor.put("last-"+self.cid,pid)
        self.rec=rec=deepcopy(self.w.table_model.get_record(pid))
        _,a,b=self.rows[pid]
        self.original.setText("原读数  "+(a["goods"] or a["field"] or "无字")+"   →   "+(b["goods"] or b["field"])+"   ·   "+b["source"])
        self.identity.setText("本页不在当前队列 · 无可用原件")
        if not rec: return self.clear("原件缺失或已归档，请查看原批记录")
        self.identity.setText(f"{rec.label_wave or '未分批'}  /  {rec.shop_name or '店铺未注'}  ·  "+(rec.tracking_no or "单号未读")+f"   第 {rec.page_index} 页")
        self.item.clear()
        self.item.addItems([f"第 {x+1} 款" for x in range(max(1,len(rec.items)))])
        self.field.setCurrentIndex(0)
        self.changed()

        self.ver=self.db.pending_document_page(pid)
        self.fingerprint=(edits.identity(rec),(self.db.get_page(pid) or {}).get("field_version"))
        self.job=self.w.async_jobs.submit_dispatch(lambda:edits.picture(rec))
        self.say("只在本机查看。敏感区域已遮蔽，勾选显示原文可本地核对。")

    def current(self):
        rec=self.w.table_model.get_record(self.pid)
        row=self.db.get_page(self.pid) or {}
        return rec and self.fingerprint==(edits.identity(rec),row.get("field_version"))

    def done(self,jid,kind,result):
        if self.armed and jid==self.armed[0]:
            _,started=self.armed
            self.armed=None
            pkg,report=result
            if started!=self.pack_key:
                return self.say("已完成原版式验证，当前页未切换。")
            self.pack_key=pkg["layout"]
            self.pack_info()
            self.say(f"已生成 {pkg['origin']} v{pkg['version']}，留出验证"+("通过，请决定是否启用。" if report["passed"] else "未通过，已禁止启用。"))
            return
        if jid not in (self.job,self.busy) or not jid: return
        if not self.current(): return self.clear("本页版本变化，请重新打开")
        if jid==self.busy:
            self.busy=""
            self.read=result
            it=result[1]
            self.value.setText(f"{it.name} {it.specification} × {it.quantity}")
            self.field.hide()
            self.item.hide()
            self.undo.setEnabled(False)
            self.save.setText("确认三项")
            self.value.setReadOnly(True)
            for w in (self.field,self.item,self.use,self.blank,self.vague): w.setEnabled(False)
            self.original.setText(f"补读候选   商品 {it.name}    规格 {it.specification or '无'}    件数 {it.quantity}  ·  未确认")
            self.save.setEnabled(True)
            self.say(("演练模拟 · 未联网" if result[2] else "Flash 低推理 · 已复核原文")+"，请核对品名、规格、数量后确认。")
            return
        self.job=""
        self.page,png=result
        self.old=deepcopy(self.rec)
        if self.ver:
            with self.db.batch_transaction() as c:
                origin=c.execute("SELECT old FROM read_edit WHERE pid=? ORDER BY rowid LIMIT 1",(self.pid,)).fetchone()
            if origin:
                local=json.loads(origin[0])
                self.old.items=[edits.ProductItem.from_dict(it) for it in local["items"]]
                self.old.product_issue=local["product_issue"]
        self.png.loadFromData(png)
        self.draw("whole")
        self.details.setPlainText(self.identity.text()+"\n"+self.original.text()+"\n"+
                f"版式 {self.page.shape}  /  本机 OCR {self.page.calls} 区  /  {self.page.elapsed} ms\n"+
                (self.page.note or "全页分区 · 坐标为千分比。广告及指令不进入商品。")+"\n\n"+
                "\n\n".join(f"{a.role}    {a.source}   {a.score:.0%}    {a.box}\n{a.text}" for a in self.page.words))
        self.sim=bool(not runtime.formal() and self.ver and self.ver.file_hash==edits.cloud.compute_file_sha256(
                          edits.get_resource_path("assets/drill/4.xps")))
        self.cloud.setText("模拟补读" if self.sim else "授权本页 Flash")
        self.approve.setVisible(not self.sim)
        if self.png.isNull():
            self.clear("本页无可核对原图，请找回原件后重开")
            self.say("原图不可用，已停用修正与补读。")
            return
        can=bool(self.ver and not self.home.print_job)
        for w in (self.focus,self.zoom,self.reset,self.reveal): w.setEnabled(True)
        for w in (self.blank,self.vague): w.setEnabled(can)
        self.save.setEnabled(can)
        self.teach.setEnabled(can)
        with self.db.batch_transaction() as c:
            self.undo.setEnabled(can and bool(c.execute('SELECT 1 FROM read_edit WHERE pid=? AND version=?',
                (self.pid,self.ver.field_version)).fetchone()))
        self.showcrop.setEnabled(bool(self.page.crop))
        self.cloud.setEnabled(bool(can and self.page.crop and not self.page.note and edits.cloud.eligible(self.rec)))
        self.hint()
        if self.sim and not self.rec.manual_verified:
            self.original.setText("初读未能核实商品。请对照裁片，可用离线模拟补读。")
        if self.page.note: self.say(self.page.note)
        elif not self.ver: self.say("此面单只读。打印、锁定或归档后不可改写。")
        elif self.rec.goods_review and not self.cloud.isEnabled(): self.say("没有可安全外发的独立商品行，已留在本机。请按原件核对。")
        self.pack_key=self.page.shape
        self.pack_info()

    def error(self,jid,kind,error):
        if self.armed and jid==self.armed[0]:
            self.armed=None
            self.say(error)
            return
        if jid==self.job:
            self.clear("原图不可用，已清空旧页")
            self.say(error)
        elif jid==self.busy:
            self.busy=""
            self.save.setEnabled(True)
            self.value.setReadOnly(False)
            for w in (self.field,self.item,self.blank,self.vague): w.setEnabled(True)
            self.hint()
            self.say("补读未采纳，保留本地结果，不重试。"+error)

    def hint(self):
        if not self.page: return
        self.hints=self.editor.hints(self.rec,self.page,max(0,self.item.currentIndex()))
        usable=self.hints and self.hints[0][0]!="冲突"
        self.use.setEnabled(bool(usable and self.ver))
        text="同店同版命中 "+str(len(self.hints))+" 条   "+"  ".join(k+" → "+v for k,v in self.hints) if self.hints else "同店同版记忆未命中"
        if self.rec.product_source.startswith("本地适配"): text=self.rec.product_source+" 已复用 · 本页原文读数"
        if self.rec.manual_verified:
            text="人工确认 · "+self.rec.product_source
        if self.rec.goods_review:
            text+="   ·   "+("请对照原图核实" if self.page.goods() else self.rec.goods_review)
        self.memory.setText(text)
        self.memory.setToolTip(self.memory.text())

    def mark(self,value):
        self.changed()
        self.value.setText(value)
        self.say("仅修改所选款的"+self.field.currentText()+"。未确认不会写入。")

    def suggest(self):
        if self.hints:
            field,value=self.hints[0]
            self.field.setCurrentText(field)
            self.mark(value)

    def changed(self,*_):
        self.read=None
        self.save.setText("确认"+self.field.currentText())

    def supplement(self):
        if not self.sim and (not self.approve.isChecked() or self.view!="crop"):
            self.draw("crop")
            return self.say("请先检查上方实际裁片，确认仅含商品文字，再勾选并授权一次。")
        api=self.w.recognition
        args=(self.db,self.ver,api,self.page,self.sim,self.cancel,api.generation,api.meter.status()[0].mode)
        self.approve.setChecked(False)
        self.cloud.setEnabled(False)
        self.save.setEnabled(False)
        self.value.setReadOnly(True)
        for w in (self.field,self.item,self.use,self.blank,self.vague): w.setEnabled(False)
        self.busy=self.w.async_jobs.submit_dispatch(lambda:edits.candidate(*args))
        self.say("正在按原文复核，切换面单将放弃本页候选。")

    def apply(self,result,text):
        self.w.table_model.update_record_in_place(result)
        self.w._refresh_current_drawer()
        self.w._refresh_dispatch()
        self.book.scopes.add(self.cid)
        self.book.update(self.w.records,[line for line in self.home.lines if line.pid!=self.pid])
        self.search.clear()
        self.refresh(self.pid)
        self.home.schedule()
        self.home.feedback.refresh()
        self.no.setText("继续纠错")
        self.say(text)

    def commit(self):
        if normalize(self.value.text()) in EXIT: return self.finish()
        if self.suffix and sum(r.tracking_no.upper().endswith(self.suffix) for r in self.w.records)!=1:
            return self.clear("同尾号候选变化，请重新选择准确页")
        if not self.current() or not self.page: return self.clear("本页变化，请重开核对")
        if self.home.print_job or self.home.previewing or self.busy: return self.say("预览、打印或补读中，请稍后重新核对。")
        try:
            field=self.field.currentText()
            result,memo=self.editor.save(self.ver,self.page,field,self.value.text().strip(),self.item.currentIndex(),self.w.records,read=self.read)
            self.apply(result,("已确认补读" if self.read else "已核正"+field)+("，记住同店同版原文的修正建议" if memo else "")+"。未打印。")
        except Exception as exc: self.say(exc)

    def rollback(self):
        if not self.current() or not self.page: return self.clear("本页已变化，需重新核对")
        if self.home.print_job or self.home.previewing: return self.say("请先结束打印预览。")
        try: self.apply(self.editor.undo(self.ver),"已撤回本页修正及对应记忆。")
        except Exception as exc: self.say(exc)

    def disagree(self):
        if self.tabs.isHidden(): self.collapse()
        self.tabs.setCurrentIndex(0)
        self.no.setText("否")
        self.question.setText("哪几张、哪个地方错了？")
        self.search.setFocus()
        self.say("这里也包含已判正常的面单。选中原单和字段，再填写正确结果。")

    def respond(self,arg=None):
        x=self.typed if arg is None or isinstance(arg,str) else arg
        text=(arg if isinstance(arg,str) else x.text()).strip()
        value=normalize(text)
        if value in EXIT|{"满意","是","很满意","可以"}: return self.finish()
        if self.read or self.busy: return self.say('补读中或待确认，请先处理候选或重新选择原单。')
        if x is self.value and not text.startswith("尾号"): return self.say("请点确认修正后写入。")
        if x is self.search and value not in ("否","不满意"): return
        x.clear()
        if value in ("否","不满意","不","有误","错了","不对"): return self.disagree()
        natural=re.fullmatch(r"尾号\s*([A-Za-z0-9-]{3,32})\s*(?:改成|改为)\s*([0-9]+)\s*件",text)
        if natural:
            text=f"尾号 {natural[1]} 数量 {natural[2]}"
        m=re.fullmatch(r"(?:尾号)?\s*([A-Za-z0-9-]{3,32})\s*(商品名?|品名|规格|数量|件数|运单号)\s*(?:改为|改成|是|为|[:：])?\s*(.+)",text)
        if not m:
            if text.startswith("尾号"):
                self.list.setCurrentRow(-1)
                self.clear("没有可确认的修改，请重新选择")
            return self.say("可输入「尾号 3067 商品改为帆布拎袋」，或「否」「满意」「没时间」。")
        hits=[i for i,k in enumerate(self.rows) if (r:=self.w.table_model.get_record(k)) and r.tracking_no.upper().endswith(m[1].upper())]
        self.disagree()
        self.search.setText(m[1])
        same=[r for r in self.w.records if r.tracking_no.upper().endswith(m[1].upper())]
        if len(hits)!=1 or len(same)!=1:
            self.value.clear()
            self.list.setCurrentRow(-1)
            self.clear("请先在左侧选择准确页")
            return self.say("全台没有唯一命中。先选收单批次，再按店铺与原图选定具体页。")
        self.list.setCurrentRow(hits[0])
        if self.item.count()!=1:
            self.value.clear()
            return self.say("同包有多款，请先明确是哪一款。")
        self.field.setCurrentText({"商品名":"商品","品名":"商品","件数":"数量"}.get(m[2],m[2]))
        self.mark(m[3])
        self.suffix=m[1].upper()

    def collapse(self):
        if not self.tabs.isHidden():
            self.old_size=self.size()
            self.tabs.hide()
            self.fold.setText("展开")
            self.resize(self.width(),146)
        else:
            self.tabs.show()
            self.fold.setText("收起")
            self.resize(self.old_size)

    def finish(self):
        if not self.tabs.isHidden(): self.editor.put("frame",list(self.geometry().getRect()))
        self.home.feedback.auto.stop(self.cid)
        self.book.dismissed.add(self.cid)
        self.clear("")
        self.typed.clear()
        self.hide()
        self.home.feedback.refresh()
        self.home.message("本轮已结束。保留已确认与剩余待核，日后可从本批记录继续。")

    def reject(self):
        self.finish()

    def pack_tab(self):
        self.pack_key=""
        pane=QWidget()
        self.tabs.addTab(pane,"版式学习")
        layout=QVBoxLayout(pane)
        self.info=QTextBrowser()
        self.info.setStyleSheet("QTextBrowser{padding:5px 8px;background:white;color:#152F40;}")
        layout.addWidget(self.info,1)
        self.versions=QComboBox()
        self.versions.setMinimumWidth(161)
        self.versions.currentIndexChanged.connect(self.version_state)
        self.teach=btn("确认票面并收录",self.learn)
        self.max=QCheckBox("达标后授权一次 max（仅结构，按预算）")
        self.max.setVisible(runtime.formal())
        self.generate=btn("本地生成",self.generate_local)
        self.demo=btn("合成集学习与盲测",self.demo_pack)
        self.demo.setVisible(not runtime.formal())
        self.another=btn("追加同版新单",lambda:self.w.intake.add_sample(True))
        self.another.setVisible(not runtime.formal())
        row(layout,self.teach,self.max,self.generate,self.demo,self.another,None)
        self.enable=btn("启用此版",self.select_pack,True)
        self.disable=btn("停用",lambda:self.select_pack(False))
        self.erase=btn("清除此版式…",self.purge)
        self.export=btn("导出",self.export_pack)
        self.importer=btn("导入",self.import_pack)
        row(layout,self.versions,self.enable,self.disable,self.export,self.importer,None)
        row(layout,label("清除后需重新收集样本。"),None,self.erase).setStretch(0,1)

    def version_state(self):
        from html import escape
        pkg=self.versions.currentData()
        data=getattr(self,"training",None)
        self.enable.setEnabled(bool(pkg and "可选" in self.versions.currentText()))
        self.enable.setText("启用此版")
        if not data:
            return
        headline,progress,note,history,active=data
        body=""
        if pkg:
            _,report,flag=next(entry for entry in history if entry[0]==pkg)
            if flag==1:
                self.enable.setText("正在使用")
            elif active and active>pkg["version"]:
                self.enable.setText("回退至此版")
            a,b=report["baseline"],report["candidate"]
            diff=a["review"]-b["review"]
            change=f"少核 {diff} 张" if diff>=0 else f"多核 {-diff} 张"
            color="#006958" if report["passed"] else "#A22C24"
            body=(f'<div style="font-size:16px;color:{color}"><b>用未参与学习的 {report["n"]} 张复测，{change}，错填 {b["wrong"]} 张</b></div>'
                  '<table width="100%" cellspacing="0" cellpadding="4"><tr bgcolor="#ECF3F5">'
                  '<td>识别方式</td><td>填对</td><td>错填</td><td>漏填</td><td>待核</td></tr>')
            for label,score in (("启用前",a),(f"版本 {pkg['version']}",b)):
                body+=f"<tr><td>{label}</td>"+"".join(f"<td>{score.get(k,'—')} 张</td>" for k in ("filled","wrong","missing","review"))+"</tr>"
            body+="</table>"
        self.info.setHtml(f'<div style="color:#152F40;font-size:14px">{body}<p><b>{escape(headline)}</b><br>'
                          f'{escape(progress)}</p><div style="color:#415F70">{escape(note)}</div></div>')

    def pack_info(self):
        key=self.pack_key
        self.training=None
        self.versions.clear()
        if not key:
            self.info.clear()
            for b in (self.generate,self.teach,self.disable):
                b.setEnabled(False)
            return
        samples=self.store.samples(key)
        history=self.store.history(key)
        train,test=adaptive.split(samples)
        ready=len(test)>=adaptive.HOLD and len(train)>=adaptive.TRAIN
        self.generate.setEnabled(ready and not self.armed)
        same=bool(self.page and self.page.shape==key)
        reason=(self.editor.training_reason(self.rec,self.page,"原件空白" in self.rec.product_issue)
                if same and self.ver else "请打开本店可修改的原件")
        self.teach.setEnabled(bool(not reason and not self.home.print_job and not self.armed))
        self.teach.setToolTip(reason or "仅保留位置和字段摘要。不收录图片和客户信息。")
        scope=(self.rec.shop_platform+" / "+self.rec.shop_name if same else "独立合成样本")
        current=next((p["version"] for p,r,flag in history if flag==1 and r.get("merchant")),None)
        status=f"正在使用版本 {current}" if current else "未启用"
        headline=f"{scope}　·　{status}　·　{'本库' if runtime.formal() else '仅试用'}"
        progress=f"去重后　学习 {len(train)} / 12 张，{len({x['group'] for x in train})} 批　　复测 {len(test)} / 8 张，{len({x['group'] for x in test})} 批"
        note=("本页暂不收录。"+reason if reason else "可收录。请先确认票面原文、规格与本页数量")
        if not ready:
            note+="。学习至少 3 批、3 种排版和 6 组商品字段。复测另需 2 批、3 种新排版，含 5 张有字、2 张空白及干扰项。"
        else:
            note+="。仅用于同店同版新单，连续三次失配自动停用。"
        for pkg,report,flag in history:
            state={-1:"失配停用",1:"使用中",0:"可选" if report["passed"] else "验证失败"}[flag]
            if not report.get("merchant"):state="归属待核"
            self.versions.addItem(f"版本 {pkg['version']}  {state}",pkg)
        self.training=headline,progress,note,history,current
        self.disable.setEnabled(bool(current))
        self.version_state()

    def run_pack(self,fn):
        if self.armed: return self.say("本轮已有任务，请稍候。")
        self.armed=(self.w.async_jobs.submit_dispatch(fn),self.pack_key)
        self.say("正在后台校验样本、版本及留出结果…")

    def learn(self):
        try:
            blank="原件空白" in self.rec.product_issue
            if self.read or self.busy or self.job: return self.say("候选尚未核实，不收录。")
            if not self.editor.teach(self.ver,self.page,self.cid,self.old,blank): return self.say("重复原件或近重复，未计入。")
            self.pack_info()
            self.say("已确认并收录一份本页结构证据。")
            key=self.page.shape
            if len(adaptive.split(self.store.samples(key))[1])>=adaptive.HOLD:
                api=self.w.recognition if runtime.formal() and self.max.isChecked() else None
                self.max.setChecked(False)
                self.run_pack(lambda:self.store.create(key,api))
        except Exception as exc: self.say(exc)

    def generate_local(self):
        key=self.pack_key
        if key: self.run_pack(lambda:self.store.create(key))

    def demo_pack(self):
        if runtime.formal(): return
        def work():
            samples=adaptive.demo_samples()
            for r in samples: self.store.add(r,"fixture-"+r["uid"])
            return self.store.create(samples[0]["layout"])
        self.run_pack(work)

    def select_pack(self,on=True):
        try:
            pkg=self.versions.currentData()
            if not pkg: return self.say("请先导入或生成适配包。")
            self.store.choose(self.pack_key,pkg["version"] if on else None)
            self.pack_info()
            self.say("仅对后续同版式生效，已确认和已打印记录保持不变。" if on else "已停用，恢复常规本地识别。")
        except Exception as exc: self.say(exc)

    def purge(self):
        key=self.pack_key
        if not key or self.armed: return
        answer=QMessageBox.question(self,"清除本版式？",
            f"将删除版式 {key} 的所有样本和版本，无法撤销。保留订单及人工修改。确定删除吗？",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
        if answer==QMessageBox.StandardButton.Yes and key==self.pack_key and not self.armed:
            self.store.clear(key)
            self.pack_info()

    def export_pack(self):
        pkg=self.versions.currentData()
        if not pkg: return
        name,_=QFileDialog.getSaveFileName(self,"导出声明式适配包",str(self.w.base_dir/"recipe.json"),"JSON (*.json)")
        if name:
            try: runtime.local(Path(name)).write_text(json.dumps(pkg,ensure_ascii=False,indent=2),"utf8")
            except Exception as exc: self.say(exc)

    def import_pack(self):
        name,_=QFileDialog.getOpenFileName(self,"导入并用本库留出验证",str(self.w.base_dir),"JSON (*.json)")
        if not name: return
        key=self.pack_key
        def run():
            p=runtime.local(Path(name))
            if p.stat().st_size>32768: raise ValueError("文件过大")
            pkg=json.loads(p.read_text("utf8"))
            if not key or pkg.get("layout")!=key:
                raise ValueError("请选择与当前店铺、版式一致的适配包")
            return self.store.install(pkg)
        self.run_pack(run)
