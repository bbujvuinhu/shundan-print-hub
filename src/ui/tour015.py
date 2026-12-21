"""Capture only this application window. No desktop, credentials or device access."""
from hashlib import sha256
from pathlib import Path
import ctypes
import json
import sys
import traceback

from PySide6.QtCore import Qt,QPoint,QObject,QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialog
from .. import isolated_guard, runtime, manifest
from ..window_capture import Capture
from .accept091 import wait,until
from .table_model import COL_TRACKING,COL_SELECT


class Events(QObject):
    def __init__(self,w):
        super().__init__(w)
        self.dialogs=[]
        self.clicks=0

    def eventFilter(self,o,e):
        if e.type()==QEvent.Show and isinstance(o,QDialog):
            self.dialogs.append(type(o).__name__)
        if e.type()==QEvent.MouseButtonRelease:
            self.clicks+=1
        return False


def exercise(w,material,folder,order_first=False):
    if not isolated_guard.active() or runtime.formal() or w.recognition.key():
        raise PermissionError("仅限离线试用副本")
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
        data=run(w,material,folder,events)
        assert not errors,errors
        assert not events.dialogs
        assert not w.history_db.list_print_batches()
        return dict(data,dialogs=events.dialogs,clicks=events.clicks,printed=0,errors=errors)
    finally:
        app.removeEventFilter(events)
        sys.excepthook=old


