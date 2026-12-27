"""Recheck legacy machine quantities without mutating print evidence.

Each version appends missing tickets once, in one transaction. A ticket is
per original page, or per effective first receipt for post-print recognition.
The ledger, operator decisions and frozen print snapshots remain untouched.
"""
from dataclasses import dataclass
import json
import re
from pathlib import Path

from .models import ProductItem, make_page_id
from .label_rows import checked_total, summary_issue, summary_key

PENDING = "旧单数量待核 · 等待本机核对原件"
CONFLICT = "旧单数量待核 · 明细与原件合计或单位不符"
UNKNOWN = "旧单数量待核 · 原件证据不足，请人工核正"
MISSING = "旧单数量待核 · 原件缺失或已变化"


def missing_literal(r):
    if r.product_source!="面单文字" or len(r.items)!=1:
        return False
    item=r.items[0]
    return bool(item.quantity is None and not item.unit and
                re.fullmatch(r"[一-龥]{2,16}\s*[购共][1-9][0-9]{0,2}件",item.name))


def non_goods_edit(edits):
    """A page-level verification does not necessarily attest its product lines."""
    return bool(isinstance(edits,dict) and edits.get("manual_verified") is True
                and not {"items","product_info","sku"}.intersection(edits)
                and any(k in edits for k in ("order_remark","province","city",
                                             "three_seg_code","carrier","tracking_no")))


def explicit_empty(record,edits):
    """Only an intentional empty product field, never a failed non-empty parse."""
    return (record.manual_verified and record.product_source=="人工核正"
            and record.product_issue=="人工留空" and not record.items
            and not record.sku and not record.product_info
            and isinstance(edits,dict) and edits.get("manual_verified") is True
            and edits.get("items")==[] and edits.get("product_info")=="" and edits.get("sku")=="")


def machine(r,*,note_only=False):
    if (r.source_format.upper()!="XPS" or r.erp_product or (r.manual_verified and not note_only)
            or r.detail.get("role") or r.detail.get("pages") or checked_total(r)):
        return False
    return (missing_literal(r) or
            r.product_source.startswith(("AI 阅读", "局部识别", "局部与整页识别",
                                         "文字与局部识别", "本地适配", "三行读取"))
            and any(i.quantity for i in r.items))


SCHEMA_REVISION = 2
CHECK_FIELDS = "pid aid old_rows state reason prior".split()


@dataclass(frozen=True)
class Migration:
    rows: tuple
    quantities: dict


