"""Local XPS layout evidence. A plan can only crop and rescale the current product strip.

The store never contains a label, a crop or the answer to a previous order.
A plan is usable after two different shipments with different printed contents.
"""
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
import json
import re
from math import floor, ceil
import time
import unicodedata

from PIL import Image

from . import goods_review, reading_memory
from .label_rows import summary_issue
from .ocr_engine import get_default_ocr_manager


PREFIX = "xps_band/1/"
VALID_FOR = 90 * 86400


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def compact(value):
    return "".join(unicodedata.normalize("NFKC", value).split())


def valid(plan):
    return (type(plan) in (list, tuple) and len(plan) == 3 and all(type(v) is int for v in plan)
            and 156 <= plan[0] < plan[1] <= 904 and 20 <= plan[1]-plan[0] <= 198
            and plan[2] in (2, 3))


def covers(plan, word):
    return valid(plan) and 3 <= word.box[1]-plan[0] <= 30 and 3 <= plan[1]-word.box[3] <= 30


@dataclass(frozen=True)
class Band:
    """Store the verified margins, not a rigid clipping rectangle."""
    frame: tuple
    margins: tuple
    placement: tuple = ()

    def __post_init__(self):
        if (not valid(self.frame) or len(self.margins) != 2
                or (self.placement and (len(self.placement) != 4 or not all(
                    type(v) in (float,int) and 0 <= v <= 1001 for v in self.placement)))
                or any(type(v) is not int or not 6 <= v <= 24 for v in self.margins)
                or not 8 <= self.frame[1]-self.frame[0]-sum(self.margins) <= 150):
            raise ValueError("版式取字区无效")

    @classmethod
    def observe(cls, plan, word, placement=()):
        return cls(tuple(plan), (word.box[1]-plan[0], plan[1]-word.box[3]), placement)

    @classmethod
    def for_training(cls, plan, word, placement):
        """Calibrate whitespace to the local character height before the first reread."""
        proposed = cls.observe(plan, word, placement)
        # Detector boxes near the edge can split through a character. Constrain
        # the margins to 1/3 .. 1/2 of the ink height, within the original
        # 6..24 limits. Never change the network image or magnification.
        a, b = word.box[1], word.box[3]
        lo = min(24, max(6, ceil((b-a)/3)))
        hi = min(24, max(lo, ceil((b-a)/2)))
        top, bottom = (min(hi, max(lo, pad)) for pad in proposed.margins)
        return cls.observe((a-top, b+bottom, plan[2]), word, placement)

    @property
    def ink(self):
        return self.frame[0]+self.margins[0], self.frame[1]-self.margins[1]

    def target(self, word, placement=()):
        a, b, scale = self.frame
        # A change of font can move the ink inside an unchanged bitmap slot.
        # Both training samples must have used exactly this short strip.
        tolerance = 6
        if (self.placement and self.placement == placement and 0 < placement[3] <= 160
                and .99 <= word.score <= 1 and placement[1] <= word.box[1]
                and word.box[3] <= placement[1]+placement[3]):
            tolerance = 12
        top, bottom = word.box[1]-self.margins[0], word.box[3]+self.margins[1]
        adjusted = (top, bottom, scale)
        if max(abs(a-top), abs(b-bottom)) <= tolerance and covers(adjusted, word):
            return adjusted
        return None


# Local-only templates may read more household goods and printed units. Do not
# broaden the independent eligibility rules for sending a product picture.
_LOCAL_ROW = re.compile(
    r"(?:商品名称|商品明细|商品|货品|品名|品目|内装|物品)[:：](?P<name>[一-龥]{2,8})"
    r"[（(](?P<spec>[一-龥a-zA-Z]{1,8})[）)](?P<marker>计)(?P<qty>[1-9][0-9]{0,2})(?P<unit>件|双|套)")
