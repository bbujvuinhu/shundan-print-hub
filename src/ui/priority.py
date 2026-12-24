from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QApplication,
    QPlainTextEdit, QFileDialog, QMenu,
)

from .. import arrange, priority


class ResultDialog(QDialog):
    def __init__(self, parent, report):
        super().__init__(parent)
        self.setWindowTitle("单号排序结果")
        self.resize(594, 395)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        title = QLabel(report.title)
        title.setTextFormat(Qt.PlainText)
        title.setWordWrap(True)
        title.setStyleSheet("font-size:17px;font-weight:600;color:" + ("#12685e" if report.matched and not report.error else "#955324"))
        layout.addWidget(title)
        layout.addWidget(QLabel(report.summary()))
        details = QPlainTextEdit()
        details.setPlainText(report.details())
        details.setReadOnly(True)
        layout.addWidget(details, 1)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        copy = QPushButton("复制完整报告")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(
            "\n".join([report.title, report.summary(), report.details()])))
        buttons.addWidget(copy)
        if report.details()=="无差异":
            details.hide()
            copy.hide()
            self.resize(448,153)
        buttons.addStretch()
        close = QPushButton("知道了")
        close.setProperty("variant", "primary")
        close.setDefault(True)
        close.clicked.connect(self.accept)
        buttons.addWidget(close)


def save(w, template=False):
    stem = "单号排序模板" if template else "全部排单明细"
    redact = w._prefs.get("privacy_redacted", True)
    notice = "仅含单号表头" if template else ("已遮挡收件信息" if redact else "含收件人、电话和地址")
    name, _ = QFileDialog.getSaveFileName(w, f"保存{stem} · {notice} · 明文文件请妥善保管",
        str(w.get_exports_dir() / (stem + datetime.now().strftime("_%Y%m%d_%H%M%S"))),
        "Excel 工作簿 (*.xlsx);;UTF-8 CSV (*.csv)")
    if name:
        try:
            target = Path(name)
            if not target.suffix:
                target = target.with_suffix(".csv" if "CSV" in _ else ".xlsx")
            states = {}
            for r in w.records:
                mark = w.table_model.reading.get(r.page_id)
                if mark and mark[0]() is r:
                    states[r.page_id] = " · ".join(filter(None, mark[1:3]))
            priority.export(target, None if template else list(w.records), states, redact_pii=redact)
            w.toast.success("已保存" + stem + " · " + target.name)
        except Exception as e:
            w.toast.error("保存失败 · " + str(e))


def import_order(w):
    snapshot = arrange.stamp(w.records)
    name, _ = QFileDialog.getOpenFileName(w, "按首张表的单号行序排列全部待排页 · 忽略勾选和筛选", "",
                                          "单号顺序表 (*.xlsx *.csv)")
    if name:
        report = priority.apply(w, Path(name), snapshot)
        ResultDialog(w, report).exec()
        return report


def restore(w):
    try:
        priority.undo(w)
        w.toast.success("已撤销单号排序")
    except Exception as e:
        w.toast.warning(str(e))


def add_actions(w, menu):
    menu.addAction(f"全部在台 {len(w.records)} 页 · 忽略筛选和勾选").setEnabled(False)
    menu.addAction("导出全部排单明细…", lambda: save(w))
    menu.addAction("保存单号排序模板…", lambda: save(w, True))
    menu.addAction("导入单号按表排序（整台）…", lambda: import_order(w))
    menu.addAction("撤销上次单号排序", lambda: restore(w)).setEnabled(bool(getattr(w, "priority_undo", None)))
    menu.addSeparator()


def show_menu(w):
    menu = QMenu(w)
    add_actions(w, menu)
    menu.exec(w.priority_button.mapToGlobal(w.priority_button.rect().bottomLeft()))
    menu.deleteLater()
