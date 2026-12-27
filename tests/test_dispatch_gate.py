"""v0.5.1 真实 Qt 入口。全程使用合成输入，未连接打印机。"""
from pathlib import Path
import pytest
from PySide6.QtWidgets import QApplication, QLabel
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from src.ui.main_window import MainWindow
from src.ui.dispatch import DispatchWindow, selected
from src.ui.dispatch_smoke import _synthetic
from src.ui.dialogs import BatchPrintConfirmDialog
from src.dispatch import summarize, DEFAULT

@pytest.fixture
def desk(tmp_path, monkeypatch):
    app=QApplication.instance() or QApplication([])
    data=tmp_path/"data"
    monkeypatch.setenv("JUHE_BASE_DIR",str(data))
    monkeypatch.setenv("SHUNDAN_ISOLATED_SMOKE_TEST","1")
    host=MainWindow(base_dir=data,enable_tray=False,enable_harvester=False,
                    auto_check_devices=False,auto_prompt_unknown=False,read_autostart=False)
    host.resize(1360,820)
    host.show()
    window=DispatchWindow(host)
    host.dispatch_window=window
    try:
        yield host,window
    finally:
        window.reject()
        host.force_quit()
        app.processEvents()

def same_wave(tmp_path,host,window):
    path,files=_synthetic(tmp_path/"example")
    assert host.load_xps_files([path],allow_duplicate_prompt=False)==11
    window.ingest_paths(files)
    bad=next(p for p in window.parcels if p["items"][0]["sku"]=="BG01" and not p["items"][0]["product"])
    window.desk.revise(bad["items"][0]["_id"],{"product":"帆布袋"})
    window.sync()
    window.refresh()
    QApplication.processEvents()
    return [p for p in window.parcels if p["issue"]]

def test_shipping_review_is_visible_even_when_printable(desk,tmp_path):
    host,window=desk
    held=same_wave(tmp_path,host,window)
    assert len(held)==2 and host.badge_safe.text()=="11" and host.badge_review.text()=="0"
    assert sum(bool(r.goods_review) for r in host.records)==2
    print("printable",host.badge_safe.text(),"tracking_review",host.badge_review.text(),"held",len(held))
    assert "可直接打印" not in {w.text() for w in host.findChildren(QLabel)}
    assert host.badge_goods.text()=="2"
    host._status_pills["goods"].click()
    assert {r.page_id for r in host.proxy_model.visible_records()}=={p["page_id"] for p in held}
    host.table_view.select_all_visible()
    assert len(host.get_selected_printable_records())==2
    assert "商品未齐 2" in host.print_selection.text()
    assert "人工核对" not in host.print_selection.text()

def test_unlinked_orders_cannot_enter_batch(desk,tmp_path):
    host,window=desk
    _,files=_synthetic(tmp_path/"source")
    window.ingest_paths(files)
    window.choose_valid()
    assert selected(window.table)==[]
    with pytest.raises(ValueError):
        window.confirm_named("不能确认")
    raw=[p for p in host.shipping.pending() if not p["issue"]]
    with pytest.raises(ValueError):
        host.shipping.confirm("不能越过关联",raw,DEFAULT)
    assert not host.shipping.batches()

@pytest.mark.usefixtures("formal_session")
def test_select_all_preflight_skips_unverified_and_reprints(desk,tmp_path):
    from PySide6.QtCore import QTimer
    host,window=desk
    held=same_wave(tmp_path,host,window)
    window.wave.setCurrentText("早班")
    key=window.confirm_named("已核早班")
    host._apply_printer_list(["隔离测试"])
    host.table_view.select_all_visible()
    result=[]
    def inspect():
        dlg=QApplication.activeModalWidget()
        try:
            if isinstance(dlg,BatchPrintConfirmDialog):
                result.append(len(dlg.get_confirmed_records()))
                dlg.chk_skip_shipping.click()
                result.append(len(dlg.get_confirmed_records()))
                dlg.chk_authorize_risk.click()
                result.append(len(dlg.get_confirmed_records()))
        finally:
            if dlg is not None:
                dlg.reject()
    QTimer.singleShot(10,inspect)
    host.btn_print.click()
    assert result==[5,5,11]
    host.shipping.event(key,"已打印")
    result.clear()
    QTimer.singleShot(10,inspect)
    host.btn_print.click()
    assert result==[0,0,11]
    assert summarize(host.shipping.batches()[0]["parcels"])==(4,5,8)
    assert len(held)==2 and not host.history_db.list_print_batches()

