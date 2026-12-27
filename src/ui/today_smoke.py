"""隔离成品验收。通过两个界面查询当前试用库，绝不写入样例或发货记录。"""
from pathlib import Path
from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import QApplication,QDialog
from PySide6.QtTest import QTest
from .. import runtime,isolated_guard
from .shipped_dialog import TodayDialog


def exercise(win,output:Path):
    if runtime.formal() or not isolated_guard.active() or output.resolve().drive.upper()!="D:":
        raise PermissionError("只允许已隔离的 D 盘试用演练")
    output.mkdir(exist_ok=False)
    page=win.page_assistant
    QTest.mouseClick(win.nav_btn_assistant,Qt.MouseButton.LeftButton)
    QTest.qWait(50)
    before=page.db._conn.total_changes
    state=(page.current_id,len(page.conversation.turns),len(page.results))
    found=[]
    errors=[]
    def inspect():
        d=QApplication.activeModalWidget()
        try:
            assert isinstance(d,TodayDialog)
            s=d.snapshot
            assert s is not None and s.trial
            assert d.headline.text()==s.headline and s.date in d.scope.text()
            assert d.grab().save(str(output/("商品汇总.png" if not found else "发货登记.png")))
            if s.lines:
                assert d.kind.itemText(0)==f"商品汇总（{s.kind_count} 款）"
                assert d.rows.rowCount()==s.kind_count+int(s.has_placeholders)
                if s.kind_count:
                    (sku,name,spec,unit),_=s.goods_by_unit.most_common(1)[0]
                    expected=sum(not x.placeholder and (x.sku,x.product,x.spec,x.unit)==(sku,name,spec,unit)
                                 for x in s.lines)
                else:
                    expected=sum(x.placeholder for x in s.lines)
                d.table.setFocus()
                QTest.keyClick(d.table,Qt.Key.Key_Return)
                QTest.qWait(50)
                assert d.isVisible() and d.kind.currentIndex()==1 and d.rows.rowCount()>0
                assert d.rows.rowCount()==expected
                d.find.clear()
                QTest.qWait(90)
                d.table.setFocus()
                assert d.rows.rowCount()==len(s.lines)
                QTest.keyClick(d.table,Qt.Key.Key_End,Qt.KeyboardModifier.ControlModifier)
                QTest.qWait(80)
                assert d.table.currentIndex().row()==len(s.lines)-1
                assert d.table.viewport().rect().contains(d.table.visualRect(d.table.currentIndex()))
                assert not d.table.horizontalScrollBar().maximum(),(d.table.width(),d.table.viewport().width(),
                       d.table.horizontalHeader().length(),d.table.horizontalScrollBar().maximum(),
                       [d.table.columnWidth(i) for i in range(7)])
                assert d.grab().save(str(output/("追溯订单.png" if not found else "查询明细.png")))
            QTest.mouseClick(d.again,Qt.MouseButton.LeftButton)
            assert d.snapshot==s
            found.append(s)
        except Exception as exc:
            import traceback
            errors.append(traceback.format_exc())
        finally:
            if isinstance(d,QDialog):
                d.reject()
    for typed in (False,True):
        QTimer.singleShot(180,inspect)
        if typed:
            page.chat_input.setText("今天发了多少货？")
            QTest.keyClick(page.chat_input,Qt.Key.Key_Return)
        else:
            QTest.mouseClick(page.today_button,Qt.MouseButton.LeftButton)
        assert not errors,errors
        assert state==(page.current_id,len(page.conversation.turns),len(page.results))
    assert len(found)==2 and found[0]==found[1] and page.db._conn.total_changes==before
    s=found[0]
    return dict(headline=s.headline,date=s.date,scope=s.scope,orders=s.orders,packages=s.packages,
                goods=s.kind_count,batches=s.batches,units=s.units,warnings=len(s.warnings),
                button_and_enter_agree=True,writes=0,conversation_unchanged=True)
