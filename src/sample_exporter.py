"""Export selected pages only. Do not bundle source files or contact details in the index."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Sequence
from zipfile import ZIP_DEFLATED, ZipFile

from . import runtime, vault
from .mdparse import WaybillRecord
from .raw_parser import split_raw_labels
from .xps_rewriter import PageSpec, build_reordered_xps_bytes


def _selected_page(rec: WaybillRecord) -> tuple[str, bytes]:
    if not rec.source_path or rec.page_index < 1:
        raise ValueError("缺少单页原件，未导出")
    source = runtime.local(rec.source_path)
    digest = rec.file_sha256 or rec.source_hash
    if not source.is_file() or not digest:
        raise ValueError("缺少原件或无法核对来源，未导出")
    if rec.source_format == "XPS":
        spec = PageSpec(source, rec.page_index, expected_sha=digest)
        return "xps", build_reordered_xps_bytes([spec])
    lang = rec.raw_lang.upper()
    if rec.source_format == "RAW" and lang in {"TSPL", "ZPL", "CPCL", "EPL"}:
        data = vault.read(source)
        if sha256(data).hexdigest() != digest:
            raise ValueError("原件已更换，请重开核对")
        pages = split_raw_labels(data, lang)
        if rec.page_index <= len(pages) and rec.raw_payload and pages[rec.page_index - 1] == rec.raw_payload:
            return lang.lower(), rec.raw_payload
    raise ValueError("无法安全拆分此页，未导出整份原件")


def export_sample_package(records: Sequence[WaybillRecord], output_zip: str | Path) -> tuple[Path, int]:
    """The selected page itself may contain personal information. Keep the ZIP private."""
    if not records:
        raise ValueError("没有可导出的样本记录")
    out = runtime.local(Path(output_zip).absolute())
    if out.suffix.lower() != ".zip":
        raise ValueError("请选择 ZIP 文件")
    if vault.active and out.is_relative_to(vault.active.root) and not out.is_relative_to(vault.active.root / "exports"):
        raise ValueError("请保存到导出文件夹或库外")
    out.parent.mkdir(parents=True, exist_ok=True)
    items = []
    with NamedTemporaryFile(dir=out.parent, prefix=".sample-", suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
    try:
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
            for idx, rec in enumerate(records, 1):
                suffix, page = _selected_page(rec)
                name = f"pages/{idx:03d}.{suffix}"
                archive.writestr(name, page)
                items.append({"index": idx, "source_format": rec.source_format,
                              "page_index": rec.page_index, "page_archive_path": name})
            manifest = {"exported_at": datetime.now().isoformat(timespec="seconds"),
                        "count": len(items), "items": items}
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        os.replace(temp, out)
    finally:
        temp.unlink(missing_ok=True)
    return out, len(items)
