"""Barcode checks during automatic product reads on a verified original."""
from collections import OrderedDict
from hashlib import sha256

import pytest

from src import detail_sheet, image_xps, mdparse, waybill_numbers
from src.models import NUMBER_CONFLICT
from src.ocr_engine import get_default_ocr_manager
from tests.test_number_guard038 import FIRST, SECOND, labels


def backfill(tmp_path, monkeypatch, codes, *, unavailable=False):
    manager = get_default_ocr_manager()
    monkeypatch.setattr(manager, "_cache", OrderedDict())
    monkeypatch.setattr(waybill_numbers, "_checks", OrderedDict())
    path = labels(tmp_path, codes)
    data = path.read_bytes()
    _, part, xml = mdparse.load_xps_pages_with_parts(data)[0]
    resources = image_xps.ImageResources(data)
    images = image_xps.extract_page_images_with_names(data, part, xml, resources)
    assert len(images) == 1
    decoded = []
    decode = image_xps.decode_barcodes_from_image_bytes

    def counted(*args, **kwargs):
        result = decode(*args, **kwargs)
        decoded.append(result)
        return result

    monkeypatch.setattr(image_xps, "decode_barcodes_from_image_bytes", counted)
    row, = mdparse.parse_file(path, enable_ocr=True, defer_ocr=True)
    digest = sha256(data).hexdigest()
    assert row.file_sha256 == digest
    if unavailable:
        assert len(decoded) == 2 and all(not codes for codes in decoded)
    else:
        assert len(decoded) == 1
    # Fill all slots with unrelated OCR crops, as in a long incoming batch.
    for i in range(manager._max_cache_size):
        manager.cache_put(("other", i, "crop"), True)
    assert manager.cache_get((digest, 1, "barcode_full")) is None
    replies = []
    monkeypatch.setattr(detail_sheet, "raster_lines", lambda _image: (replies, False))

    def resume(*, verified=digest, refresh=False):
        return detail_sheet.read(row, data, part, xml, resources, ocr=True, images=images,
                                 refresh=refresh, verified_digest=verified)

    return row, decoded, replies, resume


@pytest.mark.parametrize("other", [None, FIRST, "755-A02-01", SECOND, "001234567890123456"])
def test_ordinary_page_reuses_decision_after_eviction(tmp_path, monkeypatch, other):
    codes = [FIRST, other] if other else [FIRST]
    row, decoded, replies, resume = backfill(tmp_path, monkeypatch, codes)
    disputed = other in (SECOND, "001234567890123456")
    assert bool(row.detail_warning) == disputed
    row.review_reasons = [r for r in row.review_reasons if r != NUMBER_CONFLICT]
    replies.append("普通面单")
    assert not resume()
    assert bool(row.detail_warning) == disputed
    assert row.tracking_no == FIRST and len(decoded) == 1


@pytest.mark.parametrize("other", [None, SECOND])
def test_notice_needs_full_symbols_even_after_initial_check(tmp_path, monkeypatch, other):
    row, decoded, replies, resume = backfill(tmp_path, monkeypatch, [FIRST, other] if other else [FIRST])
    replies.append("内容超出打印项，已生成商品详单。")
    assert resume() and len(decoded) == 2
    assert row.detail["role"] == "main"
    assert bool(row.detail["valid"]) == (other is None)
    if other:
        assert row.detail_warning and not row.detail["number"]
    else:
        assert row.detail["number"] == FIRST


@pytest.mark.parametrize("change", ["rules", "page", "digest", "unknown", "refresh", "manual", "multiple"])
def test_missing_or_stale_decision_requires_full_check(tmp_path, monkeypatch, change):
    row, decoded, replies, resume = backfill(tmp_path, monkeypatch, [FIRST])
    kw = {}
    if change == "multiple":
        checks = waybill_numbers._checks
        key = row.file_sha256, row.page_index
        checks[key] = checks[key]._replace(single_complete=False)
    elif change == "rules":
        replacement = tuple(list(waybill_numbers.get_carrier_rules()))
        monkeypatch.setattr(waybill_numbers, "get_carrier_rules", lambda: replacement)
    elif change == "page":
        row.page_index = 2
    elif change == "digest":
        kw["verified"] = "0" * 64
    elif change == "unknown":
        waybill_numbers._checks.clear()
    elif change == "refresh":
        kw["refresh"] = True
    elif change == "manual":
        kw["verified"] = ""
    replies.append("普通面单")
    assert not resume(**kw)
    assert len(decoded) == 2


def test_clean_miss_and_decoder_failure_are_distinct(tmp_path, monkeypatch):
    import zxingcpp

    row, decoded, replies, resume = backfill(tmp_path, monkeypatch, [])
    assert decoded == [[]] and not resume() and len(decoded) == 1
    native = zxingcpp.read_barcodes

    def unavailable(*args, **kwargs):
        raise RuntimeError("decoder busy")

    monkeypatch.setattr(zxingcpp, "read_barcodes", unavailable)
    row, decoded, replies, resume = backfill(tmp_path, monkeypatch, [FIRST, SECOND], unavailable=True)
    assert (row.file_sha256, row.page_index) not in waybill_numbers._checks
    monkeypatch.setattr(zxingcpp, "read_barcodes", native)
    assert not resume() and len(decoded) == 3 and row.detail_warning


@pytest.mark.parametrize("when", ["goods", "print"])
def test_failed_scan_is_retried_while_crops_are_still_cached(tmp_path, monkeypatch, when):
    import zxingcpp

    manager = get_default_ocr_manager()
    monkeypatch.setattr(manager, "_cache", OrderedDict())
    monkeypatch.setattr(waybill_numbers, "_checks", OrderedDict())
    path = labels(tmp_path, [FIRST, SECOND])
    with monkeypatch.context() as blocked:
        def unavailable(*args, **kwargs):
            raise RuntimeError("decoder busy")
        blocked.setattr(zxingcpp, "read_barcodes", unavailable)
        row, = mdparse.parse_file(path, enable_ocr=True, defer_ocr=True)
    assert not row.tracking_no
    if when == "print":
        waybill_numbers.check_originals([row])
        assert row.detail_warning
        return
    data = path.read_bytes()
    _, part, xml = mdparse.load_xps_pages_with_parts(data)[0]
    resources = image_xps.ImageResources(data)
    images = image_xps.extract_page_images_with_names(data, part, xml, resources)
    monkeypatch.setattr(detail_sheet, "raster_lines", lambda _image: (["普通面单"], False))
    detail_sheet.read(row, data, part, xml, resources, ocr=True, images=images,
                      verified_digest=sha256(data).hexdigest())
    assert row.detail_warning
