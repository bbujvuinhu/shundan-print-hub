"""顺单实时队列。沿用 MainWindow 的记录、授权、设备和打印任务。"""
from copy import deepcopy
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence,QShortcut
from PySide6.QtWidgets import (QDialog,QWidget,QFrame,QHBoxLayout,QVBoxLayout,QPushButton,QLabel,
    QLineEdit,QComboBox,QMenu,QSizePolicy,QStackedLayout)

from .. import __version__, runtime, queue_metrics, manifest, quantities
from ..dispatch import natural
from ..live_queue import project
from .dialogs import BatchPrintConfirmDialog
from .intake import source_status
from .river import QueueView

STYLE = """
QWidget#LiveDesk { background:#FAFCFD; color:#152F40; }
QWidget#LiveDesk QLabel { background:transparent; border:none; color:#536782; font-size:13px; }
QWidget#LiveDesk QFrame#ledger { background:#152F40; border:none; border-radius:6px; }
QWidget#LiveDesk QLabel#figures { color:#dbe8ed; font-size:13px; }
QWidget#LiveDesk QLabel#ready { color:white; font-size:18px; font-weight:700; }
QWidget#LiveDesk QPushButton#held, QWidget#LiveDesk QPushButton#loose { color:#FFE1AD; font-size:14px; padding:5px 10px; background:#2e4a5f; }
QWidget#LiveDesk QPushButton#held:disabled { color:#ccdae1; background:transparent; }
QWidget#LiveDesk QPushButton#held:hover, QWidget#LiveDesk QPushButton#loose:hover { background:#486477; }
QWidget#LiveDesk QLabel#title { color:#152F40; font-size:21px; font-weight:700; }
QWidget#LiveDesk QLabel#total { color:#152F40; font-size:16px; font-weight:700; }
QWidget#LiveDesk QPushButton { color:#006958; background:transparent; font:600 14px "Microsoft YaHei UI";
    border-radius:5px; padding:7px 11px; border:0; min-height:20px; }
QWidget#LiveDesk QPushButton:hover { background:#d9efe9; }
QWidget#LiveDesk QPushButton:pressed { background:#c7e8df; }
QWidget#LiveDesk QPushButton:disabled { color:#91a2ba; }
QWidget#LiveDesk QPushButton#cta { background:#006958; color:white; padding:9px 20px; font-size:15px; }
QWidget#LiveDesk QPushButton#cta:hover { background:#06564f; }
QWidget#LiveDesk QPushButton#cta:disabled { background:#afc0dd; color:white; }
QWidget#LiveDesk QPushButton#alert { color:#924c12; font-size:13px; padding:4px 8px; text-align:left; }
QWidget#LiveDesk QPushButton#alert:hover { background:#fff0dc; }
QWidget#LiveDesk QPushButton#source { color:#506486; background:#e0e9ef; font-size:12px; padding:4px 11px; }
QWidget#LiveDesk QFrame#paper { background:white; border:1px solid #DDE5EA; border-radius:6px; }
QWidget#LiveDesk QLineEdit, QWidget#LiveDesk QComboBox { background:white; color:#1c3755;
    selection-background-color:#006958; border:1px solid #DDE5EA; border-radius:5px; font-size:13px;
    min-height:22px; padding:5px 9px; }
QWidget#LiveDesk QLineEdit:focus { border-color:#006958; }
QWidget#LiveDesk QPushButton:focus { border:1px solid #6d93ff; }
"""


def button(text,slot,name=""):
    b=QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setObjectName(name)
    b.clicked.connect(lambda:slot())
    return b


def label(text,name=""):
    widget=QLabel(text)
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def bar(root):
    row=QHBoxLayout()
    row.setSpacing(8)
    root.addLayout(row)
    return row


