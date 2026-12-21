"""仅在双重保护的 Qt 成品验收入口使用。"""
from time import monotonic
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from .. import runtime, isolated_guard


def wait(ms):
    loop=QEventLoop()
    QTimer.singleShot(ms,loop.quit)
    loop.exec()


def until(condition, timeout=15):
    end=monotonic()+timeout
    while not condition():
        assert monotonic()<end,"等待队列超时"
        wait(12)


def exercise(win,material,folder,order_first=False):
    assert isolated_guard.active() and not runtime.formal()
    folder=runtime.local(folder.absolute())
    if any((p/"data/history.sqlite").exists() for p in folder.parents):
        raise ValueError("请使用独立输出目录")
    folder.mkdir(parents=True,exist_ok=False)
    home=win.start_workbench()
    q=home.queue
    left=Qt.MouseButton.LeftButton
    def snap(name,view=win):
        assert view.grab().save(str(folder/(name+".png")))
    def tails():
        return [r.tail for r in q.lines]
    until(lambda:not home.projection and not home.dirty)
    if win.records:
        assert tails()==["3067","3075","3078","3062","3073"]
        snap("重启恢复")
        home.replay.click()
        until(lambda:len(home.lines)==7)
        assert tails()[-1]=="3079"
        return dict(restored=tails()[:-1],added=tails()[-1],total=7)
    snap("空台")
    QTest.mouseClick(home.empty_action,left)
    until(lambda:len(home.lines)>=4)
    snap("首批到达")
    until(lambda:len(home.lines)==6)
    snap("来单01")
    wait(95)
    snap("来单02")
    wait(150)
    snap("来单03")
    wait(390)
    snap("实时队列")
    assert tails()==["3062","3067","3073","3075","3078"]
    assert sum(x.quantity for x in home.selected())==10
    QTest.mouseClick(home.order,left)
    wait(45)
    snap("调序01")
    wait(80)
    snap("调序02")
    wait(240)
    snap("调序03")
    assert tails()==["3067","3078","3075","3062","3073"]
    q.focus(1)
    q.setFocus()
    QTest.keyClick(q,Qt.Key.Key_Down,Qt.KeyboardModifier.AltModifier)
    assert tails()[2]=="3078"
    wait(360)
    snap("微调")
    home.undo.click()
    assert tails()[1]=="3078"
    home.move(1,2)
    wait(390)
    home.alert.click()
    assert tails()==["3076"] and home.selected()[0].alone
    wait(110)
    snap("待核")
    home.alert.click()
    wait(100)
    info=[]
    def confirm():
        dlg=QApplication.activeModalWidget()
        if not dlg:return
        try:
            assert not dlg.get_confirmed_records()
            dlg.chk_authorize_risk.click()
            snap("仅面单预览",dlg)
            info.extend(r.tracking_no[-4:] for r in dlg.get_confirmed_records())
            dlg.btn_confirm.click()
        finally:
            if dlg.isVisible():dlg.reject()
    QTimer.singleShot(120,confirm)
    home.cta.click()
    assert info==tails() and not win.history_db.list_print_batches()
    assert "模拟打印 5 张" in home.hint.text()
    snap("模拟结果")
    return dict(printed=0,simulated=info,review=1,received=len(win.records),bursts=win.intake.bursts)
