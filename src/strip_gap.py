"""Local-only cross-check of a narrow horizontal void inside an isolated XPS caption.

The first read must already have every product character and digit. A damaged
heading can prevent classification. Never repair an actual product or a count.
"""
from dataclasses import dataclass
from hashlib import sha256
import re

from PIL import ImageChops

from . import goods_review, xps_profile as profiles
from .label_rows import summary_issue


@dataclass(frozen=True)
class Gap:
    # Safe to associate with a redacted page. No picture or unclassified text.
    position: tuple
    placement: tuple
    size: tuple
    pixels: bytes  # digest of grayscale bytes
    body: str  # digest of the original line after the two-character heading
    headings: tuple
    start: int
    end: int


def _interruption(gray):
    """One or two completely blank scanlines through several separate strokes."""
    width, height = gray.size
    if not (36 <= height <= 210 and 120 <= width <= 1600 and 2.5 <= width/height <= 14
            and width*height <= 250000):
        return None
    pixels = gray.tobytes()
    ink = gray.point([int(i < 150) for i in range(256)]).tobytes()
    dense = [y for y in range(height) if ink[y*width:(y+1)*width].count(1) >= width/40]
    if not dense:
        return None
    top, last = dense[0], dense[-1]
    if not 22 <= last-top+1 <= 144:
        return None
    blanks = [y for y in range(top+1, last) if min(pixels[y*width:(y+1)*width]) >= 250]
    if not 1 <= len(blanks) <= 2 or blanks[-1]-blanks[0]+1 != len(blanks):
        return None
    start, end = blanks[0], blanks[-1]+1
    if not .31 <= ((start+end-1)/2-top)/(last-top) <= .69:
        return None
    above, below = ink[(start-1)*width:start*width], ink[end*width:(end+1)*width]
    common = [i for i in range(width) if above[i] and below[i]]
    if (len(common) < max(16, width * .04)
            or len({i*12//width for i in common}) < 5):
        return None
    return start, end


def locate(im, placement, word, mark, known):
    if (word.role != "未分类" or word.text != "已遮盖" or not .95 <= mark.score <= 1
            or not 16 <= mark.height <= 150 or mark.width < 9*len(mark.text)
            or min(mark.x, mark.y) < 1 or mark.x+mark.width >= im.width
            or mark.y+mark.height >= im.height or im.width*im.height > 250000):
        return None
    text = profiles.compact(mark.text)
    if (not re.fullmatch(r"[品商货内物][一-龥]:[一-龥]{2,8}\([一-龥a-zA-Z]{1,8}\)计[1-9][0-9]{0,2}[件双套]", text)
            or goods_review.PRIVATE.search(text) or goods_review.contains_private(text, known)):
        return None
    # Only identify possible keys to look up, never substitute the heading in the line.
    headings = tuple(h for h in ("品目:", "品名:", "商品:", "内装:", "货品:", "物品:") if h[0] == text[0])
    if not headings or text[:3] in headings:
        return None
    gray = im.convert("L")
    seam = _interruption(gray)
    if not seam or not mark.y+mark.height*.25 <= seam[0] < seam[1] <= mark.y+mark.height*.75:
        return None
    return Gap(word.box, tuple(round(z, 2) for z in placement), gray.size,
               sha256(gray.tobytes()).digest(), profiles.digest(text[2:]), headings, *seam)


def _original(rec, gap):
    from .mdparse import read_file_shared, load_xps_pages_with_parts
    from .image_xps import extract_page_images_with_names, _open_image_safe
    raw = read_file_shared(rec.source_path)
    if sha256(raw).hexdigest() != rec.file_sha256:
        return None
    _, part, xml = load_xps_pages_with_parts(raw, only_page=rec.page_index)[0]
    parts = extract_page_images_with_names(raw, part, xml)
    if len(parts) != 1 or parts.overpainted:
        return None
    im, _ = _open_image_safe(parts[0][1])
    if im is None or im.size != gap.size:
        return None
    gray = im.convert("L")
    if sha256(gray.tobytes()).digest() != gap.pixels:
        return None
    return gray


def _reads(gray, start, end):
    """Compare removing empty rows with keeping only shared vertical ink."""
    from .ocr_engine import get_default_ocr_manager
    w, h = gray.size
    shortened = gray.copy()
    shortened.paste(gray.crop((0,end,w,h)), (0,start))
    shortened.paste(255,(0,h-end+start,w,h))
    common = ImageChops.lighter(gray.crop((0,start-1,w,start)), gray.crop((0,end,w,end+1)))
    shared = gray.copy()
    for y in range(start, end):
        shared.paste(common,(0,y))
    if shared.tobytes() == shortened.tobytes():
        return ""
    got = []
    for im in (shortened, shared):
        result = get_default_ocr_manager().recognize_pil(
            im.convert("RGB"), max_side_len=1600, allow_winrt_fallback=False, verbatim=True)
        if not result.ok or len(result.items) != 1 or not .99 <= result.items[0].score <= 1:
            return ""
        got.append(profiles.compact(result.items[0].text))
    return got[0] if got[0] == got[1] else ""


def recover(db, rec, page):
    gap = getattr(page, "ink_gap", None)
    words = [w for w in page.words if w.source == "CPU"]
    if (not gap or rec.items or page.note or page.crop or page.source != "XPS" or len(words) != 1
            or words[0].box != gap.position or words[0].text != "已遮盖"
            or words[0].role != "未分类"
            or any(w.role == "商品/数量" for w in page.words)):
        return None
    word = words[0]
    matches = []
    with db.batch_transaction(read_only=True) as c:
        for heading in gap.headings:
            key = profiles.slot_key(page, rec, gap.placement, word, heading, "计")
            band = profiles.lookup(c, key)
            if band and band.placement == gap.placement and band.target(word, gap.placement):
                matches.append((key, heading, band))
    if len(matches) != 1:
        return None
    key, heading, band = matches[0]
    image = _original(rec, gap)
    if image is None:
        return None
    text = _reads(image, gap.start, gap.end)
    line = profiles.strict_row(text)
    if (not line or not text.startswith(heading) or profiles.digest(text[2:]) != gap.body
            or goods_review.contains_private(text, (rec.recipient, rec.tracking_no,
                                                    rec.privacy_phone, rec.address, rec.shop_name))):
        return None
    from .models import ProductItem
    item = ProductItem(name=line["name"], specification=line["spec"], quantity=int(line["qty"]),
                       unit=line["unit"], text=text)
    if summary_issue(page, [item]):
        return None
    return item, profiles.Evidence(key, band, "", local=True)