class LiveDesk(QWidget):
    def __init__(self,host):
        super().__init__(host)
        self.host=host
        self.counts=({},0,0)
        self.planner=False
        self.setObjectName("LiveDesk")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground,True)
        self.setStyleSheet(STYLE)
        self.lines=[]
        self.seen=set()
        self.checking=self.previewing=False
        self.projection=self.print_job=""
        self.print_snapshot=[]
        self.history=[]
        self.retired=False
        self.ai_proofs={}
        self.dirty=False
        self.status_text=""
        self.blocked=False
        self.last_count=0
        self.refreshes=0
        self.timer=QTimer(self,singleShot=True)
        self.timer.timeout.connect(self.read)
        self.stack=QStackedLayout(self)
        self.workspace=QWidget()
        self.stack.addWidget(self.workspace)
        self.root=rv=QVBoxLayout(self.workspace)
        from .manifest_view import ResultView
        self.result=ResultView(self)
        self.result.layout().setContentsMargins(25,14,25,14)
        self.stack.addWidget(self.result)
        rv.setSpacing(12)
        rv.setContentsMargins(30,20,30,20)
        top=bar(rv)
        logo=QLabel()
        logo.setPixmap(host._load_logo_pixmap(35))
        top.addWidget(logo)
        top.addWidget(label(f"顺单  v{__version__}","title"))
        top.addSpacing(5)
        self.source=button("",lambda:host.switch_page(3),"source")
        top.addWidget(self.source)
        top.addStretch()
        from PySide6.QtWidgets import QCheckBox
        self.fast=QCheckBox("高效模式")
        self.fast.setChecked(host.async_jobs.scanner.fast)
        self.fast.setToolTip("优先收单，空闲后按本机负载增加识别进程。取消后恢复均衡模式。")
        self.fast.toggled.connect(host.set_fast)
        top.addWidget(self.fast)
        self.scan_toggle=button("",host.book.toggle_scan)
        self.scan_toggle.hide()
        top.addWidget(self.scan_toggle)
        self.last_run=button("印后清单",self.result.show_run)
        self.last_run.setToolTip("查看最近 30 批。旧批没有商品快照，请查原打印记录。")
        top.addWidget(self.last_run)
        self.picking=button("合并拣货",lambda:host.page_assistant.tasks.open_picking())
        self.picking.hide()
        self.ask=button("助手",self.toggle_ai)
        top.addWidget(self.ask)
        self.replay=button("模拟来单",self.drill)
        self.replay.hide()
        self.input=button("导入原件",host._on_import_files_clicked)
        top.insertWidget(top.count()-1,self.input)
        self.cloud=button("识别中心",self.center)
        top.addWidget(self.cloud)
        self.tools=button("更多  ▾",self.menu)
        top.addWidget(self.tools)
        self.strip=QFrame()
        self.strip.setObjectName("ledger")
        summary=QHBoxLayout(self.strip)
        summary.setContentsMargins(15,5,10,5)
        self.ready=label("","ready")
        self.summary=label("","figures")
        self.quick=None
        self.held=button("待核  0",self.check_now,"held")
        self.loose=button("缺面单  0",self.dispatch,"loose")
        summary.addWidget(self.ready)
        summary.addSpacing(18)
        summary.addWidget(self.held)
        summary.addWidget(self.loose)
        summary.addStretch()
        summary.addWidget(self.summary)
        rv.addWidget(self.strip)
        self.filter_bar=QWidget()
        controls=QHBoxLayout(self.filter_bar)
        controls.setContentsMargins(0,1,0,0)
        rv.addWidget(self.filter_bar)
        self.title=label("待打印","total")
        controls.addWidget(self.title)
        self.batch=QComboBox()
        self.batch.setFixedWidth(153)
        self.batch.currentIndexChanged.connect(lambda:self.render(False))
        controls.addWidget(self.batch)
        self.search=QLineEdit()
        self.search.setMinimumWidth(110)
        self.search.setMaximumWidth(244)
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("查运单、店铺或商品　Ctrl+F")
        self.search.textChanged.connect(lambda:self.render(False))
        controls.addWidget(self.search,1)
        self.pick=button("全选当前",self.pick_range)
        self.pick.setToolTip("只更改本页当前结果。新到面单不会跟选。")
        controls.addWidget(self.pick)
        self.order=button("按商品排",self.sort)
        self.order.setToolTip("按商品与规格排序，同款保持先后。Ctrl+L")
        self.undo=button("撤销",self.restore)
        self.undo.setToolTip("撤销上次调序，保留新到面单。Ctrl+Z")
        controls.addWidget(self.order)
        controls.addWidget(self.undo)
        self.paper=paper=QFrame()
        paper.setObjectName("paper")
        rv.addWidget(paper,1)
        body=QVBoxLayout(paper)
        body.setContentsMargins(1,1,1,1)
        self.queue=q=QueueView(self)
        body.addWidget(q,1)
        q.moved.connect(self.move)
        q.toggle.connect(self.toggle)
        q.inspect.connect(self.inspect)
        q.openProof.connect(lambda pid:self.center(pid=pid))
        self.reader=None
        q.focusChanged.connect(self.footer)
        self.top_pad=QWidget()
        body.addWidget(self.top_pad,1)
        self.empty=QWidget()
        empty=QVBoxLayout(self.empty)
        empty.setSpacing(8)
        empty.addStretch()
        from .river import illustration
        self.art=art=QLabel()
        art.setPixmap(illustration().scaledToWidth(216,Qt.TransformationMode.SmoothTransformation))
        empty.addWidget(art,0,Qt.AlignmentFlag.AlignHCenter)
        self.empty_title=label("等待第一张面单","title")
        self.empty_sub=label("")
        self.empty_action=button("",self.start_action,"cta")
        self.empty_action.setMinimumWidth(156)
        self.launch=button("备份与切换",host.open_upgrade,"cta")
        self.start_pick=button("两批演练",lambda:host.page_assistant.tasks.open_picking(),"cta")
        self.own_pick=button("用自己的副本",lambda:host.page_assistant.tasks.open_picking(own=True))
        self.pick_entry=QWidget()
        choices=QHBoxLayout(self.pick_entry)
        choices.setContentsMargins(0,0,0,0)
        self.start_pick.hide()
        self.own_pick.hide()
        choices.addWidget(self.launch)
        self.launch.setVisible(not runtime.formal())
        self.practice=button("练习连续核对  ·  9 张",host.intake.practice,"cta")
        choices.insertWidget(0,self.practice)
        self.practice.setVisible(not runtime.formal())
        self.launch.setObjectName("switchMode")
        self.empty_action.setObjectName("singleDrill")
        choices.addWidget(self.empty_action)
        for widget in (self.empty_title,self.empty_sub,self.pick_entry):
            empty.addWidget(widget,0,Qt.AlignmentFlag.AlignHCenter)
        body.addWidget(self.empty,0)
        from .ai_panel import Composer
        self.ai=Composer(host.page_assistant.tasks,home=True)
        self.ai.setMaximumWidth(950)
        self.ai.setMinimumWidth(690)
        body.addWidget(self.ai,0,Qt.AlignmentFlag.AlignHCenter)
        self.pad=QWidget()
        body.addWidget(self.pad,1)
        self.ai_open=False
        self.ai.edit.textChanged.connect(self.keep_ai)
        host.page_assistant.tasks.refresh()
        self.alert=button("",self.review,"alert")
        summary.addWidget(self.alert)
        self.alert.setStyleSheet("QPushButton#alert{color:#FFE5B9;background:#2A495C;} QPushButton#alert:hover{background:#365F76;}")
        self.bottom=QWidget()
        foot=QHBoxLayout(self.bottom)
        foot.setContentsMargins(1,0,0,0)
        self.total=label("","total")
        foot.addWidget(self.total)
        foot.addStretch()
        self.printer=QComboBox()
        self.printer.setFixedWidth(190)
        self.printer.setModel(host.cb_printer.model())
        self.printer.setCurrentIndex(host.cb_printer.currentIndex())
        self.printer.activated.connect(host.cb_printer.setCurrentIndex)
        host.cb_printer.currentIndexChanged.connect(self.printer.setCurrentIndex)
        host.cb_printer.currentIndexChanged.connect(lambda:self.footer())
        self.printer.setVisible(runtime.formal())
        foot.addWidget(self.printer)
        self.detail=button("看原件",self.inspect)
        self.cta=button("预览打印",self.preview,"cta")
        self.detail.setMinimumWidth(112)
        self.cta.setMinimumWidth(180)
        foot.addWidget(self.detail)
        foot.addWidget(self.cta)
        rv.addWidget(self.bottom)
        from .feedback import Feedback
        self.feedback=Feedback(self)
        info=bar(rv)
        self.hint=label("")
        info.addWidget(self.hint,1)
        info.addWidget(self.feedback)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.feedback.progress.hide()
        for key,fn in [("Ctrl+Z",self.restore),("Ctrl+L",self.sort)]:
            sc=QShortcut(QKeySequence(key),self,activated=fn)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        host.async_jobs.job_finished.connect(self.done)
        host.async_jobs.job_failed.connect(self.failed)
        host.intake.changed.connect(self.status)
        self.render(False)
        self.status()
        from .receiving import attach
        attach(self)

    def keep_ai(self,text):
        # Clearing a submitted command must not dismiss its result when a background
        # recognition event redraws the queue or the execute button takes focus.
        self.ai_open=bool(text) or bool(self.lines and (self.ai_open or self.ai.edit.hasFocus()))

    def toggle_ai(self):
        self.ai_open=not self.ai.isVisible()
        self.ai.setVisible(self.ai_open)
        self.render(False)
        if self.ai_open:
            self.ai.edit.setFocus()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        gap=max(22,(self.width()-1160)//2)
        pad=13 if self.height()<630 else 21
        self.root.setContentsMargins(gap,pad,gap,pad)
        self.root.setSpacing(8 if self.height()<630 else 13)

    def answer(self,text):
        return self.feedback.answer(text)

    def center(self,cohort=None,review=False,text="",pid=""):
        if self.quick and self.quick.isVisible(): self.quick.finish()
        from .read_center import Center
        if self.reader is None:
            self.reader=Center(self)
        self.reader.launch(cohort,review,text,pid)
        return self.reader

    def menu(self):
        w=self.host
        items=[("发货工作台与装箱表",self.dispatch),("识别设置与本机测速",w.open_recognition),("原排单与补打   Alt+1",lambda:w.switch_page(0)),
               ("发货簿与打印记录   Alt+2",lambda:w.switch_page(2)),
               ("文档助手   Alt+3",lambda:w.switch_page(4)),("热敏画板   Alt+4",lambda:w.switch_page(5)),
               ("排序与规则   Alt+5",lambda:w.switch_page(1)),("设备与设置   Alt+6",lambda:w.switch_page(3)),
               ("目录保护…" if runtime.formal() else "备份与切换…",w.open_upgrade)]
        if not runtime.formal():
            items += [("拣货副本与旧演练",self.picking.click),("追加合成面单",self.drill)]
        if not runtime.formal() and not self.lines:
            items.insert(0,("练习连续核对 · 9 张合成单",w.intake.practice))
        menu=QMenu(self)
        for text,fn in items:
            menu.addAction(text,fn)
        plan=menu.addAction("允许 Flash 规划报表指令（本次会话，按预算计费）")
        plan.setCheckable(True)
        plan.setChecked(self.planner)
        plan.toggled.connect(lambda on:setattr(self,"planner",on))
        motion=menu.addAction("减少动效")
        motion.setCheckable(True)
        motion.setChecked(w._prefs["reduce_motion"])
        motion.toggled.connect(w.page_settings.chk_reduce_motion.setChecked)
        menu.exec(self.tools.mapToGlobal(self.tools.rect().bottomLeft()))
        menu.deleteLater()

    def dispatch(self):
        self.host.open_dispatch()

    def start_action(self):
        if self.lines:
            query=self.search.text()
            self.search.clear()
            if query:
                return
            if self.checking:
                self.review()
            elif not self.queue.lines:
                self.review()
        elif runtime.formal():
            self.host.switch_page(3)
        else:
            self.drill()

    def drill(self):
        if self.host.intake.drilling:
            return
        if not self.lines:
            self.host.intake.drill(merged=True)
        else:
            self.host.intake.add_sample()

    def status(self):
        feed=self.host.intake
        info,active=source_status(self.host)
        beat = self.host.gateway.heartbeat if active else ""
        self.source.setText("●   " + ("收单中 · " + beat if beat else info))
        self.source.setToolTip(info + "  ·  设备与设置  ·  " + str(self.host.base_dir))
        self.source.setStyleSheet("QPushButton#source{color:#08745e;background:#dcf5ed}" if active else "")
        self.replay.hide()
        self.replay.setEnabled(not (feed.drilling or feed.busy))
        self.empty_action.setEnabled(not feed.drilling or bool(self.lines))
        if feed.count!=self.last_count:
            self.last_count=feed.count
            self.status_text=""
        self.empty_action.setVisible(not self.print_job or bool(self.lines))
        self.launch.setVisible(not runtime.formal() and not self.lines and not feed.drilling and not feed.busy)
        self.practice.setVisible(not runtime.formal() and not self.lines and not feed.drilling and not feed.busy)
        if not self.lines:
            if self.print_job:
                self.empty_title.setText("正在核验出纸")
                self.empty_sub.setText("本次顺序已锁定，仍可继续接收新单。")
            elif feed.busy or feed.drilling:
                self.empty_title.setText("正在读取面单…")
                self.empty_sub.setText("先读文字和条码，图片会在后台补读。")
            else:
                self.empty_title.setText("等待下一张面单" if runtime.formal() else "等待面单")
                self.empty_sub.setText(("将面单发送到已配置的虚拟打印机，收到后会在这里出现。" if active else
                                       "请先在设备与设置中检查虚拟打印机和本窗口的接收状态。") if runtime.formal() else
                                      "导入原件或先练习核对、调序与备货。试用不会接收正式订单或发送到设备。")
            self.empty_action.setText("检查接收通道" if runtime.formal() else "试用合成来单")
        self.message()

    def message(self,text=None):
        feed=self.host.intake
        if text is not None:
            self.status_text=text
        note=self.status_text or feed.last or ("拖动或点箭头调序   ·   Alt + ↑ ↓ 微调   ·   Ctrl + P 预览" if self.lines else
             ("可在「更多」里导入面单、补订单表或打开原排单。" if runtime.formal() else
              "试用库独立保存　·　不接入网关，不发送设备。可在「更多」查看拣货副本。"))
        if feed.busy:
            note="原件尚未写完，正在重试…" if feed.waiting else "正在读取新单，当前顺序保留…"
        if feed.error:
            note=feed.error + (f"  ·  {feed.last}" if feed.last else "")
        if self.print_job:
            note=f"正在核验 {len(self.print_snapshot)} 张面单  ·  后到的面单留给下一轮。"
        self.hint.setStyleSheet("color:#A22C24;font-weight:600" if (feed.error or any(i in note for i in ("失败","异常","未明","过期"))) else "")
        self.hint.setText(note)
        self.hint.setToolTip(note)

    def retire(self):
        # A queued Qt result may outlive the SQLite connection during shutdown.
        self.retired=True
        self.timer.stop()
        self.projection=""
        if self.quick and self.quick.isVisible():
            self.quick.finish()
        if self.reader:
            self.reader.armed=None
            if self.reader.isVisible():
                self.reader.finish()

    def schedule(self):
        if self.retired: return
        self.dirty=True
        if not self.projection and not self.timer.isActive():
            # Bounded coalescing under continuous backfill. Do not postpone
            # the first visible page or the final queue projection.
            burst = bool(self.lines) and self.host.async_jobs.recognition_depth()>1
            self.timer.start(155 if burst else 35)

    def read(self):
        if not self.host.on_home():
            self.dirty=False
            return
        if self.projection:
            return
        self.dirty=False
        records=list(self.host.records)
        def measure():
            rows=project(self.host.shipping,records)
            return rows,queue_metrics.summarize(rows,records,self.host.shipping)
        self.projection=self.host.async_jobs.submit_dispatch(measure)

    def done(self,ident,kind,result):
        if self.retired or ident!=self.projection:
            return
        self.projection=""
        self.refreshes+=1
        self.blocked=False
        # 本次正在提交的页单列在底部，只有完成核验后才归入成功或待核。
        result,self.counts=result
        submitting={r.page_id for r in self.print_snapshot}
        by_id={r.pid:r for r in result if r.pid not in submitting}
        self.lines=[by_id[r.page_id] for r in self.host.records if r.page_id in by_id]
        groups={}
        for r in self.lines:
            if not r.issue or (not r.locked and r.version[1]=="pending"):
                groups[r.group]=r.batch+(" · 锁序" if r.locked else "")
        if sum(not k.startswith("lock:") for k in groups)>1:
            groups={"*":"全部未锁批次",**groups}
        old=self.batch.currentData()
        if old and self.batch.count()==1 and "*" in groups:
            old="*"
        if groups!={self.batch.itemData(i):self.batch.itemText(i) for i in range(self.batch.count())}:
            self.batch.blockSignals(True)
            self.batch.clear()
            for key,name in groups.items():
                self.batch.addItem(name,key)
            self.batch.setCurrentIndex(max(0,self.batch.findData(old)))
            self.batch.blockSignals(False)
        self.feedback.rounds.update(self.host.records,self.lines)
        self.feedback.refresh()
        self.status()
        self.render(True)
        if self.quick: self.quick.projected()
        if self.dirty:
            self.schedule()

    def failed(self,ident,kind,error):
        if self.feedback.rounds.pending.pop(ident,None):
            self.message("本地识别中断，请查看待核项。")
            self.schedule()
        if ident==self.projection:
            self.projection=""
            self.blocked=True
            self.message("队列核对失败，暂不打印。"+error)
            self.cta.setEnabled(False)
        if ident==self.print_job:
            self.print_job=""
            self.print_snapshot=[]
            self.message(error if "预览后" in error else "打印任务异常，请先核对台账和出纸。"+error)
            self.schedule()

    @staticmethod
    def printable(row):
        # Only merchandise is missing. Identity, ownership, source, duplicate and print
        # checks already passed in live_queue.project. Keep the explicit confirmation.
        return not row.issue or (runtime.formal() and row.alone and row.version[1]=="pending"
                and row.tracking and not any(word in row.issue for word in
                    ("冲突","不一致","分配","归属","待补识别","重复","打印","占用","锁定")))

    def render(self,animate):
        issues=[r for r in self.lines if r.issue]
        causes,printed,missing=self.counts
        ready=[r for r in self.lines if self.printable(r) and not r.locked]

        from .check_queue import selected_rows
        held=selected_rows(self)
        self.held.setText(f"范围待核  {queue_metrics.numbers(held)} 包   ›")
        self.held.setEnabled(bool(held))
        self.held.setToolTip("按当前批次和搜索条件逐包核对")
        self.loose.setVisible(bool(missing))
        self.loose.setText(f"表格缺面单   {missing}")
        self.summary.setText("")
        self.held.setVisible(bool(held) and not self.checking)
        self.summary.setToolTip(f"全台可打印 {len(ready)} 页　锁序 {sum(r.locked for r in self.lines)} 页　累计核验和归档 {printed} 页")
        if not issues:
            self.checking=False
        query=self.search.text().strip().casefold()
        rows=issues if self.checking else [r for r in self.lines if self.printable(r) and (not r.locked if self.batch.currentData()=="*" else r.group==self.batch.currentData())]
        if query:
            rows=[r for r in rows if query in " ".join((r.title,r.tracking,r.batch,r.issue,manifest.shop(r))).casefold()]
        if rows and rows[0].locked and not self.checking:
            rows.sort(key=lambda r:r.version[7])
        self.ready.setText(f"当前范围  {len({r.pid for r in rows+held}) if not self.checking else len(rows)} 页")
        self.strip.setVisible(bool(self.lines))
        current={r.page_id for r in self.host.records}
        self.queue.omitted.update(current-self.seen)
        self.seen=current
        self.queue.omitted.intersection_update(current)
        self.queue.reviewing=self.checking
        if rows != self.queue.lines:
            self.queue.update_lines(rows,animate and not self.host._prefs["reduce_motion"])
        QTimer.singleShot(0,self.queue,self.queue.metrics)
        self.title.setText("待核原件" if self.checking else "本页勾选")
        self.batch.setToolTip("全部未锁批次可合并预览，锁序批次单独核对。")
        self.batch.setVisible(not self.checking and self.batch.count()>0)
        self.filter_bar.setVisible(bool(self.lines))
        self.order.setVisible(not self.checking)
        self.undo.setVisible(not self.checking)
        self.undo.setEnabled(self.can_restore())
        self.order.setEnabled(len(rows)>1 and not rows[0].locked and not self.print_job)
        if issues:
            groups="      ".join(f"{k} {n}" for k,n in causes.items())
            self.alert.setToolTip(groups+"  ·  展开全部待核列表")
            self.alert.setText("‹  返回待打印队列" if self.checking else
                ("全部问题列表  ›" if len(held)==len(issues) else f"全台待核 {len(issues)} 页  ›"))
        expanded=not self.ai.tables.isHidden() and (not self.lines or self.ai_open or self.ai.edit.hasFocus())
        self.queue.setVisible(bool(rows) and not expanded)
        self.empty.setVisible(not rows and not expanded)
        self.alert.setVisible(bool(issues) and not expanded)
        self.top_pad.setVisible(not self.lines and not expanded)
        self.pad.setVisible(not self.lines and not expanded)
        self.ask.setVisible(True)
        self.top_pad.setVisible(not self.lines)
        self.pad.setVisible(not self.lines)
        self.ai.setVisible(self.ai_open or self.ai.edit.hasFocus())
        self.feedback.setVisible(bool(self.feedback.rounds.active) and not expanded and not self.ai_open and bool(self.lines))
        self.art.setVisible(not self.lines and self.ai.response.isHidden())
        self.bottom.setVisible(bool(rows) and not expanded)
        if not rows and self.lines:
            self.empty_title.setText("没有匹配的面单" if query else "当前面单都需要核对")
            self.empty_sub.setText("换个关键词试试。" if query else "点顶部待核，逐张查原件，确认后再预览。")
            self.empty_action.setText("清除筛选" if query else "查看待核")
        self.footer()

    def inherit_scope(self):
        # Queue checkboxes and exclusions are separate views. Never widen a filtered selection.
        w=self.host
        rows,_=w.proxy_model.selection()
        allowed={r.page_id for r in rows}
        self.seen={r.page_id for r in w.records}
        self.queue.omitted=self.seen-allowed
        self.queue.number()
        self.queue.viewport().update()
        self.footer()

    def pick_range(self):
        if self.checking or self.print_job or self.previewing or self.blocked:return
        current={r.pid for r in self.queue.lines}
        if not current:return
        if current & self.queue.omitted:
            self.queue.omitted.difference_update(current)
        else:
            self.queue.omitted.update(current)
        self.queue.number()
        self.queue.viewport().update()
        self.footer()

    def selected(self):
        if self.checking:
            return []
        return [r for r in self.queue.lines if r.pid not in self.queue.omitted]

    def footer(self):
        chosen=self.selected()
        count=len(chosen)
        printer=self.host.cb_printer.currentText()
        copies=self.host._get_current_print_settings(printer).copies
        self.pick.setVisible(bool(self.queue.lines) and not self.checking)
        self.pick.setText("取消当前" if count and count==len(self.queue.lines) else "全选当前")
        self.pick.setEnabled(not self.print_job and not self.blocked)
        self.cta.setEnabled(bool(chosen) and not self.print_job and not self.blocked)
        self.detail.setText("查看并处理" if self.checking else "看原件")
        if self.checking and self.queue.row()>=0:
            issue=self.queue.lines[self.queue.row()].issue
            self.message(issue)
        if self.checking:
            self.total.setText("待核面单不参与常规打印")
            self.cta.setText("请先核对")
        else:
            qty=quantities.selection(r for r in chosen if not r.issue)
            pending=sum(bool(r.issue) for r in chosen)
            goods=f"商品待补 {pending} 页" if pending else quantities.text(qty,"—")
            paper=self.host._get_current_print_settings(printer).summary_text().split(" · ")[0]
            self.total.setText(f"已选 {queue_metrics.numbers(chosen)} 单  /  {count} 页　 {goods}　 {copies} 份　 {paper}")
            self.cta.setText(("预览打印" if runtime.formal() else "预览模拟打印")+f"   {count*copies} 张")
            if runtime.formal() and not printer:
                self.cta.setText("选择打印机")

    def check_now(self):
        from .check_queue import CheckQueue,selected_rows
        rows=selected_rows(self)
        if not rows:
            return self.message("当前范围没有待核。")
        if self.reader and self.reader.isVisible():
            self.reader.finish()
        if not self.quick:
            self.quick=CheckQueue(self)
        self.quick.launch(rows)

    def review(self):
        self.checking=not self.checking
        self.message("")
        self.search.clear()
        self.render(False)
        self.queue.focus(0,True)
        self.queue.setFocus()

    def toggle(self):
        q=self.queue
        if not self.checking and q.row()>=0:
            q.omitted.symmetric_difference_update({q.current})
            q.number()
            self.footer()
            q.viewport().update()

    def inspect(self):
        q=self.queue
        if q.row()<0:
            return
        row=q.lines[q.row()]
        w=self.host
        if row.version[1]=="unknown" and runtime.formal():
            w.open_unknown_recovery_dialog()
        elif row.alone or (row.issue and row.version[1]=="pending"):
            self.center(pid=row.pid)
        else:
            w.switch_page(0)
            w.edt_search.clear()
            w._on_status_pill_clicked("all")
            w.table_view.select_page_id(row.pid)
            w.set_drawer_visible(True)

    def reorder(self,before,after,proof=None):
        w=self.host
        model=w.table_model
        ids=set(before)
        current={r.page_id:r for r in w.records}
        valid=not (self.print_job or self.previewing or w.table_model.mutations_paused or [k for k in current if k in ids]!=before)
        if valid:
            with w.history_db.batch_transaction():
                if proof is not None:
                    valid=tuple(r for r in project(w.shipping,w.records) if r.pid in ids)==proof
                if valid:
                    valid=w.history_db.reorder_document_pages(before,after)
        if not valid:
            self.message("当前页已变化或锁定，请核对后再调序。")
            self.schedule()
            return False
        swapped=iter(current[pid] for pid in after)
        model.reorder_records([next(swapped) if k in ids else rec for k,rec in current.items()],emit_order=False)
        by_id={r.pid:r for r in self.lines}
        self.lines=[by_id[r.page_id] for r in w.records if r.page_id in by_id]
        self.render(True)
        return True

    def apply(self,rows,note):
        before=[r.pid for r in self.queue.lines]
        after=[r.pid for r in rows]
        if before==after:
            self.message("已经是这个顺序。")
        elif self.reorder(before,after,tuple(self.queue.lines)):
            self.history=(self.history+[(before,after)])[-15:]
            self.undo.setEnabled(True)
            self.message(note)

    def sort(self):
        if self.stack.currentWidget()==self.workspace and self.order.isEnabled() and not self.checking:
            ordered=sorted(self.queue.lines,key=lambda r:(not r.title,natural(r.title)))
            self.apply(ordered,"已按商品排列，同款保持原顺序。")

    def move(self,i,j):
        rows=list(self.queue.lines)
        if not self.checking and 0<=i<len(rows) and 0<=j<len(rows) and i!=j and not rows[i].locked:
            r=rows.pop(i)
            rows.insert(j,r)
            self.apply(rows,f"{manifest.shop(r)} {r.batch} · {r.tracking} 已移到列表第 {j+1} 位。")
            self.queue.focus(self.queue.row(),True)

    def can_restore(self):
        return (not self.checking and not self.print_job and bool(self.history) and
                set(self.history[-1][1]).issubset(r.pid for r in self.queue.lines if not r.locked))

    def restore(self):
        if self.stack.currentWidget()==self.workspace and self.can_restore():
            token=self.history[-1]
            before,after=token
            saved=self.ai_proofs.get(id(token))
            if self.reorder(after,before,proof=saved[1] if saved else None):
                self.history.pop()
                if saved:
                    self.ai_proofs.pop(id(token),None)
                    self.host.page_assistant.tasks.restored(token)
                self.undo.setEnabled(self.can_restore())
                self.message("已撤销调序，保留新到面单。")

    def preview(self):
        w=self.host
        rows=self.selected()
        if (self.stack.currentWidget()!=self.workspace or self.blocked or self.print_job or self.previewing
                or w.side.print_flow.locked or not rows):
            return
        printer=w.cb_printer.currentText().strip()
        if not printer:
            w.switch_page(3)
            return
        if any(x.locked for x in rows) and len({x.group for x in rows})!=1:
            self.message("请选择同一批次。")
            return
        records=[]
        for row in rows:
            record=w.table_model.get_record(row.pid)
            if not record or record.batch_state!="pending":
                self.schedule()
                return
            r=deepcopy(record)
            r._preview_version=row.version
            r._preview_line=row
            records.append(r)
        settings=deepcopy(w._get_current_print_settings(printer))
        from .check_queue import selected_rows
        held=[r for r in selected_rows(self) if not self.printable(r)]
        omitted=[r for r in self.queue.lines if r.pid in self.queue.omitted]
        records[0]._excluded=([manifest.page(r,0,queue_metrics.reason(r.issue)+" · 待核") for r in held]+
                              [manifest.page(r,0,"未勾选") for r in omitted])
        records[0]._outside=max(0,len(self.lines)-len(rows)-len(held)-len(omitted))
        visible={r.pid for r in self.queue.lines}
        def current():
            return (self.batch.currentData(),self.search.text(),frozenset(self.queue.omitted & visible),
                    [r.pid for r in self.selected() if r.pid in visible])
        selection=current()
        review=w.shipping.print_review(records)
        from .. import print_plan
        if runtime.formal():
            try:
                reviewed,_=print_plan.capture(w.history_db,records,"home")
            except ValueError as exc:
                return self.message(str(exc))
        self.previewing=True
        label=("原批次 "+rows[0].batch if len({x.group for x in rows})==1 else f"合并 {len({x.group for x in rows})} 个原批次")
        dialog=BatchPrintConfirmDialog(records,printer,settings,shipping_review=review,
                                        live=label,parent=w)
        try:
            accepted=dialog.exec()==QDialog.DialogCode.Accepted
        finally:
            self.previewing=False
        if not accepted:
            self.message("已取消，顺序和选择已保留。")
            dialog.deleteLater()
            return
        confirmed=dialog.get_confirmed_records()
        authorized=dialog.chk_authorize_risk.isChecked()
        dialog.deleteLater()
        if (not w.on_home() or w.side.print_flow.locked or selection!=current() or
                [r.page_id for r in confirmed]!=[r.pid for r in rows] or
                review!=w.shipping.print_review(confirmed)):
            self.message("放行范围变化，未提交。")
            return
        if printer!=w.cb_printer.currentText().strip() or settings!=w._get_current_print_settings(printer):
            self.message("设备或纸型已变，请重新预览。")
            return
        if not runtime.formal():
            try:
                run=manifest.simulate(w.history_db,confirmed,settings)
            except Exception as exc:
                self.message(f"预览过期，请重新核对。{exc}")
                return
            self.message(f"已模拟打印 {len(confirmed)*settings.copies} 张，未发送设备，不登记发货。")
            self.result.show_run(run)
            return
        if not w._preflight_physical_printer(printer):
            self.message("设备检查未通过，已取消。")
            return
        if printer!=w.cb_printer.currentText().strip() or settings!=w._get_current_print_settings(printer):
            return self.message("设备或纸型已变，请重新预览。")
        try:
            plan=print_plan.approve("home",reviewed,confirmed,printer,settings,
                        authorized=authorized,excluded=records[0]._excluded,
                        checked_numbers={r.page_id for r in confirmed} if authorized else (),
                        hidden=records[0]._outside)
        except ValueError as exc:
            return self.message(str(exc))
        self.print_snapshot=confirmed
        self.print_job=w._submit_print(confirmed,printer,print_settings=settings,approval=plan,
                            log_path=w.log_path,history_db=w.history_db,verify_spooler=True)
        self.order.setEnabled(False)
        self.schedule()
        self.message()
        self.footer()

    def printed(self,ident,res):
        if ident!=self.print_job:
            return
        self.print_job=""
        for r in self.print_snapshot:
            if r.last_batch_id and r.last_batch_id==res.get("batch_id"):
                old=self.host.table_model.get_record(r.page_id)
                if old:
                    old.batch_state,old.print_status=r.batch_state,r.print_status
                    old.last_batch_id,old.last_attempt_id=r.last_batch_id,r.last_attempt_id
                    old.selected=False
        self.print_snapshot=[]
        ok=res.get("ok") and (res.get("verification") or {}).get("ok")
        if res.get("batch_id") and not ok and not res.get("partial_ok"):
            self.result.show_run(res["batch_id"])
        self.message("已提交，请核对出纸。尚未登记发货。" if ok else
                     "未能核验全部出纸，请在原排单核对批次，勿重复打印。")
        self.schedule()
