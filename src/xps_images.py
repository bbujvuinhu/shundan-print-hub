"""Resolve rectangular XPS image placements before any local reader sees pixels."""
from collections import defaultdict
import io
import math
from typing import NamedTuple
from xml.etree import ElementTree as ET

from PIL import Image

from .vector_barcodes import _geometry, _intersection, _project, _rectangle, _visible_state

_FULL = (0., 0., 1., 1.)


def _box(value):
    if not value:
        return None
    try:
        x, y, w, h = map(float, value.replace(",", " ").split())
    except ValueError:
        return None
    if w <= 0 or h <= 0 or not all(map(math.isfinite, (x, y, w, h))):
        return None
    return x, y, x + w, y + h


class Window(NamedTuple):
    viewbox: tuple | None
    portion: tuple = _FULL


def _local_clip(matrix, clip):
    a, b, c, d, tx, ty = matrix
    if a and d:
        return _project(clip, (1 / a, 0., 0., 1 / d, -tx / a, -ty / d))
    return _project(clip, (0., 1 / c, 1 / b, 0., -ty / b, -tx / c))


def _window(brush, matrix, clip):
    if float(brush.get("Opacity", 1)) <= 0:
        return None
    source = _box(brush.get("Viewbox"))
    viewport = _box(brush.get("Viewport"))
    if (not viewport or any(key in brush.attrib for key in ("Transform", "RelativeTransform"))
            or brush.get("TileMode", "None") != "None" or len(brush)):
        return Window(source)
    cut = _intersection(_local_clip(matrix, clip), viewport)
    if not cut:
        return None
    x, y, right, bottom = viewport
    w, h = right-x, bottom-y
    l, t, r, b = cut
    return Window(source, ((l-x)/w, (t-y)/h, (r-x)/w, (b-y)/h))


def _scope(node, inherited, load):
    """Image resource keys are scoped to the canvas which declares them."""
    resources = next((x for x in node if x.tag.endswith(".Resources")), None)
    if resources is None:
        return inherited
    scope = inherited.copy()
    for entries in resources:
        ref = entries.get("Source", "")
        if ref:
            entries = load(ref)
            if entries is None:
                continue
        for entry in entries:
            key = next((v for attr, v in entry.attrib.items() if attr.rsplit("}", 1)[-1] == "Key"), "")
            if key:
                scope[key] = (ref, entry)
    return scope


