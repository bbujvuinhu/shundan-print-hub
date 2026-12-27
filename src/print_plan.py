"""面单打印的核准边界。只读复核与短写占用分开，设备不在事务内。"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from . import live_queue, manifest, runtime
from .dispatch import ShippingDesk, digest, dump
from .models import make_page_id
from .raw_parser import parse_raw_bytes

CHANGED = "面单、选择、批次或打印设置已变，请重新预览"


@dataclass(frozen=True)
class Page:
    pid: str
    identity: tuple
    version: tuple
    line: live_queue.Line | None
    lock: tuple
    risk: tuple
    prior: tuple
    parent: tuple
    layout: str
    conflict: bool
    task: int
    related: tuple
    check_number: bool = False
    quantity_issue: str = ""


@dataclass(frozen=True)
class Approval:
    request: str
    route: str
    pages: tuple[Page, ...]
    device: str
    settings: str
    excluded: str
    hidden: int
    risk_authorized: bool
    checked_numbers: tuple = ()


def identity(r):
    return (r.file_sha256, r.page_index, r.source_path, r.source_format.upper(),
            r.tracking_no, r.carrier, r.shop_platform, r.shop_name, r.label_wave,
            r.parcel_ref, r.piece_index, r.piece_total, digest([i.to_dict() for i in r.items]),
            r.raw_lang, hashlib.sha256(r.raw_payload or b"").hexdigest(),
            hashlib.sha256(r.raw_init_header or b"").hexdigest())


def unresolved_page(con, pid):
    # Reject any unresolved attempt in the same chain, including older reprints.
    return con.execute("""WITH RECURSIVE chain(aid) AS (
            SELECT attempt_id FROM print_attempts WHERE page_id=?
            UNION SELECT e.parent FROM print_evidence e JOIN chain c ON e.attempt=c.aid WHERE e.parent<>''
            UNION SELECT e.attempt FROM print_evidence e JOIN chain c ON e.parent=c.aid
        ) SELECT 1 FROM chain JOIN print_attempts a ON a.attempt_id=chain.aid
            JOIN print_batches b ON a.batch_id=b.batch_id WHERE (a.status IN ('unknown','submitting') OR
                (a.status='submitted' AND coalesce(b.verify_status,'') NOT IN
                    ('verified','verified_by_submit','archived') AND NOT
                    (b.verify_status='render_failed' AND coalesce(a.spool_job_id,'')<>''
                     AND b.status IN ('partial_failed','unknown')))) LIMIT 1""",(pid,)).fetchone() is not None


def _parent(con, pid, run, r):
    row = con.execute("""SELECT a.attempt_id,a.status,a.seq_in_batch,b.locked_page_ids_json,
        b.pre_print_snapshot_json,b.status,e.facts,e.checksum FROM print_attempts a
        JOIN print_batches b ON a.batch_id=b.batch_id
        LEFT JOIN print_evidence e ON e.attempt=a.attempt_id
        WHERE a.page_id=? AND a.batch_id=?""", (pid, run)).fetchall()
    if len(row) != 1:
        raise ValueError("未找到唯一原批和原页记录，不能补打")
    aid, status, seq, ids, snapshot, state, facts, check = row[0]
    if (status not in ("confirmed", "submitted") or state in ("submitting", "reverted")
            or json.loads(ids)[seq-1] != pid):
        raise ValueError("原批有未送出或已撤回的页，请逐页核对，不能整批重打")
    if facts:
        data = json.loads(facts)
        if (check != digest([aid, data]) or data["file"] != r.file_sha256
                or data["page"] != r.page_index or data["pid"] != pid or data["format"] != r.source_format.upper()
                or data["tracking"] != r.tracking_no):
            raise ValueError("原批证据不一致，禁止补打")
        layout = data["layout"]
    else:
        # 旧批只支持按原件重打，不借用今天的广告覆盖和商品明细。
        old = json.loads(snapshot or "{}").get(pid, {})
        if (not old.get("file_hash") or old["file_hash"] != r.file_sha256
                or (old.get("tracking_no") and old["tracking_no"] != r.tracking_no)):
            raise ValueError("旧批缺少一致的原件摘要，禁止猜测补打")
        layout = ""
    return (run, aid, status, seq, layout)


def _related(con, rec, line):
    """只认完整单号。跨文件关联须有同平台、店铺、承运商与包裹证据。"""
    tn = rec.tracking_no.strip().upper()
    if not tn:
        return ()
    for row in con.execute("""SELECT a.batch_id,a.attempt_id,a.status,e.facts,e.checksum,b.verify_status
            FROM print_evidence e JOIN print_attempts a ON e.attempt=a.attempt_id
            JOIN print_batches b ON b.batch_id=a.batch_id
            WHERE e.code=? AND a.page_id<>? AND e.kind='first'
            AND a.status IN ('confirmed','submitted','unknown','submitting') ORDER BY a.rowid DESC""",
            (tn,rec.page_id)):
        facts=json.loads(row[3])
        if digest([row[1],facts]) != row[4]:
            return ("uncertain",row[0],row[1])
        scope=(rec.shop_platform,rec.shop_name,rec.carrier)
        old=(facts["platform"],facts["shop"],facts["carrier"])
        if any(x and y and x!=y for x,y in zip(scope,old)):
            return ("conflict",row[0],row[1])
        if (rec.is_multi_piece and facts["total"]==rec.piece_total and rec.piece_total>1
                and 0<rec.piece_index<=rec.piece_total and 0<facts["piece"]<=rec.piece_total
                and rec.piece_index!=facts["piece"]):
            continue
        if rec.parcel_ref and facts["parcel"] and rec.parcel_ref!=facts["parcel"] and line and line.orders:
            continue
        exact=(all(scope) and scope==old and (rec.parcel_ref,rec.piece_index,rec.piece_total)==
               (facts["parcel"],facts["piece"],facts["total"]))
        verified = (row[2] == "confirmed" or (row[2] == "submitted" and row[5] == "verified"))
        if unresolved_page(con,facts["pid"]):verified=False
        return ("duplicate" if exact and verified else "uncertain", row[0], row[1])
    return ()


def capture(db, records, route, *, parents=None, tasks=None):
    """在弹窗前和设备占用前各读取一次。同号按完整运单和归属核实。"""
    from .waybill_numbers import check_originals
    check_originals(records)
    parents, tasks = parents or {}, tasks or {}
    desk = ShippingDesk(db, initialize=False)
    with db.batch_transaction(read_only=True) as con:
        stamp = (con.total_changes, con.execute("PRAGMA data_version").fetchone()[0])
        active = db.load_active_pages()
        selected = {r.page_id:r for r in records}
        holds = {r.page_id:r.quantity_issue for r in active if r.quantity_issue}
        if len(selected) != len(records) or not selected:
            raise ValueError("面单为空或同页重复")
        shops = defaultdict(set)
        platforms = defaultdict(set)
        for a in active:
            if a.shop_platform:
                platforms[a.tracking_no.strip().upper()].add(a.shop_platform)
            if a.shop_name:
                shops[a.tracking_no.strip().upper()].add(a.shop_name)
            if a.source_format == "RAW" and a.page_id in selected:
                a.raw_payload = selected[a.page_id].raw_payload
        for raw, revised in con.execute("SELECT raw,revised FROM dispatch_input WHERE disabled=0"):
            item = json.loads(revised or raw)
            if item.get("platform"):
                platforms[item["tracking"].strip().upper()].add(item["platform"])
            if item.get("shop"):
                shops[item["tracking"].strip().upper()].add(item["shop"])
        lines = {line.pid:line for line in live_queue.project(desk, active)}
        shipping = desk.print_review(records)
        result = []
        for pid, r in selected.items():
            row = con.execute("SELECT * FROM pages WHERE page_id=?", (pid,)).fetchone()
            ct = con.execute("SELECT * FROM completed_tasks WHERE page_id=?", (pid,)).fetchone()
            if (not row and not ct) or (pid in tasks and (not ct or tasks[pid] != ct["id"]
                    or parents.get(pid) != ct["batch_id"])):
                raise ValueError("原页或台账归属发生变化")
            src = row or ct
            if (not r.file_sha256 or len(r.file_sha256) != 64 or r.page_index < 1
                    or pid != make_page_id(r.file_sha256, r.page_index-1)
                    or (src["file_hash"],src["page_index"],src["source_format"].upper()) !=
                       (r.file_sha256,r.page_index,r.source_format.upper())
                    or (row and row["source_path"] != r.source_path)
                    or (ct and (ct["file_hash"],ct["page_index"]) != (r.file_sha256,r.page_index))):
                raise ValueError("原件摘要、格式或页码不符，请核对")
            if row:
                saved = db._row_to_waybill_record(row)
                if route in ("home","queue","sync") and (saved.detail.get("role")=="sheet" or
                        con.execute("SELECT 1 FROM detail_link WHERE child=?",(pid,)).fetchone()):
                    raise ValueError("商品详单请从主面单的原件核验栏单独打印")
                if route in ("home","queue","sync") and identity(saved)[4:13]!=identity(r)[4:13]:
                    raise ValueError("当前商品、店铺或原批与已保存版本不同，请重新预览")
                if saved.tracking_no != r.tracking_no:
                    raise ValueError("原页单号变化，请核对")
            lock = tuple(con.execute("""SELECT l.batch,l.parcel,l.seq,b.status FROM dispatch_lock l
                    JOIN dispatch_batch b ON b.id=l.batch WHERE l.page_id=?""", (pid,)).fetchone() or ())
            prior = tuple(con.execute("""SELECT a.batch_id,a.attempt_id,a.status,b.verify_status FROM print_attempts a
                    JOIN print_batches b ON b.batch_id=a.batch_id WHERE a.page_id=?
                    AND a.status NOT IN ('failed','reverted') ORDER BY a.rowid DESC LIMIT 1""",(pid,)).fetchone() or ())
            if unresolved_page(con,pid):
                raise ValueError("原页还有未明回执，请先核实是否出纸，不能重复提交")
            duplicate = r.is_duplicate or r.duplicate_kind != "none" or r.is_archived_reloaded
            parent_id = parents.get(pid) or (prior[0] if prior and duplicate else "")
            parent = _parent(con, pid, parent_id, r) if parent_id else ()
            output = con.execute("SELECT payload FROM dispatch_setting WHERE kind='ad_page' AND name=?",(pid,)).fetchone()
            layout = parent[4] if parent else (output[0] if output else "")
            line = lines.get(pid)
            if route == "home" and (not line or line != r._preview_line or line.version != r._preview_version):
                raise ValueError(CHANGED)
            scopes = shops[r.tracking_no.strip().upper()] | ({r.shop_name} if r.shop_name else set())
            # Only an ownership check can block the original for this reason.
            # Product-review notes are still visible and do not approve dispatch.
            channels = platforms[r.tracking_no.strip().upper()] | ({r.shop_platform} if r.shop_platform else set())
            conflict = bool((r.tracking_no and (len(scopes)>1 or len(channels)>1))
                            or (line and line.ownership_conflict) or r.goods_reason=="关联冲突")
            related = () if parent else _related(con,r,line)
            if related and (related[0]!="duplicate" or not duplicate):
                conflict=True
            version = ((row["field_version"],row["batch_state"],row["last_attempt_id"],row["sort_order"],
                        row["is_active"],row["selected"],digest([row["manual_overrides_json"],row["items_json"],
                        row["parsed_snapshot_json"]])) if row else ("","confirmed","",0,0,0,""))
            risk = (pid in shipping, bool(duplicate), bool(r.needs_review or not r.tracking_no))
            result.append(Page(pid, identity(r), version, line, lock, risk, prior, parent, layout, conflict,
                               tasks.get(pid, 0), related, bool(r.detail_warning), holds.get(pid, "")))
        return tuple(result), stamp


def _validate(route, reviewed, records, printer, cfg, *, authorized):
    runtime.require_formal()
    ids = [r.page_id for r in records]
    wanted=set(ids)
    pages = tuple(p for p in reviewed if p.pid in wanted)
    if not printer or not pages or [p.pid for p in pages] != ids or cfg.copies < 1:
        raise ValueError(CHANGED)
    if route not in ("home", "queue", "sync", "batch", "ledger"):
        raise ValueError("缺少打印入口")
    for p,r in zip(pages, records):
        if p.quantity_issue and not p.parent:
            raise ValueError("旧单数量待核，请先右键人工核正商品，或核对后留空")
        if p.risk[1] and not p.parent and not p.related:
            raise ValueError("复收页不可直接出单。请核对是否已有首打，从原批申请补打。")
        if p.related and p.conflict:
            raise ValueError(f"完整单号已有记录，请核对店铺与包裹，查原批 {p.related[1]} 后从原件补打")
        if identity(r) != p.identity or p.conflict:
            raise ValueError("原件或包裹归属冲突，请先核对完整单号、店铺和批次")
        if route in ("batch", "ledger"):
            if not authorized or not p.parent:
                raise ValueError("缺少原批依据或补打确认")
        else:
            if any(p.risk) and not authorized:
                raise ValueError("未授权打印待核或重复面单")
            retry = p.version[1] == "failed" and not p.prior
            if not p.version[4] or (not p.parent and (p.prior or (p.version[1] != "pending" and not retry))):
                raise ValueError("本页已有任务，请核实出纸或从原批明确补打")
            if not p.parent and not p.line:
                raise ValueError("面单已归档或不在可打印范围")
        if p.parent and p.parent[2] not in ("submitted","confirmed"):
            raise ValueError("原批回执待核，禁止重送")
        if p.prior and (p.prior[2] in ("unknown","submitting") or (p.prior[2]=="submitted" and not p.prior[3])):
            raise ValueError("正在提交，请等待回执")
    return pages


def check_queue_page(page, record, printer, cfg):
    """Check eligibility for the confirmation panel without granting approval."""
    _validate("queue", (page,), [record], printer, cfg, authorized=True)


def approve(route, reviewed, records, printer, cfg, *, authorized=False, excluded=(), hidden=0, checked_numbers=()):
    pages = _validate(route, reviewed, records, printer, cfg, authorized=authorized)
    for p in pages:
        if p.check_number and (route == "sync" or not authorized or p.pid not in checked_numbers):
            raise ValueError("请在排单预检中对照原件核对主单号，再明确放行")
    return Approval(uuid.uuid4().hex, route, pages, printer, dump(asdict(cfg)), dump(list(excluded)),
                    int(hidden), bool(authorized), tuple(p.pid for p in pages if p.check_number))


def raw_pages(records):
    cache = {}
    for rec in records:
        path = rec.source_path
        if path not in cache:
            from .vault import read
            data = read(path)
            sha = hashlib.sha256(data).hexdigest()
            cache[path] = sha, parse_raw_bytes(data, source_file=rec.source_file, source_path=path)
        sha, labels = cache[path]
        if sha != rec.file_sha256 or not 1 <= rec.page_index <= len(labels):
            raise ValueError("RAW 原件或页码变化")
        source = labels[rec.page_index-1]
        if rec.raw_payload and (rec.raw_payload, rec.raw_init_header) != (source.raw_payload, source.raw_init_header):
            raise ValueError("RAW 页载荷与原件不一致")
        yield source


def reserve(db, records, printer, cfg, plan, channel, key):
    runtime.require_formal()
    if not db or not isinstance(plan, Approval) or printer != plan.device or dump(asdict(cfg)) != plan.settings:
        raise ValueError("缺少有效的打印核准或设备参数已变，请重新预览")
    live_queue.validate_output(db, records)
    list(raw_pages([r for r in records if r.source_format.upper()=="RAW"]))
    latest, stamp = capture(db, records, plan.route,
        parents={p.pid:p.parent[0] for p in plan.pages if p.parent},
        tasks={p.pid:p.task for p in plan.pages if p.task})
    if latest != plan.pages:
        raise ValueError(CHANGED)
    approve(plan.route,latest,records,printer,cfg,authorized=plan.risk_authorized,
            checked_numbers=plan.checked_numbers)
    ids = [p.pid for p in latest]
    kinds = ["reprint" if p.parent else "duplicate" if p.risk[1] else "first" for p in latest]
    parents = {p.parent[0] if p.parent else "" for p in latest}
    with db.batch_transaction() as con:
        if db._tx_depth != 1 or stamp != (con.total_changes,con.execute("PRAGMA data_version").fetchone()[0]):
            raise ValueError(CHANGED)
        if con.execute("SELECT 1 FROM print_evidence WHERE request=?", (plan.request,)).fetchone():
            raise ValueError("该次核准已经使用")
        for p, kind in zip(latest, kinds):
            row = con.execute("""SELECT field_version,batch_state,last_attempt_id,sort_order,is_active,selected
                FROM pages WHERE page_id=?""", (p.pid,)).fetchone()
            if (row and tuple(row) != p.version[:6]) or (not row and not p.parent):
                raise ValueError(CHANGED)
            if unresolved_page(con,p.pid):
                raise ValueError("原页或关联补打回执待核")
            if kind=="first" and con.execute("""SELECT 1 FROM waybill_history WHERE page_id=?
                    AND print_count>0""",(p.pid,)).fetchone():
                raise ValueError("已有打印历史，请核实原批")
        batch = db.begin_print_batch(key or plan.request, ids, printer, channel=channel,
            is_reprint="first" not in kinds, reprint_of_batch_id=next(iter(parents)) if len(parents)==1 else "")
        bid = batch["batch_id"]
        for seq, (p,r,kind,a) in enumerate(zip(latest,records,kinds,batch["attempts"]),1):
            aid = a["attempt_id"]
            facts = dict(pid=p.pid, file=r.file_sha256, page=r.page_index, format=r.source_format.upper(),
                tracking=r.tracking_no, seq=seq, version=p.version[0], shop=r.shop_name, wave=r.label_wave,
                platform=r.shop_platform, parcel=r.parcel_ref, piece=r.piece_index, total=r.piece_total,
                carrier=r.carrier,related=p.related,
                layout=p.layout, lock=p.lock, risk=p.risk, authorized=plan.risk_authorized,
                route=plan.route, printer=printer, settings=json.loads(plan.settings), task=p.task,
                goods=manifest.approved_page(p,seq) if p.line else None,
                hidden=plan.hidden, excluded=json.loads(plan.excluded) if seq==1 else [])
            con.execute("""INSERT INTO print_evidence(attempt,request,kind,parent,previous,facts,checksum,code)
                           VALUES(?,?,?,?,?,?,?,?)""",(aid,plan.request,kind,p.parent[1] if p.parent else (p.related[2] if p.related else ""),
                           p.prior[1] if p.prior else "",dump(facts),digest([aid,facts]),r.tracking_no.strip().upper()))
            con.execute("UPDATE print_attempts SET reprint_flag=? WHERE attempt_id=?",(int(kind!="first"),aid))
            con.execute("""UPDATE pages SET batch_state='submitting',selected=0 WHERE page_id=?
                        AND last_attempt_id=?""",(p.pid,aid))
            con.execute("INSERT INTO run_source(run,seq,pid,wave,origin,channel) VALUES(?,?,?,?,?,?)",
                        (bid,seq,p.pid,p.line.batch if p.line else r.label_wave,plan.route,r.source_format))
            r._output_layout = p.layout
            r._action = kind
            r._preview_line = p.line
        if "first" in kinds:
            manifest.freeze(con,bid,records,cfg,approval=plan)
        return batch
