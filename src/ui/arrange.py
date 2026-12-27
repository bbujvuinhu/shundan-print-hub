"""On-demand queue assistant. Inference cannot write, ship or print."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Event
import re

from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import (QCheckBox,QComboBox,QFileDialog,QLabel,QLineEdit,QPlainTextEdit,
    QSpinBox,QStackedWidget,QVBoxLayout,QWidget,QSizePolicy)
from .. import arrange as core, arrange_demo, intent, runtime, reading_memory as memory
from .queue_side import row,action,grid,add


def label(text):
    b=QLabel(text)
    b.setTextFormat(Qt.PlainText)
    b.setWordWrap(True)
    b.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
    return b


def plain():
    b=QPlainTextEdit()
    b.setReadOnly(True)
    b.setMinimumHeight(56)
    b.setStyleSheet("background:#f4f7fa;color:#192b43;border:1px solid #d5e0ee;border-radius:5px;padding:5px")
    b.setAcceptDrops(False)
    return b


def options(line,values):
    b=QComboBox()
    b.addItems(values)
    b.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    b.setMinimumContentsLength(4)
    line.addWidget(b,1)
    return b


class Assistant(QStackedWidget):
    def __init__(self,side):
        super().__init__()
        self.side=side
        self.w=w=side.w
        side.stack.addWidget(self)
        self.setAcceptDrops(True)
        self.job=""
        self.cancel=Event()
        self.pending=None
        self.ask_again=""
        self.last_query=""
        self.undos=[]
        self.saved=[]
        self.ref=None
        self.ids=None
        self.secondary=self.previous=self.reason=""
        self.granted=None
        self.status=label("")
        self.config()
        self.learning()
        self.chat,v=self.pane()
        h=row(v)
        self.scope=options(h,["当前可见"])
        self.scope.activated.connect(self.reset)
        self.settings=action(h,"DeepSeek",self.setup)
        self.learn=action(h,"本机学习",self.show_rule)
        self.range=label("")
        self.range.setStyleSheet("color:#057a72;font-weight:600")
        v.addWidget(self.range)
        self.messages=plain()
        self.messages.setMinimumHeight(46)
        v.addWidget(self.messages,1)
        self.diff=grid(v,["原顺序","调整后"])
        self.diff.horizontalHeader().setSectionResizeMode(self.diff.horizontalHeader().ResizeMode.Stretch)
        self.diff.verticalHeader().setDefaultSectionSize(26)
        self.diff.horizontalHeader().setFixedHeight(27)
        self.diff.setMinimumHeight(143)
        v.setStretchFactor(self.diff,2)
        self.diff.hide()
        self.tip=label("")
        v.addWidget(self.tip)
        h=row(v)
        self.pick=action(h,"图 / 表",self.choose)
        if not runtime.formal():
            self.practice=action(h,"练习新批",self.demo)
            self.xlsx=action(h,"试表",lambda:self.demo_file("顺序.xlsx"))
            self.png=action(h,"试图",lambda:self.demo_file("排单参考.png"))
        self.clear=action(h,"移除附件",self.clear_ref)
        self.clear.hide()
        h.addStretch()
        self.line=QLineEdit()
        self.line.setPlaceholderText("只读这几张的商品规格，别改数量")
        self.line.setMaxLength(200)
        self.line.setAcceptDrops(False)
        h=row(v)
        h.addWidget(self.line,1)
        self.go=action(h,"发送",self.send,True)
        self.line.returnPressed.connect(self.send)
        h=row(v)
        self.undo=action(h,"撤销调序",self.back)
        self.undo.setEnabled(False)
        self.apply=action(h,"应用排序",lambda:self.commit(),True)
        self.apply.hide()
        self.keep=action(h,"记住此顺序",self.remember)
        self.keep.hide()
        h.addStretch()
        self.scope_timer=QTimer(self,singleShot=True,interval=100)
        self.scope_timer.timeout.connect(self.indicate)
        w.table_model.selection_state_changed.connect(self.new_selection)
        for signal in (w.table_model.selection_state_changed,w.proxy_model.filter_changed,w.table_model.order_changed):
            signal.connect(self.changed)
        w.async_jobs.job_finished.connect(self.done)
        w.async_jobs.job_failed.connect(self.failure)
        self.setCurrentWidget(self.chat)

    def pane(self):
        page=QWidget()
        self.addWidget(page)
        v=QVBoxLayout(page)
        v.setSpacing(6)
        v.setContentsMargins(0,0,0,0)
        return page,v

    def say(self,text):
        self.messages.appendPlainText(text)
        self.messages.verticalScrollBar().setValue(self.messages.verticalScrollBar().maximum())

    def show_panel(self):
        if self.side.isHidden():self.reset()
        self.side.open(self,"顺单助手")
        self.setCurrentWidget(self.chat)
        self.options(self.scope.currentData())
        if not self.messages.toPlainText():
            self.say("勾选面单，拖入明细表，说「按表核对，把缺的商品补齐」。")
            self.say("拖入排序截图或表格，输入「按这个表先排，同款小件在前」。\n再说「茶杯挪到最前面，别动其他的」。")
            if not runtime.formal():self.say("无密钥练习　先点「练习新批」，再点「试表」或「试图」。")
        self.indicate()
        self.line.setFocus()

    def options(self,preferred=None):
        self.scope.clear()
        self.scope.addItem("勾选优先 · 当前筛选","")
        for s in dict.fromkeys(r.label_wave for r in self.w.records if r.label_wave):self.scope.addItem(s,s)
        self.scope.setCurrentIndex(max(0,self.scope.findData(preferred)))

    def rows(self):
        return core.eligible(self.w,self.scope.currentData() or "",self.ids)

    def indicate(self):
        if self.isHidden():return
        rows=self.rows()
        mode="勾选" if any(r.selected for r in self.w.records) else "可见"
        via="DeepSeek" if self.granted is not None and self.granted==self.w.recognition.generation else "离线"
        self.range.setText(f"{via}  ·  {self.scope.currentData() or mode}  ·  可调 {len(rows)} 张  ·  锁定与复收留位")
        self.keep.setVisible(self.train.isChecked())
        if not self.ref and not self.job:self.tip.setText("拖入图表或文字 PDF，本机核对、补缺或排单。")

    def new_selection(self,*args):
        if self.isVisible() and not self.job:
            self.ids=None
            self.previous=""
            self.drop_preview()

    def changed(self,*args):
        if self.isVisible():
            self.scope_timer.start()
            if self.ids is not None and self.pending and self.pending[0]!=core.stamp(self.rows()):
                self.previous=""
            if self.pending and self.pending[0]!=core.stamp(self.rows()):self.drop_preview()

    def reset(self,*args):
        self.ids=None
        self.ask_again=self.last_query=""
        self.previous=self.secondary=""
        self.drop_preview()
        self.indicate()

    def drop_preview(self):
        self.pending=None
        self.apply.hide()
        self.diff.hide()

    def demo(self):
        try:
            if any(r.selected for r in self.w.records):
                raise ValueError("为保留现有选择，请取消勾选后再练习")
            wave=arrange_demo.batch(self.w)
            self.clear_ref()
            self.options(wave)
            self.reset()
            self.w.table_view.scrollToBottom()
            self.say(f"{wave} · 晴川店，已限定本次新单。可试「按我的习惯排」。")
        except (OSError,ValueError) as e:self.say(str(e))

    def demo_file(self,name):
        try:
            if not self.w.records:self.demo()
            path=self.w.dirs["exports"]/"排单练习"
            if not (path/name).exists():arrange_demo.examples(path)
            self.attach(path/name)
        except (OSError,ValueError) as e:self.say(str(e))

    def choose(self):
        path,_=QFileDialog.getOpenFileName(self,"选择本次参考",str(self.w.dirs["exports"]),"图表和文档 (*.png *.jpg *.jpeg *.csv *.xlsx *.pdf)")
        if path:self.attach(path)

    def dragEnterEvent(self,e):
        if len(e.mimeData().urls())==1 and e.mimeData().urls()[0].isLocalFile():
            e.acceptProposedAction()
        else:e.ignore()

    def dropEvent(self,e):
        urls=e.mimeData().urls()
        if len(urls)==1 and urls[0].isLocalFile():
            self.attach(urls[0].toLocalFile())
            e.acceptProposedAction()
        else:e.ignore()

    def clear_ref(self):
        self.ref=None
        self.drop_preview()
        self.clear.hide()
        self.vision.setChecked(False)
        self.tip.clear()
        self.indicate()

    def attach(self,path):
        if self.job:return
        self.clear_ref()
        self.setCurrentWidget(self.chat)
        if getattr(self,"last_read",False):
            self.messages.clear()
            self.last_read=False
        self.tip.setText("正在本机读取…")
        from ..reading_source import attachment
        self.start("file",lambda cancel:attachment(path,cancel,core.file_data))

    def start(self,kind,fn):
        self.kind=kind
        self.cancel=Event()
        cancel=self.cancel
        def work():
            try:return True,fn(cancel)
            except ValueError as e:return False,str(e)[:160]
            except Exception:return False,"附件不可读或响应无效，请检查后重试"
        self.job=self.w.async_jobs.submit_dispatch(work)
        self.go.setText("停止")
        self.test.setEnabled(False)

    def failure(self,jid,kind,error):
        if jid==self.job:self.done(jid,kind,(False,"读取中断，未改变队列"))

    def done(self,jid,kind,result):
        if jid!=self.job:return
        self.job=""
        self.go.setText("发送")
        self.test.setEnabled(True)
        try:
            ok,value=result
            if self.cancel.is_set():raise ValueError("已中止，本次未采用")
            if not ok:raise ValueError(value)
            if self.kind=="file":
                self.ref=value
                self.clear.show()
                self.tip.setText(value["source"]+" · 已就绪，可加要求后发送")
                if value.get("reading"):
                    self.messages.setPlainText("本次附件 · "+value["source"]+"\n\n发送后仅核对。需要补空项，请明确写「把缺的商品补齐」。")
                    self.last_read=True
                defaults=("核对勾选的面单，有哪些不一致","按这个图先排","按这个表先排，同款小件在前")
                if not value.get("reading") and value["image"]:
                    self.say("本地识别　"+" / ".join(value["text"])[:150])
                if not self.line.text().strip() or self.line.text() in defaults:
                    self.line.setText(defaults[0 if value.get("reading") else 1 if value["image"] else 2])
                self.line.setFocus()
                return
            if self.granted!=self.w.recognition.generation or not self.w.recognition.meter.status()[0].mode:
                raise ValueError("授权已失效")
            if self.kind=="test":
                value,live=value
                if value!={"op":"why","order":[],"level":""}:
                    raise ValueError("文字测试未收到预期结构，请核对接口与模型")
                state="文字连接通过" if live else "文字测试命中缓存，本次未联网"
                grant="已授权" if self.w.recognition.reading_token else "未授权"
                self.status.setText(f"{state} · {self.test_model}。未测图片，商品读写{grant}。")
                return
            if (self.token!=core.stamp(self.rows()) or not self.isVisible() or self.currentWidget()!=self.chat):
                raise ValueError("范围已改变，未采用回复")
            self.resolve(self.question,value)
        except ValueError as e:
            if self.kind=="test":self.status.setText(str(e))
            else:self.say(str(e))
        finally:self.indicate()

    def request(self,text,testing=False):
        api=self.w.recognition
        if self.granted!=api.generation or not api.key():
            self.authorize.setChecked(False)
            raise ValueError("密钥或授权已变化，已恢复本机模式")
        rows=[] if testing else deepcopy(self.rows())
        self.token=core.stamp(rows)
        self.question=text
        args=(self.model.currentText(),bool(self.mode.currentIndex()),text,rows,
              "" if testing else self.previous,None if testing else self.ref,self.vision.isChecked() and not testing)
        generation=self.granted
        self.vision.setChecked(False)
        self.test_model=args[0]
        def run(cancel):
            before=api.activity()
            value=intent.interpret(api,generation,cancel,*args)
            return (value,api.activity()[0]>before[0]) if testing else value
        self.start("test" if testing else "cloud",run)

    def send(self):
        if self.job:
            self.cancel.set()
            return
        self.w.flush_pending_search()
        text=self.line.text().strip() or ("按此参考排序" if self.ref else "")
        if not text:return
        self.line.clear()
        self.drop_preview()
        try:
            if intent.BLOCK.search(text) or re.search("发货操作|改状态|标成已发|发掉|全部发货",text):
                raise ValueError("助手只能查询和调序，不会打印、发货或修改订单")
            from ..reader import request
            q=request(text)
            if q:return self.w.reader.ask(self,text,q)
            if self.ref and self.ref.get("only_read"):raise ValueError("此附件仅可核对，请说明要读的字段")
            if text in ("撤销","撤回","撤销调序"):return self.back()
            if text=="按我的习惯排" or text=="套用":return self.use_rule()
            waves=[s for s in dict.fromkeys(r.label_wave for r in self.w.records if r.label_wave) if s in text]
            if len(waves)>1:raise ValueError("一次请选择一个原批")
            if waves:
                self.options(waves[0])
                requested=self.ask_again
                self.reset()
                self.ask_again=requested
            if "勾选" in text:self.ids=None
            if "勾选" in text and not any(r.selected for r in self.w.records):
                raise ValueError("请先勾选需要调整的面单")
            if self.w.recognition.key() and self.w.recognition.key() in text:
                raise ValueError("密钥只能填写在设置里")
            self.say("你　"+text)
            if self.ask_again:
                text=self.ask_again+" "+text
                self.ask_again=""
            if self.last_query and re.fullmatch(r"(那|那么|还有)?(昨天|今天|哪款最多|未发|已发)(呢|呢？|？|吗)?",text):
                text=("昨天" if "昨天" in text else "今天" if "今天" in text else self.last_query[:2])+(
                    "未发" if "未发" in text else "已发" if "已发" in text else self.last_query[2:])+("哪款最多" if "最多" in text else "")
            if re.search("本批|这批|当前批",text) and not self.scope.currentData():
                candidates={r.label_wave for r in self.rows()}
                if len(candidates)!=1 or not all(candidates):
                    self.ask_again=text.replace("本批","").replace("这批","")
                    raise ValueError("当前有多个批次或批次不明，请选上方批次或直接回复批次名")
            if re.search("尾号",text):
                tail=re.search(r"尾号\s*([A-Za-z0-9]+)",text)
                if not tail or sum(r.tracking_no.endswith(tail[1]) for r in self.rows())!=1:
                    raise ValueError("尾号无法唯一定位，请使用完整运单号或缩小范围")
            if self.granted is not None:
                self.request(text)
            else:self.resolve(text)
        except ValueError as e:self.say(str(e))

    def rule(self,rows):
        shops={core.scope_key(r) for r in rows}
        return core.learned(self.w.shipping,next(iter(shops))) if len(shops)==1 else {}

    def resolve(self,text,intention=None):
        rows=self.rows()
        answer=core.question(text,self.w.history_db,rows,intention["op"] if intention else "")
        if answer:
            if answer.startswith("本机发货簿"):
                self.last_query=("昨天" if "昨天" in text else "今天")+("未发" if "首打待发" in answer else "已发")
                self.previous={"本地查询":self.last_query,"顺序":[]}
            self.say(("上次按 "+self.reason+"。只移动范围内的整页，未匹配的保持原相对顺序。" if self.reason else "尚未调序，当前沿用工作台顺序。") if answer=="why" else answer)
            return
        self.last_query=""
        if self.ids is None:self.ids={r.page_id for r in rows} or None
        rule=self.rule(rows) if self.train.isChecked() else {}
        if intention and intention["op"]=="move" and not self.ref:
            core.locate(text,core.catalog(rows),{})
        if not intention and re.search("把|挪|放|移|优先",text) and not re.search("件|图|表|同款|规格|排序|尾号|单号",text) and not core.locate(text,core.catalog(rows),rule.get("aliases",{})):
            raise ValueError("请补充商品名或 SKU，未改动上次顺序")
        if ("反过来" in text or "倒过来" in text) and self.reason and not intention:
            after,title,hits,level=rows[::-1],"上轮倒序",len(rows),""
        else:
            try:
                after,title,hits,level=core.plan(rows,text,self.ref,rule,intention)
            except ValueError as exc:
                if "同名商品" in str(exc):self.ask_again=text
                raise
        if not level and "别动其他" in text:level=self.secondary
        self.secondary=level
        previous={"顺序":[k[0][:24] for k in core.catalog(after)[:8]],"次级":level,
                  "范围":"勾选" if any(r.selected for r in rows) else "指定批次" if self.scope.currentData() else "筛选",
                  "张数":len(rows)}
        self.next_context=previous
        self.diff.setRowCount(0)
        self.diff.setMinimumHeight(164 if self.w.height()>600 else 143)
        for a,b in list(zip(rows,after))[:80]:add(self.diff,[core.label(a),core.label(b)])
        self.diff.show()
        if len(rows)>80:self.say("预览前 80 张，应用包含本次完整范围。")
        moved=sum(a.page_id!=b.page_id for a,b in zip(rows,after))
        self.pending=(core.stamp(rows),after,title)
        self.via_model=bool(intention)
        via="DeepSeek 建议" if intention else "本机"
        self.say(f"{via}　{title}，命中 {hits}/{len(rows)} 张，{moved} 张换位。")
        if not moved:
            self.pending=None
            self.reason=title
            self.previous=previous
            self.used_ref()
            return
        complex_rule=bool(intention or (self.ref and re.search("图|表|参考",text)) or hits>20 or len({core.scope_key(r) for r in rows})>1)
        self.apply.setVisible(complex_rule)
        if not complex_rule:self.commit()

    def used_ref(self):
        self.ref=None
        self.vision.setChecked(False)
        self.clear.hide()
        self.tip.setText("继续说要求可调整刚才的顺序，附件已移除。")

    def commit(self):
        if not self.pending:return
        expected,ordered,title=self.pending
        self.pending=None
        self.apply.hide()
        try:
            before=self.rows()
            if self.via_model and (self.granted!=self.w.recognition.generation or not self.w.recognition.meter.status()[0].mode):
                raise ValueError("授权已失效，建议未采用")
            if core.stamp(before)!=expected:raise ValueError("选择或批次变化，已取消预览")
            core.apply(self.w,expected,ordered)
            self.undos.append((core.stamp(ordered),before))
            self.undos=self.undos[-15:]
            self.reason=title
            self.previous=self.next_context
            self.used_ref()
            self.undo.setEnabled(True)
            self.say("已排好 · "+title+"，可以撤销。")
            self.w.lbl_status_left.setText("已更新屏序，勾选后按屏序预检和打印")
        except ValueError as e:self.say(str(e))

    def back(self):
        if not self.undos:return
        try:
            expected,prior=self.undos[-1]
            if core.stamp(self.rows())!=expected:raise ValueError("先恢复原来的勾选和筛选范围")
            core.apply(self.w,expected,prior)
            self.undos.pop()
            self.undo.setEnabled(bool(self.undos))
            self.drop_preview()
            self.previous=self.reason=""
            self.say("已撤销上一次调序。")
        except ValueError as e:self.say(str(e))

    def config(self):
        self.cfg,v=self.pane()
        v.addWidget(label("DeepSeek 官方接口  ·  仅本次会话\n默认离线。授权后发送输入的问题、必要商品标签和代号。表格不上传，请勿输入客户资料。"))
        self.key=QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("API Key · 留空沿用本次识别设置")
        v.addWidget(self.key)
        h=row(v)
        self.model=options(h,["deepseek-flash","deepseek-v4-pro"])
        self.model.setToolTip("此选择用于助手文字。右键和勾选商品仅用另行授权的 Flash。")
        self.mode=options(h,["快速","深度思考"])
        h=row(v)
        h.addWidget(QLabel("每日上限"))
        self.calls=QSpinBox()
        self.cents=QSpinBox()
        for box,n,suffix in ((self.calls,500," 次"),(self.cents,10000," 分")):
            box.setRange(0,n)
            box.setSuffix(suffix)
            h.addWidget(box,1)
        self.authorize=QCheckBox("本次允许发送脱敏指令与商品标签")
        self.authorize.toggled.connect(self.consent)
        v.addWidget(self.authorize)
        self.vision=QCheckBox("下一条允许上传所选纯排序图（Flash）")
        v.addWidget(self.vision)
        h=row(v)
        self.test=action(h,"测试文字连接",lambda:self.configure(True))
        action(h,"清除密钥",self.erase)
        self.recognition_link=action(row(v),"识别设置 · 右键合成自检",self.open_recognition)
        v.addWidget(label("文字模型不影响商品读写。右键与勾选只用单独授权的 Flash。"))
        v.addWidget(self.status)
        v.addStretch()
        h=row(v)
        action(h,"返回",self.show_panel)
        action(h,"保存设置",lambda:self.configure(False),True)

    def open_recognition(self):
        if self.job or self.key.text():
            self.status.setText("请先结束测试并保存设置，或清空未应用的输入。")
            return
        self.w.open_recognition(self)
        self.setup()

    def setup(self):
        self.setCurrentWidget(self.cfg)
        p,_=self.w.recognition.meter.status()
        self.calls.setValue(p.calls)
        self.cents.setValue(p.cents)
        self.key.clear()
        self.status.setText("测试会应用会话密钥与共享预算并计费。换密钥会撤销商品授权。右键图片需单独授权。" if runtime.formal() else "试用仅离线。正式模式可配置、授权和测试。")
        self.vision.setEnabled(bool(runtime.formal() and self.ref and self.ref["image"]))
        for b in (self.test,self.authorize,self.key,self.calls,self.cents):b.setEnabled(runtime.formal())

    def consent(self,on):
        if not on:
            self.cancel.set()
            self.granted=None
            self.vision.setChecked(False)
            self.drop_preview()
            self.status.setText("授权已关闭，未采用的回复已作废。")

    def erase(self):
        self.key.clear()
        self.authorize.setChecked(False)
        self.w.recognition.set_key("")
        self.status.setText("已清除会话密钥并停用助手联网")

    def configure(self,testing):
        try:
            if self.job:raise ValueError("请先停止当前请求")
            if runtime.formal():
                api=self.w.recognition
                p,_=api.meter.status()
                changed_key=bool(self.key.text() and self.key.text().strip()!=api.key() and
                                 (api.reading_token or api.auto_generation is not None))
                if self.key.text():
                    api.set_key(self.key.text())
                    self.key.clear()
                active=self.authorize.isChecked()
                if active and not api.key():raise ValueError("请填写会话密钥，或取消勾选使用本机模式")
                api.meter.save(replace(p,mode=max(p.mode,int(active)),calls=self.calls.value(),cents=self.cents.value()))
                self.granted=api.generation if active else None
                if testing:
                    self.request("连通测试",True)
                    self.status.setText("正在测试文字连接…")
                    return
                if changed_key:
                    self.say("密钥已更换，商品授权已撤销。请在识别设置重新授权并应用。")
            self.show_panel()
        except ValueError as exc:self.status.setText(str(exc))

    def learning(self):
        self.rules,v=self.pane()
        self.train=QCheckBox("本机学习 · 记住确认的商品和顺序")
        with self.w.history_db.batch_transaction() as c:
            c.execute("CREATE TABLE IF NOT EXISTS read_preference(k PRIMARY KEY,v)")
            self.train.setChecked(memory.enabled(c))
        self.train.toggled.connect(self.set_learning)
        v.addWidget(self.train)
        v.addWidget(label("同店同款复用已确认的商品更正，件数只看本单。可在识别详情撤回。调序后点「记住此顺序」。"))
        self.rule_text=plain()
        v.addWidget(self.rule_text,1)
        self.alias=QLineEdit()
        self.alias.setPlaceholderText("可选别名，如 杯子=茶杯，用逗号分隔")
        v.addWidget(self.alias)
        h=row(v)
        self.level=options(h,["原序","少件优先","多件优先","规格"])
        self.record=action(h,"记住此顺序",self.remember,True)
        h=row(v)
        self.disable=action(h,"停用",lambda:self.edit_rule("toggle"))
        self.forget=action(h,"删除",lambda:self.edit_rule("delete"))
        self.restore=action(h,"撤销记忆",lambda:self.edit_rule("restore"))
        v.addStretch()
        h=row(v)
        self.to_chat=action(h,"返回对话",self.show_panel)
        self.reuse=action(h,"套用本店习惯",self.use_rule,True)

    def set_learning(self,on):
        with self.w.history_db.batch_transaction() as c:
            c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)",
                      (memory.SETTING,"true" if on else "false"))
        self.show_rule()

    def show_rule(self):
        self.setCurrentWidget(self.rules)
        rows=self.rows()
        rule=self.rule(rows)
        self.alias.setText("，".join(f"{k}={v}" for k,v in rule.get("aliases",{}).items()))
        self.level.setCurrentIndex(max(0,self.level.findText(self.secondary or rule.get("secondary",""))))
        self.disable.setText("停用" if rule.get("enabled") else "启用")
        self.forget.setEnabled(bool(rule))
        self.disable.setEnabled(bool(rule))
        self.restore.setEnabled(bool(self.saved))
        self.reuse.setEnabled(self.train.isChecked() and bool(rule.get("enabled")))
        self.record.setEnabled(self.train.isChecked())
        if not rows or len({core.scope_key(r) for r in rows})!=1:
            self.rule_text.setPlainText("请先限定一家店的待打商品，可勾选或选批次。")
            return
        self.rule_text.setPlainText(rows[0].shop_name+(" · 已启用" if rule.get("enabled") else " · 已停用" if rule else " · 暂无记忆")+
            "\n"+" → ".join(core.pretty(k) for k in rule.get("order",[]))+"  "+rule.get("secondary",""))

    def remember(self):
        try:
            if not self.train.isChecked():raise ValueError("请主动开启本机学习")
            if self.pending:raise ValueError("请先应用预览再记住")
            rows=self.rows()
            rule=self.rule(rows)
            aliases=rule.get("aliases",{})
            if self.currentWidget()==self.rules:
                aliases={}
                for pair in re.split("[,，]",self.alias.text().strip()):
                    if not pair:continue
                    a,sep,b=pair.partition("=")
                    if not sep or not re.fullmatch(r"[\w-]{1,20}",a) or re.search(r"\d{6}",a) or b not in [k[0] for k in core.catalog(rows)]:
                        raise ValueError("别名格式为 杯子=茶杯，右侧须为实际品名")
                    aliases[a]=b
                self.secondary=self.level.currentText() if self.level.currentIndex() else ""
            new=core.remember(rows,self.secondary,aliases)
            self.edit_rule("save",new)
            self.say("本机已记住 "+rows[0].shop_name+" 的商品顺序。")
        except ValueError as exc:
            if self.currentWidget()==self.rules:self.rule_text.appendPlainText(str(exc))
            else:self.say(str(exc))

    def edit_rule(self,action,new=None):
        rows=self.rows()
        if len({core.scope_key(r) for r in rows})!=1:return
        shop=core.scope_key(rows[0])
        rule=self.rule(rows)
        if action=="restore":
            if not self.saved or self.saved[-1][0]!=shop:
                self.rule_text.appendPlainText("请选择上次修改的店铺")
                return
            _,new=self.saved.pop()
        else:
            self.saved.append((shop,rule))
            if action=="toggle":new=dict(rule,enabled=not rule["enabled"])
        core.save(self.w.shipping,shop,new)
        if self.currentWidget()==self.rules:self.show_rule()

    def use_rule(self):
        self.show_panel()
        self.drop_preview()
        try:self.resolve("按我的习惯排")
        except ValueError as exc:self.say(str(exc))
