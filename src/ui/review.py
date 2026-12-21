"""工作台内只读助手与异常队列。"""
from collections import Counter
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QShortcut, QKeySequence
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
    QInputDialog, QLineEdit, QMenu, QPushButton, QVBoxLayout, QWidget, QHeaderView, QTextBrowser)

from ..batch_plan import inspect_exports
from ..dispatch import RULES, summarize
from ..work_tasks import interpret, reason
from .proof import Proof


def fit(table, widths):
    header = table.horizontalHeader()
    header.setStretchLastSection(False)
    header.setMinimumSectionSize(32)
    for i, width in enumerate(widths):
        table.setColumnHidden(i, width is None)
        if width:
            header.setSectionResizeMode(i,QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(i, width)
        elif width == 0:
            header.setSectionResizeMode(i,QHeaderView.ResizeMode.Stretch)


def guard(w, fn):
    try:
        fn()
    except (ValueError, PermissionError, OSError, RuntimeError) as e:
        w.status.setText(f"操作未完成　{e}")


def menu_action(w, layout, title, actions):
    button = QPushButton(title)
    menu = QMenu(button)
    for text, callback in actions:
        menu.addAction(text, lambda checked=False, fn=callback: guard(w, fn))
    button.setMenu(menu)
    layout.addWidget(button)
    return button


class ReviewActions:
    def build_tasks(self, line):
        self.command = QLineEdit()
        self.command.setPlaceholderText("问当前批次，如“只看跨店冲突”")
        self.command.setAccessibleName("顺单助手，本地核对或试排")
        self.command.setClearButtonEnabled(True)
        self.command.setMaxLength(160)
        self.command.setMaximumWidth(340)
        self.command.returnPressed.connect(lambda:guard(self,self.run_command))
        line.addWidget(self.command,1)
        self.task_menu = menu_action(self,line,"顺单助手",[
            ("检查本批问题",lambda:self.task("这批还有什么问题")),
            ("补表差异预览",lambda:self.task("这张表能补哪些")),
            ("按批试排",self.choose_wave),
            ("导出齐了吗",lambda:self.task("这个批次导出齐了吗")),
            ("今日发货汇总 · 当前库全部批次",lambda:self.task("今天发了多少货")),
            ("独立文档与会话",lambda:self.open_page(4))])
        self.task_menu.setToolTip("回车执行输入，或点选本地任务")
        self.setAcceptDrops(True)
        QShortcut(QKeySequence("Ctrl+K"),self,activated=self.command.setFocus)
        QShortcut(QKeySequence("Alt+N"),self,activated=lambda:guard(self,self.next_issue))
        QShortcut(QKeySequence("Ctrl+F"),self,activated=self.search_focus)

    def search_focus(self):
        self.tabs.setCurrentIndex(0)
        self.search.setFocus()

    def dragEnterEvent(self,event):
        if not self.flow.job and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self,event):
        files = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if not self.flow.job and files:
            event.acceptProposedAction()
            guard(self,lambda:self.flow.start(files))

    def run_command(self):
        if self.command.text().strip():
            self.task(self.command.text())

    def choose_wave(self, fields=("urgent","product")):
        options = [self.wave.itemText(i) for i in range(1,self.wave.count())
                   if any(not p["issue"] and p["items"][0]["wave"] == self.wave.itemText(i) for p in self.parcels)]
        if not options:
            self.status.setText("尚未找到可入批的具名批次。请核对表格，或展开「分单规则」按当前选择试排。")
            return
        wave, ok = QInputDialog.getItem(self,"选择目标批次","只预览选中批次　"+" › ".join(RULES[k] for k in fields),
                                       options,0,False)
        if ok:
            self.preview_wave(wave,fields)

    def task(self, message):
        if self.flow.job:
            return
        waves = [self.wave.itemText(i) for i in range(1,self.wave.count())]
        cmd = interpret(message,waves,self.wave.currentText() if self.wave.currentIndex()>0 else "")
        if cmd.op == "priority":
            self.tabs.setCurrentIndex(0)
            self.priority_dialog(cmd.value)
        elif cmd.op == "stock":
            self.stock()
        elif cmd.op == "waiting":
            self.wait_print()
        elif cmd.op == "today":
            from .shipped_dialog import show_today
            report=show_today(self,self.desk.db)
            if report is not None:
                self.status.setText(report.date+"　"+report.headline)
        elif cmd.op == "issues":
            self.tabs.setCurrentIndex(0)
            self.issue_filter(cmd.value)
        elif cmd.op == "supplement":
            self.supplement()
        elif cmd.op == "status":
            self.check_exports()
        elif cmd.op == "sort":
            self.preview_wave(cmd.value,cmd.rule)
        elif cmd.op == "undo":
            self.undo()
        elif cmd.op == "next":
            self.next_issue()
        elif cmd.rule:
            self.choose_wave(cmd.rule)
        else:
            self.status.setText("条件不完整或超出范围，未执行。请点「顺单助手」选择核对、补表、试排或查导出。")
            self.task_menu.setFocus()
            return
        self.command.clear()

    def wave_changed(self):
        if self._wave_scope and self.wave.currentText()!=self._wave_scope[0]:
            _, old=self._wave_scope
            self._wave_scope=None
            self.prior=None
            self.set_rule(old,False)
        else:
            self.render_queue()

    def preview_wave(self,wave,fields):
        if self.wave.findText(wave)<1 or not any(p["items"][0]["wave"]==wave and not p["issue"]
                                                 and p["key"] not in self.omitted for p in self.parcels):
            raise ValueError("该批没有可试排的勾选包，先检查待核、勾选或批次锁")
        self.tabs.setCurrentIndex(0)
        if self._wave_scope:
            self.undo()
        self.prior=("scope",(list(self.rule),self.wave.currentIndex(),self.filter.currentIndex(),
                             self.search.text(),self.issue_kind))
        self._wave_scope=(wave,list(self.rule))
        self.wave.setCurrentText(wave)
        self.search.clear()
        self.issue_kind=""
        self.filter.setCurrentIndex(2)
        self.set_rule(fields,False)
        self.rule_panel.show()
        self.show_order()

    def show_order(self):
        from .dispatch import grid,label,populate
        chosen = self.checked_parcels()
        original = {r.page_id:r.orig_order or n for n,r in enumerate(self.host.records,1)}
        before = sorted(chosen,key=lambda p:original[p["page_id"]])
        index = {p["key"]:i for i,p in enumerate(before,1)}
        moved = sum(i != index[p["key"]] for i,p in enumerate(chosen,1))
        dialog = QDialog(self)
        dialog.resize(min(self.width()-40,980),min(self.height()-40,570))
        dialog.setWindowTitle("试排顺序")
        root = QVBoxLayout(dialog)
        root.addWidget(label(f"{self.wave.currentText()}　选中 {len(chosen)} 包　{moved} 包换位　仅预览，未同步面单","numbers"))
        root.addWidget(label("优先级　"+" › ".join(RULES[k] for k in self.rule)+"　相同条件保留原序。","note"))
        table = grid(root,["原序","新序","批次","运单号","排序依据"])
        values = []
        for i,p in enumerate(chosen,1):
            rows=p["items"]
            why=[]
            for field in self.rule:
                if field=="urgent":
                    why.append("加急" if any(r["urgent"].lower() in ("1","是","true","yes","加急") for r in rows) else "常规")
                elif field in ("variety","combo"):
                    why.append(" / ".join(r["sku"]+" "+r["spec"] for r in rows))
                else:
                    why.append(RULES[field]+" "+"、".join(dict.fromkeys(r[field] for r in rows)))
            values.append([index[p["key"]],i,rows[0]["wave"],rows[0]["tracking"]," › ".join(why)])
        populate(table,values)
        fit(table,[70,70,115,182,0])
        box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("保留预览")
        box.button(QDialogButtonBox.StandardButton.Cancel).setText("撤销试排")
        box.accepted.connect(dialog.accept)
        box.rejected.connect(dialog.reject)
        root.addWidget(box)
        if not dialog.exec():
            self.undo()
        dialog.deleteLater()

    def check_exports(self):
        from .dispatch import selected
        ids = [self.logs[i]["id"] for i in selected(self.history)] if self.tabs.currentIndex()==2 else []
        if not ids and self.tabs.currentIndex()==2 and self.history.currentRow()>=0:
            ids = [self.logs[self.history.currentRow()]["id"]]
        if not ids:
            matches = [b for b in self.logs if self.wave.currentIndex()==0 or any(
                p["items"][0]["wave"] == self.wave.currentText() for p in b["parcels"])]
            if not matches:
                self.status.setText("当前范围没有已确认批次。请先预览已核实的包裹，或在批次记录中选中目标。")
                return
            if len(matches)>1:
                choices = ["全部已确认批次"]+[
                    f'{n}　{b["name"]}　{len(b["parcels"])} 包　{b["created"].replace("T"," ")}'
                    for n,b in enumerate(matches,1)]
                choice, ok = QInputDialog.getItem(self,"查导出","选择检查范围",choices,0,False)
                if not ok:
                    return
                if choice!=choices[0]:
                    matches = [matches[choices.index(choice)-1]]
            ids = [b["id"] for b in matches]
        self.flow.begin("核对锁定顺序与成品摘要",False)
        desk=self.desk
        self.flow.run(lambda:inspect_exports(desk,ids), self.show_check)

    def show_check(self, checks):
        from .dispatch import label
        self.flow.end()
        good=sum(i["complete"] for i in checks)
        self.status.setText(f"最近按批导出　完整 {good} / {len(checks)} 批")
        dialog=QDialog(self)
        dialog.setWindowTitle("导出核对")
        dialog.resize(min(self.width()-40,800),400)
        layout=QVBoxLayout(dialog)
        layout.addWidget(label(self.status.text(),"numbers"))
        text=QTextBrowser()
        text.setPlainText("\n\n".join(f'{i["name"]}　' + ("三份成品完整" if i["complete"] else "需重新导出") +
                          ("\n原件缺失、已变或非 XPS，检查运单　"+"、".join(i["missing"]) if i["missing"] else "") +
                          f'\n{i["status"]}\n{i["folder"]}'
                          for i in checks))
        layout.addWidget(text,1)
        back=QPushButton("定位需重导批次" if good<len(checks) else "查看批次")
        back.clicked.connect(dialog.accept)
        layout.addWidget(back)
        if dialog.exec():
            self.tabs.setCurrentIndex(2)
            ids={i["id"] for i in checks if not i["complete"] or good==len(checks)}
            for n,b in enumerate(self.logs):
                self.history.item(n,0).setCheckState(Qt.CheckState.Checked if b["id"] in ids else Qt.CheckState.Unchecked)
            self.history.setFocus()
            self.status.setText("核对勾选范围，点「整批导出」另存快照。不会重新建批。")
        dialog.deleteLater()

    def supplement(self):
        files,_=QFileDialog.getOpenFileNames(self,"补表差异预览","","订单或装箱表 (*.csv *.xlsx *.xlsm)")
        if files:
            self.flow.start(files,supplement=True)

    def local_read(self):
        p=self.current(self.table,self.preview)
        rec=self.host.table_model.get_record(p["page_id"])
        if not rec:
            raise ValueError("尚未关联原页，请先核对归属")
        self.read_image(False,rec)

    def exclude_current(self):
        from .dispatch import ask
        rows=self.current(self.table,self.preview)["items"]
        options=[f'{n}　{r["platform"]} / {r["shop"]}　订单 {r["order"]}　明细 {r["line"]}　原行 {r.get("_origin",{}).get("row","—")}'
                 for n,r in enumerate(rows,1)]
        answer,ok=QInputDialog.getItem(self,"核对原订单","选择经核实需要排除的明细",options,0,False)
        if ok and ask(self,"排除行","已核实下列明细不属于本包？\n"+answer+"\n后续可在商品管理找回。"):
            self.desk.revise(rows[options.index(answer)]["_id"],disable=True)
            self.sync()
            self.refresh()

    def issue_filter(self, kind=""):
        self.issue_kind=kind
        self.filter.blockSignals(True)
        self.filter.setCurrentIndex(1)
        self.filter.blockSignals(False)
        self.render_queue()
        counts=Counter(reason(p) for p in self.preview)
        self.status.setText("当前范围待核　"+"　".join(f"{key} {n} 包" for key,n in counts.items())
                            if counts else "当前范围没有此类异常。可清除搜索或切换批次。")
        if self.preview:
            self.select_issue(0)

    def select_issue(self,index):
        self.table.setCurrentCell(index,1)
        self.table.setFocus()
        self.proof_for_row()

    def next_issue(self):
        if self.flow.job:
            return
        pos=self.table.currentRow()
        for n in range(1,len(self.preview)+1):
            i=(pos+n)%len(self.preview)
            if self.preview[i]["issue"] and i!=pos:
                self.select_issue(i)
                return
        self.status.setText("当前范围没有下一包。未核实的包裹将保留待核。")

    def proof_for_row(self, *args, force=False):
        idx=self.table.currentRow()
        if idx<0 or idx>=len(self.preview) or not (force or self.preview[idx]["issue"]):
            self.close_proof(False)
            return
        self.proof.show()
        self.rule_panel.hide()
        self.fit_queue()
        self.proof.present(self.preview[idx])

    def close_proof(self, focus=True):
        self.proof.timer.stop()
        self.proof.hide()
        self.fit_queue()
        if focus:
            self.table.setFocus()

    def fit_queue(self):
        if not hasattr(self,"proof"):
            return
        opened=not self.proof.isHidden()
        narrow=self.width()<970
        self.table.setVisible(bool(getattr(self,"preview",())) and not (narrow and opened))
        self.totals.hide()
        if opened and not narrow:
            self.proof.setFixedWidth(max(456,min(548,int(self.width()*.43))))
        else:
            self.proof.setMinimumWidth(0)
            self.proof.setMaximumWidth(16777215)
        fit(self.table, [None,103,166,None,None,0,57,None,None,None] if opened else
            [50,104,166,88,76,0,56,72,110 if self.width()>=1130 else None,182 if self.width()>=1100 else None])

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.fit_queue()

    def reset_issue(self):
        self.issue_kind=""
        self.render_queue()
