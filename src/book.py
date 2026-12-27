"""Rebuild the local book from immutable attempts, label identities and effective dispatch events."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from uuid import uuid4
from typing import NamedTuple
import json
import re

from . import runtime, shipped, quantities
from .dispatch import digest, dump, _workbook, _save_book, positive


def local(at):
    return shipped._time(at).isoformat(" ", timespec="seconds")


def identity(p):
    code = p.get("tracking", "").strip().upper()
    scope = [p.get(k,"") for k in ("platform","shop","carrier")]
    return digest([*scope,code,p.get("parcel",""),p.get("piece",0),p.get("total",0)]
                  if code and all(scope) else ["page",p["pid"]])


def detail(goods):
    return "、".join(" ".join(filter(None, (g.get("sku"), g["name"], g.get("spec"))))
                    + f" ×{g['qty']}{g.get('unit') or '件'}" for g in goods) or "明细待补"


def _sources(c,trial):
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    notes = {(r["run"],r["pid"]):dict(r) for r in c.execute("SELECT * FROM goods_note ORDER BY id")} if "goods_note" in tables else {}
    legacy = {}
    if not trial:
        stamps=dict(c.execute("SELECT run,at FROM book_stamp")) if "book_stamp" in tables else {}
        legacy = {r["page_id"]:dict(r) for r in c.execute("SELECT * FROM completed_tasks")}
        sql = """SELECT a.*,b.status state,b.verify_status v,b.created_at at,b.rowid ordinal,
                 e.facts,e.checksum,e.kind,e.parent,b.locked_page_ids_json ids
                 FROM print_attempts a JOIN print_batches b USING(batch_id)
                 LEFT JOIN print_evidence e ON e.attempt=a.attempt_id
                 ORDER BY b.rowid,a.seq_in_batch"""
        ids = []
        prev = None
        for a in c.execute(sql):
            pid,bid,n,aid = a["page_id"],a["batch_id"],a["seq_in_batch"],a["attempt_id"]
            old = legacy.pop(pid,None)
            good = a["status"]=="confirmed" or (a["status"]=="submitted" and (
                a["v"] in ("verified","verified_by_submit","archived") or
                a["v"]=="render_failed" and a["state"] in ("unknown","partial_failed","submitted")))
            issue = "" if good else {"failed":"失败","reverted":"已撤回","submitting":"提交中"}.get(a["status"],"待核实")
            p = dict(pid=pid)
            try:
                if prev!=bid:
                    ids=json.loads(a["ids"])
                    prev=bid
                if n<1 or ids[n-1]!=pid:
                    raise ValueError()
                if a["facts"]:
                    f=json.loads(a["facts"])
                    if f["pid"]!=pid or f["seq"]!=n or digest([aid,f])!=a["checksum"]:
                        raise ValueError()
                    p=dict(f)
                    snap=f.get("goods") or {}
                    if snap and (snap["pid"]!=pid or snap["file"]!=f["file"] or snap["page"]!=f["page"]):
                        raise ValueError()
                    p["goods"]=snap.get("goods",[])
                    if not p["goods"] and snap.get("reason")=="打印失败，请核对出纸再处理":
                        # v0.3.7 could freeze an earlier refusal in a successful receipt.
                        # Never infer a shipment from the packing list or current OCR.
                        p["retry_missing"]=True
                    p["shop"]=f["shop"] or snap.get("shop","")
                    p["copies"]=f["settings"].get("copies",1)
                elif old:
                    p.update(_old(old))
                else:
                    page=c.execute("SELECT file_hash,page_index,parsed_snapshot_json FROM pages WHERE page_id=?",(pid,)).fetchone()
                    if page:
                        rec=json.loads(page[2])
                        p.update(tracking=rec.get("tracking_no",""),carrier=rec.get("carrier",""),shop=rec.get("shop_name",""),
                                 file=page[0],page=page[1])
            except (ValueError,KeyError,IndexError,TypeError,AttributeError):
                issue="凭据不符"
                p={"pid":pid}
            proof="人工确认" if a["status"]=="confirmed" else "分段已提交" if a["v"]=="render_failed" else "提交通过"
            if a["v"] == "archived":
                proof = "历史归档"
            if not issue and not p.get("tracking","").strip():
                issue="无号待核"
            if issue:
                proof = issue
            p["parent"]=a["parent"]
            yield _row(p,bid,stamps.get(bid,a["at"]),a["ordinal"],n,aid,issue,bool(a["reprint_flag"]),proof,notes)
        for old in legacy.values():
            yield _row(_old(old),old["batch_id"],old["completed_at"],old["id"],1,"old"+str(old["id"]),
                       "",False,"历史归档",notes)
    elif "print_manifest" in tables:
        for i,run,stamp,body,checksum in c.execute(
                "SELECT rowid,run,created,facts,checksum FROM print_manifest WHERE trial=1 ORDER BY rowid"):
            try:
                facts=json.loads(body)
                if digest([run,True,stamp,facts])!=checksum: raise ValueError()
                pages=facts["pages"]
            except (ValueError,KeyError,TypeError):
                yield _row(dict(pid=run),run,stamp,i,1,run,"清单不符",False,"模拟",notes)
                continue
            for p in pages:
                if "tracking" not in p:
                    page=c.execute("SELECT parsed_snapshot_json FROM pages WHERE page_id=? AND file_hash=? AND page_index=?",
                                   (p["pid"],p["file"],p["page"])).fetchone()
                    if page:
                        saved=json.loads(page[0])
                        if digest(saved.get("tracking_no") or p["pid"])[:12]==p["ref"]:
                            p.update(tracking=saved.get("tracking_no",""),carrier=saved.get("carrier",""))
                p.update(copies=facts["copies"])
                yield _row(p,run,stamp,i,p["seq"],run+"/"+str(p["seq"]),p.get("exception",""),
                           p.get("reason")=="补打不新增备货","模拟",notes)


def _old(row):
    items=json.loads(row["items_json"] or "[]")
    goods=[dict(name=x["name"],spec=x.get("specification",""),qty=int(x["quantity"]))
           for x in items if x.get("name") and positive(x.get("quantity"))]
    return dict(pid=row["page_id"],tracking=row["tracking_no"],carrier=row["carrier"],file=row["file_hash"],
                goods=goods if len(items)==len(goods) else [],page=row["page_index"],prior=row["print_count"]-1)


def _row(p,bid,at,ordinal,n,aid,issue,repeat,proof,notes):
    p["changes"]=[]
    note=notes.get((bid,p["pid"]))
    if note and note["seq"]==n and not repeat:
        before=p.get("goods",[])
        p["goods"]=[dict(name=note["name"],spec=note["spec"],qty=note["qty"])]
        p["changes"].append(("历史更正",local(note["stamp"]),before,p["goods"]))
        proof+=" · 已更正"
    if p.get("retry_missing") and not issue and not p["goods"]:
        proof+=" · 重试缺件数，请核原件补录"
    try:
        stamp=local(at)
    except ValueError:
        stamp,issue="","时间待核"
    p.update(at=stamp,ordinal=ordinal,seq=n,run=bid,aid=aid,issue=issue,repeat=repeat,proof=proof,
             key=identity(p),sent="",batch="",revision=0,log=[],history=[],printed=True)
    for k in ("tracking","carrier","wave","shop","platform","file"):
        p.setdefault(k,"")
    p.setdefault("goods",[])
    p.setdefault("copies",1)
    return p


def _dispatch(c,rows,trial):
    bypage={r["pid"]:r for r in rows if not r["issue"]}
    events=defaultdict(list)
    shipped_by_date=defaultdict(dict)
    for bid,i,key,kind,at in c.execute("SELECT batch,id,parcel,kind,at FROM dispatch_event ORDER BY rowid"):
        if kind not in shipped.NON_SHIPPING:
            events[bid].append((i,key,kind,at))
    for bid,name,born,state in c.execute("SELECT id,name,created,status FROM dispatch_batch ORDER BY rowid"):
        history=events.get(bid,[])
        error=""
        try:
            sent=shipped._effective(history,state,born,datetime.now()) if history or state=="已发" else None
            groups=defaultdict(list)
            details=shipped._lines(c,bid,name,sent or datetime.now())
            if sent:shipped_by_date[sent.date()][bid]=details
            for line,packed in details:
                groups[line.parcel].append(line)
        except (ValueError,TypeError,IndexError,AttributeError,KeyError):
            error="登记待核"
            sent=None
            groups={}
        for seq,key,pid in c.execute("SELECT seq,parcel,page_id FROM dispatch_lock WHERE batch=? ORDER BY seq",(bid,)):
            r=bypage.get(pid)
            if not r and not history and state!="已发": continue
            lines=groups.get(key,[])
            if not r:
                r=_row(dict(pid=pid),bid,born,0,seq,"ship/"+key,error,False,"旧批登记",{})
                r.update(at="",printed=False)
                rows.append(r)
            if lines:
                first=lines[0]
                if r["tracking"] and r["tracking"]!=first.tracking or r["shop"] and r["shop"]!=first.shop:
                    r["issue"]="归属待核"
                    continue
                r.update(platform=first.platform,shop=first.shop,tracking=first.tracking,
                         goods=[dict(name=l.product,spec=l.spec,sku=l.sku,qty=l.units) for l in lines])
            if lines and not r["carrier"]:
                info=c.execute("SELECT parcels FROM dispatch_batch WHERE id=?",(bid,)).fetchone()
                r["carrier"]=json.loads(info[0])[seq-1]["items"][0]["carrier"]
            r.update(batch=bid,wave=name,revision=len(history),sent=local(sent.isoformat()) if sent else "",
                     log=[(x[2],local(x[3])) for x in history if x[3] and not error])
            if error:r["issue"]=error
    disputed={bid for daily in shipped_by_date.values() for bid in shipped._ambiguous_packing(daily)}
    for r in rows:
        if r["batch"] in disputed:r["issue"]="装包待核"


class DetailChange(NamedTuple):
    run: str
    pid: str
    seq: int
    file: str
    page: int
    method: str
    stamp: str
    goods: list

    @property
    def identity(self):
        return self.run,self.pid,self.seq,self.file,self.page


def read_change(aid,payload,checksum):
    """Read the original, checksummed tuple including its optional registration tail."""
    body=json.loads(payload)
    if (not isinstance(body,list) or len(body) not in (8,9)
            or digest([aid,body])!=checksum):
        raise ValueError("补录凭据不符")
    change=DetailChange(*body[:8])
    if not isinstance(change.goods,list) or not isinstance(change.stamp,str):
        raise ValueError("补录内容不符")
    return change


def same_page_receipt(row,raw):
    """Does this physical page still refer to the first print or a verified reprint?"""
    key=(raw["last_attempt_id"],raw["page_id"],raw["last_batch_id"])
    return (not row["issue"] and
            (raw["page_id"],raw["file_hash"],raw["page_index"])==
            (row["pid"],row["file"],row["page"]) and key in row["receipts"])


def _effective_sources(c,trial,*,apply_holds=True):
    rows=[]
    known={}
    attempts={}
    for r in _sources(c,trial):
        original=known.get(r["key"])
        parent=attempts.get(r.get("parent"))
        if r["repeat"] and parent and parent["pid"]==r["pid"] and parent["file"]==r["file"]:
            original=parent
        if r["repeat"] and not r["issue"] and not trial and r.get("related") and not parent:
            r["issue"]="补打关联待核"
        if r["repeat"] and not r["issue"] and parent and parent["pid"]!=r["pid"]:
            # A copy from a different document must cite the verified first attempt
            # in its frozen evidence, with the exact platform/shop/parcel identity.
            if (parent is not original or not r.get("authorized") or
                    r.get("related")!=["duplicate",parent["run"],parent["aid"]] or
                    not all(r.get(k) for k in ("tracking","carrier","platform","shop"))):
                r["issue"]="补打关联待核"
        if not r["issue"] and original:
            if (parent is original and (parent["pid"]==r["pid"] and parent["file"]==r["file"]
                    or parent["pid"]!=r["pid"] and r["repeat"])):
                original["receipts"].append((r["aid"],r["pid"],r["run"]))
            attempts[r["aid"]]=original
            original["history"].append((r["at"],r["run"],r["copies"],r["proof"]))
            continue
        if r["repeat"] and not r["issue"]:
            from .book_recovery import effective_copy
            if not trial and effective_copy(c,r["aid"]):
                r.update(repeat=False,proof="首打核实未出纸 · 仅计已核验补打")
            else:
                r["issue"]="补打关联待核" if r.get("parent") else "重复未计"
        if not r["issue"]:
            r["receipts"]=[(r["aid"],r["pid"],r["run"])]
            known[r["key"]]=r
            attempts[r["aid"]]=r
        rows.append(r)
    if not trial and c.execute("SELECT 1 FROM sqlite_master WHERE name='book_detail'").fetchone():
        by_id={r["aid"]:r for r in rows if not r["issue"]}
        for idx,aid,payload,checksum in c.execute("SELECT id,aid,payload,checksum FROM book_detail ORDER BY id"):
            r=by_id.get(aid)
            if not r:continue
            try:
                change=read_change(aid,payload,checksum)
                if change.identity!=(r["run"],r["pid"],r["seq"],r["file"],r["page"]):
                    raise ValueError()
                r["changes"].append((change.method,local(change.stamp),r["goods"],change.goods))
                r["goods"]=change.goods
                r["addendum"]=idx
                r["proof"]=r["proof"].split(" · ")[0]+" · "+change.method
            except (ValueError,TypeError,IndexError,KeyError):
                r["issue"]="补录凭据待核"
    if not trial and apply_holds:
        from .quantity_audit import for_book
        for_book(c,rows)
    return rows,known


def snapshot(db):
    trial=not runtime.formal()
    with db.batch_transaction(read_only=True) as c:
        rows,known=_effective_sources(c,trial)
        _dispatch(c,rows,trial)
        for event,key,kind,stamp in c.execute("SELECT id,parcel,kind,at FROM book_event WHERE trial=? ORDER BY id",(trial,)):
            r=known.get(key)
            if r is not None and not r["batch"]:
                r["revision"]=event
                r["log"].append((kind,local(stamp)))
                if kind=="已发":
                    r["sent"]=local(stamp)
                elif kind=="冲正":
                    r["sent"]=""
        for r in rows:
            r["qty"]=sum(g["qty"] for g in r["goods"]) if not r["issue"] else 0
            r["state"]=r["issue"] or ("已发" if r["sent"] else "待发" if r["printed"] else "已冲正")
            r["count"]=len(r["history"])+r.get("prior",0)
            r["trial"]=trial
        return rows


def outstanding(db):
    """Recover first prints with durable evidence, including 0.3.4 and 0.3.5."""
    with db.batch_transaction(read_only=True) as c:
        return [row[0] for row in c.execute("""SELECT DISTINCT a.batch_id FROM pages p
            JOIN print_attempts a ON a.attempt_id=p.last_attempt_id AND a.page_id=p.page_id
            JOIN print_evidence e ON e.attempt=a.attempt_id
            JOIN print_batches b ON b.batch_id=a.batch_id
            WHERE (p.is_active=1 OR NOT EXISTS (SELECT 1 FROM completed_tasks t WHERE t.page_id=p.page_id))
            AND e.kind IN ('first','reprint','duplicate') AND e.code<>''
            AND (a.status='confirmed' OR (a.status='submitted' AND b.verify_status IN
                 ('verified','render_failed'))) ORDER BY b.rowid""")]


def close_run(desk,bid):
    """Return archived IDs, an empty set for a proven retained-only run, or None without a receipt."""
    from .carriers import is_valid_tracking_no
    runtime.require_formal()
    db=desk.db
    with db.batch_transaction() as c:
        batch=db.get_print_batch(bid)
        if not batch:return
        ready=[]
        retained=False
        recover=set()
        for a in batch["attempts"]:
            if a["status"]!="confirmed" and not (a["status"]=="submitted" and
                    (batch["verify_status"]=="verified" or (batch["verify_status"]=="render_failed"
                     and a["spool_job_id"] and batch["status"] in ("partial_failed","unknown")))):
                continue
            row=c.execute("""SELECT p.*,e.facts,e.checksum FROM pages p JOIN print_evidence e
                    ON e.attempt=p.last_attempt_id WHERE p.page_id=? AND p.last_batch_id=?
                    AND p.last_attempt_id=?""",(a["page_id"],bid,a["attempt_id"])).fetchone()
            if not row:continue
            facts=json.loads(row["facts"])
            gap=not row["is_active"] or facts.get("route")=="batch"
            if gap and c.execute("SELECT 1 FROM completed_tasks WHERE page_id=?",(a["page_id"],)).fetchone():
                continue
            if facts.get("route") not in ("home","queue","sync","batch"):continue
            if digest([a["attempt_id"],facts])!=row["checksum"]:
                raise ValueError("提交凭据不完整")
            r=db._row_to_waybill_record(row)
            same=(facts["pid"],facts["tracking"],facts["file"],facts["page"])==(
                r.page_id,r.tracking_no,r.file_sha256,r.page_index)
            if (not is_valid_tracking_no(r.tracking_no) or r.is_archived_reloaded
                    or r.is_duplicate and not a["reprint_flag"] or r.is_multi_piece and not r.piece_index):
                # Acknowledged original, but not eligible for shipping or archival.
                retained |= same and not gap
                continue
            if not same:
                raise ValueError("原件与回执不一致")
            if gap:
                from . import print_plan,book_recovery
                if print_plan.unresolved_page(c,r.page_id):continue
                if not book_recovery.verified_gap(c,r,a["attempt_id"]):
                    raise ValueError("旧批原件、补打或登记关联待核")
                recover.add(r.page_id)
            ready.append(r)
        if not ready:return set() if retained else None
        ids={r.page_id for r in ready}
        desk.registered_print(bid,ids)
        # The book is a projection of signed-off attempts. Verify the same rows the operator sees.
        rows=snapshot(db)
        booked={receipt for r in rows if not r["issue"] and r["printed"]
                for receipt in r.get("receipts",())}
        if any((r.last_attempt_id,r.page_id,bid) not in booked for r in ready):
            raise ValueError("发货簿尚未核对完整")
        early={r.last_attempt_id for r in ready if r.product_issue=="待补识别"}
        if recover:
            # The archive writer requires active=1. Restore only inside this transaction
            # after verifying ownership, content and receipt. Roll back the entire repair on error.
            c.executemany("UPDATE pages SET is_active=1,selected=0 WHERE page_id=? AND is_active=0",[(pid,) for pid in recover])
            c.executemany("DELETE FROM queue_removed WHERE pid=?",[(pid,) for pid in recover])
        saved=db.archive_pages_to_completed(ready,batch_id=bid,receipt_only=True)
        if ids!={r["page_id"] for r in saved}:
            raise ValueError("归档未完成")
        if early:
            from . import book_scan
            book_scan.enqueue(c,[r for r in rows if r["aid"] in early and r["run"]==bid])
        return ids


def additions(c,now,day):
    """Include unbatched registrations in the existing daily query, never invent order IDs."""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='book_event'").fetchone():
        return [],[]
    trial=not runtime.formal()
    bykey={}
    for key,kind,stamp in c.execute("SELECT parcel,kind,at FROM book_event WHERE trial=? ORDER BY id",(trial,)):
        if kind=="已发" and shipped._time(stamp)<=now and shipped._time(stamp).date()==day:
            bykey[key]=stamp
        else:
            bykey.pop(key,None)
    if not bykey:return [],[]
    locked={r[0] for r in c.execute("SELECT page_id FROM dispatch_lock")}
    rows=[]
    warnings=[]
    old=c.row_factory
    from .vault import row_type
    c.row_factory=row_type(c)
    try:
        for r in _effective_sources(c,trial)[0]:
            if r["issue"] or r["repeat"] or r["key"] not in bykey or r["pid"] in locked:continue
            stamp=bykey.pop(r["key"])
            if r.get("quantity_issue"):
                warnings.append("旧单数量待核，已保留包裹，商品数量暂不计入")
            elif not r["goods"]:warnings.append("发货簿中有包裹缺少商品件数")
            for i,g in enumerate(r["goods"] or [{}],1):
                rows.append(shipped.Line(r["wave"] or r["run"],stamp,r["key"],r["tracking"],
                            r["platform"],r["shop"],"",g.get("sku",""),g.get("name","待补"),
                            g.get("spec",""),int(g.get("qty",0)),str(i),g.get("unit") or "件",
                            placeholder=not r["goods"]))
    finally:c.row_factory=old
    return rows,warnings


def select(rows,start="",end="",axis="at",search=""):
    selected=[]
    for r in rows:
        when=r[axis]
        if (axis=="sent" and not when) or (start and when[:10]<start) or (end and when[:10]>end):
            continue
        contents=(r["tracking"],r["carrier"],r["shop"],r["wave"],r["run"],r["state"],detail(r["goods"]),
                  " ".join(g.get("sku","") for g in r["goods"]),r["pid"])
        if search.strip().casefold() not in " ".join(contents).casefold():continue
        selected.append(r)
    return sorted(selected,key=lambda r:(r[axis],r["ordinal"],-r["seq"]),reverse=True)


def amounts(rows, *, sent=False):
    return quantities.goods(g for r in rows if not r["issue"] and (not sent or r["sent"]) for g in r["goods"])


def counts(rows,run=""):
    totals=Counter()
    for r in rows:
        if not r["issue"]:
            totals["printed"]+=int(r["printed"] and (not run or r["run"]==run))
            totals["pending"]+=int(r["state"]=="待发")
            totals["sent"]+=int(bool(r["sent"]))
            totals["units"]+=r["qty"] if r["sent"] else 0
            totals["goods"]+=r["qty"]
        totals["excluded"]+=int(bool(r["issue"] or not r["qty"]))
        totals["repeat"]+=sum(h[1]==run for h in r["history"]) if run else r["count"]
    return totals


def mark(desk,choice,reverse=False):
    """Recheck inside the writer transaction. Never widen a partial selection to a whole batch."""
    db=desk.db
    trial=not runtime.formal()
    if not choice:raise ValueError("请先选择包裹")
    with db.batch_transaction() as c:
        current=snapshot(db)
        table={r["aid"]:r for r in current}
        if any(table.get(r["aid"])!=r or r["trial"]!=trial for r in choice):
            raise ValueError("登记或回执已变化，请刷新再选")
        if not reverse and any(r.get("quantity_issue") for r in choice):
            raise ValueError("旧单数量待核，请先在发货簿看原件并更正")
        from .print_plan import unresolved_page
        if not trial and any(not r["issue"] and unresolved_page(c,r["pid"]) for r in choice):
            raise ValueError("关联回执待核，请先核对是否出纸")
        selected={r["pid"] for r in choice}
        touched=set()
        done=0
        now=datetime.now().isoformat(timespec="seconds")
        for r in choice:
            if r["issue"] or r["state"]!=("已发" if reverse else "待发"):continue
            bid=r["batch"]
            kind="冲正" if reverse else "已发"
            if bid:
                if bid in touched:continue
                touched.add(bid)
                locked={x[0] for x in c.execute("SELECT page_id FROM dispatch_lock WHERE batch=?",(bid,))}
                if (not locked.issubset(selected) or any(x["state"]!=r["state"] for x in choice if x["pid"] in locked)
                    or len([x for x in choice if x["batch"]==bid])!=len(locked)):
                    continue
                if reverse or trial:
                    c.execute("UPDATE dispatch_batch SET status=? WHERE id=?",("已打印" if reverse else "已发",bid))
                    c.execute("INSERT INTO dispatch_event VALUES(?,?,?,?,?)",(uuid4().hex,bid,"",kind,now))
                else:
                    desk.event(bid,"已发")
                done+=len(locked)
            else:
                c.execute("INSERT INTO book_event(trial,parcel,kind,at) VALUES(?,?,?,?)",(trial,r["key"],kind,now))
                done+=1
        return done


def seed(db):
    if runtime.formal(): raise PermissionError("只用于演练")
    now=datetime.now()
    yesterday=(now-timedelta(days=1)).replace(hour=16,minute=30,second=0)
    with db.batch_transaction() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS print_manifest(
            run TEXT PRIMARY KEY, trial INTEGER NOT NULL, created TEXT NOT NULL,
            facts TEXT NOT NULL, checksum TEXT NOT NULL)""")
        day=now.strftime("%Y%m%d")
        if c.execute("SELECT 1 FROM print_manifest WHERE run=?",("演练早班"+day,)).fetchone():return
        def put(label,stamp,specs):
            run="演练"+label+day
            pages=[]
            for i,(n,shop,name,spec,qty) in enumerate(specs,1):
                pages.append(dict(pid="sample/"+day+"/"+str(n),seq=i,tracking="000"+day+f"{n:04d}",platform="演练",
                      shop=shop,carrier="圆通" if n%2 else "中通",wave=label,reason="补打不新增备货" if label=="补打" else "" if qty else "待核实",
                      exception="待核实" if not qty else "",goods=[dict(name=name,spec=spec,qty=qty,shop=shop,platform="演练",sku="",row=1)] if qty else [],tail=f"{n:04d}",
                      version="",file="",page=i,lock="",ref="",source="合成"))
            facts=dict(format=1,pages=pages,copies=1,paper="演练",bills=len(pages),other=[],hidden=0)
            at=stamp.isoformat(timespec="seconds")
            c.execute("INSERT INTO print_manifest VALUES(?,1,?,?,?)",(run,at,dump(facts),digest([run,True,at,facts])))
            return pages
        cross=[(1,"栖川店","茶杯","白釉",2)]
        first=put("早班",yesterday,cross)[0]
        put("补打",now,cross)
        put("午班",now,[(2,"青禾店","浴巾","米色",3),(3,"栖川店","帆布袋","浅蓝",2),
                         (4,"青禾店","马克杯","白色",1),(5,"青禾店","待核","",0)])
        c.execute("INSERT INTO book_event(trial,parcel,kind,at) VALUES(1,?,'已发',?)",(identity(first),now.isoformat(timespec="seconds")))


