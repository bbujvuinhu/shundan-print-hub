"""Regression checks for ordinary XPS pages, independent of any particular OCR build."""
from zipfile import ZipFile

import pytest

from src import detail_sheet, ocr_engine
from src.image_xps import product_lines
from src.models import WaybillRecord
from src.reprocess import apply_manual_override
from tests.bench_cpu06 import fixture

FIRST = "商品名称：雨衣 SKU：001-A 规格：湖蓝 数量：2件"
SECOND = "商品名称：茶壶 SKU：03-B 规格：黑色 数量：3件"


def test_manual_rows_replace_stale_page_sku():
    rec = WaybillRecord(sku="03-B", file_sha256="1"*64, page_index=1)
    apply_manual_override(rec, {"product_info": FIRST+"\n"+SECOND})
    assert rec.sku == "001-A,03-B"
    assert [i.sku for i in rec.items] == ["001-A", "03-B"]
    apply_manual_override(rec, {"product_info": "商品名称：手套 数量：2件"})
    assert rec.items[0].name == "手套" and not rec.sku
    apply_manual_override(rec, {"items": [], "sku": "002-A"})
    assert rec.sku == "002-A"


@pytest.fixture
def compare(tmp_path, monkeypatch):
    path = fixture(tmp_path, 12, "整页位图", "两款")
    part = "Documents/1/Pages/1.fpage"
    with ZipFile(path) as archive:
        xml = archive.read(part)
    manager = ocr_engine.get_default_ocr_manager()

    def read(lines, local=(SECOND,), **kw):
        words = [ocr_engine.OcrTextItem(text, 20, y, 510, 27, score) for text, y, score in lines]
        result = ocr_engine.OcrRunResult(True, words, 600, 1000, engine_id="rapidocr")
        monkeypatch.setattr(manager, "recognize_pil", lambda *a, **kw: result)
        rec = WaybillRecord(product_source="局部识别", **kw)
        rec.items = product_lines(local, rec)[0]
        rec.sku = ",".join(i.sku for i in rec.items)
        rec.product_info = "; ".join(i.text for i in rec.items)
        detail_sheet.read(rec, path.read_bytes(), part, xml, None, ocr=True)
        return rec
    return read


def test_recover_missing_row_in_original_order(compare):
    rec = compare([(FIRST, 510, .995), (SECOND, 695, .998)])
    assert rec.sku == "001-A,03-B"
    assert [(i.name, i.specification, i.quantity, i.unit) for i in rec.items] == [
        ("雨衣", "湖蓝", 2, "件"), ("茶壶", "黑色", 3, "件")]
    assert not rec.goods_review and "雨衣" in rec.product_info



@pytest.mark.parametrize("fields", [
    {"manual_verified": True}, {"erp_product": "人工订单"}, {"batch_state": "submitted"},
    {"is_archived_reloaded": True}, {"product_issue": "商品识别失败，可重试"},
])
def test_only_amend_unprotected_local_rows(compare, fields):
    rec = compare([(FIRST, 510, .995), (SECOND, 695, .998)], **fields)
    assert rec.sku == "03-B" and len(rec.items) == 1


def test_never_guess_between_conflicting_names(compare):
    rec = compare([(SECOND.replace("茶壶", "茶杯"), 620, .999)])
    assert rec.items[0].name == "茶壶" and "品名冲突" in rec.goods_review


def test_footer_and_duplicate_are_not_an_extra_sale(compare):
    rec = compare([(SECOND, 601, .999), (FIRST, 900, .999)])
    assert len(rec.items) == 1 and not rec.goods_review
    rec = compare([(SECOND, 601, .999), (SECOND, 705, .999)])
    assert len(rec.items) == 1 and rec.goods_review


@pytest.mark.parametrize("changed", [
    FIRST.replace("001-A", "01-A"), FIRST.replace("2件", "7件"),
    FIRST.replace("2件", "2双"), FIRST.replace("湖蓝", "天蓝"),
])
def test_do_not_overwrite_contradictory_fields(compare, changed):
    rec = compare([(changed, 600, .999), (SECOND, 680, .997)], local=[FIRST, SECOND])
    assert rec.goods_review and rec.items[0].sku == "001-A" and rec.items[0].quantity == 2


def test_same_sku_multiple_specs_and_total(compare):
    other = FIRST.replace("湖蓝", "天蓝").replace("2件", "3件")
    rec = compare([(FIRST, 560, .998), (other, 640, .996), ("合计5件", 730, .99)], local=[other])
    assert [i.specification for i in rec.items] == ["湖蓝", "天蓝"]
    assert rec.sku == "001-A" and not rec.goods_review
    bad = compare([(FIRST, 560, .999), (other, 640, .999), ("合计8件", 731, .99)], local=[other])
    assert bad.goods_review and len(bad.items) == 1


def test_unconfirmed_extra_line_is_reviewed(compare):
    rec = compare([(FIRST, 520, .91), (SECOND, 699, .999)])
    assert len(rec.items) == 1 and rec.goods_review


