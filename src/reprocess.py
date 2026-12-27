"""单页补识别与人工核正持久化服务。

提供：
1. reprocess_page(record, history_db, ...): 基于原件 (source_path, page_index) 重跑完整解析管线
   （XPS 文字层 + zxing-cpp 多角度条码 + 可选 OCR / RAW 重解析），保持不可变 page_id、orig_order
   与排序位不变，原地更新记录并写回 SQLite pages 与重复/待核状态；
2. apply_manual_override(record, overrides, history_db, ...): 支持人工核正 carrier / tracking_no /
   three_seg_code / product_info / items / order_remark，写回 SQLite 持久化并标记人工已核正，
   即时重算真实运单号重复校验与 needs_review / review_reasons / duplicate_kind。
"""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from .carriers import CarrierRule, is_valid_tracking_no
from .product_evidence import REPROCESS_CONFLICT, same_goods, sku_consistent, other_owner
from .history_db import DOCUMENT_TRACKING_CONFLICT, HistoryDB, check_record_duplicate_detail
from .image_xps import enrich_xps_page_with_roi_ocr, fallback_parse_image_xps_page
from .mdparse import (
    UnsupportedFormatError,
    extract_page_glyphs_and_size,
    load_xps_pages_with_parts,
    parse_page,
    parse_product_items,
    read_file_shared,
)
from .models import (
    DUPLICATE_KIND_NONE,
    UNCONFIRMED_CARRIERS,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
    ensure_record_page_id,
)

SUPPORTED_OVERRIDE_FIELDS = {
    "carrier",
    "tracking_no",
    "three_seg_code",
    "product_info",
    "items",
    "order_remark",
    "province",
    "city",
    "sku",
}

_STALE_AUTO_REVIEW_EXACT = {
    DOCUMENT_TRACKING_CONFLICT,
    "缺失运单号",
    "快递待确认/未知",
    "RAW未解析或无法提取单号",
    "条码未匹配合法运单规则",
    "重复运单号",
    "无文字层且未识别到条码",
}


def _strip_stale_review_reasons(reasons: Sequence[str], *, keep_unknown_batch: bool = True) -> list[str]:
    out: list[str] = []
    for r in reasons:
        s = (r or "").strip()
        if not s:
            continue
        if s in _STALE_AUTO_REVIEW_EXACT or s.startswith("重复（"):
            continue
        if not keep_unknown_batch and s == "上次打印中断状态未知":
            continue
        if s not in out:
            out.append(s)
    return out


def _recompute_duplicate_and_review(
    record: WaybillRecord,
    *,
    history_db: HistoryDB | None,
    existing_records: Sequence[WaybillRecord],
    preserve_selection: bool,
) -> None:
    pid = ensure_record_page_id(record)
    other_records = [r for r in existing_records if ensure_record_page_id(r) != pid]

    is_dup, occ_n, dup_info, dup_kind = check_record_duplicate_detail(
        record.tracking_no,
        existing_table_records=other_records,
        history_db=history_db,
        piece_index=record.piece_index,
        piece_total=record.piece_total,
    )
    record.is_duplicate = bool(is_dup)
    record.duplicate_count = int(occ_n)
    record.duplicate_info = dup_info if is_dup else (dup_info if record.is_multi_piece else "")
    record.duplicate_kind = dup_kind if is_dup else DUPLICATE_KIND_NONE

    # 清除旧的自动待核原因后再经统一安全策略重评
    record.review_reasons = _strip_stale_review_reasons(record.review_reasons)
    apply_safety_review_policy(record, preserve_manual_selection=preserve_selection)


def _persist_page_preserving_order(
    record: WaybillRecord,
    history_db: HistoryDB | None,
    *,
    manual_overrides: dict[str, Any] | None = None,
) -> None:
    if history_db is None:
        return
    pid = ensure_record_page_id(record)
    existing_row = history_db.get_page(pid)
    sort_order = float(existing_row["sort_order"]) if existing_row is not None else float(record.seq or record.orig_order or 0)
    is_active = bool(existing_row["is_active"]) if existing_row is not None else True
    history_db.upsert_page(
        record,
        sort_order=sort_order,
        is_active=is_active,
        manual_overrides=manual_overrides,
    )


