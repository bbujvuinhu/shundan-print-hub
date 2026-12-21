"""Local import, memory and device-free landscape print proof."""
from pathlib import Path
from PySide6.QtCore import Qt, QRect
from PySide6.QtGui import QPainter, QImage, QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (QDialog, QLineEdit, QComboBox, QFileDialog, QVBoxLayout, QHBoxLayout,
                               QFormLayout, QWidget, QLabel, QCheckBox)

from .. import picking as pick
from ..paths import get_app_dir
from .ai_panel import label, button, row, AMBER, GREEN

CSS = """
QDialog {background:#f3f7fc;}
QLineEdit,QComboBox,QListWidget {border:1px solid #d1dfed;color:#193a59;background:white;
    border-radius:7px;padding:6px 10px;font:14px 'Microsoft YaHei UI';}
QLineEdit:focus,QComboBox:focus {border:1px solid #2853c1;}
QListWidget::item {padding:6px 2px;}
QListWidget::item:selected {color:#183e81;background:#eaf1fc;}
QLabel,QCheckBox {color:#274561;font:14px 'Microsoft YaHei UI';}
"""


def sheet(dialog, title, width):
    dialog.setWindowTitle(title)
    dialog.setStyleSheet(CSS)
    dialog.resize(width, 300)
    dialog.root = root = QVBoxLayout(dialog)
    root.setContentsMargins(22, 18, 22, 18)
    root.setSpacing(12)
    root.addWidget(label(title, 20, weight=600))
    return root


def action(bar, name, fn, solid=False):
    w = button(name, fn, solid)
    w.setAutoDefault(False)
    bar.addWidget(w)
    return w


