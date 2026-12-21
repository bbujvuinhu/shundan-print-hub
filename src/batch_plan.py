"""按勾选范围预览与导出。确认后仅按批次 ID 回读，只写入新目录。"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from uuid import uuid4

from .dispatch import RULES, export_batch, positive, summarize
from .history_db import compute_file_sha256


GROUP_FIELDS = {
    "按原批次": (), "批次 + 商品规格": ("sku","product","spec"),
    "批次 + 店铺": ("platform","shop"), "批次 + 平台": ("platform",),
    "批次 + 快递": ("carrier",)
}


def group_key(p, fields=()):
    rows = p["items"]
    return rows[0]["wave"].strip(), tuple(sorted({tuple(r[k] for k in fields) for r in rows}))


def group_plan(parcels, existing=(), fields=()):
    groups = {}
    used = set(existing)
    for p in parcels:
        if p["issue"] or not p.get("page_id"):
            raise ValueError("请排除待核包裹")
        groups.setdefault(group_key(p,fields), []).append(p)
    plan = []
    for (wave, variants), parts in groups.items():
        base = wave or datetime.now().strftime("批次-%m%d-%H%M")
        if fields:
            base += " · " + " + ".join(" ".join(x or "未填" for x in variant) for variant in variants)
        name, index = base, 1
        while name in used:
            index += 1
            name = f"{base}-{index}"
        plan.append((name, parts))
        used.add(name)
    return plan


def rule_stats(parts, rule):
    ready = [p for p in parts if not p["issue"]]
    def hit(p, k):
        if k in ("combo","variety"):
            return True
        if k=="urgent":
            return any(r[k].lower() in ("是","1","true","加急","yes") for r in p["items"])
        return all(r.get(k) for r in p["items"])
    hits = "  ›  ".join(f"{RULES[k]} {sum(hit(p,k) for p in ready)}" for k in rule)
    conflicts = sum(any(w in p["issue"] for w in ("冲突","重复","不明","分配","多批","多个","拆单","合包")) for p in parts)
    return f"命中包数   {hits}     ·     冲突 {conflicts} 包"


def frozen(desk, ids):
    if not ids or len(ids)!=len(set(ids)):
        raise ValueError("请勾选批次，每批只选一次")
    with desk.db.batch_transaction() as con:
        batches = {b["id"]: b for b in desk.batches()}
        seen = set()
        for bid in ids:
            batch = batches.get(bid)
            if not batch:
                raise ValueError("未找到批次，请重新核对")
            parcels = batch["parcels"]
            locks = [tuple(r) for r in con.execute(
                "SELECT seq,parcel,page_id FROM dispatch_lock WHERE batch=? ORDER BY seq", (bid,))]
            if not parcels or locks != [(i,p["key"],p["page_id"]) for i,p in enumerate(parcels,1)]:
                raise ValueError("批次页序或锁定记录不一致，已停止")
            for p in parcels:
                if (p["page_id"] in seen or not p["page_id"] or p["issue"] or not p["items"]
                        or len({r["tracking"] for r in p["items"]})!=1
                        or any(not positive(r["qty"]) for r in p["items"])):
                    raise ValueError("批次有重复面单、待核或缺失数据，已停止")
                seen.add(p["page_id"])
    return [batches[bid] for bid in ids]


def export_groups(desk, ids, parent, checkpoint=None):
    batches = frozen(desk, ids)
    folder = Path(parent) / (datetime.now().strftime("按批导出-%Y%m%d-%H%M%S-") + uuid4().hex[:6])
    folder.mkdir(parents=True, exist_ok=False)
    report = {"全部完成":False,"批数":len(ids),"完整批数":0,"批次":[]}
    state = folder / "导出结果.json"

    def save():
        temp = state.with_suffix(".tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")
        temp.replace(state)
    def remember():
        with desk.db.batch_transaction() as con:
            for item in report["批次"]:
                desk._log(con, "export", item["ID"], None, dict(folder=str(folder.resolve()), item=item))
    save()
    for pos, b in enumerate(batches):
        prefix = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", b["name"])[:48].strip(". ") or "批次"
        stem = f"{pos+1:02d}-{prefix}-{b['id'][:8]}"
        item = {"批次":b["name"],"ID":b["id"],"单包件":summarize(b["parcels"]),"文件":{},"失败":[]}
        report["批次"].append(item)
        for index, suffix in enumerate((".xlsx", "-纯运单.txt", ".xps")):
            path = folder / (stem + suffix)
            if checkpoint:
                try:
                    checkpoint(3*pos+index, len(batches)*3, "正在导出 " + path.name)
                except InterruptedError as exc:
                    item["失败"].append("用户停止，余项尚未生成")
                    save()
                    remember()
                    raise InterruptedError(f"导出已停止。完整 {report['完整批数']} / {len(batches)} 批，详见 {state}") from exc
            try:
                if index == 0:
                    export_batch(b, path)
                elif index == 1:
                    lines = [p["items"][0]["tracking"] for p in b["parcels"]]
                    path.write_text("".join(t+"\n" for t in lines), encoding="utf-8")
                else:
                    desk.export_labels(b, path)
                item["文件"][path.name] = compute_file_sha256(path)
            except Exception as exc:
                item["失败"].append(f"{path.name} · {exc}")
        if not item["失败"]:
            report["完整批数"] += 1
        save()
    report["全部完成"] = report["完整批数"] == len(batches)
    save()
    remember()
    return folder, report



def inspect_exports(desk, ids):
    """按锁定记录和本地留存摘要检查最近一次按批导出。外部 JSON 无权指定读取路径。"""
    batches = frozen(desk, ids)
    with desk.db.batch_transaction() as con:
        recent = {}
        for r in con.execute("SELECT target, after_json FROM dispatch_history WHERE kind='export' ORDER BY id DESC"):
            if r[0] not in recent:
                recent[r[0]] = json.loads(r[1])
    checked, cache = [], {}

    def same(path, expected):
        try:
            if path not in cache:
                cache[path] = compute_file_sha256(path)
            return cache[path] == expected
        except OSError:
            return False

    for b in batches:
        entry = recent.get(b["id"])
        problems, missing = [], []
        for parcel in b["parcels"]:
            info = parcel["label"]
            if (not info.get("path") or not same(Path(info["path"]), info.get("sha"))
                    or (info.get("format") or "XPS").upper() != "XPS"):
                missing.append(parcel["items"][0]["tracking"])
        folder = entry["folder"] if entry else ""
        if entry:
            item = entry["item"]
            hashes = item["文件"]
            for suffix, name in ((".xlsx", "Excel"), (".txt", "TXT"), (".xps", "XPS")):
                files = [s for s in hashes if s.endswith(suffix) and Path(s).name == s]
                if len(files) != 1 or not same(Path(folder) / files[0], hashes[files[0]]):
                    problems.append(name + " 缺失或已变")
            problems.extend(item["失败"])
        else:
            problems.append("未找到本版按批导出记录")
        status = "、".join(problems) if problems else "Excel、TXT、XPS 摘要一致"
        checked.append(dict(id=b["id"], name=b["name"], folder=folder, complete=not problems,
                            status=status, missing=missing))
    return checked
