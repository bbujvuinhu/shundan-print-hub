"""首页是 pages 和发货台的只读投影。队列顺序仍由 pages.sort_order 持有。"""
from collections import Counter, defaultdict
from pathlib import Path
from dataclasses import dataclass

from .dispatch import alias_key, positive
from .goods_memory import Lookup, layout_key
from .history_db import compute_file_sha256
from .models import ownership_issue
from .label_rows import checked_total


@dataclass(frozen=True)
class Line:
    pid: str
    tracking: str
    group: str
    batch: str
    title: str
    location: str
    quantity: int | None
    issue: str
    source: str
    locked: bool
    alone: bool
    version: tuple
    # Canonical evidence shared with the local workflow engine. No recipient fields.
    items: tuple = ()
    layout: str = ''
    received: str = ''
    # Linked order evidence is internal only. No raw identifiers are exposed to reports.
    orders: tuple = ()
    split: bool = False
    line_ids: tuple = ()
    merchant: str = ""
    item_units: tuple = ()
    retry_issue: str = ""
    ownership_conflict: bool = False
    checked_total: int | None = None

    @property
    def tail(self):
        return self.tracking[-4:] or "缺单号"


def versions(con):
    # 打印授权只锁所选页的证据。别的订单入列不会使预览失效。
    return {r[0]: tuple(r[1:]) for r in con.execute("""
        SELECT p.page_id,p.field_version,p.batch_state,p.last_attempt_id,p.file_hash,p.page_index,
        p.source_path,l.batch,l.seq,b.status,a.payload,t.status,bp.verify_status
        FROM pages p LEFT JOIN dispatch_lock l ON p.page_id=l.page_id
        LEFT JOIN dispatch_batch b ON b.id=l.batch
        LEFT JOIN dispatch_setting a ON a.kind='ad_page' AND p.page_id=a.name
        LEFT JOIN print_attempts t ON p.last_attempt_id=t.attempt_id
        LEFT JOIN print_batches bp ON p.last_batch_id=bp.batch_id
        WHERE p.is_active=1""")}


