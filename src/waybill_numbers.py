"""Whole tracking symbols on one original page. No goods OCR or edits to the ledger."""
from collections import OrderedDict, defaultdict
from hashlib import sha256
from threading import Lock
from typing import NamedTuple
from .label_decision import canonical, decide, linear_format, linear_numbers, matrix_checks, tracking, visible_runs

from .carriers import get_carrier_rules
from .models import NUMBER_CONFLICT, UNCONFIRMED_CARRIERS


class _Decision(NamedTuple):
    rules: tuple
    conflict: bool
    single_complete: bool
    number_fingerprint: bytes = b""
    auxiliary: frozenset[bytes] = frozenset()


# Retain flags and a per-page comparison digest, never the symbols or image.
# Goods OCR may evict the decoder cache before a long batch is submitted.
_checks = OrderedDict()
_lock = Lock()


def _fingerprint(rec, number):
    return sha256(f"{rec.file_sha256}:{rec.page_index}:{number}".encode()).digest()


def _disputed(rec, decision):
    if decision.conflict:
        return True
    if not decision.number_fingerprint and not decision.auxiliary:
        return False
    mark = _fingerprint(rec, canonical(rec.tracking_no))
    if decision.number_fingerprint:
        return decision.number_fingerprint != mark
    return mark in decision.auxiliary


def _remember(rec, conflict, single_complete, failed, number="", excluded=()):
    mark = _fingerprint(rec, number) if number else b""
    other = frozenset(_fingerprint(rec, v) for v in excluded if v and not mark)
    rules = get_carrier_rules()
    if rec.file_sha256 and rec.page_index > 0:
        key = rec.file_sha256, rec.page_index
        with _lock:
            # A partial reread cannot revoke an observed conflict on these bytes.
            previous = _checks.get(key)
            if previous and previous.rules is rules and previous.conflict:
                conflict = True
            decision = _Decision(rules, conflict, single_complete, mark, other)
            if failed and not conflict:
                _checks.pop(key, None)
            else:
                _checks[key] = decision
                _checks.move_to_end(key)
                if len(_checks) > 2048:
                    _checks.popitem(last=False)
    else:
        decision = _Decision(rules, conflict, single_complete, mark, other)
    if _disputed(rec, decision):
        rec.add_review_reason(NUMBER_CONFLICT)


def check_ocr_fields(rec, labels, evidence):
    """A late disagreement must survive both the goods pass and a cached preflight."""
    from .label_decision import ocr_disagrees
    if not ocr_disagrees(labels, rec.tracking_no, evidence.symbols if evidence else ()):
        return False
    _remember(rec, True, False, False)
    return True


def reuse_decision(rec, verified_digest):
    """Restore the initial number warning for a verified automatic goods pass."""
    if not verified_digest or verified_digest != rec.file_sha256 or rec.page_index <= 0:
        return False
    with _lock:
        decision = _checks.get((verified_digest, rec.page_index))
    if not decision or not decision.single_complete or decision.rules is not get_carrier_rules():
        return False
    if _disputed(rec, decision):
        rec.add_review_reason(NUMBER_CONFLICT)
    return True


def _fill_number(rec, number, *, vector, replace_parent=""):
    from .carriers import select_best_tracking_from_barcodes
    from .models import apply_safety_review_policy
    if ((rec.tracking_no and canonical(rec.tracking_no) != replace_parent) or rec.manual_verified
            or rec.is_archived_reloaded or rec.batch_state != "pending"):
        return
    _, selected, carrier = select_best_tracking_from_barcodes([number])
    # Whole validated numeric symbols may be longer than the free-text patterns.
    if selected != number:
        carrier = "待确认"
    rec.tracking_no = number
    stale = {"缺失运单号", "无文字层且未识别到条码", "条码未匹配合法运单规则"}
    if carrier not in UNCONFIRMED_CARRIERS:
        rec.carrier = carrier
        stale.add("快递待确认/未知")
    rec.review_reasons = [reason for reason in rec.review_reasons if reason not in stale]
    if rec.remark in ("无文字层且未识别到条码", "快递待确认", ""):
        rec.remark = "矢量条码识别" if vector else "原件运单号"
    apply_safety_review_policy(rec, preserve_manual_selection=True)


class VectorEvidence(NamedTuple):
    symbols: list[str]
    checks: set[str]
    matching_pair: bool
    failed: bool


