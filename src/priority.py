"""Explicit tracking order. Rows match exactly, no substring, suffix or numeric coercion."""
from collections import defaultdict
import csv
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from pathlib import Path
import re
from zipfile import ZipFile

from . import arrange, runtime

HEADERS = ("运单号", "原序", "平台", "店铺", "快递", "批次", "包裹号", "件序", "总件数",
           "商品明细", "规格", "SKU", "数量", "商品原文", "ERP商品", "ERP数量", "订单备注",
           "三段码", "省", "市", "中转站", "收件人", "隐私电话", "地址", "备注", "接收时间",
           "打印状态", "核对原因", "重复", "来源", "页码", "识别方法", "货位", "打印时间", "ERP备注", "AI 状态")
TRACK = {"单号", "物流单号", "运单号", "快递单号", "快递运单号", "tracking_no", "tracking", "面单号"}
LIMIT = 50000


def detail(i, r, *, redact_pii=True):
    from .privacy import project_safe_record, redact_free_text
    fields = project_safe_record(r, reveal_pii=not redact_pii)

    def text(value):
        return redact_free_text(value) if redact_pii and isinstance(value, str) else value

    def items(key):
        return " | ".join(str(it.get(key) or "") for it in fields["items"])
    return (r.tracking_no, i, r.shop_platform, r.shop_name, r.carrier, r.label_wave, r.parcel_ref,
            r.piece_index or "", r.piece_total or "", items("name"), items("specification"),
            items("sku") or r.sku, items("quantity"), fields["product_info"], text(r.erp_product), r.erp_qty,
            fields["order_remark"], r.three_seg_code, r.province, r.city, r.transit_hub, fields["recipient"],
            fields["privacy_phone"], fields["address"], fields["remark"], r.received_at, r.print_status,
            text("、".join(r.review_reasons)),
            "是" if r.is_duplicate else "", r.source_file, r.page_index, r.parse_method,
            r.label_location, r.print_time, text(r.erp_remark))