def _parse_single_xps_page_full(
    xps_bytes: bytes,
    page_index: int,
    *,
    source_file: str,
    source_path: str,
    source_job: str,
    file_sha256: str = "",
    enable_ocr: bool,
    rules: Sequence[CarrierRule] | None,
) -> WaybillRecord:
    pages_with_parts = load_xps_pages_with_parts(xps_bytes)
    target = None
    for p_num, part_name, xml_bytes in pages_with_parts:
        if p_num == page_index:
            target = (p_num, part_name, xml_bytes)
            break
    if target is None:
        raise IndexError(f"原件中不存在第 {page_index} 页（共 {len(pages_with_parts)} 页）")

    p_num, part_name, xml_bytes = target
    glyphs, pw, ph = extract_page_glyphs_and_size(xml_bytes)

    if glyphs:
        rec = parse_page(
            glyphs,
            source_file=source_file,
            page_num=p_num,
            source_path=source_path,
            source_job=source_job,
            page_width=pw,
            page_height=ph,
            rules=rules,
        )
        rec.parse_method = "xps-text"
        rec.file_sha256 = file_sha256
        rec.source_hash = file_sha256
        # 仅在确实缺失运单号 / 快递 / 商品 / 省市时才触发图像/ROI OCR 补全，绝不往正常矢量单备注写入「未安装rapidocr」等噪声
        missing_core = (
            not rec.tracking_no
            or rec.carrier in UNCONFIRMED_CARRIERS
            or not rec.items
            or (enable_ocr and b"ImageBrush" in xml_bytes)
            or (not rec.province and not rec.city)
        )
        if missing_core:
            enrich_xps_page_with_roi_ocr(
                xps_bytes,
                part_name,
                xml_bytes,
                rec,
                glyphs=glyphs,
                page_width=pw,
                page_height=ph,
                file_sha256=file_sha256,
                enable_ocr=enable_ocr,
                rules=rules,
            )
        return rec

    img_rec = fallback_parse_image_xps_page(
        xps_bytes,
        part_name,
        xml_bytes,
        source_file=source_file,
        page_num=p_num,
        source_path=source_path,
        source_job=source_job,
        file_sha256=file_sha256,
        enable_ocr=enable_ocr,
        rules=rules,
    )
    if img_rec is not None:
        return img_rec

    empty_rec = WaybillRecord(
        source_file=source_file,
        source_path=source_path,
        source_job=source_job,
        page=p_num,
        page_index=p_num,
        carrier="待确认",
        remark="无文字层且未识别到条码",
        parse_method="xps-barcode",
    )
    empty_rec.add_review_reason("无文字层且未识别到条码")
    return empty_rec


