"""UI handoff uses a memory spool and a fresh, isolated database."""
from copy import deepcopy
from threading import Event
from pathlib import Path
import pytest
from src import book,book_local,manifest,ocr_engine,reader,goods_review
from src.models import WaybillRecord,ProductItem
from src.mdparse import parse_product_items
from src.image_xps import product_lines
from src.detail_sheet import check_names
from src.page_evidence import Word,Sheet
from src.recognition_cloud import CloudError
from tests.test_queue015 import desk,click,select,settle,header,wait
from tests.test_book016 import remove_dup
from src.ui.accept091 import until


@pytest.mark.parametrize("name,spec,n", [("玻璃壶","白",1),("帆布袋","灰色",2),("围巾","蓝",11)])
def test_single_quantity(name,spec,n):
    line=f"商品名称 ： {name}（ {spec} ）　计 {n} 件 SKU：001-A"
    r=WaybillRecord()
    result=product_lines([line],r)[0]
    assert result==parse_product_items([line])[0]
    it,=result
    assert (it.name,it.sku,it.specification,it.unit,it.quantity,it.text)==(name,"001-A",spec,"件",n,line)
    assert not product_lines([line],r,exact=False)[0]


@pytest.mark.parametrize("line",[
    "计1件","共计2件","总计3件","商品名称：共计2件","商品名称：茶杯合计2件","地址：浙江省杭州市计2件",
    "商品名称：收件地址计2件","商品名称：页脚计3件","商品名称：茶杯、毛巾计2件",
    "商品名称：茶杯 毛巾计2件","商品名称：茶杯与毛巾计2件","商品名称：茶杯【3件】计2件",
    "商品名称：茶杯（白）计2箱","商品名称：茶杯（白）计2件/3双","商品名称：茶杯（白）计0件",
    "商品名称：茶杯（白）计2件\n商品名称：毛巾","商品名称：茶杯（白）计2件\n合计3件"])
def test_no_loose_fallback(line):
    assert not product_lines(line.splitlines(),WaybillRecord())[0]
    assert not parse_product_items(line)[0]


def test_reader_and_model_evidence():
    line="商品名称：毛巾（白）计 2 件"
    assert goods_review.validate(line,line,dict(line=line,name="毛巾",spec="白",qty=2)).quantity==2
    with pytest.raises(CloudError):
        goods_review.validate(line,line,dict(line=line,name="毛巾",spec="白",qty=3))
    with pytest.raises(CloudError):
        goods_review.validate(line.replace("件","双"),line)
    p=Sheet(1000,1000,"XPS")
    p.add(line,(20,630,720,682),.999,"CPU")
    assert reader.proof(p)[0][0].item.quantity==2
    p.add("商品名称：手套",(20,720,720,760),.999,"CPU")
    assert not reader.proof(p)[0]
    p.words=[]
    p.add(line,(20,890,720,934),.999,"CPU")
    assert not reader.proof(p)[0]
    assert reader.combine([ProductItem("毛巾",unit="双")],
                          [reader.Line(goods_review.validate(line,line),"")],reader.NAMES)[1]


def test_sku_name_conflict_without_rewrite():
    r=WaybillRecord(items=[ProductItem("小毛巾","00-A","蓝色",2,"件")])
    assert not check_names(r,["商品名称：小·毛巾SKU：00-A规格：蓝色数量：2件"])
    assert not check_names(r,["商品名称：小毛币SKU：0-A规格：蓝色数量：2件"])
    assert check_names(r,["商品名称：小毛币SKU：00-A规格：蓝色数量：2件"])
    assert r.items[0].name=="小毛巾" and "冲突" in r.product_issue


