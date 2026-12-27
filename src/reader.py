"""Single-page reading decisions. Only the owner of the print queue may commit them."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from . import goods_review, runtime, reading_cloud, reading_memory as memory
from .models import ProductItem
from .product_evidence import (eq,canonical,in_list,bad_sum,REPROCESS_CONFLICT,
                               row_key,same_goods,sku_consistent,other_owner)
from .page_evidence import inspect
from .label_rows import summary_issue,checked_total
from .reading_source import Line, LABEL, NAMES, caption, match
from .review_edit import identity

BILL={"运单号":"tracking_no","快递":"carrier","三段码":"three_seg_code","收件人":"recipient",
      "电话":"privacy_phone","地址":"address","省份":"province","城市":"city","店铺":"shop_name"}
GAPS=("name","specification","quantity","sku")


@dataclass(frozen=True)
class Query:
    fill: bool=True
    fields: tuple=GAPS
    bill: tuple=()
    inspect_all: bool=False
    only_pending: bool=False
    show_spec: bool=False
    three: bool=False
    quick: bool=False


def request(text):
    if not re.search(r"商品名[、，, ]+颜色[、，, ]+尺码和数量|阅读|核对|比对|不一致|对照|补齐|补缺|补全|补上|漏读|认出|没读|未识别|只读|读一下|提取|面单上|读.*(?:商品|规格|运单|SKU|件数|数量)|看看.*(?:商品|运单)|查.*(?:规格|单号|三段码|SKU)|广告|分区",text,re.I):
        return None
    if re.search(r"调序|排序|排到|优先排|怎么排|发货簿|待发|首打",text):return None
    fill=bool(re.search("补齐|补缺|补全|补上|填上|填入|补录",text)) and not re.search("只读|只核对|只看|不改|别改数据|不要改|只查|不写|别写|不补",text)
    if all(k in text for k in ("商品信息","运单号","地址信息")):
        return Query(fill and "只阅读" not in text,GAPS,("运单号","地址"),three=True)
    positive=re.sub(r"(别|不要|不许|不)(?:改|动|写|补)(?:动)?[^，,。]*","",text)
    bill=tuple(k for k in BILL if k in positive)
    if "运单信息" in positive or "面单信息" in positive:bill=tuple(BILL)
    if not bill and re.search("运单|快递单号|单号",positive):bill=("运单号",)
    fields=tuple(k for k,v in dict(name="品名|商品名",specification="规格|型号",quantity="数量|件数",sku="货号|sku").items() if re.search(v,positive,re.I))
    if not fields and (not bill or "商品" in positive):fields=GAPS
    for k,pattern in (("quantity","数量|件数"),("sku","SKU|货号"),("name","品名|商品名"),("specification","规格|型号")):
        if re.search(r"(?:别|不|不要)(?:改|动|补|写)(?:"+pattern+r")",text,re.I):
            fields=tuple(f for f in fields if f!=k)
    return Query(fill,fields,bill,bool(re.search("全图|分区|广告|原件|原文|面单上",text)),bool(re.search("没认出|未识别|没读|漏读",text)),
                 bool(re.search("颜色|尺码",positive)))


def fingerprint(r):
    return (identity(r),r.product_info,r.product_source,r.sku,r.erp_product,r.manual_verified,
            r.batch_state,r.print_status,r.is_duplicate,r.is_multi_piece,r.needs_review,
            r.source_format,r.raw_lang,r.last_attempt_id,r.last_batch_id,r.is_archived_reloaded,
            tuple(i.unit for i in r.items),r.quantity_issue)


def protected(r,*,recheck=False):
    return (r.manual_verified or r.erp_product or r.batch_state!="pending" or r.print_status!="待打印"
            or r.is_archived_reloaded or r.is_duplicate or r.needs_review or not r.tracking_no
            or r.product_source=="订单表"
            or r.is_multi_piece or r.last_attempt_id or r.last_batch_id or getattr(r,"_trial","")
            or getattr(r,"_dispatch_issue","") or r.goods_reason=="关联冲突"
            or (not (recheck and r.product_issue==REPROCESS_CONFLICT)
                and re.search("冲突|留空|人工|锁定|占用|重复|待补识别|归属",r.product_issue))
            or (r.product_info and not r.items))


def display(item,fields):
    if len(fields)==1:return LABEL[fields[0]]+" · "+str(getattr(item,fields[0]) or "未确定")
    values=[]
    if "name" in fields:values.append(item.name or "品名待核")
    if "specification" in fields and (item.specification or len(fields)==1):
        values.append(item.specification or "规格未确定")
    text=" · ".join(values)
    if "quantity" in fields:text+=f" × {item.quantity} {item.unit or '件'}" if item.quantity else " · 数量未确定"
    if "sku" in fields and (item.sku or len(fields)==1):text+=" · SKU "+(item.sku or "未确定")
    return text.lstrip(" ·")


def combine(base,lines,fields):
    """No positional join on a multi-item package, even when the row counts match."""
    items=deepcopy(base)
    if not lines:return items,""
    values=[x.item for x in lines]
    if len(values)>16:return items,"商品行过多"
    if any(i.name.strip() in ("件","合计","共计","总计") for i in items):
        return items,"原记录只有单位或汇总，请核对原件"
    keys=[(x.name,canonical("specification",x.specification)) for x in values]
    if len(set(keys))!=len(keys):return items,"同款重复，数量待核"
    for group in (items,values):
        aliases={}
        for item in group:
            if not item.sku:continue
            key=canonical("sku",item.sku)
            if aliases.setdefault(key,item.sku)!=item.sku:
                return items,"多款 SKU 归属不唯一"
    if not items:
        items=[ProductItem() for _ in values]
        pairs=zip(items,values)
    elif [(x.name,x.specification,x.sku,x.quantity,x.unit) for x in items]==[(x.name,x.specification,x.sku,x.quantity,x.unit) for x in values]:
        return items,""
    elif len(items)==len(values)==1:
        pairs=[(items[0],values[0])]
    else:
        if len(items)!=len(values):return items,"来源款数不一致"
        pairs=[]
        used=set()
        for it in items:
            hits=[j for j,x in enumerate(values) if
                  (it.sku and eq("sku",it.sku,x.sku) and (not it.specification or not x.specification
                    or eq("specification",it.specification,x.specification))) or
                  (it.name and it.name==x.name and it.specification and eq("specification",it.specification,x.specification))]
            if not hits and it.sku:
                # Report the specific differing field for a unique SKU, never join on row order.
                hits=[j for j,x in enumerate(values) if eq("sku",it.sku,x.sku)]
            if len(hits)!=1 or hits[0] in used:return items,"多款无法唯一归属"
            used.add(hits[0])
            pairs.append((it,values[hits[0]]))
    for old,new in pairs:
        if old.unit and new.unit and old.unit!=new.unit:return items,"单位不一致"
        if 'quantity' in fields and not old.unit and not old.quantity and new.unit and new.quantity:old.unit=new.unit
        for k in NAMES:
            left,right=getattr(old,k),getattr(new,k)
            if left not in ("",None) and right not in ("",None) and not eq(k,left,right):
                return items,f"{LABEL[k]}不一致（{left} / {right}）"
            if k in fields and left in ("",None) and right not in ("",None):
                setattr(old,k,right)
    return items,""


@dataclass
class Decision:
    pid: str
    tail: str
    ver: object
    stamp: tuple=field(repr=False)
    evidence: list=field(default_factory=list)
    proposed: list|None=None
    reason: str=""
    method: str="本地"
    changed: bool=False
    ocr: int=0
    failed: bool=False
    skipped: bool=False
    source_stat: tuple=()
    cloud_token: object=None
    cloud_status: str="未调用 · 仅本机"
    attempts: int=0
    responses: int=0
    cache_hits: int=0
    blocked: bool=False
    memory_key: str=""
    memory: dict|None=None
    revision: str=""
    record_text: str=""
    revoked: bool=False
    position: int=0
    local_hint: str=field(default="",repr=False)
    technical: list=field(default_factory=list)
    triplet: tuple=field(default=(),repr=False)
    goods_warning: str=""
    rechecked: bool=False
    expanded: bool=False
    batch_image: bool=False
    batch_cached: bool=False
    batch_crops: int=0  # distinct images on the single request or session hit
    def trace(self):
        if self.batch_image and not self.attempts and not self.cache_hits:
            return "合并识图 · 本页未单独请求"
        if self.attempts:
            return f"请求 {self.attempts} 次 · 收到响应 {self.responses} 次" + (" · 另有缓存" if self.cache_hits else "")
        return "请求 0 次 · 命中缓存" if self.cache_hits else "请求 0 次"

    def reject(self,reason,skip=False):
        self.proposed=None
        self.reason=reason
        self.skipped=skip
        return self


def version(path):
    s=runtime.local(Path(path)).stat()
    return (s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def explicit_row(text,item):
    """The one-row detail layout must account for every character and the unit."""
    from .reading_source import ADDRESS, COMMENTARY, FORBID, SECRET
    if any(p.search(text) for p in (ADDRESS,COMMENTARY,FORBID,SECRET)):
        return False
    match=re.fullmatch(
        r"(?:商品名称|商品|品名|货品|产品名称):\s*([一-龥a-z][一-龥a-z0-9._-]{0,27}?)"
        r"\s*SKU\s*:\s*([a-z0-9._-]{1,32})\s*规格\s*:\s*([一-龥a-z0-9._/+-]{1,24})"
        r"\s*(?:数量|件数)\s*:\s*([1-9][0-9]{0,3})\s*([件个双套包盒条只瓶袋本对箱张组支份])",text,re.I)
    return bool(match and match.groups()==(item.name,item.sku,item.specification,str(item.quantity),item.unit))


def detailed_rows(page,*,bound_repeat=False,single=False):
    """Strict, local-only evidence. Never manufacture a multi-row cloud crop."""
    from .detail_sheet import LABEL, UNSAFE, QTY, line_item
    from .page_evidence import PRIVATE,AD
    from unicodedata import normalize
    rows=[w for w in page.words if w.role=="商品/数量"]
    if (page.note or page.separate_detail or getattr(page,"size_block",None)
            or not (len(rows)==1 if single else 2<=len(rows)<=12)):
        return []
    result=[]
    bottom=450
    names={}
    seen=set()
    for w in sorted(rows,key=lambda w:w.box[1]):
        text=normalize("NFKC",w.text)
        if (not bottom<=w.box[1]<w.box[3]<=840 or not .98<=w.score<=1
                or not LABEL.match(text) or len(LABEL.findall(text))!=1
                or any(x.search(text) for x in (AD,PRIVATE,UNSAFE))
                or not (qty:=QTY.search(text))
                or re.search(r"(?:数量|件数|[×*])\s*:?\s*\d|\d\s*[件个双套包盒条只瓶袋本对箱张组支份]",text[:qty.start()])):
            return []
        item=line_item(text)
        if (not item or not item.sku or not item.unit or not item.name.strip()
                or not 0<item.quantity<=9999 or not re.fullmatch(r"[A-Za-z0-9._-]+",item.sku)):
            return []
        if len(rows)==1 and (w.source not in ("原文","CPU") or not explicit_row(text,item)):
            return []
        sku=canonical("sku",item.sku)
        key=(sku,canonical("specification",item.specification))
        if (key in seen and not bound_repeat) or names.setdefault(sku,item.name)!=item.name:
            return []
        seen.add(key)
        bottom=w.box[3]
        result.append(Line(item,f"本机商品行 {len(result)+1}"))
    return [] if summary_issue(page,[x.item for x in result]) else result


def confirmed_repeat(r,page):
    """A no-write check only. Require both bound and fresh, disjoint evidence."""
    count=checked_total(r)
    if (not count or page.totals!=[count] or protected(r) or not sku_consistent(r.sku,r.items)):
        return False
    rows=detailed_rows(page,bound_repeat=True)
    return same_goods(r.items,[x.item for x in rows])


def proof(page):
    if getattr(page,"small_print",False):
        return [],"商品字过小，请核对原件"
    sized=getattr(page,"size_block",None)
    if sized is not None:
        if page.note:return [],page.note
        if sized.reason:return [],sized.reason
        if any(caption(w.text) for w in page.goods()):
            return [],"另有商品行，待核归属"
        return [Line(item,f"{page.size_source} · 跨行商品与合计核对") for item in sized.items],""
    from .product_evidence import count_marker
    counted=[w for w in page.words if w.role=="商品/数量" and count_marker(w.text)]
    if counted and (len(page.goods())!=1 or len(counted)!=1 or counted[0].box[1]>=840
                    or counted[0].box[3]>865 or counted[0].score<.95):
        return [],"计件归属或商品区待核"
    if len(page.goods())>1:
        strong=detailed_rows(page)
        if strong:return strong,""
    lines=[]
    for j,w in enumerate(page.words,1):
        if w.role!="商品/数量" or w.box[1]>=865:continue
        if w.source=="CPU" and ("品目" in w.text or "内装" in w.text) and not 450<=w.box[1]<700:
            return [],"位置偏离商品区，未改"
        item=caption(w.text)
        if not item and len(page.goods())==1:
            strong=detailed_rows(page,single=True)
            if strong:return strong,""
        if not item or not .95<=w.score<=1:
            return [],"商品行不完整或置信度低"
        lines.append(Line(item,f"{w.source} 第 {j} 行 · 坐标 {','.join(map(str,w.box))}"))
    if bad_sum(getattr(page,'totals',[]),[x.item for x in lines]):
        return [],"商品明细与合计件数不一致"
    return lines,""


def confirmed_fields(r,page=None,records=()):
    """Explicit no-edit confirmation of a legacy reprocess warning only."""
    if (r.product_issue!=REPROCESS_CONFLICT or r.source_format!="XPS"
            or r.batch_state!="pending" or r.print_status!="待打印" or r.last_attempt_id or r.last_batch_id
            or r.erp_product or r.is_archived_reloaded or r.needs_review or r.is_duplicate
            or r.product_source=="订单表" or other_owner(r,records)
            or r.is_multi_piece or not r.tracking_no or getattr(r,"_dispatch_issue","")
            or r.detail.get("pages") or r.detail.get("role")=="sheet" or not r.items
            or not sku_consistent(r.sku,r.items)
            or not all(i.name and type(i.quantity) is int and i.quantity>0 for i in r.items)):
        raise ValueError("请先核对原件及商品差异")
    try:
        from .three_lines import extract
        check=Decision(r.page_id,r.tracking_no[-4:],None,())
        _,tn,items,_,conflict,low=extract(r,check)
        page=page or inspect(r)
        local,why=proof(page)
        if (tn and tn==r.tracking_no.upper() and not conflict and not low and not check.goods_warning
                and not page.note and not page.separate_detail and not why
                and same_goods(r.items,items) and same_goods(r.items,[x.item for x in local])
                and goods_review.compute_file_sha256(r.source_path)==r.file_sha256):
            return dict(items=deepcopy(r.items),product_info=r.product_info,sku=r.sku)
    except (OSError,ValueError):
        pass
    raise ValueError("原件未证实读数一致，请按原件核正商品明细")


def restored_rows(r,page,items):
    """Keep existing lines verbatim. Only proven gaps in a local crop may be filled."""
    if (not r.items or r.product_source!="局部识别" or r.product_issue not in ("",REPROCESS_CONFLICT)
            or len(items)<=len(r.items) or not sku_consistent(r.sku,r.items)
            or not same_goods(items,[x.item for x in detailed_rows(page)])):
        return []
    known={row_key(x):x for x in r.items}
    if len(known)!=len(r.items) or not known.keys()<=set(map(row_key,items)):
        return []
    return [deepcopy(known.get(row_key(x),x)) for x in items]


def reconcile_local(r,d,page,items,tn,low):
    """Only a complete page matching the local evidence may repair an existing row set."""
    if (not d.ver or protected(r,recheck=True) or r.source_format!="XPS" or not r.items
            or r.detail.get("pages") or r.detail.get("role")=="sheet"
            or not tn or tn!=r.tracking_no.upper() or low or d.goods_warning
            or page.note or page.separate_detail or not sku_consistent(r.sku,r.items)
            or not all(x.name and type(x.quantity) is int and x.quantity>0 for x in items)):
        return False
    if r.product_issue==REPROCESS_CONFLICT:
        local,why=proof(page)
        if not why and same_goods(items,[x.item for x in local]) and same_goods(items,r.items):
            d.proposed=deepcopy(r.items)
            d.rechecked=True
            d.method="本机原件重核"
            d.evidence.append("品名、货号、规格、件数和单位一致，已核对旧提示")
            return True
    if restored:=restored_rows(r,page,items):
        d.proposed=restored
        d.expanded=True
        d.method="本机整页补行"
        d.evidence.append(f"原有 {len(r.items)} 款逐项一致，整页共 {len(items)} 款")
        return True
    return False


def read(r,ver,q,ref,single,cancel,*,api=None,token=None,unique=True,db=None,group=None):
    d=Decision(r.page_id,r.tracking_no[-4:],ver,fingerprint(r))
    if r.quantity_issue and q.fill:
        d.cloud_status="未调用 · 旧单数量待核"
        return d.reject(r.quantity_issue+"，请右键人工核正",True)
    if q.quick:
        if not unique or not ver or protected(r):
            return d.reject("同号、占用或已有保护，保留原值",True)
        if group is None:token=None
    if q.three:
        from .three_lines import read_original
        return read_original(r,d,db,cancel,q.fill,unique,ref)
    d.evidence.append(f"第 {r.page_index} 页 · {r.source_format}")
    if ref:d.cloud_status="未调用 · 附件只在本机核对"
    elif not q.fill:d.cloud_status="未调用 · 只读"
    elif not unique or not ver or protected(r):d.cloud_status="未调用 · 归属待核或记录受保护"
    elif not token:d.cloud_status="未调用 · "+reading_cloud.unavailable(api)
    else:d.cloud_status="未调用 · 本机已有依据"
    if cancel.is_set():return d.reject("已停止",True)
    try:
        d.source_stat=version(r.source_path)
        if d.source_stat[1]>128*1024*1024:return d.reject("原件过大，请单独核对")
        digest=group.digest(r.source_path,d.source_stat) if q.quick and group else goods_review.compute_file_sha256(r.source_path)
        if digest!=r.file_sha256:
            return d.reject("原件已换",True)
        for k in q.bill:
            value=getattr(r,BILL[k])
            if k=="运单号" and value:value="尾号 "+value[-4:]
            if k in ("地址","电话","收件人") and value:value="本机原件可查"
            d.evidence.append(f"{k} · {value or '未确定'}（{r.parse_method}）")
        if not q.fields and not q.inspect_all:
            if any(not getattr(r,BILL[k]) for k in q.bill):d.reject("运单字段待核")
            return d
        if q.fields==("sku",) and r.sku and not ref and not q.inspect_all:
            d.evidence.append("原记录 · SKU "+r.sku)
            return d
        if r.detail.get("pages") and not ref:
            d.cloud_status="未调用 · 已关联详单"
            d.evidence.extend(display(x,q.fields) for x in r.items)
            return d
        if (q.quick and r.items and not r.goods_review and
                r.product_source not in ("","局部识别") and all(i.name and i.quantity for i in r.items)):
            d.method="沿用记录"
            d.cloud_status="未调用 · 已有完整商品"
            d.evidence.extend("原记录 · "+display(i,q.fields) for i in r.items)
            return d
        need=not r.items or r.goods_review or any(not getattr(i,k) for i in r.items for k in q.fields
             if k in ("name","quantity") or len(q.fields)==1 or (k=="specification" and not r.product_source.startswith("AI 阅读")))
        full_read=q.fill and q.fields==GAPS and not ref
        if full_read and r.product_source in ("局部识别","局部与整页识别"):
            need=True
        page=None
        local=[]
        uncertain=""
        priority=False
        if token and api and q.fill and q.fields and not ref and ver and unique and not protected(r):
            try:priority=not q.quick and api.meter.status()[0].mode==2
            except Exception:
                d.cloud_status="未调用 · 预算不可读，仅本机处理"
                token=None
        # Older reads could store complete-looking rows without checking units.
        # An additional local check must not itself enable cloud access or a write.
        audit_only=full_read and r.product_source.startswith("AI 阅读") and not (need or q.inspect_all or priority)
        if need or q.inspect_all or priority or audit_only:
            if token and not ref and q.fill and unique and ver and not protected(r):
                d.cloud_status="未调用 · 无法完成原件检查，请核对文件"
            page=inspect(r)
            if token and api and not ref and q.fill and unique and ver and not protected(r):
                d.cloud_status="未调用 · "+reading_cloud.skip_reason(page,api)
            d.ocr=page.calls
            d.method="本机 OCR" if page.calls else r.source_format+" 原文"
            roles=list(dict.fromkeys(w.role for w in page.words))
            if roles:
                sections="分区 · "+" / ".join(roles[:12])
                d.technical.append(sections)
                if q.inspect_all:
                    d.evidence.append(sections)
                    ads=[a for a in page.words if a.role=="广告"]
                    if ads:d.evidence.append("广告已排除 · "+("页脚" if any(a.box[1]>815 for a in ads) else "页内"))
                    else:d.evidence.append("未见明确广告")

            if (not ref and unique and ver and r.detail.get("repeat_proof")
                    and confirmed_repeat(r,page)):
                d.cloud_status="未调用 · 本机原件与重复行合计一致"
                d.evidence.extend(display(i,q.fields) for i in r.items)
                return d
            local,uncertain=proof(page)
            if uncertain.startswith("计件归属"):
                return d.reject(uncertain)
            # An empty totals list only rules out the legacy 件 counter.
            # A disputed summary must stop before the model or its cache.
            warning=summary_issue(page,[x.item for x in local])
            if warning or (not local and (getattr(page,"totals",None)
                                         or getattr(page,"summary_guard",None) is not None) and page.goods()):
                d.cloud_status="未调用 · 商品明细或合计待核"
                return d.reject(warning or uncertain or "商品明细与合计待核")
            if audit_only:
                d.evidence.extend("原记录 · "+display(i,q.fields) for i in r.items)
                return d
            from .mdparse import DETAIL_NOTICE
            if (not ref and not r.items and not r.erp_product and not local and not page.goods()
                    and not getattr(page, "size_block", None)
                    and (getattr(page, "separate_detail", False) or r.product_issue == DETAIL_NOTICE)):
                d.cloud_status = "未调用 · 原页提示商品详单另出"
                return d.reject(r.detail_warning or DETAIL_NOTICE)
            if page.note:uncertain="本机未能读全，待核原件"
            if getattr(page,"size_block",None):
                d.position=page.size_top
            elif page.goods():
                box=page.goods()[0].box
                d.position=round((box[1]+box[3])/2)
            if not local and q.fields and not page.note and not getattr(page,"size_block",None):
                if getattr(page,"_local_clue",None) and not page.goods():
                    clue,box=page._local_clue
                    d.position=round((box[1]+box[3])/2)
                    d.local_hint=f"候选文字　{clue} · 数量未确定"
                    d.technical.append("本机 OCR · "+str(box))
                    uncertain="仅见短词，请核对原件"
                elif len(page.goods())==1:
                    word=page.goods()[0]
                    if (word.score>=.95 and not getattr(page,"small_print",False)
                            and re.fullmatch(r"(品目|内装|商品名称)[:：][一-龥]{2,12}[（(][一-龥]{1,6}[）)](?:计|购|共)[0-9]{0,3}件",word.text)
                            and not goods_review.PRIVATE.search(word.text)):
                        d.local_hint="候选文字　"+word.text
                        d.technical.append(word.source+" · "+str(word.box))
            for x in local:
                d.technical.append(x.location)
                d.evidence.append(display(x.item,q.fields))
                if q.fields==GAPS or q.inspect_all:
                    d.evidence.append("原文　"+re.sub(r"([计购共])([0-9]+)件",r"\1 \2 件",x.item.text))
        if (page and local and not uncertain and r.items and unique and full_read and ver
                and not protected(r,recheck=True) and r.source_format=="XPS"
                and (r.product_issue==REPROCESS_CONFLICT or len(local)>len(r.items))):
            from .three_lines import extract
            _,tn,items,_,conflict,low=extract(r,d)
            if not conflict and not cancel.is_set() and reconcile_local(r,d,page,items,tn,low):
                d.cloud_status="未调用 · 本机原件重核"
                return d
            if r.product_issue==REPROCESS_CONFLICT:
                _,delta=combine(r.items,local,NAMES)
                return d.reject((delta or "原件未证实商品一致")+"，保留原值")
        observed,problem=combine(r.items,local,NAMES)
        if r.items:
            shown=q.fields
            if q.show_spec and "specification" not in shown:
                shown=(*shown,"specification")
            d.evidence.extend("原记录 · "+display(i,shown) for i in r.items[:16])
            if len(r.items)==1 and (q.show_spec or q.fields==GAPS):
                d.record_text=r.items[0].text
        if problem:
            d.cloud_status="未调用 · 原件与记录待核"
            return d.reject("原件与记录"+problem)
        if ref:
            rows,why=match(ref,r,single)
            d.method+="＋参考"
            for x in rows[:16]:d.evidence.append(x.location+" · "+display(x.item,q.fields))
            if not rows:return d.reject(why)
            compared,problem=combine(observed,rows,NAMES)
            if problem:return d.reject("参考与面单"+problem)
            if why:return d.reject(why)
            if ref.get("compare_only") and q.fill:return d.reject("参考图仅供比对，请用明细表补齐")
            observed=compared
        elif (page and page.crop and not page.note and len(page.goods())==1 and token is not None
              and api is not None and not protected(r) and unique and ver and q.fields and q.fill
              and not d.local_hint and goods_review.match_line(page.visible)
              and (not q.quick or group and group.wants(page))):
            if q.quick:
                return group.stage(r,d,page)
            from .reading_cloud import corroborate
            from .recognition_cloud import CloudError,EvidenceError,ProcessedCrop
            activity=getattr(api,"activity",lambda:(0,0))
            received=getattr(api,"received",lambda:0)
            sent,cached=activity()
            before=received()
            def count_calls():
                d.attempts=activity()[0]-sent
                d.cache_hits=activity()[1]-cached
                d.responses=received()-before
            try:
                def current():
                    return bool(db and db.document_page_matches(ver) and version(r.source_path)==d.source_stat)
                local_item,method,box=corroborate(page,api,token,cancel,current=current)
                count_calls()
                if method and local_item:
                    d.technical.append(method+" · "+box)
                    d.evidence.append(method+" · "+display(local_item,q.fields))
                    observed,problem=combine(r.items,[Line(local_item,box)],NAMES)
                    if problem:
                        d.cloud_status="云端未采纳 · 与原记录不一致，请核对原件"
                        return d.reject(problem)
                    d.cloud_status=("云端核对通过 · "+method+" 附图" if d.attempts else "会话缓存 · 本次未联网")
                    d.method=method
                    d.cloud_token=token
                    uncertain=""
            except Exception as exc:
                count_calls()
                # Only display our own fixed diagnostics. Never echo a response or a credential.
                reason=str(exc) if isinstance(exc,CloudError) else "服务核对异常"
                prefix="云端未采纳" if d.attempts else "缓存未采纳" if activity()[1]!=cached else "未调用"
                d.blocked=not d.attempts and not d.cache_hits
                stage=getattr(api,"image_stage",lambda:"商品核对")()
                if not d.attempts:stage=stage.removesuffix(" 附图")
                d.cloud_status=prefix+" · "+stage+" · "+reason
                if isinstance(exc,ProcessedCrop):
                    # Losing session cache must not turn a rejected answer into a local write.
                    return d.reject("已有回执，未能重核，待核对")
                if isinstance(exc,EvidenceError):
                    return d.reject("商品响应无效，已保留原值")
                if "冲突" in reason or "不符" in reason or "没有逐字证据" in reason:
                    return d.reject(reason if "冲突" in reason else "云端与原件证据冲突，保留原值")
                if cancel.is_set() or getattr(api,"reading_token",None)!=token:
                    return d.reject("已取消或授权已撤销",True)
                d.evidence.append("云端未通过，保留本机结果")
        if q.quick and not uncertain and local:
            d.cloud_status="未调用 · 原件已在本机核实"
        if uncertain:return d.reject(uncertain)
        if not observed:
            blank=page and not page.calls and not page.note and not page.goods()
            return d.reject("原件未见商品文字" if blank else "未读到可靠商品行")
        if (db and ver and unique and q.fill and q.fields==GAPS and not q.inspect_all and not ref
                and not d.cloud_token and not protected(r) and len(observed)==1):
            d.memory_key=memory.scope(r,observed[0])
            if d.memory_key:
                with db.batch_transaction(read_only=True) as c:
                    d.memory=memory.lookup(c,d.memory_key,r.page_id)
                if d.memory:
                    if d.memory.get("conflict"):return d.reject("本店记忆冲突，请核对")
                    d.evidence.append("同店记忆 · "+memory.describe(d.memory))
                    if not r.items and len(local)==1:
                        item=observed[0]
                        item.name,item.specification=d.memory["to"]
                        item.text=f"{item.name} {item.specification} ×{item.quantity}"
                        d.method+="＋本店记忆"
                    elif [observed[0].name,observed[0].specification]!=d.memory["to"]:
                        return d.reject("本店更正与原记录不一致，请核对")
        if not need and not ref and not q.inspect_all:return d
        if not unique:return d.reject("同号多页，待核归属",True)
        if not q.fill:
            if any(not getattr(i,k) for i in observed for k in q.fields if len(q.fields)==1 or k in ("name","quantity")):
                return d.reject("指定字段未确定")
            d.evidence.append("仅核对 · 未写入")
            return d
        if not ver or protected(r):return d.reject("已保护或占用，未改",True)
        if not q.fields:return d
        return propose(d,r,observed,q,page,ref)
    except Exception:
        d.failed=True
        return d.reject("未能读取本页，已保留原值")


def propose(d,r,observed,q,page,ref):
    """One final merge policy for local, individual and grouped reads."""
    final,error=combine(r.items,[Line(x,"") for x in observed],q.fields)
    if error:return d.reject(error)
    sized_only=bool(page and getattr(page,"size_block",None) and not ref and q.fields==GAPS)
    if not all(i.name or (sized_only and i.sku and i.specification and i.quantity) for i in final):
        return d.reject("缺少可核实品名")
    if r.sku and any(i.sku and not in_list(i.sku,r.sku) for i in final):
        return d.reject("SKU 不一致")
    if final!=r.items:
        if page and (warning:=summary_issue(page,final)):
            return d.reject(warning)
        for x in final:
            if not x.text:x.text=" ".join(filter(None,[x.sku if sized_only else "",x.name,x.specification,f"×{x.quantity}" if x.quantity else ""]))
        d.proposed=final
    if any(not i.name for i in final):d.reason="已核对货号和件数，原件缺品名"
    elif any(not i.quantity for i in final):d.reason="数量未确定"
    elif len(q.fields)==1 and any(not getattr(i,q.fields[0]) for i in final):d.reason="指定字段未确定"
    return d


def install(db):
    with db.batch_transaction() as c:
        c.execute("CREATE TABLE IF NOT EXISTS read_preference(k PRIMARY KEY,v)")
        c.execute("""CREATE TABLE IF NOT EXISTS reader_change(
            op TEXT, pid TEXT, revision TEXT, previous TEXT, evidence TEXT,
            PRIMARY KEY(op,pid))""")
        c.execute("CREATE INDEX IF NOT EXISTS reading_pid ON reader_change(pid,revision)")


def latest(db):
    with db.batch_transaction(read_only=True) as c:
        row=c.execute("SELECT op FROM reader_change JOIN pages p ON p.page_id=pid AND p.field_version=revision WHERE p.is_active=1 ORDER BY reader_change.rowid DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def write(db,c,op,d,r,undo=False):
    """Called in a short transaction on the UI thread after the worker verifies original bytes."""
    recheck=bool(r and not undo and ((d.rechecked and d.proposed==r.items)
                 or (d.expanded and r.product_source=="局部识别" and all(i in d.proposed for i in r.items))))
    if not r or r.quantity_issue or not d.ver or protected(r,recheck=recheck) or fingerprint(r)!=d.stamp or not db.document_page_matches(d.ver):
        raise ValueError("页或状态已变")
    if version(r.source_path)!=d.source_stat or len(r.file_sha256)!=64:raise ValueError("原件已变")
    pid=r.page_id
    if c.execute("SELECT 1 FROM quantity_check WHERE pid=? AND aid='' AND reason<>''",(pid,)).fetchone():
        raise ValueError("旧单数量仍待核，请先按原件核正")
    if d.memory_key and memory.lookup(c,d.memory_key,pid)!=d.memory:
        raise ValueError("记忆已变")
    prior=db.get_page(pid)
    if (fingerprint(db._row_to_waybill_record(prior))!=d.stamp or json.loads(prior["manual_overrides_json"])
            or c.execute("SELECT 1 FROM print_attempts WHERE page_id=? UNION ALL SELECT 1 FROM desk_trial WHERE pid=?",(pid,pid)).fetchone()):
        raise ValueError("人工、已打印或已占用")
    saved=json.loads(prior["parsed_snapshot_json"])
    keys=("items","product_info","product_source","product_issue","sku")
    if undo:
        row=c.execute("SELECT previous FROM reader_change WHERE op=? AND pid=? AND revision=?",
                      (op,pid,d.ver.field_version)).fetchone()
        if not row:raise ValueError("之后已有修改")
        patch=json.loads(row[0])
    else:
        patch={"items":[i.to_dict() for i in d.proposed],
               "product_info":(r.product_info if not d.expanded else "") or "、".join(i.text for i in d.proposed),
               "product_source":"AI 阅读 · "+d.method,
               "product_issue":"" if all(i.quantity for i in d.proposed) else "数量待核",
               "sku":(r.sku if not d.expanded else "") or ",".join(dict.fromkeys(i.sku for i in d.proposed if i.sku))}
    previous={k:saved.get(k,[] if k=="items" else "") for k in keys}
    saved.update(patch)
    result=c.execute("""UPDATE pages SET parsed_snapshot_json=?,items_json=? WHERE page_id=? AND field_version=?
                       AND is_active=1 AND batch_state='pending'""",
                     (json.dumps(saved,ensure_ascii=False),json.dumps(patch["items"],ensure_ascii=False),pid,d.ver.field_version))
    if result.rowcount!=1:raise ValueError("版本已变")
    new=deepcopy(r)
    for k,v in patch.items():setattr(new,k,[ProductItem.from_dict(i) for i in v] if k=="items" else v)
    new._committed_field_version=db.get_page(pid)["field_version"]
    d.revision=new._committed_field_version
    memory.forget(c,pid)
    if not undo:
        c.execute("INSERT INTO reader_change VALUES(?,?,?,?,?)",
                  (op,pid,new._committed_field_version,json.dumps(previous),json.dumps([d.evidence,d.technical],ensure_ascii=False)))
    else:c.execute("DELETE FROM reader_change WHERE op=? AND pid=?",(op,pid))
    return new