def reprocess_page(
    record: WaybillRecord,
    history_db: HistoryDB | None = None,
    *,
    existing_records: Sequence[WaybillRecord] = (),
    enable_ocr: bool = False,
    rules: Sequence[CarrierRule] | None = None,
    preserve_selection: bool = False,
    expected_field_version: str | None = None,
) -> WaybillRecord:
    """基于原件 (source_path, page_index) 单页补识别，原地更新并返回 record。

    严格保持不可变 page_id、orig_order、seq 与 SQLite pages.sort_order 不变。
    """
    target = record
    record = deepcopy(record)
    orig_page_id = ensure_record_page_id(record)
    if record.batch_state != "pending" or record.is_archived_reloaded or record.print_status != "待打印":
        raise ValueError("仅允许补识别待打印面单")
    if history_db is not None:
        saved = history_db.get_page(orig_page_id)
        if saved is not None:
            if not history_db.pending_document_pages([orig_page_id]):
                raise ValueError("该面单已归档或正在处理")
            if expected_field_version is None:
                expected_field_version = saved["field_version"]
    orig_order = record.orig_order
    orig_seq = record.seq
    orig_file_sha = record.file_sha256 or record.source_hash
    orig_batch_state = record.batch_state
    orig_last_batch_id = record.last_batch_id
    orig_last_attempt_id = record.last_attempt_id
    orig_print_status = record.print_status
    orig_received_at = record.received_at
    orig_history_row_id = record.history_row_id
    orig_archived = record.is_archived_reloaded

    src_fmt = (record.source_format or "XPS").upper()
    page_idx = int(record.page_index or 0)
    src_path = Path(record.source_path) if record.source_path else None

    fresh: WaybillRecord | None = None
    if src_fmt == "RAW":
        from .raw_parser import parse_raw_bytes, read_tspl_goods

        raw_bytes = record.raw_payload
        if not raw_bytes and src_path is not None and src_path.is_file():
            all_raw = parse_raw_bytes(
                read_file_shared(src_path),
                source_file=record.source_file or src_path.name,
                source_path=str(src_path),
                source_job=record.source_job or src_path.stem,
                file_sha256=orig_file_sha,
            )
            if 1 <= page_idx <= len(all_raw):
                fresh = all_raw[page_idx - 1]
        elif raw_bytes:
            payload_with_hdr = (record.raw_init_header or b"") + raw_bytes
            parsed_raw = parse_raw_bytes(
                payload_with_hdr,
                source_file=record.source_file,
                source_path=record.source_path,
                source_job=record.source_job,
                file_sha256=orig_file_sha,
            )
            if parsed_raw:
                fresh = parsed_raw[0]
        if fresh is None:
            raise ValueError("RAW 单页补识别缺少有效原始指令或原件路径")
        read_tspl_goods(fresh,enable_ocr=enable_ocr and not (record.manual_verified or record.erp_product))
    else:
        if src_path is None or not src_path.is_file():
            raise FileNotFoundError(f"原件不存在，无法补识别: {record.source_path}")
        if page_idx <= 0:
            raise ValueError(f"无效页码 page_index={page_idx}")
        data = read_file_shared(src_path)
        if orig_file_sha and sha256(data).hexdigest() != orig_file_sha:
            raise ValueError("原件内容变化，请重新导入")
        try:
            fresh = _parse_single_xps_page_full(
                data,
                page_idx,
                source_file=record.source_file or src_path.name,
                source_path=str(src_path.resolve()),
                source_job=record.source_job or src_path.stem,
                file_sha256=orig_file_sha,
                enable_ocr=enable_ocr,
                rules=rules,
            )
        except UnsupportedFormatError as exc:
            raise ValueError(f"原件不是有效 XPS 文件: {exc}") from exc

    if src_fmt=="XPS":
        from .detail_sheet import read as read_detail
        from .image_xps import ImageResources
        if record.detail.get("pages"):
            raise ValueError("已关联商品详单，需重新识别时请先拆分")
        for i,part,xml in load_xps_pages_with_parts(data,only_page=page_idx):
            if i==page_idx:
                read_detail(fresh,data,part,xml,ImageResources(data),ocr=enable_ocr,refresh=True)
                if record.detail.get("blocked"): fresh.detail["blocked"]=True
                record.detail=fresh.detail
                break
    # 已核正字段（包括明确留空）及订单明细不可被整页重跑覆盖。
    keep_goods = record.manual_verified or record.erp_product or record.product_source == "订单表"
    if record.manual_verified:
        for key in ("carrier", "tracking_no", "province", "city", "three_seg_code"):
            setattr(fresh, key, getattr(record, key))
    if keep_goods or (record.items and not fresh.items):
        for key in ("items", "product_info", "sku", "order_remark", "product_source", "product_issue"):
            setattr(fresh, key, getattr(record, key))
    elif record.items and fresh.items:
        same = (same_goods(record.items, fresh.items)
                and sku_consistent(record.sku,record.items) and sku_consistent(fresh.sku,fresh.items))
        # A deferred import can append the pending image rows to its exact
        # text prefix. Never infer a partial import from the prefix alone.
        more = (len(fresh.items)>len(record.items) and not fresh.product_issue
                and sku_consistent(record.sku,record.items) and sku_consistent(fresh.sku,fresh.items))
        append = (more and record.items==fresh.items[:len(record.items)]
                  and (record.product_issue=="待补识别" or
                       (not record.product_issue and record.product_source=="面单文字"
                        and fresh.product_source=="文字与局部识别")))
        if (more and not append and enable_ocr and src_fmt=="XPS" and len(orig_file_sha)==64
                and record.product_source=="局部识别" and fresh.product_source in ("局部识别","局部与整页识别")
                and record.tracking_no and record.tracking_no==fresh.tracking_no
                and not fresh.needs_review and not record.detail.get("pages") and record.detail.get("role")!="sheet"
                and not other_owner(record,existing_records)):
            from .page_evidence import inspect
            from .reader import protected, restored_rows
            if not protected(record,recheck=True):
                try:
                    restored=restored_rows(record,inspect(record),fresh.items)
                except (OSError,RuntimeError,ValueError):
                    restored=[]
                if restored:
                    fresh.items=restored
                    fresh.product_info="、".join(i.text for i in restored)
                    fresh.sku=",".join(dict.fromkeys(i.sku for i in restored))
                    fresh.product_source="原件重核 · 本机整页补行"
                    append=True
        if not append:
            fresh.items, fresh.product_info, fresh.sku = record.items, record.product_info, record.sku
            fresh.product_source = record.product_source
            if not same:
                fresh.product_issue = (record.product_issue if record.goods_reason=="关联冲突"
                                       else REPROCESS_CONFLICT)
            elif record.goods_reason=="关联冲突":
                fresh.product_issue = record.product_issue
            elif record.product_issue==REPROCESS_CONFLICT:
                if (not fresh.product_issue and record.tracking_no and fresh.tracking_no==record.tracking_no
                        and not record.needs_review and not record.is_duplicate and not record.is_multi_piece
                        and not getattr(record,"_dispatch_issue","") and not record.last_attempt_id
                        and not record.last_batch_id and not record.detail.get("pages")
                        and not other_owner(record,existing_records) and len(orig_file_sha)==64
                        and all(i.name and type(i.quantity) is int and i.quantity>0 for i in record.items)):
                    fresh.product_source = "原件重核 · 商品一致"
                else:
                    fresh.product_issue = record.product_issue
    record.product_issue = fresh.product_issue
    record.product_source = fresh.product_source
    record.carrier = fresh.carrier
    record.tracking_no = fresh.tracking_no
    record.three_seg_code = fresh.three_seg_code
    record.province = fresh.province
    record.city = fresh.city
    record.transit_hub = fresh.transit_hub
    record.privacy_phone = fresh.privacy_phone
    record.recipient = fresh.recipient
    record.address = fresh.address
    record.product_info = fresh.product_info
    record.items = list(fresh.items)
    record.order_remark = fresh.order_remark
    record.sku = fresh.sku or record.sku
    record.print_time = fresh.print_time
    record.remark = fresh.remark
    record.parse_method = fresh.parse_method
    record.review_reasons = list(fresh.review_reasons)

    # 严格保持不可变身份、原序与打印批次元数据
    record.page_id = orig_page_id
    record.file_sha256 = orig_file_sha
    record.source_hash = orig_file_sha
    record.orig_order = orig_order
    record.seq = orig_seq
    record.batch_state = orig_batch_state
    record.last_batch_id = orig_last_batch_id
    record.last_attempt_id = orig_last_attempt_id
    record.print_status = orig_print_status
    record.received_at = orig_received_at
    record.history_row_id = orig_history_row_id
    record.is_archived_reloaded = orig_archived
    if not record.manual_verified:
        record.product_source = record.product_source or ("面单文字" if record.items else "")

    _recompute_duplicate_and_review(
        record,
        history_db=history_db,
        existing_records=existing_records,
        preserve_selection=preserve_selection,
    )

    with history_db.batch_transaction() if history_db is not None else nullcontext():
        if history_db is not None:
            if expected_field_version is not None:
                current = history_db.get_page(orig_page_id)
                if current is None or current["field_version"] != expected_field_version or not history_db.pending_document_pages([orig_page_id]):
                    raise ValueError("页字段或状态已变化，请重新补识别")
            if record.history_row_id <= 0 and is_valid_tracking_no(record.tracking_no):
                record.history_row_id = history_db.record_received(
                    tracking_no=record.tracking_no, carrier=record.carrier, source_file=record.source_file,
                    source_hash=record.file_sha256 or record.source_hash, page_index=record.page_index,
                    page_id=record.page_id, received_at=record.received_at or None,
                )
            if src_path and orig_file_sha and sha256(read_file_shared(src_path)).hexdigest() != orig_file_sha:
                raise ValueError("原件内容变化，请重新导入")
            _persist_page_preserving_order(record, history_db)
            from .detail_links import reconcile
            record._linked=reconcile(history_db,[record])
            record._committed_field_version = history_db.get_page(orig_page_id)["field_version"]
    vars(target).update(vars(record))
    return target


