"""Quantity holds must apply even after print-first and registration."""
from threading import Event

import pytest
from src import book,book_local,book_scan,shipped,quantity_audit,manifest
from src.history_db import HistoryDB
from tests.test_book038 import printed
from tests.test_queue015 import desk,click

BLUE="商品名称：雨衣 SKU：007-A 规格：蓝色 数量：2件"
RED="商品名称：雨衣 SKU：007-A 规格：红色 数量：3件"
GOOD=BLUE+"\n"+RED+"\n合计5件"


def old_postprint(w,sent):
    b,side,db=printed(w)
    blank,=book.snapshot(db)
    _,ver=book_local.source(db,blank)
    goods=[dict(name="雨衣",spec=col,sku="007-A",unit="件",qty=2,row=n+1)
           for n,col in enumerate(["蓝色","红色"])]
    assert book_local.write(db,blank,ver,goods,stop=Event())
    b.refresh()
    if sent:
        click(b.all)
        click(b.send)
    before,=book.snapshot(db)
    assert before["qty"]==4 and before["state"]==("已发" if sent else "待发")
    with db.batch_transaction() as c:
        c.execute("DROP TABLE quantity_check")
    quantity_audit.install(db)
    return before,db


@pytest.mark.parametrize("sent",[False,True])
def test_legacy_receipts_keep_package_exclude_conflicts_and_replace_together(desk,sent):
    before,db=old_postprint(desk,sent)
    frozen=manifest.load(db,before["run"])
    held,=book.snapshot(db)
    assert held["qty"]==0 and "旧单" in held["quantity_issue"] and not held["goods"]
    assert held["held_goods"]==before["goods"] and held["sent"]==before["sent"]
    assert not book_scan.eligible(held)
    check_reports(db,frozen,held,0)
    if sent:
        day=shipped.read_today(db)
        assert (day.packages,day.units)==(1,0)
    else:
        assert book_local.supplement(db,held,Event())=="保留"
        with pytest.raises(ValueError,match="旧单"):
            book.mark(desk.shipping,[held])
    _,ver=book_local.source(db,held,registered=sent)
    with pytest.raises(ValueError,match="整单"):
        book_local.correct(db,held,ver,0,["雨衣","红色","3","007-A","件"],registered=sent)
    with pytest.raises(ValueError):
        book_local.correct_all(db,held,ver,GOOD.replace("5件","4件"),registered=sent)
    assert book.snapshot(db)==[held]
    assert book_local.correct_all(db,held,ver,GOOD,registered=sent)
    with pytest.raises(ValueError):
        book_local.correct_all(db,held,ver,GOOD,registered=sent)
    with HistoryDB(db.db_path) as reopened:
        updated,=book.snapshot(reopened)
        assert [x["qty"] for x in updated["goods"]]==[2,3] and updated["qty"]==5
        assert not updated.get("quantity_issue")
        assert (updated["sent"],updated["revision"],updated["log"])==(held["sent"],held["revision"],held["log"])
        assert updated["changes"][-1][2]==before["goods"]
        check_reports(reopened,frozen,updated,5)
        assert manifest.load(reopened,updated["run"])==frozen
        assert reopened.count_completed_tasks()==len(desk.sent)==1
        if sent:
            d=shipped.read_today(reopened)
            assert (d.packages,d.units)==(1,5)

from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog,QMessageBox,QPushButton,QPlainTextEdit,QApplication
from tests.test_book038 import open_row

DIALOG_EXEC=QDialog.exec
BOX_EXEC=QMessageBox.exec


