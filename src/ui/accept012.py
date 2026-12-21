"""Opt-in isolated acceptance of the shipped UI. Only clicks, no system input or printer calls."""
import ctypes
import json
from pathlib import Path
import sys
import traceback
from time import perf_counter
from PySide6.QtCore import Qt,QTimer,QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from .. import isolated_guard,runtime
from ..window_capture import Capture
from ..reading import totals
from .accept091 import wait,until


def exercise(win,material,folder,order_first=False):
    if not isolated_guard.active() or runtime.formal() or not runtime.root():
        raise PermissionError("仅限隔离演练")
    for p in (material,folder):
        runtime.local(p)
        if any((x/"data/history.sqlite").exists() for x in (p,*p.parents)): raise PermissionError()
    assert ctypes.windll.kernel32.SetProcessAffinityMask(ctypes.c_void_p(-1),5)
    errors=[]
    old=sys.excepthook
    sys.excepthook=lambda *e:errors.append("".join(traceback.format_exception(*e)))
    try:
        result=exercise_window(win,material,folder)
        assert not errors,errors
        return result
    finally:
        sys.excepthook=old


def exercise_window(win,material,folder):
    assert isolated_guard.active() and not runtime.formal()
    folder.mkdir(exist_ok=False)
    h=win.start_workbench()
    q=h.queue
    b=h.feedback.rounds
    start=perf_counter()
    def idle():
        wait(120)
        until(lambda:not h.dirty and not h.projection and not win.intake.busy and
              not b.pending and not win.async_jobs.recognition_depth(),40)
        wait(230)
    def snap(name,view=win):
        wait(90)
        assert view.grab().save(str(folder/(name+".png")))
    def tails(): return [x.tail for x in h.selected()]
    idle()
    if win.records:
        expected=json.loads((material/"order.json").read_text("utf8"))
        assert expected==tails(),(expected,tails())
        assert not h.feedback.prompt.isVisible() and not win.history_db.list_print_batches()
        assert not h.reader
        snap("重启恢复")
        x=h.center(pid=next(r.pid for r in h.lines if r.tail=="3078"))
        until(lambda:not x.job)
        assert "命中 1 条" in x.memory.text(),x.memory.text()
        snap("重启后纠错依据",x)
        x.finish()
        return dict(restart=tails(),memory=True,no_chase=True,printed=0)
    assert not win.recognition.key()
    movie=Capture(win,folder/"frames",(material/"record.sample").is_file())
    clicks=[]
    def click(widget,pos=None):
        clicks.append(widget.text() if hasattr(widget,"text") else widget.metaObject().className())
        movie.click(widget,pos)
    def hold(t): movie.hold(t)
    def tell(chapter,text,t=1450):
        movie.say(chapter,text)
        hold(t)
    metrics=dict(logical_processors=2,printed=0,size=[win.width(),win.height()])
    tell("02   首次启动","安全演练。合成单离线演练，按实际间隔播放。含讲解停留，不作测速。",2850)
    snap("01-空台")
    tell("03   收单","点「试用合成来单」。从点击到队列写回，包含分批到单间隔和首次本地模型加载。",1450)
    click(h.empty_action)
    t0=perf_counter()
    until(lambda:len(h.lines)==6,40)
    idle()
    metrics["arrival_ms"]=round((perf_counter()-t0)*1000)
    before=metrics["before"]=totals(b.rows())
    assert before["total"]==6 and before["review"]==1,(before,b.list())
    assert tails()==["3062","3067","3073","3075","3078"],tails()
    tell("04   本地先读","早晚两批共 6 单。5 张已可预览，1 张待核。正常单可以先走。",3100)
    snap("02-主队列")
    tell("05   对照原件","点待核提示，再点尾号 3076。核对窗口可收起，不影响接收新单。")
    click(h.alert)
    hold(650)
    click(q.viewport(),QPoint(141,q.height_row()//2))
    x=h.reader
    assert x is not None and x.isVisible()
    def opened(tail):
        until(lambda:not x.job,30)
        assert x.page and not x.png.isNull() and x.rec.tracking_no.endswith(tail),(x.msg.text(),x.identity.text())
    def select(tail):
        idx=next(i for i,k in enumerate(x.rows) if win.table_model.get_record(k).tracking_no.endswith(tail))
        item=x.list.item(idx)
        x.list.scrollToItem(item)
        wait(90)
        click(x.list.viewport(),x.list.visualItemRect(item).center())
        opened(tail)
    def tab(i):
        bar=x.tabs.tabBar()
        click(bar,bar.tabRect(i).center())
    opened("3076")
    hold(1250)
    snap("03-原件核对",x)
    tell("06   读疑点","点「定位疑点」放大商品行。底部扫码领券的文字只归广告，不算商品。")
    click(x.focus)
    hold(1850)
    snap("04-定位疑点",x)
    tab(1)
    hold(1600)
    snap("05-识别分区",x)
    tab(0)
    tell("07   模拟补读","点「看裁片」检查范围。本次只做离线模拟。真实 Flash 需要密钥、预算和授权。")
    click(x.showcrop)
    hold(1300)
    click(x.cloud)
    until(lambda:not x.busy)
    assert x.read and x.read[2],x.msg.text()
    tell("08   对照确认","确认原图是「茶杯，白，2 件」，再点「确认补读」。不确定可以保留待核。",1750)
    snap("06-模拟补读",x)
    click(x.save)
    idle()
    after=metrics["after"]=totals(b.rows())
    assert after["review"]==0 and after["simulated"]==1 and after["cloud"]==0,(after,x.msg.text())
    tell("09   核对范围","上方保留本地待核数和补读结果。若已读面单也有误，在输入框答「否」。",1950)
    click(x.typed)
    x.typed.setText("否")
    hold(750)
    QTest.keyClick(x.typed,Qt.Key.Key_Return)
    hold(850)
    tell("10   指出错单","选择已读的 3067。也可以一句话输入尾号、字段和正确值。遇到同尾号要先选原单。")
    select("3067")
    click(x.focus)
    hold(850)
    click(x.typed)
    for part in ("尾号 3067"," 商品"," 改为"," 帆布拎袋"):
        x.typed.insert(part)
        hold(400)
    QTest.keyClick(x.typed,Qt.Key.Key_Return)
    tell("11   单字段纠错","这里演示把商品名规范为「帆布拎袋」。核实后点「确认修正」，原图和数量都保留。",2200)
    snap("07-单字段核正",x)
    click(x.save)
    idle()
    assert x.rec.items[0].name=="帆布拎袋",x.msg.text()
    tell("12   核对记忆","换到晚班的 3078。同店、同版、同规格，出现 1 条纠错建议。数量仍是本页的 2 件。")
    select("3078")
    assert "命中 1 条" in x.memory.text(),x.memory.text()
    click(x.focus)
    hold(2600)
    snap("08-同店记忆",x)
    tell("13   随时退出","点「就到这里，没时间」。刚才确认的结果会保留，未确认的建议不会写入。")
    click(x.end)
    idle()
    assert not x.isVisible() and not h.feedback.prompt.isVisible()
    tell("14   同版学习","点「本批记录」，切到「版式学习」。这里可以检查门槛、清除样本或回退版本。")
    click(h.feedback.record)
    opened("3078")
    tab(2)
    hold(1150)
    tell("15   独立留出","点「合成集学习与盲测」。本地用 12 份结构证据构造规则，另用 8 份留出验证。")
    click(x.demo)
    until(lambda:not x.armed,30)
    assert x.versions.count(),x.msg.text()
    hold(2700)
    snap("09-适配验证",x)
    tell("16   启用演练包","核对误填、漏填与待核数。点「启用此版」，再点「追加同版新单」。",1550)
    click(x.enable)
    hold(1000)
    click(x.another)
    until(lambda:len(win.records)==7,30)
    idle()
    click(x.end)
    idle()
    assert any(r.product_source=="本地适配 v1" and r.items[0].quantity==3 for r in win.records)
    tell("17   新单复用","新来的 3079 已自动按本地包读取。点本批记录可见 3 件，数量没有沿用上单。",1350)
    click(h.feedback.record)
    opened("3079")
    click(x.focus)
    hold(2150)
    snap("10-本地复用",x)
    click(x.yes)
    idle()
    tell("18   跨批排序","默认保留来单顺序。选全部未锁批次，点「按商品排」。也能拖动、点箭头微调并撤销。",1200)
    assert h.batch.currentData()=="*"
    metrics["original"]=tails()
    n=len(clicks)
    click(h.order)
    idle()
    expected=tails()
    assert len(expected)==7 and expected!=metrics["original"],expected
    snap("11-跨批调序")
    hold(1950)
    metrics["order"]=expected
    (material/"order.json").write_text(json.dumps(expected),"utf8")
    tell("19   锁定预览","点右下「预览打印」。按顺序核对原批、单号、商品和纸型。后到单不加入本次。",1400)
    proof=[]
    failures=[]
    def preview():
        dlg=QApplication.activeModalWidget()
        try:
            assert dlg and dlg.preview_table.rowCount()==len(expected)
            proof.extend(dlg.preview_table.item(i,2).text()[-4:] for i in range(len(expected)))
            assert proof==expected
            if not dlg.btn_confirm.isEnabled():
                tell("19   锁定预览","核实这些都是未入批的面单。勾选「授权仅打印面单」，勾选本身不会打印。",1200)
                click(dlg.chk_authorize_risk,QPoint(42,dlg.chk_authorize_risk.height()//2))
            hold(1300)
            snap("12-打印预览",dlg)
            tell("20   人工确认","只有人工确认才继续。这里点「模拟打印」，不发送到设备，不登记发货。",2400)
            click(dlg.btn_confirm)
        except Exception:
            failures.append(traceback.format_exc())
        finally:
            if dlg and dlg.isVisible(): dlg.reject()
    QTimer.singleShot(1800 if movie.record else 140,preview)
    click(h.cta)
    assert not failures,failures
    assert proof==expected and not win.history_db.list_print_batches()
    assert "模拟打印 7 张" in h.hint.text(),h.hint.text()
    metrics.update(proof=proof,clicks_from_order=len(clicks)-n,clicks=clicks)
    snap("13-模拟完成")
    tell("21   完成","7 张模拟完成。真实打印请另行核对打印机和 76 × 130 毫米纸型。结果未知时先查出纸。",3300)
    metrics.update(frames=movie.finish(),elapsed_ms=round((perf_counter()-start)*1000))
    return metrics