class FileSheet(QDialog):
    def __init__(self, parent, table=False):
        super().__init__(parent)
        self.table = table
        self.book = parent.book
        root = sheet(self, "选择货号优先表" if table else "导入自己的副本", 700)
        root.addWidget(label("选一份 D 盘单表 CSV / XLSX，表头为「货号、优先级」。小数值在前。" if table else
                             "仅在「自选副本」中试用。支持 CSV / XLSX 装箱表及 XPS / OXPS / RAW / PRN / TSPL 面单。"
                             "只读取你选的 D 盘副本，原件不变。单包一行，批次和店铺缺失时可在下方填写。"))
        bar = row(root)
        self.path = QLineEdit()
        self.path.setPlaceholderText("粘贴完整路径，或点右侧选择文件")
        bar.addWidget(self.path, 1)
        self.browse = action(bar, "选择文件", self.choose)
        self.fields = {}
        if not table:
            form = QFormLayout()
            for key, name in (("wave", "批次"), ("platform", "平台"), ("shop", "店铺")):
                self.fields[key] = edit = QLineEdit()
                edit.setPlaceholderText("可选，仅补原件空白")
                edit.setMaxLength(42)
                form.addRow(name, edit)
            root.addLayout(form)
        self.status = label("文件须位于数据目录以外。仅保留拣货所需字段。", 13, AMBER)
        root.addWidget(self.status)
        self.consent = QCheckBox("已核对货号优先表，保存为本库的排序依据" if table else
                                  "已核对来源、批次与规格，仅用于拣货。请填「状态」列，缺失需核对。")
        root.addWidget(self.consent)
        bar = row(root)
        bar.addStretch()
        action(bar, "取消", self.reject)
        self.ok = action(bar, "确认优先表" if table else "确认导入", self.load, True)
        self.ok.setEnabled(False)
        self.consent.toggled.connect(self.ok.setEnabled)
        for edit in [self.path, *self.fields.values()]:
            edit.textChanged.connect(lambda *_: self.consent.setChecked(False))

    def choose(self):
        formats = "*.csv *.xlsx" if self.table else "*.csv *.xlsx *.xps *.oxps *.raw *.prn *.tspl"
        path, _ = QFileDialog.getOpenFileName(self, self.windowTitle(), str(get_app_dir()),
                                              "本地副本 (" + formats + ")",
                                              options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.path.setText(path)

    def load(self):
        if not self.consent.isChecked():
            return
        try:
            path = Path(self.path.text().strip().strip('"'))
            if self.table:
                ranks, digest = pick.priority(path)
                self.book.save(priority=ranks, table=path.name, confirmed=True)
                self.info = f"已确认 {len(ranks)} 个货号 · {digest[:8]}"
            else:
                rows = pick.import_copy(path, self.book.base, {k:e.text().strip() for k,e in self.fields.items()})
                if not rows:
                    raise pick.TaskError("未读到可核对的行，请检查文件。")
                n = self.book.add(rows)
                self.info = f"新增 {n} 行，跳过已导入 {len(rows)-n} 行。只读副本，原文件未改动。"
            self.accept()
        except (pick.TaskError, ValueError) as exc:
            self.status.setText(str(exc)[:150])
        except Exception:
            self.status.setText("读取失败。请核对纯数据格式、文件权限与 D 盘空间。")


class Paper(QWidget):
    def __init__(self, snapshot):
        super().__init__()
        self.snapshot = snapshot
        self.index = 0
        self.rows = snapshot.tables[0][2]
        self.capacity = 11
        self.pages = max(1, (len(self.rows) + self.capacity - 1) // self.capacity)
        self.setMinimumSize(550, 325)

    def paintEvent(self, event):
        painter = QPainter(self)
        ratio = min(self.width()/1120, self.height()/792)
        painter.translate((self.width()-1120*ratio)/2, (self.height()-792*ratio)/2)
        painter.scale(ratio, ratio)
        painter.fillRect(0, 0, 1120, 792, QColor("white"))
        def put(x, y, width, value, size=18, bold=False, color="#233e57"):
            font = QFont("Microsoft YaHei UI")
            font.setPixelSize(size)
            font.setBold(bold)
            painter.setFont(font)
            painter.setPen(QColor(color))
            text = QFontMetrics(font).elidedText(value, Qt.TextElideMode.ElideRight, width-8)
            painter.drawText(QRect(x+4, y, width-8, 44), Qt.AlignmentFlag.AlignVCenter, text)
        put(40, 25, 1040, "合并拣货单    /    " + self.snapshot.tables[0][0], 26, True)
        put(40, 75, 1040, self.snapshot.scope, 17)
        put(40, 119, 1040, self.snapshot.headline, 19, True, "#264ec2")
        start = self.capacity*self.index
        for i, values in enumerate((self.snapshot.tables[0][1], *self.rows[start:start+self.capacity])):
            y = 182 + i * 44
            painter.fillRect(40, y, 1040, 44, QColor("#244875" if i == 0 else "#eef4fa" if i%2 else "#ffffff"))
            x = 48
            for w, value in zip((65, 95, 110, 83, 98, 240, 68, 265), values):
                put(x, y, w, value, 18, i == 0, "#ffffff" if i == 0 else "#203751")
                x += w
        put(40, 727, 1040, f"仅供本地核对，长字段见 Word。    第 {self.index+1} / {self.pages} 页", 16)
        painter.end()


class Preview(QDialog):
    def __init__(self, parent, snapshot):
        super().__init__(parent)
        self.resize(parent.size())
        self.setWindowTitle("拣货单打印预览")
        self.setStyleSheet("QDialog{background:#dee8f4}")
        root = QVBoxLayout(self)
        bar = row(root)
        bar.addWidget(label("打印预览    /    A4 横向    ·    不连接设备", 16, weight=600), 1)
        bar.addStretch()
        self.prev = action(bar, "上一页", lambda:self.turn(-1))
        self.next = action(bar, "下一页", lambda:self.turn(1))
        self.back = action(bar, "返回拣货队列", self.accept, True)
        self.paper = Paper(snapshot)
        root.addWidget(self.paper, 1)
        self.turn(0)

    def turn(self, delta):
        self.paper.index += delta
        self.prev.setEnabled(self.paper.index > 0)
        self.next.setEnabled(self.paper.index+1 < self.paper.pages)
        self.paper.update()
