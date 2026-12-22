"""工作台的后台任务和协作式暂停。工作线程不直接操作界面。"""
from __future__ import annotations

from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
                               QLineEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget)
from ..batch_plan import GROUP_FIELDS, export_groups, group_plan
from ..dispatch import RULES, summarize
from ..order_tables import OrderTable
from ..supplement import preview, apply
from .supplement_dialog import SupplementDialog


class Gate(QObject):
    progress = Signal(int, int, str)

    def __init__(self):
        super().__init__()
        self.go = Event()
        self.go.set()
        self.cancel = Event()

    def check(self, current, total, message):
        self.progress.emit(current, total, message)
        self.go.wait()
        if self.cancel.is_set():
            raise InterruptedError("操作已停止，已保存的数据保留。可重选原文件或从批次记录继续导出。")


def read_tables(paths, check):
    result = []
    for i, path in enumerate(paths):
        check(i, len(paths), "读表 " + path.name)
        result.append(OrderTable.read(path))
    check(len(paths), len(paths), "请核对列映射")
    return result


class BatchDialog(QDialog):
    def __init__(self, owner, plan):
        from .dispatch import grid, label, populate, row
        super().__init__(owner)
        self.setWindowTitle("确认批次与面单顺序")
        self.resize(min(owner.width(), 1100), min(owner.height(), 680))
        root = QVBoxLayout(self)
        parcels = [p for _, group in plan for p in group]
        n,m,q = summarize(parcels)
        root.addWidget(label(f"{len(plan)} 批    {n} 单 / {m} 包 / {q} 件    ·    将锁定下列顺序和明细", "numbers"))
        root.addWidget(label("优先级    " + "   ›   ".join(RULES[k] for k in owner.rule), "note"))
        table = grid(root, ["批次","批内序","原页","运单号","平台 / 店铺","订单号","商品 / 规格 × 件数","明细号"])
        values = []
        for name, group in plan:
            for index, p in enumerate(group,1):
                first = p["items"][0]
                values.append([name,index,p["label"]["page"],first["tracking"],first["platform"]+" / "+first["shop"],
                    "、".join(dict.fromkeys(r["order"] for r in p["items"])),
                    " / ".join(f'{r["product"]} {r["spec"]} ×{r["qty"]}' for r in p["items"]),
                    "、".join(dict.fromkeys(r.get("line","") for r in p["items"]))])
        populate(table, values, autosize=False)
        from .review import fit
        fit(table,[104,78,64,160,128,0,0,96])
        for name, group in plan[:5]:
            n,m,q = summarize(group)
            root.addWidget(label(f"{name}     {n} 单   {m} 包   {q} 件", "note"))
        dest = row(root)
        dest.addWidget(label("保存到"))
        self.path = QLineEdit(str(owner.host.dirs["exports"]))
        self.path.setReadOnly(True)
        dest.addWidget(self.path, 1)
        change = QPushButton("更换目录")
        change.clicked.connect(self.choose)
        dest.addWidget(change)
        edited=sum(bool(p["label"].get("layout")) for p in parcels)
        note = label((f"去广告 {edited} 张，版式与文案随批锁定。 " if edited else "")+
                     "只导出所选正常包。确认后可重导，不会打印或登记发货。", "note")
        note.setWordWrap(True)
        root.addWidget(note)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        ok = box.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("确认并按批导出")
        ok.setProperty("dispatchPrimary", True)
        ok.setAutoDefault(False)
        back = box.button(QDialogButtonBox.StandardButton.Cancel)
        back.setText("返回调整")
        back.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        root.addWidget(box)

    def choose(self):
        path = QFileDialog.getExistingDirectory(self, "选择保存目录", self.path.text())
        if path:
            self.path.setText(path)


