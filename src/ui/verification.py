"""排单页分栏和整页视图。坐标系固定在首次取图，切换清晰度不改变视野。"""
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QTransform
from PySide6.QtWidgets import (
    QGraphicsScene, QGraphicsView, QHBoxLayout, QPushButton, QSizePolicy,
    QSplitter, QSplitterHandle, QStyle, QWidget,
)


class Grip(QSplitterHandle):
    def __init__(self, owner):
        super().__init__(Qt.Horizontal, owner)
        self.setAccessibleName("左右拖动调整核验宽度")
        self.setToolTip("左右拖动调整宽度，双击恢复默认")
        self.setCursor(Qt.SplitHCursor)
        self.setAttribute(Qt.WA_Hover)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        x, y = self.width() / 2, self.height() / 2
        active = self.underMouse() or self.mouseGrabber() is self
        p.setPen(QPen(QColor("#4283cb" if active else "#afc3d9"), 2))
        p.drawLine(QPointF(x, 5), QPointF(x, self.height()-5))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#195dc0" if active else "#577ca6"))
        p.drawRoundedRect(QRectF(x-6, y-26, 12, 52), 6, 6)
        p.setBrush(Qt.white)
        for i in (-9, 0, 9):
            p.drawEllipse(QPointF(x, y+i), 1.6, 1.6)
        p.end()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.splitter().reset_share()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class WorkSplit(QSplitter):
    """共用一个分隔位置。只持久化拖动比例，临时限位和大图均不改偏好。"""
    def __init__(self, window):
        super().__init__(Qt.Horizontal)
        self.w = window
        self.expanded = False
        self.setChildrenCollapsible(False)
        self.setHandleWidth(16)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.queue = QWidget()
        self.queue.setMinimumWidth(334)
        self.queue.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.addWidget(self.queue)
        self.splitterMoved.connect(self.remember)
        self.save = QTimer(self, singleShot=True, interval=280)
        self.save.timeout.connect(window._save_ui_prefs)

    def createHandle(self):
        return Grip(self)

    def remember(self, pos, index):
        width = self.width() - self.handleWidth()
        if width > 0:
            self.expanded = False
            self.w._prefs["verification_share"] = round(1000 * self.widget(index).width() / width)
            self.save.start()
            self.adjust_controls()

    def reset_share(self):
        self.w._prefs.pop("verification_share", None)
        self.save.start()
        self.expanded = False
        self.place()

    def toggle_large(self, view):
        self.expanded = not self.expanded
        self.place()
        if self.expanded:
            view.fit_width()
        else:
            view.fit()

    def place(self):
        if self.count() != 3:
            return
        panel = next((i for i in (1, 2) if not self.widget(i).isHidden()), None)
        available = self.width() - self.handleWidth()
        if panel is None:
            self.expanded = False
        elif available > 0:
            share = self.w._prefs.get("verification_share", 390)
            target = round(available * share / 1000)
            high = available - self.queue.minimumWidth()
            right = high if self.expanded else min(high, max(self.widget(panel).minimumWidth(), target))
            sizes = [available - right, 0, 0]
            sizes[panel] = right
            self.setSizes(sizes)
        self.adjust_controls()

    def adjust_controls(self):
        if not hasattr(self.w, "side"):
            return
        for pane in (self.w.side, self.w.detail_drawer):
            pane.large.setText("还原" if self.expanded else "大图")
        self.w.side.adapt()
        # Hiding a QSplitter child changes the actual viewport after this event.
        if not hasattr(self,"layout_timer"):
            self.layout_timer=QTimer(self,singleShot=True,interval=0)
            self.layout_timer.timeout.connect(self.w.side.adapt)
        self.layout_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.place()


