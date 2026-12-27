"""A conflicting main number is not evidence that an ordinary detail page is on its way."""
from copy import deepcopy
from zipfile import ZipFile

from PySide6.QtWidgets import QApplication

from src import detail_links, detail_sheet, reader
from src.history_db import HistoryDB
from src.mdparse import DETAIL_NOTICE, parse_file
from src.print_settings import PrinterPrintSettings
from src.ui.dialogs import BatchPrintConfirmDialog
from src.ui.table_model import _format_product_cell
from tests.test_paired_pages import NUMBER, page


def conflict(tmp_path):
    rec = page(tmp_path, "main")
    assert rec.product_issue == DETAIL_NOTICE and not rec.detail_warning
    assert _format_product_cell(rec)[0] == "等待详单"
    original = tmp_path / "main.xps"
    with ZipFile(original) as z:
        xml = z.read("Documents/1/Pages/1.fpage")
    other = '<Glyphs OriginX="24" OriginY="590" FontRenderingEmSize="14" UnicodeString="运单号：YT0000000000703"/>'
    changed = tmp_path / "conflict.xps"
    with ZipFile(changed, "w") as z:
        z.writestr("Documents/1/Pages/1.fpage", xml.replace(b"</FixedPage>", other.encode()+b"</FixedPage>"))
    row, = parse_file(changed, enable_ocr=False)
    assert detail_sheet.BAD in row.review_reasons and row.tracking_no == NUMBER
    assert "核对主单号" in row.product_issue and "照常打印" not in row.goods_review
    assert not row.detail["valid"]
    return row


def test_disputed_number_blocks_auto_pairing_and_old_reassurance(tmp_path):
    rec = conflict(tmp_path)
    sheet = page(tmp_path, "sheet")
    with HistoryDB(tmp_path / "audit.sqlite") as db:
        reader.install(db)
        db.record_received_batch([rec, sheet])
        detail_links.reconcile(db)
        assert len(db.load_active_pages()) == 2 and not detail_links.members(db, rec.page_id)
    rec.product_issue = DETAIL_NOTICE  # old saved text must not be offered as guidance
    assert "核对主单号" in rec.goods_review
    assert _format_product_cell(rec) == ("详单关联冲突", 0, rec.detail_warning)
    assert rec.product_issue == DETAIL_NOTICE


def test_review_authorization_names_the_number_and_preserves_other_exclusions(tmp_path):
    app = QApplication.instance() or QApplication([])
    rec = conflict(tmp_path)
    blank = deepcopy(rec)
    blank.page_id = "blank"
    blank.tracking_no = ""
    blank.review_reasons = ["缺失运单号"]
    for rows in [[rec], [rec, blank]]:
        d = BatchPrintConfirmDialog(rows, "测试队列", PrinterPrintSettings())
        d.resize(790, 420)
        d.show()
        app.processEvents()
        try:
            assert not d.get_confirmed_records()
            control = d.chk_skip_detail if len(rows)>1 else d.chk_skip_review
            assert "核对主单号" in control.text() and control.isVisible()
            assert "缺单号" not in control.text()
            if len(rows)>1:
                d.chk_skip_review.click()
                d.chk_authorize_risk.click()
                assert d.get_confirmed_records() == [blank]
                d.chk_skip_review.click()
            control.click()
            assert not d.get_confirmed_records() and not d.chk_authorize_risk.isChecked()
            assert "核实主单号" in d.chk_authorize_risk.text()
            d.chk_authorize_risk.click()
            assert d.get_confirmed_records() == [rec]
            assert not d.btn_confirm.isDefault() and d.btn_cancel.isDefault()
            assert d.rect().contains(d.btn_confirm.mapTo(d,d.btn_confirm.rect().bottomRight()))
        finally:
            d.reject()
            d.deleteLater()