def placements(xml, read_dictionary, *, overpainted=None):
    """Map only painted brushes to windows, with sources relative to their owner."""
    result = defaultdict(list)
    # A later fill or glyph can cover a printed quantity without modifying the
    # embedded image. Track only small, bounded merchandise strips, in paint order.
    strips = []
    dictionaries = {}
    remaining = 32 * 1024 * 1024

    def load(ref):
        nonlocal remaining
        if ref not in dictionaries:
            if len(dictionaries) >= 32 or remaining <= 0:
                return None
            raw = read_dictionary(ref)
            remaining -= len(raw) if raw else 0
            dictionaries[ref] = ET.fromstring(raw) if raw and remaining >= 0 else None
        return dictionaries[ref]

    def paint(ref, brush, matrix, clip):
        src = brush.get("ImageSource", "").strip()
        if not src or brush.tag.rsplit("}", 1)[-1] != "ImageBrush":
            return
        window = _window(brush, matrix, clip)
        if window:
            view = _box(brush.get("Viewport"))
            if overpainted is not None and view:
                area = _intersection(_project(view, matrix), clip)
                if area and .4*height <= area[1] <= .84*height and area[3]-area[1] <= .25*height:
                    if len(strips) < 32:
                        strips.append((area, (ref, src)))
                    else:
                        overpainted.add((ref, src))
            windows = result[ref, src]
            if len(windows) <= 32 and window not in windows:
                windows.append(window)

    def cover(area):
        if area:
            overpainted.update(key for rect, key in strips if _intersection(rect, area))

    try:
        root = ET.fromstring(xml)
        width = float(root.get("Width", 0))
        height = float(root.get("Height", 0))
        if not (0 < width <= 100000 and 0 < height <= 100000):
            return {}
        stack = [(root, (1, 0, 0, 1, 0, 0), (0., 0., width, height), {})]
        while stack:
            node, matrix, clip, scope = stack.pop()
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "ImageBrush":
                paint("", node, matrix, clip)
                continue
            if tag == "Glyphs" and strips:
                state = _visible_state(node, matrix, clip)
                if not state:
                    continue
                matrix, clip = state
                try:
                    x, y = float(node.get("OriginX", 0)), float(node.get("OriginY", 0))
                    size = float(node.get("FontRenderingEmSize", 0))
                except ValueError:
                    cover(clip)
                    continue
                n = max(len(node.get("UnicodeString", "")), node.get("Indices", "").count(";")+1)
                glyph = (x, y-size, x+n*size, y+size*.2)
                cover(_intersection(_project(glyph, matrix), clip) if size > 0 else clip)
                continue
            if tag not in ("FixedPage", "Canvas", "Path", "Path.Fill", "Path.Stroke"):
                continue
            state = _visible_state(node, matrix, clip)
            if not state:
                continue
            matrix, clip = state
            if tag in ("FixedPage", "Canvas"):
                scope = _scope(node, scope, load)
            if tag == "Path":
                bounds = _rectangle(_geometry(node, "Data"))
                if bounds:
                    clip = _intersection(clip, _project(bounds, matrix))
                    if not clip:
                        continue
                    if strips:
                        fill = node.get("Fill", "").lower()
                        visible = (fill and fill != "transparent"
                                   and not (len(fill) == 9 and fill.startswith("#00")))
                        if visible or any(child.tag.endswith(".Fill") for child in node):
                            cover(clip)
                for key in ("Fill", "Stroke"):
                    value = node.get(key, "").strip()
                    if value.startswith("{StaticResource ") and value.endswith("}"):
                        resource = scope.get(value[16:-1].strip())
                        if resource:
                            paint(*resource, matrix, clip)
            stack.extend((child, matrix, clip, scope) for child in reversed(node))
        return result
    except (ET.ParseError, ValueError, OverflowError, ZeroDivisionError):
        return {}


def _pixels(window, im):
    w, h = im.size
    if window.viewbox:
        # ECMA-388, ImageBrush. Viewbox is in 1/96 inch, not in source pixels.
        dx, dy = im.info.get("dpi", (96, 96))
        dx, dy = (dx or 96) / 96, (dy or 96) / 96
        x, y, r, b = window.viewbox
        x, y, r, b = x*dx, y*dy, r*dx, b*dy
    else:
        x, y, r, b = 0, 0, w, h
    a, t, c, d = window.portion
    return _intersection((0, 0, w, h), (round(x+(r-x)*a), round(y+(b-y)*t),
                                         round(x+(r-x)*c), round(y+(b-y)*d)))


def visible_images(raw, windows):
    """Never re-encode the whole original. Work only on local cropped copies."""
    if not windows or Window(None) in windows:
        return [raw]
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width*im.height > 16_000_000 or max(im.size)>10000:
                return [raw]  # existing image size and error handling
            boxes = list(dict.fromkeys(box for w in windows if (box := _pixels(w, im))))
            if (0, 0, im.width, im.height) in boxes:
                return [raw]
            if len(boxes) > 32 or sum((r-l)*(b-t) for l,t,r,b in boxes) > 16_000_000:
                return []
            result = []
            for rect in boxes:
                part = im.crop(rect)
                buffer = io.BytesIO()
                part.convert("RGBA" if "A" in part.getbands() or "transparency" in im.info else "RGB").save(buffer, "PNG")
                result.append(buffer.getvalue())
            return result
    except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
        return [raw]  # retain diagnostics for unsupported image formats