class Original(QGraphicsView):
    """整页、适宽和手动缩放。只在视野稳定后请求更高分辨率。"""
    sharper = Signal(int)
    enlarge = Signal()

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setMinimumSize(100, 58)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.setDragMode(self.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(self.ViewportAnchor.AnchorViewCenter)
        self.setResizeAnchor(self.ViewportAnchor.AnchorViewCenter)
        self.setBackgroundBrush(QColor("#e8eef5"))
        self.setStyleSheet("QGraphicsView{border:1px solid #c6d4e4;border-radius:4px}")
        self.setAccessibleName("完整原件，滚轮缩放，按住左键平移，双击切换大图")
        self.setToolTip("滚轮缩放 · 按住左键平移 · 双击切换大图")
        self.defer = QTimer(self, interval=180, singleShot=True)
        self.defer.timeout.connect(self.refine)
        self.changing = False
        self.clear_page()

    def clear_page(self):
        self.defer.stop()
        self.mode = "page"
        self.requested = 0
        self.source = QPixmap()
        self.item = None
        self.scene().clear()
        self.setSceneRect(QRectF())
        self.resetTransform()
        self.fit()

    def target(self):
        width = self.viewport().width()
        if self.item is not None:
            width = self.sceneRect().width() * self.transform().m11()
        pixels = width * self.devicePixelRatioF() * 1.35
        return next((n for n in (800, 1200, 1680, 2304) if n >= pixels), 2304)

    def display(self, pm, target):
        self.requested = target
        if self.item is None:
            self.source = pm
            self.setSceneRect(QRectF(pm.rect()))
            self.item = self.scene().addPixmap(pm)
            self.item.setTransformationMode(Qt.SmoothTransformation)
            self.item.setShapeMode(self.item.ShapeMode.BoundingRectShape)
            self.apply_fit()
        elif pm.width() > self.source.width():
            self.source = pm
            self.resample()
        self.defer.start()

    def resample(self):
        # A filtered reduction avoids missing thin bars at fractional DPI.
        size = self.sceneRect().size()
        actual = round(size.width() * self.transform().m11() * self.devicePixelRatioF())
        pm = self.source
        if 2 <= actual < pm.width() * .88:
            pm = pm.scaledToWidth(actual, Qt.SmoothTransformation)
        self.use(pm)

    def use(self, pm):
        size = self.sceneRect().size()
        self.item.setPixmap(pm)
        self.item.setTransform(QTransform.fromScale(size.width()/pm.width(), size.height()/pm.height()))

    def refine(self):
        if self.item is None or not self.isVisible():
            return
        self.resample()
        target = self.target()
        if target > self.requested:
            self.requested = target
            self.sharper.emit(target)

    def fit(self):
        self.mode = "page"
        self.apply_fit()

    def fit_width(self):
        self.mode = "width"
        self.apply_fit()
        self.verticalScrollBar().setValue(0)

    def apply_fit(self):
        if self.changing or self.mode == "manual":
            return
        self.changing = True
        try:
            full = self.mode == "page"
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff if full else Qt.ScrollBarAsNeeded)
            if self.item is None:
                return
            # Use frame geometry, independent of scrollbars left over from manual zoom.
            rect = self.contentsRect()
            page = self.sceneRect()
            width = max(1, rect.width()-12)
            height = max(1, rect.height()-12)
            if not full and width * page.height() / page.width() > height:
                width -= max(self.verticalScrollBar().sizeHint().width(),
                             self.style().pixelMetric(QStyle.PM_ScrollBarExtent))
            k = max(1, width) / page.width()
            if full:
                k = min(k, height / page.height())
            self.setTransform(QTransform.fromScale(k, k))
            if full:
                self.centerOn(page.center())
            elif self.item.pixmap().width() < self.source.width():
                self.use(self.source)
            self.defer.start()
        finally:
            self.changing = False

    def zoom(self, factor, point=None):
        if self.item is None:
            return
        page = self.sceneRect()
        anchor = self.mapToScene(point) if point is not None else None
        fit = min(self.width()/page.width(), self.height()/page.height())
        k = max(fit*.5, min(max(8., fit*10), self.transform().m11()*factor))
        self.mode = "manual"
        if factor > 1 and self.item.pixmap().width() < self.source.width():
            self.use(self.source)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setTransform(QTransform.fromScale(k, k))
        if anchor is not None:
            center = self.mapToScene(self.viewport().rect().center())
            self.centerOn(center + anchor - self.mapToScene(point))
        self.defer.start()

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self.zoom(1.22 if delta > 0 else 1/1.22, event.position().toPoint())
            event.accept()
        else:
            super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton and self.item is not None:
            self.enlarge.emit()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "mode"):
            self.apply_fit()

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.DevicePixelRatioChange, QEvent.Show) and hasattr(self, "defer"):
            self.defer.start()
        return result


def build_tools(pane, layout):
    pane.view = Original()
    line = QHBoxLayout()
    line.setSpacing(4)
    layout.addLayout(line)
    for field, text, tip, fn in (
        ("fit", "全页", "恢复整页显示", pane.view.fit),
        ("wide", "适宽", "按宽度显示，拖动查看上下", pane.view.fit_width),
        ("less", "－", "缩小", lambda: pane.view.zoom(.8)),
        ("more", "＋", "放大", lambda: pane.view.zoom(1.25)),
        ("large", "大图", "展开或还原核验栏", pane.view.enlarge.emit),
    ):
        b = QPushButton(text)
        b.setFixedHeight(28)
        b.setAccessibleName(tip)
        b.setToolTip(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet("QPushButton{padding:2px 5px;font-weight:600}")
        b.clicked.connect(lambda checked=False, callback=fn: callback())
        line.addWidget(b, 1)
        setattr(pane, field, b)
    layout.addWidget(pane.view, 1)
    return line
