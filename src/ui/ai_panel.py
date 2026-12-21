"""A compact task composer shared by the live queue and the document workspace."""
from PySide6.QtCore import Qt, QEvent, QPropertyAnimation, QEasingCurve, QUrl, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication,QWidget,QFrame,QVBoxLayout,QHBoxLayout,QLabel,
    QPlainTextEdit,QListWidget,QPushButton,QLineEdit,QSizePolicy,QGraphicsOpacityEffect,QComboBox)
from ..ai_tasks import SKILLS, EXAMPLE
from .. import runtime
from .ai_tables import Tables

BLUE = "#086e65"
INK = "#173555"
MUTED = "#536782"
GREEN = "#07755c"
AMBER = "#984509"


def label(text="", size=13, color=INK, weight=400):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setStyleSheet(f"QLabel{{font:{weight} {size}px 'Microsoft YaHei UI';color:{color};background:transparent;border:0;padding:0;}}")
    w.setWordWrap(True)
    return w


def button(text, slot, solid=False):
    w = QPushButton(text)
    w.setCursor(Qt.CursorShape.PointingHandCursor)
    w.setStyleSheet("QPushButton{font:600 13px 'Microsoft YaHei UI';padding:5px 9px;border-radius:7px;"
        "min-height:20px;border:1px solid transparent;color:"+("white;background:#086e65" if solid else "#086e65;background:transparent")+
        "} QPushButton:hover{background:"+("#163daa" if solid else "#e5edff")+
        "} QPushButton:focus{border-color:#92aff9} QPushButton:disabled{color:#95a4c1;background:#eff4fa}")
    w.clicked.connect(lambda:slot())
    return w


def row(parent):
    bar=QHBoxLayout()
    bar.setContentsMargins(0,0,0,0)
    bar.setSpacing(4)
    parent.addLayout(bar)
    return bar


def fade(w, reduced):
    if reduced or not w.isVisible():
        return
    effect=QGraphicsOpacityEffect(w)
    w.setGraphicsEffect(effect)
    a=QPropertyAnimation(effect,b"opacity",effect)
    a.setStartValue(0.35)
    a.setEndValue(1.0)
    a.setDuration(155)
    a.setEasingCurve(QEasingCurve.Type.OutCubic)
    a.finished.connect(lambda:QTimer.singleShot(0,w,lambda:w.setGraphicsEffect(None) if w.graphicsEffect()==effect else None))
    a.start()


