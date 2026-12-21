"""发货业务只操作本地订单证据、面单页和由操作员确认的不可变批次。"""
from __future__ import annotations

from . import runtime

import hashlib
import json
import re
import uuid
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .erp_import import read_tabular_file
from .models import ProductItem
from .privacy import redact_free_text

COLUMNS = {
    "platform": "平台|来源平台|渠道|销售平台|platform",
    "shop": "店铺|店铺名称|店铺名|店铺编号|网店|shop|store",
    "order": "订单号|订单编号|平台订单号|商家订单号|主订单编号|交易订单号|订单ID|order_id|order|主订单号|主订单ID|父订单号|交易单号|订单序号",
    "carrier": "快递|快递公司|物流公司|物流公司名称|承运商|carrier",
    "tracking": "运单号|面单号|快递单号|物流单号|快递单号/物流单号|物流运单号|tracking_no|tracking|waybill|物流编号|快递运单号|电子面单号|tracking number",
    "parcel": "包裹号|包裹编号|包裹ID|箱号|包裹序号|子件号|parcel",
    "line": "明细号|子订单号|子订单编号|订单行号|line_id",
    "sku": "商品编码|商家编码|商品货号|货号|规格编码|商家SKU|SKU编码|SKU ID|sku|商家SKU编码|商家货号|外部编码|商家商品编码|商品商家编码",
    "product": "商品名|商品名称|商品标题|宝贝标题|货品名称|商品|品名|发货商品|product|item|宝贝名称|商品信息|商品全称",
    "spec": "规格|销售属性|规格名称|商品规格|商品属性|规格型号|颜色尺码|SKU名称|spec",
    "qty": "件数|数量|商品数量|购买数量|宝贝数量|实发数量|装箱数量|本包装入件数|qty|quantity",
    "location": "货位|仓位|库位|货位编码|货架号|location",
    "source": "商品来源|明细来源|source",
    "urgent": "加急|是否加急|urgent",
    "wave": "批次|拟发批次|班次|波次|wave",
}
LABEL = {k:v.split("|")[0] for k,v in COLUMNS.items()}
RULES = {"urgent":"加急","variety":"单品多品","sku":"商品编码","spec":"规格",
         "product":"商品名","combo":"同组合","carrier":"快递","platform":"平台","shop":"店铺","qty":"件数"}
DEFAULT = ["urgent","variety","sku","spec","combo"]
FIELDS = ("product","sku","spec")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dispatch_input(id INTEGER PRIMARY KEY, digest TEXT UNIQUE, raw TEXT, revised TEXT, disabled INTEGER DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS dispatch_history(id INTEGER PRIMARY KEY, kind TEXT, target TEXT, before_json TEXT, after_json TEXT, at TEXT)",
    "CREATE TABLE IF NOT EXISTS dispatch_setting(kind TEXT, name TEXT, payload TEXT, PRIMARY KEY(kind,name))",
    "CREATE TABLE IF NOT EXISTS dispatch_batch(id TEXT PRIMARY KEY,name TEXT UNIQUE,created TEXT,rule TEXT,parcels TEXT,status TEXT)",
    "CREATE TABLE IF NOT EXISTS dispatch_evidence(page_id TEXT PRIMARY KEY, original TEXT, ids TEXT, last_items TEXT)",
    "CREATE UNIQUE INDEX IF NOT EXISTS fixed_page ON dispatch_lock(page_id) WHERE page_id<>''",
    "CREATE TABLE IF NOT EXISTS dispatch_event(id TEXT PRIMARY KEY,batch TEXT,parcel TEXT,kind TEXT,at TEXT)",
)

def dump(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"))

def digest(obj):
    return hashlib.sha256(dump(obj).encode()).hexdigest()

def now():
    return datetime.now().isoformat(timespec="seconds")

def normalized(x):
    return re.sub(r"[\s_（）()]+","",str(x or "")).casefold()

def suggest(headers):
    result={}
    for key,names in COLUMNS.items():
        hits=[h for h in headers if normalized(h) in {normalized(a) for a in names.split("|")}]
        if len(hits)==1:
            result[key]=hits[0]
    return result

def map_rows(rows,mapping,defaults=None,source="订单表"):
    selected=[h for h in mapping.values() if h]
    if len(set(selected))!=len(selected):
        raise ValueError("同一列不能分配到多个字段")
    for row in rows:
        result={k:str(row.get(mapping.get(k,""),"") or "").strip() or (defaults or {}).get(k,"") for k in COLUMNS}
        result["location"]=""  # legacy header recognized but not projected
        if not any(result.get(k) for k in ("order","tracking","product","sku")):
            continue
        states=[str(row[h]).strip() for h in ("状态","打印状态","批次状态","处理状态","发货状态") if h in row]
        result["_state"]=states[0] if len(states)==1 and states[0] else "状态未知"
        if any(str(row.get(k,"")).strip() not in ("","否","0","false") for k in ("已打印","已锁定","锁定","已发货")):
            result["_state"]="锁定或已处理"
        result["source"]=result["source"] or source
        if source=="装箱表" or mapping.get("qty") in ("实发数量","装箱数量","本包装入件数"):
            result["packing"]="1"
        yield result

def assignment(row):
    # 店铺之间的相同订单隔离。用承运商、单号和包裹标识防止同包重复核算。
    scope=[row.get(k,"") for k in ("carrier","tracking","parcel")]
    if not row.get("tracking"):
        scope.extend(order_key(row))
    return digest(scope)

def order_key(row):
    return tuple(row[k] for k in ("platform","shop","order"))

def item_key(row):
    return (row["sku"] or row["product"],row["spec"])

def alias_key(row):
    return dump([row.get(k,"") for k in ("platform","shop","sku","product","spec")])

def names(row):
    return " · ".join(row.get(k,"") for k in ("platform","shop","product","spec") if row.get(k))

def summarize(parcels):
    good=[p for p in parcels if not p["issue"]]
    lines=[r for p in good for r in p["items"]]
    return len({order_key(r) for r in lines}),len(good),sum(int(r["qty"]) for r in lines)

def positive(q):
    return bool(re.fullmatch(r"[1-9]\d{0,7}",str(q)))

def row_issue(r):
    if not all(r[k] for k in ("platform","shop","order","carrier","tracking")):
        return "平台、店铺、订单或物流标识缺失"
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{5,49}",r["tracking"]) or any(
            re.fullmatch(r"[\d.]+[eE]\+?\d+",r[k]) for k in ("order","sku","tracking","parcel")):
        return "编号需使用 Excel 文本格式"
    if not r["product"] or not r["sku"]:
        return "装箱表缺品名或编码，需补表或核正"
    if not positive(r["qty"]):
        return "缺少可核实的正整数件数"
    from .mdparse import _is_non_product_line
    if _is_non_product_line(r["product"],tracking_no=r["tracking"]) or re.search(r"电话|收件人|寄件人|地址|运单号",r["product"]):
        return "疑似非商品内容，请检查映射"
    return ""

