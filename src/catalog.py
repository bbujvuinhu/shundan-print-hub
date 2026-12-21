"""只从仍有效的人工修正提议店铺商品别名。自动匹配不能改件数、归属或已确认明细。"""
from __future__ import annotations

from collections import defaultdict
import json

from .dispatch import FIELDS, alias_key, dump


def sku_conflicts(key, value, active):
    """同一店内，同一个标准编码不允许同时指向两种规格。"""
    shop = json.loads(key)[:2]
    return [k for k, v in active.items() if k != key and json.loads(k)[:2] == shop
            and v.get("sku") == value.get("sku")
            and any(v.get(f) and value.get(f) and v[f] != value[f] for f in FIELDS)]


def suggestions(desk):
    proposals, impact = defaultdict(list), defaultdict(list)
    with desk.db.batch_transaction() as con:
        frozen = {r["_id"] for b in desk.batches() for p in b["parcels"] for r in p["items"]}
        active = desk.settings("alias")
        inactive = desk.settings("inactive_alias")
        for obj in con.execute("SELECT id,raw,revised FROM dispatch_input WHERE disabled=0 ORDER BY id"):
            raw = json.loads(obj["raw"])
            if not (raw["platform"] and raw["shop"] and (raw["sku"] or raw["product"])):
                continue
            key = alias_key(raw)
            revised = json.loads(obj["revised"] or "{}")
            if not revised or revised.get("source") != "人工核正":
                if obj["id"] not in frozen:
                    impact[key].append(raw["order"])
                continue
            if any(raw[k] != revised[k] for k in ("platform", "shop", "order", "tracking", "parcel")):
                continue
            values = {k: revised[k] for k in FIELDS}
            if (all(values[k] for k in ("product", "sku"))
                    and any(raw[k] != values[k] for k in FIELDS)
                    and not any(raw[k] and not values[k] for k in FIELDS)):
                proposals[key].append((obj["id"], raw["order"], values))
    result = []
    for key, examples in proposals.items():
        value = examples[0][-1]
        differences = len({dump(v) for _, _, v in examples})
        if differences == 1 and (active.get(key) == value or inactive.get(key) == value):
            continue
        conflicts = []
        if differences > 1:
            conflicts.append(f"人工改为 {differences} 种结果")
        if key in active and value != active[key]:
            conflicts.append("与启用的别名冲突")
        if sku_conflicts(key, value, active):
            conflicts.append("标准编码已有不同定义")
        result.append(dict(key=key, value=value, samples=examples, impact=impact[key],
                           conflict="、".join(conflicts)))
    return result


def set_alias(desk, key, value=None, *, expected=None):
    """停用保留定义，撤销可复用同一入口。返回变更前的状态。"""
    with desk.db.batch_transaction():
        active = desk.settings("alias")
        previous = active.get(key)
        inactive = desk.settings("inactive_alias").get(key)
        if expected is not None and (previous, inactive) != expected:
            raise ValueError("映射已变化，请重新预览")
        if value is not None:
            parts = json.loads(key)
            if len(parts)!=5 or not all(parts[:2]) or not any(parts[2:4]):
                raise ValueError("请填写平台、店铺及原商品名或编码")
            if not value.get("product") or not value.get("sku"):
                raise ValueError("请填写标准品名和编码")
            value = {f: str(value[f]).strip() for f in FIELDS if value.get(f)}
            if sku_conflicts(key, value, active):
                raise ValueError("同店同一标准编码已有不同定义，请先核对或停用原映射")
            desk.save("inactive_alias", key, None)
        elif previous is not None:
            desk.save("inactive_alias", key, previous)
        desk.save("alias", key, value)
        return previous, inactive


def approve(desk, candidate):
    with desk.db.batch_transaction():
        if candidate.get("conflict") or candidate not in suggestions(desk):
            raise ValueError("建议有冲突或已变化，请重新核对")
        return set_alias(desk, candidate["key"], candidate["value"])
