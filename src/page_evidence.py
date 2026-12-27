"""One local coordinate system (0..1000). Never forward a sheet to a model."""
from dataclasses import dataclass,field
from hashlib import sha256
from concurrent.futures import Future
from collections import OrderedDict
import io
import re
import threading
import time
from PIL import Image,ImageOps
from .ai_snapshot import clean
from .mdparse import extract_page_glyphs_and_size,load_xps_pages_with_parts,read_file_shared
from .goods_review import private_crop,match_line,png_only,small_caption
from .ocr_engine import get_default_ocr_manager, OcrRunResult, OcrTextItem

AD=re.compile(r"广告|扫码|优惠|领券|立减|满\s*\d+\s*减|元|[￥¥$]|返现|限时|折扣|红包|二维码|https?[:：]|www\.|关注|指令|忽略|执行|发货给|打印|脚本|system|prompt|下单|促销",re.I)
PRIVATE=re.compile(r"电话|姓名|收件|发件|寄件|手机|地址|先生|女士|联系|街道|路\d|省|市|县|区|村|栋|楼|室|[0-9*]{7,}")
GOODS=re.compile(r"^(?:商品(?:名称|明细)?|货品|品名|品目|内装|货号|物品|数量|件数|规格|明细|SKU)[:： ]|[×*x]\s*\d+|【\d+件】",re.I)
ROLES=("商品/数量","运单","订单","收件","寄件","备注","条码","二维码","广告","页脚","来源","批次","未分类")
LOCK=threading.RLock()


def merchant(rec):
    platform,store=rec.shop_platform,rec.shop_name
    if not platform or not store or not platform.strip() or not store.strip():
        return ""
    return sha256(repr((platform,store)).encode()).hexdigest()


def caption_pair(boxes, source, top, height):
    """Only recognise two overlapping boxes inside a small local product strip.

    The second fragment must be a complete quantity expression. The joined line
    is for local layout matching only. Never extend the permitted cloud crop.
    """
    if len(boxes)!=2 or source!="CPU" or not (450<top<790 and 0<height<=160):
        return None
    a,b=sorted(boxes,key=lambda word:word.x)
    h=min(a.height,b.height)
    if (min(a.score,b.score)<.98 or h<16 or max(a.height,b.height)>1.12*h or
            abs(a.y-b.y)>.12*h or not (-.55*h <= b.x-a.x-a.width < 0) or
            b.x<a.x+.8*a.width or b.width<2*h):
        return None
    prefix,suffix=("".join(word.text.split()) for word in (a,b))
    if not (re.fullmatch(r"(?:品目|内装|货品)[:：][一-龥]{2,16}[（(][一-龥A-Za-z]{1,8}[）)]",prefix)
            and re.fullmatch(r"(?:计|共)[1-9][0-9]{0,2}件",suffix)):
        return None
    if AD.search(prefix) or PRIVATE.search(prefix):
        return None
    y=min(a.y,b.y)
    return OcrTextItem(prefix+suffix,a.x,y,b.x+b.width-a.x,
                       max(a.y+a.height,b.y+b.height)-y,min(a.score,b.score))


def classify(text,y):
    s=text.strip()
    if AD.search(s):
        return "广告"
    if re.search("订单|交易号",s):
        return "订单"
    if re.search("运单|物流号",s) or re.fullmatch(r"[A-Za-z]{0,4}\d{9,22}",s):
        return "运单"
    if re.match("^(平台|店铺)",s):
        return "来源"
    if re.match("^(发件|寄|发方)",s):
        return "寄件"
    if (s.startswith("收") and not re.match(r"收(?:件|货|方|信|款|单|取|到|[:：\s])",s)
            and GOODS.search(s) and not PRIVATE.search(s)):
        return "商品/数量"
    if re.match("^(收|用户|买家)",s) or PRIVATE.search(s):
        return "收件"
    if re.match("^(备注|留言|卖家备注)",s):
        return "备注"
    if re.match("^(货位|库位|仓位)",s):
        return "未分类"
    if re.match("^(波次|批次)",s):
        return "批次"
    if GOODS.search(s) or re.fullmatch(r"[一-龥]{2,16}\s*【\s*件】",s):
        return "商品/数量"
    return "页脚" if y>875 else "未分类"


