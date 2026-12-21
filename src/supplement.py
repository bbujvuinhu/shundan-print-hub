"""整包预览补表。预演沿用导入与关联规则，退出保存点后不保留输入、模板或审计记录。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path

from .dispatch import COLUMNS, assignment, digest, dump, order_key
from .history_db import compute_file_sha256


@dataclass(frozen=True)
class Change:
    key: str
    rows: tuple
    state: str
    reason: str
    previous: str
    revisions: tuple = ()
    fresh: bool = False
    page_id: str = ""


@dataclass(frozen=True)
class Draft:
    planned: list
    items: list[Change]
    version: str


def describe(rows):
    return " / ".join(f'{r["product"] or "缺品名"} {r["spec"]} ×{r["qty"] or "?"}  '
                      f'{r["sku"] or "缺编码"}' for r in rows)


def _version(con):
    queries = ["SELECT page_id,field_version,batch_state,manual_overrides_json FROM pages WHERE is_active=1",
               "SELECT * FROM dispatch_lock", "SELECT page_id FROM completed_tasks",
               "SELECT * FROM dispatch_input", "SELECT * FROM dispatch_setting",
               "SELECT * FROM dispatch_evidence", "SELECT max(id) FROM dispatch_history"]
    return digest([[tuple(r) for r in con.execute(sql)] for sql in queries])


def _verify(path, expected, cache):
    if path and expected:
        try:
            if path not in cache:
                cache[path] = compute_file_sha256(Path(path))
            return cache[path] == expected
        except OSError:
            pass
    return False


def _compare(old, new):
    """只接受唯一匹配的行。留空才可补，实装性质变化单独保留依据。"""
    revisions = []
    used = set()
    for row in new:
        matches = [(i, r) for i, r in old if order_key(r) == order_key(row)
                   and (r["line"] == row["line"] if row["line"] or r["line"]
                        else len(old) == 1 or r["sku"] == row["sku"] and r["spec"] == row["spec"])]
        if len(matches) != 1 or matches[0][0] in used:
            return None
        ident, previous = matches[0]
        if row.get("_state") not in (None,"待打印","待拣","未打印","pending"):
            return None
        used.add(ident)
        updates = {}
        for k in ("product", "sku", "spec", "qty", "wave", "urgent"):
            if row[k] and row[k] != previous[k]:
                if previous[k]:
                    return None
                updates[k] = row[k]
        if row["packing"] and not previous["packing"] and row["qty"]:
            updates.update(packing="1", source=row["source"])
        if updates:
            revised = dict(previous, **updates, _origin=row["_origin"])
            revisions.append((ident, previous, revised))
    return tuple(revisions)


def _write(desk, con, changes):
    total = 0
    fresh = []
    for item in changes:
        if item.fresh:
            fresh.extend(item.rows)
        for ident, previous, revised in item.revisions:
            con.execute("UPDATE dispatch_input SET revised=? WHERE id=?", (dump(revised), ident))
            desk._log(con, "supplement", ident, previous, revised)
            total += 1
    return total + desk.ingest(fresh)


def preview(desk, planned, checkpoint=None):
    groups = defaultdict(list)
    for table, profile, defaults, _ in planned:
        for row in table.mapped(profile, defaults, checkpoint):
            row["tracking"] = row["tracking"].upper()
            groups[assignment(row)].append(row)
    if checkpoint:
        checkpoint(0, 1, "核对包裹归属与原件")
    with desk.db.batch_transaction() as con:
        version = _version(con)
        records = desk.db.load_active_pages()
        pages = defaultdict(list)
        for rec in records:
            pages[rec.tracking_no.upper()].append(rec)
        existing = defaultdict(list)
        disabled = set()
        for obj in con.execute("SELECT * FROM dispatch_input ORDER BY id"):
            data = json.loads(obj["revised"] or obj["raw"])
            key = assignment(data)
            if obj["disabled"]:
                disabled.add(key)
            else:
                existing[key].append((obj["id"], data))
        locked = {r[0] for r in con.execute("SELECT parcel FROM dispatch_lock")}
        blocked = {r[0] for r in con.execute("""SELECT page_id FROM dispatch_lock UNION
            SELECT page_id FROM completed_tasks UNION SELECT page_id FROM pages
            WHERE manual_overrides_json NOT IN ('{}','','null') OR batch_state!='pending'""")}
        cache = {}
        items = []
        for key, rows in groups.items():
            first = rows[0]
            old = existing.get(key, [])
            matches = pages[first["tracking"]]
            if len(matches) > 1:
                matches = [p for p in matches if first["parcel"] and
                           first["parcel"] == (p.parcel_ref or (str(p.piece_index) if p.is_multi_piece else ""))]
            page = matches[0] if len(matches) == 1 else None
            previous = describe([r for _, r in old]) if old else (
                " / ".join(f"{i.name} {i.specification} ×{i.quantity or '?'}" for i in page.items)
                or "面单商品区空白") if page else "无唯一面单"
            revisions = ()
            if key in locked or key in disabled or any(r.get("_manual") or r["source"] in ("人工核正","面单核正")
                                                        for _, r in old) or page and (
                    page.page_id in blocked or page.manual_verified or page.is_archived_reloaded or page.print_status != "待打印"):
                state, why = "受保护", "已锁、已打印、人工核正或留空，不覆盖"
            elif page and not _verify(page.source_path, page.file_sha256, cache):
                state, why = "受保护", "原件缺失或内容已变，请先恢复原件"
            elif old and any(r.get("_origin", {}).get("path") and not _verify(
                    r["_origin"]["path"], r["_origin"]["sha"], cache) for _, r in old):
                state, why = "受保护", "原表已变或丢失，先恢复再核对"
            elif old:
                revisions = _compare(old, rows)
                if revisions is None:
                    state, why = "冲突", "归属、明细或已有值不同，不能覆盖或合计"
                elif not revisions:
                    state, why = "无变化", "已收录，本次没有可填的空值"
                elif not page:
                    state, why = "未匹配", "请先匹配唯一面单"
                else:
                    state, why = "可补", "仅填缺项，沿用原订单行"
            elif not page:
                state, why = "未匹配", "尚未唯一关联面单"
            else:
                state, why = "可补", "新关联，按平台、店铺、运单和包裹核对"
            items.append(Change(key, tuple(rows), state, why, previous, revisions or (), not old,
                                page.page_id if page else ""))
        if not any(i.state=="可补" for i in items):
            return Draft(planned,items,version)
        con.execute("SAVEPOINT supplement_preview")
        try:
            _write(desk, con, [i for i in items if i.state in ("可补", "未匹配")])
            pending = {p["key"]:p for p in desk.pending(records)}
        finally:
            con.execute("ROLLBACK TO supplement_preview")
            con.execute("RELEASE supplement_preview")
        from dataclasses import replace
        for n, item in enumerate(items):
            if item.state == "可补":
                p = pending.get(item.key)
                if not p or p["issue"] or p["page_id"] != item.page_id:
                    items[n] = replace(item, state="冲突",
                        reason=p["issue"] if p and p["issue"] else "包裹无法唯一关联")
    return Draft(planned, items, version)


def apply(desk, draft, selected, *, hold_new=False):
    """通过预览编号选择整包。普通导入可另存全新的待核证据，不对冲突明细做修订。"""
    chosen = set(selected)
    if any(type(n) is not int or not 0 <= n < len(draft.items) or
           draft.items[n].state != "可补" for n in chosen):
        raise ValueError("只能选择预览中的可补项")
    with desk.db.batch_transaction() as con:
        latest = preview(desk, draft.planned)
        if latest.version != draft.version or latest.items != draft.items:
            raise ValueError("文件、版本或归属已变化，请重新预览")
        picks = [item for i, item in enumerate(latest.items) if i in chosen or
                 hold_new and item.fresh and item.state in ("冲突", "未匹配")]
        if not picks:
            raise ValueError("没有选中变更")
        keys = {i.key for i in picks}
        records = desk.db.load_active_pages()
        empty = not records and not con.execute("SELECT 1 FROM dispatch_input LIMIT 1").fetchone()
        before = {} if empty else {p["key"]:p for p in desk.pending(records)}
        count = _write(desk, con, picks)
        after = {} if empty else {p["key"]:p for p in desk.pending(records)}
        if any(p != after.get(k) for k, p in before.items() if k not in keys):
            raise ValueError("此选择影响未选包，请一并预览关联的拆包或合包")
        for item in picks:
            if empty and item.fresh and item.state=="未匹配":
                continue
            p = after.get(item.key)
            if not p or (item.state == "可补") != (not p["issue"]) or p["page_id"] != item.page_id:
                raise ValueError("拆合包或归属发生变化，未写入。请重新预览并一起选择关联包")
        for table, profile, defaults, remember in draft.planned:
            if remember and any(r["_origin"]["sha"] == table.sha for i in picks for r in i.rows):
                name, value = table.profile(profile, defaults)
                if name:
                    desk.save("template", name, value)
        changed = desk.reconcile(records, only=keys) if records else []
        return count, changed