def migration_plan(c):
    """Read-only. Existing decisions are immutable, even if their reason was cleared."""
    from . import book, quantities
    from .history_db import HistoryDB
    tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    incremental="quantity_check" in tables
    if incremental and "quantity_migration" in tables:
        version=c.execute("SELECT max(version) FROM quantity_migration").fetchone()[0]
        if version is not None and version>=SCHEMA_REVISION:
            return None
    existing=({(pid,aid) for pid,aid in c.execute("SELECT pid,aid FROM quantity_check")}
              if incremental else set())
    tickets={}
    def hold(pid,aid,items):
        if (pid,aid) not in existing:
            tickets[pid,aid]=(pid,aid,summary_key(items),"pending",PENDING,"")

    # A store opened by the first quantity release has already checked ordinary
    # pages. Only the missed archived edits and post-print reprints need a pass.
    scope=("is_active=0 AND last_attempt_id<>'' AND manual_overrides_json NOT IN ('','{}')"
           if incremental else "(is_active=1 OR last_attempt_id<>'')")
    archived={}
    for raw in c.execute(f"""SELECT * FROM pages AS p WHERE upper(source_format)='XPS'
            AND {scope} AND NOT EXISTS(SELECT 1 FROM dispatch_lock WHERE page_id=p.page_id)
            ORDER BY is_active DESC,sort_order,page_index,page_id"""):
        try:
            note=non_goods_edit(json.loads(raw["manual_overrides_json"] or "{}"))
            if incremental and not note:
                continue
            r=HistoryDB._row_to_waybill_record(raw)
            if machine(r,note_only=note):
                if raw["is_active"] or not incremental:
                    hold(r.page_id,"",r.items)
                if not raw["is_active"]:
                    archived[r.page_id]=(raw,r)
        except (TypeError,ValueError,AttributeError,KeyError):
            continue

    amounts=[]
    if "print_evidence" in tables and (archived or "book_detail" in tables):
        for entry in book._effective_sources(c,False,apply_holds=False)[0]:
            if entry["issue"] or not entry["goods"]:
                continue
            pid=entry["pid"]
            if not entry["changes"]:
                if pid in archived:
                    raw,r=archived[pid]
                    if book.same_page_receipt(entry,raw):
                        hold(pid,"",r.items)
                        if (pid,"") in tickets:
                            amounts.extend(entry["goods"])
                continue
            # The effective first receipt may have a later manual correction.
            # Never substitute the most recent print for the owner of the goods.
            if entry["changes"][-1][0]!="本机补识别":
                continue
            aid=entry["aid"]
            raw=c.execute("""SELECT * FROM pages p WHERE page_id=? AND is_active=0
                             AND NOT EXISTS(SELECT 1 FROM dispatch_lock WHERE page_id=p.page_id)""",
                          (pid,)).fetchone()
            if not raw or not book.same_page_receipt(entry,raw):
                continue
            if incremental and raw["last_attempt_id"]==aid:
                continue
            hold(pid,aid,from_book(entry["goods"]))
            if (pid,aid) in tickets:
                amounts.extend(entry["goods"])
    return Migration(tuple(tickets.values()),quantities.goods(amounts))


def install(db):
    with db.batch_transaction() as c:
        plan=migration_plan(c)
        if plan is None:
            return
        c.execute("""CREATE TABLE IF NOT EXISTS quantity_check(
                    pid TEXT NOT NULL, aid TEXT NOT NULL, old_rows TEXT NOT NULL,
                    state TEXT NOT NULL, reason TEXT NOT NULL, prior TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(pid,aid))""")
        c.execute("CREATE INDEX IF NOT EXISTS check_next ON quantity_check(state)")
        c.execute("""CREATE TABLE IF NOT EXISTS quantity_migration(
                     version INTEGER PRIMARY KEY, added INTEGER NOT NULL)""")
        c.executemany("""INSERT INTO quantity_check(pid,aid,old_rows,state,reason,prior)
                         VALUES(?,?,?,?,?,?)""",plan.rows)
        c.execute("INSERT OR IGNORE INTO quantity_migration(version,added) VALUES(?,?)",
                  (SCHEMA_REVISION,len(plan.rows)))


def editable(items):
    """Reconstruct unambiguous, editable product fields, never a derived total."""
    def line(i):
        fields=["商品名称："+i.name]
        if i.sku:
            fields.append("SKU："+i.sku)
        if i.specification:
            fields.append("规格："+i.specification)
        fields.append("数量："+(str(i.quantity) if i.quantity else "")+(i.unit or "件"))
        return " ".join(fields)
    from .privacy import redact_free_text
    return redact_free_text("\n".join(line(i) for i in items))


def check_product_text(text):
    """Do not persist an obscured number as though it were a product field."""
    from .privacy import redact_free_text
    if redact_free_text(text)!=text or re.search(r"(?<!\d)1[3-9]\d\*+\d{3,4}(?!\d)",text):
        raise ValueError("请对照原件移除商品中的电话或遮挡符号，货号请填写在 SKU 栏。")


def from_book(goods):
    return [ProductItem(name=g["name"],sku=g.get("sku",""),specification=g.get("spec",""),
                        quantity=g["qty"],unit=g.get("unit") or "件") for g in goods]


def _add(c,pid,aid,items):
    c.execute("INSERT OR IGNORE INTO quantity_check(pid,aid,old_rows,state,reason) VALUES(?,?,?,?,?)",
              (pid,aid,summary_key(items),"pending",PENDING))


