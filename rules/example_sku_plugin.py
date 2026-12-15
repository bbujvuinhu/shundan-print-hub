"""示例 Python 排序插件：按 SKU → 快递公司 → 三段码排序（空 SKU 排后）。"""

from __future__ import annotations

name = "插件示例：SKU优先 → 快递 → 三段码"
description = "演示 rules/*.py 插件写法：导出 name 和 sort_key(record) -> tuple。"


def sort_key(record) -> tuple:
    sku = (getattr(record, "sku", "") or "").strip().upper()
    carrier = (getattr(record, "carrier", "") or "").strip()
    three_seg = (getattr(record, "three_seg_code", "") or "").strip().upper()
    orig = int(getattr(record, "orig_order", 0) or 0)
    # 有 SKU 的排前面，无 SKU 的排后面
    return (0 if sku else 1, sku, carrier, three_seg, orig)
