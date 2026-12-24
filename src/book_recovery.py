"""Read only the old, fully evidenced gap between submission and archiving.

Never rewrite attempts, register shipments, move a manual detail to another
receipt, retry a printer or infer ownership from the tracking number alone.
"""
import json
from pathlib import Path
from .dispatch import digest


def evidence(c,aid):
    a=c.execute("""SELECT a.page_id,a.batch_id,a.seq_in_batch,a.reprint_flag,
        a.status,a.spool_job_id,a.error_message,b.verify_status,b.locked_page_ids_json,
        e.attempt,e.parent,e.previous,e.kind,e.facts,e.checksum,s.credited
        FROM print_attempts a JOIN print_batches b USING(batch_id)
        JOIN print_evidence e ON e.attempt=a.attempt_id
        JOIN run_source s ON s.run=a.batch_id AND s.pid=a.page_id AND s.seq=a.seq_in_batch
        WHERE a.attempt_id=?""",(aid,)).fetchone()
    if not a:return None
    try:
        f=json.loads(a["facts"])
        n=a["seq_in_batch"]
        if (n<1 or digest([aid,f])!=a["checksum"] or f["pid"]!=a["page_id"] or f["seq"]!=n
                or json.loads(a["locked_page_ids_json"])[n-1]!=a["page_id"]):
            return None
        return dict(a,data=f)
    except (TypeError,ValueError,IndexError,KeyError):
        return None


def effective_copy(c,aid):
    """Old 0.3.6 allowed a reprint while the first job was unresolved."""
    cur=evidence(c,aid)
    if not cur or cur["kind"]!="reprint" or not cur["parent"] or cur["previous"]!=cur["parent"]:
        return False
    p=evidence(c,cur["parent"])
    if not p or p["kind"]!="first" or p["reprint_flag"] or p["parent"]:return False
    first,copy=p["data"],cur["data"]
    if (first.get("route") not in ("queue","home","sync") or copy.get("route")!="batch"
            or not cur["reprint_flag"] or not cur["credited"] or not cur["spool_job_id"]
            or not (cur["status"]=="confirmed" or cur["status"]=="submitted" and cur["verify_status"]=="verified")
            or first.get("lock") or copy.get("lock") or not first.get("file") or not first.get("tracking")
            or not copy.get("authorized") or first.get("related") or copy.get("related")):
        return False
    keys=("pid","file","page","format","tracking","platform","shop","carrier","parcel","piece","total","layout")
    if any(first.get(k)!=copy.get(k) for k in keys):return False
    if p["status"]=="confirmed":return True
    if p["status"]!="failed" or p["error_message"]!="人工核对确认未出纸" or p["credited"]:return False
    # A failed first job with an old correction has no safe automatic owner.
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='book_detail'").fetchone():
        if c.execute("SELECT 1 FROM book_detail WHERE aid=?",(cur["parent"],)).fetchone():return False
    if c.execute("SELECT 1 FROM goods_note WHERE run=? AND pid=?",(p["batch_id"],p["page_id"])).fetchone():
        return False
    return True


def verified_gap(c,rec,aid):
    """Only for an inactive missing archive or a legacy batch reprint."""
    from . import runtime, print_plan
    from .history_db import compute_file_sha256
    if print_plan.unresolved_page(c,rec.page_id):return False
    a=evidence(c,aid)
    if (not a or not a["credited"] or a["data"].get("lock")
            or c.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?",(rec.page_id,)).fetchone()
            or c.execute("SELECT 1 FROM completed_tasks WHERE page_id=?",(rec.page_id,)).fetchone()):
        return False
    if a["kind"]=="reprint":
        if not effective_copy(c,aid):return False
    elif a["kind"]!="first" or a["data"].get("route") not in ("home","queue","sync"):
        return False
    if a["data"].get("format")!=rec.source_format.upper():return False
    return compute_file_sha256(runtime.local(Path(rec.source_path)))==rec.file_sha256


def tracking(c,attempt):
    e=evidence(c,attempt["attempt_id"])
    if not e or e["page_id"]!=attempt["page_id"]:return ""
    return e["data"].get("tracking") or ""
