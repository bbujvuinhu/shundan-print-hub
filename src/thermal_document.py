"""Millimetre-based drafts and shared, monochrome label rendering."""

from __future__ import annotations

import json
import zlib
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from PIL import Image, ImageChops
from PySide6.QtCore import QIODevice, QLineF, QPointF, QRectF, QSaveFile, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPainterPathStroker, QPen

MIN_PAPER_MM = 15.0
MAX_PAPER_MM = 300.0
MAX_MARKS = 1500
MAX_POINTS = 100_000
MAX_TEXT = 800
MAX_DRAFT_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 30_000_000
FONT_UNITS_PER_MM = 48
FONT_FAMILY = "Microsoft YaHei UI"


@dataclass(frozen=True)
class Paper:
    width: float = 76.0
    height: float = 130.0

    @property
    def size_label(self) -> str:
        return f"{self.width:g} × {self.height:g} mm"

    @property
    def rect(self) -> QRectF:
        return QRectF(0, 0, self.width, self.height)


@dataclass(frozen=True)
class Stroke:
    points: tuple[tuple[float, float], ...]
    width: float
    erase: bool = False


@dataclass(frozen=True)
class TextMark:
    x: float
    y: float
    text: str
    points: float


Mark = Stroke | TextMark


@dataclass(frozen=True)
class Drawing:
    paper: Paper = Paper()
    marks: tuple[Mark, ...] = ()


def _number(value, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError("草稿包含超出范围的坐标、尺寸或字号。")
    return float(value)


def has_capacity(drawing: Drawing) -> bool:
    return len(drawing.marks) <= MAX_MARKS and sum(
        len(mark.points) for mark in drawing.marks if isinstance(mark, Stroke)
    ) <= MAX_POINTS


def read_draft(path: Path) -> Drawing:
    with path.open("rb") as handle:
        raw = handle.read(MAX_DRAFT_BYTES + 1)
    from . import vault
    if vault.active and path.is_relative_to(vault.active.root / "data"):
        raw = vault.active.read(path)
    if len(raw) > MAX_DRAFT_BYTES:
        raise ValueError("草稿超出 8 MB。")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("format") != "shundan-thermal-1":
            raise ValueError("草稿格式或版本无法识别。")
        dimensions = payload["paper"]
        paper = Paper(*(_number(dimensions[key], MIN_PAPER_MM, MAX_PAPER_MM) for key in ("width", "height")))
        objects = payload["marks"]
        if not isinstance(objects, list) or len(objects) > MAX_MARKS:
            raise ValueError("草稿对象超出上限或格式错误。")
        marks: list[Mark] = []
        point_count = 0
        for obj in objects:
            if obj["kind"] == "stroke":
                points = obj["points"]
                if not isinstance(points, list) or not points or type(obj["erase"]) is not bool:
                    raise ValueError("草稿笔迹格式错误。")
                point_count += len(points)
                if point_count > MAX_POINTS:
                    raise ValueError("草稿笔迹超出上限。")
                marks.append(Stroke(tuple((_number(x, 0, MAX_PAPER_MM), _number(y, 0, MAX_PAPER_MM))
                                          for x, y in points), _number(obj["width"], .00001, 24), obj["erase"]))
            elif obj["kind"] == "text":
                value = obj["text"]
                if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT or "\0" in value:
                    raise ValueError("草稿文字格式错误。")
                marks.append(TextMark(_number(obj["x"], 0, MAX_PAPER_MM), _number(obj["y"], 0, MAX_PAPER_MM),
                                      value, _number(obj["points"], .00001, 96)))
            else:
                raise ValueError("草稿含有无法识别的对象。")
    except (KeyError, TypeError, UnicodeError, RecursionError) as error:
        raise ValueError("草稿文件损坏。") from error
    return Drawing(paper, tuple(marks))


def _write_file(path: Path, data: bytes) -> None:
    output = QSaveFile(str(path))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data) or not output.commit():
        raise OSError(output.errorString())