def _manual_products(record, text, require_quantity):
    """Validate every edited row before applying any of the dialog's fields."""
    from .label_rows import _SUMMARY, ambiguous, join_fields, summary_issue
    from .mdparse import _ITEM_UNITS

    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        for part in re.split("[;；]", line):
            if not part.strip():
                continue
            joined = join_fields([rows[-1][1], part] if rows else [part])
            if rows and len(joined) == 1:
                rows[-1] = (rows[-1][0], joined[0])
            else:
                rows.append((n, joined[-1]))
    if not rows:
        raise ValueError("商品明细第 1 行没有商品。若要留空，请清空整个商品框。")

    # The legacy service also accepts a list of names without quantities on a
    # blank record. The edit dialog always requires complete merchandise rows.
    names_only = (not require_quantity and not record.items
                  and all(re.fullmatch("[一-龥]{2,36}", s) for _, s in rows))
    count = re.compile(rf"(?:(?:数量|件数|qty)\s*[:：]?|[×x*]|[\s,，/])\s*[1-9]\d{{0,3}}\s*(?:{_ITEM_UNITS})?$"
                       rf"|[【\[]\s*[1-9]\d{{0,3}}\s*(?:{_ITEM_UNITS})\s*[】\]]$", re.I)
    items = []
    for pos, (n, line) in enumerate(rows):
        compact = "".join(line.split())
        if re.search(r"合计|总计|共计|小计|^共[:：]?\d", compact):
            if (not items or pos != len(rows)-1 or re.search(r"\d\s+\d", line)
                    or not _SUMMARY.fullmatch(compact) or summary_issue([line], items)):
                raise ValueError(f"商品明细第 {n} 行合计有误。请核对每款数量和单位，或删掉合计后再保存。")
            break
        parsed, remark = parse_product_items([line], tracking_no=record.tracking_no,
                                             three_seg_code=record.three_seg_code)
        item = parsed[0] if len(parsed) == 1 and not remark else None
        specs = re.findall(r"(规格|颜色分类|颜色|尺码|型号|款式)\s*[:：]", line)
        if (not item or not re.search("[一-龥a-zA-Z]", item.name)
                or re.search(rf"[:：?？\ufffd×*]|数量|件数|\d\s*(?:{_ITEM_UNITS})", item.name + " " + item.specification)
                or re.search(r"(?:SKU|货号|商家编码|款号|编码)\s*[:：#]", line, re.I) and not item.sku
                or specs and (not item.specification or len(specs) != len(set(specs)))
                or not names_only and (not count.search(line) or type(item.quantity) is not int
                                       or not 1 <= item.quantity <= 9999)):
            raise ValueError(f"商品明细第 {n} 行未读全。请每款一行，写明品名、数量和单位，备注请另填。")
        items.append(item)
    if ambiguous(items, []):
        n = next(rows[i-1][0] for i in range(2, len(items)+1) if ambiguous(items[:i], []))
        raise ValueError(f"商品明细第 {n} 行重复或货号冲突。请核对货号和规格，同款同规格只填一行。")
    return items