def project(desk, records):
    with desk.db.batch_transaction() as con:
        state = versions(con)
        parcels = desk.pending(records)
        by_id = {p["page_id"]:p for p in parcels if p["page_id"]}
        ambiguous = {row["tracking"] for p in parcels if not p["page_id"] for row in p["items"]}
        fixed = {p["page_id"]:(b["name"],p) for b in desk.batches() if b["status"]=="待发"
                 for p in b["parcels"] if p["page_id"]}
        printed = {r[0] for r in con.execute("""SELECT page_id FROM completed_tasks
              UNION SELECT l.page_id FROM dispatch_lock l JOIN dispatch_event e
              ON l.batch=e.batch AND l.parcel=e.parcel WHERE e.kind IN ('核验打印','补打')""")}
        sources = desk.settings("label_source")
        aliases, memories = desk.settings("alias"), desk.settings("memory")
        lookup = Lookup(aliases, memories, con.execute("SELECT id,raw,revised FROM dispatch_input WHERE disabled=0"))
        protected = {p[0] for p in con.execute("SELECT page_id FROM pages WHERE manual_overrides_json NOT IN ('{}','','null')")}
    numbers = defaultdict(list)
    for r in records:
        numbers[r.tracking_no.strip().upper()].append(r)
    files = {}
    for r in records:
        if r.source_path not in files:
            files[r.source_path] = bool(r.source_path and Path(r.source_path).is_file())
    result = []
    for r in records:
        pid = r.page_id
        if pid not in state:
            continue
        ver = state[pid]
        _, status, _, _, _, _, lock, seq, _, _, attempt, verified = ver
        if pid in printed or status == "confirmed" or (lock and pid not in fixed):
            continue
        if status == "submitted" and verified in ("verified","verified_by_submit"):
            continue
        fixed_name, p = fixed.get(pid, ("", by_id.get(pid)))
        problem = ""
        ownership = bool(ownership_issue(r.goods_review) or (p and ownership_issue(p["issue"])) or
                         (not lock and r.tracking_no.strip().upper() in ambiguous))
        failed = status == "failed"
        if not failed and (status != "pending" or attempt in ("submitting","submitted","unknown") or r.batch_state != "pending"):
            problem = "提交中或结果未明，请核对打印批次"
        elif not files[r.source_path]:
            problem = "原件缺失，请恢复原文件后再预览"
        elif r.is_duplicate or r.is_archived_reloaded or r.duplicate_kind != "none":
            problem = "重复或已打印，请核对补打记录"
        elif r.needs_review or not r.tracking_no or not r.is_printable or (not failed and r.print_status!="待打印"):
            problem = "、".join(r.review_reasons) or "单号或原件待核"
        elif not lock:
            peers = numbers[r.tracking_no.strip().upper()]
            refs = [x.parcel_ref or (str(x.piece_index) if x.is_multi_piece and x.piece_index else "") for x in peers]
            shops = {(x.shop_platform,x.shop_name) for x in peers}
            complete = (all(x.is_multi_piece and x.piece_total==len(peers) for x in peers)
                        and {x.piece_index for x in peers}==set(range(1,len(peers)+1)))
            if r.tracking_no.upper() in ambiguous or (len(peers)>1 and
                    (not all(refs) or len(set(refs))!=len(peers) or len(shops)!=1 or not (p or complete))):
                ownership = True
                problem = "同号包裹或归属冲突，需核对"
            elif r.is_multi_piece and not p and not complete:
                problem = "多页包裹缺少装箱分摊依据"
        source = r.goods_origin
        batch = fixed_name or r.label_wave
        if p:
            rows = p["items"]
            source = rows[0]["source"] or "订单表"
            wave = rows[0]["wave"]
            if not lock and wave and r.label_wave and wave != r.label_wave:
                problem = problem or "面单批次与订单不一致"
            batch = fixed_name or wave or batch
            problem = problem or p["issue"]
            if any(row.get("_state") not in (None,"待打印","待拣","未打印","pending") for row in rows):
                problem = "表格保护 · "+next(row["_state"] for row in rows if row.get("_state") not in (None,"待打印","待拣","未打印","pending"))
        else:
            scope = sources.get(pid,{})
            rows = []
            for item in (() if r.quantity_issue else r.items):
                row = dict(platform=r.shop_platform or scope.get("platform",""),shop=r.shop_name or scope.get("shop",""),
                           product=item.name,spec=item.specification,sku=item.sku,qty=item.quantity,
                           location="",source=source)
                if (row["platform"] and row["shop"] and row["spec"] and len(r.items)==1 and not problem and not failed
                        and not r.manual_verified and not r.is_multi_piece and pid not in protected):
                    row["_alias"]=alias_key(row)
                    # 面单没有订单行 id，仅对授权之后到达、满足严格范围的页查询记忆。
                    lookup.apply(row,arrived_at=r.received_at,layout=layout_key(r))
                    problem = row.get("_blocked","")
                    source = row["source"]
                rows.append(row)
        title = "、".join(" ".join(filter(None,(x["product"],x["spec"]))) for x in rows if x["product"])
        qty = sum(int(x["qty"]) for x in rows) if rows and all(positive(x["qty"]) for x in rows) else None
        alone = not (problem or failed or lock or p or r.is_multi_piece or r.goods_reason=="关联冲突")
        issue = problem or r.goods_review or ("商品待核" if not title else "件数待核" if qty is None else "")
        retry_issue = issue if failed else ""
        if failed:
            issue = "打印失败，请核对出纸再处理"
        result.append(Line(
            pid=pid, tracking=r.tracking_no, group="lock:"+lock if lock else "wave:"+batch,
            batch=batch or "未分批", title=title, location="", quantity=qty, issue=issue,
            source=source, locked=bool(lock), alone=alone, version=ver,
            items=tuple(tuple(row.get(k) or "" for k in
                              ("platform","shop","product","sku","spec","_unused","qty")) for row in rows),
            layout=layout_key(r), received=r.received_at,
            orders=tuple((x.get("platform",""), x.get("shop",""), x.get("order",""),
                          x.get("_received",""), x.get("packing")=="1") for x in rows if p),
            split=r.is_multi_piece, line_ids=tuple(x.get("line","") for x in rows if p),
            merchant=r.shop_name or sources.get(pid,{}).get("shop",""),
            item_units=() if p or r.quantity_issue else tuple(item.unit for item in r.items),
            retry_issue=retry_issue, ownership_conflict=ownership,
            checked_total=None if p else checked_total(r)))
    return result


def validate_output(db, records):
    """在打印线程建批前重查原件，避免预览后被替换。"""
    hashes = {}
    for r in records:
        if r.source_path not in hashes:
            hashes[r.source_path] = compute_file_sha256(r.source_path)
        if hashes[r.source_path] != r.file_sha256:
            raise ValueError("预览后原件变化，已取消提交，请核对")


def check_snapshot(con, records, db):
    from .dispatch import ShippingDesk
    active = db.load_active_pages()
    for r in active:
        if r.source_format=="RAW":
            old=next((x for x in records if x.page_id==r.page_id),None)
            if old:
                r.raw_payload=old.raw_payload
    latest={x.pid:x for x in project(ShippingDesk(db),active)}
    state=versions(con)
    ids=[r.page_id for r in records]
    set_ids=set(ids)
    current=[row for row in latest.values() if row.pid in set_ids]
    if current and current[0].locked:
        current.sort(key=lambda row:row.version[7])
    if [row.pid for row in current]!=ids:
        raise ValueError("预览后页序变化，未提交，请重新预览")
    for r in records:
        version = state.get(r.page_id)
        if (not version or latest.get(r.page_id)!=r._preview_line or version != r._preview_version or version[1] != "pending" or
                version[3:6] != (r.file_sha256, r.page_index, r.source_path) or version[10] == "submitting"):
            raise ValueError("预览后面单、输出或批次已变化，未提交，请重新核对")
