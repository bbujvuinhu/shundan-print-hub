"""逐次回执、计数和人工结论。所有写入都复用调用方的短事务。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from .dispatch import digest, dump


def install(con):
    con.execute("CREATE TABLE IF NOT EXISTS book_stamp(run TEXT PRIMARY KEY,at TEXT NOT NULL)")
    con.execute("""CREATE TABLE IF NOT EXISTS print_evidence(
        attempt TEXT PRIMARY KEY,request TEXT NOT NULL,kind TEXT NOT NULL,parent TEXT NOT NULL,
        previous TEXT NOT NULL,facts TEXT NOT NULL,checksum TEXT NOT NULL,
        history_id INTEGER NOT NULL DEFAULT 0,ledger_id INTEGER NOT NULL DEFAULT 0,
        channel TEXT NOT NULL DEFAULT '',payload TEXT NOT NULL DEFAULT '',code TEXT NOT NULL DEFAULT '')""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_evidence_parent ON print_evidence(parent)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_print_code ON print_evidence(code)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_evidence_request ON print_evidence(request)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_unresolved ON print_attempts(status,batch_id)")
    con.execute("""CREATE TABLE IF NOT EXISTS run_source(
        run TEXT,seq INTEGER,pid TEXT,wave TEXT,origin TEXT,channel TEXT,PRIMARY KEY(run,seq))""")
    if "credited" not in {r[1] for r in con.execute("PRAGMA table_info(run_source)")}:
        con.execute("ALTER TABLE run_source ADD COLUMN credited INTEGER NOT NULL DEFAULT 0")


def totals(con, bid, now, error=""):
    states = {a[0] for a in con.execute("SELECT status FROM print_attempts WHERE batch_id=?", (bid,))}
    if "submitting" in states:
        status = "submitting"
    elif "unknown" in states:
        status = "unknown"
    elif len(states) == 1:
        status = next(iter(states))
    elif states <= {"confirmed","submitted"}:
        status = "submitted"
    else:
        status = "partial_failed"
    con.execute("UPDATE print_batches SET status=?,updated_at=?,error_message=? WHERE batch_id=?",
                (status,now,error,bid))
    return status


def project(con, aid, now, *, restore=False):
    a = con.execute("SELECT * FROM print_attempts WHERE attempt_id=?", (aid,)).fetchone()
    pid = a["page_id"]
    page = con.execute("SELECT * FROM pages WHERE page_id=? AND last_attempt_id=?", (pid,aid)).fetchone()
    if not page:
        return
    target = a
    if restore:
        # 旧批也按落库顺序寻找前一次仍有效尝试，不按秒级时间排序。
        target = con.execute("""SELECT * FROM print_attempts WHERE page_id=?
            AND status IN ('submitted','confirmed','unknown','submitting')
            AND rowid < (SELECT rowid FROM print_attempts WHERE attempt_id=?)
            ORDER BY rowid DESC LIMIT 1""",(pid,aid)).fetchone()
    state = target["status"] if target else "pending"
    bid = target["batch_id"] if target else ""
    previous = target["attempt_id"] if target else ""
    if not target:
        if con.execute("SELECT 1 FROM completed_tasks WHERE page_id=? AND batch_id<>?",(pid,a["batch_id"])).fetchone():
            state = "confirmed"
        else:
            con.execute("DELETE FROM completed_tasks WHERE page_id=? AND batch_id=?", (pid,a["batch_id"]))
            con.execute("UPDATE pages SET is_active=1 WHERE page_id=?", (pid,))
    snap = json.loads(page["parsed_snapshot_json"] or "{}")
    snap["print_status"] = status_text(state, bool(target and target["reprint_flag"]))
    reasons = [s for s in snap.get("review_reasons",[]) if s!="上次打印中断状态未知"]
    if reasons != snap.get("review_reasons",[]):
        snap.update(review_reasons=reasons, needs_review=bool(reasons))
    con.execute("""UPDATE pages SET batch_state=?,last_batch_id=?,last_attempt_id=?,selected=0,
                parsed_snapshot_json=?,updated_at=? WHERE page_id=? AND last_attempt_id=?""",
                (state,bid,previous,dump(snap),now,pid,aid))


def status_text(state, repeat=False):
    return {"submitting":"正在提交","submitted":"已提交(补打)" if repeat else "已提交",
            "confirmed":"已确认出纸","unknown":"出纸结果未知，待人工核对",
            "failed":"未提交，请重新预览"}.get(state,"待打印")