_HOUSEHOLD = frozenset("""
    衬衫 短袖 运动衫 针织衫 毛衫 连衣裙 秋裤 围巾 丝巾 领带
    书包 箱包 钱包 手提包 电脑包 腰包 袜子 挎包 行李箱 旅行箱 文具盒 文具 铅笔 彩笔 笔记本
    毛巾 浴巾 餐巾 面巾 方巾 抹布 湿巾 纸抽 餐具 筷子 勺子 锅铲 厨刀 菜刀 水果刀
    茶具 水杯 砧板 炒锅 蒸锅 砂锅 餐垫 餐桌布 被罩 枕套 床罩 床垫 靠垫 收纳篮
""".split())


# Common concrete noun endings are a hint only inside an already proven shop
# layout. They never qualify a crop for the network or create training data.
_STOCK_ENDINGS = frozenset(
    "器机具架板剂球垫带车服仪盒饰刀片袋台管盘镜包箱夹椅罩灯桌纸裤棒笔"
    "衣帽布柜盖巾裙针筒鼓绳锅杆环刷轮床炉锯瓶杯鞋壳网链拍书贴罐勺盆旗"
    "膏壶盔篮膜圈凳笛毯钉芯胎桶叉铲杖框尺铃钩篷漆钟钻屏枕扇偶钳锁")
_NOT_STOCK = re.compile(
    r"赠|促销|广告|奖|宣传|派发|折扣|满减|卡券|返现|佣金|优惠|活动|"
    r"说明|样品|样例|测试|客服|会员|票据|退[件货款]|售后|作废|取消|快递|"
    r"装箱|箱内|包装|运费|统计|待补|未知|备注|补发|无效|填写|地址|姓名|分拣")
_VARIANT = re.compile(
    r"(?:(?:(?:[深浅淡亮米奶暖冷藏酒橘朱宝天湖草墨炭碳银玫裸鹅明纯乳雪雾军豆]|象牙|宝石|玫瑰)?"
    r"[白黑灰红蓝黄绿青紫橙粉棕褐金银杏咖驼橘]|原木|卡其|咖啡|焦糖|香槟)色?|本色|彩色|"
    r"透明|均码|XS|S|M|L|X{1,3}L)")


def local_row(text, *, scoped=False):
    """Only a literal product name, a specification, a count and its explicit unit."""
    m = _LOCAL_ROW.fullmatch(text)
    if not m or goods_review.PRIVATE.search(text):
        return None
    if not (goods_review.CATEGORY.search(m["name"]) or m["name"] in _HOUSEHOLD):
        if (not scoped or m["name"][-1] not in _STOCK_ENDINGS or not _VARIANT.fullmatch(m["spec"])
                or _NOT_STOCK.search(text) or not text.startswith(("品目", "品名", "货品", "商品"))):
            return None
        from .mdparse import _is_non_product_line
        if _is_non_product_line(text):
            return None
    if re.search(r"合计|小计|件数|总计|分配|促销|优惠|装箱|满减|数量|待补|地址|备注|赠品|附送|客服|统计|各|[和与及]", text):
        return None
    return m


def strict_row(text):
    row = local_row(text)
    if row and _VARIANT.fullmatch(row["spec"]) and not _NOT_STOCK.search(text):
        return row
    return None


def caption(page):
    if getattr(page, "local_only", False):
        return local_row(page.visible, scoped=getattr(page, "slot_only", False))
    return goods_review.match_line(page.visible)


def product(page):
    if getattr(page, "local_only", False):
        from .models import ProductItem
        m = caption(page)
        return ProductItem(name=m["name"], specification=m["spec"], quantity=int(m["qty"]),
                           unit=m["unit"], text=page.visible)
    return goods_review.validate(page.visible, page.visible)


def layout(page, rec):
    """Keep shops, sizes, strip placement, header anchors and printed syntax separate."""
    strip = getattr(page, "product_strip", None)
    if not strip:
        return ""
    parsed = caption(page)
    if not parsed:
        return ""
    prefix = parsed.string[:parsed.start("name")]
    return slot_key(page, rec, strip[1], page.goods()[0], prefix, parsed["marker"])


