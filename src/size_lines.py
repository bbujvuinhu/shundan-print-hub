"""Page-local garment labels. Only a matching, separately printed total completes a block."""
from dataclasses import dataclass
import re
from unicodedata import normalize

from .models import ProductItem

ADDRESS = re.compile(
    r"(?:路|街|巷|弄|胡同|大道|小区|公寓|花园|社区|村|屯|组|座|栋|幢|单元|楼)[甲乙丙东西南北A-Za-z\-一二三四五六七八九十百零〇两0-9]{1,10}(?:号|栋|幢|楼|室|单元|组|座|层|门)"
    r"|[0-9一二三四五六七八九十两]{1,5}(?:号楼|单元|栋|幢|楼层|室|号院)"
    r"|(?:镇|乡|县|街道|区).{1,12}(?:村|小区|社区|街道|大道|路口|驿站)"
    r"|[一-龥]{2,8}(?:市|县|区).{1,10}(?:区|县|街道|乡|镇|村|新区|小区)"
    r"|(?:街道|大道|胡同|巷|路)[0-9]{1,5}(?:号|弄|栋|室|楼|单元)"
    r"|(?:小区|公寓|社区|大厦|花园).{0,10}(?:门|驿站|前台|快递柜|菜鸟|代收)"
    r"|(?:收货|收件|寄件|详细|联系)?地址[:：]|派送|代收点|快递柜")
# Reject image commentary even when OCR or an attachment gives it a product label.
COMMENTARY = re.compile(
    r"图片|图像|图中|图上|这张图|这幅图|这是一张|这是一幅|照片中|截图|请上传|请提供|请描述|文字描述|商品说明"
    r"|(?:please|cannot|can't|upload|provide|describe|description).{0,24}(?:image|picture|photo)", re.I)
CODE = r"[A-Za-z]{1,5}[0-9A-Za-z]{0,6}(?:-[A-Za-z0-9]{1,8}){2,5}"
LABEL = r"(?:商品名称|商品明细|商品|货品|品名|品目)[:：]"
SIZE = r"(?:XXS|XS|S|M|L|X{1,4}L|[2-6]XL|均码)"
COLOR = r"(?:(?:浅|深|奶|米|裸|豆沙|香槟|藏|大|纯|肉|藕)?(?:黑|白|肤|蓝|灰|红|绿|黄|紫|粉|杏|橙|咖|棕|金|银|肉|裸|米|玫红|卡其|藏青)色?|藏青)"
Q = re.compile(rf"{SIZE}码?\([0-9?]{{1,4}}\)",re.I)
ANCHOR = re.compile(rf"^(?:{LABEL}|(?:SKU|款号|货号)[:#]|{CODE}|[一-龥]{{2,22}}{COLOR}[,/]?{SIZE}码?\()",re.I)
TOTAL = re.compile(r"(?:共计|合计|总计|共|计)[:]?([1-9][0-9]{0,2})件$|\[([1-9][0-9]{0,2})\]件$")
ITEM = re.compile(rf"(?:{LABEL})?(?:(?:SKU|款号|货号)[:#])?(?P<sku>{CODE})?"
                  rf"(?P<name>[一-龥]{{0,22}}?)[,/-]?(?P<color>{COLOR})[,/]?(?P<size>{SIZE})码?"
                  r"\((?P<qty>[1-9][0-9]{0,2})\)",re.I)
UNSAFE = re.compile(r"收件|发件|寄件|商家|订单|地址|省|市|县|街|镇|区|路|巷|村|号楼|室|姓名|电话|客户|先生|女士|联系|打印|忽略|广告|扫码|执行|备注|留言|[0-9]{7,}|https?|system",re.I)

@dataclass
class Block:
    start: int
    stop: int
    items: list
    reason: str = ""

def block(lines,known=()):
    """None for other formats. An incomplete candidate must not reach the loose parser."""
    if not lines or not any("(" in x or "（" in x for x in lines):
        return None
    raw = ["".join(normalize("NFKC",x).split()).replace("【","[").replace("】","]") for x in lines]
    first = next((i for i,x in enumerate(raw) if Q.search(x)),None)
    if first is None:
        return None
    start = next((i for i in range(first,max(-1,first-4),-1) if ANCHOR.match(raw[i])),None)
    if start is None:
        return None
    if start and re.fullmatch(LABEL,raw[start-1]):
        start-=1
    failed=Block(start,len(lines),[],"商品行不完整或件数未核实")
    chunk=""
    totals=[]
    for i in range(start,min(len(raw),start+15)):
        s=raw[i]
        if not s or len(s)>120 or len(chunk)>480:
            return failed
        chunk+=s
        if TOTAL.search(chunk):
            if i+1<len(raw) and TOTAL.fullmatch(raw[i+1]):
                chunk+=raw[i+1]
                i+=1
            break
    else:
        return failed
    if any(Q.search(x) or ANCHOR.match(x) or TOTAL.fullmatch(x) for x in raw[i+1:]):
        return failed
    while m:=TOTAL.search(chunk):
        totals.append(int(m[1] or m[2]))
        chunk=chunk[:m.start()].rstrip(";")
    if not totals or len(totals)>2 or ADDRESS.search(chunk) or UNSAFE.search(chunk) or COMMENTARY.search(chunk):
        return failed
    if any(v and len(v.strip())>=2 and "".join(v.split()) in chunk for v in known):
        return failed
    parts=re.split(r";|(?<=\))(?=[A-Za-z一-龥])",chunk)
    if len(parts)>12:return failed
    items=[]
    seen=set()
    for part in parts:
        hit=ITEM.fullmatch(part)
        if not hit:return failed
        sku,name=hit["sku"] or "",hit["name"]
        if (not sku and len(name)<2) or len(sku)>32 or (sku and not re.search("[0-9]",sku)):
            return failed
        spec=hit["color"]+" "+hit["size"].upper()
        key=(sku,name,spec)
        if key in seen:return Block(start,i+1,[],"同款重复，件数待核")
        seen.add(key)
        items.append(ProductItem(name=name,sku=sku,specification=spec,quantity=int(hit["qty"]),unit="件",text=part))
    if any(n!=sum(item.quantity for item in items) for n in totals):
        return Block(start,i+1,[],"商品明细与合计件数不一致")
    return Block(start,i+1,items)