def for_queue(c):
    return {pid:why for pid,why in c.execute("""SELECT q.pid,q.reason FROM quantity_check q
            JOIN pages p ON p.page_id=q.pid WHERE p.is_active=1 AND q.aid='' AND q.reason<>''""")}


def for_book(c, rows):
    # A registered parcel and its original receipt remain intact. Suppress
    # uncertain product amounts in the book, daily totals and exports together.
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='quantity_check'").fetchone():
        return
    held = {(p,a):why for p,a,why in c.execute("SELECT pid,aid,reason FROM quantity_check WHERE reason<>''")}
    if not held:
        return
    locked = {p for p, in c.execute("SELECT page_id FROM dispatch_lock")}
    for row in rows:
        if row["issue"] or not row["goods"] or row["pid"] in locked:
            continue
        aid = ""
        if row["changes"]:
            if row["changes"][-1][0] != "本机补识别":
                continue
            aid = row["aid"]
        reason = held.get((row["pid"],aid))
        if reason:
            row.update(quantity_issue=reason,held_goods=row["goods"],goods=[],
                       proof=row["proof"]+" · "+reason)


def confirmed(c,pid,aid="",*,manual=True):
    c.execute("UPDATE quantity_check SET state=?,reason='' WHERE pid=? AND aid=? AND reason<>''",
              ("manual" if manual else "matched",pid,aid))


@dataclass(frozen=True)
class Ticket:
    pid: str
    aid: str
    record: object
    version: str
    old_rows: str
    active: bool
    last_print: str = ""
    change_id: int = 0


def next_ticket(db):
    with db.batch_transaction(read_only=True) as c:
        t = c.execute("""SELECT q.pid,q.aid,q.old_rows FROM quantity_check q JOIN pages p
            ON p.page_id=q.pid WHERE q.state='pending' ORDER BY q.rowid LIMIT 1""").fetchone()
        if not t:
            return
        pid,aid,key = t
        raw = db.get_page(pid)
        r = db._row_to_waybill_record(raw)
        detail_id=0
        if aid:
            from .book import read_change
            entry = c.execute("SELECT id,payload,checksum FROM book_detail WHERE aid=? ORDER BY id DESC LIMIT 1",
                              (aid,)).fetchone()
            r.items = []
            if entry:
                try:
                    change=read_change(aid,entry["payload"],entry["checksum"])
                    if (change.pid==pid and change.method=="本机补识别" and
                            change.file==r.file_sha256 and change.page==r.page_index):
                        r.items=from_book(change.goods)
                        detail_id=entry["id"]
                except (TypeError,ValueError,KeyError,AttributeError):
                    pass  # Leave the ticket unresolved for the operator.
        return Ticket(pid,aid,r,raw["field_version"],key,bool(raw["is_active"]),
                      raw["last_attempt_id"],detail_id)


def current_addendum(c,ticket,raw):
    """Bind a late match to the exact detail and its still effective first print."""
    from . import book,print_plan
    if not ticket.change_id or print_plan.unresolved_page(c,ticket.pid):
        return False
    if raw["last_attempt_id"]==ticket.aid:
        # Avoid scanning the full book for the common single-print case.
        last=c.execute("SELECT id,payload,checksum FROM book_detail WHERE aid=? ORDER BY id DESC LIMIT 1",
                       (ticket.aid,)).fetchone()
        if not last or last["id"]!=ticket.change_id:
            return False
        try:
            change=book.read_change(ticket.aid,last["payload"],last["checksum"])
            return (change.method=="本机补识别" and change.pid==ticket.pid
                    and change.run==raw["last_batch_id"] and change.file==raw["file_hash"]
                    and change.page==raw["page_index"]
                    and summary_key(from_book(change.goods))==ticket.old_rows)
        except (IndexError,KeyError,ValueError,TypeError,AttributeError):
            return False
    # Only a reprint needs a fresh projection of the complete receipt chain.
    for row in book._effective_sources(c,False,apply_holds=False)[0]:
        if row["aid"]==ticket.aid and not row["issue"]:
            return (book.same_page_receipt(row,raw) and row.get("addendum")==ticket.change_id
                    and row["changes"][-1][0]=="本机补识别"
                    and summary_key(from_book(row["goods"]))==ticket.old_rows)
    return False