def valid_rule(fields):
    if not fields or len(set(fields))!=len(fields) or any(f not in RULES for f in fields):
        raise ValueError("请逐项核对分单优先级")
    return list(fields)

def translate_rule(text):
    """仅识别封闭词表，不理解的条件整条退回核对。"""
    text=re.sub(r"[\s，、。→>,；;]+"," ",text.strip().lower())
    words={"单款优先":"variety","单品优先":"variety","单款在前":"variety","多款最后":"variety",
           "同款":"sku","相同商品":"product","商品":"product","sku":"sku","同规格":"spec",
           "同组合归组":"combo","相同组合":"combo","组合":"combo","加急优先":"urgent",
           "快递公司":"carrier","同店铺":"shop",**{v:k for k,v in RULES.items()}}
    result=[]
    while text:
        match=next((w for w in sorted(words,key=len,reverse=True) if text.startswith(w)),None)
        if match:
            result.append(words[match])
            text=text[len(match):]
            continue
        skip=re.match(r"^(?:优先按|先按|再按|然后|最后按|优先|排序|升序|分组|归组|相同|的|和|再|先|按| )",text)
        if not skip:
            raise ValueError("无法准确表达此条件，请用加急、单品优先、商品名、规格等字段逐项核对")
        text=text[skip.end():]
    return valid_rule(result)

def natural(s):
    return tuple((0,int(t)) if t.isdigit() and len(t)<50 else (1,t.casefold()) for t in re.split("([0-9]+)",str(s)))

def sort_parcels(parcels,rule):
    fields=valid_rule(rule)
    def key(p):
        rows=p["items"]
        combination=Counter()
        for r in rows:
            combination[item_key(r)]+=int(r["qty"]) if positive(r["qty"]) else 0
        def one(field):
            if field=="urgent":
                return int(not any(r["urgent"].lower() in ("1","是","true","加急","yes") for r in rows))
            if field=="variety":
                return int(len(combination)>1)
            if field=="combo":
                return tuple(sorted(combination.items()))
            if field=="qty":
                return sum(combination.values())
            return tuple(sorted({natural(r[field]) for r in rows}))
        # Python 的稳定排序保留相同条件在导入清单中的相对顺序。
        return (bool(p["issue"]),*(one(f) for f in fields))
    return sorted(parcels,key=key)

