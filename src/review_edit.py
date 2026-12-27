"""Explicit field revisions, scoped terminology and local evidence. No sender or address fields."""
from copy import deepcopy
import json
import re
from pathlib import Path

from . import adaptive as adapt, goods_review as cloud, runtime
from .dispatch import digest,dump
from .goods_memory import UNSAFE
from .page_evidence import AD,PRIVATE,inspect
from .models import ProductItem
from .reprocess import apply_manual_override
from .paths import get_resource_path

FIELDS={"商品":"name","规格":"specification","数量":"quantity","运单号":"tracking_no"}
RESTORE=("tracking_no","product_info","product_source","product_issue","manual_verified","sku","needs_review",
         "review_reasons","is_duplicate","duplicate_count","duplicate_info","duplicate_kind")


def identity(rec):
    return (rec.page_id, rec.file_sha256, rec.source_path, rec.page_index, rec.tracking_no,
            rec.shop_platform, rec.shop_name, rec.label_wave, rec.parcel_ref, rec.carrier,
            getattr(rec,"rotation",0), getattr(rec,"orientation",0),
            rec.product_issue, rec.manual_verified, tuple((i.name,i.specification,i.quantity,i.sku) for i in rec.items))


def checked(db,ver):
    if not ver or not db.document_page_matches(ver):
        raise ValueError("页已改变、锁定或打印，请重新核对")
    if cloud.compute_file_sha256(ver.source_path)!=ver.file_hash:
        raise ValueError("原件已变化，请重新导入")
    return db.document_updated_record(ver.page_id,ver.field_version)


def picture(rec):
    from .preview_worker import get_default_preview_worker
    if not rec or not Path(rec.source_path).is_file():
        raise ValueError("没有可用原件。请找回本批文件后重开。")
    page=inspect(rec)
    png=b""
    if rec.source_format=="XPS":
        render=get_default_preview_worker().render_file_page(rec.source_path,rec.page_index,
                page_id="check-"+rec.page_id+rec.file_sha256+str(rec.page_index),dpi=190,
                max_width=880,trim_margins=False,timeout_sec=12)
        png=render.png_bytes or b""
    elif rec.raw_lang=="TSPL":
        from .raw_parser import _iter_tspl_chunks,_TSPL_BITMAP_HDR_RE
        from PIL import Image,ImageOps
        pic=Image.new("L",(page.width,page.height),255) if 0<page.width*page.height<6000000 else None
        drew=False
        if pic:
            for _,_,bitmap,chunk in _iter_tspl_chunks(rec.raw_payload):
                if not bitmap: continue
                m=_TSPL_BITMAP_HDR_RE.match(chunk)
                width,height=int(m[1]),int(m[2])
                if width*height>3000000 or m[0].split(b",")[-2]!=b"0": continue
                block=Image.frombytes("1",(width*8,height),chunk[m.end():m.end()+width*height]).convert("L")
                if block.resize((1,1)).getpixel((0,0))<128: block=ImageOps.invert(block)
                xy=m[0].split(b",")
                pic.paste(block,(int(xy[0].split()[-1]),int(xy[1])))
                drew=True
            if drew: png=cloud.png_only(pic)
    if cloud.compute_file_sha256(rec.source_path)!=rec.file_sha256:
        raise ValueError("原件已变化，已清除原图")
    return page,png


def safe(v):
    return bool(v and len(v)<=36 and not (AD.search(v) or PRIVATE.search(v) or UNSAFE.search(v))
                and re.fullmatch(r"[\w一-龥 /+.-]+",v))


def scope(rec,page,index,field):
    if (not page or not rec.shop_platform or not rec.shop_name or not rec.items or index>=len(rec.items)
            or rec.is_duplicate or rec.is_multi_piece or rec.erp_product or rec.goods_reason=="关联冲突"
            or len(page.goods())!=1 or field not in ("商品","规格")):
        return ""
    it=rec.items[index]
    if not safe(it.name) or not safe(it.specification) or page.goods()[0].score<.92:
        return ""
    text="".join(page.goods()[0].text.split())
    if it.name not in text or it.specification not in text:
        return ""
    return digest([rec.shop_platform,rec.shop_name,page.shape,it.sku,it.name,it.specification,field])


