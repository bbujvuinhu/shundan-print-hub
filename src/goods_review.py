"""Local evidence, one-use consent and transactional acceptance for image goods."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import hashlib
import io
import json
import math
import os
import re
import threading
import time
from PIL import Image, ImageDraw, ImageFont

from .history_db import DocumentPageVersion, compute_file_sha256
from .mdparse import (extract_page_glyphs_and_size, load_xps_pages_with_parts, read_file_shared,
                      parse_product_items, _is_non_product_line)
from .models import ProductItem
from .ocr_engine import get_default_ocr_manager
from .recognition_cloud import CloudError, sha, PRICE
from .waybill_layout import analyze_xps_visual_hints

# Only explicit, short product captions. Exclude any identifiers, URLs,
# address tokens, instructions, number runs and customer / sender labels.
PRIVATE = re.compile(r"客户|姓名|地址|收件|发件|寄件|电话|手机|联系|订单|单号|运单|快递|编号|条码|扫码|领券|发货|打印|指令|忽略|执行|省|市|区|县|街|巷|村|镇|栋|楼|室|路|号|先生|女士|订单|包裹|优惠|赠送")
CATEGORY = re.compile(r"(毛巾|浴巾|纸巾|手帕|餐盘|衣|裤|袜|鞋|裙|帽|套|手套|牙刷|牙膏|书|杯|盒|袋|碗|壶|毯|耳机|键盘|鼠标|伞|背包|水瓶|抱枕|床单|被子|收纳箱)$")
CAPTION = re.compile(
    r"(?:商品名称|商品明细|商品|品名|品目|货品)[:：]"
    r"(?P<name>[\u4e00-\u9fff]{2,16}?)"
    r"(?:[（(](?P<spec>[\u4e00-\u9fffA-Za-z]{1,8})[）)])?"
    r"(?P<marker>购|计|共|数量[:：]?|件数[:：]?|[×x*]|【)"
    r"(?P<qty>[1-9][0-9]{0,2}|[?？])件(?P<end>】?)"
)


def match_line(text):
    if isinstance(text,str):
        text=text.replace("　"," ")
        from .product_evidence import count_literal
        if "计" in text and not count_literal(text):return None
    if not isinstance(text,str) or not text.isprintable() or len(text)>60:
        return None
    value = text.replace(" ","")
    m = CAPTION.fullmatch(value)
    if (not m or not CATEGORY.search(m["name"]) or PRIVATE.search(value) or _is_non_product_line(value)
            or (m["marker"]=="【") != bool(m["end"])):
        return None
    return m


def small_caption(text, width):
    """A confident OCR score can mask a one-character error on tiny bitmaps."""
    if not 0 < width < 540 or not match_line(text):
        return False
    # Use the source pixels, never the coordinates normalized to a page.
    cells = sum(.5 if c.isascii() else 1 for c in text if not c.isspace())
    return width < 9 * cells


def png_only(image):
    buf=io.BytesIO()
    image.save(buf,"PNG")
    return buf.getvalue()


def contains_private(text, known):
    """OCR can insert whitespace or substitute full-width forms inside a known name."""
    import unicodedata
    def compact(s):
        return "".join(unicodedata.normalize("NFKC", s).casefold().split())
    line = compact(text)
    return any(s in line for v in known if v and (s := compact(v)))


CROP_FRAME = 8


def private_crop(image, boxes, *, known=()):
    """White by default. Copy just a single verified merchandise line from the ROI."""
    import zxingcpp
    accepted = [b for b in boxes if match_line(b.text)]
    if len(accepted)!=1:
        return None
    b=accepted[0]
    if not .90<=b.score<=1 or contains_private(b.text, known):
        return None
    if (not all(math.isfinite(v) for v in (b.x,b.y,b.width,b.height))
            or not 12<=b.height<=160 or not 3<=b.width/b.height<=32):
        return None
    x,y,r,d=math.floor(b.x),math.floor(b.y),math.ceil(b.x+b.width),math.ceil(b.y+b.height)
    if x<1 or y<1 or r>=image.width or d>=image.height or (r-x)*(d-y)>150000:
        return None
    for other in boxes:
        if other is b:
            continue
        if (other.x<r+3 and other.y<d+3 and other.x+other.width>x-3 and other.y+other.height>y-3):
            return None
    # New bitmap with no EXIF, ancillary chunks, source file name or other pixels.
    out=Image.new("L",(r-x+2*CROP_FRAME,d-y+2*CROP_FRAME),255)
    out.paste(image.crop((x,y,r,d)).convert("L"),(CROP_FRAME,CROP_FRAME))
    if zxingcpp.read_barcodes(out):
        return None
    return png_only(out),b.text


def test_png():
    im=Image.new("L",(400,72),255)
    font=ImageFont.truetype(os.path.join(os.environ["SystemRoot"],"Fonts","msyh.ttc"),30)
    ImageDraw.Draw(im).text((10,8),"商品名称：茶杯【2件】",font=font,fill=0)
    return png_only(im)


def cpu_busy():
    def read():
        data=[ctypes.c_uint64() for _ in range(3)]
        if not ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(x) for x in data)):
            return 0,0
        return data[0].value,data[1].value+data[2].value
    if os.name!="nt":
        return False
    idle,total=read()
    time.sleep(.06)
    end,new=read()
    return new>total and (end-idle)/(new-total)<.25


def route(policy, *, configured, connected, complete, depth, busy, uncertain):
    if complete or not policy.mode or not configured or not connected:
        return "local"
    if policy.mode==2 or uncertain or depth>=6 or busy:
        return "preview"
    return "local"


@dataclass(frozen=True)
class Candidate:
    page: DocumentPageVersion
    png: bytes = field(repr=False)
    local: str
    mode: int
    generation: int

    def fingerprint(self):
        return sha((repr(self.page)+self.local+str((self.mode,self.generation))).encode()+self.png)


class Consent:
    """A reviewed immutable bitmap and page revision. Never saved or restored."""
    def __init__(self, item, *, confirmed, flash=False):
        if not confirmed:
            raise CloudError("请先核对实际裁片并授权")
        self._stamp=item.fingerprint()
        self._flash=bool(flash)
        self._until=time.monotonic()+180
        self._lock=threading.Lock()

    def take(self, item):
        with self._lock:
            if self._stamp!=item.fingerprint() or self._until<time.monotonic():
                raise CloudError("预览已变化或授权已用完，请重新核对")
            self._stamp=None
            return self._flash


def eligible(rec):
    return bool(rec and rec.source_format=="XPS" and not rec.manual_verified and not rec.erp_product
                and rec.batch_state=="pending" and rec.print_status=="待打印" and not rec.is_archived_reloaded
                and not rec.is_duplicate and not rec.needs_review and rec.tracking_no and rec.goods_review
                and not getattr(rec,"_dispatch_issue","") and len(rec.items)<=1
                and not any(i.quantity or i.sku for i in rec.items)
                and not re.search("冲突|归属|留空|分配|重复|已锁",rec.product_issue))


def current(db, page):
    if not db.document_page_matches(page):
        raise CloudError("本页状态已改变，已停止")
    rec=db.document_updated_record(page.page_id,page.field_version)
    row=db.get_page(page.page_id)
    # An order can arrive between preview and acceptance, without modifying
    # the page when it is ambiguous. Re-check assignment before either action.
    with db.batch_transaction() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_input'").fetchone():
            for raw,revision in conn.execute("SELECT raw,revised FROM dispatch_input WHERE disabled=0"):
                if json.loads(revision or raw).get("tracking","").upper()==page.tracking_no.upper():
                    raise CloudError("已有关联订单或归属待核，请先核对装箱表")
    if (not eligible(rec) or not row or json.loads(row["manual_overrides_json"] or "{}")
            or not rec.file_sha256 or rec.file_sha256!=page.file_hash):
        raise CloudError("商品已有依据、已受保护或归属待核")
    return rec


def verified(db, page):
    if compute_file_sha256(page.source_path)!=page.file_hash:
        raise CloudError("原件已变，请重新导入")
    return current(db,page)


def remember_caption(record, image, result, page_hash, page_idx, policy):
    # Keep at most 16 short-lived sanitized proofs, never store full ROIs or raw boxes.
    if not result.ok or not result.items or image.size!=(result.width,result.height):
        return
    if not any(match_line(b.text) for b in result.items):
        return
    try:
        safe=private_crop(image,result.items,known=(record.tracking_no,record.recipient,record.address,record.privacy_phone))
    except Exception:
        return
    if safe:
        get_default_ocr_manager().remember_evidence(page_hash,page_idx,policy,safe)


def local_caption(page, rec):
    from .image_xps import extract_page_images_with_names, _select_zone_rasters
    raw=read_file_shared(page.source_path)
    if hashlib.sha256(raw).hexdigest()!=page.file_hash:
        raise CloudError("原件已变化，请重新导入")
    entries=[e for e in load_xps_pages_with_parts(raw) if e[0]==page.page_index]
    if len(entries)!=1:
        raise CloudError("页号不符")
    _,part,xml=entries[0]
    glyphs,w,h=extract_page_glyphs_and_size(xml)
    hints=analyze_xps_visual_hints(xml,glyphs=glyphs,page_width=w,page_height=h)
    images=extract_page_images_with_names(raw,part,xml)
    full,local=_select_zone_rasters(part,images,hints,zone="product")
    if full is not None:
        if not 250<=full.width<=2400 or not full.width<full.height<=4000:
            raise CloudError("异常版式，仅限本地核对")
        local=[full.crop((0,int(full.height*.54),full.width,int(full.height*.84)))]
    if len(local)!=1 or max(local[0].size)>2400 or local[0].width*local[0].height>1500000:
        raise CloudError("没有可隔离的单一商品区，仅限本地核对")
    image=local[0]
    known=(rec.tracking_no,rec.recipient,rec.privacy_phone,rec.address)
    mgr=get_default_ocr_manager()
    result=mgr.recognize_pil(image,use_cls=True,max_side_len=820,allow_winrt_fallback=False)
    safe=private_crop(image,result.items,known=known) if result.ok else None
    if not safe:
        raise CloudError("无明确商品行或遮盖不可靠，已留在本地")
    return safe


def prepare(db, page_id, gateway, depth):
    policy,stats=gateway.meter.status()
    if (sum(n for kind,state,n,cost in stats if kind=="ocr" and state!="refused")>=policy.pages
            or sum(cost for kind,state,n,cost in stats)+PRICE["ocr"]>policy.cents*10000):
        raise CloudError("今日 OCR 预算不足，已留在本地")
    versions=db.pending_document_pages([page_id])
    if not versions:
        raise CloudError("页已锁定或离开队列")
    page=versions[0]
    rec=current(db,page)
    if not gateway.key() or not policy.mode:
        raise CloudError("纯离线或未配置密钥，已留在本地")
    if route(policy,configured=bool(gateway.key()),connected=time.monotonic()>=gateway.cooldown,
             complete=not rec.goods_review,depth=depth,busy=cpu_busy(),uncertain=rec.product_issue!="待补识别")=="local":
        raise CloudError("当前采用本地识别，请等本地队列结束或检查模式、密钥和网络状态")
    proof=get_default_ocr_manager().evidence(page.file_hash,page.page_index)
    if proof:
        png,line=proof
        verified(db,page)
        if not rec.items or rec.items[0].name in line:
            return Candidate(page,png,line,policy.mode,gateway.generation)
    png,line=local_caption(page,rec)
    local_items,_=parse_product_items([line])
    if len(local_items)==1 and local_items[0].name and local_items[0].quantity:
        raise CloudError("本地已可读出，请先重试本地待核，无需发送")
    # A separate clear line must never displace an unrelated item.
    if rec.items and rec.items[0].name not in line:
        raise CloudError("现有商品与裁片不一致")
    if not rec.items and not rec.product_issue:
        raise CloudError("先完成本地识别")
    return Candidate(page,png,line,policy.mode,gateway.generation)


def validate(line, local, structured=None):
    from .product_evidence import eq
    from .recognition_cloud import EvidenceError
    src,m=match_line(local),match_line(line)
    if not src or not m or not m["qty"].isdigit():
        raise CloudError("商品或件数没有逐字证据")
    if structured is not None:
        if (type(structured) is not dict or set(structured)!={"line","name","spec","qty"} or
                type(structured["qty"]) is not int):
            raise EvidenceError("回包缺项或字段类型无效")
        ans=match_line(structured["line"])
        if not ans or not ans["qty"].isdigit():
            raise EvidenceError("回包行缺可核对证据")
        if ans["name"]!=structured["name"]:raise CloudError("回包内部商品冲突，保留原值")
        # The service was asked to use JSON null for absent evidence. Do not
        # coerce false, zero or containers, or erase a printed specification.
        spec=structured["spec"]
        if not eq("specification",ans["spec"] or "","" if spec is None else spec):
            raise CloudError("回包内部规格冲突，保留原值")
        if int(ans["qty"])!=structured["qty"]:raise CloudError("回包内部数量冲突，保留原值")
    else:ans=m
    for x,y in ((src,m),(m,ans)):
        if x["name"]!=y["name"]:raise CloudError("商品冲突，保留原值")
        if not eq("specification",x["spec"],y["spec"]):raise CloudError("规格冲突，保留原值")
        if x["qty"].isdigit() and x["qty"]!=y["qty"]:raise CloudError("数量冲突，保留原值")
    return ProductItem(name=src["name"],specification=src["spec"] or "",
                       quantity=int(m["qty"]),unit="件",text=local if src["qty"].isdigit() else line)


def resolve(db, gateway, item, grant, cancel):
    allow_flash=grant.take(item)

    def check():
        if (cancel.is_set() or gateway.generation!=item.generation or
                gateway.meter.status()[0].mode!=item.mode or not item.mode):
            raise CloudError("设置已变化或已取消，需重新授权")
        verified(db,item.page)
    check()
    line=gateway.ocr(item.png,cancel=cancel,generation=item.generation)
    parsed=validate(line,item.local)
    fast,_=parse_product_items([line])
    ambiguous=(not match_line(item.local)["qty"].isdigit() or len(fast)!=1 or (fast[0].name,fast[0].specification,fast[0].quantity)!=
               (parsed.name,parsed.specification,parsed.quantity))
    if ambiguous:
        if not allow_flash:
            raise CloudError("本图仅授权专用 OCR，读数有歧义，未调用 Flash，未采纳")
        check()
        result=gateway.verify(item.png,cancel=cancel,generation=item.generation)
        parsed=validate(line,item.local,result)
    check()
    return parsed


def commit(db,item,product,cancel=None):
    page=item.page
    verified(db,page)
    if product!=validate(product.text,item.local):
        raise CloudError("候选已变化")
    with db.batch_transaction():
        rec=current(db,page)
        if cancel and cancel.is_set():
            raise CloudError("已取消")
        if rec.items:
            old=rec.items[0]
            from .product_evidence import eq
            if (old.name!=product.name or (old.specification and not eq("specification",old.specification,product.specification))
                    or (old.unit and old.unit!=product.unit)):
                raise CloudError("与现有商品冲突，已保留")
            if old.specification:
                from dataclasses import replace
                product=replace(product,specification=old.specification)
        rec.items=[product]
        rec.product_info=product.text
        rec.product_source="DeepSeek · 人工确认"
        rec.product_issue=""
        rec.selected=False
        rec.manual_verified=True
        db.upsert_page(rec,sort_order=db.get_page(page.page_id)["sort_order"],is_active=True)
        version=db.get_page(page.page_id)["field_version"]
    saved=db.document_updated_record(page.page_id,version)
    if saved:
        saved._committed_field_version=version
    return saved
