"""Read Code 128 strips drawn with filled rectangles in an XPS fixed page."""
from collections import Counter, defaultdict
import re
from typing import NamedTuple
from xml.etree import ElementTree as ET


# XPS mini-language subset. Parse only absolute line segments, without
# guessing the ink from a text outline, curve or arbitrary bounding box.
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d{1,3})?"
_TOKEN = re.compile(r"[LHV]|" + _NUMBER)
_BLACK = {"#000000", "#ff000000", "black"}
_MIN_BARS = 22
_MAX_BARS = 230
_MAX_PAINT = 12000
_MAX_BANDS = 48


def _points(figure):
    if len(figure) > 384 or not re.fullmatch(r"M[-+0-9.eE,\sLHV]+[zZ]?\s*", figure):
        return []
    tokens = iter(_TOKEN.findall(figure[1:]))
    result = []
    command = "L"
    try:
        for value in tokens:
            if value in ("L", "H", "V"):
                if not result:
                    return []
                command, value = value, next(tokens)
            if command == "L":
                x, y = float(value), float(next(tokens))
            elif command == "H":
                x, y = float(value), result[-1][1]
            else:
                x, y = result[-1][0], float(value)
            if not (-100000 <= x <= 100000 and -100000 <= y <= 100000):
                return []
            result.append((x, y))
    except (ValueError, StopIteration):
        return []
    return result


def _rectangle(data):
    path = data.strip()
    if path.startswith(("F0", "F1")):
        path = path[2:].lstrip()
    if not path.endswith(("z", "Z")):
        return None
    points = _points(path)
    if len(points) == 5 and points[-1] == points[0]:
        points.pop()
    if len(points) != 4 or len(set(points)) != 4:
        return None
    if any(x != u and y != v for (x, y), (u, v) in zip(points, points[1:] + points[:1])):
        return None
    x, y = zip(*points)
    return min(x), min(y), max(x), max(y)


def _stroke(node, data):
    """A single solid flat stroke can also draw a rectangular bar."""
    if (node.get("Stroke", "").lower() not in _BLACK or node.get("Fill")
            or "StrokeDashArray" in node.attrib or data.endswith(("Z", "z"))
            or any(node.get(k, "Flat") != "Flat" for k in ("StrokeStartLineCap", "StrokeEndLineCap"))):
        return None
    points = _points(data)
    radius = float(node.get("StrokeThickness", "1")) / 2
    if len(points) != 2 or not 0 < radius <= 1000:
        return None
    (x, y), (u, v) = points
    if x == u:
        return x - radius, min(y, v), x + radius, max(y, v)
    if y == v:
        return min(x, u), y - radius, max(x, u), y + radius
    return None


def _geometry(node, key):
    """Read either the compact attribute or the equivalent property element."""
    data = node.get(key, "").strip()
    children = [child for child in node if child.tag.endswith("." + key)]
    if children:
        if data or len(children) != 1 or len(children[0]) != 1:
            return ""
        shape = children[0][0]
        if (shape.tag.rsplit("}", 1)[-1] != "PathGeometry"
                or "Transform" in shape.attrib or len(shape)):
            return ""
        data = shape.get("Figures", "").strip()
    return data[2:].lstrip() if data.startswith(("F0", "F1")) else data


def _shapes(node):
    data = _geometry(node, "Data")
    if not data or len(data) > 65536 or not data.startswith("M"):
        return
    if "Stroke" in node.attrib:
        bar = _stroke(node, data)
        if bar:
            yield bar, True
            return
    fill = node.get("Fill", "").lower()
    if fill == "transparent" or (len(fill) == 9 and fill.startswith("#00")):
        return
    solid = (fill in _BLACK and "Stroke" not in node.attrib
             and not any(e.tag.endswith((".Fill", ".Stroke")) for e in node))
    if data.count("M") == 1:
        rect = _rectangle(data)
        if rect:
            yield rect, solid
        return
    # Within one Path an overlapping figure may be a hole (even-odd fill).
    # Only accept disjoint rectangles here. Overdraw in separate Paths is OK.
    if data.count("M") > 256 or not re.fullmatch(r"[-+0-9.eE,\sMLHVzZ]+", data):
        return
    figures = []
    for segment in data.split("M")[1:]:
        box = _rectangle("M" + segment)
        if not box or any(_intersection(box, other) for other in figures):
            return
        figures.append(box)
    for box in figures:
        yield box, solid


def _intersection(a, b):
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    if left < right and top < bottom:
        return left, top, right, bottom
    return None


def _project(box, matrix):
    # Diagonal and anti-diagonal matrices keep axis aligned rectangles rectangular.
    a, b, c, d, tx, ty = matrix
    x0, y0, x1, y1 = box
    x, y = a*x0 + c*y0 + tx, b*x0 + d*y0 + ty
    u, v = a*x1 + c*y1 + tx, b*x1 + d*y1 + ty
    return min(x, u), min(y, v), max(x, u), max(y, v)


def _visible_state(node, matrix, clip):
    from .mdparse import _compose_affine, _extract_elem_render_transform

    if ("OpacityMask" in node.attrib or float(node.get("Opacity", "1")) != 1
            or any(e.tag.endswith((".OpacityMask", ".Opacity")) for e in node)):
        return None
    present, local = _extract_elem_render_transform(node)
    if present:
        if not local:
            return None
        matrix = _compose_affine(local, matrix)
        a, b, c, d, _, _ = matrix
        if not ((a and d and not b and not c) or (b and c and not a and not d)):
            return None
        if any(not -1e6 <= value <= 1e6 for value in matrix):
            return None
    if "Clip" in node.attrib or any(e.tag.endswith(".Clip") for e in node):
        bounds = _rectangle(_geometry(node, "Clip"))
        if bounds is None:
            return None
        clip = _intersection(clip, _project(bounds, matrix))
        if not clip:
            return None
    return matrix, clip


