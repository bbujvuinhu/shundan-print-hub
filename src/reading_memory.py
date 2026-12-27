"""Local, exact, revocable product corrections. No quantity or document in a rule."""
import json
from .dispatch import digest, dump
from .goods_memory import valid_key
from .review_edit import safe

SETTING = "reading171.enabled"
PREFIX = "reading171/"
PID_START = len(PREFIX) + len(digest([])) + 2  # SQLite is one-based


def enabled(c):
    row = c.execute("SELECT v FROM read_preference WHERE k=?", (SETTING,)).fetchone()
    return not row or row[0] == "true"


def scope(rec, item):
    sku = item.sku or rec.sku
    parts = [rec.shop_platform, rec.shop_name, sku, item.name, item.specification]
    if (not valid_key(parts) or not all(s and s == s.strip() for s in parts[:2]) or sku!=sku.strip() or not all(safe(s) for s in parts[2:] if s)
            or not item.name.strip() or not item.specification.strip() or not item.quantity or (rec.sku and rec.sku != sku)
            or any(s in {"未知店铺","默认店铺","未知平台","无店铺","未提供","未识别"} for s in parts[:2])
            or rec.is_duplicate or rec.is_multi_piece or rec.needs_review or rec.erp_product
            or rec.goods_reason == "关联冲突" or getattr(rec, "_dispatch_issue", "")):
        return ""
    return PREFIX + digest(parts) + "/"


def current(c, pid):
    # Page revisions change on a correction, an undo, replacement or removal.
    row = c.execute("""SELECT k,v FROM read_preference JOIN pages ON page_id=?
        AND field_version=json_extract(v,'$.revision') WHERE k GLOB ? AND substr(k,?)=?""",
        (pid, PREFIX+"*",PID_START,pid)).fetchone()
    return json.loads(row[1]) if row else None


def remember(c, before, after, revision, previous=None):
    if len(before.items)!=1 or len(after.items)!=1 or not enabled(c):
        return False
    origin, target = before.items[0], after.items[0]
    key = scope(before, origin)
    if not key or not scope(after, target) or target.sku != origin.sku:
        return False
    # Editing an already corrected page replaces its original mapping.
    old = c.execute("SELECT k,v FROM read_preference WHERE k GLOB ? AND substr(k,?)=?",
                    (PREFIX+"*", PID_START, before.page_id)).fetchone()
    pair = [origin.name, origin.specification]
    if old and json.loads(old[1])["revision"] == previous and json.loads(old[1])["to"] == pair:
        pair = json.loads(old[1])["from"]
        key = old[0].rsplit("/",1)[0]+"/"
    forget(c, before.page_id)
    data = {"revision": revision, "from": pair, "to": [target.name, target.specification]}
    c.execute("INSERT INTO read_preference(k,v) VALUES(?,?)", (key+before.page_id, dump(data)))
    return True


def forget(c, pid):
    from . import xps_profile
    xps_profile.forget(c, pid)
    c.execute("DELETE FROM read_preference WHERE k GLOB ? AND substr(k,?)=?", (PREFIX+"*",PID_START,pid))


def lookup(c, key, pid):
    if not key or not enabled(c):
        return None
    rows = c.execute("""SELECT p.page_id,r.v FROM read_preference r JOIN pages p
        ON p.page_id=substr(r.k,?) AND p.field_version=json_extract(r.v,'$.revision')
        WHERE r.k GLOB ? AND p.page_id<>? ORDER BY r.rowid DESC""",
        (len(key)+1, key+"*",pid)).fetchall()
    if not rows:
        return None
    choices = [dict(json.loads(raw),pid=owner) for owner,raw in rows]
    if len({tuple(x["to"]) for x in choices})!=1:
        return {"conflict": True}
    return choices[0]


def describe(data):
    origin, target = (" ".join(data[k]) for k in ("from", "to"))
    return "本店曾确认 "+target if origin==target else f"{origin} → 本店人工改为 {target}"
