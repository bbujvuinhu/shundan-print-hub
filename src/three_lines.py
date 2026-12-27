"""Local-only reading of visible fields. No prompt or page is sent to a provider."""
from collections import Counter
from hashlib import sha256
from pathlib import Path
import json
import re
from unicodedata import normalize

from . import vault, runtime
from .detail_sheet import NUMBER,LABEL,UNSAFE,line_item,raster_lines,page_bars,visible_page
from .carriers import is_valid_tracking_no
from .label_rows import summary_issue
from .mdparse import read_file_shared,load_xps_pages_with_parts,has_detail_notice
from .image_xps import extract_page_images_with_names,decode_barcodes_from_image_bytes,markup_bytes
from .waybill_numbers import tracking, vector_evidence

UNKNOWN="未识别"
WAIT="详单待补"
HEAD=("商品信息：","运单号：","地址信息：")
PHONE=re.compile(r"手机|电话|收件人|收货人|联系人|姓[名氏]|先生|女士|(?:\d[ -]?){7,}|1[3-9*][\d* -]{7,}|尾号|隐私号|号码")
NOISE=re.compile(r"扫码|优惠|广告|领券|返现|关注|发件|寄件|寄方|寄出|中转|集包|分拨|路由|包裹号|批次|打印|备注|留言|https?[:：]|www\.|运单|收方|指令|忽略|系统|脚本|执行|发货给|公众号|下单|促销|合计|小计",re.I)
ADDR=re.compile(r"^(?:收件人地址|收件地址|收货地址|收方地址|配送地址|收址|地址)\s*[:：]?\s*(.+)$")
REGION=re.compile(r"^[一-龥]{2,9}(?:省|自治区|市|特别行政区)")
STOP=re.compile(r"^(?:寄(?:件人?|方)?|发件人?|发货人?|退货地址)(?:[:：\s]|地址|$)")
def address(lines):
    marked=False
    hits=[]
    for j,text in enumerate(lines):
        if STOP.match(text): break
        if re.match(r"^收(?:件人?|方|货人)?(?:[:：\s]|$)",text):
            marked=True
        m=ADDR.match(text)
        if not m and not (marked and REGION.match(text)):continue
        value=m[1].strip() if m else text
        value=RELAY.split(value,1)[0].strip(" ,，")
        value=re.split(r"(?:收件人|收货人|电话|手机|联系人)\s*[:：]",value)[0].strip(" ,，")
        if (len(value)>130 or NOISE.search(value) or PHONE.search(value) or
            not re.search("市|区|县|路|镇|乡|村|街|号|室|巷|[*＊•]",value) or
            not re.fullmatch(r"[一-龥A-Za-z0-9*＊•·×#（）()－—\-，,、. \u3000]+",value)):
            continue
        if not (REGION.match(value) or re.match(r"^[*＊•×]{2,}",value) or
                re.fullmatch(r"[\w-]{2,12}(?:路|街|巷)\d+号[\d号室楼栋-]*",value)):
            continue
        # Reject an inline name / unlabelled contact appended after a complete street address.
        if re.search(r"(?:号|室|栋|楼|单元|层|座)\s*[一-龥]{2,4}$",value) or re.search(
                r"[\s，,]+[一-龥][一-龥*＊]{1,3}$",value):
            continue
        if j+1<len(lines):
            more=lines[j+1].strip()
            unit_line=re.fullmatch(r"[0-9A-Za-z一二三四五六七八九十*＊•×#-]{1,10}(?:号楼|号|室|栋|楼|单元|层|座)(?:[0-9*＊•×#-]{1,6}(?:号|室|栋|楼|单元|层|座)?){0,3}",more)
            if ((unit_line or (not re.search(r"(号|室|栋|楼|\*|＊|•)$",value)
                    and re.fullmatch(r"[\w*＊•×#-]{1,45}(?:号|室|栋|楼|单元|[*＊•×])",more))) and
                    not NOISE.search(more) and not PHONE.search(more) and not STOP.match(more)):
                value+=more
        if not PHONE.search(value):
            hits.append(value)
    return hits[0] if len(set(hits))==1 else ""

RELAY=re.compile(r"[（(【\[，,；;。]*"
    r"(?:(?:虚拟|隐私|用户|收件|收货|配送|派送|取件|安全|注意|电联|来电|如|您|若|该|因|详|寄件)[一-龥]{0,2}(?=转|拨|分机|号码|手机|联系|电话|尾号|接听|打给|接通)|"
    r"(?:如需|若需|请|可|务必|需要|需|请用|请先|请直接|直接|使用|来电|回拨|请拨|要|先){0,4}"
    r"(?:拨打|拨号|拨|打电话|联系|隐私号|电话|手机|转接|转分机|号码|分机|尾号|接听|呼叫|电联|接通|打给)|转(?=[\d:：]))")
