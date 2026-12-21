"""同机只读核查与独立副本演练。"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget)

from .. import __version__, runtime, upgrade
from ..paths import get_app_dir, is_isolated_smoke_test


class Operation(QThread):
    result = Signal(str, object)

    def __init__(self, owner, fn, *args):
        super().__init__(owner)
        self.fn, self.args = fn, args

    def run(self):
        try:
            self.result.emit("", self.fn(*self.args))
        except Exception as exc:
            self.result.emit(str(exc), None)


def describe(info):
    issues = info["differences"]
    text = ["存在差异 · 不得切换或回退" if issues else "核对一致 · 未切换数据",
            f"来源结构 v{info['version']}　→　副本 v{info['after']['结构版本']}　　原库保持不变",
            "来源　"+info["source"], "预演　"+info["bundle"], ""]
    if issues:
        text.extend(issues)
        text.append("请保留两套库并暂停新增业务。逐页核实新增单、出纸和发货情况，补齐差异后重新预演。")
    text.append("原版 → 副本")
    text.extend(f"{name}　{v} → {info['after'][name]}" for name,v in info["before"].items()
                if isinstance(v,int) and name != "版本字段")
    text.append(f"JSON 规则　{len(info['rules'])} 份　　引用原件　{len(info['before']['原件路径'])} 条路径")
    if info["trial"]:
        text.append("试用数据只能演练，不允许转为正式。")
    text.extend(info["notes"])
    text.append("完整页状态和路径见预演目录的「对账完成.json」。再次核对会另存差异清单。")
    return "\n".join(text)


class UpgradeDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.setWindowTitle(f"顺单 v{__version__} · 备份与切换")
        self.resize(860, 685)
        self.setMinimumSize(690, 580)
        self.job = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22,18,22,18)
        layout.setSpacing(10)

        def line(parent):
            row = QHBoxLayout()
            parent.addLayout(row)
            return row

        def button(row, text, fn, primary=False):
            btn = QPushButton(text)
            btn.setAutoDefault(False)
            if primary:
                btn.setProperty("variant","primary")
            btn.clicked.connect(fn)
            row.addWidget(btn)
            return btn

        header = line(layout)
        title = QLabel("正式收单" if runtime.formal() else "安全试用　·　收单关闭")
        title.setProperty("role","view-title")
        header.addWidget(title)
        header.addStretch()
        button(header,"刷新归属",self.refresh)
        self.owner = QLabel()
        self.owner.setTextFormat(Qt.TextFormat.PlainText)
        self.owner.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.owner.setStyleSheet("background:#e7f0fa;color:#1a416a;padding:10px;border-radius:6px;")
        self.owner.setWordWrap(True)
        layout.addWidget(self.owner)
        current = QLabel("当前目录　" + str(main.base_dir))
        current.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        current.setWordWrap(True)
        layout.addWidget(current)
        self.controls = QWidget()
        box = QVBoxLayout(self.controls)
        box.setContentsMargins(0,0,0,0)
        box.setSpacing(8)
        layout.addWidget(self.controls)

        def field(title, hint):
            row = line(box)
            key = QLabel(title)
            key.setMinimumWidth(72)
            row.addWidget(key)
            edit = QLineEdit()
            edit.setPlaceholderText(hint)
            row.addWidget(edit,1)
            def browse():
                picked = QFileDialog.getExistingDirectory(self,title, str(Path.home()))
                if picked:
                    edit.setText(str(Path(picked)))
            button(row, "选择目录", browse)
            return edit

        self.source = field("来源目录","旧版数据根目录，内含 data\\history.sqlite")
        self.bundle = field("预演目录","新建预演时自动生成，也可选择已有预演目录复核")
        self.bundle.setText(str(self.fresh("预演")))
        actions = line(box)
        button(actions,"备份并预演",self.backup,True)
        button(actions,"新建路径",lambda: self.bundle.setText(str(self.fresh("预演"))))
        button(actions,"重新对账",lambda: self.start(upgrade.reconcile,Path(self.bundle.text())))
        button(actions,"生成回退副本",self.restore)
        actions.addStretch()
        button(actions,"恢复说明",self.help)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setStyleSheet("QPlainTextEdit{background:white;border:1px solid #d8e2ee;padding:9px;color:#203850;}")
        layout.addWidget(self.report,1)
        self.help()
        self.footer = QWidget()
        row = QHBoxLayout(self.footer)
        row.setContentsMargins(0,0,0,0)
        self.live = button(row,"正式运行 · 新库",lambda: self.launch(get_app_dir()/runtime.LIVE))
        self.migrated = button(row,"正式运行 · 升级副本",lambda: self.launch(Path(self.bundle.text())/upgrade.WORK))
        row.addStretch()
        button(row,"关闭",self.reject)
        layout.addWidget(self.footer)
        self.refresh()

    def fresh(self, kind):
        return Path.home() / ("顺单"+kind+"-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f"))

    def refresh(self):
        status = runtime.inspect_owner()
        self.owner.setText(status.detail + ("\n禁止接管。预演不会停掉原程序。" if status.blocked else
                                            "\n不自动接单。需核对目录并单独确认。"))
        for btn in (self.live,self.migrated):
            btn.setEnabled(not status.blocked and not runtime.formal() and not is_isolated_smoke_test())

    def help(self):
        self.report.setPlainText(
            "1　先暂停旧版新增业务，核实待处理队列，正常退出。试用请用随附模拟库。选来源，点「备份并预演」。\n"
            "2　核对历史、打印状态、人工留空、规则及批次。原件仍在原路径。旧版配置、云端密钥、设备与自启不会接管。\n"
            "3　需要正式切换时，确认旧版退出、19000 空闲并重新对账。选「正式运行 · 升级副本」后还要单独确认。"
            "「新库」从独立正式目录开始，不载入旧订单。每次双击默认试用。\n\n"
            "回退　先暂停接单，核对队列和出纸，退出正式窗口。重新打开试用，选已有预演目录，点「重新对账」。"
            "有新增单、已打印、结果未知或其他变化时，保留两套库，按差异清单逐单核实。"
            "零差异才可生成原结构回退副本。核对原件路径，保留副本和新库，确认端口空闲后仅启动原程序与未动的原库。"
            "如需从副本恢复，先在独立目录匹配旧程序及其配置，切勿把数据库覆盖到正在运行的目录。")

    def backup(self):
        if not self.source.text().strip():
            self.report.setPlainText("请先选择来源数据目录。练习时选择随附的模拟库。")
            return
        self.start(upgrade.rehearse,Path(self.source.text()),Path(self.bundle.text()))

    def restore(self):
        dest = self.fresh("回退")
        if QMessageBox.question(self,"仅生成回退副本",
                f"请确认正式窗口已退出。对账无差异后将生成原版副本到\n{dest}\n不会覆盖原库或自动切换。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.start(upgrade.rollback,Path(self.bundle.text()),dest)

    def launch(self, path):
        try:
            if runtime.formal() or is_isolated_smoke_test():
                raise PermissionError("只能从普通试用窗口切换")
            runtime.require_free()
            runtime.distinct(runtime.local(path),self.parent().base_dir)
            args = [sys.executable]
            if not getattr(sys,"frozen",False):
                args.append(str(get_app_dir()/"main.py"))
            subprocess.Popen(args+["--formal-review",str(path)],cwd=get_app_dir(),
                             env=dict(os.environ,PYINSTALLER_RESET_ENVIRONMENT="1"))
        except Exception as exc:
            self.report.setPlainText(str(exc))
        self.refresh()

    def start(self, op, *args):
        if self.job:
            return
        self.controls.setEnabled(False)
        self.footer.setEnabled(False)
        self.report.setPlainText("正在校验数据库与规则，请保留原件和窗口…")
        self.job = Operation(self,op,*args)
        self.job.result.connect(self.completed)
        self.job.finished.connect(self.finished_job)
        self.job.start()

    def completed(self, error, info):
        if error:
            text = "已停止，原库未覆盖。请保留现场并在新目录重试。\n"+error
        elif isinstance(info,Path):
            text = f"已生成原结构回退副本\n{info}\n核对原件、队列和端口后再恢复旧版。没有自动切换。"
        else:
            self.source.setText(info["source"])
            text = describe(info)
        self.report.setPlainText(text)

    def finished_job(self):
        self.job.deleteLater()
        self.job = None
        self.controls.setEnabled(True)
        self.footer.setEnabled(True)
        self.refresh()

    def reject(self):
        if self.job is None:
            super().reject()

    def closeEvent(self, event):
        if self.job:
            event.ignore()
        else:
            super().closeEvent(event)