def slot_key(page, rec, placement, word, prefix, marker):
    if (not page.merchant or page.source != "XPS" or not page.anchors
            or any(v.strip() in {"", "未知店铺", "默认店铺", "未知平台", "无店铺", "未提供", "未识别"}
                   for v in (rec.shop_name, rec.shop_platform))):
        return ""
    x, y, width, height = placement
    # A printer can move a strip by a dot without changing the form. Only the
    # key uses a coarse vertical zone. Band.target still checks the actual ink.
    region = (x, round(y/100), width, height)
    return digest([page.shape, page.merchant, region, round(word.box[0]/20),
                   compact(prefix), compact(marker)])


def has_examples(db):
    try:
        with db.batch_transaction(read_only=True) as c:
            return bool(c.execute("SELECT 1 FROM read_preference WHERE k GLOB ? LIMIT 1",
                                  (PREFIX+"*",)).fetchone())
    except Exception:
        return False


def available_count(db):
    """Count usable profiles on demand, using the same expiry and evidence rules as reading."""
    with db.batch_transaction(read_only=True) as c:
        if not reading_memory.enabled(c):
            return None
        keys = c.execute("SELECT DISTINCT substr(k,?,?) FROM read_preference WHERE k GLOB ?",
                         (len(PREFIX)+1, len(digest("")), PREFIX+"*")).fetchall()
        return sum(lookup(c, key) is not None for (key,) in keys if re.fullmatch("[0-9a-f]{64}", key))


def forget(c, pid):
    start = len(PREFIX + digest("") + "/") + 1
    c.execute("DELETE FROM read_preference WHERE k GLOB ? AND substr(k,?)=?",
              (PREFIX+"*", start, pid))


def forget_all(db):
    with db.batch_transaction() as c:
        c.execute("DELETE FROM read_preference WHERE k GLOB ?", (PREFIX+"*",))


def lookup(c, key):
    if not key or not reading_memory.enabled(c):
        return None
    prefix = PREFIX + key + "/"
    now = int(time.time())
    seen_numbers, seen_rows, options = set(), set(), []
    for (raw,) in c.execute("""
            SELECT r.v FROM read_preference r JOIN pages p ON p.page_id=substr(r.k,?)
            WHERE r.k GLOB ? AND coalesce(p.manual_overrides_json,'') IN ('','{}')
            ORDER BY r.rowid DESC LIMIT 24""", (len(prefix)+1, prefix+"*")):
        try:
            data = json.loads(raw)
            plan, number, row = data["plan"], data["number"], data["row"]
            plan = Band(tuple(plan["frame"]), tuple(plan["margins"]), tuple(plan.get("placement", ())))
            if (not 0 <= now-data["time"] <= VALID_FOR
                    or number in seen_numbers or row in seen_rows
                    or not all(type(t) is str and len(t)==64 for t in (number, row))):
                continue
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        seen_numbers.add(number)
        seen_rows.add(row)
        options.append(plan)
        if len(options) == 3:
            break
    if len(options) < 2:
        return None
    # Compare actual ink positions. Suggestions with different whitespace
    # must neither hide a moved caption nor split one stable layout.
    a, b = zip(*(p.ink for p in options))
    if max(a)-min(a)>12 or max(b)-min(b)>12:
        return None
    # Use a plan that has actually passed a read. Never synthesize one from
    # the largest crop of one shipment and the zoom factor of another.
    best = options[0]
    matching = [p for p in options if p.placement == best.placement]
    if len(matching) < 2:
        return replace(best, placement=())
    # Prefer the least expensive proven scale on this slot, newest on ties.
    return min(matching, key=lambda p: p.frame[2])