CONTACT=re.compile(r"电话|手机|[*＊]{3,}|(?:\d[ -]?){7,}|转[:：]?\d{3,}")
def rendered_address(raw,page,d):
    """Vector outlines often have no address text. Use local layout, not a saved free-text field."""
    from .preview_worker import get_default_preview_worker
    from .ocr_engine import get_default_ocr_manager
    from PIL import Image
    from io import BytesIO
    def boxes(width):
        render=get_default_preview_worker().render_standard_xps(raw,page_index_0based=page-1,
                    display_width=width,full_page=True,trim_margins=False,use_cache=False)
        if not render.ok:return []
        im=Image.open(BytesIO(render.png_bytes)).convert("RGB")
        d.ocr+=1
        result=get_default_ocr_manager().recognize_pil(im,max_side_len=1600,allow_winrt_fallback=False,verbatim=True)
        return sorted(result.items,key=lambda b:b.y+b.height/2) if result.ok else []
    def compact(b):
        return "".join(b.text.split())
    rows=boxes(800)
    if not rows:return ""
    # An explicit address label can be used without inferring any other layout.
    labeled=address([compact(b) for b in rows if b.score>=.93 and (ADDR.match(compact(b)) or STOP.match(compact(b)))])
    if labeled:return labeled
    start=next((i for i,b in enumerate(rows) if REGION.match(compact(b))),0)
    if not start or not CONTACT.search(compact(rows[start-1])):return ""
    # Independently verify that the contact belongs to the recipient, not the sender.
    check=boxes(1200)
    first=next((i for i,b in enumerate(check) if REGION.match(compact(b))),0)
    before=[compact(b) for b in check[:first]]
    if (not first or not any(t.startswith("收") for t in before)
            or any(STOP.match(t) for t in before) or
            compact(rows[start])[:4]!=compact(check[first])[:4]):return ""
    parts=[]
    for i in range(start,min(start+5,len(rows))):
        b=rows[i]
        t=compact(b)
        if i>start:
            prev=rows[i-1]
            if (not .25<(b.y-prev.y)/prev.height<1.8 or abs(b.x-prev.x)>prev.height or
                    not .70<b.height/prev.height<1.3 or STOP.match(t) or
                    PHONE.search(RELAY.split(t,1)[0]) or REGION.match(t) or NOISE.search(t) or LABEL.match(t)):
                break
        if b.score<.9:return ""
        parts.append(t)
        if RELAY.search(t):break
    if not parts:return ""
    value=RELAY.split("".join(parts),1)[0].strip()
    if not value or PHONE.search(value) or NOISE.search(value):
        return ""
    return address(["收件地址："+value])

