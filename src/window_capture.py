"""Guard-only live Qt client-area recorder. No screen or input device access."""
from pathlib import Path
from time import perf_counter
import json
from PySide6.QtCore import QTimer, Qt, QPoint, QRect
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygon, QImage
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from . import isolated_guard, runtime


class Capture:
    def __init__(self, root, dest, record):
        if not isolated_guard.active() or runtime.formal():
            raise PermissionError()
        self.root = root
        self.dest = runtime.local(dest)
        self.record = record
        self.history = []
        self.frames = []
        self.cursor = QPoint(660, 420)
        self.title = self.caption = ""
        self.pressed = False
        self.started = perf_counter()
        self.timer = QTimer(root)
        if record:
            self.dest.mkdir(exist_ok=False)
            self.timer.setTimerType(Qt.TimerType.PreciseTimer)
            self.timer.timeout.connect(self.grab)
            self.timer.start(80)

    def say(self, chapter, text):
        self.title, self.caption = chapter, text
        self.history.append([self.clock(),chapter,text])

    def clock(self):
        return round(1000*(perf_counter()-self.started))

    def hold(self, ms):
        QTest.qWait(ms if self.record else min(ms, 60))

    def offset(self, w):
        return QPoint((1366-w.width())//2,(720-w.height())//2)

    def aim(self, widget, pos=None):
        if pos is None:
            pos = widget.rect().center()
        if self.record:
            target = widget.mapTo(widget.window(), pos) + self.offset(widget.window())
            start = self.cursor
            for i in range(1, 13):
                v = (1-(1-i/12)**2)
                self.cursor = start+(target-start)*v
                self.hold(32)
            self.hold(185)
        return pos

    def click(self, widget, pos=None):
        assert widget.isVisible() and widget.isEnabled(), widget.objectName()
        pos = self.aim(widget, pos)
        self.pressed = True
        QTest.mousePress(widget, Qt.MouseButton.LeftButton, pos=pos)
        self.hold(150)
        QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, pos=pos)
        self.pressed = False
        self.hold(115)

    def grab(self):
        if not self.record or not self.root.isVisible():
            return
        image = QImage(1366, 816, QImage.Format.Format_RGB32)
        image.fill(QColor("#e3ebf5"))
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        active = QApplication.activeModalWidget()
        layers = [self.root]
        reader=getattr(getattr(self.root,"home",None),"reader",None)
        if not active and reader and reader.isVisible(): layers.append(reader)
        quick=getattr(getattr(self.root,"home",None),"quick",None)
        if not active and quick and quick.isVisible(): layers.append(quick)
        while active and active != self.root:
            layers.insert(1, active)
            active = active.parentWidget()
            if active:
                active = active.window()
        for i, layer in enumerate(layers):
            if i and layer.width() < 1300:
                painter.fillRect(0, 0, 1366, 720, QColor(14,35,65,90))
            painter.drawPixmap(self.offset(layer), layer.grab())
        popup=QApplication.activePopupWidget()
        if popup and popup.isVisible():
            pt=self.offset(self.root)+self.root.mapFromGlobal(popup.mapToGlobal(QPoint()))
            painter.drawPixmap(pt,popup.grab())
        painter.save()
        painter.translate(self.cursor)
        painter.setBrush(QColor(255,177,35,145 if self.pressed else 55))
        painter.setPen(QPen(QColor("#e79714"), 3))
        radius = 25 if self.pressed else 18
        painter.drawEllipse(QPoint(), radius, radius)
        painter.setBrush(QColor("#14294c"))
        painter.setPen(QPen(QColor("white"), 1.7))
        painter.drawPolygon(QPolygon([QPoint(0,0),QPoint(5,23),QPoint(10,17),QPoint(16,27),
                                     QPoint(20,24),QPoint(14,15),QPoint(22,14)]))
        painter.restore()
        painter.fillRect(0, 720, 1366, 96, QColor("#112644"))
        painter.fillRect(0, 720, 7, 96, QColor("#3ed4ae"))
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(21)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#76ebce"))
        painter.drawText(QRect(28,720,203,96), Qt.AlignmentFlag.AlignVCenter, self.title)
        font.setBold(False)
        font.setPixelSize(25)
        painter.setFont(font)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(QRect(229,720,1120,96), Qt.AlignmentFlag.AlignVCenter|Qt.TextFlag.TextWordWrap, self.caption)
        painter.end()
        t = self.clock()
        assert image.save(str(self.dest / f"{len(self.frames):05}.jpg"), "JPG", 93)
        self.frames.append(t)

    def finish(self):
        self.timer.stop()
        if self.record:
            (self.dest/"timeline.json").write_text(json.dumps(dict(frames=self.frames, chapters=self.history),
                                                              ensure_ascii=False), "utf8")
        return len(self.frames)
