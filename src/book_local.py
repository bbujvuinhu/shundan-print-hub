"""Append-only local book detail. No mutation of print evidence, active pages or dispatch."""
import json
import re
from datetime import datetime
from pathlib import Path

from . import book, page_evidence, runtime, print_plan
from .carriers import is_valid_tracking_no
from .dispatch import dump, digest
from .history_db import compute_file_sha256
from .review_edit import safe


def eligible(row):
    return (not row["trial"] and row["state"]=="待发" and not row["batch"]
            and not row["issue"] and row["printed"] and is_valid_tracking_no(row["tracking"]))


def _held_reprint(row):
    """Only a linked reprint of the same original, while settling an audit hold."""
    receipts=row.get("receipts",())
    return (row.get("quantity_issue") and row.get("held_goods") and len(receipts)>1
            and row["count"]==len(receipts)-1
            and receipts[0]==(row["aid"],row["pid"],row["run"])
            and all(pid==row["pid"] for _,pid,_ in receipts))


def registered_entry(row):
    """A direct registration can be amended through its verified first print."""
    return (not row["trial"] and row["state"]=="已发" and row["sent"] and row["revision"]
            and not row["batch"] and not row["issue"] and row["printed"]
            and ((not row["count"] and row.get("receipts")==[(row["aid"],row["pid"],row["run"])])
                 or _held_reprint(row))
            and is_valid_tracking_no(row["tracking"]))


def source(db,row,*,registered=False,for_edit=False):
    raw=db.get_page(row["pid"])
    allowed=registered_entry(row) if registered else eligible(row)
    if not allowed or not raw or raw["is_active"]:
        raise ValueError("本行受保护，仅可核对原件")
    r=db._row_to_waybill_record(raw)
    repeat=(for_edit and _held_reprint(row) and book.same_page_receipt(row,raw)
            and row["receipts"][-1]==(r.last_attempt_id,r.page_id,r.last_batch_id)
            and r.duplicate_kind in ("none","session") and not r.duplicate_info)
    if _held_reprint(row) and not repeat:
        raise ValueError("补打关联已变，需核对首打凭据")
    blank=False
    notes=False
    if for_edit and r.manual_verified and book.same_page_receipt(row,raw):
        from .quantity_audit import explicit_empty,non_goods_edit
        edits=json.loads(raw["manual_overrides_json"] or "{}")
        blank=explicit_empty(r,edits)
        notes=non_goods_edit(edits) and bool(row.get("quantity_issue"))
    if registered and not repeat and (r.last_attempt_id!=row["aid"] or r.last_batch_id!=row["run"]):
        raise ValueError("已发原单关联已变，请先核对")
    if ((r.page_id,r.file_sha256,r.page_index,r.tracking_no)!=(row["pid"],row["file"],row["page"],row["tracking"])
            or (r.manual_verified and not (blank or notes)) or r.erp_product or r.is_multi_piece
            or (r.is_duplicate and not repeat)
            or r.detail.get("pages") or r.detail.get("role") or r.needs_review
            or r.batch_state not in ("submitted","confirmed")
            or (not blank and re.search("冲突|重复|不一致|归属|分配|人工|已核",r.product_issue))):
        raise ValueError("原页已有保护或归属待核")
    return r,raw["field_version"]


def write(db,row,version,goods,*,stop=None):
    return _write(db,row,version,goods,stop=stop,registered=False)