@dataclass(frozen=True)
class Evidence:
    key: str
    plan: Band
    row: str
    local: bool = False

    def current(self, c):
        return not self.local or lookup(c, self.key) == self.plan

    def remember(self, c, rec):
        if not self.key or self.local or not reading_memory.enabled(c):
            return
        prefix = PREFIX + self.key + "/"
        body = dict(plan=dict(frame=self.plan.frame, margins=self.plan.margins, placement=self.plan.placement),
                    row=self.row, number=digest(rec.tracking_no.upper()),
                    time=int(time.time()))
        # Keep this small. Repeated copies may not crowd out independent observations.
        for (raw,) in c.execute("SELECT v FROM read_preference WHERE k GLOB ?", (prefix+"*",)):
            try:
                old = json.loads(raw)
                if (0 <= body["time"]-old["time"] <= VALID_FOR and
                        (old["number"] == body["number"] or old["row"] == self.row)):
                    return
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
        c.execute("INSERT OR REPLACE INTO read_preference(k,v) VALUES(?,?)",
                  (prefix+rec.page_id, json.dumps(body, separators=(",", ":"))))
        for pattern, limit in ((prefix+"*", 12), (PREFIX+"*", 1024)):
            c.execute("""DELETE FROM read_preference WHERE rowid IN (
                SELECT rowid FROM read_preference WHERE k GLOB ? ORDER BY rowid DESC LIMIT -1 OFFSET ?)""",
                      (pattern, limit))


def pair(boxes, known=()):
    """Local-only case: merchandise caption and its printed count are separate OCR boxes."""
    if len(boxes) != 2:
        return ""
    a, b = sorted(boxes, key=lambda x: x.x)
    h = min(a.height, b.height)
    if (not 16 <= h <= 280 or not .97 <= min(a.score,b.score) <= max(a.score,b.score) <= 1
            or abs(a.y-b.y) > h*.16 or max(a.height,b.height) > 1.22*h
            or not 0 <= b.x-a.x-a.width <= 2*h):
        return ""
    head, tail = compact(a.text), compact(b.text)
    line = head+tail
    if (re.fullmatch(r"(?:计|共)[1-9][0-9]{0,2}件", tail)
            and not goods_review.contains_private(line, known) and goods_review.match_line(line)):
        return line
    return ""


def overlap_hint(boxes, known=()):
    """A possible overlap identifies a retry only. Its text cannot authorize a write."""
    if len(boxes) != 2:
        return ""
    a, b = sorted(boxes, key=lambda w: w.x)
    h = min(a.height, b.height)
    if (not 16 <= h <= 160 or not .99 <= a.score <= 1 or not .95 <= b.score <= 1
            or not .20*h <= a.x+a.width-b.x <= .55*h or abs(a.y-b.y) > .12*h
            or max(a.height, b.height) > 1.15*h):
        return ""
    start = "".join(a.text.split())
    tail = re.fullmatch(r"[一-龥](\([一-龥A-Za-z]{1,8}\)计[1-9][0-9]{0,2}件)", compact(b.text))
    if not tail or goods_review.contains_private(a.text+b.text, known):
        return ""
    text = start+tail[1]
    if (not goods_review.match_line(text) or not local_row(text)
            or goods_review.PRIVATE.search(compact(a.text+b.text)) or not overlap([a,b], text)):
        return ""
    return text


def recover_overlap(strip, expected, scale, *, scoped=False):
    """Two different reads must independently give the entire exact row."""
    if not local_row(expected, scoped=scoped) or scale not in (2,3):
        return False
    used = set()
    # In a known slot the first OCR already returned a strong, continuous line.
    # Excessive enlargement can split a complete count into separate boxes.
    first, second = (1.25, 1.5) if scoped else (2, 2.5 if scale == 2 else 3)
    for factor, method in ((first, Image.Resampling.BICUBIC), (second, Image.Resampling.LANCZOS)):
        factor = min(factor, 1600/strip.width, 360/strip.height)
        size = (round(strip.width*factor), round(strip.height*factor))
        if size in used or size[0] <= strip.width or size[1] <= strip.height:
            return False
        used.add(size)
        evidence = get_default_ocr_manager().recognize_pil(
            strip.resize(size, method), max_side_len=1600,
            allow_winrt_fallback=False, verbatim=True)
        if not evidence.ok:
            return False
        words = evidence.items
        if len(words) == 1:
            if not .99 <= words[0].score <= 1 or compact(words[0].text) != compact(expected):
                return False
        elif scoped or not aligned(words, expected):
            return False
    return True


