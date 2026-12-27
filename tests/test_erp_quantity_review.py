"""An order-list match cannot silently resolve a competing unit, name or quantity."""
from copy import deepcopy

import pytest

from src.erp_import import ErpColumnMapping,merge_erp_into_records
from src.models import ProductItem,WaybillRecord
from tests.test_archived_quantity import sample
from tests.test_queue015 import desk


def previous():
    return WaybillRecord(tracking_no="001234567890123456",product_source="局部识别",
        product_issue="疑似漏读，商品行未读全",
        items=[ProductItem(name="手套",sku="009",quantity=6,unit="双")])


def merge(record,name,qty):
    return merge_erp_into_records([record],
        [dict(单号=record.tracking_no,商品=name,编码="009",数量=qty)],
        ErpColumnMapping("单号","商品","编码","数量"))


@pytest.mark.parametrize("name,qty",[
    ("手套","7双"),("手套","6套"),("雨衣","6双"),("手套",""),
    ("手套","不详"),("手套","6"),("","6双"),
])
def test_disagreement_or_incomplete_evidence_keeps_hold(name,qty):
    record=previous()
    old=deepcopy(record)
    assert merge(record,name,qty)==(0,1)
    assert record.goods_review and record.product_source==old.product_source
    assert record.items==old.items and not record.erp_qty and not record.erp_product


def test_single_order_row_cannot_account_for_two_equal_printed_lines():
    record=previous()
    record.items.append(deepcopy(record.items[0]))
    assert merge(record,"手套","6双")== (0,1)
    assert record.goods_review and not record.erp_product


def test_verified_matching_rows_and_blank_page_can_merge():
    for record in [previous(),WaybillRecord(tracking_no=previous().tracking_no)]:
        assert merge(record,"手套","6双")== (1,1)
        assert not record.goods_review and record.erp_qty=="6双"
        item,=record.items
        assert (item.name,item.sku,item.quantity,item.unit)==("手套","009",6,"双")


@pytest.mark.parametrize("flag",["manual_verified","quantity_issue","is_archived_reloaded"])
def test_protected_page_is_unchanged_even_with_matching_counts(flag):
    r=previous()
    setattr(r,flag,"旧单数量待核" if flag=="quantity_issue" else True)
    old=deepcopy(r)
    assert merge(r,"手套","6双")== (0,1)
    assert r==old


def test_file_import_keeps_unit_dispute_visible_after_reload(desk,tmp_path):
    db,r=sample(desk)
    r.items=previous().items
    r.product_source="局部识别"
    r.product_issue=previous().product_issue
    db.upsert_pages_batch([r])
    source=tmp_path/"order.csv"
    for unit,expected in [("套",0),("双",1)]:
        source.write_text("运单号,商品名称,SKU,数量\n"+r.tracking_no+",手套,009,6"+unit+"\n",
                          encoding="utf-8-sig")
        assert desk.import_erp_file(source,interactive=False)==(expected,1)
        saved=next(i for i in db.load_active_pages() if i.page_id==r.page_id)
        assert saved.items[0].unit=="双" and saved.items[0].quantity==6
        assert bool(saved.goods_review)==(not expected)
        assert saved.erp_qty==("6双" if expected else "")
    assert not desk.sent
