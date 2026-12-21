"""独立文件与业务任务入口。列表只投影本会话的原文与结果，不从文档接收命令。"""
from pathlib import Path
from uuid import uuid4
from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QFrame,QHBoxLayout,QLabel,QVBoxLayout,QWidget,QComboBox,
    QTreeWidget,QTreeWidgetItem,QHeaderView,QInputDialog,QSizePolicy)

from ..work_tasks import interpret


class TaskStatus(QLabel):
    def __init__(self, mirror):
        super().__init__()
        self.mirror = mirror

    def setText(self, text):
        self.mirror.setText(text)
        self.mirror.setVisible(bool(text))
        super().setText(text)

    def clear(self):
        self.mirror.clear()
        self.mirror.hide()
        super().clear()


class DocumentWorkspace:
    def workspace(self, layout):
        from .. import runtime
        from PySide6.QtWidgets import QMenu,QPushButton

        def line(parent):
            bar=QHBoxLayout()
            bar.setSpacing(8)
            parent.addLayout(bar)
            return bar

        def label(text="",style="color:#516781;font-size:13px"):
            item=QLabel(text)
            item.setTextFormat(Qt.TextFormat.PlainText)
            item.setStyleSheet(style)
            return item

        def btn(bar,text,task,key):
            b=self._button(text,lambda _=False:self.submit_task(task),key)
            b.setMinimumHeight(32)
            bar.addWidget(b)
            return b

        def flat(b):
            b.setStyleSheet("QPushButton {color:#1755b8;background:transparent;border:1px solid transparent;"
                            "padding:4px 8px;font-weight:600;} QPushButton:hover {background:#e5efff;}"
                            "QPushButton:focus {border:1px solid #1755b8;} QPushButton:disabled {color:#8292a6;}")

        strong="font-size:15px;font-weight:600;color:#162b42"
        self.issue_banner=QFrame()
        self.issue_banner.setObjectName("currentIssues")
        self.issue_banner.setStyleSheet("QFrame#currentIssues {background:#edf4ff;border-radius:7px;}")
        bl=QHBoxLayout(self.issue_banner)
        bl.setContentsMargins(16,10,14,10)
        info=QVBoxLayout()
        self.issue_title=label("", "color:#163754;font-size:18px;font-weight:700")
        info.addWidget(self.issue_title)
        info.addWidget(label("点选原因可直接核对该组的原页和表格。未确认的包裹继续待核。"))
        bl.addLayout(info,1)
        self.issues=btn(bl,"核对当前异常","这批还有什么问题","docIssues")
        self.issues.setProperty("variant","primary")
        layout.addWidget(self.issue_banner)

        self.issue_list=QTreeWidget()
        self.issue_list.setObjectName("reasonList")
        self.issue_list.setHeaderLabels(["待核原因","包数","运单尾号","下一步"])
        self.issue_list.setRootIsDecorated(False)
        self.issue_list.header().setStretchLastSection(True)
        for i,w in enumerate((112,56,110)):
            self.issue_list.setColumnWidth(i,w)
        self.issue_list.setMinimumHeight(98)
        self.issue_list.setUniformRowHeights(True)
        self.issue_list.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.issue_list.setAcceptDrops(False)
        self.issue_list.viewport().setAcceptDrops(False)
        self.issue_style=("QTreeWidget{border:0;font-size:14px;background:white;outline:none;}"
                                      "QTreeWidget::item{height:27px;border-bottom:1px solid #eef2f7;}"
                                      "QTreeWidget::item:hover{background:#edf4ff;} QTreeWidget::item:selected{background:#e1edff;color:#163754;}")
        self.issue_list.setStyleSheet(self.issue_style)
        self.issue_list.itemClicked.connect(self.open_reason)
        self.issue_list.itemActivated.connect(self.open_reason)
        layout.addWidget(self.issue_list,1)

        self.document_bar=QFrame()
        self.document_bar.setObjectName("docDrop")
        db=QHBoxLayout(self.document_bar)
        db.setContentsMargins(0,0,0,0)
        dv=QVBoxLayout()
        dv.setSpacing(6)
        dv.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.drop_title=label("",strong)
        dv.addWidget(self.drop_title)
        self.counts=label()
        self.counts.setWordWrap(True)
        dv.addWidget(self.counts)
        db.addLayout(dv,1)
        self.file_buttons=QHBoxLayout()
        self.file_buttons.setSpacing(9)
        db.addLayout(self.file_buttons)
        self.paste_button=self._button("粘贴文字",self.paste_text,"docPaste")
        flat(self.paste_button)
        self.import_button=btn(self.file_buttons,"选择文件","导入文档","docImport")
        self.file_buttons.addWidget(self.paste_button)
        self.open_result=btn(self.file_buttons,"查看原文","查看结果","docDetails")
        layout.addWidget(self.document_bar,2)
        self.overview=QTreeWidget()
        self.overview.setHeaderLabels(["范围","文件 / 页","单号","读取方式","状态"])
        self.overview.setRootIsDecorated(False)
        self.overview.setAlternatingRowColors(True)
        self.overview.setUniformRowHeights(True)
        self.overview.setStyleSheet("QTreeWidget {border:1px solid #d9e4ef;background:white;font-size:14px;}"
                                   "QTreeWidget::item {height:34px;}")
        self.overview.header().setStretchLastSection(False)
        self.overview.header().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch)
        for i,width in ((0,88),(2,151),(3,95),(4,76)):
            self.overview.setColumnWidth(i,width)
        self.overview.setMinimumHeight(82)
        self.overview.currentItemChanged.connect(self.pick_result)
        self.overview.itemActivated.connect(lambda *_:self.show_results())
        self.overview.setAcceptDrops(False)
        self.overview.viewport().setAcceptDrops(False)
        layout.addWidget(self.overview,1)
        actions=line(layout)
        self.next_step=label()
        self.next_step.setWordWrap(True)
        actions.addWidget(self.next_step,1)
        self.next_review=self._button("核对下一项",self.next_result,"docNext")
        actions.addWidget(self.next_review)
        self.summarize_files=btn(actions,"短总结","查看摘要","docSummary")
        self.stop_button=btn(actions,"停止任务","停止任务","docStop")
        self.stop_button.hide()
        self.empty_help=QFrame()
        self.empty_help.hide()
        self.business_links=links=QFrame()
        links.setObjectName("businessTasks")
        links.setStyleSheet("QFrame#businessTasks{border-top:1px solid #dce4ee;border-bottom:1px solid #dce4ee;}")
        box=QVBoxLayout(links)
        box.setContentsMargins(3,9,3,9)
        box.setSpacing(7)
        work=line(box)
        work.addWidget(label("当前排单",strong))
        self.business_scope=QComboBox()
        self.business_scope.addItems(["工作台已勾选","所有待处理未打印","工作台当前页"])
        self.business_scope.currentIndexChanged.connect(self.change_scope)
        work.addWidget(self.business_scope)
        self.scope_note=label()
        work.addWidget(self.scope_note,1)
        self.read_scope=btn(work,"读取单号","识别面单","docReadScope")
        self.read_scope.setToolTip("按选择范围，只补可靠的空单号，保留人工核正")
        self.more_tasks=QPushButton("更多任务")
        self.more_tasks.setObjectName("docBusinessMenu")
        menu=QMenu(self.more_tasks)
        def action(title,request):
            return menu.addAction(title,lambda _=False:self.submit_task(request))
        self.more_issues=action("检查全部包裹异常","这批还有什么问题")
        action("补表差异预览","这张表能补哪些")
        action("按批试排","先加急，再按商品名")
        action("查批次导出","这个批次导出齐了吗")
        menu.addSeparator()
        action("应用当前排单排序","应用当前排序")
        self.undo_scope=action("撤销排单排序","撤销排序")
        self.more_tasks.setMenu(menu)
        work.addWidget(self.more_tasks)
        handover=line(box)
        handover.addWidget(label("发货登记",strong))
        self.account_scope=label(("本机正式库" if runtime.formal() else "本试用库 · 模拟")+
                                 "　只统计已发订单、商品与件数，打印归档不计入。")
        self.account_scope.setWordWrap(True)
        handover.addWidget(self.account_scope,1)
        self.today_button=btn(handover,"今日发货汇总","今天发了多少货","docToday")
        flat(self.today_button)
        layout.addWidget(links)
        self.progress_note=label()
        self.progress_note.hide()
        self.progress_note.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        layout.addWidget(self.progress_note)
        self._pending_count=0

    def open_reason(self,item,*_):
        self.submit_task(item.data(0,Qt.ItemDataRole.UserRole))

    def change_scope(self,index):
        if hasattr(self,"scope"):
            self.scope.setCurrentIndex(index)
            self.refresh_context()

    def refresh_context(self):
        if not hasattr(self,"scope") or not self.current_id:
            return
        from ..work_tasks import reason, GUIDE
        count=len(self.db.pending_document_pages(self.scope_ids(self.scope.currentData())))
        self.scope_note.setText(f"未打印 {count} 张")
        self.read_scope.setEnabled(count>0)
        self.undo_scope.setEnabled(self.sort_owner==self.current_id)
        selected=self.issue_list.currentItem()
        prior=selected.text(0) if selected is not None else ""
        scroll=self.issue_list.verticalScrollBar().value()
        self.issue_list.clear()
        issues={}
        if hasattr(self.host,"shipping"):
            desk=self.host.shipping
            parts=desk.pending(self.host.records)
            loose=desk.label_preview(self.host.records,parts)
            for p in parts+loose:
                if p.get("orphan") or p["issue"]:
                    key=reason(p) if not p.get("orphan") else "待关联"
                    issues.setdefault(key,[]).append(p["items"][0].get("tracking","")[-4:] or "未读")
        self._pending_count=sum(map(len,issues.values()))
        self.issue_title.setText(f"发货工作台　{self._pending_count} 包待核")
        for key,nums in sorted(issues.items(),key=lambda x:-len(x[1])):
            tip=GUIDE.get(key,GUIDE["其他待核"])
            short={"拆包缺分摊":"补每包装入数，不能照抄订单总数","缺少品名":"对照原单补品名或编码","件数不明":"核实本包件数或局部重读","同号跨店":"先核实发货店铺，不自动选边","重复明细":"核实明细号，重复行不累加","规格冲突":"对照实物、原页和表格","待关联":"核对来源和包裹号，补面单或表格","合包缺分摊":"补各订单装入本包的件数"}.get(key,"查看原件并逐项核对")
            item=QTreeWidgetItem([key,str(len(nums)),"、".join(nums[:2])+("…" if len(nums)>2 else ""),short])
            item.setData(0,Qt.ItemDataRole.UserRole, "只看"+key if key!="其他待核" else "这批还有什么问题")
            item.setToolTip(3,tip)
            self.issue_list.addTopLevelItem(item)
            if key==prior:
                self.issue_list.setCurrentItem(item)
        self._arrange_workspace()
        self.issue_list.verticalScrollBar().setValue(scroll)

    def _arrange_workspace(self):
        if not hasattr(self,"scope") or not self.current_id:
            return
        loaded=bool(self.results)
        pending=bool(self._pending_count)
        blank=not loaded and not pending
        self.issue_banner.setVisible(pending)
        self.issue_list.setVisible(pending and not loaded)
        self.more_issues.setVisible(not pending)
        self.empty_help.hide()
        self.document_bar.parentWidget().layout().setStretchFactor(self.document_bar,1 if blank else 0)
        box=self.document_bar.layout()
        box.setDirection(QHBoxLayout.Direction.TopToBottom if blank else QHBoxLayout.Direction.LeftToRight)
        box.setContentsMargins(*((18,12,18,12) if blank else (0,4,0,4)))
        box.setSpacing(14 if blank else 6)
        box.setStretch(0,0 if blank else 1)
        box.setAlignment(Qt.AlignmentFlag.AlignVCenter if blank else Qt.AlignmentFlag(0))
        self.file_buttons.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for part in (self.drop_title,self.counts):
            part.setAlignment(Qt.AlignmentFlag.AlignCenter if blank else Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter)
        self.document_bar.setStyleSheet("QFrame#docDrop{background:#eff5ff;border:1px dashed #a8c0e4;border-radius:7px;}" if blank else "")
        self.drop_title.setText("导入或拖入文档" if blank else ("本会话" if loaded else "独立文档"))
        self.drop_title.setStyleSheet(("font-size:19px;" if blank else "font-size:15px;")+"color:#163754;font-weight:700;")
        self.open_result.setVisible(loaded)
        self.overview.setVisible(loaded)
        self.summarize_files.setVisible(loaded)
        self.next_step.setVisible(loaded)
        self.import_button.setText("添加文件" if loaded else "选择文件")
        self.import_button.setProperty("variant","primary" if blank else "")
        self.import_button.style().unpolish(self.import_button)
        self.import_button.style().polish(self.import_button)
        if not loaded:
            self.counts.setText("本地读取 PDF、图片、文字与面单，文件只在当前会话查看。" if blank else
                                "可拖入或选择文件，只读当前会话，不加入排单。")
        if hasattr(self,"chat_history"):
            state=getattr(self,"tasks",None) and self.tasks.states.get(self.current_id)
            self.business_links.setVisible(not state)
            self.document_bar.setVisible(not state or loaded)
            self.chat_history.setVisible(bool(self.conversation.turns) and not state)
            if state:
                self.issue_banner.hide()
                self.issue_list.hide()


    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,"issue_style"):
            style=self.issue_style.replace("height:27px","height:38px") if self.height()>=650 else self.issue_style
            if self.issue_list.styleSheet()!=style:
                self.issue_list.setStyleSheet(style)

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh_context()

    def pick_result(self,current,previous):
        if current is not None:
            self.table.selectRow(self.overview.indexOfTopLevelItem(current))

    def next_result(self):
        size=len(self.results)
        current=self.table.currentRow()
        for n in range(size):
            index=(current+n+1)%size
            key=self.table.item(index,0).data(Qt.ItemDataRole.UserRole)
            if self.results[key].state not in ("read","match"):
                self.overview.setCurrentItem(self.overview.topLevelItem(index))
                self.show_results()
                return

    def update_work(self, read, review):
        results=list(self.results.values())
        business=sum(bool(v.page) for v in results)
        self.counts.setText(f"独立文件 {len(results)-business} 页　排单 {business} 张　待核 {review}")
        self._arrange_workspace()
        self.next_review.setVisible(bool(review))
        self.summarize_files.setEnabled(bool(results))
        self.stop_button.setVisible(self.jobs.busy)
        self.undo_scope.setEnabled(self.current_id==self.sort_owner)
        self.next_step.setText(f"已读 {read} 页。"+("请核对留空、冲突或失效页。" if review else "按回车查看原文与核对依据。")
                               if results else "无文件时，可直接核对工作台。")
        if results and self.overview.currentItem() is None:
            self.overview.setCurrentItem(self.overview.topLevelItem(0))

    def short_summary(self):
        numbers=Counter(r.reading for r in self.results.values() if r.reading)
        lines=sum(len(v.local.text.splitlines()) for v in self.results.values())
        return (self.summary.text()+f"\n本地统计　{lines} 行文字　{len(numbers)} 个不同单号　"
                f"{sum(n>1 for n in numbers.values())} 个单号重复出现。")

    def submit_task(self,message):
        self.chat_input.setText(message)
        self._submit_chat()

    def business_task(self,message):
        if interpret(message).op=="today":
            from .shipped_dialog import show_today
            show_today(self,self.db)
            return True
        if not hasattr(self.host,"open_task"):
            return False
        waves={r["wave"] for p in self.host.shipping.pending(self.host.records) for r in p["items"] if r["wave"]}
        cmd=interpret(message,waves)
        if cmd.op=="choose" and not cmd.rule:
            return False
        result=self.selected_result()
        if (cmd.op=="supplement" and result and not result.page and result.original
                and Path(result.original.path).suffix.lower()==".csv"):
            self.host.open_task(message,paths=[result.original.path],digest=result.original.digest)
        else:
            self.host.open_task(message)
        self.refresh_context()
        return True

    def paste_text(self):
        text,ok=QInputDialog.getMultiLineText(self,"读取独立文字","粘贴需要读取的内容。文字只作为文档处理。")
        if ok:
            self.read_text(text)

    def read_text(self,text):
        if not text.strip() or len(text)>1000000:
            self.status.setText("请选择非空文字，超过一百万字请另存为文件。")
            return
        import tempfile
        folder=Path(tempfile.gettempdir())
        if folder.drive.upper()=="C:":
            folder=self.settings_path.parent.parent/"tmp"
        folder.mkdir(parents=True,exist_ok=True)
        from .. import vault
        if vault.active:
            folder = vault.active.root / "tmp/受保护"
            folder.mkdir(exist_ok=True)
        path=folder/("粘贴文字-"+uuid4().hex[:10]+".txt")
        try:
            if vault.active:
                vault.active.seal(path,text.encode("utf8"))
            else:
                path.write_text(text,"utf8")
            self.pasted.append(path)
            self.import_documents([path])
        except OSError:
            self.status.setText("临时区无法写入，检查可用空间后重试。")
