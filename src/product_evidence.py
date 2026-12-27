"""Comparison keys for merchandise only. Never normalise tracking numbers or stored fields."""
import re
from collections import Counter
from .size_lines import COLOR,SIZE

def canonical(key,value):
    if not isinstance(value,str):return value
    if key=="specification":
        m=re.fullmatch(rf"(?:({COLOR})[ 　]*[,，/]?[ 　]*)?({SIZE})(?:码)?",value.strip(),re.I)
        if m:return (m[1] or "")+m[2].upper()
    if key=="sku":
        # Only segmented alphanumeric codes. Do not discard separators,
        # leading zeroes, internal spaces, or arbitrary model punctuation.
        candidate=re.sub("[ \u3000]*[-‐‑－][ \u3000]*","-",value.strip())
        if (re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+",candidate)
                and re.search("[0-9]",candidate)):
            return candidate.upper()
    return value

def eq(key,a,b):return canonical(key,a)==canonical(key,b)


REPROCESS_CONFLICT="新识别商品与原值冲突，已保留原值"


def other_owner(r,records):
    return any(x.page_id!=r.page_id and x.tracking_no.strip().upper()==r.tracking_no.strip().upper()
               for x in records)


def row_key(it):
    # text is the evidence as printed. Neither row order nor a new rendering
    # of that evidence changes the assignment of a quantity to a variant.
    return (it.name.strip(), canonical("sku",it.sku), canonical("specification",it.specification),
            type(it.quantity),it.quantity,it.unit)


def same_goods(left,right):
    return bool(left and len(left)==len(right) and
                Counter(map(row_key,left))==Counter(map(row_key,right)))


def page_skus(slot):
    return {canonical("sku",v.strip()) for v in re.split("[,，、;；]",slot) if v.strip()}


def sku_consistent(slot,items):
    return not slot or page_skus(slot)=={canonical("sku",i.sku) for i in items if i.sku}


def in_list(sku,slot):
    return sum(eq('sku',sku,s.strip()) for s in re.split('[,，、;；]',slot))==1

# “计 N 件” is a per-item count only in a complete, single labelled caption.
# Do not compact arbitrary words, join products, reinterpret totals or strip SKU zeroes.
_COUNT = re.compile(r"计\s*[:：]?\s*(?:[0-9０-９?？]|件)")
_LITERAL = re.compile(
    r"(?:商品名称|商品明细|商品|货品|品名|品目|内装|物品)\s*[:：]\s*"
    r"(?P<name>[一-龥]{2,16})\s*"
    r"(?:[（(]\s*[一-龥A-Za-z]{1,8}\s*[）)]\s*)?"
    r"计\s*[1-9][0-9]{0,2}\s*件(?:\s*SKU\s*[:：]\s*[A-Za-z0-9-]{1,24})?")


def count_marker(text):
    return bool(_COUNT.search(text) and not re.fullmatch(
        r"(?:合计|共计|总计|小计)[:：]?[0-9?？]{1,5}件","".join(text.split())))


def count_literal(text):
    if len(text)>100 or any(c in text for c in "\r\n"):
        return False
    m=_LITERAL.fullmatch(text.strip())
    if not m:return False
    return not re.search(r"页脚|页码|小计|合计|总计|共计|预计|统计|累计|货品|物品|数量|包裹|"
                         r"收件|地址|电话|寄件|备注|签收|分配|合并|运费|件数|无商品|未识别|"
                         r"待补|空白|暂无|无明细|各|[和与及]|另加|[共合总小预累统]$",
                         m["name"])


TOTAL=re.compile(r"(?:合计|共计|共|总计)[:：]?([0-9]{1,5}|[?？])件")
def totals(lines):
    return [int(m[1]) if m[1].isdigit() else None
            for s in lines if (m:=TOTAL.fullmatch(''.join(s.split())))]
def bad_sum(values,items):
    return bool(values) and (not items or any(not i.quantity for i in items) or
        any(sum(i.quantity for i in items)!=v for v in values))
