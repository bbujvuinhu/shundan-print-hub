"""Two complete carrier numbers require an explicit decision before goods OCR."""
from io import BytesIO
from zipfile import ZipFile

from PIL import Image
import pytest
import zxingcpp

from src import image_xps, print_plan
from src.mdparse import parse_file
from src.ocr_engine import get_default_ocr_manager
from tests.bench_cpu06 import fixture

FIRST = "YT0000000001111"
SECOND = "YT0000000002222"


def labels(folder, pages):
    path = fixture(folder, 211, "整页位图", "测量")
    with ZipFile(path) as original:
        src = {name: original.read(name) for name in original.namelist()}
    with ZipFile(path, "w") as target:
        for name, payload in src.items():
            if name.endswith("goods.png"):
                im = Image.new("L", (900, 1200), 255)
                for i, text in enumerate(pages):
                    code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.Code128)
                    raw = zxingcpp.write_barcode_to_image(code, scale=3)
                    tile = Image.frombytes("L", (raw.shape[1], raw.shape[0]), bytes(raw))
                    im.paste(tile, (60, 60 + 280 * i))
                buf = BytesIO()
                im.save(buf, "PNG")
                payload = buf.getvalue()
            if name.endswith("1.fpage"):
                payload = payload.replace(b"0,0,600,1000", b"0,0,900,1200")
            target.writestr(name, payload)
    return path


@pytest.mark.parametrize("other,disputed", [
    (SECOND, True), (FIRST, False), ("755-A02-01", False), ("SKU12345678901", False),
    ("lh0000039750054", False), ("773456789012345", True), ("123456789012", True), ("001234567890123456", True),
])
def test_distinct_valid_numbers_on_first_read(tmp_path, monkeypatch, other, disputed):
    def forbid(*a, **k):
        raise AssertionError("number check started OCR")
    mgr = get_default_ocr_manager()
    for method in ("recognize_pil", "recognize_image_bytes"):
        monkeypatch.setattr(mgr, method, forbid)
    path = labels(tmp_path, [FIRST, other])
    calls = []
    decode = image_xps.decode_barcodes_from_image_bytes
    def counted(*args, **kw):
        found = decode(*args, **kw)
        calls.append(found)
        return found
    monkeypatch.setattr(image_xps, "decode_barcodes_from_image_bytes", counted)
    for enabled in (False, True):
        rec, = parse_file(path, enable_ocr=enabled, defer_ocr=enabled)
        assert rec.tracking_no == FIRST
        assert not rec.items and bool(rec.detail_warning) == disputed
        assert rec.needs_review == disputed
        if disputed:
            assert "核对主单号" in rec.detail_warning
            assert not rec.detail.get("valid")
        if enabled:
            assert rec.product_issue == "待补识别"
    assert len(calls) == 1
    assert {x[0] for x in calls[0]} >= {FIRST, other}


def test_image_noise_does_not_invent_an_owner(tmp_path):
    from src import detail_sheet, mdparse
    path = labels(tmp_path, [FIRST, "lh0000039750054"])
    rec, = parse_file(path)
    data = path.read_bytes()
    _, part, xml = mdparse.load_xps_pages_with_parts(data)[0]
    rec.product_issue = mdparse.DETAIL_NOTICE
    assert detail_sheet.read(rec, data, part, xml, image_xps.ImageResources(data))
    assert not rec.detail_warning and rec.detail["valid"] and rec.detail["number"] == FIRST
    assert "等待详单" in rec.goods_review
    assert not rec.items


def test_multipage_number_check_survives_restart_without_reusing_approval(tmp_path, formal_session, monkeypatch):
    from copy import deepcopy
    from dataclasses import replace
    from PySide6.QtWidgets import QApplication
    from src import reader, waybill_numbers
    from src.dispatch import ShippingDesk
    from src.history_db import HistoryDB
    from src.print_settings import PrinterPrintSettings
    from src.ui.dialogs import BatchPrintConfirmDialog

    app = QApplication.instance() or QApplication([])
    cfg = PrinterPrintSettings()
    separate = "YT0000000003333"
    with ZipFile(labels(tmp_path, [FIRST, SECOND])) as z:
        files = {name: z.read(name) for name in z.namelist()}
    with ZipFile(labels(tmp_path, [separate, "755-A02-01"])) as z:
        files["Documents/1/Resources/next.png"] = z.read("Documents/1/Resources/goods.png")
        files["Documents/1/Pages/2.fpage"] = z.read("Documents/1/Pages/1.fpage").replace(b"goods.png", b"next.png")
    doc = "Documents/1/FixedDocument.fdoc"
    files[doc] = files[doc].replace(b"</FixedDocument>", b'<PageContent Source="Pages/2.fpage"/></FixedDocument>')
    path = tmp_path / "multi.xps"
    with ZipFile(path, "w") as z:
        for name, payload in files.items():
            z.writestr(name, payload)
    first, second = parse_file(path)
    assert first.detail_warning and not second.detail_warning
    assert first.tracking_no == FIRST and second.tracking_no == separate
    # Reopen the same two original pages as stored before number checks existed.
    first.review_reasons = []
    first.needs_review = False
    store = tmp_path / "orders.sqlite"
    with HistoryDB(store) as db:
        ShippingDesk(db)
        reader.install(db)
        db.record_received_batch([first, second])
    monkeypatch.setattr(waybill_numbers, "_checks", waybill_numbers.OrderedDict())
    get_default_ocr_manager().clear_cache()
    decode = image_xps.decode_barcodes_from_image_bytes
    calls = []
    def observe(*a, **kw):
        calls.append(1)
        return decode(*a, **kw)
    monkeypatch.setattr(image_xps, "decode_barcodes_from_image_bytes", observe)
    with HistoryDB(store) as db:
        rows = db.load_active_pages()
        assert not any(r.detail_warning for r in rows)
        pages, _ = print_plan.capture(db, rows, "queue")
        assert [p.check_number for p in pages] == [True, False]
        assert len(calls) == 2
        assert not any(r.detail_warning for r in db.load_active_pages())
        def dialog():
            return BatchPrintConfirmDialog(rows, "合成队列", cfg)
        d = dialog()
        assert d.get_confirmed_records() == rows[1:]
        d.chk_skip_review.click()
        assert d.get_confirmed_records() == rows[1:] and "核实主单号" in d.chk_authorize_risk.text()
        d.chk_authorize_risk.click()
        assert d.get_confirmed_records() == rows
        d.reject()
        d = dialog()
        assert d.get_confirmed_records() == rows[1:] and not d.chk_authorize_risk.isChecked()
        d.reject()
        for route in ("home", "queue", "sync"):
            with pytest.raises(ValueError, match="主单号"):
                print_plan.approve(route, pages, rows, "合成队列", cfg, authorized=True)
        with pytest.raises(ValueError, match="主单号"):
            print_plan.approve("queue", pages, rows, "合成队列", cfg, authorized=True,
                               checked_numbers=(second.page_id,))
        plan = print_plan.approve("queue", pages, rows, "合成队列", cfg, authorized=True,
                                  checked_numbers=(first.page_id,))
        with pytest.raises(ValueError, match="主单号"):
            print_plan.reserve(db, deepcopy(rows), "合成队列", cfg,
                               replace(plan, checked_numbers=()), "XPS", "")
        assert not db.list_print_batches() and len(calls) == 2
        with path.open("ab") as f:
            f.write(b"after-preview")
        with pytest.raises(ValueError, match="原件变化"):
            print_plan.reserve(db, rows, "合成队列", cfg, plan, "XPS", "")
        assert not db.list_print_batches()