def candidate(db,ver,api,page,simulate,cancel,gen,mode):
    rec=cloud.verified(db,ver)
    if not page or not page.crop or page.note or len(page.goods())!=1 or inspect(rec).crop!=page.crop:
        raise ValueError("不能安全分离商品，已留在本机")
    if cancel.is_set(): raise ValueError("本轮已结束")
    item=cloud.Candidate(ver,page.crop,page.visible,mode,gen)
    if simulate:
        if runtime.formal() or ver.file_hash!=cloud.compute_file_sha256(get_resource_path("assets/drill/4.xps")):
            raise ValueError("仅支持随包合成页")
        response={"line":page.visible,"name":"茶杯","spec":"白","qty":2}
    else:
        if not mode or not api.key() or api.generation!=gen or api.meter.status()[0].mode!=mode:
            raise ValueError("需先在识别设置启用并核实预算")
        response=api.verify(page.crop,cancel=cancel,generation=gen)
    if cancel.is_set() or (not simulate and api.generation!=gen):
        raise ValueError("授权已结束")
    cloud.verified(db,ver)
    if not isinstance(response,dict) or not response.get("line"):
        raise ValueError("补读未得到清晰文字，未采纳")
    return item,cloud.validate(response["line"],page.visible,response),simulate


class Corrections:
    def __init__(self,db):
        self.db=db
        self.store=adapt.Store(db)
        with db.batch_transaction() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS read_edit(pid,version,old,scope,field,value,layout,
                      PRIMARY KEY(pid,version))""")
            c.execute("CREATE TABLE IF NOT EXISTS read_preference(k PRIMARY KEY,v)")

    def get(self,k):
        with self.db.batch_transaction() as c:
            row=c.execute("SELECT v FROM read_preference WHERE k=?",(k,)).fetchone()
            return json.loads(row[0]) if row else None

    def put(self,k,v):
        with self.db.batch_transaction() as c:
            c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)",(k,dump(v)))

    def hints(self,rec,page,index):
        if rec.manual_verified: return []
        hints=[]
        for name in ("商品","规格"):
            key=scope(rec,page,index,name)
            if not key: continue
            with self.db.batch_transaction() as c:
                choices=c.execute("SELECT DISTINCT value FROM read_edit WHERE scope=? AND pid<>?",(key,rec.page_id)).fetchall()
                if len(choices)>1:
                    return [("冲突","多种记忆，保留待核")]
                if choices: hints.append((name,choices[0][0]))
        return hints

    def save(self,ver,page,field,value,index,records,learn=False,read=None,*,product=None):
        db=self.db
        rec=checked(db,ver)
        source=next((r for r in records if r.page_id==ver.page_id),None)
        if source and source.source_format=="RAW":
            rec.raw_payload,rec.raw_init_header=source.raw_payload,source.raw_init_header
        current=inspect(rec) if page else None
        if not page or current.shape!=page.shape or current.words!=page.words or current.crop!=page.crop:
            raise ValueError("原图依据变化，请重新打开本页")
        origin=deepcopy(rec)
        key=""
        old={f:getattr(rec,f) for f in RESTORE}
        old["items"]=[x.to_dict() for x in rec.items]
        old["overrides"]=db.get_page(ver.page_id)["manual_overrides_json"]
        if rec.erp_product and field!="运单号":
            raise ValueError("已关联订单，请从发货工作台核正")
        note=""
        if product is not None:
            if not source or identity(source)!=identity(rec) or rec.is_duplicate or rec.needs_review or rec.is_multi_piece:
                raise ValueError("归属或记录变化，需重新核对")
            items=deepcopy(rec.items) or [ProductItem()]
            if not 0 <= index < len(items):
                raise ValueError("本款商品已变化")
            it=items[index]
            name,spec,count=product
            if not name or (name!=it.name and not safe(name)) or (spec!=it.specification and spec and not safe(spec)):
                raise ValueError("请核实品名与规格，不含指令、广告和私人信息")
            if not re.fullmatch("[1-9][0-9]{0,3}",count):
                raise ValueError("件数须为原件明确的 1 至 9999 之间的整数")
            updated=(name,spec,int(count))
            changed=[f for f,a,b in zip(("商品","规格","数量"),(it.name,it.specification,it.quantity),updated) if a!=b]
            if not changed:
                from .reader import REPROCESS_CONFLICT, confirmed_fields
                if rec.product_issue!=REPROCESS_CONFLICT:
                    raise ValueError("请先填写缺项或更正读数")
                changes=confirmed_fields(source,current,records)
                field="原件一致"
                learn=False
            else:
                field="、".join(changed)
                if field in ("商品","规格"):
                    value=name if field=="商品" else spec
                    if safe(value): key=scope(rec,page,index,field)
                it.name,it.specification,it.quantity=updated
                it.text=" ".join(v for v in (name,spec,"×"+count) if v)
                changes={"items":items}
        elif read:
            item,product,simulate=read
            if (ver!=item.page or product!=cloud.validate(product.text,item.local)
                or item.png!=page.crop or item.local!=page.visible):
                raise ValueError("补读依据已变化")
            cloud.verified(db,ver)
            if rec.items and (rec.items[0].name!=product.name or rec.items[0].specification not in ("",product.specification)):
                raise ValueError("原读数冲突，须逐项修正")
            changes={"items":[product]}
        elif field=="运单号":
            value=value.upper()
            if not re.fullmatch("[A-Z0-9-]{8,32}",value) or value==rec.tracking_no:
                raise ValueError("请输入原件上的完整新运单号")
            if any(r.page_id!=rec.page_id and r.tracking_no.upper()==value for r in records):
                raise ValueError("已有同号面单，请核对跨店或多页归属")
            changes={"tracking_no":value}
        else:
            items=deepcopy(rec.items) or [ProductItem()]
            it=items[index]
            attr=FIELDS[field]
            if value in ("原件空白","看不清"):
                note=field+("原件空白" if value=="原件空白" else "看不清 · 低置信")
                value=None if field=="数量" else ""
            elif field=="数量":
                if not re.fullmatch("[1-9][0-9]{0,3}",value):
                    raise ValueError("仅填原件明确的正整数件数")
                value=int(value)
            elif not safe(value):
                raise ValueError("仅填商品或规格，不含个人信息、指令或广告")
            if not note and getattr(it,attr)==value: raise ValueError("读数未变化")
            if not note:
                key=scope(rec,page,index,field)
            setattr(it,attr,value)
            it.text=" ".join(str(v) for v in (it.name,it.specification,"×"+str(it.quantity) if it.quantity else "") if v)
            changes={"items":items}
        with db.batch_transaction() as c:
            checked(db,ver)
            result=apply_manual_override(rec,changes,db,existing_records=[x for x in records if x.page_id!=ver.page_id])
            if note or read:
                if note: result.product_issue=note
                if read: result.product_source="演练模拟补读 · 已确认" if simulate else "DeepSeek · 已确认"
                db.upsert_page(result,sort_order=db.get_page(ver.page_id)["sort_order"],is_active=True)
            result._committed_field_version=db.get_page(ver.page_id)["field_version"]
            if learn:key=""  # Queue edits use the revocable rule below, never a second legacy hint.
            c.execute("INSERT INTO read_edit VALUES(?,?,?,?,?,?,?)",(ver.page_id,result._committed_field_version,
                    dump(old),key,field,str(value) if key else "",page.shape))
            if product is not None and learn:
                from . import reading_memory
                if (field=="数量" or not reading_memory.remember(c,origin,result,result._committed_field_version,ver.field_version)):
                    reading_memory.forget(c,origin.page_id)
            # A subsequent correction invalidates any earlier teaching of this page.
            if c.execute("DELETE FROM examples WHERE layout=? AND pid=?",
                         (page.shape,digest(ver.page_id))).rowcount:
                c.execute("UPDATE recipes SET enabled=-1 WHERE layout=?",(page.shape,))
            elif origin.product_source.startswith("本地适配") and field!="运单号":
                self.store.feedback(page.shape,critical=True)
        return result,bool(key)

    @staticmethod
    def training_reason(rec,page,blank=False):
        if not rec or not page or not page.merchant or adapt.merchant(rec)!=page.merchant:
            return "缺少同页平台或店铺"
        if (page.note or rec.is_duplicate or rec.is_multi_piece or rec.erp_product or rec.needs_review
                or rec.goods_reason=="关联冲突" or len(rec.items)>1 or rec.batch_state!="pending"):
            return "冲突、重复、拆包、已打印或原件不完整"
        if rec.product_source.startswith(("本地适配","演练模拟","DeepSeek · 裁片")):
            return "自动结果与模拟补读不作学习依据"
        if runtime.formal() and (str(rec.source_job).startswith("合成") or any("合成样例" in w.text for w in page.words)):
            return "演练单不能加入正式样本"
        if blank:
            if ("原件空白" not in rec.product_issue or page.goods() or
                    any(it.name or it.quantity for it in rec.items)):
                return "单项空白不能代表整个商品区无字"
            return ""
        if rec.goods_review or not rec.items or len(page.goods())!=1:
            return "请先确认本页唯一商品、规格和件数"
        parsed=adapt.parse(page.goods()[0],"compact")
        if not parsed or adapt.token(parsed[1])!=adapt.token(rec.items[0]):
            return "业务改名或人工补项与本页原文不一致，不能作为识别样本"
        return ""

    def teach(self,ver,page,cid,local,blank=False):
        with self.db.batch_transaction() as con:
            rec=checked(self.db,ver)
            reason=self.training_reason(rec,page,blank)
            if reason:
                raise ValueError(reason)
            if (not local or local.page_id!=rec.page_id or local.tracking_no!=rec.tracking_no
                    or local.file_sha256!=rec.file_sha256 or local.page_index!=rec.page_index
                    or not cid or not con.execute(
                        "SELECT 1 FROM read_round WHERE pid=? AND cohort=?",(rec.page_id,cid)).fetchone()):
                raise ValueError("本页或收单批次不一致")
            current=inspect(rec)
            if current.shape!=page.shape or current.words!=page.words or current.duplicate!=page.duplicate:
                raise ValueError("原件依据变化，需重新核对")
            typ=("ad" if blank and any(w.role=="广告" for w in page.words) else
                 "blank" if blank else "error" if local.goods_review else "none")
            sample=adapt.proof(page,local,cid,None if blank else rec.items[0],blank=blank,
                    synthetic=not runtime.formal(),failure=typ)
            return self.store.add(sample,ver.page_id)

    def undo(self,ver):
        db=self.db
        with db.batch_transaction() as c:
            rec=checked(db,ver)
            row=c.execute("SELECT old,layout FROM read_edit WHERE pid=? AND version=?",(ver.page_id,ver.field_version)).fetchone()
            if not row: raise ValueError("此版本没有可撤回的修正")
            old=json.loads(row[0])
            for k in RESTORE: setattr(rec,k,old[k])
            rec.items=[ProductItem.from_dict(it) for it in old["items"]]
            db.upsert_page(rec,sort_order=db.get_page(ver.page_id)["sort_order"],is_active=True,
                           manual_overrides=json.loads(old["overrides"] or "{}"))
            rec._committed_field_version=db.get_page(ver.page_id)["field_version"]
            c.execute("DELETE FROM read_edit WHERE pid=? AND version=?",(ver.page_id,ver.field_version))
            from . import reading_memory
            reading_memory.forget(c,ver.page_id)
            if c.execute("DELETE FROM examples WHERE pid=?",(digest(ver.page_id),)).rowcount:
                c.execute("UPDATE recipes SET enabled=-1 WHERE layout=?",(row[1],))
            return rec