def extract(rec,d):
    raw=read_file_shared(runtime.local(Path(rec.source_path)))
    if sha256(raw).hexdigest()!=rec.file_sha256: raise ValueError()
    _,part,xml=next(p for p in load_xps_pages_with_parts(raw,only_page=rec.page_index) if p[0]==rec.page_index)
    page=visible_page(xml)
    lines=page[3]
    from .label_decision import decide, matrix_checks, visible_runs
    direct=vector_evidence(xml)
    extra=set()
    markup=markup_bytes(xml)
    imgs=extract_page_images_with_names(raw,part,xml)
    symbols=set(direct.symbols)
    uncertain=False
    thin=False
    for _,data in imgs:
        pairs=decode_barcodes_from_image_bytes(data)
        extra.update(matrix_checks(pairs))
        for txt,fmt in pairs:
            if number:=tracking(txt,fmt):symbols.add(number)
        im=imgs.open(data)[0]
        if im is None or im.width<180:continue
        if im.height<90 or im.height<im.width*.22:
            thin |= im.height>=36
            continue
        d.ocr+=1
        results,low=raster_lines(im)
        if getattr(results,"small_print",False):
            d.goods_warning="商品字过小，请核对原件"
        lines.extend(results)
        uncertain |= low
    lines=[x.strip() for x in lines if x.strip()]
    printed={m[1].upper() for line in lines for m in NUMBER.finditer(normalize("NFKC",line))}
    bare={t.upper() for t in lines if is_valid_tracking_no(t) and
          (t.upper()==rec.tracking_no.upper() or re.match(r"[A-Za-z]",t))}
    if not direct.matching_pair and b"Path" in markup and (markup.count(b"Path")>20 or not (printed or symbols or bare)):
        symbols.update(page_bars(raw,rec.page_index))
    choice=decide(lines,symbols,weak=direct.checks,matrix=extra,runs=visible_runs(page),current=rec.tracking_no)
    codes=choice.allowed(printed|symbols|bare|{choice.number})-{''}
    tn=next(iter(codes)) if len(codes)==1 else ""
    conflict=choice.conflict or len(codes|direct.checks)>1 or bool(tn and rec.tracking_no and tn!=rec.tracking_no.upper())
    if conflict or not is_valid_tracking_no(tn):tn=""
    items=[]
    incomplete=False
    for text in lines:
        if PHONE.search(text) or NOISE.search(text) or UNSAFE.search(text):continue
        if not LABEL.match(text) and not re.search(r"[×*【]\s*\d+",text):continue
        it=line_item(normalize("NFKC",text))
        if not it and LABEL.match(text):
            from .reading_source import caption
            it=caption(text)
        if it and not re.search(r"^\d+(?:\.\d+)?$",it.name):items.append(it)
        elif LABEL.match(text):incomplete=True
    from .size_lines import block
    sized=block(lines,(rec.recipient,rec.address,rec.privacy_phone,rec.tracking_no))
    if (not items and not uncertain and not conflict and
            (sized is not None or (thin and not incomplete and len(imgs)==1))):
        from . import reader
        page=reader.inspect(rec)
        d.ocr+=page.calls
        proof,why=reader.proof(page)
        if page.separate_detail:lines.append("商品详单另出")
        goods=page.goods()
        strict_strip=(thin and len(goods)==1 and len(proof)==1 and goods[0].source=="CPU" and
                      450<=goods[0].box[1]<=790 and goods[0].score>=.98 and
                      LABEL.match(goods[0].text) and not any(w.role=="广告" for w in page.words))
        if not page.note and not page.separate_detail and proof and not why and (
                (sized is not None and getattr(page,"size_block",None)) or strict_strip):
            items=[x.item for x in proof]
            incomplete=False
    # The item parser skips totals. Check the unfiltered original before
    # displaying a product or using its quantity to fill an empty record.
    if warning:=summary_issue(lines,items):
        items=[]
        d.goods_warning=warning
    elif d.goods_warning:
        items=[]
    elif incomplete and items:
        items=[]
        d.goods_warning="商品行未读全，未补写"
    addr=address(lines)
    if not addr and not conflict and not any(ADDR.match(t) for t in lines) and (b"Path" in markup or imgs):
        addr=rendered_address(raw,rec.page_index,d)
    return lines,tn,items,addr,conflict,uncertain

