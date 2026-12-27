"""Ordinary labelled merchandise. Shared by local crops and verified full-page reads."""
import re
from unicodedata import normalize

from .mdparse import _ITEM_UNITS, parse_product_items
from .product_evidence import bad_sum, canonical, count_marker, totals

_LABEL = re.compile(r"^(?:商品名称|商品明细|货品|品名|商品)\s*[:：]")
_FIELD = re.compile(r"^(SKU|货号|商家编码|规格|颜色|数量|件数)\s*[:：]", re.I)
_CODE = re.compile(r"((?:SKU|货号|商家编码)\s*[:：#]\s*)([a-z0-9]+(?:\s*[-‐‑－]\s*[a-z0-9]+)+)", re.I)
_COUNT = re.compile(rf"(?:计|购|数量\s*[:：]?|件数\s*[:：]?|[×*]|【)\s*[0-9]+\s*(?:{_ITEM_UNITS})")
_UNSAFE = re.compile(r"页脚|优惠|广告|打折|关注|赠券|领取|扫码|返现|下单|推广|促销|推荐|备注|留言|收件|寄件|地址|电话|订单号|[￥¥$]|https?", re.I)
FOOTER = re.compile(r"页脚|店铺推荐|推荐商品|扫码|下单有礼|详情请|特价促销|收藏店铺")


def upper_signal(text):
    from .mdparse import has_detail_notice, has_product_evidence
    return (has_product_evidence(text) or _FIELD.match(text)
            or totals([text]) or has_detail_notice([text]))


def join_fields(lines):
    """Join only explicit, adjacent fields belonging to a still-open labelled row."""
    result = []
    for raw in lines:
        text = raw.strip()
        if not text:
            continue
        if _LABEL.match(text) or _FIELD.match(text):
            text = _CODE.sub(lambda m: m[1]+re.sub(r"\s*[-‐‑－]\s*", "-", m[2]), text)
        field = _FIELD.match(text)
        if (field and result and _LABEL.match(result[-1]) and not _COUNT.search(result[-1])
                and not _UNSAFE.search(result[-1]) and not _UNSAFE.search(text)
                and not re.search(rf"{field[1]}\s*[:：]", result[-1], re.I)):
            result[-1] += " "+text
        else:
            result.append(text)
    return result


def _name(item):
    return re.sub(r"[\s,，.。·:：;；、()（）\[\]【】]", "", normalize("NFKC", item.name))


def _key(item):
    return (canonical("sku", item.sku), canonical("specification", item.specification),
            _name(item), item.quantity, item.unit)


def ambiguous(items, counts):
    """One SKU can cover several specs. A repeated line needs a printed total."""
    seen, names = {}, {}
    for item in items:
        key = _key(item)
        if key[0] and names.setdefault(key[0], key[2]) != key[2]:
            return True
        identity = (key[0] or key[2], key[1])
        if identity in seen and (key != seen[identity] or not counts or bad_sum(counts, items)):
            return True
        seen[identity] = key
    return False


def candidates(rec, rows, counts, *, goods_only=False):
    """Read complete, strong labels only. Positions are thousandths of the original page."""
    from .review_edit import safe
    lines = []
    end = None
    for text, top, bottom, confidence in rows:
        text = text.strip()
        if top >= 875:
            break  # Footer examples can look exactly like the merchandise labels.
        if not (_LABEL.match(text) or _FIELD.match(text)) or _UNSAFE.search(text):
            if goods_only:
                return [], "商品区还有无法核实的行"
            end = None
            continue
        if (not 450 <= top < bottom <= 840 or not .98 <= confidence <= 1
                or end is not None and top < end
                or any(v and len(v) > 1 and v in text for v in
                       (rec.tracking_no, rec.recipient, rec.privacy_phone, rec.address))):
            return [], "商品行位置或置信度待核"
        if not _LABEL.match(text) and (end is None or top-end > 65):
            return [], "商品跨行归属待核"
        lines.append(text)
        end = bottom
    lines = join_fields(lines)
    if len(lines) > 12:
        return [], "商品行数待核"
    items = []
    for line in lines:
        if not _LABEL.match(line) or len(_COUNT.findall(line)) != 1:
            return [], "商品行或数量未读全"
        parsed, remark = parse_product_items([line], tracking_no=rec.tracking_no,
            recipient=rec.recipient, privacy_phone=rec.privacy_phone, address=rec.address)
        if remark or len(parsed) != 1:
            return [], "商品行需核对"
        it = parsed[0]
        if (not safe(it.name) or len(it.name) < 2 or (it.specification and not safe(it.specification))
                or not it.unit or type(it.quantity) != int or not 1 <= it.quantity <= 9999
                or len(lines) > 1 and (not it.sku or count_marker(line))):
            return [], "商品字段待核"
        items.append(it)
    if bad_sum(counts, items) or (counts and any(it.unit != "件" for it in items)):
        return [], "商品明细与合计待核"
    if ambiguous(items, counts):
        return [], "商品行可能重复，需核对原件"
    return items, ""


