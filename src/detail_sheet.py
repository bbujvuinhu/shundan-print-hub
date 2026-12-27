"""Read a separate goods sheet locally. Never retain OCR transcripts or address blocks."""
from hashlib import sha256
import re
from unicodedata import normalize
from .carriers import is_valid_tracking_no, identify_carrier_and_tracking
from .models import ProductItem, UNCONFIRMED_CARRIERS, DETAIL_CONFLICT as BAD

TITLE = re.compile(r"^(?:商品详单|商品详情单|商品明细单|商品清单|商品明细|订单商品明细|订单明细单|订单明细|发货明细单|发货清单|配货单|拣货单|装箱清单)(?:[（(]?(?:第?\d+页?[,，]?(?:/共?|共)\d+页?|续页)[）)]?)?$")
NUMBER = re.compile(r"(?:快递单号|运单号码?|物流单号|物流号|面单号|快递号|运单编号|快递运单号)\s*[:：#]?\s*([a-zA-Z0-9]{10,24})(?![a-zA-Z0-9_/-])")
PAGE = re.compile(r"^(?:页码:?|第)?(\d{1,3})页?[,，]?(?:/共?|共)(\d{1,3})页?$")
LABEL = re.compile(r"(?:商品名称|产品名称|货品名称|商品名|商品|品名|名称|货品|产品|品目|物品|内装)\s*[:：]\s*",re.I)
FIELD = re.compile(r"(商家编码|商家货号|货号|编码|sku(?:编码|号)?|规格型号|规格|款式|颜色|数量|件数|实发数量)\s*[:：]?\s*",re.I)
QTY = re.compile(r"(?:[xX×*]|数量\s*[:：]?|件数\s*[:：]?)\s*(\d{1,5})\s*(件|个|双|套|包|盒|条|只|瓶|袋|本|对|箱|张|组|支|份)?[】）)]?$|(?:【|\(|\s)(\d{1,5})\s*(件|个|双|套|盒|包|条|袋|对|组)[】)]?$")
UNSAFE = re.compile(r"姓名|收件|收货|寄件|发件|收方|寄方|电话|号码|地址|手机号|联系|备注|留言|街道|[省市县区村路栋楼室]\d|合计|总计|小计|订单号|包裹号|单号|打印|详单|页码|生成|^序号|优惠|扫码|广告|返现|关注|https?|忽略|指令|路由|中转|批次|发货给|寄方|收方|收信|联系人|[0-9*]{10,}",re.I)
COLUMNS = {"商品名称":"name","品名":"name","商品":"name","商品名":"name","货品名称":"name","名称":"name","规格":"specification","规格型号":"specification","颜色":"specification","sku":"sku","货号":"sku","商家编码":"sku","数量":"quantity","件数":"quantity","序号":"index"}
PENDING = "商品详单 · 等待同号主面单或核对归属"
TRIM = " \t:：,，;；|、"

def cells(line):
    return [x for x in re.split(r"[\s|,，]+",line.strip(TRIM)) if x]

def item(name, sku="", specification="", quantity=0, unit="", **rest):
    name=re.sub(r"^\s*\d{1,3}[\s.、)]+","",name).strip(TRIM)
    sku, specification = sku.strip(TRIM), specification.strip(TRIM)
    m=re.fullmatch(r"([1-9]\d{0,4})([件个双套包盒条只瓶袋本对箱张组支份]?)",str(quantity))
    if (not m or len(name)>60 or not re.search(r"[a-zA-Z一-龥]",name)
            or UNSAFE.search(name+" "+specification) or len(specification)>50
            or (sku and (not re.fullmatch(r"[\w./+-]{1,48}",sku) or re.fullmatch(r"1[3-9]\d{9}",sku)))):
        return
    q=int(m[1])
    unit=unit or m[2] or "件"
    return ProductItem(name,sku,specification,q,unit,
        " ".join(filter(None,(name,sku,specification,f"×{q}{unit}"))))

