"""平台订单表的本地预览、模板范围与行级证据。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .dispatch import FIELDS, digest, map_rows, normalized, suggest
from .erp_import import read_tabular_file
from .history_db import compute_file_sha256


def scopes(rows, mapping, defaults=None):
    def field(row, key):
        return row.get(mapping.get(key, ""), "") or (defaults or {}).get(key, "")
    return sorted({(field(r, "platform"), field(r, "shop")) for r in rows})


def scope_text(pairs):
    text = [" / ".join(s or "待填写" for s in pair) for pair in pairs]
    return "、".join(text[:3]) + (f" 等 {len(pairs)} 店" if len(pairs)>3 else "")


@dataclass
class OrderTable:
    path: Path
    sha: str
    headers: list
    rows: list

    @classmethod
    def read(cls, path):
        path = Path(path)
        sha = compute_file_sha256(path)
        headers, rows = read_tabular_file(path, numbered=True)
        if not rows or not headers or len({normalized(h) for h in headers}) != len(headers):
            raise ValueError(f"{path.name} 为空或表头重复，请核对工作表")
        if sha != compute_file_sha256(path):
            raise ValueError(f"{path.name} 读取期间被修改，请重试")
        return cls(path, sha, headers, rows)

    def options(self, saved):
        return [v for v in saved.values() if v.get("headers") == self.headers]

    def propose(self, saved):
        mapping = suggest(self.headers)
        pairs = scopes(self.rows, mapping)
        # 缺少店铺列或多店混合时绝不将上次的手填值当作这次的来源。
        if all(a and b for a, b in pairs):
            stored = saved.get(digest([self.headers, pairs]))
            if stored and scopes(self.rows, stored["mapping"]) == pairs:
                return stored
        packing = mapping.get("qty") in ("本包装入件数", "装箱数量")
        packing = packing or all(r.get(mapping.get("source",""))=="装箱表" for r in self.rows)
        return dict(mapping=mapping, source="装箱表" if packing else "订单表")

    def profile(self, profile, defaults):
        pairs = scopes(self.rows, profile["mapping"], defaults)
        if not all(a and b for a, b in pairs):
            return None, None
        return digest([self.headers, pairs]), dict(profile, headers=self.headers, scope=scope_text(pairs),
            defaults={k: defaults.get(k, "") for k in ("platform", "shop")})

    def mapped(self, profile, defaults, checkpoint=None):
        mapping = profile["mapping"]
        if not any(mapping.get(k) for k in ('order', 'tracking', 'product', 'sku')):
            raise ValueError('没有映射订单或商品列')
        if compute_file_sha256(self.path) != self.sha:
            raise ValueError(f"{self.path.name} 预览后被修改，请重新导入")
        # 文件摘要仍在预览和提交各核验一次。路径、列名在一张表中不随行变化。
        origin_path = str(self.path.resolve())
        if normalized(mapping.get("qty")) in {"购买数量", "购买量", "下单数量", "购买件数"} and profile["source"] == "装箱表":
            raise ValueError("购买数量不能作本包装入件数。请选择订单表或改用逐包装箱列")
        group = []
        for i, row in enumerate(self.rows):
            if checkpoint and i % 200 == 0:
                checkpoint(i, len(self.rows), "整理 " + self.path.name)
            item = next(map_rows([row], mapping, defaults, profile["source"]), None)
            if not item:
                raise ValueError(f"{self.path.name} 第 {row[chr(0)]} 行缺少订单、运单及商品，检查映射或移除合计行")
            # “商品来源”是表内原文，不能替代操作员对实装量列的确认。
            item["_origin"] = dict(file=self.path.name, path=origin_path, row=row["\0"], sha=self.sha,
                                   quantity_column=mapping.get("qty", ""), qty=item["qty"],
                                   source=item["source"], **{k: item[k] for k in FIELDS})
            item["source"] = profile["source"]
            item["packing"] = "1" if profile["source"]=="装箱表" else ""
            group.append(item)
        return group


def import_tables(desk, planned, records, checkpoint=None):
    groups, stored = [], {}
    for table, profile, defaults, remember in planned:
        groups.append(table.mapped(profile, defaults, checkpoint))
        if remember:
            key, value = table.profile(profile, defaults)
            if key:
                stored[key] = value
    if checkpoint:
        checkpoint(0, 1, "核对订单与包裹")
    with desk.db.batch_transaction():
        for key, value in stored.items():
            desk.save("template", key, value)
        added = sum(desk.ingest(g) for g in groups)
        changed = desk.reconcile(records)
    return added, changed