class DeskFlow(QObject):
    def __init__(self, owner, root, actions):
        super().__init__(owner)
        self.owner = owner
        self.jobs = owner.host.async_jobs
        self.jobs.job_finished.connect(self.finished)
        self.jobs.job_failed.connect(self.failed)
        self.actions = actions
        self.job = ""
        self.last_export = None
        self.panel = QWidget()
        root.addWidget(self.panel)
        bar = QHBoxLayout(self.panel)
        bar.setContentsMargins(0, 2, 0, 2)
        self.caption = QLabel()
        self.caption.setMaximumWidth(450)
        self.meter = QProgressBar()
        self.pause = QPushButton("暂停")
        self.stop = QPushButton("停止")
        self.pause.clicked.connect(self.toggle)
        self.stop.clicked.connect(self.cancel)
        bar.addWidget(self.caption)
        bar.addWidget(self.meter,1)
        bar.addWidget(self.pause)
        bar.addWidget(self.stop)
        self.panel.hide()

    def begin(self, message, pausable=True):
        if self.job or self.owner.host.table_model.mutations_paused:
            raise ValueError("还有任务在处理，请稍后再试")
        self.gate = Gate()
        self.gate.progress.connect(self.update)
        self.panel.show()
        self.pause.setText("暂停")
        self.pause.setEnabled(pausable)
        self.stop.setEnabled(pausable)
        self.owner.tabs.setEnabled(False)
        for a in self.actions:
            a.setEnabled(False)
        self.meter.setRange(0,0)
        self.caption.setText(message)
        self.owner.status.show()
        self.owner.status.setText("后台处理中，暂停或停止在当前文件、页面或导出项完成后生效。")

    def end(self):
        self.job = ""
        self.panel.hide()
        self.owner.tabs.setEnabled(True)
        for a in self.actions:
            a.setEnabled(True)

    def run(self, fn, callback):
        self.callback = callback
        self.job = self.jobs.submit_dispatch(fn)

    def toggle(self):
        if self.gate.go.is_set():
            self.gate.go.clear()
            self.pause.setText("继续")
            self.owner.status.setText("已请求暂停，当前步骤完成后等待。点「继续」接着处理。")
        else:
            self.gate.go.set()
            self.pause.setText("暂停")
            self.owner.status.setText("继续处理，已保存的数据保留。")

    def cancel(self):
        self.gate.cancel.set()
        self.gate.go.set()
        self.pause.setEnabled(False)
        self.stop.setEnabled(False)
        self.owner.status.setText("正在停止，等待当前操作安全结束。")

    def update(self, pos, total, text):
        self.caption.setText(f"{text[:40]}   {pos} / {total}")
        self.meter.setRange(0, max(total,1))
        self.meter.setValue(pos)

    def finished(self, ident, kind, result):
        if self.job != ident:
            return
        self.job = ""
        try:
            self.callback(result)
        except Exception as exc:
            self.problem(str(exc))

    def failed(self, ident, kind, error):
        if self.job == ident:
            self.problem(error)

    def problem(self, error):
        self.end()
        self.owner.refresh()
        self.owner.status.show()
        self.owner.status.setText("操作未全部完成 · "+error+"  请重新预览或从批次记录重导。")

    def start(self, paths, *, supplement=False, expected=""):
        self.expected=expected
        self.new_records=[]
        self.supplement = supplement
        paths = list(dict.fromkeys(map(Path,paths)))
        tables = [p for p in paths if p.suffix.lower() in (".csv",".xlsx",".xlsm")]
        self.labels = [p for p in paths if p not in tables]
        self.begin("准备文件")
        self.added = 0
        self.details = []
        self.errors = False
        check = self.gate.check
        if tables:
            self.run(lambda:read_tables(tables,check), self.map_tables)
        else:
            self.read_labels()

    def map_tables(self, tables):
        if self.gate.cancel.is_set():
            self.complete({})
            return
        if self.expected and (len(tables)!=1 or tables[0].sha!=self.expected):
            raise ValueError("会话内的表格已变化，请回到文档助手重新读取")
        planned = self.owner.plan_tables(tables, True)
        if not planned:
            self.end()
            self.owner.status.setText("已取消，本次未写入订单或面单。")
            return
        desk = self.owner.desk
        check = self.gate.check
        self.run(lambda:preview(desk,planned,check), self.differences)

    def differences(self, draft):
        if self.gate.cancel.is_set():
            self.complete({})
            return
        w = self.owner
        dialog = SupplementDialog(w, draft, standalone=self.supplement, labels=bool(self.labels))
        accepted = dialog.exec()
        selection = dialog.selected()
        hold = dialog.hold.isChecked()
        dialog.deleteLater()
        if not accepted:
            self.end()
            w.status.setText("已返回，本次未写入表格、模板或面单。")
            w.table.setFocus()
            return
        if not selection and not hold:
            self.read_labels()
            return
        self.caption.setText("复查原件与锁定状态")
        self.stop.setEnabled(False)
        self.pause.setEnabled(False)
        desk = w.desk
        self.run(lambda:apply(desk,draft,selection,hold_new=hold),self.tables_ready)

    def tables_ready(self, result):
        self.stop.setEnabled(True)
        self.pause.setEnabled(True)
        self.added, changed = result
        self.owner.show_committed(changed)
        self.read_labels()

    def read_labels(self):
        if not self.labels or self.gate.cancel.is_set():
            self.complete({})
            return
        self.callback = self.labels_ready
        self.owner.status.setText(f"新增 {self.added} 条表格明细。继续处理 {len(self.labels)} 份面单。")
        self.job = self.owner.host.load_xps_files_async(self.labels, checkpoint=self.gate.check)

    def labels_ready(self, result):
        self.new_records=list(result["records"])
        self.details.append(f"新增 {len(result['records'])} 页面单，跳过 {len(result['skipped_files'])} 份重复文件")
        if result.get("protected_count"):
            self.details[:0] = result["errors"]
        else:
            self.details.extend(result.get("errors") or [])
        self.errors = bool(result.get("errors"))
        if result.get("ocr_job"):
            self.job = result["ocr_job"]
            self.callback = self.complete
        else:
            self.complete({})

    def complete(self, result):
        if self.new_records and not self.gate.cancel.is_set() and self.owner.desk.settings("ad_template"):
            from ..label_output import apply_scope
            records,self.new_records=self.new_records,[]
            def done(value):
                n,keep,why=value
                self.details.append(f"模板去广告 {n} 张，保留 {keep} 张。{why}")
                self.complete(result)
            self.run(lambda:apply_scope(self.owner.desk,records,self.gate.check),done)
            return
        self.end()
        w = self.owner
        if not self.supplement:
            w.priority=()
            w.issue_kind=""
            if w._wave_scope:
                _,w.rule=w._wave_scope
                w.prompt.setText("、".join(RULES[k] for k in w.rule))
                w._wave_scope=w.prior=None
            w.close_proof(False)
        for widget in (() if self.supplement else (w.wave,w.filter,w.search,w.tabs)):
            widget.blockSignals(True)
            if isinstance(widget,QLineEdit):
                widget.clear()
            else:
                widget.setCurrentIndex(0)
            widget.blockSignals(False)
        w.refresh()
        if self.supplement:
            w.table.setFocus()
        if self.labels and not self.added:
            w.prefer_labels()
        if result.get("write_failed") or result.get("source_changed"):
            self.details.append("有原件变化或识别写入失败，请核对")
            self.errors = True
        state = ("已停止" if self.gate.cancel.is_set() else
                 "部分文件失败" if self.errors else "导入完成")
        w.status.setText("   ·   ".join([state,f"收录或补齐 {self.added} 条明细",*self.details]))
        w.sync_home()

    def confirm_export(self):
        w = self.owner
        parts = w.checked_parcels()
        plan = group_plan(parts, (b["name"] for b in w.logs), GROUP_FIELDS[w.grouping.currentText()])
        rule = list(w.rule)
        versions = self.page_versions(parts)
        dlg = BatchDialog(w, plan)
        accepted = dlg.exec()
        destination = Path(dlg.path.text())
        dlg.deleteLater()
        if not accepted:
            w.status.setText("已返回预览。批次未锁定，可修改或撤销排序。")
            return
        if rule != w.rule or parts != w.checked_parcels():
            raise ValueError("勾选或优先级已变化，请重新预览")
        self.begin("正在锁定批次",False)
        desk = w.desk
        self.last_export = None
        def confirmed(ids):
            w.host.table_model.set_page_ids_selected([p["page_id"] for p in parts],False)
            # 界面仍被任务锁定。导出完成切换批次页时统一刷新，异常走 problem 刷新。
            w.prior = None
            self.pause.setEnabled(True)
            self.stop.setEnabled(True)
            check = self.gate.check
            self.run(lambda:export_groups(desk,ids,destination,check),self.exported)
        def commit():
            from ..history_db import compute_file_sha256
            checked = set()
            for p in parts:
                for proof in [p["label"], *(r.get("_origin",{}) for r in p["items"])]:
                    path=proof.get("path")
                    if not path:
                        continue
                    key=(path,proof.get("sha"))
                    if key in checked:
                        continue
                    if not Path(path).is_file() or compute_file_sha256(Path(path))!=key[1]:
                        raise ValueError(f"原件已变或缺失，请核对 {Path(path).name} 和运单 {p['items'][0]['tracking']}")
                    checked.add(key)
            with desk.db.batch_transaction():
                if versions!=self.page_versions(parts):
                    raise ValueError("确认前面单版本或状态已变，请重新预览")
                return desk.confirm_groups(plan,rule)
        self.run(commit,confirmed)

    def page_versions(self,parts):
        ids={p["page_id"] for p in parts}
        with self.owner.desk.db.batch_transaction() as con:
            return [tuple(r) for r in con.execute("SELECT page_id,field_version FROM pages WHERE is_active=1 ORDER BY page_id")
                    if r[0] in ids]

    def export(self, ids, parent):
        if not ids:
            raise ValueError("请勾选要导出的批次")
        self.begin("正在导出")
        self.last_export = None
        desk = self.owner.desk
        check = self.gate.check
        self.run(lambda:export_groups(desk,ids,parent,check), self.exported)

    def exported(self, value):
        self.end()
        folder, report = self.last_export = value
        result = "全部完成" if report["全部完成"] else "未全部完成"
        issues = [s for b in report["批次"] for s in b["失败"]]
        note = "   ·   " + issues[0] + "，详见导出结果.json" if issues else ""
        if self.owner.tabs.currentIndex() == 2:
            self.owner.refresh()
        else:
            self.owner.tabs.setCurrentIndex(2)
        self.owner.report_note.setText(f'{result}　完整 {report["完整批数"]} / {report["批数"]} 批　　点击「核对导出」回读成品，勾选后可重导。')
        self.owner.status.setText(f'{result}    完整 {report["完整批数"]} / {report["批数"]} 批   ·   {folder}{note}')