class ShippingDesk:
    def __init__(self,db,*,initialize=True):
        self.db=db
        if not initialize:
            return
        with db.batch_transaction() as con:
            for sql in SCHEMA:
                con.execute(sql)

    def settings(self,kind):
        with self.db.batch_transaction() as con:
            return {r["name"]:json.loads(r["payload"]) for r in con.execute(
                "SELECT name,payload FROM dispatch_setting WHERE kind=? ORDER BY name",(kind,))}

    def save(self,kind,name,value):
        if kind not in ("rule","alias","template","inactive_alias") or not name.strip():
            raise ValueError("名称不能为空")
        if kind=="rule" and value is not None:
            valid_rule(value)
        with self.db.batch_transaction() as con:
            previous=self.settings(kind).get(name)
            if value is None:
                con.execute("DELETE FROM dispatch_setting WHERE kind=? AND name=?",(kind,name))
            else:
                con.execute("INSERT OR REPLACE INTO dispatch_setting VALUES(?,?,?)",(kind,name,dump(value)))
            self._log(con,kind,name,previous,value)

    def _log(self,con,kind,target,before,after):
        con.execute("INSERT INTO dispatch_history VALUES(NULL,?,?,?,?,?)",
                    (kind,str(target),dump(before),dump(after),now()))

    def ingest(self,rows):
        count=0
        with self.db.batch_transaction() as con:
            seen=set()
            locked=None
            for raw in rows:
                data={k:str(raw.get(k,"")).strip() for k in COLUMNS}
                data["location"]=""
                data["tracking"]=data["tracking"].upper()
                data["packing"]="1" if raw.get("packing")=="1" or data["source"]=="装箱表" else ""
                if not any(data.values()):
                    continue
                if "_state" in raw:
                    data["_state"]=raw["_state"]
                identity=digest({k:v for k,v in data.items() if k not in ("source","wave","urgent","packing")})
                if raw.get("_origin"):
                    data["_origin"]=dict(raw["_origin"])
                if identity in seen:
                    data["duplicate"]="同份文件存在完全重复明细，数量归属不清"
                    identity=digest([identity,"duplicate"])
                seen.add(identity)
                # Record first local arrival outside the digest. Re-import and manual edits
                # never move an existing row into a later day's cohort.
                data["_received"]=now()
                cur=con.execute("INSERT OR IGNORE INTO dispatch_input(digest,raw) VALUES(?,?)",(identity,dump(data)))
                count+=cur.rowcount
                if not cur.rowcount and data["packing"] and not data.get("duplicate"):
                    previous=con.execute("SELECT id,raw FROM dispatch_input WHERE digest=? AND disabled=0 "
                                         "AND revised IS NULL",(identity,)).fetchone()
                    if not previous:
                        continue
                    old=json.loads(previous["raw"])
                    if old.get("packing") or old.get("source") in ("人工核正","面单核正"):
                        continue
                    if locked is None:
                        locked={r[0] for r in con.execute("SELECT parcel FROM dispatch_lock")}
                    if assignment(old) in locked:
                        continue
                    # 后到的实装证据只补齐同一行的数量依据，保留原文与优先级。
                    enriched=dict(old,packing="1",source=data["source"])
                    if "_origin" in data:
                        enriched["_origin"]=data["_origin"]
                    con.execute("UPDATE dispatch_input SET revised=? WHERE id=?",(dump(enriched),previous["id"]))
                    self._log(con,"packing",previous["id"],old,enriched)
        return count

    def source(self,ident):
        with self.db.batch_transaction() as con:
            row=con.execute("SELECT * FROM dispatch_input WHERE id=?",(ident,)).fetchone()
            if not row:
                raise ValueError("明细不存在")
            return json.loads(row["raw"]),json.loads(row["revised"] or row["raw"])

    def revise(self,ident,changes=None,*,disable=False):
        with self.db.batch_transaction() as con:
            raw,old=self.source(ident)
            if any(item["_id"]==ident for batch in self.batches() for p in batch["parcels"] for item in p["items"]):
                raise ValueError("已确认批次只读")
            new=dict(old) if changes is not None else dict(raw)
            for key,value in (changes or {}).items():
                if key in COLUMNS:
                    new[key]=str(value).strip()
            new["tracking"]=new["tracking"].upper()
            if changes is not None:
                new.pop("duplicate",None)
                new["source"]="人工核正"
                if "qty" in changes and positive(new["qty"]):
                    new["packing"]="1"
                new["_manual"]=True
            if not disable and con.execute("SELECT 1 FROM dispatch_lock WHERE parcel=?",(assignment(new),)).fetchone():
                raise ValueError("目标包裹已在批次中")
            con.execute("UPDATE dispatch_input SET revised=?,disabled=? WHERE id=?",(dump(new),int(disable),ident))
            self._log(con,"revise",ident,old,new)

    def assign_source(self, page_ids, platform, shop):
        """按页存放操作员指定的共同来源，不创建订单和库存记录。两栏一起留空可撤回。"""
        ids=set(page_ids)
        platform,shop=platform.strip(),shop.strip()
        if not ids or bool(platform)!=bool(shop):
            raise ValueError("请同时填写平台与店铺，或同时留空撤回")
        with self.db.batch_transaction() as con:
            editable={r[0] for r in con.execute(
                "SELECT page_id FROM pages p WHERE is_active=1 AND batch_state='pending' "
                "AND NOT EXISTS (SELECT 1 FROM dispatch_lock l WHERE l.page_id=p.page_id) "
                "AND NOT EXISTS (SELECT 1 FROM completed_tasks c WHERE c.page_id=p.page_id)")}
            if not ids.issubset(editable):
                raise ValueError("部分面单已确认或状态已变化，请刷新")
            old=self.settings("label_source")
            value=dict(platform=platform,shop=shop) if shop else None
            for pid in ids:
                if value:
                    con.execute("INSERT OR REPLACE INTO dispatch_setting VALUES('label_source',?,?)",(pid,dump(value)))
                else:
                    con.execute("DELETE FROM dispatch_setting WHERE kind='label_source' AND name=?",(pid,))
                self._log(con,"label_source",pid,old.get(pid),value)

    def label_preview(self, records, pending=None):
        """只读投影。按实际页生成候选，不写 dispatch_input，也不生成订单号或数量。"""
        from .mdparse import _is_non_product_line
        if pending is None:
            pending=self.pending(records)
        assigned={p["page_id"] for p in pending}
        conflicted={r["tracking"] for p in pending if not p["page_id"] for r in p["items"]}
        with self.db.batch_transaction() as con:
            assigned.update(r[0] for r in con.execute("SELECT page_id FROM dispatch_lock"))
            sources=self.settings("label_source")
            aliases=self.settings("alias")
            for key in self.settings("memory"):
                aliases.pop(key,None)
        seen=Counter(r.tracking_no.upper() for r in records)
        result=[]
        for rec in records:
            if (rec.page_id in assigned or rec.is_archived_reloaded or rec.batch_state!="pending"
                    or rec.print_status!="待打印"):
                continue
            origin=sources.get(rec.page_id,{})
            reason=rec.goods_review
            if not rec.tracking_no or rec.needs_review:
                reason="单号或打印条件待核"
            if rec.is_duplicate or seen[rec.tracking_no.upper()]>1 or rec.tracking_no.upper() in conflicted:
                reason="重复或同号归属不明"
            rows=[]
            for item in rec.items or [None]:
                row={k:"" for k in COLUMNS}
                row.update(platform=rec.shop_platform or origin.get("platform",""),shop=rec.shop_name or origin.get("shop",""),
                           tracking=rec.tracking_no,carrier=rec.carrier,parcel=rec.parcel_ref,
                           source=rec.product_source or "面单")
                if item:
                    row.update(product=item.name,sku=item.sku,spec=item.specification,
                               qty=str(item.quantity) if item.quantity is not None else "")
                    if not positive(row["qty"]) or _is_non_product_line(item.name,tracking_no=rec.tracking_no):
                        reason=reason or "商品名或数量待核"
                row["_alias"]=alias_key(row)
                row["_raw"]=item.text or item.name if item else ""
                known=aliases.get(row["_alias"]) if row["platform"] and row["shop"] and item else None
                if known and not rec.manual_verified:
                    row.update({k:v for k,v in known.items() if k in FIELDS and v})
                    row["source"]="已核商品映射"
                rows.append(row)
            group=tuple(sorted({(r["product"],r["spec"],r["sku"]) for r in rows}))
            result.append(dict(key=rec.page_id,page_id=rec.page_id,items=rows,orphan=True,issue=reason,
                               signature=group,group="",page=rec.page_index))
        result.sort(key=lambda p:(bool(p["issue"]),len(p["signature"])>1,p["signature"],p["page_id"]))
        groups={}
        for p in result:
            if not p["issue"]:
                p["group"]=groups.setdefault(p["signature"],f"组 {len(groups)+1:02d}")
        return result

    def pending(self,records=None):
        with self.db.batch_transaction() as con:
            source=con.execute("SELECT id,raw,revised FROM dispatch_input WHERE disabled=0 ORDER BY id").fetchall()
            locked={r[0] for r in con.execute("SELECT parcel FROM dispatch_lock")}
            frozen={line["_id"] for row in con.execute("SELECT parcels FROM dispatch_batch")
                    for parcel in json.loads(row[0]) for line in parcel["items"]}
            if not source or (len(frozen) >= len(source) and all(row["id"] in frozen for row in source)):
                return []
            aliases=self.settings("alias")
            from .goods_memory import Lookup, layout_key
            memories=self.settings("memory")
            lookup=Lookup(aliases,memories,source)
            aliases={k:v for k,v in aliases.items() if k not in memories}
            sources=self.settings("label_source")
            outputs={r[0]:r[1] for r in con.execute(
                "SELECT name,json_extract(payload,'$.stamp') FROM dispatch_setting WHERE kind='ad_page'")}
            origin={o["page_id"]:o for o in con.execute("SELECT * FROM dispatch_evidence")}
            used_pages={row[0] for row in con.execute("SELECT page_id FROM dispatch_lock WHERE page_id<>''")}
            protected={r[0] for r in con.execute(
                "SELECT page_id FROM pages WHERE manual_overrides_json NOT IN ('{}','','null')")}
            completed={r[0] for r in con.execute("SELECT page_id FROM completed_tasks")}
        groups=defaultdict(list)
        orders=defaultdict(set)
        unallocated=set()
        parcel_tracks=defaultdict(set)
        tracking=defaultdict(set)
        labels=defaultdict(list)
        for record in records or ():
            if record.tracking_no:
                labels[record.tracking_no.upper()].append(record)
        for obj in source:
            row=json.loads(obj["revised"] or obj["raw"])
            key=assignment(row)
            orders[order_key(row)].add(key)
            if not row["packing"] or not positive(row["qty"]):
                unallocated.add(order_key(row))
            if row["parcel"]:
                parcel_tracks[order_key(row)+(row["parcel"],)].add(row["tracking"])
            tracking[row["tracking"]].add(key)
            if obj["id"] in frozen:
                continue
            row["_id"]=obj["id"]
            row["_alias"]=alias_key(row)
            linked = labels[row["tracking"]]
            lookup.apply(row, layout=layout_key(linked[0]) if len(linked)==1 else None)
            groups[key].append(row)
        result=[]
        for key,rows in groups.items():
            first=rows[0]
            issues=[r.get("_blocked") or row_issue(r) or r.get("duplicate","") for r in rows]
            for item in rows:
                if "_state" in item and item["_state"] not in ("待打印","待拣","未打印","pending"):
                    issues.append("表格保护 · "+item["_state"])
            if any(r.get("_memory") for r in rows) and (len(rows)>1 or any(
                    len(orders[order_key(r)])>1 or len(tracking[r["tracking"]])>1 for r in rows)):
                issues.append("商品记忆遇到拆合包或多明细，须核对实装")
            if key in locked:
                issues.append("该包裹已入批，新增明细需单独核对")
            if len({(r["platform"],r["shop"]) for r in rows})!=1:
                issues.append("同运单跨店铺或平台冲突")
            if len({r["wave"] for r in rows})>1:
                issues.append("同一包裹有多个拟发批次")
            if any(len(orders[order_key(r)])>1 and order_key(r) in unallocated for r in rows):
                issues.append("拆单缺少按包装入数量")
            if len({order_key(r) for r in rows})>1 and not all(r["packing"] for r in rows):
                issues.append("合包缺少各订单按包装入数量")
            if any(r["parcel"] and len(parcel_tracks[order_key(r)+(r["parcel"],)])>1 for r in rows):
                issues.append("同订单包裹号对应多个运单，归属冲突")
            seen=set()
            for r in rows:
                token=order_key(r)+(r["line"] or item_key(r),)
                if token in seen:
                    issues.append("重复明细或数量冲突，请核对原文")
                seen.add(token)
            matches=labels[first["tracking"]]
            if len(tracking[first["tracking"]])>1 and len(matches)!=len(tracking[first["tracking"]]):
                issues.append("同号多包，面单与包裹数量冲突")
            if len(tracking[first["tracking"]])>1 or len(matches)>1:
                matches=[a for a in matches if first["parcel"] and
                         (a.parcel_ref or (str(a.piece_index) if a.is_multi_piece else ""))==first["parcel"]]
                if len(matches)!=1:
                    issues.append("同号多包，无法唯一分配到面单")
            page=matches[0] if len(matches)==1 else None
            suggestion=None
            if not page and records is not None:
                issues.append("尚未唯一关联面单")
            if page:
                if any(r.get("_memory") for r in rows) and (
                        page.manual_verified or page.page_id in protected or page.is_multi_piece):
                    issues.append("人工修订或多件页受保护，请单独核对")
                if page.is_multi_piece and (not first["parcel"] or not all(r["packing"] for r in rows)
                        or first["parcel"]!=(page.parcel_ref or str(page.piece_index))):
                    issues.append("多件面单缺少对应子件及分摊依据")
                if page.page_id in used_pages:
                    issues.append("面单已在其他批次")
                if page.page_id in completed:
                    issues.append("面单已有完成记录")
                if page.parcel_ref and first["parcel"] and page.parcel_ref!=first["parcel"]:
                    issues.append("包裹号与面单冲突")
                scope=sources.get(page.page_id,{})
                if scope and (scope["platform"]!=first["platform"] or scope["shop"]!=first["shop"]):
                    issues.append("共同来源与订单冲突，请核对平台和店铺")
                if (page.shop_name and page.shop_name!=first["shop"]) or (
                        page.shop_platform and page.shop_platform!=first["platform"]) or (
                        page.carrier not in ("","待确认","未知") and page.carrier.removesuffix("快递")!=first["carrier"].removesuffix("快递")):
                    issues.append("店铺、平台或承运商与面单冲突")
                if page.batch_state!="pending" or page.is_archived_reloaded or page.print_status!="待打印":
                    issues.append("面单已打印或锁定")
                if page.needs_review or page.is_duplicate:
                    issues.append("面单待核或重复")
                if (page.manual_verified or page.page_id in protected) and not page.items:
                    issues.append("人工留空受保护")
                evidence=page.items
                baseline=origin.get(page.page_id)
                if baseline and page.product_source=="订单表" and not page.manual_verified:
                    if (dump([i.to_dict() for i in evidence])==baseline["last_items"] and
                        set(json.loads(baseline["ids"])).issubset({r["_id"] for r in rows})):
                        evidence=[ProductItem.from_dict(x) for x in json.loads(baseline["original"])]
                    else:
                        issues.append("原订单分配已变更，需核对")
                if (evidence and len(evidence)==len(rows)==1 and not first["product"] and first["sku"]
                        and first["spec"] and not page.manual_verified and page.page_id not in protected
                        and not page.is_multi_piece and not first.get("duplicate") and not first.get("_manual")
                        and not first.get("_blocked") and not any(issues[1:]) and positive(first["qty"])):
                    item=evidence[0]
                    if (item.name and item.specification==first["spec"] and item.quantity==int(first["qty"])
                            and (not item.sku or item.sku==first["sku"])):
                        suggestion=item.name
                if evidence:
                    want=Counter()
                    got=Counter()
                    for r in rows:
                        want[(r["product"],r["sku"],r["spec"])]+=int(r["qty"]) if positive(r["qty"]) else 0
                    for item in evidence:
                        alias={} if page.manual_verified or page.page_id in protected else aliases.get(alias_key(dict(platform=first["platform"],shop=first["shop"],
                                          sku=item.sku,product=item.name,spec=item.specification)),{})
                        name=alias.get("product") or item.name
                        code=alias.get("sku") or item.sku
                        spec=alias.get("spec") or item.specification
                        matches=[k for k in want if k[0]==name and (not code or k[1]==code)
                                 and (not spec or k[2]==spec)]
                        if len(matches)!=1:
                            issues.append("商品规格或编码与面单冲突")
                        elif (item.quantity is None and len(evidence)==len(rows)==1 and not page.manual_verified
                              and page.page_id not in protected and positive(rows[0]["qty"])):
                            # 单一明细有明确表格数量时允许补齐。多行、人工留空继续待核。
                            got[matches[0]]=int(rows[0]["qty"])
                        else:
                            got[matches[0]]+=item.quantity or 0
                    if got!=want:
                        issues.append("商品或件数与面单冲突")
            label=dict(sha=page.file_sha256,path=page.source_path,page=page.page_index,
                       format=page.source_format) if page else {}
            if page and outputs.get(page.page_id):
                label["layout"]=outputs[page.page_id]
            part=dict(key=key,items=rows,page_id=page.page_id if page else "",label=label,
                      issue="；".join(dict.fromkeys(t for t in issues if t)))
            if suggestion:
                part["suggested"]=suggestion
            if page and (page.manual_verified or page.page_id in protected or page.is_multi_piece):
                part["protected"]=True
            result.append(part)
        return result

    def reconcile(self,records, *, only=None):
        """按唯一证据补全。输入对象不变，调用者仅在成功提交后替换 UI。"""
        by_id={r.page_id:r for r in records}
        changed=[]
        with self.db.batch_transaction() as con:
            for p in self.pending(records):
                if only is not None and p["key"] not in only:
                    continue
                old=by_id.get(p["page_id"])
                if not old or old.manual_verified or old.batch_state!="pending" or old.is_archived_reloaded or old.print_status!="待打印":
                    continue
                saved=self.db.get_page(old.page_id)
                if not saved or not saved["is_active"] or saved["batch_state"]!="pending":
                    continue
                if saved["manual_overrides_json"] not in ("{}","","null") or con.execute(
                        "SELECT 1 FROM dispatch_lock WHERE page_id=?",(old.page_id,)).fetchone():
                    continue
                if con.execute("SELECT 1 FROM completed_tasks WHERE page_id=?",(old.page_id,)).fetchone():
                    continue
                before=json.loads(saved["parsed_snapshot_json"])
                if before.get("manual_verified") or before.get("print_status","待打印")!="待打印":
                    continue
                if before.get("tracking_no")!=old.tracking_no or before.get("items")!=[i.to_dict() for i in old.items]:
                    continue
                rec=deepcopy(old)
                if p["issue"]:
                    saved_evidence=con.execute("SELECT original,last_items FROM dispatch_evidence WHERE page_id=?",
                                               (old.page_id,)).fetchone()
                    if (saved_evidence and rec.product_source=="订单表" and
                            saved_evidence["last_items"]==dump([i.to_dict() for i in rec.items])):
                        rec.items=[ProductItem.from_dict(x) for x in json.loads(saved_evidence["original"])]
                        rec.product_info="；".join(i.text or i.name for i in rec.items)
                        rec.sku=",".join(dict.fromkeys(i.sku for i in rec.items if i.sku))
                        rec.erp_product=""
                        rec.product_source="原面单" if rec.items else ""
                    rec.product_issue=p["issue"]
                    rec.selected=False
                else:
                    rows=p["items"]
                    rec.shop_platform,rec.shop_name,rec.parcel_ref=(rows[0][k] for k in ("platform","shop","parcel"))
                    rec.items=[ProductItem(name=r["product"],sku=r["sku"],specification=r["spec"],
                                quantity=int(r["qty"]),unit="件",text=f'{r["product"]} {r["spec"]} ×{r["qty"]}') for r in rows]
                    rec.product_info="；".join(i.text for i in rec.items)
                    rec.sku=",".join(dict.fromkeys(i.sku for i in rec.items))
                    rec.erp_product=rec.product_info
                    rec.product_source="订单表"
                    rec.product_issue=""
                    con.execute("INSERT INTO dispatch_evidence VALUES(?,?,?,?) ON CONFLICT(page_id) "
                                "DO UPDATE SET ids=excluded.ids,last_items=excluded.last_items",
                                (rec.page_id,dump([i.to_dict() for i in old.items]),dump([r["_id"] for r in rows]),
                                 dump([i.to_dict() for i in rec.items])))
                if rec!=old:
                    self.db.upsert_page(rec,sort_order=saved["sort_order"],is_active=True)
                    rec._committed_field_version=self.db.get_page(rec.page_id)["field_version"]
                    changed.append(rec)
        return changed

    def confirm(self,name,parcels,rule,records=None):
        return self.confirm_groups([(name,parcels)],rule)[0]

    def confirm_groups(self,groups,rule):
        """多批共享同一事务与最新页快照，任何一批失效则全部回滚。"""
        valid_rule(rule)
        groups=[(name.strip(),parcels) for name,parcels in groups]
        if not groups or any(not n or not ps for n,ps in groups):
            raise ValueError("批次名、包裹或核对状态无效")
        parcels=[p for _,ps in groups for p in ps]
        if any(p["issue"] or p.get("orphan") or not p.get("page_id") for p in parcels):
            raise ValueError("待核或未关联的包裹不能入批")
        ids=[p["page_id"] for p in parcels]
        if len(set(ids))!=len(ids) or len({p["key"] for p in parcels})!=len(parcels):
            raise ValueError("同一面单或包裹无法重复计入")
        result=[]
        with self.db.batch_transaction() as con:
            active=self.db.load_active_pages()
            latest={p["key"]:p for p in self.pending(active)}
            if any(latest.get(p["key"])!=p for p in parcels):
                raise ValueError("已有包裹变化或已入批，请刷新核对")
            for name,parts in groups:
                if con.execute("SELECT 1 FROM dispatch_batch WHERE name=?",(name,)).fetchone():
                    raise ValueError("批次名已经存在："+name)
                bid=uuid.uuid4().hex
                for seq,p in enumerate(parts,1):
                    con.execute("UPDATE pages SET selected=0 WHERE page_id=?",(p["page_id"],))
                    con.execute("INSERT INTO dispatch_lock VALUES(?,?,?,?)",(p["key"],bid,p["page_id"],seq))
                con.execute("INSERT INTO dispatch_batch VALUES(?,?,?,?,?,?)",
                            (bid,name,now(),dump(rule),dump(parts),"待发"))
                result.append(bid)
        return result

    def export_labels(self,batch,path):
        from .xps_rewriter import PageSpec,build_reordered_xps_file
        from .history_db import compute_file_sha256
        pages=[]
        hashes={}
        target=Path(path)
        for p in batch["parcels"]:
            info=p.get("label",{})
            if (info.get("format") or "XPS").upper()!="XPS":
                raise ValueError("此批含非 XPS 原件，暂不生成顺序面单")
            if not info.get("path") or not Path(info["path"]).is_file():
                raise ValueError("原面单缺失，请恢复原路径后重试："+str(info.get("path","")))
            source=Path(info["path"])
            if source not in hashes:
                hashes[source]=compute_file_sha256(source)
            if not info["sha"] or hashes[source]!=info["sha"] or source.resolve()==target.resolve():
                raise ValueError("原面单已变化或路径冲突，未导出")
            plan=None
            if info.get("layout"):
                from .label_output import setting
                with self.db.batch_transaction() as con:
                    plan=setting(con,"ad_page",p["page_id"])
                if not plan or plan.get("stamp")!=info["layout"]:
                    raise ValueError("锁定的输出副本缺失或变化，停止导出")
            pages.append(PageSpec(str(source),info["page"],plan))
        temporary=target.with_name(uuid.uuid4().hex+".xps")
        try:
            build_reordered_xps_file(pages,temporary,apply_geometry=False)
            if any(compute_file_sha256(f)!=v for f,v in hashes.items()):
                raise ValueError("导出期间原件变化，已停止")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

    def registered_print(self,run_id,page_ids,*,reprint=False):
        """只接受本地核验成功的打印尝试。分次打印须覆盖整批关联页才可自动登记。"""
        runtime.require_formal()
        if not run_id or not page_ids:
            return
        with self.db.batch_transaction() as con:
            batches=set()
            for pid in set(page_ids):
                row=con.execute("SELECT parcel,batch FROM dispatch_lock WHERE page_id=?",(pid,)).fetchone()
                if not row:
                    continue
                key,bid=row
                saved=con.execute("""SELECT e.facts,a.reprint_flag,a.status,b.verify_status
                    FROM print_attempts a JOIN print_evidence e ON e.attempt=a.attempt_id
                    JOIN print_batches b ON b.batch_id=a.batch_id
                    WHERE a.batch_id=? AND a.page_id=?""",(run_id,pid)).fetchone()
                if not saved and con.execute("SELECT 1 FROM print_batches WHERE batch_id=?", (run_id,)).fetchone():
                    continue  # 不借用当前锁给没有锁快照的旧回执补登记
                if saved:
                    facts=json.loads(saved[0])
                    if (facts["lock"][:2]!=[bid,key] or facts["risk"][0] or
                            not (saved[2]=="confirmed" or saved[2]=="submitted" and saved[3]=="verified")):
                        continue
                batches.add(bid)
                event_id=digest(["verified",run_id,key])
                prior=con.execute("SELECT 1 FROM dispatch_event WHERE batch=? AND parcel=? AND kind='核验打印'",
                                  (bid,key)).fetchone()
                status=con.execute("SELECT status FROM dispatch_batch WHERE id=?",(bid,)).fetchone()[0]
                kind="补打" if prior or (saved[1] if saved else reprint) or status!="待发" else "核验打印"
                con.execute("INSERT OR IGNORE INTO dispatch_event VALUES(?,?,?,?,?)",(event_id,bid,key,kind,now()))
            for bid in batches:
                if not con.execute("SELECT 1 FROM dispatch_lock l WHERE l.batch=? AND NOT EXISTS ("
                  "SELECT 1 FROM dispatch_event e WHERE e.batch=l.batch AND e.parcel=l.parcel AND e.kind='核验打印')",
                  (bid,)).fetchone():
                    self.event(bid,"已打印")

    def print_review(self,records):
        """发货打印仅默认放行已确认且尚未登记打印的包裹。单纯打印须另行选择。"""
        with self.db.batch_transaction() as con:
            ready={r[0] for r in con.execute(
                "SELECT l.page_id FROM dispatch_lock l JOIN dispatch_batch b ON b.id=l.batch "
                "WHERE b.status='待发' AND l.page_id<>'' AND NOT EXISTS ("
                "SELECT 1 FROM dispatch_event e WHERE e.batch=l.batch AND e.parcel=l.parcel "
                "AND e.kind IN ('核验打印','补打'))")}
        return {r.page_id for r in records if r.goods_review or r.page_id not in ready}

    def print_order(self,records):
        if len(records)<2:
            return records
        with self.db.batch_transaction() as con:
            index={r[0]:(r[1],r[2]) for r in con.execute(
                "SELECT page_id,batch,seq FROM dispatch_lock WHERE page_id<>''")}
        groups=defaultdict(list)
        result=list(records)
        for i,r in enumerate(records):
            if r.page_id in index:
                groups[index[r.page_id][0]].append(i)
        for slots in groups.values():
            for i,rec in zip(slots,sorted((records[j] for j in slots),key=lambda r:index[r.page_id][1])):
                result[i]=rec
        return result

    def batches(self):
        with self.db.batch_transaction() as con:
            events=Counter((r[0],r[1]) for r in con.execute("SELECT batch,parcel FROM dispatch_event WHERE kind='补打'"))
            results=[]
            for b in con.execute("SELECT * FROM dispatch_batch ORDER BY rowid DESC"):
                batch=dict(b)
                batch["rule"]=json.loads(batch["rule"])
                batch["parcels"]=json.loads(batch["parcels"])
                for p in batch["parcels"]:
                    p["reprints"]=events[(b["id"],p["key"])]
                results.append(batch)
            return results

    def event(self,bid,kind,parcel="",event_id=""):
        """只记账，无发货网络和打印副作用。外部事件以稳定 ID 去重。"""
        runtime.require_formal()
        if kind not in ("已打印","已发","补打"):
            raise ValueError("未知事件")
        with self.db.batch_transaction() as con:
            row=con.execute("SELECT status FROM dispatch_batch WHERE id=?",(bid,)).fetchone()
            if not row or (kind=="补打" and not con.execute(
                    "SELECT 1 FROM dispatch_lock WHERE batch=? AND parcel=?",(bid,parcel)).fetchone()):
                raise ValueError("未找到原批次或包裹")
            if event_id and con.execute("SELECT 1 FROM dispatch_event WHERE id=?",(event_id,)).fetchone():
                return False
            if kind!="补打" and (row[0]=="已发" or row[0]==kind):
                return False
            if kind!="补打":
                con.execute("UPDATE dispatch_batch SET status=? WHERE id=?",(kind,bid))
            con.execute("INSERT INTO dispatch_event VALUES(?,?,?,?,?)",(event_id or uuid.uuid4().hex,bid,parcel,kind,now()))
            return True


