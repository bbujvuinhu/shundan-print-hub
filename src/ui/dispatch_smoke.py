"""仅在隔离模式和无业务记录的目录下生成合成面单，验证真实界面及输出。"""
from __future__ import annotations

import csv
import zipfile
from pathlib import Path
from openpyxl import Workbook,load_workbook
from PySide6.QtWidgets import QApplication
from ..paths import is_isolated_smoke_test
from ..dispatch import LABEL, map_rows, read_tabular_file, suggest, summarize
from ..mdparse import parse_file
from .dispatch import DispatchWindow, tick


def _synthetic(folder):
    folder.mkdir(parents=True,exist_ok=False)
    products={"BG01":("帆布袋","米白"),"BG02":("帆布袋","黑色"),
              "PK01":("收纳袋","小号"),"PK02":("收纳袋","大号")}
    shops={"T":("淘宝","北岸店"),"P":("拼多多","河畔店"),"D":("抖音","山林店")}
    rows=[]
    def add(n,order,sku,qty):
        product,spec=products[sku]
        platform,shop=shops[order[0]]
        return dict(platform=platform,shop=shop,order=order,carrier="圆通",tracking="YT"+str(n).zfill(13),
            parcel="B"+str(n).zfill(3),sku=sku,product=product,spec=spec,qty=str(qty),
            source="装箱表",urgent="是" if n in (4,7) else "",wave="早班" if n<=5 else "午班" if n<=9 else "待核")
    for values in [(1,"T001","BG01",2),(2,"T001","BG01",1),(3,"P001","BG01",2),(4,"D001","BG02",1),
                   (5,"P002","BG02",1),(5,"P002","PK01",1),(6,"D002","PK01",2),(7,"P003","PK01",1),
                   (8,"T002","PK02",2),(9,"T003","PK01",1),(9,"T004","PK02",3)]:
        rows.append(add(*values))
    rows[0]["product"]=""
    rows.extend([dict(add(10,"T005","PK01",1),product="",sku=""),dict(add(11,"P005","BG01",1),qty="")])
    headers=[LABEL[k] for k in rows[0]]+["状态"]
    xlsx=folder/"早班装箱表.xlsx"
    csv_file=folder/"午班装箱表.csv"
    book=Workbook()
    book.active.append(headers)
    for r in rows[:6]:
        book.active.append([*r.values(),"待打印"])
    book.save(xlsx)
    book.close()
    with csv_file.open("w",newline="",encoding="utf-8-sig") as f:
        writer=csv.writer(f)
        writer.writerow(headers)
        writer.writerows([[*r.values(),"待打印"] for r in rows[6:]])
    path=folder/"模拟面单.xps"
    with zipfile.ZipFile(path,"w",zipfile.ZIP_DEFLATED) as z:
        ns="http://schemas.microsoft.com/xps/2005/06"
        z.writestr("FixedDocumentSequence.fdseq",f'<FixedDocumentSequence xmlns="{ns}"><DocumentReference Source="/Documents/1/FixedDocument.fdoc"/></FixedDocumentSequence>')
        pages=""
        for i,number in enumerate(dict.fromkeys(r["tracking"] for r in rows),1):
            pages+=f'<PageContent Source="Pages/{i}.fpage"/>'
            z.writestr(f"Documents/1/Pages/{i}.fpage",
              f'<FixedPage Width="287" Height="491" xmlns="{ns}">'
              f'<Glyphs OriginX="10" OriginY="60" FontRenderingEmSize="11" UnicodeString="{number}"/>'
              '<Glyphs OriginX="10" OriginY="245" FontRenderingEmSize="11" UnicodeString="寄"/></FixedPage>')
        z.writestr("Documents/1/FixedDocument.fdoc",f'<FixedDocument xmlns="{ns}">{pages}</FixedDocument>')
    return path,[xlsx,csv_file]

