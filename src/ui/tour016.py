"""Double guarded demonstration of actual controls with synthetic originals. No desktop capture."""
from pathlib import Path
import ctypes
import json
import sys,traceback
from PySide6.QtCore import Qt,QPoint
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from .. import isolated_guard,runtime,book,arrange
from ..window_capture import Capture
from .accept091 import wait,until
from .tour015 import Events


def exercise(w,material,folder,order_first=False):
    if not isolated_guard.active() or runtime.formal() or w.recognition.key() or not (material/"book016.sample").is_file():
        raise PermissionError("仅限模拟新装副本")
    assert ctypes.windll.kernel32.SetProcessAffinityMask(ctypes.c_void_p(-1),5)
    assert w._tcp_receiver is None and w._harvester is None
    assert runtime.local(folder).drive=="D:" and not folder.exists()
    folder.mkdir()
    old=sys.excepthook
    errors=[]
    sys.excepthook=lambda *e:errors.append("".join(traceback.format_exception(*e)))
    events=Events(w)
    app=QApplication.instance()
    app.installEventFilter(events)
    try:
        data=run(w,material,folder)
        assert not errors,errors
        assert not w.history_db.list_print_batches()
        return dict(data,dialogs=events.dialogs,clicks=events.clicks,printed=0,errors=errors)
    finally:
        app.removeEventFilter(events)
        sys.excepthook=old