def _workbook():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    book=Workbook()
    book.remove(book.active)
    def sheet(name,cols):
        ws=book.create_sheet(name)
        ws.freeze_panes="A2"
        ws.sheet_view.showGridLines=False
        ws.append(cols)
        ws.row_dimensions[1].height=28
        for i,col in enumerate(cols,1):
            ws.column_dimensions[get_column_letter(i)].width=26 if col in ("运单号","订单号","商品名","商品编码","包裹号","批次") else 16
            c=ws.cell(1,i)
            c.font=Font(name="微软雅黑",bold=True,color="FFFFFF")
            c.fill=PatternFill("solid",fgColor="1B385D")
            c.alignment=Alignment(horizontal="center",vertical="center")
        return ws
    alignment=Alignment(vertical="center")
    stripe=PatternFill("solid",fgColor="EFF6FB")
    # 仅复用本工作簿的四种固定正文格式。复制样式，避免逐格反复哈希同一填色和对齐对象。
    from copy import copy
    styles = {}
    def append(ws,values):
        ws.append(values)
        ix=ws._current_row
        for column in range(1,len(values)+1):
            cell=ws.cell(ix,column)
            key=(isinstance(cell.value,str),ix%2==0)
            if key[0]:
                cell.data_type="s"
            if key in styles:
                cell._style=copy(styles[key])
            else:
                if key[0]:
                    cell.number_format="@"
                if key[1]:
                    cell.fill=stripe
                cell.alignment=alignment
                styles[key]=copy(cell._style)
        ws.row_dimensions[ix].height=21
    return book,sheet,append