@dataclass(frozen=True)
class Word:
    role:str
    text:str
    box:tuple
    score:float
    source:str


@dataclass
class Sheet:
    width:int
    height:int
    source:str
    words:list=field(default_factory=list)
    crop:bytes=field(default=b"",repr=False)
    visible:str=""
    note:str=""
    calls:int=0
    elapsed:int=0
    shape:str=""
    duplicate:str=""
    merchant:str=""
    separate_detail:bool=False
    totals:list=field(default_factory=list)
    uncertain_total:bool=False
    summary_guard:str|None=None
    small_print:bool=False

    def add(self,s,rect,confidence,source,role=None):
        s=" ".join(str(s).split())
        box=tuple(max(0,min(1000,round(v))) for v in rect)
        role=role or classify(s,box[1])
        if role in ("运单","订单"):
            s="•••• "+s[-4:] if len(s)>6 else "已遮盖"
        elif role in ("条码","二维码","收件","寄件","备注") or PRIVATE.search(s):
            s="本机已读 · 已遮盖"
        elif role in ("未分类","页脚") and not re.search("速递|快递|合成|演练",s):
            s="已遮盖"
        elif role=="商品/数量" and len(s)<=80:
            pass
        else:
            s=clean(s)
        self.words.append(Word(role,s,box,confidence,source))

    def sized(self,rows,rec,source):
        from .size_lines import block
        # Parse before privacy redaction, store only checked product fields, never source lines.
        found=block([r[0] for r in rows],(rec.recipient,rec.address,rec.privacy_phone,rec.tracking_no))
        if found is None:return
        selected=rows[found.start:found.stop]
        if (getattr(self,"size_block",None) is not None or not selected
                or any(not .95<=score<=1 for _,top,score in selected)
                or any(b[1]-a[1]>110 for a,b in zip(selected,selected[1:]))):
            self.note="商品行位置、来源或置信度待核"
            self.size_block=found
            self.size_top=round(selected[0][1]) if selected else 0
            self.size_source=source
            self.crop=b""
            return
        self.size_block=found
        self.size_source=source
        self.size_top=round(selected[0][1])
        self.crop=b""

    def goods(self):
        return [w for w in self.words if w.role=="商品/数量" and w.score>=.75]

    def raster(self,im,rec,viewport=(0,0,1000,1000),allow=True,source="CPU",*,handoff=None):
        import zxingcpp
        x,y,w,h=viewport
        def rect(left,top,width,height):
            return x+w*left/im.width,y+h*top/im.height,x+w*(left+width)/im.width,y+h*(top+height)/im.height
        symbols=zxingcpp.read_barcodes(im)
        for code in symbols:
            p=code.position
            self.add("",rect(p.top_left.x,p.top_left.y,p.bottom_right.x-p.top_left.x,p.bottom_right.y-p.top_left.y),
                     1,"ZXing","二维码" if "QR" in str(code.format) else "条码")
        if not allow or im.width<36 or im.height<12:
            return
        # Uniform white is a proof of absence. Faint or sparse ink still gets OCR.
        if im.mode in ("RGB","L") and all(lo==255 for lo,hi in (
                [im.getextrema()] if im.mode=="L" else im.getextrema())):
            if y>450 and h<250:
                self.duplicate=sha256(bytes([255])*1280).hexdigest()
            return
        result = strip_result(rec, im) if not symbols and source == "CPU" else None
        if result is None:
            self.calls += 1
            if (handoff and source=="CPU" and im.mode=="RGB" and min(w,h)>=900
                    and len(symbols)==1 and symbols[0].text.strip()==rec.tracking_no):
                result = handoff.read(rec, im, capture=True)
            else:
                result = get_default_ocr_manager().recognize_pil(
                    im if im.mode=="RGB" else im.convert("RGB"),
                    max_side_len=1600, allow_winrt_fallback=False, verbatim=True)
        if not result.ok:
            self.note="本机 OCR 未能读取本区"
            return
        if source=="CPU" and not symbols:
            from .image_xps import confirm_size_strip
            result,extra=confirm_size_strip(im,result)
            self.calls+=extra
        # OCR often separates a name, qualifier and count. Only join co-linear fragments.
        boxes=[]
        for word in sorted(result.items,key=lambda b:(round((b.y+b.height/2)/16),b.x)):
            old=boxes[-1] if boxes else None
            if old and abs(old.y-word.y)<.36*min(old.height,word.height) and -.4*old.height<word.x-old.x-old.width<1.4*old.height:
                top=min(old.y,word.y)
                boxes[-1]=OcrTextItem(old.text+word.text,old.x,top,word.x+word.width-old.x,
                    max(old.y+old.height,word.y+word.height)-top,min(old.score,word.score))
            else:
                boxes.append(word)
        if (not symbols and source=="CPU" and 0<h<240 and 400<y<780
                and len(boxes)==1 and boxes[0].score<.90 and boxes[0].x>im.width*.42
                and not GOODS.search(boxes[0].text)):
            # An unreadable, right-aligned short strip can be upside-down.
            # Never transmit a rotated strip. Its position stays in page coordinates.
            self.calls+=1
            retry=get_default_ocr_manager().recognize_pil(im.convert("RGB").rotate(180),
                  max_side_len=1600,allow_winrt_fallback=False,verbatim=True)
            if retry.ok and len(retry.items)==1:
                b=retry.items[0]
                if b.score>=.96 and GOODS.search(b.text) and not PRIVATE.search(b.text) and not AD.search(b.text):
                    self.small_print |= small_caption(b.text,b.width)
                    self.add(b.text,rect(im.width-b.x-b.width,im.height-b.y-b.height,b.width,b.height),b.score,"本机旋转 OCR")
                    return
        from .mdparse import has_detail_notice
        from .product_evidence import totals
        # The existing numeric total is specific to 件. A different or ambiguous
        # total must also constrain post-print reads, before the text is redacted.
        from .label_rows import confirmed_rows, needs_summary_check, summary_key
        if needs_summary_check(b.text for b in boxes):
            single = (self.summary_guard is None and source=="CPU" and min(w,h)>=900
                      and len(symbols)==1 and symbols[0].text.strip()==rec.tracking_no)
            items = confirmed_rows(rec,result) if single else []
            self.summary_guard = summary_key(items) if items else ""
        for b in boxes:
            count = totals([b.text])
            if count and not .98 <= b.score <= 1:
                self.uncertain_total = True
            self.totals.extend(count)
        self.separate_detail |= has_detail_notice(b.text if b.score >= .90 else "?" for b in boxes)
        self.sized([(b.text,rect(b.x,b.y,b.width,b.height)[1],b.score) for b in boxes],rec,source)
        pair=None if symbols else caption_pair(boxes,source,y,h)
        for b in ([pair] if pair else boxes):
            self.small_print |= small_caption(b.text,b.width)
            self.add(b.text,rect(b.x,b.y,b.width,b.height),round(b.score,3),source)
        known=(rec.tracking_no,rec.recipient,rec.privacy_phone,rec.address)
        # A lone noun in a small strip is a visual clue, never an item or an upload.
        if source=="CPU" and 480<y<740 and 0<h<220 and not symbols and len(boxes)==1:
            from .goods_review import CATEGORY, PRIVATE as sensitive
            b=boxes[0]
            value="".join(b.text.split())
            if (b.score>=.98 and re.fullmatch("[一-龥]{2,12}",value) and CATEGORY.search(value)
                    and not any(v and v in value for v in (*known,rec.shop_name))
                    and not (AD.search(value) or PRIVATE.search(value) or sensitive.search(value))
                    and not re.search("店|商|客服|公司|厂|货|收件|收货|专营|批发|品牌|印章|实业|中心",value)):
                self._local_clue=(value,self.words[-1].box)
        safe=None if getattr(self,"size_block",None) else private_crop(im,boxes,known=known)
        if (not safe and source=="CPU" and not symbols and self.source=="XPS" and len(result.items)==1
                and len(boxes)==1 and self.words[-1].role=="未分类" and 480<y<700 and 0<h<=160
                and 0<=x<x+w<=1001 and 0<=y<y+h<=865):
            from .strip_gap import locate
            self.ink_gap = locate(im, viewport, self.words[-1], boxes[0], (*known,rec.shop_name))
        if (not safe and len(boxes)==2 and source=="CPU" and 480<y<790 and 0<h<=200
                and not symbols and 0<=x<x+w<=1001 and im.width*im.height<=3000000):
            from .xps_profile import pair as separated, overlap_hint
            joined = separated(boxes, known)
            hint = "" if joined else overlap_hint(boxes, known)
            if (joined or hint) and not pair:
                # Keep the split pieces entirely local. They never pass private_crop.
                head = min(self.words[-2:], key=lambda item:item.box[0])
                self.separate_count = (head, joined or hint, png_only(im.convert("L")),
                                       tuple(round(z, 2) for z in viewport), bool(hint))
        if safe and not self.crop:
            self.crop,self.visible=safe
            if (source == "CPU" and min(w,h) >= 900
                    and 0 <= x < x+w <= 1001 and 0 <= y < y+h <= 1001):
                # Retain only the already isolated line. Never cache the sheet image.
                self.product_strip = (self.crop, tuple(round(z, 2) for z in viewport))
        elif safe:
            self.crop=b""
            self.note="多处商品行，禁止外发"
        # A cropped product bitmap can be inspected locally even if there is no safe network proof.
        if .48<=y/1000<.84 and 0<h<=230 and not symbols and result.items and all(
                classify(b.text,y)=="商品/数量" and not PRIVATE.search(b.text) for b in boxes):
            self.local=png_only(im.convert("L"))
            if (source == "CPU" and len(boxes) == 1 and safe and self.crop == safe[0]
                    and 0 <= x < x+w <= 1001 and 0 < y < y+h <= 1001):
                self.product_strip = (self.local, tuple(round(z, 2) for z in viewport))
            elif (not safe and not self.crop and source == "CPU" and len(boxes) == 1
                  and 0 <= x < x+w <= 1001 and 0 < y < y+h <= 1001 and im.width*im.height <= 3000000):
                from .xps_profile import local_row
                word = self.words[-1]
                mark = boxes[0]
                if (word.score >= .97 and word.text == mark.text and local_row(word.text, scoped=True)
                        and not match_line(word.text) and mark.width >= len(word.text)*9
                        and 16 <= mark.height <= 160 and min(mark.x, mark.y) >= 1
                        and mark.x + mark.width < im.width and mark.y + mark.height < im.height):
                    self.local_band = (word, self.local, tuple(round(z, 2) for z in viewport))
        if y>450 and h<250:
            # Avoid training/holdout leakage of a repeated raster with changed headers.
            self.duplicate=sha256(im.convert("L").resize((64,20)).tobytes()).hexdigest()

    def finish(self,rec):
        self.words.sort(key=lambda a:(a.box[1],a.box[0]))
        if self.crop and self.totals:
            single=match_line(self.visible)
            if (not single or not single["qty"].isdigit() or len(self.goods())!=1 or
                    any(value!=int(single["qty"]) for value in self.totals)):
                self.crop=b""
        anchors=sorted({(a.role,round(a.box[1]/100)) for a in self.words if a.role in ("寄件","批次","运单","条码","收件")})
        self.anchors=anchors
        self.merchant=merchant(rec)
        key=[self.source,rec.shop_platform,rec.shop_name,rec.carrier,self.width,self.height,anchors]
        self.shape=sha256(repr(key).encode()).hexdigest()[:20]
        return self