def test_release_on_early_print_and_protect_sent(desk):
    w=desk
    remove_dup(w)
    db=w.history_db
    r=w.records[4]
    r.product_issue="待补识别"
    db.upsert_page(r,sort_order=5)
    old=db.get_page(r.page_id)["field_version"]
    stale=deepcopy(r)
    stale._committed_field_version=old
    key=(r.file_sha256,r.page_index,"roi")
    manager=ocr_engine.get_default_ocr_manager()
    manager.cache_put(key,"cached")
    manager.cache_put(("other",1,"roi"),"keep")
    w._active_session_hashes.add(r.file_sha256)
    select(w,4)
    w.book.search.setText("无匹配")
    w.book.toggle()
    click(w.btn_direct)
    settle(w)
    assert w.book.isVisible() and w.book.run and len(w.book.rows)==1
    assert len(w.records)==len(db.load_active_pages())==4
    assert not db.get_page(r.page_id)["is_active"] and not db.pending_document_page(r.page_id)
    assert r.file_sha256 not in w._active_session_hashes and Path(r.source_path).exists()
    assert manager.cache_get(key) is None and manager.cache_get(("other",1,"roi"))=="keep"
    assert "待补识别" not in db.get_page(r.page_id)["parsed_snapshot_json"]
    assert w.book.totals["pending"]==1 and w.book.totals["goods"]==0
    run=w.book.run
    w._on_async_ocr_backfill_page_ready("late",r.page_id,stale)
    w._on_async_print_finished("again",dict(batch_id=run,ok=True,verification={"ok":True}))
    assert not w.table_model.get_record(r.page_id) and len(w.sent)==len(book.snapshot(db))==1
    row=w.book.rows[0]
    _,version=book_local.source(db,row)
    click(w.book.all)
    click(w.book.send)
    with pytest.raises(ValueError):book_local.correct(db,row,version,0,("茶杯","白","3"))
    assert book.snapshot(db)[0]["state"]=="已发" and not book.snapshot(db)[0]["goods"]


def test_rollback_retry_no_reprint(desk,monkeypatch):
    w=desk
    remove_dup(w)
    db=w.history_db
    select(w,0)
    selected=w.records[0]
    real=db.archive_pages_to_completed
    def fail(*args,**kw):
        real(*args,**kw)
        raise OSError("simulated fault before commit")
    monkeypatch.setattr(db,"archive_pages_to_completed",fail)
    click(w.btn_direct)
    settle(w)
    assert len(w.records)==5 and db.get_page(selected.page_id)["is_active"]
    assert db.count_completed_tasks()==0 and len(w.book.unfinished)==1
    monkeypatch.setattr(db,"archive_pages_to_completed",real)
    click(w.nav_btn_ledger)
    click(w.book.retry)
    assert len(w.sent)==db.count_completed_tasks()==len(book.snapshot(db))==1
    assert not db.get_page(selected.page_id)["is_active"]
    assert w.book.isVisible() and len(w.records)==4



def test_local_pack_installed_but_timeout(monkeypatch,tmp_path):
    worker=tmp_path/"synthetic_worker.exe"
    worker.touch()
    monkeypatch.setattr(ocr_engine,"find_ocr_pack_worker",lambda:(tmp_path,worker))
    monkeypatch.setattr(ocr_engine,"is_local_rapidocr_installed",lambda:False)
    def timeout(*a,**kw):
        raise TimeoutError()
    monkeypatch.setattr(ocr_engine.PersistentRapidOcrPackWorker,"send_command",timeout)
    manager=ocr_engine.OcrEngineManager()
    assert "失败" not in manager.detect_engine().detail
    for _ in range(2):
        assert not manager.recognize_image_bytes(goods_review.test_png(),allow_winrt_fallback=False).ok
    status=manager.detect_engine()
    assert manager.pack_failures==2 and "失败" in status.engine_label
    assert "2 次" in status.detail and "本机自测" in status.detail and "就绪" not in status.detail



def test_edit_totals_reversal_and_export(desk,tmp_path):
    from src import shipped
    from openpyxl import load_workbook
    w=desk
    remove_dup(w)
    db=w.history_db
    select(w,4)
    click(w.btn_direct)
    settle(w)
    row,=book.snapshot(db)
    proof=manifest.load(db,row["run"])
    _,version=book_local.source(db,row)
    book_local.correct(db,row,version,0,("茶杯","白","3"))
    assert book.mark(w.shipping,book.snapshot(db))==1
    for _ in range(2):
        current=book.snapshot(db)
        assert book.counts(current)["units"]==3
        report=shipped.read_today(db)
        assert (report.packages,report.units)==(1,3) and not report.warnings
        assert report.lines[0].product=="茶杯"
        assert book.mark(w.shipping,current,True)==1
        assert not shipped.read_today(db).packages
        assert book.mark(w.shipping,book.snapshot(db))==1
    assert manifest.load(db,row["run"])==proof
    target=tmp_path/"test.xlsx"
    book.export(book.snapshot(db),target,"合成")
    doc=load_workbook(target,read_only=True)
    try:
        assert list(doc["汇总"].values)[1][1:6]==(1,0,1,3,3)
        assert list(doc["发货明细"].values)[1][5]==3
        assert list(doc["商品汇总"].values)[1][5]==3
    finally:
        doc.close()