def _save_book(book,path):
    import os
    for ws in book:
        ws.auto_filter.ref=ws.dimensions
    target=Path(path)
    target.parent.mkdir(parents=True,exist_ok=True)
    tmp=target.with_name("."+uuid.uuid4().hex+".xlsx")
    try:
        book.save(tmp)
        os.replace(tmp,target)
    finally:
        book.close()
        tmp.unlink(missing_ok=True)


def export_label_preview(preview,path):
    """工作资料单独导出。待核只列缺口，不参与可整理商品或运单统计。"""
    if not preview or not all(p.get("orphan") for p in preview):
        raise ValueError("没有可整理的未关联面单")
    book,sheet,append=_workbook()
    tracks=sheet("整理运单",["状态","分组","运单号","快递","平台","店铺","原页码"])
    goods=sheet("商品明细",["状态","分组","运单号","快递","商品名","规格","件数","订单号","商品编码","明细号","平台","店铺","来源","商品原文"])
    held=sheet("待核",["状态","原因","运单号","快递","原页码","平台","店铺"])
    for ws in (tracks,goods,held):
        ws.column_dimensions["A"].width=30
        ws.column_dimensions["C"].width=26
    held.column_dimensions["B"].width=48
    goods.column_dimensions["N"].width=45
    for p in preview:
        first=p["items"][0]
        loc=[first["platform"],first["shop"]]
        if p["issue"]:
            append(held,["待核 · 不计入",p["issue"],first["tracking"],first["carrier"],p["page"],*loc])
            continue
        head=["仅整理 · 待关联订单 · 未发货",p["group"],first["tracking"],first["carrier"]]
        append(tracks,head+loc+[p["page"]])
        for r in p["items"]:
            append(goods,head+[r["product"],r["spec"],int(r["qty"]),"",r["sku"],r.get("line",""),
                               *loc,r["source"],r["_raw"]])
    _save_book(book,path)