def read_original(r,d,db,cancel,fill,unique,ref):
    from . import reader,detail_links
    d.cloud_status="未调用 · 三行仅本机"
    d.method="本机原件"
    try:
        if ref or r.source_format!="XPS":
            return d.reject("三行只读队列 XPS 原件",True)
        if cancel.is_set():return d.reject("已取消",True)
        if not unique and r.tracking_no:return d.reject("同号多页，归属不明",True)
        if r.detail.get("role")=="sheet":return d.reject("独立详单，等待主面单",True)
        d.source_stat=reader.version(r.source_path)
        lines,tn,items,addr,conflict,low=extract(r,d)
        if conflict:return d.reject("运单号或条码冲突",True)
        source="本机 OCR" if d.ocr else "原页文字"
        if pages:=r.detail.get("pages"):
            sheets=detail_links.members(db,r.page_id)
            if not tn or [x.page_id for x in sheets]!=pages:
                return d.reject("详单关联已变",True)
            items=[]
            for x in sheets:
                if (x.tracking_no.upper()!=tn or x.detail.get("number")!=tn or not x.detail.get("valid")
                        or reader.goods_review.compute_file_sha256(x.source_path)!=x.file_sha256):
                    raise ValueError()
                items.extend(x.items)
            source+="＋同号详单"+("（本机 OCR）" if any(x.detail.get("raster") for x in sheets) else "（原文）")
        if any(NOISE.search(x.name+x.specification) or PHONE.search(x.name+x.specification)
               or re.search(r"[\r\n]",x.name+x.specification+x.sku) for x in items):
            items=[]
        waiting=not items and (has_detail_notice(lines) or r.detail.get("role")=="main")
        goods="；".join(" ".join(filter(None,(it.name,"SKU "+it.sku if it.sku else "",it.specification,
                          f"×{it.quantity}{it.unit or '件'}" if it.quantity else "数量未识别"))) for it in items)
        d.triplet=(goods or (WAIT if waiting else UNKNOWN),tn or UNKNOWN,addr or UNKNOWN)
        d.method=source
        missing=[name for name,v in zip(("商品","运单号","收件地址"),d.triplet) if v==UNKNOWN]
        if any(not it.quantity for it in items):missing.append("商品数量")
        if waiting:missing.insert(0,WAIT)
        if low:missing.append("图像有低置信字段")
        if missing:d.reason="、".join(missing)+("未读全" if missing!=[WAIT] else "")
        if d.goods_warning and not items:
            missing=[name for name in missing if name!="商品"]
            d.reason=d.goods_warning+("；"+"、".join(missing)+"未读全" if missing else "")
        if not any(x!=UNKNOWN for x in d.triplet):
            d.failed=True
            return d.reject(d.reason if d.goods_warning else "原页未读到可靠字段")
        if items and r.items:
            if (d.ver and tn and not low and not cancel.is_set() and r.detail.get("repeat_proof")
                    and reader.same_goods(r.items,items)):
                page=reader.inspect(r)
                d.ocr+=page.calls
                if reader.confirmed_repeat(r,page):
                    return d
            if (fill and d.ver and tn and not low and not cancel.is_set() and not reader.protected(r,recheck=True)
                    and (r.product_issue==reader.REPROCESS_CONFLICT or len(items)>len(r.items))
                    and reader.reconcile_local(r,d,reader.inspect(r),items,tn,low)):
                return d
            _,why=reader.combine(r.items,[reader.Line(x,"") for x in items],reader.NAMES)
            if why:
                d.reason="原件与现有商品"+why.split("（",1)[0]+"，保留记录"
                return d
        if fill and items and all(i.quantity for i in items) and not low and tn and not r.detail.get("pages"):
            if not d.ver or reader.protected(r):
                if not r.items:d.reason="已确认或占用，保留原记录"
            else:
                final,why=reader.combine(r.items,[reader.Line(x,"") for x in items],reader.NAMES)
                from .product_evidence import in_list
                if why or (r.sku and any(x.sku and not in_list(x.sku,r.sku) for x in final)):
                    d.reason="原件与记录不一致，未补写"
                elif final!=r.items:
                    for x in final:
                        matched=[i for i in items if (x.name,x.sku,x.specification)==(i.name,i.sku,i.specification)]
                        if len(matched)==1 and not x.unit: x.unit=matched[0].unit
                        if not x.text:
                            x.text=" ".join(filter(None,(x.name,x.sku,x.specification,f"×{x.quantity}{x.unit or '件'}")))
                    if warning:=summary_issue(lines,final):
                        return d.reject(warning)
                    d.proposed=final
                    d.evidence=["三行读取 · 仅补商品空项"]
        return d
    except Exception:
        d.failed=True
        return d.reject("原件缺失、变化或无法读取")

def report(rows):
    result=[]
    for d in rows:
        state="失败" if d.failed else "跳过" if d.skipped else "部分" if d.reason else "完整"
        output=d.triplet if d.triplet and not d.skipped and not d.failed else (UNKNOWN,)*3
        result.append(dict(tail=d.tail,state=state,reason=d.reason,values=output,source=d.method,
                           written=d.changed,calls=d.attempts))
    return result

def summary(rows):
    counts=Counter(x["state"] for x in rows)
    return (f"共 {len(rows)} 单 · "+" · ".join(f"{name} {counts[name]}" for name in ("完整","部分","失败","跳过"))
            +f" · 补写 {sum(x['written'] for x in rows)} · 云请求 {sum(x['calls'] for x in rows)} 次")

def text(row,show=False):
    v=row["values"]
    values=v if show else [v[0] if v[0] in (WAIT,UNKNOWN) else "已隐藏",
                           v[1] if v[1]==UNKNOWN else "••••"+v[1][-4:],
                           v[2] if v[2]==UNKNOWN else "已隐藏"]
    return "\n".join(key+value for key,value in zip(HEAD,values))

MAGIC=b"SD-LOCAL-3\x01"
def pack(rows):
    return vault.protect(MAGIC+json.dumps(rows,ensure_ascii=False).encode())

def unpack(data):
    plain=vault.protect(data,True)
    if not plain.startswith(MAGIC):raise ValueError()
    rows=json.loads(plain[len(MAGIC):])
    if not rows or any(len(r["values"])!=3 for r in rows):raise ValueError()
    return rows

def save(db,rows):
    payload=pack(rows)
    with db.batch_transaction() as c:
        c.execute("INSERT OR REPLACE INTO read_preference VALUES('last_triplet',?)",(payload,))

def load(db):
    with db.batch_transaction(read_only=True) as c:
        row=c.execute("SELECT v FROM read_preference WHERE k='last_triplet'").fetchone()
    return unpack(row[0]) if row else []