def credit(db, con, a, printer, rec=None):
    aid, bid, pid = a["attempt_id"], a["batch_id"], a["page_id"]
    if not con.execute("UPDATE run_source SET credited=1 WHERE run=? AND pid=? AND credited=0",
                       (bid,pid)).rowcount:
        return  # 旧库没有逐次计数凭据时，既不猜加也不猜扣
    if rec is None:
        row = con.execute("SELECT facts,checksum FROM print_evidence WHERE attempt=?", (aid,)).fetchone()
        if row:
            facts = json.loads(row[0])
            if digest([aid,facts]) != row[1]:
                raise ValueError("回执证据不完整")
            rec = SimpleNamespace(page_id=pid,page_index=facts["page"],tracking_no=facts["tracking"],
                                  file_sha256=facts["file"])
        else:
            page = con.execute("SELECT * FROM pages WHERE page_id=?", (pid,)).fetchone()
            if not page:
                return
            rec = db._row_to_waybill_record(page)
    rec.history_row_id = 0
    db.record_printed_batch([rec], printer)
    h = con.execute("""SELECT id FROM waybill_history WHERE tracking_no=? AND page_id=?
                    AND print_count>0 ORDER BY id DESC LIMIT 1""",(rec.tracking_no,pid)).fetchone()
    if h:
        con.execute("UPDATE print_evidence SET history_id=? WHERE attempt=?", (h[0],aid))


def ledger(db, con, bid):
    for a in con.execute("""SELECT a.attempt_id,t.id,b.printer_name FROM print_attempts a
            JOIN completed_tasks t ON t.page_id=a.page_id JOIN print_batches b ON a.batch_id=b.batch_id
            JOIN print_evidence e ON a.attempt_id=e.attempt
            WHERE a.batch_id=? AND a.reprint_flag=1 AND t.batch_id<>a.batch_id AND
            (a.status='confirmed' OR (a.status='submitted' AND b.verify_status IN ('verified','verified_by_submit')))""",
            (bid,)).fetchall():
        if db.increment_completed_task_print_count([a[1]],printer_name=a[2],batch_id=bid):
            con.execute("UPDATE print_evidence SET ledger_id=? WHERE attempt=?", (a[1],a[0]))


def debit(con, a):
    aid, bid, pid = a["attempt_id"], a["batch_id"], a["page_id"]
    row = con.execute("SELECT history_id,ledger_id FROM print_evidence WHERE attempt=?", (aid,)).fetchone()
    if not row or not con.execute("UPDATE run_source SET credited=0 WHERE run=? AND pid=? AND credited=1",
                                  (bid,pid)).rowcount:
        return
    con.execute("""UPDATE waybill_history SET print_count=print_count-1,
        printed_at=CASE WHEN print_count=1 THEN '' ELSE printed_at END,
        printer_name=CASE WHEN print_count=1 THEN '' ELSE printer_name END
        WHERE id=? AND page_id=? AND print_count>0""",(row[0],pid))
    if row[1]:
        con.execute("UPDATE completed_tasks SET print_count=print_count-1 WHERE id=? AND page_id=? AND print_count>1",
                    (row[1],pid))
    elif a["reprint_flag"]:
        # 若补打后才归档，台账初值来自当时的历史计数。
        con.execute("UPDATE completed_tasks SET print_count=print_count-1 WHERE page_id=? AND batch_id=? AND print_count>1",
                    (pid,bid))


def update(db, bid, items, now, error="", records=(), printer="", channel="", payload=""):
    by_id = {r.page_id:r for r in records}
    with db.batch_transaction() as con:
        changed=False
        for item in items:
            pid, aid = item["page_id"], item.get("attempt_id","")
            st = item["status"]
            old = con.execute("""SELECT * FROM print_attempts WHERE batch_id=? AND page_id=?
                AND (?='' OR attempt_id=?)""",(bid,pid,aid,aid)).fetchone()
            if not old or st not in ("submitted","unknown","failed","confirmed"):
                continue
            aid = old["attempt_id"]
            before = old["status"]
            if before != "submitting" and not (before=="submitted" and st=="unknown" and con.execute(
                    "SELECT 1 FROM print_batches WHERE batch_id=? AND verify_status='' AND status IN ('submitted','unknown','partial_failed')",
                    (bid,)).fetchone()):
                continue
            con.execute("""UPDATE print_attempts SET status=?,spool_job_id=?,error_message=?,updated_at=?
                        WHERE attempt_id=? AND status=?""",
                        (st,str(item.get("spool_job_id") or ""),item.get("error_message",""),now,aid,before))
            changed=True
            if channel:
                con.execute("UPDATE print_evidence SET channel=?,payload=? WHERE attempt=?", (channel,payload,aid))
            if st in ("submitted","confirmed"):
                # One print-time anchor per batch. Later archive, verification or reprint must not move it.
                con.execute("INSERT OR IGNORE INTO book_stamp VALUES(?,?)",(bid,now))
            if st=="submitted" and pid in by_id:
                credit(db,con,old,printer,by_id[pid])
            project(con,aid,now,restore=bool(st=="failed" and old["reprint_flag"]))
        if changed:
            totals(con,bid,now,error)
        return dict(con.execute("SELECT * FROM print_batches WHERE batch_id=?", (bid,)).fetchone())