def apply_manual_override(
    record: WaybillRecord,
    overrides: Mapping[str, Any],
    history_db: HistoryDB | None = None,
    *,
    existing_records: Sequence[WaybillRecord] = (),
    preserve_selection: bool = False,
    require_quantity: bool = False,
) -> WaybillRecord:
    """人工核正单页字段并写回 SQLite 持久化，即时重算重复校验与待核状态。

    支持字段：carrier, tracking_no, three_seg_code, product_info, items, order_remark
    （以及可选 province, city, sku）。
    """
    if not isinstance(overrides, Mapping):
        raise TypeError("overrides 必须是映射类型")

    unknown = [k for k in overrides if k not in SUPPORTED_OVERRIDE_FIELDS]
    if unknown:
        raise ValueError(f"不支持的人工核正字段: {', '.join(unknown)}")

    target = record
    record = deepcopy(target)
    pid = ensure_record_page_id(record)
    if record.print_status != "待打印" or record.is_archived_reloaded or record.batch_state != "pending":
        raise ValueError("已打印、锁定或归档的面单不允许改写")
    if record.detail.get("pages") and overrides.get("tracking_no",record.tracking_no)!=record.tracking_no:
        raise ValueError("变更单号前请先在原件栏拆分详单")
    persisted_ov: dict[str, Any] = {}

    if "carrier" in overrides:
        val = str(overrides["carrier"] or "").strip()
        record.carrier = val
        persisted_ov["carrier"] = val

    if "tracking_no" in overrides:
        val = str(overrides["tracking_no"] or "").strip()
        record.tracking_no = val
        persisted_ov["tracking_no"] = val

    if "three_seg_code" in overrides:
        val = str(overrides["three_seg_code"] or "").strip()
        record.three_seg_code = val
        persisted_ov["three_seg_code"] = val

    if "province" in overrides:
        val = str(overrides["province"] or "").strip()
        record.province = val
        persisted_ov["province"] = val

    if "city" in overrides:
        val = str(overrides["city"] or "").strip()
        record.city = val
        persisted_ov["city"] = val

    if "sku" in overrides:
        val = str(overrides["sku"] or "").strip()
        record.sku = val
        persisted_ov["sku"] = val

    if "order_remark" in overrides:
        val = str(overrides["order_remark"] or "").strip()
        record.order_remark = val
        persisted_ov["order_remark"] = val

    if "items" in overrides:
        raw_items = overrides["items"] or []
        norm_items = [ProductItem.from_dict(it) for it in raw_items]
        record.items = norm_items
        persisted_ov["items"] = [it.to_dict() for it in norm_items]
        if "product_info" not in overrides:
            summary = "; ".join(it.text or it.name for it in norm_items if (it.text or it.name))
            record.product_info = summary
            persisted_ov["product_info"] = summary

    if "product_info" in overrides:
        raw = str(overrides["product_info"] or "")
        if record.quantity_issue:
            from .quantity_audit import check_product_text
            check_product_text(raw)
        val = raw.strip()
        record.product_info = val
        persisted_ov["product_info"] = val
        if "items" not in overrides:
            record.items = _manual_products(record, raw, require_quantity) if raw else []
            persisted_ov["items"] = [it.to_dict() for it in record.items]

    if "product_info" in overrides or "items" in overrides:
        record.quantity_issue = ""
        record.product_source = "人工核正"
        record.product_issue = "" if record.items else "人工留空"
        if "sku" not in overrides:
            # The dialog sends product_info, while the table editor sends items.
            # Both replace the full list, including clearing any previous SKU.
            record.sku = ",".join(dict.fromkeys(it.sku for it in record.items if it.sku))
            persisted_ov["sku"] = record.sku
    record.manual_verified = True
    persisted_ov["manual_verified"] = True

    _recompute_duplicate_and_review(
        record,
        history_db=history_db,
        existing_records=existing_records,
        preserve_selection=preserve_selection,
    )

    if history_db is not None:
        # 保留原有 manual_overrides 中其他字段并与本次合并，同时更新 pages 整行状态
        existing_row = history_db.get_page(pid)
        merged_ov: dict[str, Any] = {}
        if existing_row and existing_row.get("manual_overrides_json"):
            import json

            try:
                merged_ov = json.loads(existing_row["manual_overrides_json"])
            except ValueError:
                merged_ov = {}
        merged_ov.update(persisted_ov)
        # 同步将重算后的状态写入覆盖层，确保重启回读完全一致
        merged_ov["is_duplicate"] = record.is_duplicate
        merged_ov["duplicate_count"] = record.duplicate_count
        merged_ov["duplicate_info"] = record.duplicate_info
        merged_ov["duplicate_kind"] = record.duplicate_kind
        merged_ov["needs_review"] = record.needs_review
        merged_ov["review_reasons"] = list(record.review_reasons)

        with history_db.batch_transaction() as con:
            if con.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?", (pid,)).fetchone():
                raise ValueError("面单已入批，无法改写")
            current = history_db.get_page(pid)
            if con.execute("SELECT 1 FROM completed_tasks WHERE page_id=?", (pid,)).fetchone():
                raise ValueError("已完成的面单不能修改")
            if current and (not current["is_active"] or current["batch_state"] != "pending"
                            or not history_db._document_fields(current)
                            or not existing_row or current["field_version"] != existing_row["field_version"]):
                raise ValueError("该页已归档或正在处理")
            _persist_page_preserving_order(record, history_db, manual_overrides=merged_ov)
            if "items" in persisted_ov:
                from .quantity_audit import confirmed
                confirmed(con, pid)

    vars(target).update(vars(record))
    return target
