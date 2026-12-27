"""轻量单列队列。只绘制视口及动画涉及的行，不为每个包裹创建控件。"""
from PySide6.QtCore import Qt, QPoint, QRect, QRectF, Signal, QVariantAnimation, QEasingCurve
from PySide6.QtGui import QPainter, QColor, QPen, QPixmap
from PySide6.QtWidgets import QAbstractScrollArea, QApplication

from .theme import get_ui_font
from .. import quantities

BLUE = "#006958"
INK = "#152F40"
MUTED = "#465F6C"
RIGHT = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight
CENTER = Qt.AlignmentFlag.AlignCenter
LEFT = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft


def draw_text(p, rect, text, size, color=INK, bold=False, align=LEFT, elide=Qt.TextElideMode.ElideRight):
    p.setFont(get_ui_font(size,bold=bold))
    p.setPen(QColor(color))
    p.drawText(rect,align,p.fontMetrics().elidedText(text,elide,rect.width()))


def product(p, title):
    """图标只表达已知品名，其余使用包裹符号。"""
    p.save()
    color = next((c for k,c in (("手套","#5578af"),("帆布袋","#c3863d"),
                  ("收纳","#468579"),("围巾","#3180a8")) if k in title),"#6286b1")
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    line=QPen(QColor(color),2.4)
    line.setCapStyle(Qt.PenCapStyle.RoundCap)
    if "帆布袋" in title:
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(line)
        p.drawRoundedRect(QRectF(10,3,12,16),6,6)
        p.setBrush(QColor(color))
        p.drawRoundedRect(QRectF(5,11,22,17),2,2)
        p.fillRect(11,15,10,7,QColor("#ffdfaf"))
    elif "围巾" in title:
        p.rotate(-14)
        p.drawRoundedRect(QRectF(6,6,15,14),6,6)
        p.drawRoundedRect(QRectF(8,12,9,19),1,1)
        p.setPen(QPen(QColor("#c6e6f9"),2))
        p.drawLine(8,16,20,12)
        p.drawLine(8,24,16,21)
        p.drawLine(8,28,16,25)
    elif "手套" in title:
        p.drawRoundedRect(7,11,17,16,5,5)
        for i,h in enumerate([6,3,5,8]):
            p.drawRoundedRect(7+i*4,h,4,13,2,2)
        p.drawRoundedRect(9,23,13,6,2,2)
        line.setWidth(6)
        p.setPen(line)
        p.drawLine(21,20,27,13)
        p.setPen(QPen(QColor("#e4f0fb"),2))
        p.drawLine(9,24,22,24)
    else:
        p.setPen(line)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(11,5,10,11,2,2)
        p.setBrush(QColor(color))
        p.drawRoundedRect(4,10,24,16,3,3)
        p.setPen(QPen(QColor("#ebf5ff"),2))
        p.drawLine(4,16,28,16)
        p.drawLine(16,16,16,20)
    p.restore()