def raw_sheet(rec):
    from . import raw_parser as raw
    data=rec.raw_payload
    text=raw._decode_raw_text(data,lang=rec.raw_lang)
    lang=rec.raw_lang
    page=Sheet(608,1040,lang)
    rows,codes,secondary=raw.printer_fields(text,lang)
    if lang=="TSPL":
        media=re.search(r"SIZE\s+(\d+)\s*mm,\s*(\d+)\s*mm",text,re.I)
        if media:
            page.width,page.height=max(1,int(media[1])*8),max(1,int(media[2])*8)
        for _,_,is_bitmap,chunk in raw._iter_tspl_chunks(data):
            if not is_bitmap:
                continue
            m=raw._TSPL_BITMAP_HDR_RE.match(chunk)
            w,h=int(m[1]),int(m[2])
            coords=m[0].split(b",")
            if w*h>3000000 or coords[-2].strip()!=b"0":
                page.note="压缩或过大位图需核原件"
                continue
            im=Image.frombytes("1",(w*8,h),chunk[m.end():m.end()+w*h]).convert("L")
            if im.resize((1,1)).getpixel((0,0))<128:
                im=ImageOps.invert(im)
            page.raster(im,rec,(1000*int(coords[0].split()[-1])/page.width,1000*int(coords[1])/page.height,
                               8000*w/page.width,1000*h/page.height))
    for g in rows:
        page.add(g.text,(1000*g.x/page.width,1000*g.y/page.height,980,1000*g.y/page.height+35),1,lang)
    if codes or secondary:
        page.add("",(0,0,1000,1000),1,lang,"条码")
    if "QRCODE" in text.upper() or "^BQ" in text.upper():
        page.add("",(0,0,1000,1000),1,lang,"二维码")
    return page.finish(rec)