def exercise_dispatch(win,folder:Path):
    if not is_isolated_smoke_test() or win.records or win.shipping.batches() or win.shipping.pending():
        raise ValueError("仅允许空库隔离验收")
    folder.mkdir(exist_ok=True,parents=True)
    source,files=_synthetic(folder/"合成输入")
    assert win.load_xps_files([source],allow_duplicate_prompt=False)==11
    assert not win.load_xps_files([source],allow_duplicate_prompt=False)
    assert all(r.tracking_no and not r.items for r in win.records)
    window=DispatchWindow(win)
    win.dispatch_window=window
    assert len(window.unlinked)==11 and all(p["issue"] for p in window.parcels)
    window.resize(1230,750)
    window.show()
    def snap(widget,name):
        QApplication.processEvents()
        dest=folder/"界面"
        dest.mkdir(exist_ok=True)
        assert widget.grab().save(str(dest/(name+".png")))
    assert window.ingest_paths(files)==13
    assert window.ingest_paths(files)==0
    issues=[p for p in window.parcels if p["issue"]]
    assert len(issues)==3,[p["issue"] for p in issues]
    assert all(p["page_id"] for p in window.parcels)
    correction=next(p["items"][0] for p in issues if p["items"][0]["sku"]=="BG01" and not p["items"][0]["product"])
    window.desk.revise(correction["_id"],{"product":"帆布袋"})
    window.sync()
    window.refresh()
    assert summarize(window.parcels)==(9,9,17)
    assert sum(bool(r.items) for r in win.history_db.load_active_pages())==9
    window.prompt.setText("先按商品名、同组合、店铺")
    window.preview_rule()
    window.undo()
    window.prompt.setText("加急优先，单品优先，再按商品名、同组合、规格")
    window.preview_rule()
    window.desk.save("rule","仓库顺序",window.rule)
    window.order_labels()
    window.undo()
    window.order_labels()
    window.refresh()
    window.preset.setCurrentText("仓库顺序")
    snap(window,"02-包裹分单")
    window.tabs.setCurrentIndex(1)
    snap(window,"03-商品管理")
    window.tabs.setCurrentIndex(0)
    expected={"早班":(4,5,8),"午班":(5,4,9)}
    results={}
    for name,counts in expected.items():
        window.tabs.setCurrentIndex(0)
        window.wave.setCurrentText(name)
        selected=window.checked_parcels()
        assert summarize(selected)==counts
        bid=window.confirm_named(name)
        try:
            window.desk.event(bid,"已发")
        except PermissionError:
            pass
        else:
            raise AssertionError("试用不能登记真实发货")
        assert all(batch["status"]=="待发" for batch in window.desk.batches())
    assert window.ingest_paths(files)==0
    assert len(window.parcels)==2 and all(p["issue"] for p in window.parcels)
    assert not any(r.selected for r in win.records) and not any(r.selected for r in win.history_db.load_active_pages())
    tick(window.history,True)
    snap(window,"04-批次记录")
    dest=folder/"导出样表"
    dest.mkdir(exist_ok=True)
    spreadsheets=window.export_to(dest)
    labels=window.export_to(folder,True)
    assert len(spreadsheets)==len(labels)==2
    for path,label,batch in zip(spreadsheets,labels,window.logs):
        wb=load_workbook(path,read_only=True)
        name=batch["name"]
        try:
            counts=tuple(list(wb["批次汇总"].values)[1][2:5])
            assert counts==expected[name]
            assert list(wb["批次汇总"].values)[1][5]==0
            assert sum(r[4] for r in list(wb["拣货汇总"].values)[1:])==counts[2]
            assert len(list(wb["订单对照"].values))==counts[0]+1
            detail=list(wb["发货明细"].values)[1:]
            assert sum(r[11] for r in detail)==counts[2] and sum(r[13] for r in detail)==counts[0]
            tracks=[r[0] for r in list(wb["纯运单"].values)[1:]]
            assert tracks==[p["items"][0]["tracking"] for p in batch["parcels"]]
            assert tracks==[r.tracking_no for r in parse_file(label,enable_ocr=False)]
            results[name]=counts
        finally:
            wb.close()
    window.tabs.setCurrentIndex(0)
    window.wave.setCurrentIndex(0)
    window.filter.setCurrentIndex(1)
    snap(window,"05-待核")
    window.tabs.setCurrentIndex(3)
    snap(window,"06-工具")
    window.close()
    focus=check_focus(win)
    snap(win,"01-面单列表")
    return {"focus_search":focus,"counts":results,"held":2,"reprints":0,"shipping_blocked":True,"replay_inserted":0,"xps_order_verified":True,
            "xlsx_readback":True,"rows":13,"labels":11}

def check_focus(win):
    """真实点击工具、关闭工作台，验证焦点在下一次按键之前已恢复。"""
    from PySide6.QtCore import QTimer,Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton
    from .thermal_smoke import wait_for
    win.activateWindow()
    wait_for(win.isActiveWindow)
    left=Qt.MouseButton.LeftButton
    for go_board in (True,False):
        entered=[]
        def action():
            dlg=win.dispatch_window
            if QApplication.activeModalWidget() is not dlg:
                dlg.reject()
                return
            entered.append(True)
            if go_board:
                tab=dlg.tabs.tabBar()
                QTest.mouseClick(tab,left,pos=tab.tabRect(3).center())
                control=next((w for w in dlg.findChildren(QPushButton)
                              if w.text()=="热敏画板" and w.isVisible()),None)
                if control:
                    QTest.mouseClick(control,left)
                else:
                    dlg.reject()
            else:
                QTest.keyClick(dlg,Qt.Key.Key_Escape)
        QTimer.singleShot(40,action)
        QTest.mouseClick(win.btn_dispatch,left)
        assert entered and not win.dispatch_window.isVisible()
        wait_for(win.isActiveWindow)
        if go_board:
            assert win.page_stack.currentIndex()==5 and win.nav_btn_thermal.isChecked()
            QTest.mouseClick(win.nav_btn_workbench,left)
        assert win.page_stack.currentIndex()==0 and win.nav_btn_workbench.isChecked()
        QTest.keyClick(win.table_view,Qt.Key.Key_F,Qt.KeyboardModifier.ControlModifier)
        wait_for(win.edt_search.hasFocus)
        QTest.keyClicks(win.edt_search,"BG")
        assert win.edt_search.text()=="BG"
        win.edt_search.clear()
        win.flush_pending_search()
    return True