def export(rows,target,scope,axis="at",run=""):
    if not rows:raise ValueError("当前条件没有可导出的记录")
    valid=[r for r in rows if not r["issue"]]
    numbers=[r["tracking"] for r in valid if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*",r["tracking"])]
    if target.suffix==".txt":
        if not numbers:raise ValueError("没有可安全导出的有效单号")
        target.write_text("\n".join(numbers)+"\n","utf8")
        return len(numbers)
    all_qty=amounts(valid)
    sent_qty=amounts(valid,sent=True)
    mixed=len(all_qty)>1
    book,sheet,append=_workbook()
    ws=sheet("发货明细",["打印时间","店铺","承运商","运单号","商品及规格",quantities.column(all_qty),"状态","发货时间","批次","打印批号","份数","补打次数","依据","页标识"])
    for col,width in dict(A=23,D=28,E=42,H=23,I=22,J=32,M=23,N=42).items():ws.column_dimensions[col].width=width
    audit=sheet("补打与更正",["运单号","操作","时间","批次","份数","依据"])
    changes=sheet("印后更正",["运单号","打印批号","原页","操作","记录时间","更正前","更正后"])
    group=Counter()
    for r in rows:
        append(ws,[r["at"],r["shop"],r["carrier"],r["tracking"],detail(r["goods"]),r["qty"] or None,r["state"],
                   r["sent"],r["wave"],r["run"],r["copies"],r["count"],r["proof"],r["pid"]])
        for stamp,repeat_run,copies,proof in r["history"]:
            append(audit,[r["tracking"],"补打",stamp,repeat_run,copies,proof])
        for kind,stamp in r["log"]:append(audit,[r["tracking"],kind,stamp,r["wave"],None,"登记"])
        for method,stamp,before,after in r.get("changes",()):
            append(changes,[r["tracking"],r["run"],r["pid"],method,stamp,detail(before),detail(after)])
        if not r["issue"]:
            for g in r["goods"]:
                group[r["shop"],g.get("sku",""),g["name"],g.get("spec",""),r["state"],g.get("unit") or "件"]+=g["qty"]
    stats=sheet("汇总",["查询范围","其中已打印包" if axis=="sent" else "首打包","待发包","已发包",
                      quantities.column(all_qty,"已发件","已发"),quantities.column(all_qty,"可核件数","可核"),
                      "异常或缺件数行" if quantities.standard(all_qty) else "异常或缺数量行","关联补打次数"])
    stats.column_dimensions["A"].width=72
    stats.column_dimensions["B"].width=20
    total=counts(rows,run)
    append(stats,[scope]+[total[k] for k in ("printed","pending","sent","units","goods","excluded","repeat")])
    # Keep the legacy numeric cells for importers, but do not claim an unknown amount is zero.
    if valid and not all_qty:
        stats["F2"].number_format='0;-0;"待核"'
    if total["sent"] and not sent_qty:
        stats["E2"].number_format='0;-0;"待核"'
    goods=sheet("商品汇总",["店铺","SKU","商品名","规格","状态","件数" if quantities.standard(all_qty) else "数量","单位"])
    for k,n in group.items():append(goods,[*k[:-1],n,k[-1]])
    ids=sheet("纯单号",["运单号"])
    for code in numbers:append(ids,[code])
    if mixed:
        split=sheet("分单位数量",["单位","已发数量","可核数量"])
        for unit,n in all_qty.items():
            append(split,[unit,sent_qty.get(unit),n])
        for col,parts in (("E",sent_qty),("F",all_qty)):
            stats.column_dimensions[col].width=32
            if parts:quantities.annotate(stats[col+"2"],parts)
    _save_book(book,target)
    return len(rows)