def _write(db,row,version,goods,*,stop,registered,full=False,for_edit=False):
    runtime.require_formal()
    if row.get("quantity_issue") and not full:
        if stop is not None:
            return False
        raise ValueError("旧单需逐行核对后整单保存")
    r,revision=source(db,row,registered=registered,for_edit=for_edit)
    if revision!=version or compute_file_sha256(runtime.local(Path(r.source_path)))!=row["file"]:
        raise ValueError("原件或记录已变，请重新查看")
    with db.batch_transaction() as c:
        if (source(db,row,registered=registered,for_edit=for_edit)[1]!=revision or print_plan.unresolved_page(c,r.page_id)
                or not any(cur==row for cur in book.snapshot(db))
                or c.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?",(r.page_id,)).fetchone()):
            raise ValueError("批次、发货状态或原页已变，保留原值")
        if stop is not None and (row["goods"] or row.get("retry_missing") or stop.is_set()):
            return False
        stamp=datetime.now().isoformat(timespec="seconds")
        method="本机补识别" if stop is not None else "人工补录"
        if registered:
            method="已发明细更正"
        elif stop is None and (row["goods"] or row.get("held_goods")):
            method="人工更正"
        c.execute("""CREATE TABLE IF NOT EXISTS book_detail(
               id INTEGER PRIMARY KEY, aid TEXT NOT NULL, payload TEXT NOT NULL, checksum TEXT NOT NULL)""")
        body=[row["run"],r.page_id,row["seq"],r.file_sha256,r.page_index,method,stamp,goods]
        if registered:
            body.append({"registration":row["revision"],"sent":row["sent"]})
        c.execute("INSERT INTO book_detail(aid,payload,checksum) VALUES(?,?,?)",
                  (row["aid"],dump(body),digest([row["aid"],body])))
        if full:
            from .quantity_audit import confirmed
            confirmed(c,r.page_id,row["aid"] if row.get("addendum") else "")
        return True


def checked_goods(r,text):
    from .reprocess import _manual_products
    from .quantity_audit import check_product_text
    check_product_text(text)
    items=_manual_products(r,text,True)
    goods=[]
    for i,it in enumerate(items,1):
        if (not safe(it.name) or it.specification and not safe(it.specification)
                or it.sku and (not safe(it.sku) or not re.fullmatch(r"[\w.-]+",it.sku))
                or type(it.quantity) is not int or not 1<=it.quantity<=9999
                or not re.fullmatch(r"[a-zA-Z一-龥]{1,6}",it.unit or "")):
            raise ValueError(f"请核对第 {i} 行的商品、规格、数量和单位")
        goods.append(dict(name=it.name,spec=it.specification,sku=it.sku,
                          qty=it.quantity,unit=it.unit,row=i))
    if not goods:
        raise ValueError("请按原件逐行填写商品")
    return goods


def renamed_rows(row,goods):
    """Flag a retained SKU when its proposed product name differs from the original."""
    names={}
    for old in row.get("held_goods",()):
        if old.get("sku"):
            names.setdefault(old["sku"],set()).add(old["name"])
    return [index for index,item in enumerate(goods,1)
            if item["sku"] in names and item["name"] not in names[item["sku"]]]


def correct_all(db,row,version,text,*,registered=False,sku_confirmed=False):
    if not row.get("quantity_issue") or not row.get("held_goods"):
        raise ValueError("旧单状态已变，请重新查看原件")
    r,_=source(db,row,registered=registered,for_edit=True)
    goods=checked_goods(r,text)
    if not sku_confirmed and renamed_rows(row,goods):
        raise ValueError("品名已变，请核对沿用的货号")
    return _write(db,row,version,goods,stop=None,registered=registered,full=True,for_edit=True)


def correct(db,row,version,index,fields,*,append=False,registered=False,sku_confirmed=False):
    """Replace one item or append an explicitly blank row, never borrow its neighbour's SKU."""
    if row.get("quantity_issue"):
        raise ValueError("旧单需逐行核对后整单保存")
    goods=list(row["goods"])
    if append:
        if index!=len(goods) or not goods:
            raise ValueError("商品行已变，请重新核对")
        goods.append({})
    if not goods:goods.append({})
    if not 0<=index<len(goods):raise ValueError("请先选择商品行")
    old=goods[index]
    name,spec,qty=fields[:3]
    sku,unit=(fields[3:] if len(fields)>3 else (old.get("sku",""),old.get("unit") or "件"))
    if (not safe(name) or (spec and not safe(spec)) or not re.fullmatch("[1-9][0-9]{0,3}",qty)
            or (sku and (not safe(sku) or not re.fullmatch(r"[\w.-]+",sku)))
            or not safe(unit) or not re.fullmatch(r"[a-zA-Z一-龥]{1,6}",unit)):
        raise ValueError("核对品名、货号、规格、单位和件数（1–9999）")
    if sku and old.get("sku")==sku and old.get("name")!=name and not sku_confirmed:
        raise ValueError("品名已变，请重新填写货号。漏款请点新增商品")
    for i,item in enumerate(goods):
        if i!=index and ((sku and sku==item.get("sku") and spec==item.get("spec",""))
                         or (not sku and not item.get("sku") and (name,spec)==(item["name"],item.get("spec","")))):
            raise ValueError("已有相同商品行，请修改该行件数")
    goods[index]=dict(old,name=name,spec=spec,qty=int(qty),sku=sku,unit=unit,row=index+1)
    if goods==row["goods"]:raise ValueError("明细没有变化")
    _write(db,row,version,goods,stop=None,registered=registered,for_edit=True)


def supplement(db,row,stop,*,expected_version=None):
    runtime.require_formal()
    if row["goods"] or row.get("quantity_issue") or stop.is_set():return "保留"
    try:
        r,version=source(db,row)
        if expected_version is not None and expected_version!=version:return "保留"
    except ValueError:
        return "保留"
    if (r.source_format!="XPS" or r.items or r.product_info or r.sku or "留空" in r.product_issue):
        return "保留"
    try:
        page=page_evidence.inspect(r)
        if page.note:return "异常"
        words=page.goods()
        if (page.separate_detail or not 1<=len(words)<=12 or any(w.source!="CPU" for w in words)
                or any(w.role=="商品/数量" and w not in words for w in page.words)):
            return "待核"
        from .label_rows import candidates, summary_issue
        rows=[(w.text,w.box[1],w.box[3],w.score) for w in words]
        items,issue=candidates(r,rows,page.totals,goods_only=True)
        if (getattr(page, "uncertain_total", False) and
                len({(it.sku, it.name, it.specification) for it in items}) < len(items)):
            return "待核"
        if issue or not items or summary_issue(page,items):return "待核"
        goods=[dict(name=it.name,sku=it.sku,spec=it.specification,qty=it.quantity,unit=it.unit,row=i)
               for i,it in enumerate(items,1)]
        return "已补" if write(db,row,version,goods,stop=stop) else "保留"
    finally:
        page_evidence.release_pages({(r.file_sha256,r.page_index)})
