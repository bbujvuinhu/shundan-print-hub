"""明确授权的店铺记忆及同类修订。原始订单永远保留，查询时才投影记忆。"""
from collections import defaultdict
import json
import re

from .catalog import set_alias
from .dispatch import FIELDS, alias_key, digest, dump, now, positive
from .work_tasks import reason

ALLOWED = {"缺少品名"}
UNSAFE = re.compile(r"收件|寄件|地址|手机|电话|运单|订单号|指令|忽略|打印|执行|删除|发货|https?://|[\r\n<>]|(?<!\d)1[3-9]\d{9}(?!\d)|[×*]\s*\d+|\d+\s*件")


def valid_key(parts):
    platform, shop, sku, name, spec = parts
    return bool(platform and shop and (name or sku) and spec
                and all(len(v) <= 100 and not UNSAFE.search(v) for v in parts)
                and not any(v.strip() in {"未知", "待确认", "不详", "无", "-", "?"} for v in parts if v))


def validate(parts, value):
    value={k:v for k,v in value.items() if k!="location"}
    if (not valid_key(parts) or set(value) != set(FIELDS) or not all(value.values())
            or parts[-1] != value["spec"] or (parts[2] and parts[2] != value["sku"])
            or any(len(v) > 100 or UNSAFE.search(v) for v in value.values())):
        raise ValueError("记忆须有平台、店铺、原规格、货号或精确别名。请补全标准商品且勿改码、改规格或夹带其他信息。")


def layout_key(page):
    return "|".join([page.source_format, page.raw_lang, page.parse_method,
                     "多件" if page.is_multi_piece else "单件"])


class Lookup:
    """兼容既有精确别名。仅现场单独授权的记忆允许以同货号或别名补缺。"""
    def __init__(self, aliases, memories, source):
        self.aliases, self.memories = aliases, memories
        self.by_key = defaultdict(set)
        self.conflicts = set()
        definitions = defaultdict(set)
        for key, value in aliases.items():
            platform, shop, sku, name, spec = json.loads(key)
            pairs=[(sku,name),(sku,""),("",name)]
            if key in memories:
                code,title=value.get("sku",""),value.get("product","")
                pairs.extend([(code,title),(code,""),("",title)])
            for code, title in pairs:
                if code or title:
                    self.by_key[dump([platform, shop, code, title, spec])].add(key)
            if value.get("sku"):
                definitions[(platform, shop, value["sku"], value.get("spec", spec))].add(
                    value.get("product"))
        if memories:
            approved_ids={m["example"] for m in memories.values()}
            for obj in source:
                raw = json.loads(obj["raw"])
                platform, shop, sku, name, spec = json.loads(alias_key(raw))
                if sku and name:
                    for pair in ((sku,""),("",name)):
                        broad = dump([platform, shop, *pair, spec])
                        for candidate in self.by_key.get(broad, ()):
                            if candidate not in memories:
                                continue
                            approved = aliases[candidate]
                            original = json.loads(candidate)
                            if (sku not in (original[2], approved.get("sku")) or
                                    name not in (original[3], approved.get("product"))):
                                self.conflicts.add(candidate)
                if not obj["revised"] or obj["id"] in approved_ids:
                    continue
                edited = json.loads(obj["revised"])
                k = alias_key(raw)
                if (edited.get("_manual") and k in memories and k in aliases and obj["id"]>memories[k]["through"] and any(
                        edited.get(f) != aliases[k].get(f) for f in FIELDS)):
                    self.conflicts.add(k)
        for key, v in aliases.items():
            scope = tuple(json.loads(key)[:2]) + (v.get("sku"), v.get("spec", ""))
            if len(definitions[scope]) > 1:
                self.conflicts.add(key)

    def apply(self, row, *, arrived_at=None, layout=None):
        if row.get("_manual") or row["source"] in ("人工核正","面单核正") or row.get("duplicate"):
            return
        raw_key = row["_alias"]
        keys = self.by_key.get(raw_key, set())
        if not keys:
            return
        if not keys.intersection(self.memories):
            known = self.aliases.get(raw_key)
            if known:
                row.update({k:str(v) for k,v in known.items() if k in FIELDS})
                row["source"]="已核商品映射"
            return
        if len(keys)!=1 or keys & self.conflicts:
            row["_blocked"]="同店记忆存在多种定义，须人工核实"
            return
        key = next(iter(keys))
        proof = self.memories[key]
        if proof.get('layout') and proof['layout'] != layout:
            return
        if arrived_at is not None:
            if arrived_at.replace(" ","T") <= proof["at"].replace(" ","T"):
                return
        elif row["_id"] <= proof["through"]:
            return  # 预览中跳过的订单不追补
        value = self.aliases[key]
        try:
            validate(json.loads(key), value)
        except ValueError:
            row["_blocked"]="记忆定义不完整或规格变化，请停用后核实"
            return
        if not positive(row["qty"]):
            return
        row["_memory"] = dict(key=key, at=proof["at"], example=proof["example"],
                              original={k:row[k] for k in FIELDS})
        row.update({k:value[k] for k in FIELDS})
        row["source"]="同店商品记忆"