def contents_row(strip, hints, glyphs, rec):
    """An isolated contents tile with no conflicting text, read three times locally."""
    from .mdparse import has_detail_notice, _is_non_product_line
    from .models import ProductItem
    from .product_evidence import count_literal
    from .label_rows import needs_summary_check
    image, result = strip
    if (len(hints.image_boxes) != 1 or len(result.items) != 1 or not glyphs or rec.items
            or rec.manual_verified or rec.erp_product or rec.quantity_issue
            or image.width*image.height > 3000000 or not hints.page_height):
        return None
    tile, word = hints.image_boxes[0], result.items[0]
    h = hints.page_height
    if (not .48*h <= tile.y < .70*h or not 0 < tile.h <= .16*h or tile.y+tile.h > .84*h
            or tile.x < 0 or tile.x+tile.w > hints.page_width+.01
            or not .99 <= word.score <= 1 or not 16 <= word.height <= 160
            or min(word.x, word.y) < 1 or word.x+word.width >= image.width
            or word.y+word.height >= image.height):
        return None
    line = word.text
    row = local_row(line)
    if (not row or not line.startswith(("内装", "物品")) or not count_literal(line)
            or _is_non_product_line(line, tracking_no=rec.tracking_no, recipient=rec.recipient,
                                    address=rec.address, privacy_phone=rec.privacy_phone)
            or goods_review.contains_private(line, (rec.tracking_no,rec.recipient,rec.address,
                                                     rec.privacy_phone,rec.shop_name))):
        return None
    other = [g.text for g in glyphs]
    if (has_detail_notice(other) or needs_summary_check(other)
            or any(tile.y-3 <= g.y <= tile.y+tile.h+3 for g in glyphs)
            or re.search(r"商品|内装|货品|品[名目]|物品|数量|件数|明细|[0-9][件双套]|[×*][0-9]",
                         compact("".join(other)))):
        return None
    if not recover_overlap(image.convert("RGB"), line, 2):
        return None
    return ProductItem(name=row["name"], specification=row["spec"], quantity=int(row["qty"]),
                       unit=row["unit"], text=line)


def for_profile(page):
    """Use a private projection, never expose joined text as a network-eligible crop."""
    from copy import copy
    if page.crop or len(page.goods()) != 1:
        return page
    extra = getattr(page, "local_band", None)
    if extra:
        word, pixels, region = extra
        if page.goods()[0] != word or not local_row(word.text, scoped=True):
            return page
        out = copy(page)
        out.slot_only = not local_row(word.text)
        out.visible = word.text
        out.local_only = True
        out.product_strip = (pixels, region)
        return out
    split = getattr(page, "separate_count", None)
    if not split:
        return page
    head, line, pixels, region, overlap_only = split
    word = page.goods()[0]
    if word != head or not compact(line).startswith(compact(word.text)):
        return page
    out = copy(page)
    out.words = [replace(word, text=line) if w is word else w for w in page.words]
    out.visible = line
    out.verify_overlap = overlap_only
    out.product_strip = (pixels, region)
    return out


def _padded_line(im, word, plan):
    """Rebuild the model's requested margins from white space only.

    A whole-sheet bitmap can contain an address immediately above the goods.
    private_crop retained just the word with a uniform eight-pixel frame.
    Neither enlarging the margins nor moving a template can recover other pixels.
    """
    from .goods_review import CROP_FRAME
    height = im.height-2*CROP_FRAME
    a, b = word.box[1], word.box[3]
    if im.mode != "L" or height < 12 or b-a < 8 or im.width <= 2*CROP_FRAME:
        return None
    top = round((a-plan[0])*height/(b-a))
    bottom = round((plan[1]-b)*height/(b-a))
    if min(top, bottom) < 1 or height+top+bottom > 600 or im.width*(height+top+bottom) > 1500000:
        return None
    out = Image.new("RGB", (im.width+2*CROP_FRAME, height+top+bottom), "white")
    out.paste(im.crop((0, CROP_FRAME, im.width, im.height-CROP_FRAME)), (CROP_FRAME,top))
    return out


