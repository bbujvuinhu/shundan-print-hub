"""Queue-only operations. No file deletion, no synthetic delivery events."""
from collections import Counter
from datetime import datetime
from uuid import uuid4
from . import live_queue, manifest, print_plan, runtime


def install(db):
    with db.batch_transaction() as c:
        from .book_scan import install as install_scan
        install_scan(c)
        c.execute("""CREATE TABLE IF NOT EXISTS book_event(
            id INTEGER PRIMARY KEY, trial INTEGER NOT NULL, parcel TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS book_ix ON book_event(trial,parcel,id)")
        c.execute("""CREATE TABLE IF NOT EXISTS goods_note(id INTEGER PRIMARY KEY,
            run TEXT NOT NULL, pid TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL,
            spec TEXT NOT NULL, qty INTEGER NOT NULL, stamp TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS queue_removed(
            pid TEXT PRIMARY KEY, op TEXT NOT NULL, version TEXT NOT NULL, pos INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS desk_trial(
            pid TEXT PRIMARY KEY, run TEXT NOT NULL, first_run TEXT NOT NULL)""")


def removed(db):
    with db.batch_transaction(read_only=True) as c:
        return c.execute("""SELECT op,count(*) FROM queue_removed q JOIN pages p ON p.page_id=q.pid
            WHERE is_active=0 AND field_version=q.version GROUP BY op ORDER BY max(q.rowid) DESC LIMIT 1""").fetchone()


def group(r):
    return (r.tracking_no.strip().upper(), r.shop_platform,r.shop_name,r.carrier,r.label_wave,
            r.parcel_ref,r.piece_index,r.piece_total)


def discard(db, records, selected, keep=False):
    op=uuid4().hex
    positions={r.page_id:i for i,r in enumerate(records)}
    # Require an unselected primary of the same scope or retain the primary in this selection.
    primary=Counter()
    if keep:
        from .history_db import compute_file_sha256
        target={group(r) for r in selected if r.is_duplicate}
        hashes={}
        for r in records:
            if (group(r) not in target or r.is_duplicate or r.duplicate_kind!="none" or not r.tracking_no
                    or not r.is_printable or r.needs_review or r.batch_state in ("submitting","unknown")):
                continue
            try:
                if r.source_path not in hashes:
                    hashes[r.source_path]=compute_file_sha256(runtime.local(r.source_path))
                if hashes[r.source_path]==r.file_sha256:
                    primary[group(r)]+=1
            except (OSError,ValueError):
                continue
    gone=set()
    with db.batch_transaction() as c:
        for r in selected:
            if keep and (not r.is_duplicate or primary[group(r)]!=1 or not r.tracking_no
                         or not r.shop_name or not r.carrier or not r.shop_platform):
                continue
            pid=r.page_id
            row=c.execute("""SELECT * FROM pages p WHERE page_id=? AND is_active=1
                AND batch_state IN ('pending','failed','submitted','confirmed')
                AND NOT EXISTS(SELECT 1 FROM dispatch_lock WHERE page_id=p.page_id)
                """,(pid,)).fetchone()
            if (not row or print_plan.unresolved_page(c,pid)
                    or (not r.tracking_no and r.batch_state in ("submitted","confirmed"))
                    or row["batch_state"]!=r.batch_state
                    or row["last_attempt_id"]!=r.last_attempt_id
                    or print_plan.identity(db._row_to_waybill_record(row))[:13]!=print_plan.identity(r)[:13]):
                continue
            c.execute("UPDATE pages SET is_active=0,selected=0 WHERE page_id=?",(pid,))
            c.execute("""INSERT OR REPLACE INTO queue_removed SELECT page_id,?,field_version,?
                         FROM pages WHERE page_id=?""",(op,positions[pid],pid))
            gone.add(pid)
        if gone:
            remaining={x[0] for x in c.execute("SELECT file_hash FROM pages WHERE is_active=1")}
            hashes={r.file_sha256 for r in selected if r.page_id in gone}
            db.mark_unprinted_source_files_cleared(list(hashes-remaining))
    return gone


def undo(db,records):
    order=[r.page_id for r in records]
    restored=set()
    with db.batch_transaction() as c:
        last=removed(db)
        if not last:
            return []
        rows=c.execute("SELECT * FROM queue_removed WHERE op=? ORDER BY pos",(last[0],)).fetchall()
        for pid,_,version,pos in rows:
            if pid in order:
                continue
            if c.execute("""UPDATE pages SET is_active=1,selected=0 WHERE page_id=? AND is_active=0
                    AND field_version=? AND NOT EXISTS(SELECT 1 FROM dispatch_lock WHERE page_id=?)""",
                    (pid,version,pid)).rowcount:
                order.insert(pos,pid)
                restored.add(pid)
        c.execute("DELETE FROM queue_removed WHERE op=?",(last[0],))
        db.update_page_sort_orders(order)
        current={r.page_id:r for r in db.load_active_pages() if r.page_id in restored}
    for rec in current.values():rec.selected=False
    current.update({r.page_id:r for r in records})
    from .incoming import read_raw
    for pid,payload,header in read_raw([current[i] for i in restored if current[i].source_format=="RAW"]):
        current[pid].raw_payload,current[pid].raw_init_header=payload,header
    return [current[pid] for pid in order]


def current_report(w, wave=""):
    pending=[r for r in w.records if r.batch_state=="pending" and not getattr(r,"_trial","")]
    # Ignore known duplicate copies only for inventory projection, never for print authorization.
    lines=live_queue.project(w.shipping,[r for r in pending if not r.is_duplicate])
    facts=[manifest.page(line,i,line.issue) for i,line in enumerate(lines,1) if not wave or line.group==wave]
    meta=dict(format=1,pages=facts,bills=len(facts),other=[],hidden=0,copies=1,paper="")
    report=manifest.summarize(meta)
    report.update(title="待打",run="",time=datetime.now().isoformat(timespec="seconds"))
    return report,dict((x.group,x.batch) for x in lines)


def trial_states(db, records):
    if runtime.formal():
        return
    with db.batch_transaction(read_only=True) as c:
        ids=dict(c.execute("SELECT pid,run FROM desk_trial"))
    for r in records:
        if r.page_id in ids:
            r._trial=ids[r.page_id]
            r.selected=False


def simulate(db, pages, rows, cfg, hidden):
    if runtime.formal():
        raise PermissionError("仅限试用")
    run="sim_"+uuid4().hex[:12]
    live_queue.validate_output(db,rows)
    with db.batch_transaction() as c:
        if print_plan.capture(db,rows,"queue")[0]!=pages:
            raise ValueError(print_plan.CHANGED)
        for r,p in zip(rows,pages):
            r._preview_line=p.line
            exists=c.execute("SELECT run FROM desk_trial WHERE pid=?",(p.pid,)).fetchone()
            if (exists[0] if exists else "")!=getattr(r,"_trial",""):
                raise ValueError("演练记录已变")
            c.execute("""INSERT INTO desk_trial VALUES(?,?,?) ON CONFLICT(pid)
                DO UPDATE SET run=excluded.run""",(p.pid,run,run))
        approval=print_plan.Approval(run,"queue",pages,"模拟","","[]",hidden,True)
        manifest.freeze(c,run,rows,cfg,trial=True,approval=approval)
    return run


def live_notes(db,report):
    # A print manifest is immutable. Notes are local addenda, never input to shipment or print.
    allowed={p["pid"]:p for p in report["pages"]+report["excluded"] if p.get("seq") and
             p.get("status") in ("已提交","人工确认","模拟") and p.get("reason","")!="补打不新增备货"}
    with db.batch_transaction(read_only=True) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='goods_note'").fetchone():
            return {}
        notes={}
        for row in c.execute("""SELECT id,pid,seq,name,spec,qty,stamp FROM goods_note
                                WHERE run=? ORDER BY id""",(report["run"],)):
            if row["pid"] in allowed and allowed[row["pid"]]["seq"]==row["seq"]:
                notes[row["pid"]]=dict(row)
        return notes


def annotate(db,doc,rec,fields,expected):
    from .review_edit import safe
    from .history_db import compute_file_sha256
    from pathlib import Path
    import re
    name,spec,qty=fields
    if not safe(name) or (spec and not safe(spec)) or not re.fullmatch("[1-9][0-9]{0,3}",qty):
        raise ValueError("只填品名、规格和明确件数")
    page=next((p for p in doc["pages"]+doc["excluded"] if p["pid"]==rec.page_id),None)
    if (not page or not page["seq"] or page.get("status") not in ("已提交","人工确认","模拟")
        or page.get("reason")=="补打不新增备货" or page.get("lock") or len(page.get("goods",()))>1
        or rec.is_duplicate or rec.is_multi_piece or rec.erp_product or rec.goods_reason=="关联冲突"
        or len(rec.items)>1 or (rec.file_sha256,rec.page_index)!=(page["file"],page["page"])):
        raise ValueError("仅支持有原单依据的单款首打页")
    if compute_file_sha256(runtime.local(Path(rec.source_path)))!=page["file"]:
        raise ValueError("原件版本已变")
    with db.batch_transaction() as c:
        from .book import snapshot
        if rec.manual_verified or any(r["pid"]==rec.page_id and
                (r["sent"] or r.get("addendum")) for r in snapshot(db)):
            raise ValueError("原单已有保护或印后明细，请到发货簿核实")
        if manifest.load(db,doc["run"])!=doc or live_notes(db,doc).get(rec.page_id)!=expected:
            raise ValueError("批次或更正已变，请重新打开")
        if doc["trial"]:
            if not c.execute("SELECT 1 FROM desk_trial WHERE pid=? AND first_run=?",
                             (rec.page_id,doc["run"])).fetchone():
                raise ValueError("仅支持首打")
        elif not c.execute("""SELECT 1 FROM print_attempts WHERE batch_id=? AND page_id=?
                              AND seq_in_batch=? AND reprint_flag=0 AND status IN ('submitted','confirmed')""",
                           (doc["run"],rec.page_id,page["seq"])).fetchone():
            raise ValueError("首打依据不足")
        c.execute("""INSERT INTO goods_note(run,pid,seq,name,spec,qty,stamp) VALUES(?,?,?,?,?,?,?)""",
                  (doc["run"],rec.page_id,page["seq"],name,spec,int(qty),datetime.now().isoformat(timespec="seconds")))
