"""输出副本存于本机。禁改锁批、已打印或已归档页，模板仅按精确指纹复用。"""
from __future__ import annotations
import json
from pathlib import Path
from .dispatch import dump,digest
from .xps_rewriter import PageSpec
from .history_db import compute_file_sha256


def setting(con,kind,key):
    row=con.execute("SELECT payload FROM dispatch_setting WHERE kind=? AND name=?",(kind,key)).fetchone()
    return json.loads(row[0]) if row else None


def output_spec(db, rec):
    if hasattr(rec, "_output_layout"):
        plan = json.loads(rec._output_layout) if rec._output_layout else None
        return PageSpec(rec.source_path, rec.page_index, plan if plan and plan.get("stamp") else None,
                        rec.file_sha256)
    if db is None:
        return PageSpec(rec.source_path,rec.page_index)
    with db.batch_transaction() as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_setting'").fetchone():
            return PageSpec(rec.source_path,rec.page_index)
        plan=setting(con,"ad_page",rec.page_id)
        return PageSpec(rec.source_path,rec.page_index,plan if plan and plan.get("stamp") else None,rec.file_sha256)


def editable(con,pid):
    row=con.execute("""SELECT field_version FROM pages WHERE page_id=? AND is_active=1 AND batch_state='pending'
        AND NOT EXISTS(SELECT 1 FROM dispatch_lock WHERE page_id=?)
        AND NOT EXISTS(SELECT 1 FROM completed_tasks WHERE page_id=?)
        AND NOT EXISTS(SELECT 1 FROM print_attempts WHERE page_id=? AND status!='failed')""",
        (pid,)*4).fetchone()
    if not row:
        return None
    return [row[0],digest(setting(con,"ad_page",pid))]


def versions(db,records):
    with db.batch_transaction() as con:
        return {r.page_id:v for r in records if (v:=editable(con,r.page_id))}


def publish(desk,expected,changes,templates=None):
    hashes={}
    for r,plan in changes:
        src=Path(r.source_path)
        if src not in hashes:
            hashes[src]=compute_file_sha256(src)
        if hashes[src]!=r.file_sha256:
            raise ValueError("导入的面单已经变更，取消应用")
    with desk.db.batch_transaction() as con:
        for rec,plan in changes:
            pid=rec.page_id
            if not expected.get(pid) or editable(con,pid)!=expected[pid]:
                raise ValueError("页已锁定或预览后已变，未修改任何输出")
            old=setting(con,"ad_page",pid)
            con.execute("INSERT OR REPLACE INTO dispatch_setting VALUES('ad_page',?,?)",(pid,dump(plan)))
            desk._log(con,"ad_page",pid,(old or {}).get("stamp"),plan.get("stamp"))
        for key,value in (templates or {}).items():
            if value is None:
                con.execute("DELETE FROM dispatch_setting WHERE kind='ad_template' AND name=?",(key,))
            else:
                con.execute("INSERT OR REPLACE INTO dispatch_setting VALUES('ad_template',?,?)",(key,dump(value)))
            desk._log(con,"ad_template",key,None,value)


def apply_scope(desk, records, check, *, manual=None, expected=None, remember=False):
    """不命中不改动，取消整组不写入。只在导入或显式选择时检测。"""
    from .ad_footer import Reader,compose,bind
    templates=desk.settings("ad_template")
    if manual is None and not templates:
        return 0,0,""
    expected=expected or versions(desk.db,records)
    with desk.db.batch_transaction() as con:
        prior={r[0] for r in con.execute("SELECT name FROM dispatch_setting WHERE kind='ad_page'")}
    changes=[]
    skipped=0
    reader=Reader()
    last=""
    for i,rec in enumerate(records,1):
        check(i,len(records),"核对广告范围")
        if rec.page_id not in expected or (manual is None and rec.page_id in prior):
            continue
        try:
            f=reader.find(rec)
            opts=(manual or templates).get(f.template)
            if opts is None:
                skipped+=1
                last="版式不同"
                continue
            result=compose(f,**opts)
            changes.append((rec,bind(rec,result)))
        except (ValueError,OSError,IndexError,RuntimeError) as exc:
            skipped+=1
            last=str(exc)
    check(len(records),len(records),"保存本地输出副本")
    with desk.db.batch_transaction():
        if templates!=desk.settings("ad_template"):
            raise ValueError("模板变化，请重新识别")
        publish(desk,expected,changes,({k:v if remember else None for k,v in manual.items()} if manual and changes else None))
    return len(changes),skipped,last
