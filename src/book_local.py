"""Append-only local book detail. No mutation of print evidence, active pages or dispatch."""
import json
import re
from datetime import datetime
from pathlib import Path

from . import book, page_evidence, runtime, print_plan
from .carriers import is_valid_tracking_no
from .dispatch import dump, digest
from .history_db import compute_file_sha256
from .mdparse import parse_product_items
from .review_edit import safe


def eligible(row):
    return (not row["trial"] and row["state"]=="待发" and not row["batch"]
            and not row["issue"] and row["printed"] and is_valid_tracking_no(row["tracking"]))


def source(db,row):
    raw=db.get_page(row["pid"])
    if not eligible(row) or not raw or raw["is_active"]:
        raise ValueError("仅限发货簿内未发的独立原页")
    r=db._row_to_waybill_record(raw)
    if ((r.page_id,r.file_sha256,r.page_index,r.tracking_no)!=(row["pid"],row["file"],row["page"],row["tracking"])
            or r.manual_verified or r.erp_product or r.is_multi_piece or r.is_duplicate
            or r.detail.get("pages") or r.detail.get("role") or r.needs_review
            or r.batch_state not in ("submitted","confirmed")
            or re.search("冲突|重复|不一致|归属|分配|人工|已核",r.product_issue)):
        raise ValueError("原页已有保护或归属待核")
    return r,raw["field_version"]


def write(db,row,version,goods,*,stop=None):
    runtime.require_formal()
    r,revision=source(db,row)
    if revision!=version or compute_file_sha256(runtime.local(Path(r.source_path)))!=row["file"]:
        raise ValueError("原件或记录已变，请重新查看")
    with db.batch_transaction() as c:
        if (source(db,row)[1]!=revision or print_plan.unresolved_page(c,r.page_id)
                or not any(cur==row for cur in book.snapshot(db))
                or c.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?",(r.page_id,)).fetchone()):
            raise ValueError("批次、发货状态或原页已变，保留原值")
        if stop is not None and (row["goods"] or stop.is_set()):
            return False
        stamp=datetime.now().isoformat(timespec="seconds")
        method="本机补识别" if stop is not None else "人工补录"
        c.execute("""CREATE TABLE IF NOT EXISTS book_detail(
               id INTEGER PRIMARY KEY, aid TEXT NOT NULL, payload TEXT NOT NULL, checksum TEXT NOT NULL)""")
        body=[row["run"],r.page_id,row["seq"],r.file_sha256,r.page_index,method,stamp,goods]
        c.execute("INSERT INTO book_detail(aid,payload,checksum) VALUES(?,?,?)",
                  (row["aid"],dump(body),digest([row["aid"],body])))
        return True


def correct(db,row,version,index,fields):
    name,spec,qty=fields
    if not safe(name) or (spec and not safe(spec)) or not re.fullmatch("[1-9][0-9]{0,3}",qty):
        raise ValueError("只填品名、规格和明确件数")
    goods=list(row["goods"]) or [dict(sku="",row=1)]
    if not 0<=index<len(goods):raise ValueError("请先选择商品行")
    goods[index]=dict(goods[index],name=name,spec=spec,qty=int(qty))
    write(db,row,version,goods)


def supplement(db,row,stop,*,expected_version=None):
    runtime.require_formal()
    if row["goods"] or stop.is_set():return "保留"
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
        if (page.separate_detail or not 1<=len(words)<=12 or page.totals or
                any(w.role=="商品/数量" and w not in words for w in page.words)):
            return "待核"
        goods=[]
        seen=set()
        for word in words:
            if (word.source!="CPU" or not .98<=word.score<=1 or not 450<=word.box[1]<word.box[3]<=840
                    or not re.match(r"^(商品名称|商品明细|货品|品名|商品)\s*[:：]",word.text)
                    or len(re.findall(r"(?:计|购|数量[:：]?|件数[:：]?|[×*]|【)\s*\d+\s*件",word.text))!=1
                    or any(s and len(s)>1 and s in word.text for s in
                           (r.tracking_no,r.recipient,r.privacy_phone,r.address))):
                return "待核"
            items,remark=parse_product_items([word.text],tracking_no=r.tracking_no,recipient=r.recipient,
                                              privacy_phone=r.privacy_phone,address=r.address)
            if remark or len(items)!=1:return "待核"
            it=items[0]
            key=it.sku or (it.name,it.specification)
            if (not safe(it.name) or len(it.name)<2 or (it.specification and not safe(it.specification))
                    or it.unit!="件" or type(it.quantity)!=int or not 1<=it.quantity<=9999 or key in seen
                    or len(words)>1 and (not it.sku or "计" in word.text)):
                return "待核"
            seen.add(key)
            goods.append(dict(name=it.name,sku=it.sku,spec=it.specification,qty=it.quantity,row=len(goods)+1))
        return "已补" if write(db,row,version,goods,stop=stop) else "保留"
    finally:
        page_evidence.release_pages({(r.file_sha256,r.page_index)})