def reread(page, plan):
    """Run the packaged CPU worker on the proposed band, never a remote resource."""
    word = page.goods()[0]
    if getattr(page, "slot_only", False) or not covers(plan, word) or not getattr(page, "product_strip", None):
        return None
    raw, (_, y, _, h) = page.product_strip
    with Image.open(BytesIO(raw), formats=["PNG"]) as im:
        if im.width*im.height > 3000000 or im.width < 60:
            return None
        if 900 <= h <= 1001 and raw == page.crop:
            strip = _padded_line(im, word, plan)
            if strip is None:
                return None
        elif 0 < h <= 230:
            if getattr(page, "verify_overlap", False):
                if page.crop or not recover_overlap(im.convert("RGB"), page.visible, plan[2]):
                    return None
                item = product(page)
                return None if summary_issue(page, [item]) else item
            top = max(0, floor((plan[0]-y)*im.height/h))
            end = min(im.height, ceil((plan[1]-y)*im.height/h))
            if end-top < 16:
                return None
            strip = im.crop((0, top, im.width, end)).convert("RGB")
        else:
            return None
    factor = min(plan[2], 1600/strip.width, 360/strip.height)
    size = (round(strip.width*factor), round(strip.height*factor))
    if min(size) < 14 or size[0] <= strip.width or size[1] <= strip.height:
        return None
    local = caption(page)
    if not local or not local["qty"].isdigit() or not .95 <= word.score <= 1:
        return None
    scaled = strip.resize(size, Image.Resampling.BICUBIC)
    marginal = word.score < .97
    line = _read_line(scaled, strict=marginal, original=strip, expected=page.visible)
    if compact(line) != compact(page.visible):
        return None
    if marginal:
        # A marginal original cannot teach a layout. Require both a strong
        # magnified read and an exact high-contrast reread on different pixels.
        contrast = scaled.convert("L").point(lambda v: 255 if v >= 180 else 0).convert("RGB")
        if scaled.tobytes() == contrast.tobytes():
            return None
        if compact(_read_line(contrast, strict=True)) != compact(line):
            return None
    item = product(page)
    return None if summary_issue(page, [item]) else item


def confirm_nearby(page, band):
    """Extra local evidence for a changed font in the same short bitmap slot.

    A shift up to one XPS unit can be rounding at the printer. This path
    never extends a crop, teaches a layout or changes cloud eligibility.
    """
    scoped = getattr(page, "slot_only", False)
    if not band.placement or page.height <= 0 or not local_row(page.visible, scoped=scoped):
        return None
    word = page.goods()[0]
    raw, (x, y, width, height) = page.product_strip
    left, origin, w, h = band.placement
    if (not .99 <= word.score <= 1 or not 0 < h <= 160
            or (x, width, height) != (left, w, h)
            or abs(y-origin) > min(2.5, 1000/page.height + .02)):
        return None
    a, b = word.box[1], word.box[3]
    p, q = band.ink
    if (not y <= a < b <= y+height or not .75 <= (b-a)/(q-p) <= 1.25
            or max(abs(a-y-(p-origin)), abs(b-y-(q-origin))) > min(15, .45*(q-p))):
        return None
    with Image.open(BytesIO(raw), formats=["PNG"]) as im:
        if (im.width*im.height > 3000000 or im.width < 60
                or not recover_overlap(im.convert("RGB"), page.visible, band.frame[2], scoped=scoped)):
            return None
    item = product(page)
    return None if summary_issue(page, [item]) else item