def save_draft(path: Path, drawing: Drawing) -> None:
    payload = {"format": "shundan-thermal-1", "paper": asdict(drawing.paper), "marks": []}
    for mark in drawing.marks:
        value = asdict(mark)
        value["kind"] = "stroke" if isinstance(mark, Stroke) else "text"
        payload["marks"].append(value)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > MAX_DRAFT_BYTES:
        raise ValueError("草稿超出 8 MB。")
    from . import vault
    if vault.active and path.is_relative_to(vault.active.root / "data"):
        vault.atomic(path, vault.encode(data, vault.active.filekey, path.name.encode()), replace=True)
        return
    _write_file(path, data)


def stroke_path(points: tuple[tuple[float, float], ...]) -> QPainterPath:
    path = QPainterPath(QPointF(*points[0]))
    for x, y in points[1:]:
        path.lineTo(x, y)
    return path


def paint_stroke(painter: QPainter, mark: Stroke) -> None:
    ink = Qt.GlobalColor.white if mark.erase else Qt.GlobalColor.black
    painter.setPen(QPen(ink, mark.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    if len(mark.points) == 1:
        painter.drawPoint(QPointF(*mark.points[0]))
    else:
        painter.drawPath(stroke_path(mark.points))


def _text_font(mark: TextMark) -> QFont:
    font = QFont(FONT_FAMILY)
    font.setPixelSize(max(1, round(mark.points * 25.4 / 72 * FONT_UNITS_PER_MM)))
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


def paint_marks(painter: QPainter, marks: tuple[Mark, ...]) -> None:
    for mark in marks:
        if isinstance(mark, Stroke):
            paint_stroke(painter, mark)
            continue
        painter.save()
        painter.translate(mark.x, mark.y)
        painter.scale(1 / FONT_UNITS_PER_MM, 1 / FONT_UNITS_PER_MM)
        font = _text_font(mark)
        painter.setFont(font)
        painter.setPen(Qt.GlobalColor.black)
        metrics = QFontMetricsF(font)
        for row, line in enumerate(mark.text.split("\n")):
            painter.drawText(QPointF(0, metrics.ascent() + row * metrics.lineSpacing()), line)
        painter.restore()


def mark_bounds(mark: Mark) -> QRectF:
    if isinstance(mark, Stroke):
        coords_x, coords_y = zip(*mark.points)
        r = mark.width / 2
        return QRectF(QPointF(min(coords_x) - r, min(coords_y) - r), QPointF(max(coords_x) + r, max(coords_y) + r))
    metrics = QFontMetricsF(_text_font(mark))
    lines = mark.text.split("\n")
    rect = QRectF()
    for row, line in enumerate(lines):
        if line:
            rect = rect.united(metrics.boundingRect(line).translated(0, metrics.ascent() + row * metrics.lineSpacing()))
    return QRectF(mark.x + rect.x() / FONT_UNITS_PER_MM, mark.y + rect.y() / FONT_UNITS_PER_MM,
                  rect.width() / FONT_UNITS_PER_MM, rect.height() / FONT_UNITS_PER_MM)


def fit_board(source: Drawing) -> Drawing:
    paper = Paper()
    if source.paper == paper:
        return source
    bounds = source.paper.rect
    for mark in source.marks:
        bounds = bounds.united(mark_bounds(mark))
    # Scale points, stroke widths, erase strokes and type together. Keep a
    # small inset for rounding of Chinese glyph metrics at the new font size.
    scale = min(1., (paper.width - 2) / bounds.width(), (paper.height - 2) / bounds.height())
    x = paper.width / 2 - scale * bounds.center().x()
    y = paper.height / 2 - scale * bounds.center().y()
    marks = []
    for m in source.marks:
        if isinstance(m, Stroke):
            marks.append(Stroke(tuple((x + a*scale, y + b*scale) for a,b in m.points), m.width*scale, m.erase))
        else:
            marks.append(TextMark(x + m.x*scale, y + m.y*scale, m.text, m.points*scale))
    return Drawing(paper, tuple(marks))


def hit_test(marks: tuple[Mark, ...], point: QPointF, tolerance: float) -> int | None:
    for index in range(len(marks) - 1, -1, -1):
        mark = marks[index]
        if not mark_bounds(mark).adjusted(-tolerance, -tolerance, tolerance, tolerance).contains(point):
            continue
        if isinstance(mark, TextMark):
            return index
        width = mark.width + (0 if mark.erase else tolerance * 2)
        if len(mark.points) == 1:
            contains = QLineF(QPointF(*mark.points[0]), point).length() <= width / 2
        else:
            stroker = QPainterPathStroker()
            stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
            stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            stroker.setWidth(width)
            contains = stroker.createStroke(stroke_path(mark.points)).contains(point)
        if contains:
            return None if mark.erase else index
    return None


def move_mark(mark: Mark, delta: QPointF, paper: Paper) -> Mark:
    if isinstance(mark, TextMark):
        return replace(mark, x=max(0, min(paper.width, mark.x + delta.x())),
                       y=max(0, min(paper.height, mark.y + delta.y())))
    xs, ys = zip(*mark.points)
    dx = max(-min(xs), min(max(0, paper.width - max(xs)), delta.x()))
    dy = max(-min(ys), min(max(0, paper.height - max(ys)), delta.y()))
    return replace(mark, points=tuple((x + dx, y + dy) for x, y in mark.points))


@dataclass(frozen=True)
class Raster:
    image: Image.Image
    ink_bounds: tuple[int, int, int, int] | None
    objects_beyond_paper: bool

    def would_crop(self, printable: tuple[int, int, int, int]) -> bool:
        if not self.ink_bounds:
            return False
        left, top, right, bottom = self.ink_bounds
        x0, y0, x1, y1 = printable
        return self.objects_beyond_paper or left < x0 or top < y0 or right > x1 or bottom > y1

    def preview_image(self) -> QImage:
        w, h = self.image.size
        packed = self.image.tobytes()
        image = QImage(packed, w, h, (w + 7) // 8, QImage.Format.Format_Mono).copy()
        image.setColorTable([QColor("black").rgb(), QColor("white").rgb()])
        return image


def render_raster(drawing: Drawing, dpi_x: int, dpi_y: int, *, size: tuple[int, int] | None = None) -> Raster:
    sx, sy = dpi_x / 25.4, dpi_y / 25.4
    w, h = size or (round(drawing.paper.width * sx), round(drawing.paper.height * sy))
    if not 0 < w * h <= MAX_PIXELS or w <= 0 or h <= 0 or not 72 <= min(dpi_x, dpi_y) <= max(dpi_x, dpi_y) <= 2400:
        raise ValueError("当前纸张和设备 DPI 超出位图渲染范围。请选择较小纸型或调整驱动分辨率。")
    surface = QImage(w, h, QImage.Format.Format_Grayscale8)
    if surface.isNull():
        raise MemoryError("无法为此纸张分配位图。")
    surface.fill(Qt.GlobalColor.white)
    painter = QPainter(surface)
    try:
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        painter.scale(sx, sy)
        painter.setClipRect(drawing.paper.rect)
        paint_marks(painter, drawing.marks)
    finally:
        painter.end()
    gray = Image.frombytes("L", (w, h), surface.constBits(), "raw", "L", surface.bytesPerLine(), 1)
    mono = gray.point(lambda v: 255 if v >= 128 else 0, "1")
    ink = ImageChops.invert(mono).getbbox()
    outer = any(not drawing.paper.rect.contains(mark_bounds(mark))
                for mark in drawing.marks if not isinstance(mark, Stroke) or not mark.erase)
    return Raster(mono, ink, outer)


def save_pdf(path: Path, paper: Paper, raster: Raster) -> None:
    """Write one exact-size PDF page with a single 1-bit, unscaled image XObject."""
    width, height = (f"{dimension * 72 / 25.4:.6f}" for dimension in (paper.width, paper.height))
    w, h = raster.image.size
    geometry = f"q\n{width} 0 0 {height} 0 0 cm\n/Artwork Do\nQ\n".encode("ascii")
    pixels = zlib.compress(raster.image.tobytes())

    def stream(data: bytes, props: str = "") -> bytes:
        return f"<< {props}/Length {len(data)} >>\nstream\n".encode("ascii") + data + b"\nendstream"

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
         "/Resources << /XObject << /Artwork 5 0 R >> >> /Contents 4 0 R >>").encode("ascii"),
        stream(geometry),
        stream(pixels, f"/Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceGray "
               "/BitsPerComponent 1 /Interpolate false /Filter /FlateDecode "),
    ]
    pdf = bytearray(b"%PDF-1.4\n%\xc2\xa5\xc2\xa9\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    _write_file(path, bytes(pdf))