def vector_evidence(xml):
    """Compare complete Code 128 symbols. Weak reads can only prevent assignment."""
    from .vector_barcodes import scan
    direct = scan(xml)
    symbols = [number for raw in direct.confirmed if (number := tracking(raw, "Code128"))]
    checks = {number for raw in direct.uncertain if (number := tracking(raw, "Code128"))}
    return VectorEvidence(symbols, checks, direct.matching_pair, direct.failed)


class Evidence(NamedTuple):
    symbols: list[str]
    matching_pair: bool
    parent: str


def inspect_page(rec, data, part, xml, resources, images=None):
    """Check a stored page without editing its tracking fields."""
    return compare_page(rec, data, part, xml, resources, images).symbols


def compare_page(rec, data, part, xml, resources, images=None, *, fill_missing=False, page=None, initial=False):
    """Reuse the original barcode pass, before detail-sheet classification can exit."""
    from .image_xps import decode_barcodes_from_image_bytes, extract_page_images_with_names, markup_bytes, has_image_reference
    from .ocr_engine import get_default_ocr_manager
    pairs = []
    failures = []
    read = None
    markup = markup_bytes(xml)
    if has_image_reference(markup) or images:
        manager = get_default_ocr_manager()
        key = (rec.file_sha256, rec.page_index, "barcode_full") if rec.file_sha256 else None
        read = manager.cache_get(key) if key else None
        if read is None:
            if images is None:
                images = extract_page_images_with_names(data, part, xml, resources)
            pairs = [pair for _, raw in images for pair in decode_barcodes_from_image_bytes(raw, failures=failures)]
            read = {"texts": [v for v, _ in pairs], "formats": [fmt for _, fmt in pairs],
                    "single_complete": len(images) == 1 and not failures}
            if key and not failures:
                manager.cache_put(key, read)
        pairs = list(zip(read["texts"], read["formats"]))
    direct = vector_evidence(xml)
    symbols = linear_numbers(pairs) + direct.symbols
    if page is None and b"Glyphs" in markup:
        from .detail_sheet import visible_page
        page = visible_page(xml)
    choice = decide(page[3] if page else (), symbols, weak=direct.checks, matrix=matrix_checks(pairs),
                    runs=visible_runs(page), current=rec.tracking_no)
    if fill_missing and choice.number:
        _fill_number(rec, choice.number, vector=choice.number in direct.symbols,
                     replace_parent=choice.parent if initial else "")
    if fill_missing and choice.conflict and rec.remark == "无文字层且未识别到条码":
        rec.remark = NUMBER_CONFLICT
    failed = bool(failures) or direct.failed
    # Bind a unique symbol to the page. Changes to a manually selected number
    # must still be checked after the decoded-image cache has been evicted.
    excluded = choice.excluded | {canonical(v) for v, fmt in pairs if not linear_format(fmt) and len(v) <= 24}
    _remember(rec, choice.conflict, bool(read and read.get("single_complete")), failed, choice.number, excluded)
    paired = bool(choice.number in direct.symbols and direct.matching_pair and not failed and not rec.detail_warning)
    if choice.number and not choice.conflict:
        symbols = [n for n in symbols if n not in choice.excluded]
    return Evidence(symbols, paired, choice.parent)


def check_originals(records):
    """For older queues, resolve each unchecked XPS once, outside any DB lock."""
    from . import runtime, vault
    from .image_xps import ImageResources
    from .mdparse import load_xps_pages_with_parts
    groups = defaultdict(list)
    rules = get_carrier_rules()
    for rec in records:
        if rec.source_format.upper() == "RAW" and rec.raw_payload and rec.raw_lang in {"TSPL", "ZPL", "CPCL", "EPL"}:
            from .raw_parser import original_number_issue
            if original_number_issue(rec):
                rec.add_review_reason(NUMBER_CONFLICT)
            continue
        if rec.source_format.upper() != "XPS":
            continue
        with _lock:
            decision = _checks.get((rec.file_sha256, rec.page_index))
        if decision is None or decision.rules is not rules:
            groups[rec.source_path].append(rec)
        elif _disputed(rec, decision):
            rec.add_review_reason(NUMBER_CONFLICT)
    for path, group in groups.items():
        try:
            data = vault.read(runtime.local(path))
            digest = sha256(data).hexdigest()
            resources = ImageResources(data)
            pages = {i: (part, xml) for i, part, xml in load_xps_pages_with_parts(data)}
            for rec in group:
                if rec.file_sha256 != digest or rec.page_index not in pages:
                    raise ValueError("原件版本或页码不符")
                inspect_page(rec, data, *pages[rec.page_index], resources)
        except Exception as exc:
            raise ValueError("原件无法核对，请检查原文件和页码") from exc