def export_batch(batch,path):
    """所有清单共享同一份冻结顺序。所有字符串强制为文本，包括以等号开头的内容。"""
    parcels=batch["parcels"]
    counts=summarize(parcels)
    if not parcels or any(p["issue"] for p in parcels):
        raise ValueError("批次内容不完整")
    book,sheet,append=_workbook()
    summary=sheet("批次汇总",["批次","状态","订单","包裹","件数","补打张数","确认时间"])
    append(summary,[batch["name"],batch["status"],*counts,sum(p["reprints"] for p in parcels),batch["created"]])
    waybills=sheet("运单清单",["批次","序号","平台","店铺","快递","运单号","包裹号","分组","件数","补打张数"])
    detail=sheet("发货明细",["批次","序号","平台","店铺","订单号","快递","运单号","明细号","商品编码","商品名","规格","件数","商品来源","计单笔数","包裹号"])
    pick=sheet("拣货汇总",["店铺","商品编码","商品名","规格","件数"])
    pure=sheet("纯运单",["运单号"])
    traces=sheet("原件追溯",["序号","平台","店铺","订单号","包裹号","运单号","明细号","行ID","来源文件","原行号","表格SHA256","面单文件","原页码","面单SHA256","原商品","原编码","原规格","分摊依据"])
    cross=sheet("订单对照",["平台","店铺","订单号","包裹数","件数","包裹序号","运单号"])
    lookup={}
    orders=set()
    goods=Counter()
    for seq,p in enumerate(parcels,1):
        r=p["items"][0]
        common=[batch["name"],seq,r["platform"],r["shop"]]
        multi=len({item_key(i) for i in p["items"]})>1
        append(waybills,common+[r["carrier"],r["tracking"],r["parcel"],"多款" if multi else "单款",
                               sum(int(i["qty"]) for i in p["items"]),p["reprints"]])
        append(pure,[r["tracking"]])
        for row in p["items"]:
            order=order_key(row)
            key=tuple(row[k] for k in ("shop","sku","product","spec"))
            qty=int(row["qty"])
            append(detail,common+[row["order"],r["carrier"],r["tracking"],row["line"],*key[1:],qty,row["source"],int(order not in orders),r["parcel"]])
            origin=row.get("_origin",{})
            label=p.get("label",{})
            append(traces,[seq,row["platform"],row["shop"],row["order"],r["parcel"],r["tracking"],
                row["line"],row["_id"],origin.get("file",""),origin.get("row",""),origin.get("sha",""),
                Path(label.get("path") or "").name,label.get("page",""),label.get("sha",""),
                *(origin.get(field,"") for field in FIELDS),"分包实装" if row.get("packing") else "单包"])
            orders.add(order)
            goods[key]+=qty
            trace=lookup.setdefault(order,{"packages":{},"qty":0})
            trace["qty"]+=qty
            trace["packages"][seq]=r["tracking"]
    for order,trace in lookup.items():
        seqs=trace["packages"]
        append(cross,[*order,len(seqs),trace["qty"],"、".join(map(str,seqs)),"、".join(seqs.values())])
    for key in sorted(goods):
        append(pick,[*key,goods[key]])
    _save_book(book,path)
    return counts