def test_explicit_wrapped_sku_and_quantity():
    lines = ["商品名称：雨衣", "SKU：001 - A - 07 规格：湖蓝", "数量：2套", SECOND]
    items, _ = product_lines(lines, WaybillRecord())
    assert [(x.name, x.sku, x.specification, x.quantity, x.unit) for x in items] == [
        ("雨衣", "001-A-07", "湖蓝", 2, "套"), ("茶壶", "03-B", "黑色", 3, "件")]



@pytest.mark.parametrize("lines, counts, expected", [
    ([FIRST, FIRST.replace("湖蓝", "天蓝")], [4], [("001-A", "湖蓝", 2, "件"), ("001-A", "天蓝", 2, "件")]),
    ([FIRST, FIRST], [], []),
    ([FIRST, FIRST], [4], [("001-A", "湖蓝", 2, "件")]*2),
    ([FIRST, SECOND], [9], []),
    (["商品名称：雨衣", "SKU：001 - A - 07 规格：湖蓝", "数量：2套"], [], [("001-A-07", "湖蓝", 2, "套")]),
    ([FIRST, "手帕 × 2"], [], []),
    ([FIRST, "商品名称：扫码领券 数量：2件"], [], []),
])
def test_post_print_candidate_fields(monkeypatch, lines, counts, expected):
    from threading import Event
    from src import book_local, page_evidence
    rec = WaybillRecord(source_format="XPS")
    sheet = page_evidence.Sheet(600, 1000, "XPS", totals=counts)
    for i, text in enumerate(lines):
        sheet.add(text, (20, 500+i*60, 580, 530+i*60), .998, "CPU", role="商品/数量")
    received = []
    monkeypatch.setattr(book_local.runtime, "require_formal", lambda: None)
    monkeypatch.setattr(book_local, "source", lambda db, row: (rec, "v1"))
    monkeypatch.setattr(page_evidence, "inspect", lambda r: sheet)
    def save(db, row, version, goods, *, stop):
        received.extend((g["sku"], g["spec"], g["qty"], g.get("unit")) for g in goods)
        return True
    monkeypatch.setattr(book_local, "write", save)
    result = book_local.supplement(None, {"goods": []}, Event(), expected_version="v1")
    assert received == expected and result == ("已补" if expected else "待核")



def test_low_confidence_missing_item_stays_in_review(compare):
    rec = compare([(FIRST, 601, .73), (SECOND, 702, .998)])
    assert rec.goods_review and len(rec.items) == 1


def test_rejected_ads_and_footnotes_are_not_merchandise():
    fake = "商品名称：页脚推荐饮料 SKU：004-C 规格：大号 数量：2件"
    assert not product_lines([fake], WaybillRecord())[0]
    assert [x.name for x in product_lines([FIRST, fake], WaybillRecord())[0]] == ["雨衣"]


def test_manual_preserves_segmented_code():
    rec = WaybillRecord(file_sha256="2"*64, page_index=1)
    apply_manual_override(rec, {"product_info": "商品名称：手套\nSKU：00 - B - 01 规格：黑色\n数量：3双"})
    assert rec.sku == "00-B-01" and len(rec.items) == 1 and rec.items[0].unit == "双"



def test_raster_footer_after_promotion_and_local_result_match():
    from src.label_rows import candidates
    rows = [(FIRST, 630, 655, .995), (SECOND, 919, 943, .996)]
    items, issue = candidates(WaybillRecord(), rows, [], goods_only=True)
    assert not issue and [x.sku for x in items] == ["001-A"]
    assert not candidates(WaybillRecord(), rows[1:], [], goods_only=True)[0]


@pytest.mark.parametrize("with_text", [False, True])
def test_separator_is_not_text_but_sparse_strokes_still_get_ocr(monkeypatch, with_text):
    from io import BytesIO
    from PIL import Image, ImageDraw
    from src.image_xps import enrich_xps_page_with_roi_ocr
    im = Image.new("L", (920, 1480), 255)
    draw = ImageDraw.Draw(im)
    draw.rectangle((12, 12, 908, 1468), outline=0, width=3)
    for y in (862, 1260):
        draw.line((12, y, 908, y), fill=0, width=2)
    if with_text:
        draw.text((80, 914), "SKU: 007-A", fill=0)
    raw = BytesIO()
    im.save(raw, format="PNG")
    xml = (b'<FixedPage Width="400" Height="644" xmlns="http://schemas.microsoft.com/xps/2005/06">'
           b'<Path><Path.Fill><ImageBrush ImageSource="/Resources/test.png" '
           b'Viewport="0,0,400,644" ViewportUnits="Absolute"/></Path.Fill></Path></FixedPage>')
    attempts = []
    def recognize(image, **kwargs):
        attempts.append(image.size)
        return ocr_engine.OcrRunResult(True, [])
    monkeypatch.setattr(ocr_engine.get_default_ocr_manager(), "recognize_pil", recognize)
    rec = WaybillRecord(carrier="圆通", tracking_no="YT0000000861009", province="浙江")
    enrich_xps_page_with_roi_ocr(b"", "Documents/1/Pages/1.fpage", xml, rec,
        image_parts=[("Resources/test.png", raw.getvalue())], page_width=400, page_height=644)
    assert bool(attempts) == with_text and not rec.items