def recover(db, now, only=None):
    recovered = []
    with db.batch_transaction() as con:
        rows = con.execute("""SELECT DISTINCT b.batch_id FROM print_batches b JOIN print_attempts a
            ON a.batch_id=b.batch_id WHERE a.status='submitting' OR
            (a.status='submitted' AND b.status IN ('submitted','submitting','unknown','partial_failed')
            AND b.verify_status NOT IN ('verified','verified_by_submit','archived','render_failed'))""").fetchall()
        for (bid,) in rows:
            if only and bid!=only:
                continue
            items = con.execute("""SELECT * FROM print_attempts WHERE batch_id=?
                AND status IN ('submitting','submitted')""",(bid,)).fetchall()
            for a in items:
                con.execute("""UPDATE print_attempts SET status='unknown',updated_at=? WHERE attempt_id=?""",
                            (now,a["attempt_id"]))
                project(con,a["attempt_id"],now)
            totals(con,bid,now,"缺少最终回执，待人工核实")
            db.add_operation_log("print_reconcile",batch_id=bid,item_count=len(items),status="unknown",
                                 summary="打印中断未知，请逐页核实")
            recovered.append(db.get_print_batch(bid))
    return recovered


def reconcile(db, bid, resolution, ids, now):
    if resolution not in ("confirmed","not_printed"):
        raise ValueError("核实结果无效")
    done = []
    with db.batch_transaction() as con:
        b = db.get_print_batch(bid)
        if not b:
            raise KeyError(bid)
        for a in b["attempts"]:
            aid = a["attempt_id"]
            accepted = (resolution=="confirmed" and a["status"]=="submitted"
                        and b["verify_status"] in ("verified","verified_by_submit"))
            if (ids is not None and aid not in ids) or not (a["status"]=="unknown" or accepted):
                continue
            yes = resolution=="confirmed"
            con.execute("UPDATE print_attempts SET status=?,updated_at=?,error_message=? WHERE attempt_id=?",
                        ("confirmed" if yes else "failed",now,"人工确认出纸" if yes else "人工核对确认未出纸",aid))
            if yes:
                credit(db,con,a,b["printer_name"])
            else:
                debit(con,a)
            project(con,aid,now,restore=not yes)
            done.append(a["page_id"])
        if done:
            status = totals(con,bid,now)
            if status!="unknown" and not any(a["status"]=="submitted" for a in b["attempts"]):
                con.execute("UPDATE print_batches SET verify_status='manual',verify_detail='已逐页核实' WHERE batch_id=?", (bid,))
            ledger(db,con,bid)
            db.add_operation_log("print_reconcile",batch_id=bid,item_count=len(done),status=status,
                summary=("人工确认已出纸" if resolution=="confirmed" else "人工确认未出纸") + f" · {len(done)} 页")
        return dict(db.get_print_batch(bid),resolution=resolution,reconciled_page_ids=done)


def shipped_run(db,bid):
    from . import book,runtime
    return runtime.formal() and any(r["sent"] and (r["run"]==bid or any(h[1]==bid for h in r["history"]))
                                    for r in book.snapshot(db))


def revert(db, bid, cancelled, now):
    with db.batch_transaction() as con:
        batch = db.get_print_batch(bid)
        if not batch:
            raise KeyError(bid)
        if shipped_run(db,bid):
            return dict(ok=False,blocked=True,error="批次已有发货登记，核对后请先撤销对应登记")
        already = batch["status"]=="reverted"
        count = pending = 0
        if not already:
            for a in batch["attempts"]:
                aid = a["attempt_id"]
                if a["status"]=="reverted":
                    continue
                repeat = bool(a["reprint_flag"])
                # 队列取消不证明未出纸。潜在首打及不确定的补打保留人工核实。
                uncertain = (a["status"] in ("unknown","submitting") or
                             (not repeat and a["status"] in ("confirmed","submitted")))
                if uncertain:
                    pending += 1
                else:
                    debit(con,a)
                    count += 1
                con.execute("UPDATE print_attempts SET status=?,updated_at=? WHERE attempt_id=?",
                            ("unknown" if uncertain else "reverted",now,aid))
                project(con,aid,now,restore=not uncertain)
            con.execute("""UPDATE print_batches SET status='reverted',verify_status='reverted',
                verify_detail=?,updated_at=? WHERE batch_id=?""",(f"撤回 {count} 页，待核实 {pending} 页",now,bid))
            db.add_operation_log("print_revert",batch_id=bid,item_count=count,status="reverted",
                summary=f"撤回 {count} 页，另有 {pending} 页须核实是否出纸",meta={"cancelled":list(cancelled)})
        return dict(batch_id=bid,already_reverted=already,reverted_count=count,pending=pending,
                    restored_from_completed_count=0,restored_records=[],cancelled_spool_jobs=list(cancelled))
