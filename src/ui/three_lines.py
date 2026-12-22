"""Masked local results, separate from order edits and customer-facing exports."""
from pathlib import Path
from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import QDialog,QLabel,QVBoxLayout,QHBoxLayout,QPlainTextEdit,QComboBox,QPushButton,QFileDialog,QMessageBox
from .. import three_lines as core,runtime,vault

class Results(QDialog):
    def __init__(self,w,rows):
        super().__init__(w)
        self.setWindowTitle("三行结果 · 本机加密保存")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(640,370)
        v=QVBoxLayout(self)
        self.total=QLabel()
        self.total.setWordWrap(True)
        self.total.setStyleSheet("font-weight:600;color:#174678;padding:5px;")
        v.addWidget(self.total)
        h=QHBoxLayout()
        v.addLayout(h)
        self.pick=QComboBox()
        self.pick.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.pick.currentIndexChanged.connect(self.refresh)
        h.addWidget(self.pick,1)
        self.next=QPushButton("下一单")
        self.next.clicked.connect(lambda:self.pick.setCurrentIndex((self.pick.currentIndex()+1)%max(self.pick.count(),1)))
        h.addWidget(self.next)
        self.note=QLabel()
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.PlainText)
        v.addWidget(self.note)
        self.body=QPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setStyleSheet("QPlainTextEdit {background:#f5f9fd;color:#173655;border:1px solid #cbdaeb;padding:10px;font-size:15px;}")
        v.addWidget(self.body,1)
        caption=QLabel("仅展示读取当时的原件结果。完整地址和单号默认隐藏，查看后 60 秒自动遮罩。")
        caption.setWordWrap(True)
        v.addWidget(caption)
        h=QHBoxLayout()
        v.addLayout(h)
        self.reveal=QPushButton("查看原文")
        self.reveal.clicked.connect(self.toggle)
        h.addWidget(self.reveal)
        self.save=QPushButton("另存加密副本")
        self.save.clicked.connect(self.export)
        h.addWidget(self.save)
        self.open_copy=QPushButton("打开加密副本")
        self.open_copy.clicked.connect(self.restore)
        h.addWidget(self.open_copy)
        close=QPushButton("关闭")
        close.clicked.connect(self.close)
        h.addWidget(close)
        self.timer=QTimer(self,singleShot=True)
        self.timer.timeout.connect(self.mask)
        self.set_rows(rows)

    def set_rows(self,rows):
        self.rows=rows
        self.unlocked=False
        self.pick.blockSignals(True)
        self.pick.clear()
        for i,r in enumerate(rows):
            self.pick.addItem(f"{i+1}/{len(rows)}　尾号 {r['tail'] or '未知'}　·　{r['state']}")
        self.pick.blockSignals(False)
        self.total.setText(core.summary(rows) if rows else "暂无三行结果，可读取勾选单或打开已保存副本")
        for b in (self.reveal,self.next,self.save):
            b.setEnabled(bool(rows))
        self.mask()

    def mask(self):
        self.timer.stop()
        self.unlocked=False
        self.refresh()

    def toggle(self):
        if self.unlocked:return self.mask()
        if QMessageBox.question(self,"显示本机三行原文","将显示完整单号与原图中可见的收件地址。确认周围环境适合查看？",
                QMessageBox.Yes|QMessageBox.No,QMessageBox.No)==QMessageBox.Yes:
            self.unlocked=True
            self.timer.start(60000)
            self.refresh()

    def refresh(self,*args):
        self.reveal.setText("重新遮罩" if self.unlocked else "查看原文")
        i=self.pick.currentIndex()
        if i<0:return
        r=self.rows[i]
        self.note.setText(" · ".join(filter(None,(r["source"],r["reason"],"已补商品空项" if r["written"] else "未改记录"))))
        self.body.setPlainText(core.text(r,self.unlocked))

    def export(self):
        self.mask()
        filename,_=QFileDialog.getSaveFileName(self,"加密副本仅限当前 Windows 用户打开","三行结果.sdr","顺单加密结果 (*.sdr)")
        if not filename:return
        try:
            path=runtime.local(Path(filename))
            if path.exists() or path.suffix.lower()!=".sdr":raise ValueError()
            blob=core.pack(self.rows)
            vault.atomic(path,blob)
            if core.unpack(path.read_bytes())!=core.unpack(blob):raise ValueError()
            self.note.setText("加密副本已回读核对，仅当前 Windows 账户可打开。")
        except Exception:self.note.setText("无法保存或文件已存在，请选择本机新文件名。")

    def restore(self):
        self.mask()
        name,_=QFileDialog.getOpenFileName(self,"打开本机加密副本","","顺单加密结果 (*.sdr)")
        if not name:return
        try:
            path=runtime.local(Path(name))
            if path.stat().st_size>64<<20:raise ValueError()
            self.set_rows(core.unpack(path.read_bytes()))
            self.total.setText("副本 · "+self.total.text())
        except Exception:self.note.setText("无法读取，请核对 Windows 账户和副本是否完整。")