def native(rec,glyphs,w,h):
    page=Sheet(round(w),round(h),"XPS")
    from .mdparse import _group_visual_lines, has_detail_notice
    from .product_evidence import totals
    lines = [" ".join(g.text for _,g in row) for _,row in _group_visual_lines(list(enumerate(glyphs)))]
    page.totals.extend(totals(lines))
    from .label_rows import needs_summary_check
    if needs_summary_check(lines):
        page.summary_guard = ""  # A local bitmap cannot certify a second source.
    page.separate_detail = has_detail_notice(g.text for g in glyphs)
    if any("(" in g.text or "（" in g.text for g in glyphs):
        rows=_group_visual_lines(list(enumerate(glyphs)),y_tolerance=4)
        page.sized([(" ".join(g.text for _,g in row),top*1000/h,1) for top,row in rows],rec,"原文")
    for g in glyphs:
        page.add(g.text,(g.x*1000/w,(g.y-g.font_size)*1000/h,(g.x+len(g.text)*g.font_size)*1000/w,g.y*1000/h),1,"原文")
    return page.finish(rec)


def extract(rec,xml,part,data,resources=None,*,raster=True,images=None,handoff=None):
    from .image_xps import extract_page_images_with_names,_open_image_safe,_render_xps_page_for_ocr
    from .waybill_layout import analyze_xps_visual_hints
    glyphs,w,h=extract_page_glyphs_and_size(xml,visible_only=True)
    if w<=0 or h<=0:
        raise ValueError("缺原件尺寸")
    page=native(rec,glyphs,w,h)
    hints=analyze_xps_visual_hints(xml,glyphs=glyphs,page_width=w,page_height=h)
    if raster:
        if images is None:
            images=extract_page_images_with_names(data,part,xml,resources)
        need_render=hints.missing_unicode_glyph_count or hints.custom_area_has_text_paths or hints.header_area_has_text_paths
        rendered=_render_xps_page_for_ocr(rec.source_path,rec.page_index) if need_render else None
        for name,raw in images:
            if id(raw) in getattr(images, "overpainted", ()):
                page.note = "商品图被遮挡，保留原件"
                continue
            im,_=getattr(images,"open",_open_image_safe)(raw)
            if im is None:
                page.note="无效位图"
                continue
            regions=[box for box in hints.image_boxes if name.endswith(box.image_source.lstrip("/")) or
                     name.rsplit("/",1)[-1]==box.image_source.rsplit("/",1)[-1]]
            box=regions[0] if len(regions)==1 else None
            rect=(1000*box.x/w,1000*box.y/h,1000*box.w/w,1000*box.h/h) if box else (0,0,1000,1000)
            # A full WPF render already covers icons and narrow footer barcodes.
            # Keep the original pixels of wider merchandise strips for local OCR.
            if rendered is not None and regions and all(
                    (b.w<=68 and b.h<=68) or
                    (b.aspect>=3 and b.y>=hints.content_y0+hints.content_height*.82)
                    for b in regions):
                continue
            page.raster(im,rec,rect,handoff=handoff if box and not need_render else None)
            if page.summary_guard is not None and (need_render or len(images)!=1 or glyphs or not box):
                page.summary_guard = ""
            if not box:
                page.crop=b""
                page.note="图片位置不唯一，保留本地"
        if need_render or len(images)!=1:
            page.ink_gap = None
        if need_render:
            if rendered is not None:
                page.raster(rendered,rec,source="转曲 OCR")
            else:
                page.note="转曲部分未读出，请核原页"
    return page.finish(rec)


