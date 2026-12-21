"""Isolated real control tour. Only synthetic data in a new trial copy."""
import ctypes
from pathlib import Path
import json,sys,traceback
from PySide6.QtCore import QMimeData,QUrl,QPointF,QTimer,QPoint,Qt
from PySide6.QtGui import QDropEvent,QDragEnterEvent,QContextMenuEvent,QPainter,QInputMethodEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from .accept091 import wait,until
from .tour015 import Events
from .table_model import COL_SELECT,COL_TRACKING
from ..window_capture import Capture
from .. import runtime,isolated_guard,manifest


def exercise(w,material,folder,order_first=False):
    if not isolated_guard.active() or runtime.formal() or w.recognition.key() or not (material/"reading017.sample").is_file():
        raise PermissionError("仅限空白隔离副本")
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
        assert not w.history_db.list_print_batches() and not w.recognition.meter.status()[1]
        assert not events.dialogs,events.dialogs
        return dict(data,dialogs=events.dialogs,clicks=events.clicks,printed=0,errors=errors,paid=0)
    finally:
        app.removeEventFilter(events)
        sys.excepthook=old


def run(w,material,folder):
    wait(140)
    v,s,r=w.table_view,w.side,w.reader
    app=QApplication.instance()
    report=dict(scale=w.devicePixelRatioF(),size=[w.width(),w.height()],screen=[w.screen().size().width(),w.screen().size().height()],
                snapshots=[],results={},affinity=5,menus={})
    assert w._get_current_print_settings().effective_paper_mm()==(76.,130.)
    def snap(name,menu=None):
        wait(75)
        p=w.grab()
        if menu:
            pos=w.mapFromGlobal(menu.mapToGlobal(QPoint()))
            report["menus"][name]=[pos.x(),pos.y(),menu.width(),menu.height()]
            painter=QPainter(p)
            painter.drawPixmap(pos,menu.grab())
            painter.end()
        assert p.save(str(folder/(name+".png")))
        assert w.width()<=report["size"][0] and w.height()<=report["size"][1],(w.size(),name)
        report["snapshots"].append(name)
    def saved():
        return w.history_db.load_active_pages()[4]
    movie=Capture(w,folder/"frames",(material/"record.sample").is_file())
    def say(title,text,ms=1850):
        movie.say(title,text)
        movie.hold(ms)
    def click(btn,pos=None):
        movie.click(btn,pos)
        wait(40)
    def choose(i):
        idx=w.proxy_model.index(i,COL_SELECT)
        v.scrollTo(idx)
        wait(60)
        click(v.viewport(),v._delegate.checkbox_rect(v.visualRect(idx)).center())
    def finish(key):
        until(lambda:not r.job,45)
        wait(100)
        report["results"][key]=[dict(tail=x.tail,changed=x.changed,issue=x.reason,method=x.method,lines=x.evidence,technical=x.technical) for x in r.results]
        assert not any(x.failed for x in r.results)
        return r.results
    def menu(key,count,at=None,hidden=0,record=True):
        received=[]
        def handle():
            m=app.activePopupWidget()
            if not m:return
            act=m.actions()[0]
            received.append((act.text(),act.isEnabled(),[x.text() for x in m.actions()]))
            try:
                if record:snap(key,m)
                movie.hold(710)
                if not act.isEnabled():m.close()
                else:
                    pos=m.actionGeometry(act).center()
                    movie.cursor=movie.offset(w)+w.mapFromGlobal(m.mapToGlobal(pos))
                    movie.hold(350)
                    QTest.mouseClick(m,Qt.LeftButton,pos=pos)
            finally:m.close()
        if at is None:
            movie.aim(w.btn_more)
            QTimer.singleShot(100,handle)
            QTest.mouseClick(w.btn_more,Qt.LeftButton)
        else:
            idx=w.proxy_model.index(at,COL_TRACKING)
            v.scrollTo(idx)
            wait(70)
            pos=v.visualRect(idx).center()
            movie.aim(v.viewport(),pos)
            QTest.mouseClick(v.viewport(),Qt.RightButton,pos=pos)
            QTimer.singleShot(100,handle)
            app.sendEvent(v.viewport(),QContextMenuEvent(QContextMenuEvent.Mouse,pos,v.viewport().mapToGlobal(pos)))
        assert received and received[0][0]==(f"AI 读写\t第 {at+1} 行 · {w.records[at].tracking_no[-4:]}" if at is not None else f"AI 读写 · 读取勾选（{count} 张）"),received
        assert received[0][1]==bool(count)
        if hidden:assert f"筛选隐藏 {hidden} 张 · 不参与阅读" in received[0][2]
        if count:
            if key in ("03-右键目标","07-更多批量"):
                assert r.job
                snap(key+"-正在识别")
            result=finish(key)
            assert len(result)==count
            return result
    if w.records:
        assert len(w.records)==9 and not any(x.selected for x in w.records)
        state=json.loads((material/"state.json").read_text("utf8"))
        assert [x.page_id for x in w.records]==state["ids"]
        assert saved().items[0].sku=="00072" and saved().items[0].quantity==2
        assert getattr(w.records[4],"_trial","")
        snap("19-独立重开")
        w.nav_btn_ledger.click()
        assert w.book.totals["printed"]==1 and w.book.totals["sent"]==0
        snap("20-演练簿")
        assert manifest.load(w.history_db,state["run"])["units"]==2
        w.nav_btn_workbench.click()
        say("08   本机学习","重新打开后，在顺单助手里点「本机学习」。默认勾选，随时可关。",2450)
        click(w.btn_proof)
        b=s.assistant
        click(b.learn)
        assert b.train.isChecked() and not b.authorize.isChecked()
        snap("21-默认勾选")
        movie.hold(1700)
        click(b.to_chat)
        say("09   确认商品","点「练习新批」。右键读白釉茶杯，助手会直接回复本单结果。",2450)
        click(b.practice)
        assert len(w.records)==14
        first,=menu("22-本店新批",1,10)
        assert not first.changed and "白釉" in b.messages.toPlainText()
        snap("23-原值回复")
        movie.hold(1650)
        say("10   核对后记住","点「识别详情」，看清原件再点「确认记忆」。只记同店同款，件数按本单。",2450)
        click(r.detail)
        until(lambda:not s.busy,35)
        assert s.view.scene().items() and r.remember.isVisible()
        click(r.remember)
        assert r.remember.text()=="撤回记忆"
        snap("24-确认记忆")
        movie.hold(1720)
        click(s.collapse)
        say("11   同店复用","再练习一批。上次是 3 件，这张只有 1 件。看「AI 状态」和助手回复。",2400)
        click(w.btn_proof)
        click(b.practice)
        assert len(w.records)==20
        other,=menu("25-同店复用",1,18)
        assert other.memory and not other.changed and "1 件" in b.messages.toPlainText()
        assert w.records[10].items[0].quantity==3 and w.records[18].items[0].quantity==1
        snap("26-命中记忆")
        movie.hold(1900)
        say("12   撤回记忆","识别详情能查到先前确认的商品。点「撤回记忆」停止以后复用，这张单不变。",2400)
        click(r.detail)
        until(lambda:not s.busy,35)
        assert r.remember.text()=="撤回记忆"
        snap("27-记忆来路")
        movie.hold(1750)
        click(r.remember)
        assert "已撤回" in w.lbl_status_left.text() and "已撤回" in r.explain.toPlainText()
        snap("28-撤回记忆")
        movie.hold(1900)
        report["frames"]=movie.finish()
        return dict(report,restart=True,selection=0,units=2,sku="00072",memory_reused=True)
    def drop(path):
        mime=QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        movie.aim(b.pick)
        drag=QDragEnterEvent(QPoint(10,10),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
        app.sendEvent(b,drag)
        assert drag.isAccepted()
        e=QDropEvent(QPointF(10,10),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
        app.sendEvent(b,e)
        assert e.isAccepted()
        until(lambda:not b.job,40)
        assert b.ref and b.ref.get("reading"),b.messages.toPlainText()[-200:]
    def send(text,key,show=True):
        if show:
            click(b.line)
            b.line.selectAll()
            for i in range(0,len(text),3):
                ev=QInputMethodEvent()
                ev.setCommitString(text[i:i+3])
                app.sendEvent(b.line,ev)
                movie.hold(94)
            movie.hold(450)
            click(b.go)
        else:
            b.line.setText(text)
            QTest.keyClick(b.line,Qt.Key_Return)
        until(lambda:not b.job,15)
        assert not b.ref
        result=finish(key)
        assert len(result)==1 and result[0].tail=="3076",b.messages.toPlainText()[-300:]
        if show:movie.hold(1200)
        return result[0]
    def undo(key):
        click(r.undo)
        finish(key)
        assert not saved().items and not saved().sku
    say("01   打开顺单","点「试用 9 张」。合成演练只在本机运行，无需密钥，不出纸。",2250)
    click(w.demo)
    assert len(w.records)==9
    ids=[x.page_id for x in w.records]
    snap("01-试用九张")
    say("02   选中一张","先勾第二行，再右键第五行。单张读写只看右键指向的那一行。")
    menu("02-未选禁用",0)
    choose(1)
    say("03   右键读写","点「AI 读写」。看第 5 行尾号 3076 的「AI 状态」，第二行的勾选保留。")
    assert v.current_page_id()==ids[1]
    single,=menu("03-右键目标",1,4)
    assert v.current_page_id()==ids[1] and s.isHidden()
    assert single.pid==ids[4] and single.changed and single.method=="本机 OCR"
    assert saved().items[0].name=="茶杯" and saved().items[0].quantity==2
    assert [x.page_id for x in w.records if x.selected]==[ids[1]]
    snap("04-只补目标")
    say("04   识别完成","底栏显示本机补齐了茶杯、白、2 件。点「识别详情」可对照原件。",2650)
    click(r.detail)
    until(lambda:not s.busy,35)
    assert s.view.scene().items() and r.box.isVisible()
    snap("05-原文与证据")
    movie.hold(2200)
    click(s.fit)
    movie.hold(1100)
    click(s.collapse)
    say("05   撤销补充","一键撤销刚才补的商品，核对不影响打印原件。")
    undo("撤销一张")
    choose(4)
    snap("06-撤销后")
    say("06   批量读","点「更多」读已勾选的两张。完整的马克杯沿用已有结果，茶杯从原件补齐。")
    pair=menu("07-更多批量",2)
    assert sum(x.changed for x in pair)==1 and not any(x.reason for x in pair)
    snap("08-补一留一")
    say("07   看结果","一张沿用原记录，一张本机补齐。撤销只还原本次补充的内容。",2650)
    report["frames"]=movie.finish()
    movie.record=False
    prior=r.last
    repeat=menu("重复",2,record=False)
    assert not any(x.changed or x.reason for x in repeat) and r.last==prior
    undo("撤销批量")
    say("09   筛选","筛到只剩商品待补。另一张已勾选但被隐藏，菜单会说明，不会读到它。")
    click(w._status_pills["goods"])
    hidden,=menu("09-隐藏不读",1,hidden=1)
    assert hidden.pid==ids[4] and hidden.changed and [x.page_id for x in w.records]==ids
    assert not w.proxy_model.visible_records() and "识别完成" in w.lbl_status_left.text()
    snap("09-筛后结果")
    click(w._status_pills["all"])
    undo("撤销筛选")
    choose(1)
    assert [x.page_id for x in w.records if x.selected]==[ids[4]]
    say("10   顺单助手","勾选要看的面单，打开顺单助手，说「只读这几张的商品规格，别改数量」。")
    click(w.btn_proof)
    b=s.assistant
    item=send("只读这几张的商品规格，别改数量","只读规格")
    assert not item.changed and not saved().items and any("白" in x for x in item.evidence)
    assert v.current_page_id()==ids[4]
    assert w.table_model.reading[ids[4]][2]=="仅查看"
    snap("10-只读规格")
    say("11   图片核对","把数量有误的参考图拖入助手。图上写 6 件，原件是 2 件，核对不会修改队列。")
    drop(material/"数量有误.png")
    diff=send("这张图中哪些和面单不一致","图片对照")
    assert "数量不一致" in diff.reason and not saved().items,diff
    assert "图片 6 件" in b.messages.toPlainText() and r.check.text()=="查看疑点"
    snap("11-图片差异")
    say("12   冲突不写","参考表是棉麻围裙，面单上印的却是茶杯。即使要求补齐，也会保留原值。")
    files=material/"独立对照"
    drop(next(files.glob("甲*.csv")))
    fill="按这个表核对勾选的单，把缺的商品补齐"
    conflict=send(fill,"甲补缺")
    assert "不一致" in conflict.reason and not saved().items
    snap("12-物品冲突")
    click(r.check)
    until(lambda:not s.busy,35)
    assert v.current_page_id()==s.pid==ids[4] and "图片 6 件" not in b.messages.toPlainText()
    snap("13-疑点原件")
    movie.hold(1450)
    click(s.collapse)
    click(w.btn_proof)
    say("13   一次一表","这次拖入与原件相符的明细表，保留 SKU 前导零。附件用完自动移除。")
    drop(material/"核对与补齐.xlsx")
    snap("14-拖入表格")
    x=send(fill,"相符表")
    assert x.changed and saved().items[0].sku=="00072",x
    snap("15-已补齐")
    click(s.collapse)
    say("14   随时可撤","撤销补充后，原先缺失的项目重新留空。下次需要时可再读。")
    undo("撤销参考")
    snap("16-撤销参考")
    click(w.btn_proof)
    b=s.assistant
    if movie.record:
        movie.timer.stop()
        from time import perf_counter
        paused=perf_counter()
        movie.record=False
    else:paused=None
    for name in ("甲","丁","乙","丙"):
        path=next(files.glob(name+"*.csv"))
        for key,command in [("只读","只核对我勾选的单，别改数据"),("补齐","按这张表把勾选面单缺的商品补齐")]:
            drop(path)
            x=send(command,name+key,False)
            assert x.reason and not x.changed and not saved().items,(name,key,x)
            snap("外部-"+name+key)
    for ext in ("pdf","jpg"):
        drop(material/("数量有误."+ext))
        x=send("核对这几张","差异"+ext,False)
        assert "数量不一致" in x.reason and not saved().items
    if paused is not None:
        movie.started+=perf_counter()-paused
        movie.record=True
        movie.timer.start(80)
    say("15   换份明细","再次打开助手，拖入同内容的 CSV 表。可复制「按表核对勾选的单，把缺的商品补齐」。",2850)
    drop(material/"核对与补齐.csv")
    x=send(fill,"CSV补齐",True)
    assert saved().sku=="00072" and x.changed
    click(s.collapse)
    say("16   直接打印","点击直接打印。当前是独立试用，只记入演练簿，不接单、不发货、不出纸。",2750)
    click(w.btn_direct)
    until(lambda:not s.print_flow.locked,30)
    run=getattr(w.records[4],"_trial","")
    assert run and manifest.load(w.history_db,run)["units"]==2
    snap("17-模拟直打")
    movie.hold(1450)
    say("17   印后保护","点击撤销补充。该页已模拟打印，系统会跳过。打开左侧发货簿，原来 2 件保持不变。",2800)
    click(r.undo)
    finish("印后拒撤")
    assert saved().sku=="00072" and manifest.load(w.history_db,run)["units"]==2
    snap("18-印后保护")
    click(w.nav_btn_ledger)
    assert w.book.totals["printed"]==1 and w.book.totals["sent"]==0
    movie.hold(2500)
    assert [x.page_id for x in w.records]==ids
    (material/"state.json").write_text(json.dumps(dict(ids=ids,run=run)),"utf8")
    return dict(report,restart=False,sku="00072",units=2)
