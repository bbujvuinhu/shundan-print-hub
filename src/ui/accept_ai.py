"""Offline-only acceptance through the actual widgets. All generated receipts are synthetic."""
import sys
import traceback
from pathlib import Path
from time import perf_counter
from statistics import median
import ctypes
import json

from PySide6.QtCore import Qt,QTimer
from PySide6.QtGui import QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QPushButton

from .. import ai_tasks as ai, runtime, isolated_guard
from .accept091 import wait, until
from .ai_rule_editor import RuleEditor


def exercise(win, material, folder, order_first=False):
    errors=[]
    previous=sys.excepthook
    sys.excepthook=lambda *exc: errors.append("".join(traceback.format_exception(*exc)))
    try:
        result=_exercise(win,material,folder)
        assert not errors,errors
        return result
    finally:
        sys.excepthook=previous


def _exercise(win, material, folder):
    if runtime.formal() or not isolated_guard.active() or not runtime.root():
        raise PermissionError("验收需要已开启保护的试用库")
    for path in (material,folder):
        runtime.local(path)
        if any((p/"data/history.sqlite").exists() for p in (path,*path.parents)):
            raise PermissionError("请使用独立的合成资料路径")
    assert ctypes.windll.kernel32.SetProcessAffinityMask(ctypes.c_void_p(-1),5)
    folder.mkdir(exist_ok=False)
    h=win.start_workbench()
    page=win.page_assistant
    d=page.tasks
    left=Qt.MouseButton.LeftButton
    until(lambda:not h.projection and not h.dirty)
    movie=(material/"record.sample").exists() and not win.records
    frames=[]
    start=perf_counter()
    def grab():
        image=win.grab()
        for pane in d.panels:
            if pane.list.isVisible():
                painter=QPainter(image)
                painter.drawPixmap(win.mapFromGlobal(pane.list.pos()),pane.list.grab())
                painter.end()
        return image
    def frame():
        if len(frames)<480:
            frames.append((round((perf_counter()-start)*1000),grab()))
    recorder=QTimer(win)
    recorder.setTimerType(Qt.TimerType.PreciseTimer)
    if movie:
        recorder.timeout.connect(frame)
        recorder.start(64)
    def snap(name,delay=220,widget=None):
        if delay:
            wait(delay)
        assert (widget.grab() if widget else grab()).save(str(folder/(name+".png")))
    def tails():
        return [x.tail for x in h.queue.lines]
    def send(panel,text,typing=False):
        if panel is h.ai and not panel.isVisible():
            assert h.ask.isVisible() and win.on_home()
            QTest.mouseClick(h.ask,left)
        assert panel.edit.isVisible(),text
        panel.edit.setFocus()
        panel.edit.clear()
        if typing and movie:
            for char in text:
                panel.edit.insert(char)
                wait(39)
            wait(230)
        else:
            panel.edit.setText(text)
        begin=perf_counter()
        QTest.keyClick(panel.edit,Qt.Key.Key_Return)
        QTest.keyClick(panel.edit,Qt.Key.Key_Return)
        until(lambda:not d.job and not d.moving)
        return round((perf_counter()-begin)*1000,2)
    def action(panel,name):
        btn=next(b for b in panel.response.findChildren(QPushButton) if b.isVisible() and b.text()==name)
        QTest.mouseClick(btn,left)
    expected=["3075","3073","3067","3078","3062"]
    if win.records:
        assert tails()==expected, tails()
        assert "演练优先级" in win.shipping.settings("ai_sort")
        snap("重开队列")
        return {"restart":tails(),"saved_rules":list(win.shipping.settings("ai_sort"))}
    ticks=[]
    heartbeat=QTimer(win)
    heartbeat.setTimerType(Qt.TimerType.PreciseTimer)
    heartbeat.timeout.connect(lambda:ticks.append(perf_counter()))
    heartbeat.start(12)
    snap("01-空台",365)
    QTest.mouseClick(h.ai.tool,left)
    assert h.ai.list.isVisible()
    snap("02-技能",420)
    QTest.keyClick(h.ai.edit,Qt.Key.Key_Down)
    QTest.keyClick(h.ai.edit,Qt.Key.Key_Return)
    assert h.ai.edit.text()==ai.SKILLS["issues"].example
    h.ai.edit.clear()
    QTest.keyClicks(h.ai.edit,"/word")
    assert h.ai.list.isVisible() and h.ai.matches==[ai.EXAMPLE]
    QTest.keyClick(h.ai.edit,Qt.Key.Key_Escape)
    assert not h.ai.list.isVisible()
    empty=send(h.ai,ai.EXAMPLE,True)
    assert d.results[d.owner].snapshot.empty and d.results[d.owner].file.is_file()
    assert len(list((win.base_dir/"AI报告").rglob("*.docx")))==1
    snap("03-空库日报",410)
    action(h.ai,"收起")
    wait(140)
    before=perf_counter()
    QTest.mouseClick(h.ai.demo,left)
    until(lambda:not d.job)
    elapsed=round((perf_counter()-before)*1000,2)
    r=d.results[d.owner]
    s=r.snapshot
    assert s.demo and (s.orders,s.parcels,s.pieces,s.review,s.labels,s.split,s.merged,s.sent)==(3,3,10,2,1,1,1,(2,2,6))
    assert r.file.is_file() and "10 件" in h.ai.name.text()
    ai.ai_word.verify(r.file,s,r.plan.steps)
    (folder/"合成日报.docx").write_bytes(r.file.read_bytes())
    snap("04-演练日报",370)
    action(h.ai,"查看明细")
    snap("05-日报明细",520)
    action(h.ai,"收起")
    h.empty_action.click()
    until(lambda:len(h.lines)>=4)
    snap("06-来单",60)
    until(lambda:len(h.lines)==6)
    snap("07-排序前",545)
    initial=tails()
    assert initial==["3062","3067","3073","3075","3078"]
    if not h.ai.isVisible():
        QTest.mouseClick(h.ask,left)
    h.search.setText("帆布袋")
    selected=h.queue.current
    query=send(h.ai,"今天有多少单")
    prev=d.results[d.owner]
    assert prev.snapshot.labels==6 and not prev.file and selected==h.queue.current and h.search.text()=="帆布袋"
    snap("08-查询保留筛选")
    assert len(list((win.base_dir/"AI报告").rglob("*.docx")))==2
    action(h.ai,"收起")
    h.search.clear()
    h.ai.hide()
    h.ai_open=False
    win.switch_page(4)
    snap("09-助手")
    send(page.ai,"把刚才结果写成 Word")
    assert d.results[d.owner].snapshot is prev.snapshot
    old=d.owner
    page.new_conversation()
    send(page.ai,"把刚才结果写成 Word")
    assert d.states[d.owner].error and d.owner not in d.results
    snap("10-会话隔离")
    d.dismiss()
    send(page.ai,ai.EXAMPLE)
    assert d.results[d.owner].snapshot.labels==6 and d.results[d.owner].file.is_file()
    snap("10b-助手日报")
    send(page.ai,"读一下这批面单，把商品整理成文字",True)
    assert "10 件" in page.ai.name.text() and "帆布袋" in page.ai.detail.toPlainText()
    snap("11-商品汇总",530)
    send(page.ai,"检查一下为什么这批没显示商品")
    assert "1 张待核" in page.ai.name.text() and "尾号 3076" in page.ai.detail.toPlainText()
    snap("12-定位缺项",375)
    action(page.ai,"定位待核")
    assert win.on_home() and h.checking and tails()==["3076"]
    snap("12b-跳到待核",250)
    h.alert.click()
    win.switch_page(4)
    send(page.ai,"暂停当前识别，重试失败项")
    assert "重试" in page.ai.scope.text()
    snap("13-任务控制")
    d.command("control","继续")
    until(lambda:not win.async_jobs.recognition_depth())
    send(page.ai,"检查为什么不能打印")
    assert "未开启实体打印" in page.ai.name.text()
    snap("14-打印检查",340)
    send(page.ai,ai.SORT)
    assert "缺一张" in page.ai.name.text()
    table=folder/"演练优先级.csv"
    table.write_text("货位,优先级\nA02,1\nA01,3\nC02,2\n",encoding="utf-8-sig")
    page.import_documents([table])
    until(lambda:not page.jobs.busy)
    send(page.ai,"按照此表格写一份排序规则")
    assert tails()==initial and d.last_rule and not win.on_home()
    snap("15-只写规则",375)
    editor=RuleEditor(d,d.last_rule)
    editor.show()
    editor.name.setText("演练优先级")
    editor.save()
    snap("16-记住规则",230,editor)
    editor.disable()
    assert not win.shipping.settings("ai_sort")
    editor.undo()
    assert "演练优先级" in win.shipping.settings("ai_sort")
    editor.close()
    page.ai.edit.setFocus()
    page.ai.edit.clear()
    for char in ai.SORT:
        page.ai.edit.insert(char)
        if movie:
            wait(31)
    snap("17-一句话调序",330)
    begin=perf_counter()
    QTest.keyClick(page.ai.edit,Qt.Key.Key_Return)
    until(lambda:d.moving or not d.job)
    assert win.on_home(), d.states[d.owner].title
    snap("18-切页",0)
    snap("19-变清晰",76)
    until(lambda:not d.moving)
    move_ms=round((perf_counter()-begin)*1000,2)
    snap("20-移动",24)
    snap("21-行高亮",95)
    snap("22-调序后",395)
    assert tails()==expected and h.paper.graphicsEffect() is None and h.can_restore(), (tails(),h.hint.text())
    assert [r.tail for r in h.selected()]==expected
    h.undo.click()
    assert tails()==initial
    snap("23-撤销",400)
    win._prefs["reduce_motion"]=True
    send(h.ai,ai.SORT)
    assert tails()==expected and not h.queue.moving
    snap("24-减少动效")
    chains={}
    if (material/"compound.sample").is_file():
        from openpyxl import Workbook
        from unittest.mock import patch
        from .. import ai_word
        from zipfile import ZipFile
        from xml.etree import ElementTree as ET
        win._prefs["reduce_motion"]=False
        probe="按照这张表格整理今天的订单，同款放一起，按照仓库货位排序，然后生成一份 Word 报告。"
        short="按这个表给当前面单排序，再把结果写成 Word"
        goods="读一下这批面单，把商品整理成文字，顺便做一份 Word 报告"
        def nfiles():
            return len(list((win.base_dir/"AI报告").rglob("*.docx")))
        def verify(label,panel,text,goods=False):
            receipt=d.queue_results[d.owner]
            assert receipt.file and receipt.file.exists(),d.states[d.owner]
            assert "Word 已核验" in panel.scope.text() and panel.tables.count()>=2
            ai_word.verify(receipt.file,receipt.snapshot,receipt.plan.steps)
            with ZipFile(receipt.file) as z:
                xml=z.read("word/document.xml")
            assert "仓库收单日报" not in xml.decode() and "YT900" not in xml.decode()
            body=ET.fromstring(xml)
            data=[]
            for tab in body.findall(".//w:tbl",ai_word.NS):
                data.append([["".join(tc.itertext()) for tc in tr.findall("w:tc",ai_word.NS)]
                             for tr in tab.findall("w:tr",ai_word.NS)])
            assert panel.tables.count()==len(data)
            for idx,rows in enumerate(data):
                grid=panel.tables.widget(idx).model()
                assert list(grid.labels)==rows[0] and [list(row) for row in grid.rows]==rows[1:]
            if goods:
                assert sum(int(r[-1]) for r in data[0][1:])==10
                assert data[-1][1][0]=="3076" and "待核" in panel.name.text()
                assert any("米白" in "".join(r) and r[-1]=="3" for r in data[0][1:])
            else:
                assert tails()==expected and [row[1] for row in data[0][1:]]==expected
                assert [row[0] for row in data[0][1:]]==list("12345")
                assert [row[-1] for row in data[0][1:]]==["优先级 1","优先级 2","优先级 3","优先级 3","未匹配"]
                actual=[r.tracking_no[-4:] for r in win.history_db.load_active_pages()]
                assert [v for v in actual if v in expected]==expected
                assert "命中 4" in panel.name.text() and "未匹配 1" in panel.name.text()
            (folder/(label+".docx")).write_bytes(receipt.file.read_bytes())
            chains[label]=dict(command=text,scope=receipt.snapshot.scope,steps=receipt.plan.steps,
                             summary=panel.name.text(),desktop_and_docx=data,queue=tails(),files=nfiles())
        send(h.ai,"撤销刚才的排序")
        assert tails()==initial
        snap("25-文字撤销")
        send(h.ai,"按刚才的规则再排一次")
        assert tails()==expected
        snap("26-复用规则")
        send(h.ai,"撤销刚才的排序")
        assert tails()==initial
        win.switch_page(4)
        page.new_conversation()
        send(page.ai,probe)
        assert "缺一张" in page.ai.name.text()
        snap("27-缺表继续")
        path=folder/"演练优先级.xlsx"
        book=Workbook()
        sheet=book.active
        sheet.title="早班"
        for cells in (("货位","优先级"),("A02",1),("A01",3),("C02",2)):
            sheet.append(cells)
        book.save(path)
        # Replace only the native picker. The same Qt button dispatches the full task.
        from PySide6.QtWidgets import QFileDialog
        with patch.object(QFileDialog,"getOpenFileNames",return_value=([str(path)],"")):
            action(page.ai,"选择并继续")
        until(lambda:not d.job and not d.moving)
        verify("缺表后继续",h.ai,probe)
        send(h.ai,"撤销刚才的排序")
        assert tails()==initial
        win.switch_page(4)
        wait(160)
        page.ai.edit.setFocus()
        page.ai.edit.clear()
        for char in probe:
            page.ai.edit.insert(char)
            if movie:
                wait(32)
        snap("28-一句完成",350)
        previous_count=nfiles()
        started=perf_counter()
        QTest.keyClick(page.ai.edit,Qt.Key.Key_Return)
        QTest.keyClick(page.ai.edit,Qt.Key.Key_Return)
        until(lambda:d.moving or not d.job)
        assert win.on_home(),d.states[d.owner]
        snap("29-切回队列",0)
        snap("30-逐渐清晰",75)
        until(lambda:not d.moving)
        snap("31-行移动",45)
        until(lambda:not d.job)
        chains["combined_ms"]=round((perf_counter()-started)*1000,2)
        assert nfiles()==previous_count+1
        verify("按表调序报告",h.ai,probe)
        snap("32-完成调序与报告",620)
        action(h.ai,"查看明细")
        snap("33-逐行依据",520)
        action(h.ai,"收起明细")
        send(h.ai,"撤销刚才的排序")
        assert tails()==initial
        win.switch_page(4)
        page.new_conversation()
        d.attach([table])
        previous_count=nfiles()
        # Fail the writer once after the real reorder. Nothing beyond the writer is mocked.
        with patch.object(ai_word,"write",side_effect=PermissionError("隔离测试禁止写入")):
            send(page.ai,short,True)
        assert tails()==expected and nfiles()==previous_count and not list(win.base_dir.rglob("*.part"))
        assert "调序完成" in h.ai.scope.text() and "失败" in h.ai.scope.text()
        token=h.history[-1]
        snap("34-部分成功",520)
        action(h.ai,"仅重试报告")
        until(lambda:not d.job)
        verify("仅重试报告",h.ai,short)
        assert h.history[-1] is token and nfiles()==previous_count+1
        chains["retry"]=dict(history_unchanged=True,added_files=1,reordered_again=False)
        snap("35-仅重试报告",415)
        send(h.ai,"撤销刚才的排序")
        assert tails()==initial
        win.switch_page(4)
        send(page.ai,short)
        verify("当前面单报告",h.ai,short)
        win.switch_page(4)
        page.new_conversation()
        previous_count=nfiles()
        send(page.ai,goods,True)
        verify("商品文字报告",page.ai,goods,True)
        assert nfiles()==previous_count+1
        snap("36-商品分组",500)
        page.ai.tables.setCurrentIndex(1)
        snap("37-逐页明细",530)
        page.ai.tables.setCurrentIndex(2)
        snap("38-待核原因",370)
        send(page.ai,"检查这批为什么没有商品信息，定位到第一张有问题的面单",True)
        assert h.checking and tails()==["3076"] and h.queue.current==h.queue.lines[0].pid
        snap("39-自动定位",420)
        h.review()
        assert tails()==expected
        send(h.ai,"重试失败项")
        until(lambda:not win.async_jobs.recognition_depth())
        chains["locate"]="3076"
        assert not win.history_db.list_print_batches()
        snap("40-重试识别")
        assert h.ai.name.isVisible() and ("提交" in h.ai.name.text() or "重试" in h.ai.name.text())
        import threading
        jobs=win.async_jobs
        marks=[]
        permit=threading.Event()
        entered=threading.Event()
        def checkpoint(index,total,message):
            marks.append(index)
            if index==0:
                entered.set()
                assert permit.wait(8)
        jobs.submit_ocr_backfill(win.records,history_db=win.history_db,existing_records=win.records,checkpoint=checkpoint)
        try:
            until(entered.is_set)
            send(h.ai,"暂停识别")
            permit.set()
            snap("41-暂停识别",220)
            assert marks==[0] and jobs.recognition_paused()
            assert h.ai.name.isVisible() and "暂停" in h.ai.name.text()
            chains["paused"]=list(marks)
            send(h.ai,"继续识别")
            until(lambda:not jobs.recognition_depth())
            assert marks==list(range(6)) and not jobs.recognition_paused()
            chains["resumed"]=marks
            snap("42-继续识别",300)
            assert h.ai.name.isVisible() and "恢复" in h.ai.name.text()
        finally:
            permit.set()
            jobs.pause_recognition(False)
        assert not win.history_db.list_print_batches()
        assert expected==tails()
        # Reuse one confirmation widget across dirty-queue refreshes, including at 125%.
        confirmations=[]
        d.attach([table])
        for n in range(3):
            h.move(0,1)
            manual=tails()
            assert manual!=expected
            win.switch_page(4)
            send(page.ai,ai.SORT)
            assert tails()==manual and "请确认" in page.ai.name.text()
            target=page.ai.confirm
            confirmations.append(target.isVisible())
            assert target.isVisible() and target.isEnabled()
            h.schedule()
            d.refresh()
            wait(180)
            assert page.ai.confirm is target and target.isVisible() and not target.visibleRegion().isEmpty()
            if n==0:
                snap("43-手调确认",230)
            QTest.mouseClick(target,left)
            until(lambda:not d.moving and not d.job)
            assert tails()==expected and win.on_home()
            wait(240)
        chains["manual_immediate"]=confirmations
        assert not win.history_db.list_print_batches()
    recorder.stop()
    heartbeat.stop()
    intervals=[round((b-a)*1000,2) for a,b in zip(ticks,ticks[1:])]
    if movie:
        out=folder/"frames"
        out.mkdir()
        for i,(_,image) in enumerate(frames):
            assert image.save(str(out/f"{i:04}.jpg"),"JPG",92)
        (out/"clock.json").write_text(json.dumps([x[0] for x in frames]))
    return dict(initial=initial,after=tails(),ai_demo_ms=elapsed,empty_ms=empty,query_ms=query,move_ms=move_ms,
                logical_processors=2,ui_tick_ms=dict(median=median(intervals),p95=sorted(intervals)[int(.95*len(intervals))],max=max(intervals)),
                report=[s.orders,s.parcels,s.pieces,s.review,s.labels,s.split,s.merged,*s.sent],
                chains=chains,captured=len(frames),printed=0,trace=d.trace,size=[win.width(),win.height()])