def eligible(p):
    if (p.get("orphan") or not p["page_id"] or len(p["items"])!=1
            or (p["issue"] and reason(p) not in ALLOWED) or ("；" in p["issue"] and not p.get("suggested"))):
        return False
    r = p["items"][0]
    return (not r.get("_manual") and not r.get("_memory") and not r.get("duplicate")
            and r.get("source") not in ("已核商品映射","人工核正","面单核正")
            and positive(r["qty"]) and valid_key(json.loads(r["_alias"])) and not p.get("protected"))


def signature(p):
    r = p["items"][0]
    return (p["issue"], r["_alias"], r["wave"], r["source"], r["packing"], r["carrier"], dump(p.get("suggested")))


def snapshot(desk, con):
    return digest([[tuple(r) for r in con.execute(sql)] for sql in (
        "SELECT id,digest,revised,disabled FROM dispatch_input ORDER BY id",
        "SELECT page_id,field_version,is_active,batch_state FROM pages ORDER BY page_id",
        "SELECT * FROM dispatch_lock ORDER BY parcel",
        "SELECT * FROM dispatch_setting WHERE kind IN ('memory','alias','inactive_alias','label_source') ORDER BY kind,name",
        "SELECT page_id FROM completed_tasks ORDER BY page_id")])


def propose(desk, parcel, scope):
    with desk.db.batch_transaction() as con:
        active = desk.db.load_active_pages()
        parts = desk.pending(active)
        if not eligible(parcel) or parcel not in parts:
            raise ValueError("当前资料已变化或缺少同类依据，请刷新并逐行核对")
        pages = {r.page_id:r for r in active}
        manual = {r[0] for r in con.execute(
            "SELECT page_id FROM pages WHERE manual_overrides_json NOT IN ('{}','','null')")}
        targets = [p for p in parts if eligible(p) and p["key"] in scope
                   and layout_key(pages[p['page_id']])==layout_key(pages[parcel['page_id']])
                   and signature(p)==signature(parcel) and p["page_id"] not in manual
                   and not pages[p["page_id"]].manual_verified and not pages[p["page_id"]].is_multi_piece]
        if parcel not in targets:
            raise ValueError("已人工核正或多件面单，请单独核对")
        targets.sort(key=lambda p:p!=parcel)
        return dict(stamp=snapshot(desk,con), rows=[p["items"][0] for p in targets],
                    scope=sorted(scope), key=parcel["key"], layout=layout_key(pages[parcel["page_id"]]))


def commit(desk, plan, ids, value, remember):
    """事务内重建候选，未明确选择的行与已存在的预览外行不参与。"""
    with desk.db.batch_transaction() as con:
        if snapshot(desk,con)!=plan["stamp"]:
            raise ValueError("预览后资料变化，请重新核对")
        active=desk.db.load_active_pages()
        first=next((p for p in desk.pending(active) if p["key"]==plan["key"]),None)
        if not first or propose(desk,first,plan["scope"])!=plan:
            raise ValueError("候选已变化，请重新预览")
        rows=plan["rows"]
        if not ids or not set(ids).issubset({r["_id"] for r in rows}):
            raise ValueError("请勾选已逐一核实的候选")
        key=rows[0]["_alias"]
        validate(json.loads(key),value)
        before=[]
        for r in rows:
            if r["_id"] in ids:
                before.append(tuple(con.execute("SELECT id,revised FROM dispatch_input WHERE id=?",(r["_id"],)).fetchone()))
                desk.revise(r["_id"],value)
        if remember:
            if any(key in desk.settings(t) for t in ("memory","alias","inactive_alias")):
                raise ValueError("该范围已有定义，请从商品库核对、启用或修改")
            for obj in con.execute("SELECT raw,revised FROM dispatch_input WHERE revised IS NOT NULL AND disabled=0"):
                prev=json.loads(obj["revised"])
                if (prev.get("_manual") and alias_key(json.loads(obj["raw"]))==key
                        and any(prev[k]!=value[k] for k in FIELDS)):
                    raise ValueError("同店原文存在不同人工修订，不能记住")
            set_alias(desk,key,value)
            proof=dict(through=con.execute("SELECT max(id) FROM dispatch_input").fetchone()[0],
                       example=before[0][0],at=now(),layout=plan['layout'])
            con.execute("INSERT INTO dispatch_setting VALUES('memory',?,?)",(key,dump(proof)))
            desk._log(con,"memory",key,None,proof)
        if any(p["issue"] for p in desk.pending(active) if any(r["_id"] in ids for r in p["items"])):
            raise ValueError("修订与面单或订单不一致，整组已回滚，请逐一核对")
        changes=desk.reconcile(active)
        return dict(before=before, memory=key if remember else "", stamp=snapshot(desk,con)),changes


def undo(desk, ticket):
    with desk.db.batch_transaction() as con:
        if snapshot(desk,con)!=ticket["stamp"]:
            raise ValueError("订单、记忆或批次已变化，不能覆盖后续操作。可在商品库停用记忆。")
        key=ticket["memory"]
        if key:
            for kind in ("alias","memory"):
                old=desk.settings(kind)[key]
                con.execute("DELETE FROM dispatch_setting WHERE kind=? AND name=?",(kind,key))
                desk._log(con,kind,key,old,None)
        for ident,prev in ticket["before"]:
            _,current=desk.source(ident)
            con.execute("UPDATE dispatch_input SET revised=? WHERE id=?",(prev,ident))
            desk._log(con,"undo_goods",ident,current,desk.source(ident)[1])
        return desk.reconcile(desk.db.load_active_pages())
