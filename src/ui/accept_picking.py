"""Guarded acceptance. Only the bundled synthetic copy may enter this procedure."""
import ctypes
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter
import traceback
from unittest.mock import patch

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from .. import ai_word, isolated_guard, runtime, picking
from ..paths import get_app_dir
from ..window_capture import Capture
from .accept091 import until, wait


def exercise(win, material, folder, order_first=False):
    if not isolated_guard.active() or runtime.formal() or not runtime.root():
        raise PermissionError()
    for p in (material,folder):
        runtime.local(p)
        if any((x/"data/history.sqlite").exists() for x in (p,*p.parents)):
            raise PermissionError()
    assert ctypes.windll.kernel32.SetProcessAffinityMask(ctypes.c_void_p(-1),5)
    errors = []
    old = sys.excepthook
    sys.excepthook = lambda *e: errors.append("".join(traceback.format_exception(*e)))
    try:
        result = flow(win,material,folder)
        assert not errors,errors
        return result
    finally:
        sys.excepthook = old


def flow(win,material,folder):
    folder.mkdir(exist_ok=False)
    h = win.start_workbench()
    d = win.page_assistant.tasks
    until(lambda:not h.dirty and not h.projection)
    assert not win.records
    first = not (win.base_dir/"拣货.sqlite").exists()
    movie = Capture(win, folder/"frames", (material/"record.sample").is_file() and first)
    click, hold, say = movie.click, movie.hold, movie.say
    expected = ["4102","4203","4202","4103","4204","4101","4201"]
    initial = ["4101","4102","4103","4201","4202","4203","4204"]
    local = get_app_dir()/"合成副本-两批装箱表.csv"
    priority = get_app_dir()/"拣货优先级.csv"
    assert local.read_text("utf-8-sig") == picking.SAMPLE
    original = sha256(local.read_bytes()).hexdigest()
    metrics = dict(first=first, size=[win.width(),win.height()], logical_processors=2)
    def snap(tag,widget):
        wait(200)
        assert widget.grab().save(str(folder/(tag+".png")))
    def tails():
        return [r.tail for r in x.mapping]
    def live():
        return [r.tail for r,why,_ in x.book.check() if not why]
    def send(text):
        x.edit.setText(text)
        QTest.keyClick(x.edit,Qt.Key.Key_Return)
        wait(100)
    def verify(tag):
        assert x.file and x.file.exists() and x.applied, x.message.text()
        ai_word.verify(x.file,x.snapshot,())
        grids = [x.tabs.widget(i).model() for i in range(x.tabs.count())]
        assert all(g.rows == table[2] for g,table in zip(grids,x.snapshot.tables))
        assert len(grids)==3 and live()==tails()==[r[3] for r in grids[0].rows]
        assert len(tails())==len(set(tails()))
        assert not win.history_db.list_print_batches()
        (folder/(tag+".docx")).write_bytes(x.file.read_bytes())
        metrics[tag] = dict(order=tails(),summary=x.snapshot.headline,
                            tables=[[g.labels,*g.rows] for g in grids])
    def enter_file(dialog,path):
        click(dialog.path)
        dialog.path.setText(str(path))
        hold(1250)
        click(dialog.consent,point(10,10))
        assert dialog.ok.isEnabled()
        hold(800)
        click(dialog.ok)
        assert not dialog.isVisible(), dialog.status.text()
    from PySide6.QtCore import QPoint as point
    if not first:
        h.ai.edit.setText("合并两批，按货位排序")
        QTest.keyClick(h.ai.edit,Qt.Key.Key_Return)
        wait(240)
        x = d.picking
        assert x.isVisible() and live()==tails()==expected and x.result.changes==0
        assert len(x.book.state["memory"])==1
        snap("重启后记忆与顺序",x)
        metrics["restart"] = live()
        x.source.setCurrentText(picking.COPY)
        assert len(x.book.items)==14 and not x.book.state.get("memory")
        assert len(tails())==6
        metrics["own_restart"] = live()
        x.source.setCurrentText(picking.DEMO)
        x.undo.click()
        assert live()==initial
        metrics["undo_restart"] = live()
        wait(200)
        view=x.tabs.widget(0)
        view.setCurrentIndex(view.model().index(1,5))
        x.memory.click()
        assert x.popup.value.text()=="A02" and "4102" in x.popup.note.text(), x.popup.pick.currentText()
        x.popup.value.setText("D20")
        x.popup.ok.click()
        assert len(live())==5,(live(),x.popup.feedback.text())
        x.memory.click()
        x.popup.pick.setCurrentIndex(0)
        x.popup.remove.click()
        assert len(live())==6
        metrics["memory_correct_revoke"] = True
        x.reset.click()
        x.opt1.click()
        assert not x.book.state["memory"] and len(x.book.items)==14
        x.source.setCurrentText(picking.COPY)
        assert len(x.book.items)==14
        metrics["reset_isolated"] = True
        x.reject()
        return metrics
    say("02   首次打开", "这是安装后的程序窗口。先点「两批演练」，用合成数据熟悉流程。")
    snap("01-首页",win)
    hold(3450)
    click(h.start_pick)
    x = d.picking
    assert x.isVisible() and len(tails())==6 and len(x.problems)==8
    say("03   选定范围", "左侧勾选早班和晚班。缺商品、锁定、已打印或重复的行单独隔离。")
    snap("02-早晚两批",x)
    hold(2200)
    if movie.record:
        v=x.waves
        pos=v.visualItemRect(v.item(1)).topLeft()+point(10,v.visualItemRect(v.item(1)).height()//2)
        click(v.viewport(),pos)
        assert len(x.selected())==1
        hold(850)
        click(x.all)
    assert len(x.selected())==2
    say("04   确认货位", "选中尾号 4102 的米白帆布袋，点「货位记忆」。")
    view=x.tabs.widget(0)
    click(view.viewport(),view.visualRect(view.model().index(1,5)).center())
    hold(1800)
    click(x.memory)
    form=x.popup
    assert form.value.text()=="A02"
    say("04   确认货位", "核对店铺、货号和规格，确认记住 A02。发现有误可在这里纠正或撤回。")
    snap("03-确认记忆",form)
    hold(3440)
    click(form.ok)
    assert tails()==initial
    say("04   复用记忆", "晚班 4203 自动补齐 A02。海风店和黑色规格继续使用各自的原货位。")
    snap("04-分店复用",x)
    hold(3400)
    say("05   一句指令", "可点「填入示例」，也可直接说要合并哪些批次，怎么排，要什么结果。")
    click(x.edit)
    for char in picking.EXAMPLE:
        x.edit.insert(char)
        if movie.record:
            hold(83)
    hold(1950)
    snap("05-原句",x)
    start=perf_counter()
    click(x.run)
    metrics["preview_ms"]=round(1000*(perf_counter()-start),2)
    assert tails()==expected and live()==initial and not x.file, x.message.text()
    say("06   先看预览", "此时队列还没动。优先表先排 A02，同店同款的 4102 和 4203 相邻。")
    snap("06-合并预览",x)
    hold(3900)
    tabs=x.tabs.tabBar()
    click(tabs,tabs.tabRect(1).center())
    say("06   核对件数", "同款汇总按店铺和规格区分。两批合计 7 包、6 款、15 件。")
    snap("07-汇总",x)
    hold(2900)
    click(tabs,tabs.tabRect(0).center())
    say("07   确认调序", "确认后写入独立拣货队列，生成可编辑 Word。单批队列保持原样。")
    hold(2750)
    click(x.commit)
    assert live()==expected
    verify("合并拣货")
    say("07   报告已核验", "左下角可打开报告。逐行核对原批次、面单尾号、件数和排序依据。")
    snap("08-实际顺序",x)
    hold(3350)
    click(x.proof)
    say("08   打印预览", "核对第一包 4102 和最后一包 4201。这里仅预览拣货单，不会发往打印机。")
    assert [r[3] for r in x.popup.paper.rows]==live()==expected
    metrics["proof"]=live()
    snap("09-打印预览",x.popup)
    hold(4040)
    click(x.popup.back)
    click(x.locate)
    say("09   定位异常", "首个异常为 4104 缺商品，下面还能看到锁定、重复和货位冲突的原因。")
    assert "4104" in x.message.text() and x.tabs.currentIndex()==2
    snap("10-异常",x)
    hold(3450)
    say("10   撤销", "点「撤销调序」回到原顺序。已经保存的报告仍保留当时的结果。")
    click(x.undo)
    assert tails()==live()==initial
    snap("11-撤销",x)
    hold(3430)
    say("11   自选副本", "点「选本地副本」。本次用安装目录中的合成装箱表，与你的原文件分开。")
    click(x.add)
    form=x.popup
    hold(3050)
    say("11   自选副本", "可粘贴 D 盘路径或点「选择文件」。表里已有批次和店铺时，不用补填。")
    enter_file(form,local)
    assert len(tails())==6 and not x.book.state.get("memory")
    say("11   数据隔离", "左上已切换到「自选副本」。演练记忆没有带过来，当前可拣 6 包。")
    snap("12-自选副本",x)
    hold(3200)
    say("12   补充条件", "输入「合并两批按优先表排序，再出 Word」。缺表时会先询问。")
    click(x.edit)
    for c in "合并两批按优先表排序，再出 Word":
        x.edit.insert(c)
        if movie.record:
            hold(82)
    hold(940)
    click(x.run)
    assert x.choice.isVisible()
    snap("13-补表继续",x)
    hold(1450)
    click(x.opt1)
    say("12   原任务继续", "选择「拣货优先级.csv」，确认后自动继续原指令，无需重新输入。")
    enter_file(x.popup,priority)
    assert x.result and x.intent.word and not x.applied,x.message.text()
    hold(1650)
    click(x.commit)
    verify("副本拣货")
    assert len(tails())==6
    say("13   自己试一遍", "用自己的副本重复这几步。只想试排时停在预览，想重来可撤销调序。")
    snap("14-副本结果",x)
    hold(4350)
    metrics["frames"] = movie.finish()
    assert original == sha256(local.read_bytes()).hexdigest()
    metrics["original_sha256"]=original
    x.undo.click()
    x.add.click()
    enter_file(x.popup,local)
    assert len(x.book.items)==14 and "新增 0" in x.message.text()
    x.source.setCurrentText(picking.DEMO)
    send("合并这三批，按货位排序并生成Word")
    assert x.choice.isVisible()
    x.opt1.click()
    assert not x.choice.isVisible() and x.intent.word and x.result.changes==7
    assert tails()==expected
    with patch.object(ai_word,"write",side_effect=PermissionError()):
        x.commit.click()
    assert live()==expected and not x.file and x.word.text()=="仅重试报告"
    rev=x.book.rev
    x.word.click()
    f=x.file
    assert x.file
    send("把刚才的结果写成 Word")
    assert rev==x.book.rev and x.file==f
    metrics["retry_without_movement"]=True
    verify("仅重试报告")
    x.reject()
    assert not win.history_db.list_print_batches() and not win.records
    metrics["printed"]=0
    return metrics
