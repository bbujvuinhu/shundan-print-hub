"""Independent product bar plus a labelled consignment. No OCR, network or printer."""
from types import SimpleNamespace
import pytest

from src import label_decision, three_lines, waybill_numbers
from src.document_source import LocalBook
from src.models import NUMBER_CONFLICT
from tests.test_label_decisions import read, tile, raster, text, bars, FIRST, SECOND, STOCK, document


def source(folder, style, lines, value=STOCK):
    if style == "vector":
        return document(folder, bars(FIRST) + bars(value, y=450) + lines)
    return raster(folder, tile(FIRST), tile(value), native=lines)


@pytest.mark.parametrize("style", ["vector", "image"])
@pytest.mark.parametrize("defer", [False, True])
def test_labeled_goods_code_is_not_a_second_shipment(tmp_path, style, defer, monkeypatch):
    lines = text("运单号：" + FIRST, y=150) + text("商品条码：" + STOCK, y=364)
    path = source(tmp_path, style, lines)
    r = read(path, defer)
    assert r.tracking_no == FIRST
    assert r.selected and not r.detail_warning, r.review_reasons
    waybill_numbers.check_originals([r])
    assert not r.detail_warning
    with LocalBook(path) as book:
        found = book.read(1, ocr=False)
        assert found.strong and found.tracking == FIRST
    monkeypatch.setattr(three_lines, "rendered_address", lambda *args: "")
    _, number, _, _, conflict, _ = three_lines.extract(r, SimpleNamespace(ocr=0, goods_warning=""))
    assert number == FIRST and not conflict


@pytest.mark.parametrize("main,other,value", [
    ("运单号：", "商品条码：", "1234567890129"),
    ("运单号：", "商品条码：", "0000000000000"),
    ("运单号：", "商品条码：", SECOND),
    ("运单号：", "快递单号：", STOCK),
    ("运单号：", "交易号：", STOCK),
    ("", "商品条码：", STOCK),
    ("运单号：", "", STOCK),
    ("运单号：", "别把运单写作商品条码：", STOCK),
])
def test_no_silent_release_with_incomplete_or_competing_roles(tmp_path, main, other, value):
    lines = text(main + FIRST, y=150) + text(other + value, y=530)
    r = read(source(tmp_path, "vector", lines, value))
    assert not r.selected and r.detail_warning == NUMBER_CONFLICT


def test_no_untrusted_text_or_extra_bar_can_adjudicate():
    lines = ("运单号：" + FIRST, "商品条码：" + STOCK)
    for options in ({}, {"runs": lines, "matrix":{SECOND}}, {"runs": lines, "weak":{SECOND}},
                    {"runs": lines, "current":STOCK}):
        choice = label_decision.decide(lines, [FIRST, STOCK], **options)
        assert choice.conflict and not choice.number
    assert label_decision.decide(lines, [FIRST, STOCK, SECOND], runs=lines).conflict


def test_off_page_caption_is_not_goods_evidence(tmp_path):
    # Raster fixture is 491 units tall. Text after the page cannot remove a warning.
    lines = text("运单号：" + FIRST, y=150) + text("商品条码：" + STOCK, y=530)
    r = read(source(tmp_path, "image", lines))
    assert not r.selected and r.detail_warning == NUMBER_CONFLICT
