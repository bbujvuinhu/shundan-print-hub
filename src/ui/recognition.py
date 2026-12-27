"""Explicit local preview, consent and verification. No cloud action is scheduled at startup."""
from __future__ import annotations

import threading
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QScrollArea, QWidget)

from .. import runtime,reading_cloud
from ..goods_review import (Consent, commit, eligible, prepare, resolve, test_png, match_line, validate)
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
        self.resize(min(890, host.width()-36), min(532, max(305, host.height()-42)))
        self.setStyleSheet("""
            QDialog {background:#f6f8fc;color:#162f47}
            QLabel {background:transparent;color:#253b53}
            QLabel#title {font-size:20px;font-weight:700;color:#122f54}
            QLabel#hint {color:#536982}
            QLabel#result {background:#e6f3ef;border-radius:6px;color:#075c52;padding:6px 10px;font-weight:600}
            QLabel#section {color:#233f5c;font-size:14px;font-weight:600;padding-top:5px}
            QPushButton:checked {background:#ecf5ff;color:#12579e;border-color:#175db3}
            QLabel#preview {background:white;border:1px solid #cdd9e6;border-radius:7px;color:#657b92}
            QComboBox,QLineEdit,QSpinBox {background:white;min-height:28px;border:1px solid #cdd9e6;
                                       border-radius:5px;padding:0 6px;color:#193657}
            QPushButton {background:white;color:#174674;padding:6px 12px;border:1px solid #c1d2e5;border-radius:6px}
            QPushButton:hover {border-color:#276dc5;background:#e7f1ff}
            QPushButton#go {background:#175db3;color:white;border-color:#175db3}
            QPushButton:disabled {background:#e9eef5;color:#7f8fa2;border-color:#d8e1ec}
        """)
        outer=QVBoxLayout(self)
        outer.setContentsMargins(5,5,5,8)
        scroll=QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        pane=QWidget()
        scroll.setWidget(pane)
        outer.addWidget(scroll,1)
        root=QVBoxLayout(pane)
        root.setContentsMargins(16,12,16,12)
        root.setSpacing(7)
        root.setAlignment(Qt.AlignmentFlag.AlignTop)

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
        self.retry=button(top,"重试本机识别",self.local)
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
        tests=row()
        self.local_test=button(tests,"本机自测",self.test_local)
        self.right_probe=button(tests,"右键合成自检",self.test_right)
        self.right_probe.setToolTip("按真实右键流程读取合成 XPS，核对脱敏裁片、Flash 返回及临时表，绝不改动订单。")
        self.probe=button(tests,"Flash 合成自测",self.test)
        self.probe_ocr=button(tests,"OCR 合成自测",lambda:self.test(ocr=True))
        tests.addStretch()
        local=row()
        self.pick=button(local,"检测并优选 OCR",self.pick_ocr)
        self.details=button(local,"检测详情",self.ocr_detail)
        self.restore=button(local,"恢复随包",lambda:self.pick_ocr(restore=True))
        self.speed=button(local,"离线测速",self.benchmark)
        self.results=button(local,"测速结果",self.show_speed)
        self.export_diag=button(local,"导出诊断",self.export_report)
        self.speed.setToolTip("均衡与高效各跑三轮，只用内置合成图，新单优先。不会自动修改设置。")
        self.pick.setToolTip("比较随包两种检测模型，仅本次会话生效。")
        local.addStretch()
        config=row()
        self.pages=limit(config,"每日 OCR 页",5000,policy.pages)
        self.calls=limit(config,"模型次数",500,policy.calls)
        self.cents=limit(config,"合计上限（分）",10000,policy.cents)
        config.addStretch()
        self.save=button(config,"应用设置",self.apply,True)
        self.auto=QCheckBox("新单自动补齐    本次允许 Flash 合并读取脱敏商品行和位置，按预算计费")
        self.auto.setChecked(self.api.auto_generation==self.api.generation)
        root.addWidget(self.auto)
        self.reading=QCheckBox("右键和勾选读写    本次允许 Flash 读取脱敏商品行，按预算计费")
        self.reading.setChecked(self.api.reading_token is not None)
        self.reading.toggled.connect(self.revoke_reading)
        self.auto.toggled.connect(self.toggle_arrivals)
        hints = row()
        self.learned = label(hints, "", "hint")
        self.learned.setWordWrap(True)
        hints.setStretchFactor(self.learned, 1)
        self.forget_bands = button(hints,"清除商品区规则",self.clear_profiles)
        self.forget_bands.setToolTip("只清除自动学习的商品区域和读图参数，保留订单与手动更正。")
        self.key.textEdited.connect(self.edit_key)
        root.addWidget(self.reading)
        label(root, "当前状态与用量", "section")
        self.info=label(root,"","hint")
        self.info.setWordWrap(True)
        self.usage=label(root,"","hint")
        self.usage.setWordWrap(True)
        # Keep day-to-day settings above the service tests and the optional single-image tools.
        label(root, "自测与诊断", "section")
        for line in (tests, local):
            root.removeItem(line)
            root.addLayout(line)
        chooser=row()
        caption=label(chooser,"商品页")
        self.page=QComboBox()
        chooser.addWidget(self.page,1)
        self.refresh=button(chooser,"刷新",self.populate)
        self.inspect=button(chooser,"预览脱敏裁片",self.preview)
        self.pic=label(root,"选择商品页，预览将发送的单行商品图","preview")
        self.pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pic.setMinimumHeight(90)
        root.setStretchFactor(self.pic,1)
        self.consent=QCheckBox("我已核对上图无个人信息或单号，仅本次允许发送至 DeepSeek OCR（每页 0.15 分）")
        self.flash=QCheckBox("若商品行有歧义，允许 Flash 再核对同一裁片（单次预占 1.6384 分，按用量估算）")
        root.addWidget(self.consent)
        root.addWidget(self.flash)
        self.message=label(root,"","result")
        self.message.setMinimumHeight(34)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message.setWordWrap(True)
        bottom=QHBoxLayout()
        outer.addLayout(bottom)
        self.single=QPushButton("单页补读")
        self.single.setAutoDefault(False)
        self.single.setCheckable(True)
        self.single.toggled.connect(self.show_single)
        bottom.addWidget(self.single)
        self.submit=button(bottom,"仅识别此图",self.send,True)
        self.accept_item=button(bottom,"核对无误，写入此页",self.accept_candidate)
        bottom.addStretch()
        self.close_btn=button(bottom,"关闭",self.reject)
        self.single_tools = (caption, self.page, self.refresh, self.inspect, self.pic,
                             self.consent, self.flash, self.submit, self.accept_item)
        for widget in self.single_tools:
            widget.hide()
        self.page.currentIndexChanged.connect(self.reset_candidate)
        self.consent.toggled.connect(self.controls)
        self.timer=QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(300)
        self.populate()
        self.status()

    def show_single(self, enabled):
        for widget in self.single_tools:
            widget.setVisible(enabled)
        self.single.setText("收起单页补读" if enabled else "单页补读")
        self.reset_candidate()
        if enabled:
            self.suggest_preview()
            QTimer.singleShot(0, self, lambda: self.findChild(QScrollArea).ensureWidgetVisible(self.flash))
        else:
            self.findChild(QScrollArea).verticalScrollBar().setValue(0)

    def suggest_preview(self):
        if self.busy or not self.page.currentData() or not self.api.key():
            return
        current=self.host.table_model.get_record(self.page.currentData())
        mode=self.api.meter.status()[0].mode
        if mode==2 or (mode==1 and getattr(current,"_prefer_preview",False)):
            # Local preview only. The consent checkboxes always start empty.
            self.preview()

    def tick(self):
        from ..ocr_engine import get_default_ocr_manager
        errors=get_default_ocr_manager().pack_failures
        self.depth.setText(f"本地队列  {self.host.async_jobs.recognition_depth()} 页" +
                           (" · 引擎失败，请本机自测" if errors else ""))

    def controls(self,*_):
        self.single.setEnabled(not self.busy)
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
        self.local_test.setEnabled(not self.busy)
        self.right_probe.setEnabled(not self.busy)
        self.speed.setEnabled(not self.busy)
        self.pick.setEnabled(not self.busy)
        self.restore.setEnabled(not self.busy)
        if not runtime.formal():
            for ctrl in (self.probe,self.probe_ocr,self.right_probe,self.key,self.submit,self.auto,self.reading,self.consent,self.flash,self.remove):
                ctrl.setEnabled(False)
            self.info.setText("安全试用仅在本机阅读。正式模式可在此授权、设预算和测试合成图。")

    def refresh_profiles(self):
        from .. import xps_profile
        try:
            count = xps_profile.available_count(self.db)
            if count is None:
                self.learned.setText("本机学习已关闭，暂停学习和复用版式。")
            else:
                self.learned.setText(f"可用版式 {count}    同店同版式两张不同样本通过后，本机优先重读新单。")
        except Exception:
            self.learned.setText("暂时无法读取版式，本次按普通流程识别。")

    def status(self):
        self.refresh_profiles()
        p,stats=self.api.meter.status()
        grant="已授权" if self.api.reading_token else "未授权"
        auto = "已授权" if self.api.auto_generation == self.api.generation else "未授权"
        if not self.host.print_settings_store.ocr_enabled:
            auto = "已暂停（OCR 已关）"
        self.info.setText(f"{MODES[p.mode]} · 密钥{self.api.key_source()} · 自动补齐{auto} · 右键{grant} · {self.api.state}。"
                          "重开后需重新授权。")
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
        self.message.setText("专用 OCR 仅识别预览的商品行，另行授权计费。" if self.single.isChecked()
                             else "自动补齐只更新商品。详单另出时自动等待，同页异号自动隔离，其余单照常打印。")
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
            self.page.addItem("暂无可补读的商品图片")
        self.reset_candidate()

    def toggle_arrivals(self, enabled):
        if not enabled:
            self.api.authorize_arrivals(False)

    def clear_profiles(self):
        from .. import xps_profile
        try:
            xps_profile.forget_all(self.db)
            self.host.arrival_ai.reset_profiles()
            self.refresh_profiles()
            self.message.setText("已清除自动学到的商品区规则，订单和手动更正均保留。")
        except Exception:
            self.message.setText("清除未完成，请检查数据目录。")

    def revoke_reading(self,on):
        if not on:
            reading_cloud.authorize(self.api,False)
            self.status()

    def edit_key(self,value):
        if (value and self.api.key() and value.strip()!=self.api.key() and
                (self.api.reading_token or self.api.auto_generation is not None)):
            self.reading.setChecked(False)
            self.auto.setChecked(False)
            self.message.setText("正在更换密钥，已撤销旧授权。请按需重新勾选并应用。")

    def apply(self):
        self.reset_candidate()
        try:
            if self.key.text():
                self.api.set_key(self.key.text())
            self.api.meter.save(Policy(self.mode.currentIndex(),self.pages.value(),self.calls.value(),self.cents.value()))
            self.api.authorize_arrivals(self.auto.isChecked() and runtime.formal())
            self.auto.setChecked(self.api.auto_generation is not None)
            reading_cloud.authorize(self.api,self.reading.isChecked() and runtime.formal())
            self.reading.setChecked(bool(self.api.reading_token))
            if self.reading.isChecked():
                detail="右键与勾选已授权，仅调用 Flash。"+("可点右键合成自检。" if self.mode.currentIndex()==2 else "智能混合下清晰行仅本机处理。")
            else:
                detail="右键仅本机。"+reading_cloud.unavailable(self.api)+"。"
            if self.auto.isChecked():
                info = ("已启用新单自动补齐，费用受今日预算限制。" if self.host.print_settings_store.ocr_enabled
                        else "已保存授权。当前已关闭 OCR，自动补齐暂停。")
                self.message.setText(info)
            else:
                self.message.setText("预算已保存。"+detail+"新单只在本机处理。")
        except CloudError as e:
            self.message.setText(str(e))
        except Exception:
            self.message.setText("无法保存设置，请检查数据目录")
        finally:
            self.key.clear()
        self.status()

    def erase(self):
        self.api.set_key("")
        self.api.authorize_arrivals(False)
        self.auto.setChecked(False)
        self.reading.setChecked(False)
        self.key.clear()
        self.reset_candidate()
        self.status()

    def stop(self):
        if self.writing:
            return
        self.cancel.set()
        self.api.authorize_arrivals(False)
        self.auto.setChecked(False)
        self.reading.setChecked(False)
        self.host.arrival_ai.cancel()
        self.host.side.grant.setChecked(False)
        self.host.side.ai.stop_pending()
        self.host.book.set_pause(True)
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

    def benchmark(self):
        from ..ocr_benchmark import compare
        jobs=self.host.async_jobs
        self.run(lambda cancel:compare(cancel,lambda:jobs.recognition_depth() or jobs.scanner.buffered),
                 self.message.setText,"正在离线测量两种模式。只读合成图，接到新单会停止测速。")

    def show_speed(self):
        from ..ocr_benchmark import detail
        box=QMessageBox(self)
        box.setWindowTitle("离线测速 · 本机结果")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(detail())
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.exec()

    def export_report(self):
        import json
        from pathlib import Path
        from PySide6.QtWidgets import QFileDialog
        from ..ocr_benchmark import diagnostic
        filename,_=QFileDialog.getSaveFileName(self,"仅导出统计和合成测速结果",
                str(self.host.dirs["exports"]/"顺单识别诊断.json"),"JSON (*.json)")
        if filename:
            try:
                Path(filename).write_text(json.dumps(diagnostic(self.host),ensure_ascii=False,indent=2),"utf8")
                self.message.setText("已导出本机测速和收件统计，不包含单号、原件、路径或密钥。")
            except OSError:
                self.message.setText("无法写入诊断文件，请选择其他目录。")

    def pick_ocr(self,checked=False,*,restore=False):
        from ..ocr_choice import choose
        self.reset_candidate()
        depth=self.host.async_jobs.recognition_depth
        self.run(lambda cancel: choose(cancel,depth,restore=restore),self.message.setText,
                 "正在恢复随包 OCR…" if restore else "仅用 10 张合成图比较本机模型。可继续收单，关闭即取消，返回后可打印。")

    def ocr_detail(self):
        from ..ocr_choice import detail
        box=QMessageBox(self)
        box.setWindowTitle("本机 OCR 检测详情")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(detail())
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.exec()

    def test_local(self):
        # Independent of the queue. Only a newly drawn synthetic test image is read.
        import time
        from ..ocr_engine import get_default_ocr_manager
        self.reset_candidate()
        def run(cancel):
            engine=get_default_ocr_manager()
            png=test_png()
            before=time.monotonic()
            result=engine.recognize_image_bytes(png,use_cls=True,max_side_len=820)
            elapsed=round((time.monotonic()-before)*1000)
            from ..ocr_choice import current
            name={"rapidocr_pack":current()+" · ONNX CPU",
                  "rapidocr_local":"本地 RapidOCR · CPU"}.get(result.engine_id,result.engine_id)
            good=any((m:=match_line(b.text)) and (m["name"],m["qty"])==("茶杯","2") for b in result.items)
            if not result.ok:return "本机 OCR 不可用，请核对完整程序包和 Windows 媒体组件。未联网。"
            return f"{name} · 合成图{'通过' if good else '读数需核对'} · {elapsed} ms · 未联网，未读订单。"
        self.run(run,self.message.setText,"正在本机识别合成图…")

    def unapplied(self):
        edited=Policy(self.mode.currentIndex(),self.pages.value(),self.calls.value(),self.cents.value())
        return bool(self.key.text() or edited!=self.api.meter.status()[0] or
                    self.reading.isChecked()!=bool(self.api.reading_token) or
                    self.auto.isChecked()!=(self.api.auto_generation==self.api.generation))

    def test_right(self):
        if self.busy or not runtime.formal():return
        self.reset_candidate()
        token=self.api.reading_token
        if self.unapplied():
            self.message.setText("未调用 · 设置有改动，请先点应用设置。")
            return
        if not token:
            self.message.setText("未调用 · "+reading_cloud.unavailable(self.api))
            return
        if self.mode.currentIndex()!=2:
            self.message.setText("未调用 · 智能混合会跳过清晰行。要核对合成图，请先应用云端优先。")
            return
        if QMessageBox.question(self,"允许右键合成自检？",
                "仅发送程序新绘的蓝色毛巾商品行至 DeepSeek Flash，最多 1 次，预占 1.6384 分。"
                "将按右键流程写入并回读临时表，不使用订单，不启动打印。",
                QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        from .. import product_probe
        self.run(lambda cancel:product_probe.run(self.api,token,cancel),self.message.setText,
                 "正在读取合成面单、核对商品图和临时表…")

    def test(self,checked=False,*,ocr=False):
        if not runtime.formal():return
        self.reset_candidate()
        if self.unapplied():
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
        def test_image(cancel):
            before=self.api.activity()
            line="商品名称：茶杯【2件】"
            label="OCR" if ocr else "Flash"
            try:
                if ocr:
                    actual=self.api.ocr(test_png(),cancel=cancel,generation=generation)
                    validate(actual,line)
                    if actual!=line:raise CloudError("OCR 未逐字读出标准答案")
                else:
                    answer=self.api.verify(test_png(),cancel=cancel,generation=generation,fast=True)
                    validate(line,line,answer)
            except CloudError as exc:
                origin="已请求" if self.api.activity()[0]>before[0] else "缓存" if self.api.activity()[1]>before[1] else "未调用"
                return f"{label} 自测失败 · {origin} · {exc}"
            origin="已连接" if self.api.activity()[0]>before[0] else "会话缓存，本次未联网"
            return f"{label} · {origin} · 茶杯 2 件核对通过。右键授权和写入请用「右键合成自检」。"
        self.run(test_image,self.message.setText,"测试合成图片中…")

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
        allow_flash=self.flash.isChecked()
        grant=Consent(item,confirmed=True,flash=allow_flash)
        self.consent.setChecked(False)
        self.flash.setChecked(False)
        def show(product):
            self.product=product
            self.message.setText(f"候选    {product.name}    规格 {product.specification or '未印'}    {product.quantity} 件"
                                 f"    ·    请与上图核对后再写入，写入后保持未勾选。")
        mode="专用 OCR，有歧义时另用已勾选的 Flash" if allow_flash else "仅专用 OCR"
        self.run(lambda c:resolve(self.db,self.api,item,grant,c),show,mode+"。正在核对 1 张裁片，不自动重发。")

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