_SUMMARY = re.compile(rf"(?:合计|总计|共计|共)[:：]?([1-9]\d{{0,4}})({_ITEM_UNITS})")
_NUMBER = r"[\d?？零〇一二三四五六七八九十百千万两]"
# A subtotal or packing count can veto an insertion. Neither proves a purchase.
_CONTEXT_COUNT = r"(?:促销满?|装箱|每箱|折合|优惠满?|赠品|满(?=[:：]?\d{1,5}(?:件|双|套)))"
_MARK = re.compile(rf"合计|总计|共计|^(?:小计|{_CONTEXT_COUNT}共?|共)[:：]?{_NUMBER}")
_TOTAL_ONLY = re.compile(rf"(?:{_CONTEXT_COUNT}?(?:合计|总计|共计|小计|共)|{_CONTEXT_COUNT})"
                         rf"[:：]?{_NUMBER}+(?:{_ITEM_UNITS})?[。.]?")
_PROMO = re.compile(r"广告|促销|装箱|每箱|折合|扫码|优惠|赠品|推荐|示例|页脚|换算")
_EXPLICIT = re.compile(rf"(?:商品名称|货品|商品|品名)[:：]([一-龥]{{2,16}})\s*"
                       rf"(?:SKU|货号)[:：]([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)\s*"
                       rf"规格[:：]([\w.-]+?)\s*数量[:：]([1-9]\d{{0,3}})({_ITEM_UNITS})")


def only_total(text):
    """A standalone total or packaging count cannot be a product name."""
    return bool(_TOTAL_ONLY.fullmatch("".join(text.split())))


def printed_totals(glyphs):
    """Read marks on the text layer, including individually positioned digits."""
    from .mdparse import _group_visual_lines
    lines = ("".join(g.text for _, g in row)
             for _, row in _group_visual_lines(list(enumerate(glyphs))))
    return [s for line in lines if _MARK.search(s := "".join(line.split()))]


def summary_issue(evidence, items):
    """Veto only. Call with a Sheet or unfiltered lines and the full proposed item list."""
    warning = "商品行或合计数量、单位不一致，请核对原件"
    repeated = "相同货号规格的商品行重复或冲突，请核对原件与合计"
    if isinstance(evidence, (list,tuple)):
        lines = ["".join(s.split()) for s in evidence]
        marked = [s for s in lines if _MARK.search(s)]
        if not marked:
            return repeated if ambiguous(items,[]) else ""
        if (len(marked)!=1 or any(_PROMO.search(s) for s in lines)
                or not (match:=_SUMMARY.fullmatch(marked[0]))):
            return warning
        counts, unit = [int(match[1])], match[2]
    else:
        guard = getattr(evidence,"summary_guard",None)
        if guard is not None and (not guard or not items or guard!=summary_key(items)):
            return warning
        counts, unit = getattr(evidence,"totals",[]), "件"
        if getattr(evidence,"uncertain_total",False):
            return warning
        if not counts:
            return repeated if ambiguous(items,[]) else ""
    if (unit=="箱" or any(i.unit!=unit or type(i.quantity)!=int or i.quantity<=0 for i in items)
            or bad_sum(counts,items)):
        return warning
    return repeated if ambiguous(items,counts) else ""


def needs_summary_check(lines):
    """Existing 件 totals stay on the original path unless their context is ambiguous."""
    text = ["".join(s.split()) for s in lines]
    marked = [s for s in text if _MARK.search(s)]
    return bool(marked and (len(marked)!=1 or not totals(marked) or any(_PROMO.search(s) for s in text)))


def confirmed_rows(rec, full, local=None):
    """An explicit total checks the printed rows, never supplies a missing quantity."""
    from .ocr_engine import FullPageRead
    from .carriers import is_valid_tracking_no
    from .mdparse import has_detail_notice
    w, h = full.width, full.height
    if (not is_valid_tracking_no(rec.tracking_no)
            or not FullPageRead._valid(full, (w, h), rec.tracking_no)
            or has_detail_notice(b.text for b in full.items)):
        return []
    body = []
    for b in sorted(full.items, key=lambda b:b.y):
        text = b.text.strip()
        if _PROMO.search(text):
            return []
        if b.y + b.height < .45*h:
            if _LABEL.match(text) or _FIELD.match(text) or _MARK.search(text):
                return []
            continue
        if (not .45*h <= b.y < b.y+b.height <= .84*h
                or body and body[-1].y+body[-1].height >= b.y):
            return []
        body.append(b)
    if not 3 <= len(body) <= 13:
        return []
    total = _SUMMARY.fullmatch(body[-1].text.strip())
    if not total or total[2]=="箱":
        return []
    rows = [(b.text.strip(),1000*b.y/h,1000*(b.y+b.height)/h,b.score) for b in body[:-1]]
    items, issue = candidates(rec, rows, [], goods_only=True)
    if issue or len(items)!=len(rows) or summary_issue([b.text for b in body],items):
        return []
    for it,row in zip(items, rows):
        m = _EXPLICIT.fullmatch(row[0])
        if (not m or it.unit!=total[2] or m.groups()!=
                (it.name,it.sku,it.specification,str(it.quantity),it.unit)):
            return []
    if local is None:
        return items
    (left,top,right,bottom), crop = local
    if (left!=0 or right!=w or not 0<top<bottom<=h or (crop.width,crop.height)!=(w,bottom-top)
            or not crop.ok or crop.error or crop.from_cache or crop.engine_id!="rapidocr_pack"
            or not 2 <= len(crop.items) <= len(body)):
        return []
    omitted = len(body)-len(crop.items)
    if (not omitted and total[2]=="件") or any(b.y+b.height >= top for b in body[:omitted]):
        return []
    # Compare *all* unfiltered crop text, with the boxes in original coordinates.
    end = 0
    for a,b in zip(sorted(crop.items,key=lambda b:b.y),body[omitted:]):
        if (not .98 <= a.score <= 1 or a.text.strip()!=b.text.strip()
                or not 0 <= a.x < a.x+a.width <= w or not end < a.y < a.y+a.height < crop.height
                or not top < b.y < b.y+b.height < bottom
                or abs(a.y+top-b.y) > min(a.height,b.height)/2
                or abs(a.height-b.height) > b.height/2
                or abs(a.x-b.x) > b.height or abs(a.width-b.width)>b.height):
            return []
        end = a.y+a.height
    return items