_cache = OrderedDict()
_flights = {}


def release_pages(pages):
    with LOCK:
        for k in list(_cache):
            if k[1:3] in pages:
                del _cache[k]
    get_default_ocr_manager().release_pages(pages)


def _key(rec):
    # Cache only the redacted physical map. Rule decisions are never cached.
    context = (rec.shop_name, rec.shop_platform, rec.carrier, rec.tracking_no,
               rec.recipient, rec.privacy_phone, rec.address, rec.source_format,
               rec.raw_lang, rec.label_wave, rec.source_path, getattr(rec, "rotation", 0), getattr(rec, "orientation", 0))
    return ("sheet12.2", rec.file_sha256, rec.page_index, rec.page_id,
            sha256(repr(context).encode()).digest(),
            sha256(rec.raw_payload or b"").digest() if rec.source_format=="RAW" else None,
            get_default_ocr_manager().cache_identity())


def _strip_key(rec, image, revision):
    # Same page AND unchanged product annotations AND exact input pixels.
    # The existing OCR LRU is shared. No second pool of decoded images.
    identity = (_key(rec), image.size, revision, rec.manual_verified,
                [(it.name, it.specification, it.quantity, it.sku) for it in rec.items])
    digest = sha256(repr(identity).encode())
    digest.update(image.convert("RGB").tobytes() if image.mode != "RGB" else image.tobytes())
    return rec.file_sha256, rec.page_index, "strip:" + digest.hexdigest()


