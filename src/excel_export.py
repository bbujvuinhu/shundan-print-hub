"""按当前筛选与屏幕顺序导出严格文本单元格 Excel (.xlsx) 及打印台账模块。

核心红线：
1. 严格按传入 records 的当前屏幕顺序（屏序 = 1..N）导出；
2. 同页多款连续且保原序：某页含 K 款 items 时连续展开 K 行，共享页级字段，逐行填写款序/品名/SKU/规格/数量/单位/原文；
   无 items 时输出 1 行保留待核与清理后的 product_info；空列表输出仅含规范表头的合法 .xlsx；
3. 绝对文本单元格红线：运单号、三段码、SKU、page_id、批次ID、尝试ID 等全部强制以 Python str 写入，
   并显式设置 cell.number_format = "@" 与 data_type = "s"，彻底杜绝科学计数法与前导零丢零；
4. 默认 redact_pii=True，绝不写入明文收件人/电话/详细地址。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .config import EXPORT_FIELD_LABEL_MAP, ExportRule
from .models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_HISTORY,
    DUPLICATE_KIND_SESSION,
    WaybillRecord,
    ensure_record_page_id,
)
from .privacy import project_safe_record, redact_free_text

# 表头样式（浅蓝灰底色加粗）
_HEADER_FILL = PatternFill(fill_type="solid", start_color="DCE6F1", end_color="DCE6F1")
_SUMMARY_TITLE_FILL = PatternFill(fill_type="solid", start_color="E8EEF5", end_color="E8EEF5")
_HEADER_FONT = Font(name="Microsoft YaHei UI", size=10, bold=True, color="1F2937")
_BODY_FONT = Font(name="Microsoft YaHei UI", size=10, color="111827")
_THIN_SIDE = Side(border_style="thin", color="D1D5DB")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_TEXT_NUMBER_FORMAT = "@"

# 面单明细标准列（默认 redact_pii=True 不含明文收件人/电话/详址列）
SCREEN_ORDER_COLUMNS: list[str] = [
    "屏序",
    "page_id",
    "快递公司",
    "运单号",
    "三段码",
    "省份",
    "城市",
    "款序",
    "商品名称",
    "SKU",
    "规格",
    "数量",
    "单位",
    "商品明细原文",
    "订单备注",
    "状态",
    "待核原因",
    "来源文件",
    "页码",
]

_PII_EXTRA_COLUMNS: list[str] = ["收件人", "隐私号", "地址"]

# 必须严格以文本单元格（str + "@"）写入的列
_STRICT_TEXT_COLUMNS = {
    "page_id",
    "快递公司",
    "运单号",
    "三段码",
    "省份",
    "城市",
    "商品名称",
    "SKU",
    "规格",
    "单位",
    "商品明细原文",
    "订单备注",
    "状态",
    "待核原因",
    "来源文件",
    "收件人",
    "隐私号",
    "地址",
    "批次ID",
    "幂等键",
    "打印机",
    "通道",
    "尝试ID",
    "系统作业号",
    "错误信息",
    "创建时间",
    "更新时间",
}

_WRAP_COLUMNS = {"商品名称", "商品明细原文", "订单备注", "待核原因", "来源文件", "地址", "错误信息"}

_COLUMN_WIDTHS: dict[str, float] = {
    "屏序": 8,
    "page_id": 26,
    "快递公司": 12,
    "运单号": 24,
    "三段码": 18,
    "省份": 11,
    "城市": 12,
    "款序": 8,
    "商品名称": 24,
    "SKU": 16,
    "规格": 16,
    "数量": 9,
    "单位": 8,
    "商品明细原文": 34,
    "订单备注": 24,
    "状态": 14,
    "待核原因": 26,
    "来源文件": 24,
    "页码": 8,
    "收件人": 16,
    "隐私号": 20,
    "地址": 32,
    "批次ID": 22,
    "幂等键": 28,
    "打印机": 22,
    "通道": 10,
    "总页数": 10,
    "是否补打": 10,
    "创建时间": 20,
    "更新时间": 20,
    "错误信息": 30,
    "尝试ID": 22,
    "批内序号": 10,
    "系统作业号": 16,
}


def _format_record_status(rec: WaybillRecord) -> str:
    parts: list[str] = []
    if rec.batch_state == BATCH_STATE_CONFIRMED:
        parts.append("已打印")
    elif rec.batch_state == BATCH_STATE_SUBMITTED:
        parts.append("已打印")
    elif rec.batch_state == BATCH_STATE_FAILED:
        parts.append("打印失败")
    elif rec.batch_state == BATCH_STATE_UNKNOWN:
        parts.append("中断未知")
    else:
        parts.append(rec.print_status or "待打印")

    if rec.duplicate_kind == DUPLICATE_KIND_HISTORY:
        parts.append("历史重复")
    elif rec.duplicate_kind == DUPLICATE_KIND_SESSION or rec.is_duplicate:
        parts.append("队列重复")

    if rec.needs_review:
        parts.append("待核")
    if rec.quantity_issue:
        parts.append("旧单数量待核")
    return " / ".join(dict.fromkeys(p for p in parts if p))


def _write_header_row(ws, headers: Sequence[str]) -> None:
    ws.row_dimensions[1].height = 24
    for col_idx, title in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=str(title))
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.border = _CELL_BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _write_data_row(ws, row_idx: int, headers: Sequence[str], row_values: Sequence[Any]) -> None:
    for col_idx, (col_name, val) in enumerate(zip(headers, row_values), start=1):
        if col_name in _STRICT_TEXT_COLUMNS or isinstance(val, str):
            str_val = "" if val is None else str(val)
            cell = ws.cell(row=row_idx, column=col_idx, value=str_val)
            cell.data_type = "s"
            cell.number_format = _TEXT_NUMBER_FORMAT
        else:
            cell = ws.cell(row=row_idx, column=col_idx, value=val)

        cell.font = _BODY_FONT
        cell.border = _CELL_BORDER
        horiz = "center" if col_name in ("屏序", "款序", "页码", "数量", "单位", "批内序号", "总页数", "是否补打", "通道") else "left"
        cell.alignment = Alignment(
            horizontal=horiz,
            vertical="center",
            wrap_text=(col_name in _WRAP_COLUMNS),
        )


def _finalize_sheet_layout(ws, headers: Sequence[str], last_row: int) -> None:
    ws.freeze_panes = "A2"
    end_col = get_column_letter(max(1, len(headers)))
    ws.auto_filter.ref = f"A1:{end_col}{max(1, last_row)}"
    for col_idx, col_name in enumerate(headers, start=1):
        letter = get_column_letter(col_idx)
        ws.column_dimensions[letter].width = _COLUMN_WIDTHS.get(col_name, 16)


def export_screen_order_xlsx(
    records: Sequence[WaybillRecord],
    output_path: str | Path,
    *,
    include_review: bool = True,
    redact_pii: bool = True,
    filters_summary: str | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按当前筛选与屏幕顺序导出严格文本单元格 .xlsx。

    参数：
    - records: 已按当前筛选与屏幕顺序排好的 WaybillRecord 序列；
    - output_path: 目标 .xlsx 文件路径；
    - include_review: 是否包含 needs_review=True 的待核页（默认 True）；
    - redact_pii: 默认 True，不导出明文收件人/电话/详细地址，并对自由文本防手机号泄露；
    - filters_summary: 可选筛选摘要（字符串或键值字典），写入第二个工作表「汇总与筛选」。
    """
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    filtered_records = [r for r in records if include_review or not (r.needs_review or r.quantity_issue)]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "面单明细"

    headers = list(SCREEN_ORDER_COLUMNS)
    if not redact_pii:
        headers.extend(_PII_EXTRA_COLUMNS)

    _write_header_row(ws, headers)

    cur_row = 1
    review_count = 0
    duplicate_count = 0
    total_detail_rows = 0

    for screen_seq, rec in enumerate(filtered_records, start=1):
        pid = ensure_record_page_id(rec)
        safe = project_safe_record(rec, reveal_pii=(not redact_pii))
        if rec.needs_review or rec.quantity_issue:
            review_count += 1
        if rec.is_duplicate or rec.duplicate_kind != "none":
            duplicate_count += 1

        status_text = _format_record_status(rec)
        review_reasons_text = "；".join(
            redact_free_text(r) if redact_pii else str(r) for r in [*(rec.review_reasons or []),rec.quantity_issue] if r
        )
        page_num_val: int | str = int(rec.page_index) if int(rec.page_index or 0) > 0 else ""

        safe_items = safe.get("items") or []
        if safe_items:
            for item_idx, item in enumerate(safe_items, start=1):
                cur_row += 1
                total_detail_rows += 1
                qty = item.get("quantity")
                qty_cell = "" if qty is None else qty
                row_vals: list[Any] = [
                    screen_seq,
                    str(pid),
                    str(safe["carrier"]),
                    str(safe["tracking_no"]),
                    str(safe["three_seg_code"]),
                    str(safe["province"]),
                    str(safe["city"]),
                    item_idx,
                    str(item.get("name") or ""),
                    str(item.get("sku") or ""),
                    str(item.get("specification") or ""),
                    qty_cell,
                    str(item.get("unit") or ""),
                    str(item.get("text") or ""),
                    str(safe["order_remark"]),
                    status_text,
                    review_reasons_text,
                    str(safe["source_file"]),
                    page_num_val,
                ]
                if not redact_pii:
                    row_vals.extend(
                        [
                            str(safe["recipient"]),
                            str(safe["privacy_phone"]),
                            str(safe["address"]),
                        ]
                    )
                _write_data_row(ws, cur_row, headers, row_vals)
        else:
            cur_row += 1
            total_detail_rows += 1
            row_vals = [
                screen_seq,
                str(pid),
                str(safe["carrier"]),
                str(safe["tracking_no"]),
                str(safe["three_seg_code"]),
                str(safe["province"]),
                str(safe["city"]),
                "",
                "",
                str(safe["sku"]),
                "",
                "",
                "",
                str(safe["product_info"]),
                str(safe["order_remark"]),
                status_text,
                review_reasons_text,
                str(safe["source_file"]),
                page_num_val,
            ]
            if not redact_pii:
                row_vals.extend(
                    [
                        str(safe["recipient"]),
                        str(safe["privacy_phone"]),
                        str(safe["address"]),
                    ]
                )
            _write_data_row(ws, cur_row, headers, row_vals)

    _finalize_sheet_layout(ws, headers, cur_row)

    # 第二个工作表：汇总与筛选
    ws_sum = wb.create_sheet(title="汇总与筛选")
    _write_header_row(ws_sum, ["指标/条件", "数值/说明"])

    exported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    summary_rows: list[tuple[str, Any]] = [
        ("导出时间", exported_at),
        ("总页数", len(filtered_records)),
        ("总明细行数", total_detail_rows),
        ("待核数", review_count),
        ("重复数", duplicate_count),
        ("包含待核页", "是" if include_review else "否"),
        ("隐私脱敏", "是（不含明文收件人/电话/详址）" if redact_pii else "否（已包含原始收件信息）"),
    ]

    if isinstance(filters_summary, Mapping):
        if filters_summary:
            for k, v in filters_summary.items():
                val_str = redact_free_text(str(v)) if redact_pii else str(v)
                summary_rows.append((f"筛选条件 - {k}", val_str))
        else:
            summary_rows.append(("筛选摘要", "全部（无筛选条件）"))
    elif isinstance(filters_summary, str) and filters_summary.strip():
        val_str = redact_free_text(filters_summary.strip()) if redact_pii else filters_summary.strip()
        summary_rows.append(("筛选摘要", val_str))
    else:
        summary_rows.append(("筛选摘要", "全部（无筛选条件）"))

    for r_i, (k, v) in enumerate(summary_rows, start=2):
        c1 = ws_sum.cell(row=r_i, column=1, value=str(k))
        c1.font = Font(name="Microsoft YaHei UI", size=10, bold=True, color="1F2937")
        c1.fill = _SUMMARY_TITLE_FILL
        c1.border = _CELL_BORDER
        c1.alignment = Alignment(horizontal="left", vertical="center")

        c2 = ws_sum.cell(row=r_i, column=2, value=v)
        if isinstance(v, str):
            c2.data_type = "s"
            c2.number_format = _TEXT_NUMBER_FORMAT
        c2.font = _BODY_FONT
        c2.border = _CELL_BORDER
        c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    ws_sum.freeze_panes = "A2"
    ws_sum.column_dimensions["A"].width = 24
    ws_sum.column_dimensions["B"].width = 52

    wb.save(str(out))
    wb.close()

    return {
        "output_path": str(out),
        "exported_at": exported_at,
        "total_pages": len(filtered_records),
        "total_rows": total_detail_rows,
        "review_count": review_count,
        "duplicate_count": duplicate_count,
        "redact_pii": redact_pii,
    }


