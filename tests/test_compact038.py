"""Small working area. Verify actual hit targets and saved quantities, without a device."""
import pytest
from PySide6.QtCore import QPoint
from src import book, shipped
from tests.test_book038 import printed, open_row, enter, reply_to_correction
from tests.test_queue015 import desk, click, wait


def reachable(w, widget):
    assert widget.isVisible() and widget.isEnabled()
    for point in (widget.rect().topLeft(), widget.rect().bottomRight()):
        assert w.rect().contains(widget.mapTo(w,point)), (widget.objectName(), widget.geometry())
    assert w.childAt(widget.mapTo(w,widget.rect().center())) is widget, widget.objectName()


def edit_visible(w,s):
    wait(70)
    assert s.qty_label.text()=="件数" and s.qty_label.buddy() is s.inputs[-1]
    assert s.qty_label.width() >= s.qty_label.fontMetrics().horizontalAdvance("件数")
    for field in [s.qty_label, *s.inputs, s.book_sku, s.book_unit, s.save]:
        reachable(w,field)
    assert s.inputs[-1].width() >= s.inputs[-1].fontMetrics().horizontalAdvance("9999")+8


@pytest.mark.parametrize("width,height", [(776,356), (876,456), (1092,540)])
def test_quantity_and_save_in_small_work_area(desk, monkeypatch, width, height):
    w = desk
    b, s, db = printed(w)
    w.resize(width, height)
    wait(120)
    assert w.width()<=width and w.height()<=height, (w.width(), w.height())
    open_row(b)
    click(s.fix)
    edit_visible(w,s)
    assert "先保存第一行" in s.message.text() and not s.add_goods.isVisible()
    enter(s,"B82","手套","大号",3,"双")
    open_row(b)
    click(s.fix)
    edit_visible(w,s)
    reachable(w,s.add_goods)
    click(s.add_goods)
    assert not s.inputs[-1].text()
    edit_visible(w,s)
    enter(s,"A26","毛巾","蓝色",2,"件")
    assert book.snapshot(db)[0]["qty"] == 5
    click(b.all)
    click(b.send)
    open_row(b)
    assert not s.fix.isVisible()
    click(s.edit_sent)
    edit_visible(w,s)
    reply_to_correction(monkeypatch)
    click(s.save)
    assert shipped.read_today(db).units==5 and len(w.sent)==1
    assert w.width()<=width and w.height()<=height

def test_confirmation_and_review_inside_tiny_window(desk):
    from src import detail_sheet, mdparse
    from src.ui.dialogs import BatchPrintConfirmDialog
    from tests.test_book016 import remove_dup
    from tests.test_queue015 import select, settle
    w = desk
    remove_dup(w)
    r = w.records[0]
    r.detail = {"role": "main", "valid": False}
    r.add_review_reason(detail_sheet.BAD)
    r.items = []
    r.product_issue = mdparse.DETAIL_NOTICE
    w.history_db.upsert_pages_batch(w.records)
    w.resize(776,356)
    wait(110)
    select(w,0)
    d = BatchPrintConfirmDialog([r], "隔离队列", w._get_current_print_settings(), parent=w)
    try:
        d.show()
        wait(70)
        assert d.width()<=w.width() and d.height()<=w.height()
        assert d.frameGeometry().width()<=800 and d.frameGeometry().height()<=400
        assert not d.get_confirmed_records()
        reachable(d,d.btn_cancel)
        reachable(d,d.chk_skip_review)
        click(d.chk_skip_review, QPoint(9, d.chk_skip_review.height()//2))
        reachable(d,d.chk_authorize_risk)
        click(d.chk_authorize_risk, QPoint(9, d.chk_authorize_risk.height()//2))
        assert d.get_confirmed_records()==[r]
        reachable(d,d.btn_confirm)
        click(d.btn_cancel)
    finally:
        d.reject()
    assert not w.sent
    click(w.btn_direct)
    settle(w)
    assert not w.sent and "详单关联待核 1 张" in w.side.hint.text()
    assert "已核对主单号" in w.side.proceed.text()
    assert w.frameGeometry().width()<=800 and w.frameGeometry().height()<=400
    reachable(w,w.side.proceed)
    reachable(w,w.side.collapse)
    click(w.side.collapse)
    assert not w.sent and r.selected
    click(w.btn_direct)
    settle(w)
    assert not w.sent and w.side.proceed.isEnabled()
    click(w.side.proceed)
    settle(w)
    assert len(w.sent)==1 and [x['pid'] for x in book.snapshot(w.history_db)]==[r.page_id]