@dataclass(frozen=True)
class Verdict:
    reason: str
    corrected: tuple = ()
    stat: tuple = ()


def assess(ticket):
    """No DB, network, printer, assistant memory or write while reading the original."""
    from . import page_evidence, reader, runtime, waybill_numbers
    from .history_db import compute_file_sha256
    from .carriers import is_valid_tracking_no
    r = ticket.record
    try:
        if (not r.items or summary_key(r.items)!=ticket.old_rows or r.source_format.upper()!="XPS"
                or r.page_index<1 or not r.file_sha256 or make_page_id(r.file_sha256,r.page_index-1)!=ticket.pid
                or not is_valid_tracking_no(r.tracking_no)):
            return Verdict(UNKNOWN)
        path = runtime.local(Path(r.source_path))
        stamp = reader.version(path)
        if stamp[1]>128*1024*1024 or compute_file_sha256(path)!=r.file_sha256:
            return Verdict(MISSING)
        waybill_numbers.check_originals([r])
        if r.detail_warning:
            return Verdict(UNKNOWN)
        page = page_evidence.inspect(r)
        if reader.version(path)!=stamp or compute_file_sha256(path)!=r.file_sha256:
            return Verdict(MISSING)
        lines, issue = reader.proof(page)
        fresh = [line.item for line in lines]
        # A valid, explicit summary and every separately read row must agree.
        # Never distribute a difference or choose between competing numbers.
        old_warning = summary_issue(page,r.items)
        if (getattr(page,"note","") or issue or not fresh or summary_issue(page,fresh)):
            return Verdict(CONFLICT if old_warning else UNKNOWN)
        if summary_key(fresh)==ticket.old_rows:
            return Verdict("",stat=stamp)
        if (ticket.active and not ticket.aid and not r.manual_verified and not r.erp_product
                and not r.needs_review and not r.is_multi_piece and not r.is_duplicate
                and not r.product_issue and not r.last_attempt_id and r.batch_state=="pending"
                and not r.detail.get("role") and not r.detail.get("pages")
                and (((page.totals or getattr(page,"summary_guard",None))
                      and same_lines(r.items,fresh) and single_original(r))
                     or verified_literal(r,page,fresh))):
            return Verdict("",tuple(fresh),stamp)
        return Verdict(CONFLICT if old_warning else UNKNOWN)
    except (OSError,ValueError):
        return Verdict(MISSING)
    except Exception:
        return Verdict(UNKNOWN)


def literal_pair(r,items):
    if not missing_literal(r) or len(items)!=1:return False
    x,y=r.items[0],items[0]
    return bool(y.name and y.unit=="件" and type(y.quantity) is int and y.quantity>0
            and x.specification==y.specification and x.sku==y.sku and (not r.sku or r.sku==y.sku)
            and re.fullmatch(re.escape(y.name)+rf"\s*[购共]{y.quantity}件",x.name))


def verified_literal(r,page,items):
    # Old native captions could leave a printed purchase count in the name.
    # Only repair where two local extractions and the intact original agree.
    if (not literal_pair(r,items) or page.calls or len(page.goods())!=1
            or getattr(page,"separate_detail",False)):
        return False
    from .mdparse import parse_file
    parsed=parse_file(r.source_path,enable_ocr=False)
    if not 1<=r.page_index<=len(parsed):return False
    new=parsed[r.page_index-1]
    return (new.file_sha256==r.file_sha256 and new.page_id==r.page_id
            and new.tracking_no==r.tracking_no and new.product_source=="面单文字"
            and not new.needs_review and not new.detail_warning and not new.goods_review
            and summary_key(new.items)==summary_key(items))