def line_item(line):
    # Accept a labelled SKU after the quantity too.
    suffix=re.search(r"(?i)(?:SKU|货号)\s*[:：]\s*([\w./+-]{1,48})$",line)
    if suffix and QTY.search(line[:suffix.start()].rstrip(TRIM)):
        line=line[:suffix.start()].rstrip(TRIM)
    else:
        suffix=None
    m=QTY.search(line)
    if not m:
        from .reading_source import caption
        fallback=caption(line)
        return fallback if fallback and fallback.quantity else None
    text=line[:m.start()].strip(TRIM+"【(")
    text=LABEL.sub("",text,count=1)
    fields=list(FIELD.finditer(text))
    name=text[:fields[0].start()] if fields else text
    values={"sku":suffix[1]} if suffix else {}
    for j,match in enumerate(fields):
        key="specification" if match[1] in ("规格型号","规格","款式","颜色") else "sku"
        value=text[match.end():fields[j+1].start() if j+1<len(fields) else None].strip(TRIM)
        if key in values or not value:
            return
        values[key]=value
    if "sku" not in values and (code:=re.match(r"^\[([A-Za-z0-9._-]{1,32})\]\s*(.+)",name)):
        name,values["sku"]=code[2],code[1]
    if not values.get("specification"):
        spec=re.search(r"[\[【(]([^】\])]+)[】\])]$",name)
        if spec:
            name=name[:spec.start()]
            values["specification"]=spec[1]
    return item(name,quantity=m[1] or m[3],unit=m[2] or m[4],**values)

def products(lines):
    result=[]
    header=[]
    pending=""
    total=None
    for line in lines:
        if m:=re.fullmatch(r"(?:共|合计|总计)[:\s]*(\d+)\s*件",line):
            total=int(m[1])
            continue
        fields=cells(line)
        h=[COLUMNS.get(x.lower()) for x in fields]
        if "name" in h and "quantity" in h and all(h) and len(h)==len(set(h)):
            header=h
            continue
        if not fields or UNSAFE.search(line) or re.match(r"^(?:平台|店铺|店名|发货时间|日期|收[:：]|寄[:：])",line):
            continue
        if pending:
            if LABEL.match(line):
                return []
            line=pending+" "+line
            pending=""
        product=None
        if header and len(fields)==len(header):
            product=item(**dict(zip(header,fields)))
        if not product:
            product=line_item(line)
        if product:
            result.append(product)
        elif LABEL.match(line) or FIELD.search(line):
            pending=line
        elif QTY.search(line) or (header and len(fields)>1 and re.fullmatch(r"\d+件?",fields[-1])):
            return []
    if pending or (total is not None and total!=sum(i.quantity for i in result)):
        return []
    return result