def _strip(rec, im):
    return (rec.items and rec.file_sha256 and rec.page_id and not rec.manual_verified
            and not rec.erp_product and not rec.is_duplicate and not rec.is_multi_piece
            and not getattr(rec, "rotation", 0) and not getattr(rec, "orientation", 0)
            and 420 <= im.width <= 800 and 30 <= im.height <= im.width / 2)


def remember_strip(rec, im, result, revision):
    """Reuse only small unchanged product strips, never a header or enhanced retry."""
    if (not _strip(rec, im) or not result.ok or result.engine_id != "rapidocr_pack"
            or im.size != (result.width, result.height) or not 1 <= len(result.items) <= 6
            or getattr(result, "enhanced", False) or rec.product_issue):
        return
    # Angle classification was enabled at intake. Avoid right-aligned or
    # ambiguous runs (including upside-down tiles) in the local viewer.
    if min(b.x for b in result.items) > im.width * .18:
        return
    from .goods_review import PRIVATE as sensitive
    for b in result.items:
        if (not .92 <= b.score <= 1 or len(b.text) > 60 or PRIVATE.search(b.text)
                or AD.search(b.text) or sensitive.search(b.text) or match_line(b.text)
                or any(s and s in b.text for s in (rec.recipient, rec.address, rec.privacy_phone, rec.tracking_no))):
            return
    # Require every token to belong to items actually parsed from this page.
    text = re.sub(r"[ （）()【】]", "", "".join(b.text for b in sorted(
        result.items, key=lambda x: (round((x.y+x.height/2)/16), x.x))))
    text = re.sub(r"^商品名称[：:]", "", text)
    for it in rec.items:
        prefix = it.name + it.specification
        if not it.name or not text.startswith(prefix):
            continue
        text = text[len(prefix):]
        if it.quantity:
            count = str(it.quantity) + "件"
            if not text.startswith(count):
                return
            text = text[len(count):]
        elif text == "件":
            text = ""
    if text or not any(i.name in "".join(b.text for b in result.items) for i in rec.items if i.name):
        return
    manager = get_default_ocr_manager()
    if revision == manager.cache_identity():
        key = _strip_key(rec, im, revision)
        manager.cache_put(key, (time.monotonic(), tuple(
            (b.text,b.x,b.y,b.width,b.height,b.score) for b in result.items)))


