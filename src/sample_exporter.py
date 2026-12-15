"""一键「导出样本包」模块：把选中或识别失败的面单原件打包成 zip，用于后期补模板。"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .mdparse import WaybillRecord
from .xps_rewriter import PageSpec, build_reordered_xps_bytes


def export_sample_package(
    records: Sequence[WaybillRecord],
    output_zip: str | Path,
) -> tuple[Path, int]:
    """将指定记录的清单、单页抽取原件及原始文件打包为 zip。

    返回 (zip_path, exported_count)。
    """
    out = Path(output_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    if not records:
        raise ValueError("没有可导出的样本记录")

    manifest_items: list[dict] = []
    added_originals: dict[str, str] = {}

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, rec in enumerate(records, start=1):
            src_path = Path(rec.source_path) if rec.source_path else None
            orig_arc = ""
            if src_path and src_path.is_file():
                key = str(src_path.resolve()).lower()
                if key not in added_originals:
                    arc_name = f"originals/{len(added_originals) + 1:03d}_{src_path.name}"
                    zf.write(src_path, arcname=arc_name)
                    added_originals[key] = arc_name
                orig_arc = added_originals[key]

            page_arc = ""
            if rec.source_format == "RAW" and rec.raw_payload:
                ext = f".{(rec.raw_lang or 'raw').lower().replace('/', '_')}"
                page_arc = f"pages/{idx:03d}_{rec.tracking_no or 'unknown'}{ext}"
                zf.writestr(page_arc, rec.raw_payload)
            elif rec.source_format == "XPS" and src_path and src_path.is_file() and rec.page_index > 0:
                try:
                    single_bytes = build_reordered_xps_bytes([PageSpec(src_path, rec.page_index)])
                    page_arc = f"pages/{idx:03d}_p{rec.page_index}_{rec.tracking_no or 'unknown'}.xps"
                    zf.writestr(page_arc, single_bytes)
                except Exception:
                    page_arc = ""

            manifest_items.append(
                {
                    "index": idx,
                    "source_file": rec.source_file,
                    "source_format": rec.source_format,
                    "raw_lang": rec.raw_lang,
                    "page_index": rec.page_index,
                    "carrier": rec.carrier,
                    "tracking_no": rec.tracking_no,
                    "three_seg_code": rec.three_seg_code,
                    "province": rec.province,
                    "city": rec.city,
                    "recipient": rec.recipient,
                    "address": rec.address,
                    "product_info": rec.product_info,
                    "parse_method": rec.parse_method,
                    "remark": rec.remark,
                    "original_archive_path": orig_arc,
                    "page_archive_path": page_arc,
                }
            )

        manifest = {
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(records),
            "items": manifest_items,
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

    return out, len(records)
