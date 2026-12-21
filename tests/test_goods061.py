from pathlib import Path
import pytest
from src.dispatch import ShippingDesk
from src.erp_import import ErpColumnMapping, merge_erp_into_records
from src.history_db import HistoryDB
from src.mdparse import parse_file
from src.models import WaybillRecord, ProductItem
from src.reprocess import apply_manual_override
from src.ui.dispatch_smoke import _synthetic


def test_five_reasons_and_original_page(tmp_path):
    source,_ = _synthetic(tmp_path/"labels")
    blank = parse_file(source, enable_ocr=False)[0]
    unread = WaybillRecord(tracking_no="YT0000000000002", product_issue="图片文字置信度低，请核对原件")
    count = WaybillRecord(items=[ProductItem("毛巾",sku="009")])
    conflict = WaybillRecord(product_issue="同运单跨店铺或平台冲突")
    missing = WaybillRecord(tracking_no="YT0000000000001")
    for page, reason, action in [(blank,"未印商品","补装箱表"),(unread,"疑似漏读","局部重读"),
                                  (count,"件数缺失","核对件数"),(conflict,"关联冲突","核对归属"),
                                  (missing,"证据不足","补装箱表")]:
        assert page.goods_review and page.goods_reason == reason and page.goods_action == action
    assert not blank.items and count.items[0].quantity is None
    with HistoryDB(tmp_path/"db") as db:
        db.record_received_batch([blank])
        again = db.load_active_pages()[0]
        assert again.goods_reason == "未印商品" and again.page_index == 1 and again.product_source


def test_erp_code_is_not_a_name_and_cannot_change_printed_record():
    a = WaybillRecord(tracking_no="YT0000000000001")
    b = WaybillRecord(tracking_no="YT0000000000002", print_status="已打印")
    mapping = ErpColumnMapping("单号","商品","编码","件数")
    merge_erp_into_records([a,b],[{"单号":a.tracking_no,"编码":"001","件数":"2"},
                                  {"单号":b.tracking_no,"商品":"毛巾","编码":"009","件数":"2"}],mapping)
    assert a.goods_review and not any(i.name for i in a.items)
    assert not b.items and not b.sku


def test_printed_and_archived_cannot_be_edited_even_if_batch_still_pending(tmp_path):
    with HistoryDB(tmp_path/"db") as db:
        rec = WaybillRecord(page_index=1, tracking_no="YT0000000000001", print_status="已打印")
        db.record_received_batch([rec])
        with pytest.raises(ValueError):
            apply_manual_override(rec,{"product_info":"茶杯×2"},db)
        assert not db.load_active_pages()[0].items


def test_manual_clear_and_old_manual_columns_survive_reconciliation(tmp_path):
    with HistoryDB(tmp_path/"db") as db:
        desk = ShippingDesk(db)
        a,b = (WaybillRecord(page_index=i, tracking_no="YT"+str(i).zfill(13),carrier="圆通") for i in (1,2))
        db.record_received_batch([a,b])
        apply_manual_override(a,{"items":[]},db)
        db.update_page_manual_overrides(b.page_id,{"product_info":"","items":[]})
        for p in [a,b]:
            desk.ingest([dict(platform="演示",shop="甲",order="A",carrier="圆通",tracking=p.tracking_no,
                              location="A01",product="茶杯",sku="0001",qty="2",source="装箱表")])
        assert not desk.reconcile(db.load_active_pages())
        assert all(not r.items for r in db.load_active_pages())
        assert all(p["issue"] for p in desk.pending(db.load_active_pages()))