def run(w,material,folder):
    wait(160)
    p=w.book
    report=dict(scale=w.devicePixelRatioF(),size=[w.width(),w.height()],snapshots=[],affinity=5)
    assert w._get_current_print_settings().effective_paper_mm()==(76.,130.)
    def snap(name,widget=w):
        wait(105)
        assert widget.grab().save(str(folder/(name+".png")))
        assert w.width()<=report["size"][0] and w.height()<=report["size"][1]
        report["snapshots"].append(name)
    if w.records:
        saved=json.loads((material/"state.json").read_text("utf8"))
        assert saved["order"]==[r.page_id for r in w.records]
        assert not any(r.selected for r in w.records)
        assert saved["count"]==book.counts(book.snapshot(w.history_db))
        snap("21-重开工作台")
        w.nav_btn_ledger.click()
        p.quick[3].click()
        snap("22-重开发货簿")
        assert p.totals["printed"]==5 and p.totals["sent"]==1
        w.nav_btn_workbench.click()
        w.btn_proof.click()
        a=w.side.assistant
        a.options("练习 2")
        a.reset()
        a.learn.click()
        assert a.rule(a.rows())==saved["rule"] and "茶杯" in a.rule_text.toPlainText()
        snap("23-重开记忆")
        a.forget.click()
        assert not a.rule(a.rows())
        a.restore.click()
        assert a.rule(a.rows())==saved["rule"]
        return dict(report,replay=False,memory_restored=True,order=saved["order"],counts=dict(p.totals))
    movie=Capture(w,folder/"frames",(material/"record.sample").is_file())
    def say(name,text,ms=2200):
        movie.say(name,text)
        movie.hold(ms)
    def click(b,pos=None):
        movie.click(b,pos)
        wait(55)
    def enter(field,text):
        click(field)
        field.selectAll()
        for start in range(0,len(text),3):
            ev=QInputMethodEvent()
            ev.setCommitString(text[start:start+3])
            QApplication.sendEvent(field,ev)
            movie.hold(105)
        movie.hold(300)
    def save(name):
        assert p.last_export.is_file()
        (folder/name).write_bytes(p.last_export.read_bytes())
    def names(a):
        return [r.items[0].name+str(r.items[0].quantity) for r in a.rows()]
    say("02   顺单 0.16","试用从排单工作台开始。全片使用合成面单，不接单、不出纸，也不调用外部模型。",3350)
    click(w.demo)
    assert len(w.records)==9
    snap("01-排单工作台")
    say("03   试用 9 张","这里有一张原件没有商品明细。点「商品待补」，勾表头，再点「直接打印」。")
    click(w._status_pills["goods"])
    h=w.table_view.horizontalHeader()
    click(h.viewport(),QPoint(17,h.height()//2))
    assert len(w.proxy_model.visible_records())==1
    click(w.btn_direct)
    until(lambda:not w.side.print_flow.locked,30)
    assert getattr(w.records[4],"_trial","")
    snap("02-直打自动入簿")
    say("04   自动入簿","核验成功的原件自动进入发货簿。无需逐单归档，工作台保留原件用于补打。",3100)
    click(w.nav_btn_ledger)
    assert p.totals["printed"]==1 and p.totals["goods"]==0
    click(p.table.viewport(),p.table.visualRect(p.model.index(0,3)).center())
    snap("03-缺件仍计包")
    say("05   导出当前结果","这张首打计 1 包，未知件数留空。可以导出纯单号，或把全部筛选结果保存为 Excel。",2900)
    click(p.txt)
    save("单号.txt")
    click(p.excel)
    save("缺件首打.xlsx")
    movie.hold(1700)
    click(p.demo)
    click(p.quick[1])
    assert len(p.rows)==1 and p.totals["repeat"]==1
    click(p.table.viewport(),p.table.visualRect(p.model.index(0,3)).center())
    snap("04-昨日首打")
    click(p.excel)
    save("昨日首打.xlsx")
    say("06   昨天首打","茶杯 1 包 2 件，昨天首打，今天补打一次并发出。补打保留时间，不增加包数。",3600)
    movie.aim(p.axis)
    QTest.keyClick(p.axis,Qt.Key_Down)
    movie.hold(450)
    click(p.quick[0])
    click(p.table.viewport(),p.table.visualRect(p.model.index(0,3)).center())
    assert p.totals["sent"]==1 and p.totals["units"]==2
    snap("05-今日已发")
    say("07   今天发货","切到按发货时间查询。今天实际登记 1 包 2 件，正是昨天打印的那包。",3300)
    click(p.excel)
    save("今日发货.xlsx")
    movie.aim(p.axis)
    QTest.keyClick(p.axis,Qt.Key_Up)
    click(p.quick[3])
    snap("06-全部日期")
    click(p.excel)
    save("全部.xlsx")
    say("08   批量登记","导出不改变状态。按住 Shift 可多选，这里只演练登记两包。",2450)
    click(p.table.viewport(),p.table.visualRect(p.model.index(0,3)).center())
    QTest.mouseClick(p.table.viewport(),Qt.LeftButton,Qt.ShiftModifier,p.table.visualRect(p.model.index(1,3)).center())
    assert len(p.choice())==2
    click(p.send)
    assert p.totals["sent"]==3
    snap("07-批量登记")
    say("09   撤销发货登记","发现登记有误，重新选中这两包，点「撤销发货登记」。之前的事件仍可追溯。",3000)
    click(p.table.viewport(),p.table.visualRect(p.model.index(0,3)).center())
    QTest.mouseClick(p.table.viewport(),Qt.LeftButton,Qt.ShiftModifier,p.table.visualRect(p.model.index(1,3)).center())
    click(p.reverse)
    assert p.totals["sent"]==1
    snap("08-撤销登记")
    click(p.quick[4])
    assert p.custom.isVisible()
    snap("09-自定义日期")
    movie.hold(1450)
    click(w.nav_btn_workbench)
    click(w._status_pills["all"])
    click(w.btn_proof)
    a=w.side.assistant
    snap("10-顺单助手")
    say("10   顺单助手","在原工作台右侧对话。先问一句「今天哪些还没发」，数字来自本机发货簿。",2750)
    enter(a.line,"今天哪些单还没发")
    click(a.go)
    assert "首打待发 4 包" in a.messages.toPlainText(),a.messages.toPlainText()
    snap("11-查待发")
    movie.hold(2350)
    click(a.practice)
    assert len(a.rows())==5
    say("11   表格与口语","点「练习新批」再点「试表」。可换成自己的 CSV 或 XLSX，输入「按这个表先排，同款小件在前」。",2800)
    click(a.xlsx)
    until(lambda:not a.job,20)
    movie.hold(950)
    click(a.go)
    assert a.pending and a.diff.isVisible(),a.messages.toPlainText()
    snap("12-表格排序")
    assert a.diff.viewport().height()>=a.diff.rowHeight(0)*3
    say("12   看前后顺序","先看原顺序与调整后。顺序表覆盖 4 张，同款小件在前，未列入的马克杯保留。",3200)
    click(a.apply)
    assert names(a)==["浴巾2","帆布袋2","茶杯1","茶杯3","马克杯1"]
    report["table"]=names(a)
    say("13   接着改","继续说「茶杯挪到最前面，别动其他的」。沿用上一轮范围和顺序，明确的调整直接生效。",2350)
    enter(a.line,"茶杯挪到最前面，别动其他的")
    click(a.go)
    assert names(a)==["茶杯1","茶杯3","浴巾2","帆布袋2","马克杯1"]
    report["corrected"]=names(a)
    snap("13-接续改序")
    movie.hold(2450)
    click(a.learn)
    say("14   本机学习","本机学习默认开启，给茶杯加个别名，再点「记住此顺序」。只保存同店规则，不训练云模型。",2750)
    assert a.train.isChecked()
    enter(a.alias,"小杯=茶杯")
    click(a.record)
    assert a.rule(a.rows())["enabled"]
    snap("14-本机学习")
    movie.hold(2300)
    click(a.to_chat)
    assert a.currentWidget()==a.chat
    click(a.practice)
    assert len(a.rows())==6
    report["unseen"]=names(a)
    snap("15-下一批原序")
    say("15   下一批复用","这是另外 6 张新单，含一款新商品。输入「按我的习惯排」，再看新单怎么变化。",2750)
    enter(a.line,"按我的习惯排")
    click(a.go)
    assert names(a)==report["corrected"]+["收纳盒1"],a.messages.toPlainText()
    report["learned"]=names(a)
    snap("16-同店复用")
    movie.hold(2600)
    click(a.undo)
    assert names(a)==report["unseen"]
    say("16   按图片排","一次撤销恢复这批原序。点「试图」，用随包本地 OCR 读取 PNG，也支持 JPG。",2400)
    click(a.png)
    until(lambda:not a.job,60)
    assert a.ref and a.ref.get("engine")=="rapidocr_pack",a.messages.toPlainText()
    report["ocr"]=a.ref["text"]
    movie.hold(1150)
    click(a.go)
    assert a.pending
    snap("17-本机读图")
    click(a.apply)
    assert names(a)[0]=="帆布袋2"
    report["image"]=names(a)
    movie.hold(2150)
    click(a.settings)
    snap("18-授权设置")
    say("17   DeepSeek","正式模式可填会话密钥，选择模型、限额并授权。视觉另行确认。本次为离线演示，未联网。",4200)
    click(w.nav_btn_thermal)
    board=w.page_thermal
    canvas=board.canvas
    say("18   热敏画板","竖向 76 × 130 毫米，画笔、文字、橡皮与撤销都保留。旧稿等比居中，另存新文件。",2600)
    click(board.tool_buttons["pen"])
    board.stroke_width.setValue(2)
    curve=[(11,57),(29,77),(65,33)]
    pos=canvas.screen_point(*curve[0])
    movie.aim(canvas,pos)
    QTest.mousePress(canvas,Qt.LeftButton,pos=pos)
    movie.pressed=True
    for (x1,y1),(x2,y2) in zip(curve,curve[1:]):
        for j in range(1,17):
            q=canvas.screen_point(x1+(x2-x1)*j/16,y1+(y2-y1)*j/16)
            QTest.mouseMove(canvas,q)
            movie.cursor=canvas.mapTo(w,q)
            movie.hold(34)
    QTest.mouseRelease(canvas,Qt.LeftButton,pos=q)
    movie.pressed=False
    assert board.drawing.marks
    click(board.undo_button)
    click(board.redo_button)
    snap("19-热敏画板")
    board.save_to(folder/"画稿.shundan-label.json")
    click(board.print_button)
    until(lambda:board.preview and board.preview.raster)
    dlg=board.preview
    assert dlg.raster.image.size==(607,1039)
    snap("20-热敏预检",dlg)
    say("19   打印预检","203 DPI 预览为 607 × 1039 像素。可切换 PDF 分辨率，实际打印前仍需核对设备。",3350)
    movie.aim(dlg.dpi)
    QTest.keyClick(dlg.dpi,Qt.Key_Down)
    until(lambda:dlg.raster and dlg.raster.image.size==(898,1535))
    movie.hold(1300)
    click(dlg.close_button)
    click(w.nav_btn_workbench)
    click(w.side.collapse)
    say("20   继续排单","顺序与本店记忆保存在当前独立库。试用不接管现有版本，真机和外部模型另行核验。",3700)
    assert not w.recognition.key()
    state=dict(order=[r.page_id for r in w.records],count=dict(book.counts(book.snapshot(w.history_db))),rule=a.rule(a.rows()))
    (material/"state.json").write_text(json.dumps(state,ensure_ascii=False,indent=2),"utf8")
    return dict(report,frames=movie.finish(),**state)
