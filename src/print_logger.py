"""打印日志记录模块：写入 logs/print-log.csv。"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .mdparse import WaybillRecord

CSV_HEADER = ["时间", "打印机", "运单号", "顺序", "状态", "备注"]


def append_print_log(
    log_path: Path,
    printer_name: str,
    records: Sequence[WaybillRecord],
    status: str,
    note: str = "",
    *, first: int = 1,
) -> Path:
    """将本次打印批次中的每一单按打印顺序追加写入 logs/print-log.csv。"""
    from . import vault
    if vault.active:
        # 完整明细已有加密台账。诊断文件仅保留顺序和状态。
        printer_name = note = ""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    need_header = not log_path.exists() or log_path.stat().st_size == 0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if need_header:
            writer.writerow(CSV_HEADER)
        for order_idx, rec in enumerate(records, start=first):
            writer.writerow([
                now_str,
                printer_name,
                "" if vault.active else rec.tracking_no or f"(第{rec.page}页)",
                order_idx,
                status,
                note,
            ])
    return log_path