def export(path, records=None, states=None, *, redact_pii=True):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.comments import Comment
    from . import vault
    path = runtime.local(Path(path))
    if vault.active and path.is_relative_to(vault.active.root) and not path.is_relative_to(vault.active.root / "exports"):
        raise ValueError("请将表格另存到导出文件夹或库外")
    rows = [HEADERS if records is not None else ("运单号",)]
    if records is not None:
        rows.extend(detail(i, r, redact_pii=redact_pii) + ((states or {}).get(r.page_id,"—"),) for i, r in enumerate(records, 1))
    if path.suffix.lower() == ".csv":
        buf = StringIO(newline="")
        writer = csv.writer(buf)
        for row in rows:
            writer.writerow(["'" + str(v) if str(v).lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
        payload = buf.getvalue().encode("utf-8-sig")
    elif path.suffix.lower() == ".xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "排单明细" if records is not None else "单号排序"
        ws.freeze_panes = "B2" if records is not None else "A2"
        for i, label in enumerate(rows[0], 1):
            col = ws.column_dimensions[get_column_letter(i)]
            col.width = 32 if i == 1 or label in ("商品明细", "规格", "商品原文", "地址", "核对原因") else 18
            col.number_format = "@"
        for n, row in enumerate(rows, 1):
            for j, value in enumerate(row, 1):
                if value is None or value == "":
                    continue
                if n>1 and (j==2 or j==13 and str(value).isdigit() and len(str(value)) < 12):
                    ws.cell(n,j,int(value)).number_format = "0"
                    continue
                c = ws.cell(n, j, str(value))
                c.data_type = "s"
                c.number_format = "@"
                if n == 1:
                    c.font = Font(name="微软雅黑", bold=True, color="FFFFFF")
                    c.fill = PatternFill("solid", fgColor="12685E")
                    c.alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 26
        ws["A1"].comment = Comment("每行一个完整运单号，按优先顺序填写，保留文本格式。导入只读取本列。", "顺单")
        if records is not None:
            ws.auto_filter.ref = ws.dimensions
        buf = BytesIO()
        wb.save(buf)
        payload = buf.getvalue()
    else:
        raise ValueError("请使用 .xlsx 或 .csv")
    vault.atomic(path, payload, replace=True)


def rows(path):
    path = runtime.local(Path(path))
    if path.stat().st_size > 16 << 20:
        raise ValueError("文件超过 16 MB，请分批整理")
    data = path.read_bytes()
    if path.suffix.lower() == ".csv":
        for row in csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
            yield [(v, "s", "") for v in row]
    elif path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook
        with ZipFile(BytesIO(data)) as z:
            if len(z.infolist()) > 2500 or sum(f.file_size for f in z.infolist()) > 80 << 20:
                raise ValueError("表格解压后过大")
            if z.testzip():
                raise ValueError("文件校验失败")
        wb = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            ws = wb.worksheets[0]
            if (ws.max_column or 0) > 256 or (ws.max_row or 0) > LIMIT + 1:
                raise ValueError("首张表超过 5 万条或 256 列")
            ws.reset_dimensions()
            for row in ws.iter_rows():
                yield [(c.value, c.data_type, c.number_format or "") for c in row]
        finally:
            wb.close()
    else:
        raise ValueError("仅支持 XLSX 和 UTF-8 CSV")


@dataclass
class Result:
    behind: int = 0
    valid: int = 0
    matched: int = 0
    pages: int = 0
    moved: int = 0
    bad: list = field(default_factory=list)
    repeated: list = field(default_factory=list)
    extra: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    blocked: list = field(default_factory=list)
    error: str = ""

    @property
    def title(self):
        if self.error:
            return "未应用 · " + self.error
        if not self.matched:
            return "没有可用匹配，队列未变"
        if not self.moved:
            return "导入成功 · 顺序已一致，未移动"
        tail = f"，未列 {self.behind} 单按原顺序排在后面" if self.behind else ""
        return f"导入成功 · 已按表排好 {self.matched} 单" + tail

    def summary(self):
        if self.matched and not self.error and not any((self.bad,self.repeated,self.extra,self.missing,self.blocked)):
            return f"已匹配全部 {self.matched} 单 / {self.pages} 页，{self.moved} 页位置改变。"
        return (f"有效 {self.valid} 行　匹配 {self.matched} 个唯一单号 / {self.pages} 页\n"
                f"错行 {len(self.bad)}　重复 {len(self.repeated)}　表中多出 {len(self.extra)}　"
                f"队列未列 {len(self.missing)}　歧义或受保护 {len(self.blocked)}")

    def details(self):
        return "\n\n".join(name + "\n" + "\n".join(items) for name, items in (
            ("错行", self.bad), ("表内重复 · 只取第一次", self.repeated),
            ("表中有，队列没有", self.extra), ("队列有，表中未列", self.missing),
            ("未参与排序", self.blocked)) if items) or "无差异"


def parse(path, report, *, known=()):
    first = {}
    index = None
    for n, row in enumerate(rows(path), 1):
        if n > LIMIT + 1 or len(row) > 256:
            raise ValueError("首张表超过 5 万条或 256 列")
        if n == 1:
            columns = [j for j, (v, _, _) in enumerate(row) if str(v).strip().lower() in TRACK]
            if len(columns) == 1:
                index = columns[0]
                continue
            if columns or len(row) != 1 or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,79}", str(row[0][0]).strip()):
                raise ValueError("首行需有唯一的运单号列，或使用单列纯单号表")
            index = 0
        v, kind, fmt = row[index] if index < len(row) else (None, "", "")
        key = str(v if v is not None else "").strip()
        why = ""
        if not key:
            why = "空单号"
        elif kind == "f" or key.startswith("="):
            why = "公式不能作为单号"
        elif re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)[Ee][+-]?\d+", key):
            why = "科学计数法，无法还原"
        elif kind == "n" and (type(v) is not int or len(key) > 15 or re.search(r"00|[Ee][+-]", fmt)):
            why = "数值可能失真，请从原始文本重填"
        elif kind not in ("n", "s", "inlineStr", "str") or not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", key):
            why = "非法单号"
        elif key not in known and (len(key) < 4 or not re.search(r"[0-9]", key)):
            # Don't misreport obvious fragments or stray column labels as real
            # outstanding orders. Short IDs already present in the queue stay valid.
            why = "疑似不完整，请核对原单号"
        if why:
            report.bad.append(f"第 {n} 行　{why}　{key[:80]}")
            continue
        report.valid += 1
        if key in first:
            report.repeated.append(f"第 {n} 行　{key}（已取第 {first[key]} 行）")
        else:
            first[key] = n
    return first