def test_click_close_dispatch_board_and_search(desk):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QPushButton
    host,window=desk
    host.activateWindow()
    QTest.qWait(45)
    observed=[]
    def board():
        observed.append(QApplication.activeModalWidget() is window)
        window.tabs.setCurrentIndex(3)
        btn=next(x for x in window.findChildren(QPushButton) if x.text()=="热敏画板")
        QTest.mouseClick(btn,Qt.MouseButton.LeftButton)
    QTimer.singleShot(40,board)
    QTest.mouseClick(host.btn_dispatch,Qt.MouseButton.LeftButton)
    QTest.qWait(40)
    assert observed==[True] and not window.isVisible() and host.page_stack.currentIndex()==5
    print("active after board",host.isActiveWindow())
    QTest.mouseClick(host.nav_btn_workbench,Qt.MouseButton.LeftButton)
    QTest.qWait(40)
    QTest.keyClick(host.table_view,Qt.Key.Key_F,Qt.KeyboardModifier.ControlModifier)
    QTest.qWait(40)
    assert host.edt_search.hasFocus()
    QTimer.singleShot(40,window.reject)
    QTest.mouseClick(host.btn_dispatch,Qt.MouseButton.LeftButton)
    QTest.qWait(40)
    QTest.keyClick(host.table_view,Qt.Key.Key_F,Qt.KeyboardModifier.ControlModifier)
    QTest.qWait(40)
    assert host.edt_search.hasFocus()

def test_labels_only_group_and_late_match_without_inventing_fields(desk,tmp_path):
    from openpyxl import load_workbook
    from src.models import WaybillRecord,ProductItem
    from src.dispatch import ShippingDesk
    from src.history_db import HistoryDB
    host,window=desk
    records=[]
    for i,(name,spec,qty) in enumerate([("帆布袋","白",2),("收纳袋","小",1),("帆布袋","白",1),
                                          ("帆布袋","黑",2),("","",None),("帆布袋","白",None)],1):
        records.append(WaybillRecord(file_sha256="d"*64,page_index=i,carrier="圆通",seq=i,
            tracking_no="YT"+str(i).zfill(13),items=[ProductItem(name=name,specification=spec,quantity=qty)] if name else []))
    host.history_db.record_received_batch(records)
    host.table_model.set_records(records)
    window.refresh()
    raw=host.shipping.label_preview(records)
    assert len(raw)==6 and sum(not p["issue"] for p in raw)==4
    assert [p["page_id"] for p in raw]==[p["page_id"] for p in host.shipping.label_preview(records[::-1])]
    assert [p["group"] for p in raw[:4]].count(next(p["group"] for p in raw if p["page_id"]==records[0].page_id))==2
    dest=tmp_path/"preview.xlsx"
    window.export_preview_to(dest)
    wb=load_workbook(dest,read_only=True)
    try:
        rows=list(wb["商品明细"].values)[1:]
        assert len(rows)==4 and sum(r[6] for r in rows)==6
        assert all(not r[7] and not r[8] and not r[9] and "待关联" in r[0] for r in rows)
        assert wb["整理运单"].max_row==5 and wb["待核"].max_row==3
        assert all(row[2].data_type=="s" for row in wb["整理运单"].iter_rows(min_row=2))
    finally:
        wb.close()
    assert not host.shipping.pending() and not host.shipping.batches()
    with pytest.raises(ValueError):
        host.shipping.confirm("预览",raw[:4],DEFAULT)
    host.shipping.assign_source([r.page_id for r in records],"淘宝","甲")
    stand=host.shipping.label_preview(records)
    item=next(p["items"][0] for p in stand if p["page_id"]==records[0].page_id)
    host.shipping.save("alias",item["_alias"],{"sku":"BG01","location":"A01"})
    mapped=host.shipping.label_preview(records)
    assert sum(p["items"][0]["sku"]=="BG01" for p in mapped if not p["issue"])==2
    assert not records[0].items[0].sku
    base=dict(platform="淘宝",shop="甲",carrier="圆通",order="01",tracking=records[0].tracking_no,
              product="帆布袋",spec="白",qty="2",source="装箱表")
    assert host.shipping.ingest([base,dict(base,order="02",tracking=records[2].tracking_no,shop="乙",qty="1")])==2
    window.sync()
    window.refresh()
    assert summarize(window.parcels)==(1,1,2)
    assert len(host.shipping.label_preview(host.records))==4
    assert "冲突" in host.table_model.get_record(records[2].page_id).goods_review
    assert host.shipping.ingest([base])==0
    assert not host.shipping.batches()

