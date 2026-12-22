"""Transactional pairing of page identities. Original XPS files and reception history never change."""
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path

from .models import apply_safety_review_policy, make_page_id, UNCONFIRMED_CARRIERS, ProductItem
from .detail_sheet import PENDING

def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS detail_link(
        child TEXT PRIMARY KEY, owner TEXT NOT NULL, position INTEGER NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS by_detail_owner ON detail_link(owner)")
    c.execute("""CREATE TABLE IF NOT EXISTS detail_scan(pid TEXT PRIMARY KEY, digest TEXT NOT NULL)""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS detail_purge AFTER DELETE ON pages BEGIN
        DELETE FROM detail_link WHERE owner=OLD.page_id OR child=OLD.page_id;
        DELETE FROM detail_scan WHERE pid=OLD.page_id;
        END""")

def clean_duplicate(r):
    if r.duplicate_kind=="session":
        r.is_duplicate=False
        r.duplicate_kind="none"
        r.duplicate_info=""
        r.duplicate_count=1
    r.review_reasons=[s for s in r.review_reasons if not s.startswith("重复（") and s!="重复运单号"]
    apply_safety_review_policy(r,preserve_manual_selection=True)

def safe_edit(c,r):
    if (r.is_archived_reloaded or r.batch_state!="pending" or r.print_status!="待打印"
            or r.duplicate_kind=="history" or r.is_multi_piece or r.source_format!="XPS"
            or r.page_id!=make_page_id(r.file_sha256,r.page_index-1)):
        return False
    return not c.execute("""SELECT 1 FROM completed_tasks WHERE page_id=?
              UNION ALL SELECT 1 FROM print_attempts WHERE page_id=? AND status NOT IN ('failed','reverted')
              UNION ALL SELECT 1 FROM dispatch_lock WHERE page_id=?""",(r.page_id,)*3).fetchone()

def protected(r,row):
    return bool(r.manual_verified or r.erp_product or r.product_source.startswith(("AI ","订单表","人工")) or
                row["manual_overrides_json"] not in ("{}","null",""))

def persist(db,r):
    row=db.get_page(r.page_id)
    db.upsert_page(r,sort_order=row["sort_order"],is_active=bool(row["is_active"]))

def release(db,c,main,*,block):
    if not safe_edit(c,main):
        raise ValueError("已锁定、已打印或回执待核，保留原批记录")
    pid=main.page_id
    ids=[row[0] for row in c.execute("SELECT child FROM detail_link WHERE owner=?",(pid,))]
    if not ids or not set(main.detail.get("pages",[])).issubset(ids):
        raise ValueError("关联页有变化，请重新打开原件")
    old=main.detail.pop("before",{})
    main.detail.pop("pages",None)
    main.detail["blocked"]=block
    if main.product_source.startswith("同号详单") and not protected(main,db.get_page(pid)):
        main.items=[ProductItem.from_dict(it) for it in old.get("items",[])]
        for key in ("product_info","sku","product_source","product_issue"):
            setattr(main,key,old.get(key,""))
    main.selected=False
    persist(db,main)
    c.executemany("UPDATE pages SET is_active=1,selected=0 WHERE page_id=?",[(key,) for key in ids])
    c.execute("DELETE FROM detail_link WHERE owner=?",(pid,))
    db.add_operation_log("detail",status="separated",item_count=1,
        summary="已拆分详单，原页恢复待核，保护人工修订" if block else "新增同号记录，归属不唯一，详单恢复待核")
    return set(ids+[pid])

def separate(db,pid,pages):
    with db.batch_transaction() as c:
        row=db.get_page(pid)
        if not row or not row["is_active"]:
            raise ValueError("原单已移出队列")
        main=db._row_to_waybill_record(row)
        if main.detail.get("pages")!=pages:
            raise ValueError("详单有变化，请重新打开原件")
        return release(db,c,main,block=True)

def members(db,pid):
    with db.batch_transaction(read_only=True) as c:
        return [db._row_to_waybill_record(row) for row in c.execute("""
             SELECT p.* FROM pages p JOIN detail_link l ON p.page_id=l.child
             WHERE l.owner=? AND l.position>0 AND p.is_active=0 ORDER BY position""",(pid,))]

def bundle(db,pid,page_ids):
    from .xps_rewriter import PageSpec,build_reordered_xps_bytes
    from . import runtime
    refs=members(db,pid)
    if not refs or [r.page_id for r in refs]!=page_ids:
        raise ValueError("关联详单有变化，未打印")
    specs=[PageSpec(runtime.local(Path(r.source_path)),r.page_index,expected_sha=r.file_sha256) for r in refs]
    data=build_reordered_xps_bytes(specs,apply_geometry=False)
    if [r.page_id for r in members(db,pid)]!=page_ids:
        raise ValueError("预检后详单变化，未打印")
    return data

def scope_ok(group,c):
    shops=set()
    platforms=set()
    for r in group:
        if r.shop_name: shops.add(r.shop_name)
        if r.shop_platform: platforms.add(r.shop_platform)
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_setting'").fetchone():
        for r in group:
            row=c.execute("SELECT payload FROM dispatch_setting WHERE kind='label_source' AND name=?",(r.page_id,)).fetchone()
            if row:
                src=json.loads(row[0])
                if src.get("shop"): shops.add(src["shop"])
                if src.get("platform"): platforms.add(src["platform"])
        for raw, revised in c.execute("SELECT raw,revised FROM dispatch_input WHERE disabled=0"):
            src=json.loads(revised or raw)
            if str(src.get("tracking","")).strip().upper()==group[0].tracking_no.strip().upper():
                if src.get("shop"): shops.add(src["shop"])
                if src.get("platform"): platforms.add(src["platform"])
    return len(shops)<=1 and len(platforms)<=1 and all(
        len({getattr(r,key) for r in group if getattr(r,key) not in UNCONFIRMED_CARRIERS})<=1
        for key in ("carrier","parcel_ref","label_wave"))

def order_sheets(sheets):
    unique={}
    for r in sheets:
        if not r.items or r.goods_review or r.manual_verified or r.erp_product or r.product_source.startswith(("人工","AI ","订单表")):
            return []
        unique.setdefault(r.detail["fingerprint"],r)
    ordered=sorted(unique.values(),key=lambda r:r.detail["index"])
    if not all((r.detail["index"],r.detail["total"])==(i,len(ordered)) for i,r in enumerate(ordered,1)):
        return []
    return ordered

def reconcile(db,changed=None):
    """Caller owns a write transaction. Re-evaluate *all* same-number active candidates, never just neighbours."""
    from .history_db import compute_file_sha256
    affected=set()
    if changed is not None and not any(r.detail.get("role") or r.is_duplicate for r in changed):
        return affected
    with db.batch_transaction() as c:
        active=db.load_active_pages()
        groups=defaultdict(list)
        wanted=None if changed is None else {r.tracking_no.strip().upper() for r in changed}
        for r in active:
            number=r.tracking_no.strip().upper()
            if number and (wanted is None or number in wanted):
                groups[number].append(r)
        if not any(r.detail.get("role") for group in groups.values() for r in group):
            return affected
        hashes={}
        for number,group in groups.items():
            mains=[r for r in group if r.detail.get("role")=="main"]
            if not mains:
                continue
            prior=[r for r in mains if r.detail.get("pages")]
            if len(group)==1:
                continue
            for owner in prior:
                group.extend(members(db,owner.page_id))
            sheets=[r for r in group if r.detail.get("role")=="sheet"]
            if not sheets:
                continue
            eligible=(len(mains)==1 and len(sheets)+1==len(group) and
                all(r.detail.get("number")==number and r.detail.get("valid") and
                    not r.detail.get("blocked") and safe_edit(c,r) for r in group)
                and scope_ok(group,c) and not c.execute(
                    "SELECT 1 FROM waybill_history WHERE tracking_no=? AND print_count>0 LIMIT 1",(number,)).fetchone())
            ordered=order_sheets(sheets) if eligible else []
            if not ordered:
                for owner in prior:
                    if safe_edit(c,owner):
                        affected.update(release(db,c,owner,block=False))
                continue
            main=mains[0]
            # A retransmission with different package metadata is an alias only when the entire
            # fixed page and its images are identical. Two different unnumbered lists stay separate.
            if prior:
                ordered=members(db,main.page_id)
            if not ordered:
                continue
            try:
                for r in group:
                    if r.source_path not in hashes:
                        hashes[r.source_path]=compute_file_sha256(r.source_path)
                    if hashes[r.source_path]!=r.file_sha256:
                        raise ValueError
            except (ValueError,OSError):
                continue
            if not prior:
                combined=[deepcopy(it) for page in ordered for it in page.items]
                main.detail["before"]={key:getattr(main,key) for key in ("product_info","sku","product_source","product_issue")}
                main.detail["before"]["items"]=[i.to_dict() for i in main.items]
                if not protected(main,db.get_page(main.page_id)):
                    if main.items and not all(any(x.name==it.name and x.quantity==it.quantity and
                             (not it.sku or it.sku==x.sku) and (not it.specification or it.specification==x.specification)
                             for x in combined) for it in main.items):
                        continue
                    main.items=combined
                    main.product_info="；".join(x.text or x.name for x in combined)
                    main.sku="、".join(dict.fromkeys(x.sku for x in combined if x.sku))
                    main.product_issue=""
                    main.product_source=f"同号详单 · {len(ordered)} 页"
                main.detail["pages"]=[r.page_id for r in ordered]
                clean_duplicate(main)
                persist(db,main)
            for page in sheets:
                pos=main.detail["pages"].index(page.page_id)+1 if page.page_id in main.detail["pages"] else 0
                c.execute("INSERT OR IGNORE INTO detail_link VALUES(?,?,?)",(page.page_id,main.page_id,pos))
                c.execute("UPDATE pages SET is_active=0,selected=0 WHERE page_id=? AND is_active=1",(page.page_id,))
                affected.add(page.page_id)
            affected.add(main.page_id)
            db.add_operation_log("detail",item_count=0 if prior else 1,status="linked",
                summary=f"同号详单 {len(ordered)} 页，关联原件已保留，正常打印仅主面单")
    return affected

def upgrade(db,enable_ocr):
    """Read v0.3.2 originals outside the write lock. Commit only if the exact page version is still pending."""
    from .mdparse import parse_file
    with db.batch_transaction(read_only=True) as c:
        scanned=dict(c.execute("SELECT pid,digest FROM detail_scan"))
        candidates=defaultdict(dict)
        for r in db.load_active_pages():
            if (r.detail or r.batch_state!="pending" or r.source_format!="XPS" or r.product_issue=="待补识别"
                    or scanned.get(r.page_id)==r.file_sha256):
                continue
            candidates[r.source_path][r.page_id]=db.get_page(r.page_id)["field_version"]
    affected=set()
    for path,versions in candidates.items():
        try:
            rows=parse_file(path,enable_ocr=enable_ocr)
        except Exception:
            continue
        with db.batch_transaction() as c:
            for fresh in rows:
                pid=fresh.page_id
                if pid not in versions:
                    continue
                row=db.get_page(pid)
                if not row or not row["is_active"] or row["field_version"]!=versions[pid] or row["file_hash"]!=fresh.file_sha256:
                    continue
                r=db._row_to_waybill_record(row)
                if not safe_edit(c,r):
                    continue
                if fresh.detail.get("role"):
                    if r.tracking_no and r.tracking_no.upper()!=fresh.tracking_no.upper():
                        continue
                    if not r.tracking_no:
                        r.tracking_no=fresh.tracking_no
                        r.carrier=fresh.carrier
                    r.detail=fresh.detail
                    for key in ("shop_name","shop_platform","parcel_ref","label_wave"):
                        value=getattr(fresh,key)
                        if value and getattr(r,key) and getattr(r,key)!=value:
                            r.detail["valid"]=False
                        if value and not getattr(r,key):
                            setattr(r,key,value)
                    if not protected(r,row):
                        if r.detail["role"]=="sheet" or not r.items or all(x.quantity is None for x in r.items):
                            for key in ("items","sku","product_info","product_issue","product_source"):
                                setattr(r,key,getattr(fresh,key))
                    if r.detail["role"]=="sheet":
                        r.add_review_reason(PENDING)
                        r.selected=False
                    persist(db,r)
                    affected.add(pid)
                if enable_ocr or fresh.detail.get("role"):
                    c.execute("INSERT OR REPLACE INTO detail_scan VALUES(?,?)",(pid,r.file_sha256))
    affected.update(reconcile(db))
    return affected