def scope(rows, allowed, report, numbers):
    by = defaultdict(list)
    for r in rows:
        by[r.tracking_no.strip()].append(r)
    eligible = {}
    for key, group in by.items():
        if not key:
            report.blocked.extend(f"原件第 {r.page_index} 页 · 无单号，保留位置" for r in group)
            continue
        if key not in numbers and any(r.batch_state == "pending" for r in group):
            report.missing.append(key)
        reason = ""
        if any(r.is_duplicate or r.duplicate_kind != "none" for r in group):
            reason = "重复面单"
        elif any(r.page_id not in allowed or r.batch_state != "pending" or r.print_status != "待打印"
                 or r.is_archived_reloaded or getattr(r, "_trial", "") for r in group):
            reason = "锁定、已打或状态未明"
        elif len(group) > 1 and not (
                len({(r.shop_name, r.shop_platform, r.parcel_ref, r.file_sha256) for r in group}) == 1
                and all(r.parcel_ref and r.is_multi_piece and r.piece_total == len(group) for r in group)
                and {r.piece_index for r in group} == set(range(1, len(group)+1))):
            reason = "跨店重号或同号多页，无法唯一判断"
        elif any(r.needs_review and any("单号" in s or "运单" in s for s in r.review_reasons) for r in group):
            reason = "单号待核对"
        if reason:
            prefix = f"第 {numbers[key]} 行　" if key in numbers else ""
            report.blocked.append(f"{prefix}{key} · {reason}（{len(group)} 页）")
        else:
            eligible[key] = group
    front = []
    for key, n in numbers.items():
        if key not in by:
            report.extra.append(f"第 {n} 行　{key}")
        if key in eligible:
            report.matched += 1
            front.extend(eligible[key])
    report.pages = len(front)
    report.behind = len(eligible) - report.matched
    before = [r for r in rows if r.tracking_no.strip() in eligible]
    after = front + [r for r in before if r.tracking_no.strip() not in numbers]
    return before, after


def apply(w, path, snapshot):
    report = Result()
    try:
        numbers = parse(path, report, known={r.tracking_no.strip() for r in w.records})
        with w.history_db.batch_transaction():
            current = list(w.records)
            disk = w.history_db.load_active_pages()
            if snapshot != arrange.stamp(current) or snapshot != arrange.stamp(disk):
                raise ValueError("队列刚有变化，请重新导入")
            allowed = w.history_db.sortable_document_page_ids([r.page_id for r in current])
            before, after = scope(current, allowed, report, numbers)
            if not report.valid:
                report.error = "没有有效单号"
            changed = sum(a.page_id != b.page_id for a, b in zip(before, after))
        if changed:
            arrange.apply(w, arrange.stamp(before), after, snapshot=snapshot)
            w.priority_undo = arrange.stamp(after), [r.page_id for r in before]
            report.moved = changed
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        report.error = str(exc)[:100]
    except Exception:
        report.error = "表格损坏或队列不可写，请检查文件和目录"
    return report


def undo(w):
    if not getattr(w, "priority_undo", None):
        raise ValueError("本次没有可撤销的单号排序")
    expected, ids = w.priority_undo
    by = {r.page_id:r for r in w.records}
    if not set(ids) <= by.keys():
        raise ValueError("部分页面已离开队列，无法撤销")
    arrange.apply(w, expected, [by[i] for i in ids])
    w.priority_undo = None
