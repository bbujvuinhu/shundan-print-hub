"""Explicit local preview, consent and verification. No cloud action is scheduled at startup."""
from __future__ import annotations

import threading
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QSpinBox, QVBoxLayout)

from .. import runtime,reading_cloud
from ..goods_review import (Consent, commit, eligible, prepare, resolve, test_png, match_line)
from ..recognition_cloud import CloudError, MODES, Policy


class RecognitionDialog(QDialog):
    def __init__(self, host, parent=None):
        super().__init__(parent or host)
        self.host=host
        self.api=host.recognition
        self.db=host.history_db
        self.busy=self.writing=False
        self.cancel=threading.Event()
        self.item=self.product=None
        from .. import __version__
        self.setWindowTitle(f"识别设置  ·  顺单 v{__version__}")
        self.resize(814,605)
        self.setStyleSheet("""
            QDialog {background:#f6f8fc;color:#162f47}
            QLabel {background:transparent;color:#253b53}
            QLabel#title {font-size:20px;font-weight:700;color:#122f54}
            QLabel#hint {color:#536982}
            QLabel#result {color:#075c52;font-weight:600}
            QLabel#preview {background:white;border:1px solid #cdd9e6;border-radius:7px;color:#657b92}
            QComboBox,QLineEdit,QSpinBox {background:white;min-height:28px;border:1px solid #cdd9e6;
                                       border-radius:5px;padding:0 6px;color:#193657}
            QPushButton {background:white;color:#174674;padding:6px 12px;border:1px solid #c1d2e5;border-radius:6px}
            QPushButton:hover {border-color:#276dc5;background:#e7f1ff}
            QPushButton#go {background:#175db3;color:white;border-color:#175db3}
            QPushButton:disabled {background:#e9eef5;color:#7f8fa2;border-color:#d8e1ec}
        """)
        root=QVBoxLayout(self)
        root.setContentsMargins(22,16,22,16)
        root.setSpacing(9)

        def row():
            layout=QHBoxLayout()
            layout.setSpacing(8)
            root.addLayout(layout)
            return layout

        def label(layout,text,style=""):
            widget=QLabel(text)
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setObjectName(style)
            layout.addWidget(widget)
            return widget

        def button(layout,text,fn,primary=False):
            btn=QPushButton(text)
            btn.setAutoDefault(False)
            if primary:
                btn.setObjectName("go")
            btn.clicked.connect(fn)
            layout.addWidget(btn)
            return btn

        def limit(layout,text,maximum,value):
            label(layout,text)
            field=QSpinBox()
            field.setRange(0,maximum)
            field.setValue(value)
            layout.addWidget(field)
            return field

        policy,_=self.api.meter.status()
        top=row()
        label(top,"商品识别","title")
        top.addStretch()
        self.depth=label(top,"","hint")
        self.stop_btn=button(top,"停止识别",self.stop)
        self.retry=button(top,"重试本地待核",self.local)
        auth=row()
        self.mode=QComboBox()
        self.mode.addItems(["纯离线","智能混合（推荐）","云端优先"])
        self.mode.setCurrentIndex(policy.mode)
        auth.addWidget(self.mode)
        self.key=QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("DeepSeek 密钥 · 仅本次会话")
        self.key.setMaxLength(512)
        auth.addWidget(self.key,1)
        self.remove=button(auth,"移除",self.erase)
        self.probe=button(auth,"Flash 合成自测",self.test)
        self.probe_ocr=button(auth,"OCR 合成自测",lambda:self.test(ocr=True))
        config=row()
        self.pages=limit(config,"每日 OCR 页",5000,policy.pages)
        self.calls=limit(config,"模型次数",500,policy.calls)
        self.cents=limit(config,"合计上限（分）",10000,policy.cents)
        config.addStretch()
        self.save=button(config,"应用设置",self.apply,True)
        self.auto=QCheckBox("授权本次会话：新单疑难时自动发送已脱敏的单行商品裁片给 Flash，按预算计费，证据一致才回填")
        self.auto.setChecked(self.api.auto_generation==self.api.generation)
        root.addWidget(self.auto)
        self.reading=QCheckBox("AI 读写 · 本次允许发送脱敏商品单行给 DeepSeek，缺字用 OCR，歧义用 Flash。参考附件只在本机核对")
        self.reading.setChecked(self.api.reading_token is not None)
        self.reading.toggled.connect(lambda on:None if on else reading_cloud.authorize(self.api,False))
        self.auto.toggled.connect(lambda on:None if on else setattr(self.api,"auto_generation",None))
        root.addWidget(self.reading)
        self.info=label(root,"","hint")
        self.info.setWordWrap(True)
        self.usage=label(root,"","hint")
        self.usage.setWordWrap(True)
        note=label(root,"先读本地原文。不能安全分离就留在本机。下方为另行授权的专用 OCR，按成功页计费。","hint")
        note.setWordWrap(True)
        chooser=row()
        label(chooser,"待核商品")
        self.page=QComboBox()
        chooser.addWidget(self.page,1)
        self.refresh=button(chooser,"刷新",self.populate)
        self.inspect=button(chooser,"预览脱敏裁片",self.preview)
        self.pic=label(root,"选择待核页，预览将发送的单行商品图","preview")
        self.pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pic.setMinimumHeight(90)
        root.setStretchFactor(self.pic,1)
        self.consent=QCheckBox("我已核对上图无个人信息或单号，仅本次允许发送至 DeepSeek OCR（每页 0.15 分）")
        self.flash=QCheckBox("若商品行有歧义，允许 Flash 再核对同一裁片（单次预占 1.6384 分，按用量估算）")
        root.addWidget(self.consent)
        root.addWidget(self.flash)
        self.message=label(root,"","result")
        self.message.setMinimumHeight(40)
        self.message.setWordWrap(True)
        bottom=row()
        self.submit=button(bottom,"仅识别此图",self.send,True)
        self.accept_item=button(bottom,"核对无误，写入此页",self.accept_candidate)
        bottom.addStretch()
        self.close_btn=button(bottom,"关闭",self.reject)
        self.page.currentIndexChanged.connect(self.reset_candidate)
        self.consent.toggled.connect(self.controls)
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(300)
        self.populate()
        self.status()
        self.suggest_preview()

    def suggest_preview(self):
        if self.busy or not self.page.currentData() or not self.api.key():
            return
        current=self.host.table_model.get_record(self.page.currentData())
        mode=self.api.meter.status()[0].mode
        if mode==2 or (mode==1 and getattr(current,"_prefer_preview",False)):
            # Local preview only. The consent checkboxes always start empty.
            self.preview()

    def tick(self):
        self.depth.setText(f"本地队列  {self.host.async_jobs.recognition_depth()} 页")

    def controls(self,*_):
        self.stop_btn.setEnabled(not self.writing)
        self.close_btn.setEnabled(not self.writing)
        for widget in (self.inspect,self.refresh,self.retry,self.page,self.mode,self.remove,
                       self.save,self.key,self.pages,self.calls,self.cents,self.probe):
            widget.setEnabled(not self.busy)
        self.inspect.setEnabled(not self.busy and bool(self.page.currentData()))
        can=bool(self.item and not self.busy and not self.product)
        self.consent.setEnabled(can)
        self.flash.setEnabled(can)
        self.submit.setEnabled(can and self.consent.isChecked())
        self.accept_item.setEnabled(bool(self.product) and not self.busy)
        self.probe_ocr.setEnabled(not self.busy)
        if not runtime.formal():
            for ctrl in (self.probe,self.probe_ocr,self.key,self.submit,self.auto,self.reading,self.consent,self.flash,self.remove):
                ctrl.setEnabled(False)
            self.info.setText("安全试用仅在本机阅读。正式模式可在此授权、设预算和测试合成图。")

    def status(self):
        p,stats=self.api.meter.status()
        self.info.setText(f"已应用   {MODES[p.mode]}    ·    密钥 {self.api.key_source()}    ·    {self.api.state}    ·    "
                          "无授权只在本地处理。移除会在本次会话停用环境变量。")
        def count(kind):
            return sum(n for k,s,n,c in stats if k==kind and s!="refused")
        total=sum(c for k,s,n,c in stats)
        held=sum(n for k,s,n,c in stats if s=="pending")
        inp,out,ms=self.api.meter.tokens()
        self.usage.setText(f"今日含预占    OCR {count('ocr')} / {p.pages} 页     模型 {count('flash')+count('design')+count('sort')+count('sort_pro')} / {p.calls} 次"
                           f"     估算 {total/10000:.3f} / {p.cents} 分     待查账 {held} 次    ·    {inp}/{out} token，{ms} ms。以账单为准")
        self.tick()
        self.controls()

    def reset_candidate(self,*_):
        self.item=self.product=None
        self.consent.setChecked(False)
        self.flash.setChecked(False)
        self.pic.setText("请预览实际发送的单行裁片。遮盖不确定时保留本地。")
        self.message.setText("任何候选都需核对后写入。不会自动入批、打印或发货。")
        self.controls()

    def populate(self):
        current=self.host.table_view.current_page_id()
        self.page.clear()
        rows=sorted(enumerate(self.host.records,1),key=lambda pair:not getattr(pair[1],"_crop_available",False))
        for i,r in rows:
            if eligible(r):
                issue="有脱敏候选" if getattr(r,"_crop_available",False) else r.goods_review[:22]
                self.page.addItem(f"队列 {i}    第 {r.page_index} 页   ·   {issue}",r.page_id)
        if self.page.findData(current)>=0:
            self.page.setCurrentIndex(self.page.findData(current))
        if not self.page.count():
            self.page.addItem("暂无可核对的图片商品页")
        self.reset_candidate()

    def apply(self):
        self.reset_candidate()
        try:
            if self.key.text():
                self.api.set_key(self.key.text())
            self.api.meter.save(Policy(self.mode.currentIndex(),self.pages.value(),self.calls.value(),self.cents.value()))
            self.api.auto_generation=self.api.generation if self.auto.isChecked() and self.api.key() and self.mode.currentIndex() else None
            self.auto.setChecked(self.api.auto_generation is not None)
            reading_cloud.authorize(self.api,self.reading.isChecked() and runtime.formal())
            self.reading.setChecked(bool(self.api.reading_token))
            self.message.setText("预算已保存。AI 读写"+("允许脱敏补读" if self.reading.isChecked() else "仅本机")+
                                 "，新单自动补读"+("已授权" if self.auto.isChecked() else "未启用")+"。")
        except CloudError as e:
            self.message.setText(str(e))
        except Exception:
            self.message.setText("无法保存设置，请检查数据目录")
        finally:
            self.key.clear()
        self.status()
        self.suggest_preview()

    def erase(self):
        self.api.set_key("")
        self.api.auto_generation=None
        self.auto.setChecked(False)
        self.reading.setChecked(False)
        self.key.clear()
        self.reset_candidate()
        self.status()

    def stop(self):
        if self.writing:
            return
        self.cancel.set()
        self.api.auto_generation=None
        self.auto.setChecked(False)
        self.reading.setChecked(False)
        self.host.async_jobs.cancel_recognition()
        self.reset_candidate()
        self.message.setText("正在停止。已发送的请求可能计费，未完成的本地页可重试。")

    def local(self):
        self.reset_candidate()
        records=[r for r in self.host.records if (r.goods_review and not r.manual_verified
                 and not r.erp_product and r.batch_state=="pending" and r.print_status=="待打印"
                 and not getattr(r,"_dispatch_issue","") and not r.is_archived_reloaded)]
        if records:
            self.host.async_jobs.submit_ocr_backfill(records,history_db=self.db,existing_records=self.host.records)
        self.message.setText(f"已选择 {len(records)} 页，仅运行本地队列。完成后点刷新。")

    def run(self,fn,success,caption):
        if self.busy:
            return
        self.cancel=cancel=threading.Event()
        self.busy=True
        self.message.setText(caption)
        self.controls()
        box=[]
        def worker():
            try:
                box.append((True,fn(cancel)))
            except CloudError as e:
                box.append((False,str(e)))
            except Exception:
                box.append((False,"无法完成核对，请检查原件、数据目录或网络。已保留原值。"))
        timer=QTimer(self)
        def poll():
            if not box:
                return
            timer.stop()
            timer.deleteLater()
            self.busy=self.writing=False
            if not cancel.is_set():
                ok,result=box[0]
                if ok:
                    success(result)
                else:
                    self.reset_candidate()
                    self.message.setText(result)
            self.status()
        timer.timeout.connect(poll)
        timer.start(40)
        threading.Thread(target=worker,daemon=True).start()

    def test(self,checked=False,*,ocr=False):
        if not runtime.formal():return
        self.reset_candidate()
        if self.mode.currentIndex()!=self.api.meter.status()[0].mode or self.key.text():
            self.message.setText("请先应用设置")
            return
        if not self.api.key() or self.mode.currentIndex()==0:
            self.message.setText("已离线。请先应用密钥和在线模式。")
            return
        if QMessageBox.question(self,"允许单次连接测试？","仅发送合成茶杯图至 DeepSeek OCR，计 1 页，预占 0.15 分。" if ocr else "仅发送程序合成的茶杯商品图至 DeepSeek Flash 快速模式，"
                                "占用 1 次模型预算，预占 1.6384 分。不含面单。",
                                QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:
            return
        generation=self.api.generation
        def show(line):
            m=match_line(line)
            self.message.setText("已连接，合成图核对通过。" if m and (m["name"],m["qty"])==("茶杯","2")
                                 else "已连接，合成图读数需核对。")
        def test_image(cancel):
            if ocr:return self.api.ocr(test_png(),cancel=cancel,generation=generation)
            return self.api.verify(test_png(),cancel=cancel,generation=generation,fast=True).get("line","")
        self.run(test_image,show,"测试合成图片中…")

    def preview(self):
        self.reset_candidate()
        pid=self.page.currentData()
        if self.key.text() or self.mode.currentIndex()!=self.api.meter.status()[0].mode:
            self.message.setText("请先应用设置")
            return
        def show(item):
            pix=QPixmap()
            if not pix.loadFromData(item.png):
                self.message.setText("裁片预览失败，不允许发送")
                return
            self.item=item
            self.pic.setPixmap(pix.scaled(710,104,Qt.KeepAspectRatio,Qt.SmoothTransformation))
            self.message.setText("请核对商品行。图中若有姓名、联系方式、地址、条码或单号，请停止。")
        depth=self.host.async_jobs.recognition_depth()
        self.run(lambda c:prepare(self.db,pid,self.api,depth),show,"只在本机检查版式并遮盖无关区域…")

    def send(self):
        item=self.item
        if not item or not self.consent.isChecked() or self.page.currentData()!=item.page.page_id:
            return
        edited=Policy(self.mode.currentIndex(),self.pages.value(),self.calls.value(),self.cents.value())
        if self.mode.currentIndex()!=item.mode or self.key.text() or edited!=self.api.meter.status()[0]:
            self.reset_candidate()
            self.message.setText("请先应用设置并重新预览")
            return
        grant=Consent(item,confirmed=True,flash=self.flash.isChecked())
        self.consent.setChecked(False)
        self.flash.setChecked(False)
        def show(product):
            self.product=product
            self.message.setText(f"候选    {product.name}    规格 {product.specification or '未印'}    {product.quantity} 件"
                                 f"    ·    请与上图核对后再写入，写入后保持未勾选。")
        self.run(lambda c:resolve(self.db,self.api,item,grant,c),show,"已授权 1 张裁片，正在核对。不会自动重发。")

    def accept_candidate(self):
        item,product=self.item,self.product
        if not product or self.page.currentData()!=item.page.page_id:
            return
        def show(rec):
            if rec is not None and self.db.document_updated_record(rec.page_id,
                    getattr(rec,"_committed_field_version","")) is not None:
                self.host.table_model.update_record_in_place(rec)
                self.host._refresh_current_drawer()
                self.host._refresh_dispatch()
                self.populate()
                self.message.setText("已写入并保护本页商品。请在发货工作台核对订单与分单。")
            else:
                self.reset_candidate()
                self.message.setText("页状态已变化，请刷新")
        self.writing=True
        self.run(lambda c:commit(self.db,item,product,c),show,"校验原件和版本，保存已核商品…")

    def reject(self):
        if self.writing:
            return
        self.cancel.set()
        self.key.clear()
        super().reject()