def run(w,material,folder,events):
    wait(100)
    s=w.side
    v=w.table_view
    assert w.page_stack.currentIndex()==0 and not w.on_home() and s.isHidden()
    assert w.cb_printer.currentText()=="QR-368BT"
    assert w._get_current_print_settings().effective_paper_mm()==(76.0,130.0)
    report=dict(scale=w.devicePixelRatioF(),logical=[w.width(),w.height()],controls={},affinity=5)
    def snap(name):
        wait(100)
        assert w.grab().save(str(folder/(name+".png")))
        report["controls"][name]=[w.width(),w.height()]
        assert not QApplication.activeModalWidget() and not w.on_home() and w.page_stack.currentIndex()==0
        assert w.width()<=report["logical"][0] and w.height()<=report["logical"][1]
        for b in (w.btn_goods,w.btn_remove,w.btn_direct,w.cb_printer,w.edt_search,s.collapse,s.read,s.save):
            if b.isVisible():
                assert w.rect().contains(b.mapTo(w,b.rect().bottomRight())),(name,b.text())
    if w.records:
        snap("17-restart")
        assert len(w.records)==5 and w.btn_undo.isVisible()
        assert not any(r.selected for r in w.records)
        expected=json.loads((material/"state.json").read_text("utf8"))
        assert [r.page_id for r in w.records]==expected["order"]
        assert manifest.load(w.history_db,expected["mixed"])["units"]==1
        assert sum(bool(getattr(r,"_trial","")) for r in w.records)==2
        w.btn_undo.click()
        assert len(w.records)==9
        snap("18-recovered")
        return dict(report,restored=9,replay=False)
    movie=Capture(w,folder/"frames",(material/"record.sample").is_file())
    def say(number,info,ms=1950):
        movie.say(number,info)
        movie.hold(ms)
    def click(b,p=None):
        movie.click(b,p)
        wait(45)
    def header():
        h=v.horizontalHeader()
        click(h.viewport(),QPoint(17,h.height()//2))
    def cell(i,col=COL_TRACKING):
        index=w.proxy_model.index(i,col)
        v.scrollTo(index)
        wait(60)
        rect=v.visualRect(index)
        pos=v._delegate.checkbox_rect(rect).center() if col==COL_SELECT else rect.center()
        click(v.viewport(),pos)
    def rendered():
        until(lambda:not s.busy,40)
        assert s.view.scene().items(),s.message.text()
        image=s.view.scene().items()[0].pixmap().toImage()
        return sha256(image.constBits()).hexdigest()
    def settle():
        until(lambda:not s.print_flow.locked,30)
        wait(90)
    def copy_export(name):
        assert s.last_export.is_file()
        (folder/(name+".xlsx")).write_bytes(s.last_export.read_bytes())
    say("02   安全演练","这是安装成品的试用窗口。全程使用合成面单，打印在设备前拦截，AI 使用模型替身。",3300)
    snap("00-empty")
    click(w.demo)
    assert len(w.records)==9 and not any(r.selected for r in w.records)
    snap("01-desk")
    say("03   排单工作台","一键放入 9 张。5 张普通，4 张复收。待补的商品不会挡住原件打印。",2950)
    click(w._status_pills["duplicate"])
    header()
    assert [r.duplicate_count for r in w.proxy_model.visible_records()]==[3,2,2,2]
    assert w.btn_direct.text()=="直接打印（4 张）" and s.isHidden()
    snap("02-four")
    say("04   全选重复单","表头全选只选筛选结果。×3 表示第三次出现。份数为 1 时，4 行就印 4 张。",3500)
    click(w.btn_remove)
    assert len(w.records)==5
    snap("03-removed")
    say("05   删除所选","4 张移出队列，5 张仍在。原件和历史保留。重开也能撤销删除。",2700)
    click(w.btn_undo)
    snap("04-undo")
    header()
    say("06   看完整原件","点蓝色运单号。勾选不变，原图直接在主窗口右侧展开。",1750)
    cell(0)
    first=rendered()
    snap("05-original")
    say("07   放大与平移","这张印了完整的虚构地址和演示号。点击加号或滚轮放大，按住拖动。",2300)
    click(s.more)
    click(s.more)
    area=s.view.viewport()
    p=area.rect().center()
    movie.aim(area,p)
    QTest.mousePress(area,Qt.LeftButton,pos=p)
    for i in range(1,13):
        q=p-QPoint(0,i*4)
        QTest.mouseMove(area,q)
        movie.cursor=area.mapTo(w,q)
        movie.hold(35)
    QTest.mouseRelease(area,Qt.LeftButton,pos=q)
    snap("06-zoom")
    movie.hold(1300)
    click(s.fit)
    cell(1)
    second=rendered()
    assert first!=second
    snap("07-masked")
    say("08   同尾换单","两张都以 8101 结尾。第二张原件自带星号，照原样显示和打印。",2600)
    cell(0)
    cell(1)
    assert rendered()==second
    click(s.collapse)
    assert s.isHidden() and w.proxy_model.status_filter=="duplicate" and v.hasFocus()
    assert all(r.selected for r in w.proxy_model.visible_records())
    say("09   直接打印","这次选择保留重复单，按所选原件直接打印。演练不发往设备。",2100)
    click(w.btn_direct)
    settle()
    assert hasattr(s.print_flow,"last_sim"),w.lbl_status_left.text()
    repeated=manifest.load(w.history_db,s.print_flow.last_sim)
    assert repeated["planned"]==4 and repeated["units"]==0
    assert not w.alert_banner.isVisible()
    snap("08-printed")
    say("10   留在本页","4 张模拟完成，备货数量没有增加。需要去重时，再全选重复行，点「按号留一」。",3100)
    header()
    click(w.btn_keep)
    assert len(w.records)==5
    click(w._status_pills["all"])
    say("11   调整页序","选中一行后按 Alt 加上方向键可上移，也可以拖动或使用排序规则。",1800)
    idx=w.proxy_model.index(2,1)
    click(v.viewport(),v.visualRect(idx).center())
    before=[r.page_id for r in w.records]
    QTest.keyClick(v,Qt.Key_Up,Qt.AltModifier)
    wait(120)
    order=[r.page_id for r in w.records]
    assert order==[before[0],before[2],before[1],*before[3:]]
    snap("09-reorder")
    movie.hold(1500)
    click(w.btn_goods)
    snap("10-goods")
    assert s.report["units"]==8
    say("12   批次商品","当前待打按店铺、商品、规格汇总。4 包 8 件，缺少明细的 1 张单独列出。",2900)
    movie.aim(s.waves)
    QTest.keyClick(s.waves,Qt.Key_Down)
    wait(100)
    assert s.report["units"]==4
    snap("11-wave")
    movie.hold(1300)
    QTest.keyClick(s.waves,Qt.Key_Home)
    wait(150)
    say("13   补漏授权","默认留在本机。演练使用模型替身，正式授权仅发送能安全分离的商品行。",2750)
    click(s.grant,QPoint(10,s.grant.height()//2))
    click(s.read)
    until(lambda:not s.ai.job,45)
    assert s.report["units"]==10,s.note.text()
    snap("12-ai")
    say("14   补上漏项","茶杯补回 2 件。没有模型、超时或看不清时保留原值，仍可打印。",2400)
    click(s.export)
    copy_export("current")
    movie.hold(1650)
    i=next(i for i,ids in enumerate(s.refs) if ids==[order[-1]])
    click(s.list.viewport(),s.list.visualItemRect(s.list.item(i,1)).center())
    rendered()
    click(s.fix)
    assert s.edit_box.isVisible()
    assert v.current_page_id()==order[4]
    snap("13-edit")
    say("15   按原单改商品","点商品查原单，核实后可修改品名、规格和件数。演练将规格写成白色。",2650)
    s.inputs[1].setText("白色")
    click(s.save)
    assert w.records[4].items[0].specification=="白色",s.message.text()
    movie.hold(1200)
    click(s.collapse)
    cell(0,COL_SELECT)
    say("16   普通单","只勾选这一张，点直接打印。首打无需再打开预检。",2100)
    click(w.btn_direct)
    settle()
    wait(700)
    assert getattr(w.records[0],"_trial",""),w.lbl_status_left.text()
    cell(0,COL_SELECT)
    cell(2,COL_SELECT)
    click(w.btn_direct)
    settle()
    assert s.proceed.isVisible(),w.lbl_status_left.text()
    snap("14-reprint")
    assert not w.btn_direct.isEnabled(),(s.hint.text(),w.lbl_status_left.text())
    say("17   补打和首打","已打和普通单混选时，右侧显示每页归属。核对原批后，在这里一次确认。",3300)
    click(s.proceed)
    settle()
    mixed=s.print_flow.last_sim
    assert manifest.load(w.history_db,mixed)["units"]==1
    click(w.btn_goods)
    movie.aim(s.waves)
    index=s.waves.findData("run:"+mixed)
    for i in range(index):
        QTest.keyClick(s.waves,Qt.Key_Down)
        movie.hold(280)
    assert s.report["run"]==mixed
    snap("15-history")
    say("18   印后查批次","从下拉框选择历史批次。两张里有一张补打，只有首打的 1 件进入本次备货。",3150)
    click(s.export)
    copy_export("history")
    click(s.collapse)
    snap("16-end")
    say("19   继续排单","全程停留在排单工作台。模拟打印与备货都不会登记实际发货。",2800)
    (material/"state.json").write_text(json.dumps(dict(order=order,mixed=mixed)),"utf8")
    return dict(report,order=order,mixed=mixed,raw=[first,second],frames=movie.finish(),
                repeated=repeated["planned"],model="替身",units=10,history_units=1)