def recover_summary(rec, full, local):
    if (rec.manual_verified or rec.erp_product or rec.is_archived_reloaded or rec.batch_state!="pending"
            or rec.items or rec.product_info or rec.sku or rec.review_reasons or rec.is_duplicate
            or rec.last_attempt_id or rec.last_batch_id
            or rec.is_multi_piece or rec.detail!={"checked":True} or rec.product_source!="局部识别"
            or rec.product_issue not in ("商品明细与合计待核","疑似漏读，商品行未读全")):
        return False
    items = confirmed_rows(rec,full,local)
    if not items:
        return False
    rec.items = items
    rec.sku = ",".join(dict.fromkeys(i.sku for i in items))
    rec.product_info = "; ".join(i.text or i.name for i in items)
    rec.product_source = "局部与整页识别"
    rec.product_issue = ""
    return True


def summary_key(items):
    from .dispatch import digest
    return digest([[i.name,i.sku,i.specification,i.quantity,i.unit] for i in items])


def _label_signature(rec):
    from .dispatch import digest
    # Bind the printed total to this page and the exact rows, including order.
    return digest([rec.file_sha256, rec.page_index,
                   [[i.sku, i.name, i.specification, i.quantity, i.unit] for i in rec.items]])


def checked_total(rec):
    """A changed, manually entered, imported or old list has no reusable total."""
    if (not rec.detail.get("repeat_proof") or rec.manual_verified or rec.erp_product
            or rec.goods_review or rec.detail.get("role") or not rec.file_sha256
            or rec.detail["repeat_proof"] != _label_signature(rec)):
        return None
    return sum(i.quantity for i in rec.items)


def reconcile(rec, rows, *, uncertain=False):
    """Fill omitted rows only if the entire local reading is corroborated."""
    if (rec.manual_verified or rec.erp_product or rec.is_archived_reloaded or rec.batch_state != "pending"
            or rec.product_source != "局部识别" or not rec.items or rec.product_issue):
        return False
    rec.detail.pop("repeat_proof", None)
    counts = totals(text for text, top, _, _ in rows if 450 <= top < 875)
    items, issue = candidates(rec, rows, counts)
    if issue or uncertain:
        # A generic caption or a lone item without a SKU may not fit this strict
        # path. Keep its existing parser unless a row is missing or totals disagree.
        n = sum(450 <= y < 875 and bool(_LABEL.match(text)) and not _UNSAFE.search(text)
                for text, y, _, _ in rows)
        if (n > len(rec.items) or bad_sum(counts, rec.items)
                or len({_key(i) for i in rec.items}) < len(rec.items)):
            rec.product_issue = issue or "整页商品行未读全，请核对原件"
            return True
        return False
    if not items:
        return False
    previous = [_key(i) for i in rec.items]
    full = [_key(i) for i in items]
    if previous != full:
        remaining = iter(full)
        if not all(key in remaining for key in previous):
            rec.product_issue = "整页与局部商品明细不一致，请核对原件"
            return True
        rec.items = items
        rec.sku = ",".join(dict.fromkeys(i.sku for i in items if i.sku))
        rec.product_info = "; ".join(i.text or i.name for i in items)
        rec.product_source = "局部与整页识别"
    if len(set(full)) != len(full) and counts:
        # candidates already checked all labelled rows, units and the sum.
        # The number itself must also be clear before a repeat can be counted.
        if any(not .98 <= score <= 1 for text, y, _, score in rows
               if 450 <= y < 875 and totals([text])):
            rec.product_issue = "同页重复商品合计待核"
        elif rec.file_sha256:
            rec.detail["repeat_proof"] = _label_signature(rec)
        return True
    return previous != full
