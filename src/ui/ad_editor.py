"""面单副本编辑。显示底部裁片，关闭或切换页面不会写入。"""
from __future__ import annotations
from PySide6.QtCore import Qt,QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QCheckBox,QComboBox,QLabel,
                               QPlainTextEdit,QSpinBox,QPushButton,QFormLayout,QDialogButtonBox)
from ..ad_footer import Reader,compose,render,encode,bind,patch
from ..label_output import apply_scope,output_spec,publish,versions
from ..xps_rewriter import PageSpec


class AdEditor(QDialog):
    def __init__(self,host,records,current=0,parent=None):
        super().__init__(parent or host)
        self.host=host
        self.desk=host.shipping
        self.records=records
        self.expected=versions(self.desk.db,records)
        self.reader=Reader()
        self.setWindowTitle("面单预览与去广告")
        self.resize(min(self.parent().width()-40,956),min(self.parent().height()-32,600))
        root=QVBoxLayout(self)
        head=QHBoxLayout()
        root.addLayout(head)
        self.pages=QComboBox()
        self.pages.addItems([f"第 {r.page_index} 页　{r.tracking_no or '无运单号'}" for r in records])
        self.pages.setCurrentIndex(current)
        head.addWidget(self.pages,1)
        self.enabled=QCheckBox("去广告")
        head.addWidget(self.enabled)
        self.original=QCheckBox("对照原图")
        head.addWidget(self.original)
        body=QHBoxLayout()
        root.addLayout(body,1)
        self.view=QLabel()
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setMinimumSize(300,165)
        self.view.setStyleSheet("background:#ebf1f6;border:1px solid #ccdae6;padding:5px")
        body.addWidget(self.view,1)
        form=QFormLayout()
        body.addLayout(form)
        self.text=QPlainTextEdit()
        self.text.setPlaceholderText("留空即纯白，可输入多行中文")
        self.text.setMaximumHeight(96)
        self.text.setFixedWidth(243)
        form.addRow("替换文字",self.text)
        self.font=QSpinBox()
        self.font.setRange(6,30)
        self.font.setSuffix(" 磅")
        form.addRow("字号",self.font)
        self.align=QComboBox()
        self.align.addItems(["左对齐","居中","右对齐"])
        form.addRow("对齐",self.align)
        self.edges=[]
        both=QHBoxLayout()
        for name in ("左","上","右","下"):
            spin=QSpinBox()
            spin.setPrefix(name+" ")
            spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
            spin.setMinimumWidth(55)
            self.edges.append(spin)
            both.addWidget(spin)
        form.addRow("收边像素",both)
        self.all=QCheckBox("本次范围内相同版式")
        self.keep=QCheckBox("记住模板，下次精确匹配自动应用")
        form.addRow(self.all)
        form.addRow(self.keep)
        self.hint=QLabel("只可调整广告周围的安全白边。")
        self.hint.setWordWrap(True)
        self.hint.setMaximumWidth(314)
        form.addRow(self.hint)
        self.status=QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setStyleSheet("color:#804000;font-size:14px;")
        root.addWidget(self.status)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.ok=buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok.setProperty("dispatchPrimary",True)
        self.stop=buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self.ok.setText("应用到面单副本")
        self.stop.setText("取消")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.timer=QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.preview)
        for sig in (self.enabled.toggled,self.original.toggled,self.text.textChanged,self.align.currentIndexChanged,
                    self.font.valueChanged,*[w.valueChanged for w in self.edges]):
            sig.connect(self.schedule)
        self.pages.currentIndexChanged.connect(self.load)
        self.job=""
        self.finding=None
        self.message=""
        self.host.async_jobs.job_finished.connect(self.on_complete)
        self.host.async_jobs.job_failed.connect(self.failed)
        self.load()

    def schedule(self,*_):
        self.ok.setEnabled(False)
        self.timer.start(100)

    def load(self,*_):
        self.timer.stop()
        self.pages.setEnabled(False)
        self.ok.setEnabled(False)
        self.view.clear()
        self.enabled.setEnabled(False)
        self.original.setEnabled(False)
        self.finding=None
        rec=self.rec=self.records[self.pages.currentIndex()]
        self.status.setText("正在本地检查版式、底部文案与业务码…")
        def inspect():
            try:
                f=self.reader.find(rec)
            except ValueError as exc:
                if (rec.source_format or "XPS").upper()!="XPS" or "原件" in str(exc) or "纸型" in str(exc):
                    raise
                return None,render(PageSpec(rec.source_path,rec.page_index)),str(exc)
            return f, (f.image or render(PageSpec(rec.source_path,rec.page_index))),""
        self.job=self.host.async_jobs.submit_dispatch(inspect)

    def failed(self,job,kind,error):
        if job==self.job:
            self.job=""
            self.pages.setEnabled(True)
            self.status.setText(str(error).split(": ",1)[-1])
            self.enabled.setEnabled(False)
            self.original.setEnabled(False)
            self.finding=None
            self.view.setText("保留原页")
            self.ok.setEnabled(False)

    def on_complete(self,job,kind,result):
        if not self.job or self.job!=job:
            return
        self.job=""
        self.pages.setEnabled(True)
        if getattr(self,"saving","")==job:
            self.message=result
            self.accept()
            return
        self.finding,self.source,note=result
        self.enabled.setChecked(False)
        self.original.setChecked(False)
        self.text.clear()
        self.keep.setChecked(False)
        self.all.setChecked(False)
        self.original.setEnabled(bool(self.finding))
        self.enabled.setEnabled(bool(self.finding))
        if not self.finding:
            self.status.setText(note)
            for w in [self.text,self.align,self.font,self.keep,self.all,*self.edges]:
                w.setEnabled(False)
            self.ok.setEnabled(False)
            self.ok.setText("保留原页")
            self.show_crop(self.source)
            return
        key=self.finding.template
        self.saved=output_spec(self.desk.db,self.rec).layout
        self.enabled.setChecked(self.rec.page_id in self.expected or bool(self.saved))
        self.original.setChecked(False)
        self.all.setChecked(False)
        self.keep.setChecked(key in self.desk.settings("ad_template"))
        opts=self.saved or {}
        self.text.setPlainText(opts.get("text",""))
        self.font.setValue(opts.get("points",8))
        self.align.setCurrentText(opts.get("align","居中"))
        for i,s in enumerate(self.edges):
            edge=self.finding.box[i]
            s.setRange(0,abs(edge-self.finding.core[i]))
            s.setValue(abs(opts.get("box",self.finding.box)[i]-edge))
        self.timer.stop()
        self.preview()

    def preview(self):
        f=self.finding
        if not f:
            return
        locked=self.rec.page_id not in self.expected
        on=self.enabled.isChecked()
        for w in [self.text,self.align,self.font,self.keep,*self.edges]:
            w.setEnabled(on and not locked)
        self.enabled.setEnabled(not locked)
        self.all.setEnabled(not locked and len(self.records)>1)
        if locked:
            on=bool(self.saved)
        self.ok.setText("应用到面单副本" if on else "恢复原样并停用此模板")
        self.ok.setEnabled(not locked)
        box=[e+spin.value()*(1 if i<2 else -1) for i,(e,spin) in enumerate(zip(f.box,self.edges))]
        self.opts=dict(text=self.text.toPlainText(),points=self.font.value(),align=self.align.currentText(),box=box)
        im=self.source.copy()
        msg="已锁定，仅查看当前输出。" if locked else f.reason+"　仅预览底部，原件和识别数据不变。"
        if on and not self.original.isChecked():
            try:
                a,b,c,d=box
                tile=patch((c-a,d-b),self.opts["text"].strip(),self.opts["points"],self.opts["align"])
                im.paste(tile,(a,b))
            except ValueError as e:
                msg=str(e)
                self.ok.setEnabled(False)
        if self.original.isChecked():
            self.ok.setEnabled(False)
            msg="正在对照原图，取消勾选后可应用。"
        self.status.setText(msg)
        self.show_crop(im)

    def show_crop(self,im):
        pix=QPixmap()
        pix.loadFromData(encode(im.crop((0,int(.62*im.height),im.width,im.height))))
        self.view.setPixmap(pix.scaled(max(290,self.view.width()-18),max(158,self.view.height()-18),
                            Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation))

    def save(self):
        from threading import Event
        self.cancel=Event()
        rec,f,opts=self.rec,self.finding,self.opts
        targets=self.records if self.all.isChecked() else [rec]
        on=self.enabled.isChecked()
        remember=self.keep.isChecked()
        key=f.template
        def check(i,total,txt):
            if self.cancel.is_set():
                raise InterruptedError("操作已停止，未保存")
        def work():
            if not on:
                changes=[(r,{}) for r in targets if r.page_id in self.expected and
                         (output_spec(self.desk.db,r).layout or {}).get("template")==key]
                publish(self.desk,self.expected,changes,{key:None})
                return f"已恢复 {len(changes)} 张，停用该版式模板。"
            if len(targets)==1:
                changes=[(rec,bind(rec,compose(f,**opts)))]
                publish(self.desk,self.expected,changes,{key:opts if remember else None})
                return "已更新本张面单副本。"
            count,skipped,note=apply_scope(self.desk,targets,check,manual={key:opts},
                                        expected=self.expected,remember=remember)
            return f"已更新 {count} 张，保留 {skipped} 张。{note}"
        self.ok.setEnabled(False)
        self.pages.setEnabled(False)
        self.status.setText("正在逐页复核，取消将保留原输出…")
        self.saving=self.job=self.host.async_jobs.submit_dispatch(work)
        self.timer.stop()
        for widget in [self.text,self.enabled,self.original,self.all,self.keep,self.align,self.font,*self.edges]:
            widget.setEnabled(False)

    def reject(self):
        if getattr(self,"saving","") and self.job:
            self.cancel.set()
            return
        super().reject()


def open_editor(host,records,current=0,parent=None):
    if not records:
        raise ValueError("请先导入面单并选择范围")
    dialog=AdEditor(host,records,current,parent)
    dialog.exec()
    message=dialog.message
    dialog.deleteLater()
    if message:
        host.detail_drawer._remask_preview()
        host._refresh_dispatch()
        if parent:
            parent.status.setText(message)
        else:
            host.toast.info(message)