def test_manual_conflict_badge_and_release(desk,tmp_path):
    from src.reprocess import apply_manual_override
    from tests.test_goods import fixture
    host,window=desk
    assert host.load_xps_files([fixture(tmp_path/"label.xps")],allow_duplicate_prompt=False)==1
    record=host.records[0]
    apply_manual_override(record,{"product_info":"茶杯 【2件】"},host.history_db)
    host.table_model.update_record_in_place(record)
    assert not record.goods_review and record.manual_verified
    row=dict(platform="淘宝",shop="甲",carrier=record.carrier,order="01",tracking=record.tracking_no,
             sku="BG01",product="毛巾",qty="1",location="A01",source="装箱表")
    assert host.shipping.ingest([row])==1
    window.sync()
    window.refresh()
    assert "冲突" in window.parcels[0]["issue"]
    assert host.badge_goods.text()=="1" and "冲突" in record.goods_review
    host._status_pills["goods"].click()
    assert list(host.proxy_model.visible_records())==[record]
    assert not selected(window.table)
    host.shipping.revise(window.parcels[0]["items"][0]["_id"],{"product":"茶杯","qty":"2"})
    window.sync()
    window.refresh()
    assert host.badge_goods.text()=="0" and not list(host.proxy_model.visible_records())
    assert host.records[0].manual_verified and not host.records[0].goods_review

@pytest.mark.parametrize("order_first",[False,True])
def test_restart_duplicate_and_retry_keep_order_and_manual(tmp_path,order_first):
    from src.dispatch import ShippingDesk
    from src.history_db import HistoryDB
    from src.reprocess import apply_manual_override, reprocess_page
    from src.mdparse import parse_file
    path,files=_synthetic(tmp_path/"inputs")
    records=parse_file(path,enable_ocr=False)
    rows=[dict(platform="淘宝",shop="甲",carrier="圆通",order="01",tracking=records[0].tracking_no,
               product="帆布袋",sku="BG01",spec="白",qty="2",location="A01",source="装箱表")]
    with HistoryDB(tmp_path/"local.db") as db:
        service=ShippingDesk(db)
        if order_first:
            assert service.ingest(rows)==1
            assert service.pending([])[0]["issue"]
        db.record_received_batch(records)
        apply_manual_override(records[1],{"product_info":"茶杯 【3件】"},db)
        apply_manual_override(records[2],{"product_info":""},db)
        if not order_first:
            assert len(service.label_preview(records))==11
            assert service.ingest(rows)==1
        assert len(service.reconcile(records))==1
        assert service.ingest(rows)==0
    with HistoryDB(tmp_path/"local.db") as db:
        service=ShippingDesk(db)
        pages=db.load_active_pages()
        for p in pages[:3]:
            reprocess_page(p,db,enable_ocr=False)
        pages=db.load_active_pages()
        assert pages[0].product_source=="订单表" and pages[0].items[0].sku=="BG01" and pages[0].items[0].quantity==2
        assert pages[1].manual_verified and pages[1].items[0].name=="茶杯" and pages[1].items[0].quantity==3
        assert pages[2].manual_verified and not pages[2].items
        assert service.ingest(rows)==0 and summarize(service.pending(pages))==(1,1,2)
        assert len(service.label_preview(pages))==10 and not service.batches()

def test_same_tracking_store_conflict_and_stale_export(desk,tmp_path):
    from tests.test_goods import fixture
    host,window=desk
    path=fixture(tmp_path/"label.xps","商品名称：茶杯 【2件】")
    assert host.load_xps_files([path],allow_duplicate_prompt=False)==1
    window.refresh()
    first=host.records[0]
    assert len(window.labels)==1 and not window.labels[0]["issue"]
    row=dict(platform="淘宝",shop="甲",carrier=first.carrier,order="001",tracking=first.tracking_no,
             sku="C01",product="茶杯",qty="2",location="A01",source="装箱表")
    assert host.shipping.ingest([row,dict(row,shop="乙",order="002")])==2
    target=tmp_path/"stale.xlsx"
    with pytest.raises(ValueError,match="面单已变化"):
        window.export_preview_to(target)
    assert not target.exists()
    window.sync()
    window.refresh()
    window.choose_valid()
    assert len(window.parcels)==1 and "跨店" in window.parcels[0]["issue"]
    assert not selected(window.table) and not window.labels
    assert host.badge_goods.text()=="1" and host.shipping.print_review(host.records)=={first.page_id}
    assert not host.shipping.batches()
    with pytest.raises(ValueError):
        window.confirm_named("错误跨店合单")

def test_partial_scale_and_ordered_preview_keep_confirmed_slots(desk,tmp_path):
    host,window=desk
    same_wave(tmp_path,host,window)
    window.wave.setCurrentText("早班")
    window.confirm_named("早班")
    pages=[p["page_id"] for p in window.logs[0]["parcels"]]
    with pytest.raises(ValueError):
        host.shipping.assign_source(pages,"平台","另店")
    assert not host.shipping.settings("label_source")
    assert [r.page_id for r in host.shipping.print_order(host.records) if r.page_id in pages]==pages
    assert not host.shipping.label_preview(host.records)
    assert all(r.page_id not in host.shipping.print_review(host.records) for r in host.records if r.page_id in pages)