def same_lines(old,new):
    def keys(rows):
        return [(i.name,i.sku,i.specification,i.unit) for i in rows]
    return (bool(old) and keys(old)==keys(new) and len(set(keys(new)))==len(new)
            and all(i.name and i.sku and i.specification and type(i.quantity) is int
                    and 1<=i.quantity<=9999 for i in new))


def single_original(r):
    from . import waybill_numbers
    from .mdparse import load_xps_pages_with_parts
    from .image_xps import ImageResources
    from .history_db import compute_bytes_sha256
    from .page_evidence import read_file_shared
    data=read_file_shared(r.source_path)
    if compute_bytes_sha256(data)!=r.file_sha256:
        return False
    _,part,xml=load_xps_pages_with_parts(data,only_page=r.page_index)[0]
    symbols=waybill_numbers.inspect_page(r,data,part,xml,ImageResources(data))
    return set(symbols)=={r.tracking_no.upper()} and not r.detail_warning


def finish(db,ticket,result):
    from .reader import version
    pid,aid,r=ticket.pid,ticket.aid,ticket.record
    with db.batch_transaction() as c:
        current=c.execute("SELECT state,old_rows FROM quantity_check WHERE pid=? AND aid=?",(pid,aid)).fetchone()
        if not current or tuple(current)!=("pending",ticket.old_rows):
            return False
        raw=db.get_page(pid)
        if (not raw or raw["field_version"]!=ticket.version or bool(raw["is_active"])!=ticket.active
                or raw["last_attempt_id"]!=ticket.last_print
                or (aid and not result.reason and not current_addendum(c,ticket,raw))
                or c.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?",(pid,)).fetchone()):
            result=Verdict(UNKNOWN)
        elif not result.reason:
            try:
                if version(raw["source_path"])!=result.stat:
                    result=Verdict(MISSING)
            except OSError:
                result=Verdict(MISSING)
        if result.corrected:
            if (not ticket.active or aid or raw["batch_state"]!="pending" or raw["last_attempt_id"]
                    or json.loads(raw["manual_overrides_json"] or "{}")
                    or c.execute("SELECT 1 FROM print_attempts WHERE page_id=?",(pid,)).fetchone()
                    or c.execute("SELECT 1 FROM completed_tasks WHERE page_id=?",(pid,)).fetchone()
                    or summary_key(db._row_to_waybill_record(raw).items)!=ticket.old_rows
                    or not (same_lines(r.items,result.corrected) or literal_pair(r,result.corrected))):
                result=Verdict(UNKNOWN)
        if result.corrected:
            from . import reading_memory as memory
            original=raw["parsed_snapshot_json"]
            snap=json.loads(original)
            prior={k:snap.get(k) for k in ("items","product_info","product_source","product_issue","sku")}
            items=[i.to_dict() for i in result.corrected]
            snap.update(items=items,product_info="；".join(i.text or i.name for i in result.corrected),
                        product_source="旧单原件复核",product_issue="",
                        sku=",".join(dict.fromkeys(i.sku for i in result.corrected)))
            c.execute("UPDATE pages SET parsed_snapshot_json=?,items_json=? WHERE page_id=?",
                      (json.dumps(snap,ensure_ascii=False),json.dumps(items,ensure_ascii=False),pid))
            c.execute("UPDATE quantity_check SET state='corrected',reason='',prior=? WHERE pid=? AND aid=''",
                      (json.dumps(prior,ensure_ascii=False),pid))
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='read_preference'").fetchone():
                memory.forget(c,pid)
        elif result.reason:
            c.execute("UPDATE quantity_check SET state='review',reason=? WHERE pid=? AND aid=?",
                      (result.reason,pid,aid))
        else:
            confirmed(c,pid,aid,manual=False)
        return True
