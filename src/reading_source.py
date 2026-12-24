"""One-use data only. Full shipment identifiers never leave this module for a provider."""
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
import csv
import re

from . import ai_sort, runtime
from .models import ProductItem
from .page_evidence import AD, PRIVATE
from .goods_review import PRIVATE as SECRET
from .size_lines import ADDRESS, COMMENTARY

NAMES = ("name", "specification", "quantity", "sku")
LABEL = dict(zip(NAMES, ("商品", "规格", "数量", "SKU")))
HEADERS = {
    "platform": ai_sort.ALIASES[0], "store": ai_sort.ALIASES[1],
    "name": ai_sort.ALIASES[2] + ("产品名称", "货品名称"), "sku": ai_sort.ALIASES[3] + ("款号",),
    "specification": ai_sort.ALIASES[4] + ("型号", "规格型号"),
    "quantity": ("数量", "件数", "商品数量", "购买数量", "qty"),
    "tracking": ("单号", "运单号", "快递单号", "物流单号", "快递号", "tracking", "运单编号")
}
FORBID = re.compile(r"排序|次序|顺序|优先|排名|合计|总计|印章|印迹|已验|签收|小计|包裹数|总数|订单|指令|命令|忽略|删除|执行|sk-|script|ignore|system|override|powershell|http",re.I)
LINE = re.compile(
    r"(?P<title>商品名称|商品明细|商品|品名|品目|内装|货品|物品)?[:：]?"
    r"(?P<name>[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9_-]{0,27}?)"
    r"(?:[（(](?P<spec>[\w.+/-]{1,18})[）)])?"
    r"(?:(?:购|计|共|数量[:：]?|件数[:：]?|[×x*]|【)(?P<n>[1-9][0-9]{0,3})件?】?)?"
    r"(?:SKU[:：](?P<sku>[\w.-]{1,24}))?",re.I)


def caption(text):
    from .product_evidence import count_marker,count_literal
    if count_marker(text) and not count_literal(text):return None
    text="".join(text.split())
    if (COMMENTARY.search(text) or ADDRESS.search(text) or FORBID.search(text)
            or AD.search(text) or PRIVATE.search(text) or SECRET.search(text)):
        return None
    bundle=re.fullmatch(r"(?:商品名称[:：])?([一-龥]{2,16})([1-9][0-9]{0,2}件套)[×x*]([1-9][0-9]{0,3})件?",text)
    if bundle:return ProductItem(name=bundle[1],specification=bundle[2],quantity=int(bundle[3]),text=text)
    if re.fullmatch(r"[一-龥]{2,16}【件】",text):return ProductItem(name=text[:-3],text=text)
    m=LINE.fullmatch(text)
    if not m or not (m["n"] or m["title"]) or text.count("【")!=text.count("】"):
        return None
    name=m["name"]
    if re.search(r"收件人|收货人|收款|商品|品名|品目|数量|合计|件数|计件|规格|明细|SKU|^共|^共计|^\d|赠品|广告|包裹|保价|^重量",name,re.I):
        return None
    if not m["n"] and (re.search(r"[0-9]|件$|计$|购$",name) or len(name)<2):
        return None
    return ProductItem(name=name,specification=m["spec"] or "",sku=m["sku"] or "",
                       quantity=int(m["n"]) if m["n"] else None,text=text,
                       unit="件" if m["n"] and re.search(r"[0-9]件(?:】|SKU|$)",text,re.I) else "")


@dataclass(frozen=True)
class Line:
    item: ProductItem
    location: str
    tracking: str=""
    store: str=""
    platform: str=""


def table(text):
    rows=csv.reader(StringIO(text))
    fields={v:k for k,options in HEADERS.items() for v in options}
    headers=[fields.get(x.strip().lower()) for x in next(rows,[])]
    known=[s for s in headers if s]
    if "tracking" not in known or not set(known).intersection(NAMES):
        return []
    if len(set(known))!=len(known) or not set(known).intersection(NAMES):
        raise ValueError("列名重复或缺商品列，请按示例检查首行")
    lines=[]
    for n,row in enumerate(rows,2):
        if not any(x.strip() for x in row):continue
        if n>10001 or len(row)>128 or len(row)!=len(headers):
            raise ValueError("请使用列数一致的明细表，最多一万条")
        if any(x.strip().startswith(("=","+","-","@")) or len(x)>256 for x in row):
            raise ValueError("请先把公式转换为普通文本")
        d={k:v.strip() for k,v in zip(headers,row) if k}
        number=d.get("tracking","")
        if not re.fullmatch(r"[A-Za-z0-9-]{6,36}",number):
            raise ValueError(f"第 {n} 行缺完整运单号，请使用文本列")
        qty=d.get("quantity","")
        if qty and not re.fullmatch(r"[1-9][0-9]{0,3}",qty):
            raise ValueError(f"第 {n} 行的数量需为正整数或留空")
        for k in ("name","specification","sku"):
            v=d.get(k,"")
            if v and (not re.fullmatch(r"[\w（）() /+.-]{1,40}",v) or FORBID.search(v) or AD.search(v)
                      or (k!="sku" and (PRIVATE.search(v) or SECRET.search(v)
                              or COMMENTARY.search("".join(v.split())) or ADDRESS.search("".join(v.split()))))):
                raise ValueError(f"第 {n} 行商品字段不适合补写")
        item=ProductItem(name=d.get("name",""),specification=d.get("specification",""),
                         sku=d.get("sku",""),quantity=int(qty) if qty else None)
        lines.append(Line(item,f"表格第 {n} 行",number.upper(),d.get("store",""),d.get("platform","")))
    return lines