def export_print_ledger_xlsx(
    batches: Sequence[Mapping[str, Any]],
    attempts: Sequence[Mapping[str, Any]],
    output_path: str | Path,
    *,
    page_tracking_map: Mapping[str, str] | None = None,
    page_carrier_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """导出规范批次打印台账 .xlsx（包含「打印批次汇总」与「逐页打印明细」两表，运单号与批次 ID 强制文本单元格）。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()

    # 表 1：打印批次汇总
    ws_b = wb.active
    ws_b.title = "打印批次汇总"
    batch_headers = [
        "批次ID",
        "幂等键",
        "打印机",
        "通道",
        "总页数",
        "状态",
        "是否补打",
        "创建时间",
        "更新时间",
        "错误信息",
    ]
    _write_header_row(ws_b, batch_headers)

    for idx, b in enumerate(batches, start=2):
        row_vals = [
            str(b.get("batch_id") or ""),
            str(b.get("idempotency_key") or ""),
            str(b.get("printer_name") or ""),
            str(b.get("channel") or ""),
            int(b.get("total_pages") or 0),
            str(b.get("status") or ""),
            "是" if b.get("is_reprint") else "否",
            str(b.get("created_at") or ""),
            str(b.get("updated_at") or ""),
            redact_free_text(str(b.get("error_message") or "")),
        ]
        _write_data_row(ws_b, idx, batch_headers, row_vals)
    _finalize_sheet_layout(ws_b, batch_headers, max(1, len(batches) + 1))

    # 表 2：逐页打印明细
    ws_a = wb.create_sheet(title="逐页打印明细")
    att_headers = [
        "尝试ID",
        "批次ID",
        "批内序号",
        "page_id",
        "快递公司",
        "运单号",
        "状态",
        "系统作业号",
        "是否补打",
        "错误信息",
        "创建时间",
        "更新时间",
    ]
    _write_header_row(ws_a, att_headers)

    tn_map = page_tracking_map or {}
    carrier_map = page_carrier_map or {}

    for idx, a in enumerate(attempts, start=2):
        pid = str(a.get("page_id") or "")
        tracking_no = str(a.get("tracking_no") or tn_map.get(pid) or "")
        carrier = str(a.get("carrier") or carrier_map.get(pid) or "")
        row_vals = [
            str(a.get("attempt_id") or ""),
            str(a.get("batch_id") or ""),
            int(a.get("seq_in_batch") or 0),
            pid,
            carrier,
            tracking_no,
            str(a.get("status") or ""),
            str(a.get("spool_job_id") or ""),
            "是" if a.get("reprint_flag") else "否",
            redact_free_text(str(a.get("error_message") or "")),
            str(a.get("created_at") or ""),
            str(a.get("updated_at") or ""),
        ]
        _write_data_row(ws_a, idx, att_headers, row_vals)
    _finalize_sheet_layout(ws_a, att_headers, max(1, len(attempts) + 1))

    wb.save(str(out))
    wb.close()

    return {
        "output_path": str(out),
        "batch_count": len(batches),
        "attempt_count": len(attempts),
    }


def export_completed_tasks_xlsx(
    tasks: Sequence[Mapping[str, Any]],
    output_path: str | Path,
) -> dict[str, Any]:
    """导出打印台账「已完成任务面单」严格文本单元格 .xlsx（严格零 PII）。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "已完成任务面单"
    headers = [
        "完成时间",
        "批次ID",
        "打印机",
        "快递公司",
        "运单号",
        "三段码",
        "省份",
        "城市",
        "发货商品明细",
        "订单备注",
        "打印次数",
        "来源文件",
        "页码",
    ]
    _write_header_row(ws, headers)

    for idx, t in enumerate(tasks, start=2):
        row_vals = [
            str(t.get("completed_at") or ""),
            str(t.get("batch_id") or ""),
            str(t.get("printer_name") or ""),
            str(t.get("carrier") or ""),
            str(t.get("tracking_no") or ""),
            str(t.get("three_seg_code") or ""),
            str(t.get("province") or ""),
            str(t.get("city") or ""),
            redact_free_text(str(t.get("product_summary") or "")),
            redact_free_text(str(t.get("order_remark") or "")),
            int(t.get("print_count") or 1),
            str(t.get("source_file") or ""),
            int(t.get("page_index") or 0) or "",
        ]
        _write_data_row(ws, idx, headers, row_vals)
        # 确保完成时间、发货商品明细也以文本存储
        ws.cell(row=idx, column=1).number_format = _TEXT_NUMBER_FORMAT
        ws.cell(row=idx, column=9).number_format = _TEXT_NUMBER_FORMAT

    ws.freeze_panes = "A2"
    end_col = get_column_letter(len(headers))
    ws.auto_filter.ref = f"A1:{end_col}{max(1, len(tasks) + 1)}"
    widths = [20, 20, 22, 12, 24, 16, 10, 10, 36, 22, 10, 22, 8]
    for col_idx, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    wb.save(str(out))
    wb.close()
    return {
        "output_path": str(out),
        "task_count": len(tasks),
    }


def _safe_excel_sheet_title(title: str, fallback: str = "自定义导出") -> str:
    clean = "".join(ch for ch in str(title or "").strip() if ch not in r'[]:*?/\\')
    return (clean or fallback)[:31]


def _format_region_safe(province: str, city: str) -> str:
    p = (province or "").strip()
    c = (city or "").strip()
    if p and c:
        return p if p == c else f"{p}{c}"
    return p or c or ""


def export_by_custom_rule_xlsx(
    items: Sequence[WaybillRecord | Mapping[str, Any]],
    rule: ExportRule,
    output_path: str | Path,
    *,
    source_label: str = "",
    batch_count: int = 0,
) -> dict[str, Any]:
    """按用户自定义导出规则将工作台面单或单/多发货簿合并导出为同一张单 Sheet .xlsx 表格。

    红线保证：
    - 严格零 PII（地址列仅输出省/市，商品与备注经 redact_free_text 防御性抹除手机号）；
    - 面单号、三段码、批次号、发货时间等全部按严格文本单元格（data_type='s' + '@'）写入；
    - 当勾选「发货商品」或「商品数量」且单据含多款商品时，按原序连续展开多行保留完整商品明细。
    """
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    selected_fields = [f for f in (rule.fields or []) if f in EXPORT_FIELD_LABEL_MAP]
    if not selected_fields:
        selected_fields = ["seq", "tracking_no", "carrier", "region"]

    headers = [EXPORT_FIELD_LABEL_MAP[f] for f in selected_fields]
    expand_items = ("product_info" in selected_fields) or ("item_qty" in selected_fields)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _safe_excel_sheet_title(rule.name, "自定义导出")
    _write_header_row(ws, headers)

    text_field_keys = {
        "tracking_no",
        "carrier",
        "product_info",
        "region",
        "three_seg_code",
        "order_remark",
        "ship_time",
        "batch_id",
        "printer_name",
        "status",
        "source",
    }
    center_field_keys = {"seq", "carrier", "item_qty", "print_count", "status"}
    wrap_field_keys = {"product_info", "order_remark", "source"}
    width_by_key = {
        "seq": 8,
        "tracking_no": 24,
        "carrier": 12,
        "product_info": 36,
        "item_qty": 11,
        "region": 18,
        "three_seg_code": 18,
        "order_remark": 24,
        "ship_time": 20,
        "batch_id": 20,
        "printer_name": 22,
        "print_count": 10,
        "status": 14,
        "source": 24,
    }

    cur_row = 1
    total_orders = 0
    total_rows = 0

    for order_seq, obj in enumerate(items, start=1):
        total_orders += 1
        if isinstance(obj, WaybillRecord):
            safe = project_safe_record(obj, reveal_pii=False)
            tracking_no = str(safe["tracking_no"])
            carrier = str(safe["carrier"])
            region = _format_region_safe(str(safe["province"]), str(safe["city"]))
            three_seg = str(safe["three_seg_code"])
            remark = str(safe["order_remark"])
            ship_time = str(obj.print_time or obj.received_at or "")
            batch_id = str(obj.last_batch_id or "")
            printer_name = ""
            print_count = 1 if obj.batch_state in (BATCH_STATE_SUBMITTED, BATCH_STATE_CONFIRMED) else 0
            status_txt = _format_record_status(obj)
            src_txt = f"{safe['source_file'] or safe['source_job']} P{safe['page_index']}" if safe["page_index"] else str(safe["source_file"])
            raw_items = list(safe.get("items") or [])
            fallback_prod = str(safe.get("product_info") or "")
        else:
            tracking_no = str(obj.get("tracking_no") or "")
            carrier = str(obj.get("carrier") or "")
            region = _format_region_safe(str(obj.get("province") or ""), str(obj.get("city") or ""))
            three_seg = str(obj.get("three_seg_code") or "")
            remark = redact_free_text(str(obj.get("order_remark") or ""))
            ship_time = str(obj.get("completed_at") or obj.get("ship_time") or "")
            batch_id = str(obj.get("batch_id") or "")
            printer_name = str(obj.get("printer_name") or "")
            print_count = int(obj.get("print_count") or 1)
            status_txt = "已打印"
            pidx = int(obj.get("page_index") or 0)
            sfile = str(obj.get("source_file") or "")
            src_txt = f"{sfile} P{pidx}" if (sfile and pidx > 0) else sfile
            raw_items = list(obj.get("items") or [])
            fallback_prod = redact_free_text(str(obj.get("product_summary") or obj.get("product_info") or ""))

        # 决定输出行（单行或一单多款连续展开）
        item_slices: list[tuple[str, Any]]
        if expand_items and raw_items:
            item_slices = []
            for it in raw_items:
                if not isinstance(it, Mapping):
                    continue
                nm = redact_free_text(str(it.get("name") or it.get("text") or "")).strip()
                spec = redact_free_text(str(it.get("specification") or "")).strip()
                sku = str(it.get("sku") or "").strip()
                parts = [p for p in (nm, spec if spec and spec not in nm else "", f"[{sku}]" if sku and sku not in nm else "") if p]
                prod_line = " ".join(parts).strip() or fallback_prod
                qty_val = it.get("quantity")
                unit = str(it.get("unit") or "").strip()
                if qty_val is not None and qty_val != "":
                    qty_out: Any = f"{qty_val}{unit}" if unit else qty_val
                else:
                    qty_out = ""
                item_slices.append((prod_line, qty_out))
            if not item_slices:
                item_slices = [(fallback_prod, "")]
        else:
            item_slices = [(fallback_prod, "")]

        for prod_line, qty_out in item_slices:
            cur_row += 1
            total_rows += 1
            field_vals: dict[str, Any] = {
                "seq": order_seq,
                "tracking_no": tracking_no,
                "carrier": carrier,
                "product_info": prod_line,
                "item_qty": qty_out,
                "region": region,
                "three_seg_code": three_seg,
                "order_remark": remark,
                "ship_time": ship_time,
                "batch_id": batch_id,
                "printer_name": printer_name,
                "print_count": print_count,
                "status": status_txt,
                "source": src_txt,
            }
            for col_idx, fk in enumerate(selected_fields, start=1):
                val = field_vals.get(fk, "")
                if fk in text_field_keys:
                    cell = ws.cell(row=cur_row, column=col_idx, value="" if val is None else str(val))
                    cell.data_type = "s"
                    cell.number_format = _TEXT_NUMBER_FORMAT
                else:
                    cell = ws.cell(row=cur_row, column=col_idx, value=val)
                    if isinstance(val, str):
                        cell.data_type = "s"
                cell.font = _BODY_FONT
                cell.border = _CELL_BORDER
                cell.alignment = Alignment(
                    horizontal="center" if fk in center_field_keys else "left",
                    vertical="center",
                    wrap_text=(fk in wrap_field_keys),
                )

    ws.freeze_panes = "A2"
    end_col = get_column_letter(max(1, len(selected_fields)))
    ws.auto_filter.ref = f"A1:{end_col}{max(1, cur_row)}"
    for col_idx, fk in enumerate(selected_fields, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width_by_key.get(fk, 16)

    wb.save(str(out))
    wb.close()

    return {
        "output_path": str(out),
        "rule_id": rule.id,
        "rule_name": rule.name,
        "fields": list(selected_fields),
        "headers": headers,
        "total_orders": total_orders,
        "total_rows": total_rows,
        "source_label": source_label,
        "batch_count": int(batch_count or 0),
    }