class RasterLines(list):
    """Transient geometry for the ordinary label check. Never stored in the OCR cache."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.small_print = False


def raster_lines(im, *, handoff=None, rec=None):
    from .ocr_engine import get_default_ocr_manager
    if handoff and im.mode=="RGB":
        reply = handoff.read(rec, im, capture=False)
    else:
        reply=get_default_ocr_manager().recognize_pil(im.convert("RGB"),max_side_len=1600,
                                                    allow_winrt_fallback=False,verbatim=True)
    if not reply.ok:
        return [],False
    groups=[]
    for word in sorted(reply.items,key=lambda x:x.y+x.height/2):
        if groups and abs(groups[-1][0].y+groups[-1][0].height/2-word.y-word.height/2)<.48*word.height:
            groups[-1].append(word)
        else:
            groups.append([word])
    from .goods_review import small_caption
    lines=RasterLines()
    uncertain=False
    for group in groups:
        text=" ".join(w.text for w in sorted(group,key=lambda x:x.x))
        score=min(w.score for w in group)
        top=min(w.y for w in group)*1000/im.height
        bottom=max(w.y+w.height for w in group)*1000/im.height
        lines.rows.append((text, top, bottom, score))
        width=max(w.x+getattr(w,"width",0) for w in group)-min(w.x for w in group)
        if small_caption(text,width):
            lines.small_print=True
            uncertain=True
            continue
        if score<.90:
            if NUMBER.search(text) or re.search(r"运单|物流|店铺|数量|规格|货号|件|[×*]|SKU",text,re.I):
                uncertain=True
            continue
        lines.append(text)
    return lines,uncertain

def page_bars(data,page):
    """Read vector Code 128, counting distinct symbols on one render only."""
    import zxingcpp
    from PIL import Image
    from io import BytesIO
    from .preview_worker import get_default_preview_worker
    result=get_default_preview_worker().render_standard_xps(data,page_index_0based=page-1,
                    display_width=1200,full_page=True,trim_margins=False,use_cache=False)
    if not result.ok:return []
    im=Image.open(BytesIO(result.png_bytes)).convert("RGB")
    return [r.text.strip().upper() for r in zxingcpp.read_barcodes(im)
            if "128" in str(r.format) and is_valid_tracking_no(r.text)]

def check_names(rec,lines):
    """Reuse an already-read full image. Do not replace a disputed name."""
    from .mdparse import parse_product_items
    from .product_evidence import eq
    if (rec.manual_verified or rec.erp_product or rec.is_archived_reloaded or rec.batch_state!="pending"
            or not any(i.sku for i in rec.items)):return
    def name(s):
        return re.sub(r"[\s,，.。·:：;；、()（）\[\]【】]","",normalize("NFKC",s))
    for text in lines:
        if not LABEL.match(text) or "SKU" not in text.upper():continue
        items,_=parse_product_items([text])
        if len(items)!=1 or not items[0].sku:continue
        item=items[0]
        matches=[old for old in rec.items if eq("sku",old.sku,item.sku)
                 and eq("specification",old.specification,item.specification)
                 and old.quantity and old.quantity==item.quantity and old.unit==item.unit]
        if (len(matches)==1 and name(matches[0].name) and name(item.name)
                and name(matches[0].name)!=name(item.name)):
            rec.product_issue="同一货号两处识别品名冲突，请核对原件"
            return True


def visible_page(xml):
    """Keep native labels on their visual line even when the driver splits runs."""
    from .mdparse import extract_page_glyphs_and_size, _group_visual_lines
    glyphs, w, h = extract_page_glyphs_and_size(xml, visible_only=True)
    visible = [(i, g) for i, g in enumerate(glyphs) if 0 <= g.x < w and 0 <= g.y <= h]
    lines = [" ".join(g.text for _, g in row) for _, row in _group_visual_lines(visible)]
    return glyphs, w, h, lines


def printed_numbers(lines, tracking_no):
    marks = {m[1].upper() for line in lines for m in NUMBER.finditer(line)}
    # Bare numeric strings can also be order or SKU identifiers.
    compact = ("".join(t.split()) for t in lines)
    plain = {t.upper() for t in compact if is_valid_tracking_no(t) and
             (re.match(r"[A-Za-z]", t) or t == tracking_no)}
    return marks, plain


def read(rec,data,part,xml,resources,*,ocr=False,images=None,refresh=False,handoff=None,verified_digest="",initial=False):
    from .mdparse import has_detail_notice,DETAIL_NOTICE
    from .image_xps import extract_page_images_with_names, has_image_reference, markup_bytes
    from .waybill_numbers import check_ocr_fields, compare_page, reuse_decision
    markup = markup_bytes(xml)
    has_images = has_image_reference(markup)
    page = visible_page(xml)
    glyphs,w,h,lines = page
    native=has_detail_notice(lines) or any(TITLE.fullmatch("".join(t.split())) for t in lines)
    # Only defer decoding on the automatic pass over the very same bitmap.
    detected=None
    if not (ocr and not refresh and not native and not glyphs and images is not None
            and len(images)==1 and reuse_decision(rec,verified_digest)):
        detected=compare_page(rec,data,part,xml,resources,images,fill_missing=True,page=page,initial=initial)
    rec.detail={"checked":True}
    if not glyphs and has_images and not ocr:
        rec.detail={}
    if not native and not (ocr and has_images) and rec.product_issue!=DETAIL_NOTICE:
        return False
    # A repeated parse of an ordinary bitmap should not run a second full-page
    # OCR pass. Cache only a negative classification, never the text or image.
    cache_key = None
    if ocr and not native and rec.product_issue != DETAIL_NOTICE and rec.file_sha256:
        from .ocr_engine import get_default_ocr_manager
        manager = get_default_ocr_manager()
        # A previous, complete local result cannot vouch for a later partial crop.
        fields = [(i.name,i.sku,i.specification,i.quantity,i.unit) for i in rec.items]
        revision = sha256(repr((manager.cache_identity(),fields,rec.product_issue,
                                rec.product_source)).encode()).hexdigest()
        cache_key = (rec.file_sha256, rec.page_index, "no-detail:" + revision)
        if refresh:
            manager.cache_put(cache_key, False)
        elif manager.cache_get(cache_key) is True:
            return False
    if images is None:
        images=extract_page_images_with_names(data,part,xml,resources)
    uncertain=False
    raster=False
    positioned=[]
    labels=[]
    complete=True
    if ocr:
        for _,raw in images:
            im=images.open(raw)[0]
            if im is None:
                complete=False
                continue
            if im.width<220 or im.height<100:
                continue
            # The normal ROI is insufficient for a full-page attachment or a mixed sheet.
            if (not native and im.height>=im.width*.16) or im.height>=im.width*.55:
                if handoff and not refresh and not native and not glyphs and len(images)==1:
                    extra,low=raster_lines(im, handoff=handoff, rec=rec)
                else:
                    extra,low=raster_lines(im)
                if isinstance(extra,RasterLines):
                    labels.extend(text for text, _, _, score in extra.rows if score >= .94)
                if not glyphs and len(images)==1 and isinstance(extra,RasterLines):
                    from .waybill_layout import analyze_xps_visual_hints
                    hints=analyze_xps_visual_hints(xml,page_width=w,page_height=h)
                    if len(hints.image_boxes)==1 and hints.full_page_image_sources and h>0:
                        box=hints.image_boxes[0]
                        positioned=[(t,(1000*box.y+y*box.h)/h,(1000*box.y+b*box.h)/h,s)
                                    for t,y,b,s in extra.rows]
                if extra:
                    lines.extend(extra)
                    raster=True
                else:
                    complete=False
                uncertain |= low
    lines=[normalize("NFKC",line).strip() for line in lines if line.strip()]
    notice=has_detail_notice(lines) or rec.product_issue==DETAIL_NOTICE
    compact=["".join(t.split()) for t in lines]
    titles=[i for i,t in enumerate(compact) if TITLE.fullmatch(t)]
    disputed=bool(labels) and check_ocr_fields(rec,labels,detected)
    if not notice and not titles:
        if disputed:
            # Return a change so background work also persists the warning.
            return True
        if raster and complete:
            evidence=[t for t,y,b,_ in positioned if 450<=y<b<=840] if positioned else lines
            if not uncertain and check_names(rec,evidence):
                return True
            if positioned:
                from .label_rows import reconcile
                if reconcile(rec,positioned,uncertain=uncertain):
                    return True
        if cache_key and complete and raster and not uncertain:
            manager.cache_put(cache_key, True)
        return False
    sheet=not notice
    if sheet and (len(titles)!=1 or titles[0]>5 or any(re.match(
            r"^(?:收件(?:人|方|信息)?|寄件(?:人|方|信息)?|收方|寄方|收货地址|收件地址|收|寄)(?:[:：]|$)",t) for t in compact)):
        return False
    role="sheet" if sheet else "main"
    marks,plain=printed_numbers(lines,rec.tracking_no)
    printed=marks|plain
    # Pairing a detail sheet always needs the actual numbers and their count.
    if detected is None:
        detected=compare_page(rec,data,part,xml,resources,images)
    printed.discard(detected.parent)
    symbols=set(detected.symbols)
    codes=len(detected.symbols)
    digest=sha256(xml)
    for _,raw in images:
        digest.update(sha256(raw).digest())
    if not detected.matching_pair and b"Path" in markup and (markup.count(b"Path")>20 or not (printed or symbols)):
        bars=page_bars(data,rec.page_index)
        symbols.update(bars)
        codes=max(codes,len(bars))
    candidates=printed|symbols
    number=next(iter(candidates)) if len(candidates)==1 else ""
    valid=bool(number and is_valid_tracking_no(number) and (printed or (not sheet and (codes>=2 or rec.tracking_no.upper()==number)))
               and (not rec.tracking_no or rec.tracking_no.upper()==number))
    if any(re.match(r"^(运单号码?|快递单号|物流单号)\s*:",s) and not NUMBER.search(s) for s in lines):
        valid=False
    if not marks and number.isdigit() and not symbols and not any(
            re.search("快递|速递|物流|速运",t) for t in compact):
        valid=False
    if number and is_valid_tracking_no(number) and not rec.tracking_no and (printed or valid):
        rec.tracking_no=number
        _,_,carrier=identify_carrier_and_tracking(number)
        if carrier not in UNCONFIRMED_CARRIERS:
            rec.carrier=carrier
        rec.review_reasons=[s for s in rec.review_reasons if s!="缺失运单号" and not
            (s=="快递待确认/未知" and rec.carrier not in UNCONFIRMED_CARRIERS)]
    for key,title in (("shop_name","店铺|店名|店铺名称|商家名称"),("shop_platform","平台"),
                      ("parcel_ref","包裹号"),("label_wave","批次|波次")):
        vals={m[1] for t in lines for m in re.finditer(r"(?:"+title+r")\s*:\s*([\w.-]{1,32})",t)}
        if val:=getattr(rec,key):
            vals.add(val)
        if len(vals)>1:
            valid=False
        elif vals:
            setattr(rec,key,vals.pop())
    info={"role":role,"number":number,"fingerprint":digest.hexdigest(),"raster":raster}
    if sheet:
        pages={(int(m[1]),int(m[2])) for t in compact if (m:=PAGE.fullmatch(t))}
        for i in titles:
            if m:=re.search(r"(\d+)页?[,，]?(?:/共?|共)(\d+)",compact[i]):
                pages.add((int(m[1]),int(m[2])))
        index,total=next(iter(pages),(1,1))
        if len(pages)>1 or not 1<=index<=total<=100 or (not pages and any("续页" in s or re.search("第[0-9]+页",s) for s in compact)):
            valid=False
        info.update(index=index,total=total)
        items=products(lines[titles[0]+1:])
        if not items and any("共" in t and "件" in t for t in lines):
            from .size_lines import block
            sized=block(lines[titles[0]+1:],(rec.recipient,rec.address,rec.privacy_phone,rec.tracking_no))
            if sized and not sized.reason and all(i.name and i.quantity for i in sized.items):
                items=sized.items
        rec.items=items
        rec.sku="、".join(dict.fromkeys(x.sku for x in items if x.sku))
        rec.product_info="；".join(x.text for x in items)
        rec.product_source="商品详单"+(" · 本机 OCR" if raster else " · 原文")
        rec.product_issue="" if items else "详单商品行或数量不完整"
        rec.add_review_reason(PENDING)
        rec.selected=False
        if pages:
            rec.is_multi_piece=False
            rec.piece_index=rec.piece_total=0
    elif not rec.erp_product and not rec.manual_verified:
        # An unlabelled footer or a lonely page counter is not a product.
        rec.items=[x for x in rec.items if (x.name and type(x.quantity) is int and x.quantity>0
                   and not UNSAFE.search(x.name) and not x.name.isdigit())]
        if not rec.items:
            rec.product_info=rec.sku=""
            rec.product_issue=DETAIL_NOTICE
        else:
            rec.product_info="；".join(x.text or x.name for x in rec.items)
            rec.product_issue=""
    info["valid"]=bool(valid and not uncertain and not rec.detail_warning
                       and "面单来源、批次冲突" not in rec.review_reasons)
    if not info["valid"] and (sheet or len(candidates)>1):
        rec.add_review_reason(BAD)
        if rec.product_issue == DETAIL_NOTICE:
            rec.product_issue = rec.detail_warning
    rec.detail=info
    return True
