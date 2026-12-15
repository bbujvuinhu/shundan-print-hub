"""ERP / 订单 CSV 与 Excel (.xlsx) 导入与按运单号合并模块。"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .models import ProductItem, WaybillRecord


@dataclass
class ErpColumnMapping:
    tracking_col: str = ""
    product_col: str = ""
    sku_col: str = ""
    qty_col: str = ""
    remark_col: str = ""


_HEADER_HINTS: dict[str, tuple[str, ...]] = {
    "tracking_col": ("运单号", "快递单号", "物流单号", "单号", "tracking_no", "tracking", "waybill"),
    "product_col": ("商品", "商品名称", "品名", "货品", "宝贝标题", "商品信息", "product", "item"),
    "sku_col": ("sku", "商家编码", "货号", "商品编码", "规格编码", "sku编码", "编码"),
    "qty_col": ("数量", "件数", "购买数量", "qty", "quantity", "count"),
    "remark_col": ("备注", "卖家备注", "买家备注", "订单备注", "留言", "remark", "note"),
}


def read_tabular_file(path: str | Path) -> tuple[list[str], list[dict[str, str]]]:
    """读取 CSV 或 Excel (.xlsx) 文件，返回 (headers, rows)。"""
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".csv":
        return _read_csv(p)
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx(p)
    raise ValueError(f"不支持的表格格式: {p.suffix}（仅支持 .csv / .xlsx）")


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    raw = path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", errors="replace")

    reader = csv.reader(text.splitlines())
    all_rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not all_rows:
        return [], []
    headers = [h.strip() for h in all_rows[0]]
    rows: list[dict[str, str]] = []
    for raw_row in all_rows[1:]:
        d: dict[str, str] = {}
        for idx, h in enumerate(headers):
            if not h:
                continue
            d[h] = raw_row[idx].strip() if idx < len(raw_row) else ""
        rows.append(d)
    return [h for h in headers if h], rows


def _read_xlsx(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    try:
        import openpyxl
    except ImportError as exc:
        raise RuntimeError("未安装 openpyxl，无法读取 .xlsx 文件") from exc

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb.active
        iter_rows = ws.iter_rows(values_only=True)
        headers: list[str] = []
        rows: list[dict[str, str]] = []
        for raw_row in iter_rows:
            str_row = [("" if v is None else str(v).strip()) for v in raw_row]
            if not any(str_row):
                continue
            if not headers:
                headers = str_row
                continue
            d: dict[str, str] = {}
            for idx, h in enumerate(headers):
                if not h:
                    continue
                d[h] = str_row[idx] if idx < len(str_row) else ""
            rows.append(d)
        return [h for h in headers if h], rows
    finally:
        wb.close()


def guess_column_mapping(headers: Sequence[str]) -> ErpColumnMapping:
    """根据常见列名自动猜测 运单号/商品/SKU/数量/备注 列映射。"""
    mapping = ErpColumnMapping()
    used: set[str] = set()
    for field_name, hints in _HEADER_HINTS.items():
        # 先精确匹配，再包含匹配
        chosen = ""
        for h in headers:
            hl = h.strip().lower()
            if h not in used and any(hl == hint.lower() for hint in hints):
                chosen = h
                break
        if not chosen:
            for h in headers:
                hl = h.strip().lower()
                if h not in used and any(hint.lower() in hl for hint in hints):
                    chosen = h
                    break
        if chosen:
            setattr(mapping, field_name, chosen)
            used.add(chosen)
    return mapping


_ERP_QTY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([^\d\s]*)\s*$")


def _parse_erp_qty_unit(raw_qty: str) -> tuple[int | float | None, str]:
    s = (raw_qty or "").strip()
    if not s:
        return None, ""
    m = _ERP_QTY_RE.match(s)
    if not m:
        return None, ""
    try:
        fval = float(m.group(1))
    except ValueError:
        return None, ""
    num: int | float = int(fval) if fval.is_integer() else fval
    return num, m.group(2).strip()


def merge_erp_into_records(
    records: Sequence[WaybillRecord],
    rows: Sequence[dict[str, str]],
    mapping: ErpColumnMapping,
    *,
    overwrite_items: bool = False,
) -> tuple[int, int]:
    """按运单号将 ERP 订单数据合并到面单列表。

    当面单的 product_info 为空时自动用 ERP 信息补全，同时写入 sku/erp_product/erp_qty/erp_remark，
    并同步更新结构化 items（保留前导零 SKU 与原序）和 order_remark。
    返回 (matched_records_count, indexed_erp_count)。
    """
    if not mapping.tracking_col:
        raise ValueError("必须指定「运单号」列")

    erp_by_tracking: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        tn = (row.get(mapping.tracking_col, "") or "").strip().upper()
        if not tn:
            continue
        erp_by_tracking.setdefault(tn, []).append(row)

    matched = 0
    for rec in records:
        tn = (rec.tracking_no or "").strip().upper()
        if not tn or tn not in erp_by_tracking:
            continue
        matched += 1
        item_rows = erp_by_tracking[tn]
        skus: list[str] = []
        prods: list[str] = []
        qtys: list[str] = []
        rems: list[str] = []
        summary_parts: list[str] = []
        erp_items: list[ProductItem] = []

        for r in item_rows:
            sku = r.get(mapping.sku_col, "").strip() if mapping.sku_col else ""
            prod = r.get(mapping.product_col, "").strip() if mapping.product_col else ""
            qty = r.get(mapping.qty_col, "").strip() if mapping.qty_col else ""
            rem = r.get(mapping.remark_col, "").strip() if mapping.remark_col else ""
            if sku:
                skus.append(sku)
            if prod:
                prods.append(prod)
            if qty:
                qtys.append(qty)
            if rem:
                rems.append(rem)

            seg_parts: list[str] = []
            if sku:
                seg_parts.append(f"[{sku}]")
            if prod:
                seg_parts.append(prod)
            if qty:
                seg_parts.append(f"×{qty}")
            if rem:
                seg_parts.append(f"({rem})")
            if seg_parts:
                summary_parts.append(" ".join(seg_parts))

            if prod or sku:
                qty_num, qty_unit = _parse_erp_qty_unit(qty)
                item_text_parts: list[str] = []
                if sku:
                    item_text_parts.append(f"[{sku}]")
                if prod:
                    item_text_parts.append(prod)
                if qty:
                    item_text_parts.append(f"×{qty}")
                erp_items.append(
                    ProductItem(
                        name=prod or sku,
                        sku=sku,
                        specification="",
                        quantity=qty_num,
                        unit=qty_unit,
                        text=" ".join(item_text_parts).strip(),
                    )
                )

        if skus:
            rec.sku = ",".join(dict.fromkeys(skus))
        if prods:
            rec.erp_product = "; ".join(dict.fromkeys(prods))
        if qtys:
            rec.erp_qty = "+".join(qtys)
        if rems:
            dedup_rems = list(dict.fromkeys(rems))
            rec.erp_remark = "; ".join(dedup_rems)
            existing_rems = [
                p.strip() for p in re.split(r"[;；]+", rec.order_remark or "") if p.strip()
            ]
            for rm in dedup_rems:
                if rm not in existing_rems:
                    existing_rems.append(rm)
            rec.order_remark = "; ".join(existing_rems)

        if erp_items:
            if overwrite_items or not rec.items:
                rec.items = erp_items
            elif len(rec.items) == len(erp_items):
                for cur_it, erp_it in zip(rec.items, erp_items):
                    if not cur_it.sku and erp_it.sku:
                        cur_it.sku = erp_it.sku
                    if cur_it.quantity is None and erp_it.quantity is not None:
                        cur_it.quantity = erp_it.quantity
                    if not cur_it.unit and erp_it.unit:
                        cur_it.unit = erp_it.unit
                    if not cur_it.name and erp_it.name:
                        cur_it.name = erp_it.name

        # 商品信息为空时用 ERP 数据补全
        if not (rec.product_info or "").strip() and summary_parts:
            rec.product_info = "; ".join(summary_parts)

    return matched, len(erp_by_tracking)