@pytest.mark.parametrize("sent",[False,True])
def test_old_book_actions_confirm_full_sheet_without_second_print(desk,monkeypatch,sent):
    before,db=old_postprint(desk,sent)
    b,s=desk.book,desk.side
    b.refresh()
    open_row(b)
    assert s.entry["quantity_issue"]
    action=s.edit_sent if sent else s.fix
    assert action.isVisible() and action.isEnabled() and not b.send.isEnabled()
    events=[]
    prompts=[]
    labels=[]
    def answer(box):
        prompts.append(box.text())
        assert box.defaultButton()==box.button(QMessageBox.No)
        target=box.button(QMessageBox.Yes if "rejected" in events else QMessageBox.No)
        assert target.text() in ("确认更正","取消")
        QTimer.singleShot(0,box,lambda:QTest.mouseClick(target,Qt.LeftButton))
        return BOX_EXEC(box)

    def exercise(dlg):
        assert dlg.windowTitle()=="核对旧单商品"
        edit=dlg.findChild(QPlainTextEdit)
        save=next(b for b in dlg.findChildren(QPushButton) if b.text()=="核对整单")
        def test_form():
            try:
                assert edit.toPlainText().count("2件")==2
                edit.setPlainText(GOOD.replace("5件","6件"))
                QTest.mouseClick(save,Qt.LeftButton)
                assert dlg.isVisible() and book.snapshot(db)[0]["qty"]==0
                events.append("invalid")
                from PySide6.QtWidgets import QLabel
                def texts():
                    return " ".join(item.text() for item in dlg.findChildren(QLabel))
                labels.append(texts())
                edit.setPlainText(GOOD)
                labels.append(texts())
                QTest.mouseClick(save,Qt.LeftButton)
                assert dlg.isVisible() and book.snapshot(db)[0]["qty"]==0
                events.append("rejected")
                QTest.mouseClick(save,Qt.LeftButton)
                assert not dlg.isVisible()
                events.append("saved")
            finally:
                if dlg.isVisible():dlg.reject()
        QTimer.singleShot(0,dlg,test_form)
        return DIALOG_EXEC(dlg)
    monkeypatch.setattr(QDialog,"exec",exercise)
    monkeypatch.setattr(QMessageBox,"exec",answer)
    click(action)
    QApplication.processEvents()
    assert events==["invalid","rejected","saved"]
    assert "合计有误" in labels[0] and "合计有误" not in labels[1]
    assert len(prompts)==2 and all("4 件" in p and "5 件" in p for p in prompts)
    updated,=book.snapshot(db)
    assert updated["qty"]==5 and updated["sent"]==before["sent"] and len(desk.sent)==1


def test_old_active_dialog_requires_explicit_approval(tmp_path,monkeypatch):
    from tests.test_legacy_quantity import existing
    from src.ui.dialogs import ManualOverrideDialog
    app=QApplication.instance() or QApplication([])
    path,_=existing(tmp_path)
    approve=[]
    def answer(box):
        assert box.windowTitle()=="核正旧单"
        assert box.button(QMessageBox.No)==box.defaultButton()
        if approve:QTimer.singleShot(0,box,lambda:QTest.mouseClick(box.button(QMessageBox.Yes),Qt.LeftButton))
        else:QTimer.singleShot(0,box,lambda:QTest.keyClick(box,Qt.Key_Return))
        return BOX_EXEC(box)
    monkeypatch.setattr(QMessageBox,"exec",answer)
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        dlg=ManualOverrideDialog(r,history_db=db)
        dlg.show()
        app.processEvents()
        assert "2双" in dlg.edt_product.toPlainText()
        dlg.edt_product.setPlainText(dlg.edt_product.toPlainText().replace("2双","3双")+"\n合计7双")
        QTest.mouseClick(dlg.btn_save,Qt.LeftButton)
        assert dlg.isVisible() and db.load_active_pages()[0].quantity_issue
        approve.append(True)
        QTest.mouseClick(dlg.btn_save,Qt.LeftButton)
        assert dlg.result()==QDialog.Accepted
        assert [x.quantity for x in db.load_active_pages()[0].items]==[4,3]
        assert not r.quantity_issue
        dlg.deleteLater()
        app.processEvents()

def check_reports(db,frozen,row,expected):
    from openpyxl import load_workbook
    live=manifest.current(db,frozen)
    assert live["units"]==expected
    for kind in ("book","manifest"):
        target=db.db_path.parent/f"{kind}-{expected}.xlsx"
        if kind=="book":book.export([row],target,"全簿")
        else:manifest.export(db,frozen,target)
        wb=load_workbook(target,read_only=True)
        try:
            table=wb["商品汇总" if kind=="book" else "备货汇总"]
            assert sum(values[5] or 0 for values in list(table.values)[1:])==expected
            if kind=="book":
                assert wb["发货明细"]["F2"].value==(expected or None)
                if not expected:assert "旧单" in wb["发货明细"]["M2"].value
            elif not expected:assert "旧单" in wb["未计入"]["F2"].value
        finally:wb.close()
