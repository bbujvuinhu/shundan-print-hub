"""Bounded local work, keyed by verified receipt. Only unfinished pages enter automatically."""
from . import book, book_local, print_plan, runtime


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS book_scan(
        aid TEXT PRIMARY KEY REFERENCES print_attempts(attempt_id) ON DELETE CASCADE,
        run TEXT NOT NULL, pid TEXT NOT NULL, hash TEXT NOT NULL, page INTEGER NOT NULL,
        version TEXT NOT NULL, state TEXT NOT NULL, automatic INTEGER NOT NULL)""")
    c.execute("CREATE INDEX IF NOT EXISTS book_scan_state ON book_scan(state,run)")
    c.execute("CREATE TABLE IF NOT EXISTS book_scan_control(id INTEGER PRIMARY KEY, paused INTEGER NOT NULL)")


def paused(db):
    with db.batch_transaction(read_only=True) as c:
        return bool(c.execute("SELECT 1 FROM book_scan_control WHERE id=1 AND paused=1").fetchone())


def pause(db,value):
    with db.batch_transaction() as c:
        c.execute("INSERT OR REPLACE INTO book_scan_control VALUES(1,?)",(int(value),))


def eligible(row):
    return (book_local.eligible(row) and not row.get("quantity_issue") and not row["goods"] and not row.get("addendum") and not row.get("retry_missing")
            and not row["revision"] and not row["history"] and bool(row.get("receipts")))


def enqueue(c,rows,automatic=True):
    for r in rows:
        if not eligible(r):continue
        c.execute("""INSERT OR IGNORE INTO book_scan(aid,run,pid,hash,page,version,state,automatic)
            SELECT ?,?,?,?, ?,field_version,'waiting',? FROM pages WHERE is_active=0 AND
            page_id=? AND last_attempt_id=? AND file_hash=? AND page_index=?""",
            (r["aid"],r["run"],r["pid"],r["file"],r["page"],int(automatic),r["pid"],r["aid"],r["file"],r["page"]))


def next_run(db):
    with db.batch_transaction(read_only=True) as c:
        row=c.execute("SELECT run FROM book_scan WHERE state='waiting' AND automatic=1 ORDER BY rowid LIMIT 1").fetchone()
        return row[0] if row else ""


def candidates(db,run,manual=False):
    with db.batch_transaction() as c:
        # A crashed page is not retried automatically. A deliberate retry is batch-scoped.
        if manual:
            enqueue(c,[r for r in book.snapshot(db) if r["run"]==run],automatic=False)
            c.execute("UPDATE book_scan SET state='waiting' WHERE run=? AND state IN ('reading','error')",(run,))
        return [r[0] for r in c.execute("SELECT aid FROM book_scan WHERE run=? AND state='waiting' AND (automatic=1 OR ?) ORDER BY rowid",(run,int(manual)))]


def read_one(db,aid,stop):
    runtime.require_formal()
    if stop.is_set():return "停止"
    with db.batch_transaction() as c:
        if paused(db) or stop.is_set():return "停止"
        entry=c.execute("SELECT * FROM book_scan WHERE aid=? AND state='waiting'",(aid,)).fetchone()
        if not entry:return "保留"
        c.execute("UPDATE book_scan SET state='reading' WHERE aid=?",(aid,))
        row=next((r for r in book.snapshot(db) if r["aid"]==aid),None)
        ok=(row and eligible(row) and (row["run"],row["pid"],row["file"],row["page"])==
            (entry["run"],entry["pid"],entry["hash"],entry["page"])
            and not print_plan.unresolved_page(c,row["pid"]))
    result="保留"
    try:
        if ok:
            rec,version=book_local.source(db,row)
            if rec.last_attempt_id==aid and version==entry["version"]:
                result=book_local.supplement(db,row,stop,expected_version=entry["version"])
    except (KeyError,ValueError):
        result="待核"
    except Exception:
        result="异常"
    with db.batch_transaction() as c:
        stopped=stop.is_set() and result=="保留"
        state="waiting" if stopped else "error" if result=="异常" else "done"
        c.execute("UPDATE book_scan SET state=? WHERE aid=? AND state='reading'",(state,aid))
    return "停止" if stopped else result