class Composer(QWidget):
    def __init__(self, controller, *, home=False):
        super().__init__()
        self.controller=controller
        self.home=home
        self.setObjectName("taskComposer")
        self.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Preferred if not home else QSizePolicy.Policy.Maximum)
        root=QVBoxLayout(self)
        root.setContentsMargins(3,2,3,2)
        root.setSpacing(5)
        self.response=QFrame()
        self.response.setObjectName("aiResponse")
        self.response.setStyleSheet("QFrame#aiResponse{background:#f1f6ff;border-radius:10px;border:1px solid #dce7f9;}")
        result=QVBoxLayout(self.response)
        result.setContentsMargins(13,8,10,6)
        result.setSpacing(3)
        self.name=label("",15,INK,600)
        self.scope=label("",12,MUTED)
        self.name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        result.addWidget(self.name)
        result.addWidget(self.scope)
        self.detail=QPlainTextEdit(readOnly=True)
        if home:
            self.detail.setFixedHeight(114)
        else:
            self.detail.setMinimumHeight(80)
        self.detail.setStyleSheet("QPlainTextEdit{background:white;border:0;padding:5px;color:#1c365f;font:13px 'Microsoft YaHei UI';}")
        result.addWidget(self.detail)
        self.tables=Tables(home)
        result.addWidget(self.tables)
        self.actions=row(result)
        # Keep one confirmation target across async result refreshes.
        self.confirm=button("确认调序",self.confirm_current,True)
        self.confirm.setObjectName("confirmQueueOrder")
        self.actions.addWidget(self.confirm)
        self.confirm.hide()
        self.confirm_action=None
        root.addWidget(self.response)
        self.response.hide()
        self.detail.hide()
        self.shell=QFrame()
        self.shell.setObjectName("taskField")
        self.focused(False)
        bar=QHBoxLayout(self.shell)
        bar.setContentsMargins(5,4,5,4)
        bar.setSpacing(3)
        self.tool=button("＋ 工具",self.open_list)
        self.tool.setToolTip("输入 / 搜索技能，↑ ↓ 选择，回车填入，Esc 退出")
        self.edit=QLineEdit()
        self.edit.setObjectName("taskInput" if home else "documentChatInput")
        self.edit.setMaxLength(256)
        self.edit.setAcceptDrops(False)
        self.edit.setClearButtonEnabled(True)
        self.edit.setPlaceholderText("离线指令，例如「先核对异常，按商品规格排序并生成 Word 报告」")
        self.edit.setStyleSheet("QLineEdit{font:14px 'Microsoft YaHei UI';min-height:28px;padding:2px 6px;"
            "color:#162f4a;border:none;background:white;selection-background-color:#086e65;}")
        self.edit.installEventFilter(self)
        self.edit.returnPressed.connect(self.submit)
        self.edit.textEdited.connect(self.typed)
        self.send=button("执行",self.submit,True)
        self.send.setObjectName("taskSend" if home else "documentChatSend")
        self.attach=button("选表",controller.pick_table)
        self.attach.setToolTip("选择本会话排序表  ·  Excel 或 CSV")
        bar.addWidget(self.tool)
        bar.addWidget(self.edit,1)
        bar.addWidget(self.attach)
        bar.addWidget(self.send)
        root.addWidget(self.shell)
        self.tips=QWidget()
        tips=QHBoxLayout(self.tips)
        tips.setContentsMargins(0,0,0,0)
        tips.setSpacing(2)
        tips.addWidget(label("试试",12,MUTED))
        for title,cmd in [("今日订单 + Word",EXAMPLE),("商品转文字",SKILLS["goods"].example),
                          ("按商品与规格排","按商品规格排序")]:
            b=button(title,lambda s=cmd:self.fill(s))
            b.setToolTip(cmd)
            tips.addWidget(b)
        tips.addStretch()
        self.demo=button("演练日报",lambda:controller.submit(EXAMPLE,demo=True))
        self.demo.setToolTip("用独立的合成订单生成一份示例，不改变本库")
        tips.addWidget(self.demo)
        root.addWidget(self.tips)
        self.list=QListWidget(self)
        self.list.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.list.setStyleSheet("QListWidget{background:white;color:#24425f;font:13px 'Microsoft YaHei UI';"
            "border:1px solid #b5c9ee;padding:4px;outline:0;} QListWidget::item{height:35px;padding:0 9px;}"
            "QListWidget::item:selected{background:#e4edff;color:#183fad;border-radius:5px;}"
            "QListWidget::item:hover{background:#f0f5ff;}")
        self.list.itemClicked.connect(lambda *_:self.pick())
        self.matches=[]
        controller.panels.append(self)

    def focused(self,yes):
        color=BLUE if yes else "#c6d5eb"
        self.shell.setStyleSheet("QFrame#taskField{background:white;border:2px solid "+color+";border-radius:11px;}")

    def eventFilter(self,obj,e):
        if e.type()==QEvent.Type.FocusIn:
            self.focused(True)
        elif e.type()==QEvent.Type.FocusOut:
            self.focused(False)
            QTimer.singleShot(100,self,self.close_list)
        elif e.type()==QEvent.Type.KeyPress:
            key=e.key()
            if self.list.isVisible():
                if key in (Qt.Key.Key_Up,Qt.Key.Key_Down):
                    self.list.setCurrentRow((self.list.currentRow()+(1 if key==Qt.Key.Key_Down else -1))%max(1,len(self.matches)))
                    return True
                if key in (Qt.Key.Key_Enter,Qt.Key.Key_Return,Qt.Key.Key_Tab):
                    self.pick()
                    return True
                if key==Qt.Key.Key_Escape:
                    self.edit.clear()
                    self.list.hide()
                    return True
            if key in (Qt.Key.Key_Return,Qt.Key.Key_Enter) and e.isAutoRepeat():
                return True
            if key==Qt.Key.Key_Escape and self.home and self.controller.host.home.lines:
                self.hide()
                return True
        return super().eventFilter(obj,e)

    def hideEvent(self,e):
        self.list.hide()
        super().hideEvent(e)

    def close_list(self):
        if not self.edit.hasFocus():
            self.list.hide()

    def fill(self,text):
        self.list.hide()
        self.edit.setText(text)
        self.edit.setFocus()
        self.edit.setCursorPosition(len(text))
        fade(self.shell,self.controller.reduced())

    def open_list(self):
        if self.list.isVisible():
            self.list.hide()
            return
        self.edit.setFocus()
        self.edit.setText("/")
        self.typed("/")

    def typed(self,text):
        if not text.startswith(("/","／")):
            self.list.hide()
            return
        term=text[1:].strip().casefold()
        self.list.clear()
        self.matches=[]
        for key,s in SKILLS.items():
            if term in (key+s.title+s.example+s.output+s.reads).casefold():
                self.matches.append(s.example)
                self.list.addItem(f"{s.title}     {s.example}")
                self.list.item(self.list.count()-1).setToolTip(f"{s.reads} → {s.output}")
        if term in ("商品报告","商品文字报告","商品转文字","商品","文字","报告","面单",""):
            self.matches.append("读一下这批面单，把商品整理成文字，顺便做一份 Word 报告")
            self.list.addItem("商品文字报告     "+self.matches[-1])
        if not self.matches:
            self.list.addItem("没有匹配工具。可按 Esc 退出。")
        self.list.setCurrentRow(0)
        pos=self.shell.mapToGlobal(self.shell.rect().topLeft())
        below=self.shell.height()+5
        h=min(227,36*self.list.count()+14)
        if self.window().mapFromGlobal(pos).y() >= h+4:
            below= -h-4
        self.list.setGeometry(pos.x(),pos.y()+below,self.shell.width(),h)
        visible=self.list.isVisible()
        self.list.show()
        if not visible:
            fade(self.list,self.controller.reduced())

    def pick(self):
        if 0<=self.list.currentRow()<len(self.matches):
            self.fill(self.matches[self.list.currentRow()])

    def submit(self):
        if self.list.isVisible():
            self.pick()
            return
        text=self.edit.text().strip()
        if not text:
            return
        self.controller.submit(text,panel=self)

    def confirm_current(self):
        action=self.confirm_action
        if action and not self.controller.job and not self.controller.moving:
            self.confirm_action=None
            self.confirm.hide()
            action()

    def show_result(self, state):
        self.confirm_action=next((fn for k,fn in state.actions if k=="确认调序"),None) if state else None
        self.confirm.setVisible(bool(self.confirm_action))
        self.response.setVisible(bool(state))
        self.tips.setVisible(not state)
        if not self.home:
            expanded=state and state.detail and (state.tables or not self.controller.page.results)
            self.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Expanding if expanded else QSizePolicy.Policy.Maximum)
        self.detail.hide()
        was_open=self.home and not self.tables.isHidden()
        self.tables.hide()
        if was_open and hasattr(self.controller.host,"home"):
            self.controller.host.home.render(False)
        while self.actions.count()>1:
            w=self.actions.takeAt(1).widget()
            if w:
                w.hide()
                w.deleteLater()
        if not state:
            return
        self.name.setText(state.title)
        color=AMBER if state.error else (GREEN if state.file else INK)
        self.name.setStyleSheet(f"QLabel{{font:600 15px 'Microsoft YaHei UI';color:{color};border:none;background:transparent;}}")
        self.scope.setText(state.note)
        self.scope.setVisible(bool(state.note))
        if state.detail:
            self.detail.setPlainText(state.detail)
            grouped=any(t[2] for t in state.tables)
            if grouped:
                self.tables.load(state.tables)
            body=self.tables if grouped else self.detail
            def toggle():
                active=body.isHidden()
                body.setVisible(active)
                if grouped and self.home:
                    home=self.controller.host.home
                    home.ai_open=True
                    home.render(False)
                expand.setText("收起明细" if active else "查看明细")
                if active:
                    fade(body,self.controller.reduced())
            expand=button("查看明细",toggle)
            self.actions.addWidget(expand)
            if not self.home and (grouped or not self.controller.page.results):
                toggle()
            if grouped and not any(k=="复制文字" for k,_ in state.actions):
                self.actions.addWidget(button("复制文字",lambda:QApplication.clipboard().setText(state.detail)))
        if state.file:
            for title,path in [("打开报告",state.file),("打开目录",state.file.parent)]:
                self.actions.addWidget(button(title,lambda p=path:self.open_path(p)))
        for title,action in state.actions:
            if title!="确认调序":
                self.actions.addWidget(button(title,action))
        self.actions.addStretch()
        if not state.busy:
            self.actions.addWidget(button("收起",self.controller.dismiss))
            fade(self.response,self.controller.reduced())

    def open_path(self,path):
        try:
            if not runtime.local(path).exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError()
        except (ValueError,OSError):
            self.scope.setText("无法打开，请检查文件和本机默认应用。"+str(path))