class QueueView(QAbstractScrollArea):
    moved = Signal(int,int)
    toggle = Signal()
    inspect = Signal()
    openProof = Signal(str)
    focusChanged = Signal()

    def __init__(self,parent):
        super().__init__(parent)
        self.setAccessibleName("实时面单。上下键选择，Alt 加上下键调序，空格勾选，回车查看")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFrameShape(QAbstractScrollArea.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setMouseTracking(True)
        self.lines = []
        self.current = ""
        self.ordinals = {}
        self.omitted = set()
        self.reviewing = False
        self.moving = {}
        self.progress = 1
        self.drag = None
        self.target = self.hover = -1
        self.animation = QVariantAnimation(self)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.setStartValue(0.)
        self.animation.setEndValue(1.)
        self.animation.valueChanged.connect(self.tick)
        self.animation.finished.connect(self.moving.clear)
        self.verticalScrollBar().valueChanged.connect(self.viewport().update)

    def tick(self,value):
        self.progress=value
        self.viewport().update()

    def height_row(self):
        return 55 if self.window().height()<630 else 61

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.metrics()

    def metrics(self):
        h = self.height_row()
        bar = self.verticalScrollBar()
        bar.setPageStep(self.viewport().height())
        bar.setSingleStep(h)
        bar.setRange(0,max(0,h*len(self.lines)-bar.pageStep()))

    def row(self):
        return next((i for i,x in enumerate(self.lines) if x.pid==self.current),-1)

    def update_lines(self,lines,animate=False):
        old = {x.pid:i for i,x in enumerate(self.lines)}
        self.lines = lines
        self.number()
        self.metrics()
        self.drag = None
        self.target = -1
        self.animation.stop()
        self.moving.clear()
        if self.row()<0:
            self.current=lines[0].pid if lines else ""
        h = self.height_row()
        top = self.verticalScrollBar().value()//h
        if animate:
            for i in range(top,min(len(lines),top+self.viewport().height()//h+2)):
                prev = old.get(lines[i].pid)
                if prev!=i:
                    self.moving[i] = None if prev is None else min(5,max(-5,prev-i))*h
        if self.moving:
            self.animation.setDuration(510 if None in self.moving.values() else 300)
            self.progress=0
            self.animation.start()
        self.viewport().update()

    def number(self):
        self.ordinals={}
        for line in self.lines:
            if not self.reviewing and line.pid not in self.omitted:
                self.ordinals[line.pid]=len(self.ordinals)+1

    def focus(self,i,scroll=False):
        if 0<=i<len(self.lines):
            self.current=self.lines[i].pid
            if scroll:
                bar=self.verticalScrollBar()
                y=i*self.height_row()
                bar.setValue(max(y+self.height_row()-bar.pageStep(),min(y,bar.value())))
            self.focusChanged.emit()
            self.viewport().update()

    def paintEvent(self,event):
        p=QPainter(self.viewport())
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.viewport().rect(),Qt.GlobalColor.white)
        w,h=self.viewport().width(), self.height_row()
        offset=self.verticalScrollBar().value()
        first=offset//h
        last=min(len(self.lines),first+self.viewport().height()//h+2)
        for i in range(first,last):
            p.save()
            y=i*h-offset
            dx=0
            if i in self.moving:
                delta=self.moving[i]
                if delta is None:
                    dx=round(46*(1-self.progress))
                    p.setOpacity(.4+.6*self.progress)
                else:
                    y+=round(delta*(1-self.progress))
            p.translate(dx,y)
            self.paint_line(p,i,w,h)
            p.restore()
        if self.drag and self.target>=0:
            n = self.target + (self.target>self.drag[0])
            p.fillRect(0,max(0,n*h-offset-2),w,3,QColor(BLUE))
        p.end()

    def paint_line(self,p,i,w,h):
        r=self.lines[i]
        middle=h//2
        active=r.pid==self.current
        omitted=r.pid in self.omitted
        if i in self.moving and self.moving[i] is not None:
            p.fillRect(0,0,w,h,QColor("#e0f4ef" if self.progress<0.96 else "white"))
        if i in self.moving and self.moving[i] is None:
            p.fillRect(0,0,w,h,QColor(209,248,234,round(245*(1-self.progress))))
        elif active or i==self.hover:
            p.fillRect(0,0,w,h,QColor("#e0f4ef" if active else "#f6f9fc"))
        if active:
            p.fillRect(0,6,3,h-12,QColor(BLUE))
        pen=QPen(QColor("#DDE5EA"),1)
        p.setPen(pen)
        p.drawLine(15,h-1,w-15,h-1)
        draw_text(p,QRect(4,0,44,h),str(self.ordinals.get(r.pid,"—")),14,BLUE,True,CENTER)
        if self.reviewing:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#b2651c"))
            p.drawEllipse(QPoint(62,middle),9,9)
            draw_text(p,QRect(52,middle-10,20,20),"!",13,"white",True,CENTER)
        else:
            p.setPen(QPen(QColor("#abc0df" if omitted else BLUE),1.5))
            p.setBrush(QColor("white" if omitted else BLUE))
            p.drawRoundedRect(QRectF(54,middle-8,16,16),4,4)
            if not omitted:
                p.setPen(QPen(QColor("white"),1.8))
                p.drawLine(58,middle,61,middle+3)
                p.drawLine(61,middle+3,67,middle-4)
        if omitted:
            p.setOpacity(.72)
        from ..manifest import shop
        draw_text(p,QRect(94,middle-23,178,24),r.tracking or "查看原页",14,BLUE,True,elide=Qt.TextElideMode.ElideMiddle)
        draw_text(p,QRect(94,middle,178,23),shop(r) or "店铺未注",13,MUTED)
        draw_text(p,QRect(285,0,103,h),r.batch,14,MUTED,True)
        draw_text(p,QRect(401,middle-23,w-595,24),r.title or "商品待核",16,INK,True)
        draw_text(p,QRect(401,middle,w-593,23),r.issue or ("未勾选" if omitted else r.source),13,
                  "#995000" if r.issue or omitted else MUTED)
        draw_text(p,QRect(w-195,0,82,h),quantities.text(quantities.selection([r])) if r.quantity else "—",16,INK,True,RIGHT)
        if r.locked or r.issue:
            draw_text(p,QRect(w-108,0,99,h),"查看原因  ›" if r.issue else "已锁序",13,BLUE if r.issue else MUTED,True,CENTER)
        else:
            for delta,x in [(-1,w-75),(1,w-34)]:
                enabled=0<=i+delta<len(self.lines)
                pen=QPen(QColor("#395b8e" if enabled else "#cbd5e4"),2.2)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawLine(x-5,middle-2*delta,x,middle+3*delta)
                p.drawLine(x,middle+3*delta,x+5,middle-2*delta)

    def index_at(self,event):
        return (int(event.position().y())+self.verticalScrollBar().value())//self.height_row()

    def mousePressEvent(self,event):
        i=self.index_at(event)
        if not 0<=i<len(self.lines) or event.button()!=Qt.MouseButton.LeftButton:
            return
        self.focus(i)
        x=event.position().x()
        if x>=self.viewport().width()-97:
            if self.lines[i].issue or self.lines[i].locked:
                self.inspect.emit()
            else:
                self.moved.emit(i,i+(-1 if x<self.viewport().width()-54 else 1))
        elif 82<=x<276:
            self.openProof.emit(self.lines[i].pid)
        elif 44<x<82 and not self.reviewing:
            self.toggle.emit()
        elif not self.lines[i].locked and not self.lines[i].issue:
            self.drag=(i,event.position().toPoint())

    def mouseMoveEvent(self,event):
        i=self.index_at(event)
        self.hover=i
        if 0<=i<len(self.lines):
            from ..manifest import shop,describe
            r=self.lines[i]
            self.viewport().setToolTip(f"{r.tracking}   {shop(r)} · {r.batch}\n{describe(r)}\n{r.issue or r.source}")
        if self.drag and (event.position().toPoint()-self.drag[1]).manhattanLength()>QApplication.startDragDistance():
            self.target=min(len(self.lines)-1,max(0,i))
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        else:
            self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if i<len(self.lines) else Qt.CursorShape.ArrowCursor)
        self.viewport().update()

    def leaveEvent(self,event):
        self.hover=-1
        self.viewport().update()

    def mouseReleaseEvent(self,event):
        old,self.drag=self.drag,None
        target,self.target=self.target,-1
        self.viewport().unsetCursor()
        if old and target>=0 and old[0]!=target:
            self.moved.emit(old[0],target)
        self.viewport().update()

    def mouseDoubleClickEvent(self,event):
        if 0<=self.index_at(event)<len(self.lines) and 84<event.position().x()<self.viewport().width()-100:
            self.inspect.emit()

    def keyPressEvent(self,event):
        k=event.key()
        if k in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            i=self.row()
            j=i+(1 if k==Qt.Key.Key_Down else -1)
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                self.moved.emit(i,j)
            else:
                self.focus(j,True)
        elif k==Qt.Key.Key_Space:
            self.toggle.emit()
        elif k in (Qt.Key.Key_Return,Qt.Key.Key_Enter):
            self.inspect.emit()
        else:
            super().keyPressEvent(event)


def illustration():
    art=QPixmap(348,174)
    art.setDevicePixelRatio(2)
    art.fill(Qt.GlobalColor.transparent)
    p=QPainter(art)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(87,45)
    for x,dy,angle,color,name in [(-39,3,-13,"#daefe9","收纳袋"),(39,3,13,"#dfeafa","围巾"),(0,-4,-3,"#006958","帆布袋")]:
        p.save()
        p.translate(x,dy)
        p.rotate(angle)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(-25,-34,50,66,7,7)
        p.setBrush(QColor("#fffefa"))
        p.drawRoundedRect(-20,-29,40,55,4,4)
        p.translate(-16,-25)
        product(p,name)
        for j in (1,3,8,11,13,17,20,24,27,29):
            p.fillRect(j,36,1 if j%2 else 2,8,QColor(INK))
        p.restore()
    p.end()
    return art