def _paint(root):
    namespace, _, name = root.tag.rpartition("}")
    if name != "FixedPage" or namespace not in ("", "{http://schemas.microsoft.com/xps/2005/06",
                                                "{http://schemas.openxps.org/oxps/v1.0"):
        return
    prefix = namespace + "}" if namespace else ""
    width, height = float(root.get("Width", "0")), float(root.get("Height", "0"))
    if not (0 < width <= 100000 and 0 < height <= 100000):
        return
    stack = [(root, (1, 0, 0, 1, 0, 0), (0, 0, width, height))]
    while stack:
        node, matrix, clip = stack.pop()
        if node.tag not in (root.tag, prefix + "Canvas", prefix + "Path"):
            continue
        state = _visible_state(node, matrix, clip)
        if not state:
            continue
        matrix, clip = state
        if node.tag != prefix + "Path":
            # Do not traverse resources, brushes, thumbnails or alternate content.
            stack.extend((child, matrix, clip) for child in reversed(node))
            continue
        for shape, solid in _shapes(node):
            box = _project(shape, matrix)
            visible = _intersection(box, clip)
            if not visible:
                continue
            # Cropping the height of vertical bars leaves the encoded widths intact.
            intact = ((box[3] - box[1] >= 15 and visible[::2] == box[::2])
                      or (box[2] - box[0] >= 15 and visible[1::2] == box[1::2]))
            yield visible, solid and intact


def _bar_axis(width, height):
    short, long = sorted((width, height))
    if long >= 15 and .15 <= short <= 14 and long >= 2 * short:
        return "x" if width < height else "y"
    return None


def _groups(root):
    groups = defaultdict(list)
    covers = []
    for i, (box, solid) in enumerate(_paint(root)):
        if i >= _MAX_PAINT:
            raise ValueError("too many shapes")
        left, top, right, bottom = box
        axis = _bar_axis(right - left, bottom - top) if solid else None
        if axis is None:
            covers.append((i, box))
            continue
        if axis == "y":
            left, top, right, bottom = top, left, bottom, right
        groups[axis, top, bottom].append((left, right, i))
    for (axis, low, high), bars in groups.items():
        if not _MIN_BARS <= len(bars) <= 1600:
            continue
        for part in _separate(sorted(bars)):
            if len(part) < _MIN_BARS:
                continue
            first = min(index for _, _, index in part)
            start, end = part[0][0], max(span[1] for span in part)
            area = (start, low, end, high) if axis == "x" else (low, start, high, end)
            if any(index > first and _intersection(area, bounds) for index, bounds in covers):
                continue
            yield axis, [(left, right) for left, right, _ in part]


def _separate(bars):
    # A run of wide whitespace may separate two symbols on the same scanline.
    start = 0
    edge = bars[0][0]
    for index, (left, right, _) in enumerate(bars):
        if left - edge >= 8 and left - edge > 5 * min(b - a for a, b, _ in bars[max(0, index-10):index]):
            yield bars[start:index]
            start = index
        edge = max(edge, right)
    yield bars[start:]


def _union(intervals):
    # Several drivers paint a wide bar as overlapping, progressively narrower bars.
    spans = []
    for left, right in sorted(intervals):
        if spans and left <= spans[-1][1]:
            spans[-1] = spans[-1][0], max(right, spans[-1][1])
        else:
            spans.append((left, right))
    return spans


def _read_band(spans):
    import zxingcpp

    start = spans[0][0]
    width = spans[-1][1] - start
    if not 30 <= width <= 2000:
        return {}
    votes = Counter()
    for scale in (3, 5, 8):
        stride = 160 + round(width * scale)
        row = bytearray(b"\xff" * stride)
        for left, right in spans:
            a = 80 + round((left - start) * scale)
            b = 80 + round((right - start) * scale)
            row[a:b] = bytes(b - a)
        strip = memoryview(bytes(row) * 40).cast("B", shape=[40, stride])
        results = zxingcpp.read_barcodes(strip, formats=zxingcpp.BarcodeFormat.Code128,
                                        try_downscale=False, try_rotate=False, try_invert=False,
                                        return_errors=False)
        votes.update({r.text for r in results if r.valid})
    return votes


class Scan(NamedTuple):
    confirmed: tuple[str, ...] = ()
    uncertain: tuple[str, ...] = ()
    matching_pair: bool = False
    failed: bool = False


def scan(xml):
    """Use short local scanlines only, without starting OCR or a preview worker."""
    if not xml or len(xml) > 16 * 1024 * 1024:
        return Scan()
    probe = xml.replace(b"\x00", b"") if b"\x00" in xml[:8] else xml
    if b"Path" not in probe or b"<!DOCTYPE" in probe or b"<!ENTITY" in probe or probe.count(b"<") > 30000:
        return Scan()
    found, weak, axes = [], [], set()
    complete = True
    try:
        root = ET.fromstring(xml)
        for i, (axis, group) in enumerate(_groups(root)):
            if i >= _MAX_BANDS:
                return Scan(failed=True)
            spans = _union(group)
            votes = _read_band(spans) if _MIN_BARS <= len(spans) <= _MAX_BARS else {}
            if not votes:
                complete = False
                continue
            for text, count in votes.items():
                if count >= 2:
                    found.append(text)
                    axes.add(axis)
                else:
                    weak.append(text)
    except (ET.ParseError, ValueError, TypeError, OverflowError, RuntimeError, ImportError):
        return Scan(failed=True)
    # Repeated paint at one position or several scales are not independent codes.
    pair = complete and not weak and len(axes) == 2 and len(set(found)) == 1
    return Scan(tuple(found), tuple(weak), pair)
