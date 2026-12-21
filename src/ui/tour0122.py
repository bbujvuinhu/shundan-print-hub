"""Guarded acceptance of a fresh install, its restart and the narrow-screen exercise."""
import ctypes
import json
import sys
import traceback
from pathlib import Path

from PySide6.QtCore import Qt,QPoint,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QMenu,QFileDialog
from .. import isolated_guard,runtime
from ..window_capture import Capture
from ..reading import totals
from ..ocr_engine import get_default_ocr_manager
from .accept091 import wait,until
from .check_queue import selected_rows


def exercise(win,material,folder,order_first=False):
    if not isolated_guard.active() or runtime.formal() or not runtime.root() or win.recognition.key():
        raise PermissionError("仅限隔离试用")
    for p in (material,folder):
        runtime.local(p)
        if any((x/"data/history.sqlite").exists() for x in (p,*p.parents)):
            raise PermissionError()
    assert ctypes.windll.kernel32.SetProcessAffinityMask(ctypes.c_void_p(-1),5)
    errors=[]
    old=sys.excepthook
    sys.excepthook=lambda *e:errors.append("".join(traceback.format_exception(*e)))
    try:
        result=run(win,material,folder)
        assert not errors,errors
        return result
    finally:
        sys.excepthook=old


def run(w,material,folder):
    folder.mkdir(exist_ok=False)
    h=w.start_workbench()
    book=h.feedback.rounds
    mgr=get_default_ocr_manager()
    report=dict(printed=0,coordinates={},scale=w.devicePixelRatioF(),logical=[w.width(),w.height()])
    narrow=w.width()<1200
    def idle():
        wait(100)
        until(lambda:not w.intake.busy and not h.dirty and not h.projection and not book.pending
              and not w.async_jobs.recognition_depth() and not w.intake.link and not w.intake.relink_timer.isActive(),40)
        assert not w.intake.error
    def snap(title,view=w):
        wait(90)
        assert view.grab().save(str(folder/(title+".png")))
        report["coordinates"][title]=[view.width(),view.height(),round(view.width()*view.devicePixelRatioF()),round(view.height()*view.devicePixelRatioF())]
    def opened(x):
        until(lambda:not x.job and not getattr(x,"awaiting",""),35)
        assert x.page and not x.png.isNull(),x.why.text() if hasattr(x,"why") else x.msg.text()
    def order():
        return [x.tracking for x in h.selected()]
    idle()
    if w.records:
        expected=json.loads((material/"order.json").read_text("utf8"))
        assert [n for n in order() if n in expected]==expected and len(expected)==8 and len(selected_rows(h))==1
        assert not h.feedback.prompt.isVisible() and not h.reader and not h.quick
        snap("14-重启")
        h.held.click()
        x=h.quick
        opened(x)
        assert x.rec.tracking_no=="YT0000009006103" and not x.qty.text() and not x.name.text()
        snap("15-只剩缺明细",x)
        x.end.click()
        assert not w.history_db.list_print_batches()
        h.last_run.click()
        assert h.result.report==json.loads((material/"frozen.json").read_text("utf8"))
        snap("16-重开原清单")
        report.update(restart=expected,current=order(),no_chase=True,held=1,units=h.result.report["units"],ocr=mgr.detect_engine().call_count)
        return report

    movie=Capture(w,folder/"frames",(material/"record.sample").is_file())
    def tell(title,caption,ms=2000):
        movie.say(title,caption)
        movie.hold(ms)
    click=movie.click
    def focusable(window,controls):
        if not narrow:
            return
        targets=set(controls)
        clicks=0
        window.activateWindow()
        controls[0].setFocus()
        wait(80)
        while targets and clicks<80:
            widget=QApplication.focusWidget()
            assert widget and widget.window()==window
            if widget in targets:
                pos=widget.mapTo(window,widget.rect().center())
                assert window.rect().contains(pos) and widget.isVisible() and widget.isEnabled()
                targets.discard(widget)
            QTest.keyClick(widget,Qt.Key.Key_Tab)
            clicks+=1
        assert not targets,[i.objectName() for i in targets]
        report.setdefault("tab_steps",[]).append(clicks)
    tell("02   打开试用","左上角显示安全试用。这里使用离线合成单，不接收正式订单。",3300)
    snap("01-空台")
    tell("03   收单练习","在空台点「更多」，选「练习连续核对」。日常导入原件也能使用待核入口。")
    errors=[]
    def menu():
        pop=QApplication.activePopupWidget()
        try:
            assert isinstance(pop,QMenu)
            action=next(a for a in pop.actions() if "连续核对" in a.text())
            movie.hold(850)
            click(pop,pop.actionGeometry(action).center())
        except Exception:
            errors.append(traceback.format_exc())
            if pop: pop.hide()
    QTimer.singleShot(1150 if movie.record else 110,menu)
    click(h.tools)
    assert not errors,errors
    until(lambda:len(h.lines)==9,40)
    idle()
    report["before"]=totals(book.rows())
    assert len(selected_rows(h))==7 and len(order())==2,(report["before"],len(order()))
    tell("04   只看异常","早晚班共 9 张。2 张可先预览，7 包待核。点顶部「范围待核」。",3000)
    snap("02-当前范围")
    click(h.held)
    x=h.quick
    opened(x)
    assert x.view=="area" and not x.reveal.isChecked()
    assert x.rec.tracking_no=="YT0000009006101"
    focusable(x,[x.qty,x.name,x.spec,x.toggle,x.skip,x.end,x.more,x.reveal])
    x.qty.setFocus()
    tell("05   看原件","商品和规格已保留。对照右侧图形，手套是 4 件。真实单默认遮蔽，按需勾选显示原文。",3400)
    snap("03-疑点",x)
    click(x.toggle)
    tell("06   查全图","对照店铺和原批次。底部的满减广告不计入件数。再点「看疑点」返回。",3000)
    snap("04-整张",x)
    click(x.toggle)
    def fill(q,title,caption,first=False):
        opened(x)
        assert not x.qty.text() and x.name.text()
        tell(title,caption,2200)
        if not x.qty.hasFocus(): click(x.qty)
        QTest.keyClicks(x.qty,str(q))
        movie.hold(1050)
        assert x.save.isEnabled() and x.save.text()=="确认件数并继续"
        if first:
            snap("05-只补件数",x)
            focusable(x,[x.qty,x.save,x.skip,x.end])
        click(x.save)
        opened(x)
    fill(4,"07   补件数","只输入 4。核实后点「确认件数并继续」。回车不会代替确认。",True)
    assert x.rec.tracking_no=="YT0000009006102" and not x.qty.text()
    snap("06-自动下一张",x)
    fill(3,"08   自动下一张","已经切到米白帆布袋。看本张原件，输入 3 件，确认。")
    assert not x.name.text() and not x.save.isEnabled()
    tell("09   先跳过","这一张没有可靠品名。不能拿广告里的 99 或 20 当件数。点「跳过，留待核」。",3400)
    snap("07-证据不足",x)
    click(x.skip)
    opened(x)
    assert x.rec.shop_name=="云集店"
    tell("10   暂停核对","同为尾号 6101，这是另一家店的晚班单。点「就到这里，没时间」。",3000)
    click(x.end)
    idle()
    assert not x.isVisible() and len(order())==4 and not h.feedback.prompt.isVisible()
    snap("08-暂停")
    tell("11   续办","已确认两张，跳过的仍待核。再点顶部待核，回到刚才没办完的晚班单。",2400)
    click(h.held)
    opened(x)
    assert x.rec.tracking_no=="YT0000009016101"
    snap("09-续办",x)
    fill(2,"12   重新核对","核对完整运单和店铺。晚班的手套是 2 件，不沿用早班数量。")
    fill(7,"13   换店换量","这一张是帆布袋，规格米白。本页为 7 件。")
    fill(5,"14   核实后确认","大号收纳袋有 5 件。已确认的包自动回到可预览队列。")
    assert x.rec.tracking_no.endswith("3076")
    tell("15   回原单","这页有图，但本次初读没得到可靠明细。点「原单与补读」。",2400)
    click(x.more)
    y=h.reader
    opened(y)
    assert y.sim and not y.isModal()
    click(y.showcrop)
    snap("10-商品裁片",y)
    tell("16   离线补读","看清茶杯、白、2 件。这里只点「模拟补读」，没有外发或计费。",2700)
    click(y.cloud)
    until(lambda:not y.busy)
    assert y.read and y.read[2]
    snap("11-三项确认",y)
    tell("17   对照三项","这是商品、规格和件数三项候选。对照原件，确认三项，再退出。",2500)
    click(y.save)
    idle()
    opened(y)
    assert y.rec.items[0].quantity==2 and y.rec.product_source.startswith("演练模拟")
    click(y.end)
    idle()
    tell("18   分清同尾号","先看店铺、班次和完整单号。两张尾号 6101 的手套各有 4 件和 2 件。",3300)
    snap("12a-同尾号")
    original=order()
    click(h.order)
    idle()
    assert original!=order()
    tell("19   按商品排","相同商品移到一起。拖动可微调。点撤销可恢复来单顺序。",2600)
    snap("12b-调序")
    click(h.undo)
    idle()
    assert original==order()
    movie.hold(1100)
    click(h.order)
    idle()
    expected=order()
    report["after"]=totals(book.rows())
    assert len(expected)==8 and len(selected_rows(h))==1
    assert report["after"]["simulated"]==1 and not report["after"]["cloud"]
    assert "YT0000009006103" not in expected
    (material/"order.json").write_text(json.dumps(expected),"utf8")
    snap("12-正常单")
    tell("20   预览正常单","现在 8 张可预览，1 包仍拦截。核对选中范围，再点「预览模拟打印」。",3000)
    proof=[]
    def preview():
        dialog=QApplication.activeModalWidget()
        try:
            assert dialog.preview_table.rowCount()==8 and not dialog.btn_confirm.isEnabled()
            proof.extend(dialog.preview_table.item(i,2).text() for i in range(8))
            assert proof==expected
            tell("21   人工授权","核对原批、运单、商品、份数和纸型。未进发货批次的面单须另行勾选授权。",3300)
            click(dialog.chk_authorize_risk,QPoint(35,dialog.chk_authorize_risk.height()//2))
            snap("13-打印预览",dialog)
            focusable(dialog,[dialog.btn_cancel,dialog.chk_authorize_risk,dialog.btn_confirm])
            tell("22   模拟打印","核实顺序后点「模拟打印」。试用不会把任务送到设备，也不登记发货。",3400)
            click(dialog.btn_confirm)
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            if dialog and dialog.isVisible(): dialog.reject()
    QTimer.singleShot(1300 if movie.record else 125,preview)
    click(h.cta)
    assert not errors,errors
    assert proof==expected and not w.history_db.list_print_batches()
    assert "模拟打印 8 张" in h.hint.text(),h.hint.text()
    assert order()==expected and not w._tcp_receiver and not w.recognition.key()
    v=h.result
    r=v.report
    assert v.isVisible() and r["units"]==29 and r["sheets"]==8 and len(r["excluded"])==1,r
    assert [p["pid"] for p in r["pages"]]==[q.pid for q in h.selected()]
    sums={k:sum(g["qty"] for p in r["pages"] if p["wave"]==k for g in p["goods"]) for k in ("早班","晚班")}
    assert sums=={"早班":12,"晚班":17},sums
    report.update(waves=sums,units=29,missing=r["excluded"][0]["reason"],original=original)
    (material/"frozen.json").write_text(json.dumps(r,ensure_ascii=False,indent=2),"utf8")
    tell("23   备货 29 件","早班 12 件、晚班 17 件。清单按件数排列，跨店分列。模拟不登记发货。",3700)
    snap("13b-模拟结果")
    click(v.table.viewport(),v.table.visualItemRect(v.table.item(2,0)).center())
    tell("24   回查具体商品","右侧列出这款商品对应的出纸序号。点「查看原页」核对面单。",2400)
    click(v.inspect)
    until(lambda:not v.job)
    assert v.page,v.canvas.text()
    movie.hold(1200)
    click(v.focus_area)
    tell("25   对照票面","对照当前商品区和下方明细。返回明细仍停在同一款。",2800)
    snap("13c-回查原页")
    click(v.inspect)
    assert v.table.currentRow()==2
    click(v.packages)
    movie.hold(1500)
    click(v.missing)
    tell("26   没算哪张","缺明细的 6103 单独保留，不进入 29 件。正式提交结果不明也要先核实。",3400)
    snap("13d-未计原因")
    click(v.goods)
    tell("27   保存清单","导出脱敏工作簿，含汇总、逐页明细、未计原因和统计口径。演示自动选定保存位置。",2700)
    target=folder/"模拟备货.xlsx"
    choose=QFileDialog.getSaveFileName
    try:
        QFileDialog.getSaveFileName=lambda *_:(str(target),"")
        click(v.download)
        assert target.is_file(),v.note.text()
    finally:
        QFileDialog.getSaveFileName=choose
    movie.hold(1300)
    click(v.back)
    assert order()==expected
    click(h.last_run)
    assert v.report==r
    movie.hold(1100)
    click(v.back)
    click(h.last_run)
    assert v.report==r and not w.history_db.list_print_batches()
    tell("28   重开清单","重开仍是 29 件。正式使用时，结果不明先逐页核实。首打撤回也不能直接重发。",3850)
    snap("21-重开清单")
    report.update(order=expected,proof=proof,frames=movie.finish(),ocr=mgr.detect_engine().call_count)
    if narrow:
        assert all(v[2]<=1366 and v[3]<=680 for v in report["coordinates"].values()),report
    return report