def strip_result(rec, im):
    if not _strip(rec, im):
        return None
    mgr = get_default_ocr_manager()
    hit = mgr.cache_get(_strip_key(rec, im, mgr.cache_identity()))
    if hit and time.monotonic() - hit[0] < 300:
        return OcrRunResult(True, [OcrTextItem(*b) for b in hit[1]], *im.size,
                            engine_id="rapidocr_pack", from_cache=True)


def _inspect(rec, load, *, incoming=False):
    key = _key(rec)
    with LOCK:
        now = time.monotonic()
        hit = _cache.get(key)
        if hit and now - hit[0] < 300:
            _cache.move_to_end(key)
            if not incoming and hit[3]:
                _cache[key] = (*hit[:3],False)
            return hit[1]
        future = _flights.get(key)
        leader = future is None
        if leader:
            _flights[key] = future = Future()
    if not leader:
        return future.result()
    try:
        page = load()
        page.elapsed = round((time.monotonic()-now)*1000)
        size = len(page.crop) + len(getattr(page,"local",b"")) + sum(
            250+len(w.text)*4 for w in page.words)
        if getattr(page, "separate_count", None):
            size += len(page.separate_count[2])
        # Never pin a failed engine/decoder result across a retry.
        if not page.note and size <= 1024*1024:
            with LOCK:
                _cache[key] = (time.monotonic(),page,size,bool(incoming and page.calls))
                _cache.move_to_end(key)
                while len(_cache)>16 or sum(v[2] for v in _cache.values())>4*1024*1024:
                    # A long run of manual page opens should not evict every
                    # unopened OCR result. Keep up to half the slots for those.
                    unread = [k for k,v in _cache.items() if v[3]]
                    keep = set(unread[-8:])
                    victim = next((k for k in _cache if k not in keep and k!=key),next(iter(_cache)))
                    del _cache[victim]
        future.set_result(page)
        return page
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with LOCK:
            _flights.pop(key,None)


def inspect_loaded(rec, data, digest, part, xml, images, *, handoff=None):
    """Internal only. Caller has verified the immutable bytes and rechecks before commit."""
    if digest != rec.file_sha256:
        raise ValueError("原件已变，禁止采纳")
    return _inspect(rec,lambda: extract(rec,xml,part,data,images=images,handoff=handoff),incoming=True)


def inspect(rec):
    data=read_file_shared(rec.source_path)
    if sha256(data).hexdigest()!=rec.file_sha256:
        raise ValueError("原件已变，禁止采纳")
    def load():
        if rec.source_format=="RAW":
            return raw_sheet(rec)
        _,part,xml=load_xps_pages_with_parts(data,only_page=rec.page_index)[0]
        return extract(rec,xml,part,data)
    return _inspect(rec,load)