def document_lines(pages,source):
    lines=[]
    for n,text in enumerate(pages,1):
        numbers=set(re.findall(r"(?:快递单号|运单号|物流单号|单号)\s*[:：]?\s*([a-zA-Z0-9-]{6,36})",text))
        shops=set(re.findall(r"店铺\s*[:：]\s*([\w-]{1,24})",text))
        if len(numbers)>1 or len(shops)>1:
            raise ValueError("一页包含多个单号或店铺，请用逐行明细表核对")
        for j,s in enumerate(text.splitlines(),1):
            item=caption(s.strip())
            if item:
                lines.append(Line(item,f"{source}第 {n} 页第 {j} 行",
                                  next(iter(numbers),"").upper(),next(iter(shops),"")))
    return lines


def read_pdf(path,cancel):
    from PySide6.QtPdf import QPdfDocument
    pdf=QPdfDocument(None)
    if pdf.load(str(path))!=QPdfDocument.Error.None_ or not 1<=pdf.pageCount()<=60:
        raise ValueError("请选择可读、未加密且不超过 60 页的 PDF")
    pages=[]
    try:
        for n in range(pdf.pageCount()):
            if cancel.is_set():raise ValueError("已停止")
            from unicodedata import normalize
            txt=normalize("NFKC",pdf.getAllText(n).text())
            if len(txt)>20000:raise ValueError("PDF 单页内容过多")
            pages.append(txt)
    finally:pdf.close()
    lines=document_lines(pages,"PDF")
    if not lines:raise ValueError("未读到 PDF 商品行，请选文字 PDF 或导出表格")
    return dict(image=b"",source=f"本地 PDF · {len(pages)} 页",rules={},text=[],reading=lines,only_read=True)


def attachment(path,cancel,sort_reader):
    path=runtime.local(Path(path))
    if path.stat().st_size>8_000_000:raise ValueError("附件最大 8 MB")
    ext=path.suffix.lower()
    if ext==".pdf":return read_pdf(path,cancel)
    if ext in (".xlsx",".csv"):
        sheets=ai_sort.sheets(path)
        def check():
            if cancel.is_set():raise ValueError("已停止")
        text,_=ai_sort.read_table(path,sheets[0],check)
        rows=table(text)
        if rows:
            if len(sheets)>1:raise ValueError("核对请仅保留本次工作表")
            # Preserve existing sorting when the user actually requests it.
            try:ref=sort_reader(path,cancel)
            except ValueError:ref=dict(image=b"",rules={},text=[],only_read=True)
            return dict(ref,source=f"本地明细 · {len(rows)} 行",reading=rows)
    ref=sort_reader(path,cancel)
    if ref["image"]:
        ref["reading"]=document_lines(["\n".join(ref["text"])],"图片")
        ref["compare_only"]=True
    return ref


def match(ref,record,single):
    if not ref:return [],""
    lines=ref.get("reading",[])
    if not lines:return [],"没找到带品名的商品明细"
    matched=[x for x in lines if x.tracking==record.tracking_no.upper() and x.tracking
             and (not x.store or x.store==record.shop_name)
             and (not x.platform or x.platform==record.shop_platform)]
    if not matched:
        if single and all(not x.tracking and (not x.store or x.store==record.shop_name) for x in lines):
            matched=lines
        else:return [],"未匹配完整单号与店铺"
    if any(not x.tracking or not x.store for x in matched):
        return matched,"仅供对照，缺完整单号或店铺"
    keys=[(x.item.name,x.item.specification) for x in matched]
    skus=[x.item.sku for x in matched if x.item.sku]
    if len(set(keys))!=len(keys) or len(set(skus))!=len(skus):
        return [],"参考同款重复或数量冲突，未合并"
    if len(matched)>1 and any(not x.item.name or not x.item.specification for x in matched):
        return [],"多款规格不全，待核归属"
    return matched,""