def aligned(boxes, expected, *, retry=False):
    """Separate name, specification and count must reproduce the complete first read.

    A weaker split can trigger a fresh read at a different scale. It cannot establish
    a product itself. Never trim or reconcile any disputed character.
    """
    if len(boxes) not in (2, 3) or not expected:
        return False
    ordered = sorted(boxes, key=lambda w: w.x)
    heights = [w.height for w in ordered]
    h = min(heights)
    if (not 16 <= h <= 240 or max(heights) > 1.35*h or
            not all((.75 if retry else .99) <= w.score <= 1 for w in ordered)):
        return False
    midpoints = [w.y+w.height*.5 for w in ordered]
    if max(midpoints)-min(midpoints) > .2*h:
        return False
    for l, r in zip(ordered, ordered[1:]):
        if not -.60*h <= r.x-l.x-l.width <= .75*h or r.x < l.x+.72*l.width:
            return False
    text = "".join(compact(w.text) for w in ordered)
    if text != compact(expected):
        return False
    row = local_row(text) or goods_review.match_line(text)
    if not row or not row["spec"] or not row["qty"].isdigit():
        return False
    head = text[:row.end("name")]
    middle = text[row.end("name"):row.start("marker")]
    last = text[row.start("marker"):]
    return tuple(compact(w.text) for w in ordered) in (
        (head, middle, last), (head+middle, last), (head, middle+last))


def overlap(boxes, expected):
    """A broken word boundary may trigger a new read, never a text correction."""
    if len(boxes) != 2:
        return False
    a, b = sorted(boxes, key=lambda w:w.x)
    h = min(a.height, b.height)
    if (not 16 <= h <= 240 or not .90 <= min(a.score,b.score) <= max(a.score,b.score) <= 1
            or max(a.height,b.height) > 1.18*h or abs(a.y-b.y) > .14*h
            or not -.60*h <= b.x-a.x-a.width <= .60*h or b.x < a.x+.8*a.width):
        return False
    left, right = compact(a.text), compact(b.text)
    spec = re.fullmatch(r"[一-龥」』]?(\([一-龥A-Za-z]{1,8}\)计[1-9][0-9]{0,2}[件双套])", right)
    return bool(spec and left+spec[1] == compact(expected))


def _read_line(image, *, strict, original=None, expected=""):
    result = get_default_ocr_manager().recognize_pil(
        image, max_side_len=1600, allow_winrt_fallback=False, verbatim=True)
    if not result.ok:
        return ""
    if len(result.items) == 1 and (.99 if strict else .97) <= result.items[0].score <= 1:
        return result.items[0].text
    if strict:
        return ""
    joined = pair(result.items)
    if joined or original is None:
        return joined
    if aligned(result.items, expected):
        return "".join(w.text for w in sorted(result.items, key=lambda w: w.x))
    if aligned(result.items, expected, retry=True):
        # Use a smaller scale when there is little room to magnify under
        # the OCR input cap. A short three-way split can use more detail.
        if len(result.items) == 2 or image.width*1.5 > 1600:
            alt = (round(image.width*.75), round(image.height*.75))
            if alt[0] > original.width and alt[1] > original.height:
                return _read_line(original.resize(alt, Image.Resampling.LANCZOS), strict=True)
        factor = min(3, 1600/original.width, 360/original.height)
        larger = (round(original.width*factor), round(original.height*factor))
        if larger[0] > image.width and larger[1] > image.height:
            return _read_line(original.resize(larger, Image.Resampling.BICUBIC), strict=True)
    if not overlap(result.items, expected):
        return ""
    # Never trim a suspected spurious character. Only a new, complete OCR
    # result on the original pixels can establish what was printed.
    alt = (round(image.width*.75), round(image.height*.75))
    if alt[0] <= original.width or alt[1] <= original.height:
        return ""
    return _read_line(original.resize(alt, Image.Resampling.LANCZOS), strict=True)
