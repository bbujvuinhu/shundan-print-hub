"""Manual text replaces the entire page or nothing. No OCR or printer needed."""
from copy import deepcopy

import pytest

from src.history_db import HistoryDB
from src.models import WaybillRecord
from src.reprocess import apply_manual_override

BLUE = "商品名称：围裙 SKU：007-A 规格：蓝色 数量：2件"
RED = "商品名称：围裙 SKU：007-A 规格：红色 数量：3件"


def test_manual_counts_are_independent_of_the_total():
    r = WaybillRecord(page_index=1, file_sha256="a"*64)
    apply_manual_override(r, {"product_info": BLUE + "\n\n" + RED + "；合计 5 件"})
    assert [(i.sku, i.specification, i.quantity, i.unit) for i in r.items] == [
        ("007-A", "蓝色", 2, "件"), ("007-A", "红色", 3, "件")]
    assert r.sku == "007-A" and r.manual_verified and not r.goods_review
    apply_manual_override(r, {"product_info": (BLUE + ";" + RED + "\n共计5件").replace("件", "双")})
    assert [(i.quantity, i.unit) for i in r.items] == [(2, "双"), (3, "双")]
    apply_manual_override(r, {"product_info": BLUE + "\n" + RED.replace("件", "套")})
    assert [i.unit for i in r.items] == ["件", "套"]
    apply_manual_override(r, {"product_info": ""})
    assert not r.items and not r.sku and r.product_issue == "人工留空"


@pytest.mark.parametrize("text", [
    "合计5件", "???", "； ;", "   ", "数量：3件", "备注：轻放", "商品名称：数量：3件",
    BLUE + "\n" + RED + "\n合计4件", BLUE + "\n合计2套", BLUE + "\n合计2件\n" + RED,
    BLUE + "\n" + RED.replace("件", "套") + "\n合计5件",
    BLUE + "\n" + BLUE, BLUE + "\n" + BLUE + "\n合计4件",
    BLUE + "\n" + BLUE.replace("2件", "3件") + "\n合计5件",
    BLUE + "\nSKU：002-C\n" + RED, BLUE + "\n纸杯\n" + RED,
    BLUE + "\n收件人：演练甲\n" + RED, BLUE + "；序号：3；" + RED,
    BLUE + "\n" + RED[:-2], BLUE + "\n" + RED[:-1] + "斤",
    BLUE + " 数量：3件", BLUE + "\n合计2件\n合计2件", BLUE + "\n合计2 0件",
    BLUE.replace("2件", "0件"), BLUE.replace("2件", "2.5件"), BLUE.replace("蓝色", ""),
    BLUE.replace("007-A", ""), BLUE + " 3件", BLUE + "共5件", BLUE + "\n小计2件",
    BLUE + "\n合计2件 备注：", BLUE.replace("蓝色", "蓝色 规格：红色"),
])
def test_invalid_manual_text_does_not_commit_any_field(tmp_path, text):
    r = WaybillRecord(page_index=1, file_sha256="a"*64, carrier="圆通",
                      tracking_no="YT0000000800111", source_path=str(tmp_path/"demo.xps"))
    with HistoryDB(tmp_path/"demo.sqlite") as db:
        db.record_received_batch([r])
        apply_manual_override(r, {"product_info": BLUE}, db)
        before = deepcopy(vars(r)), db.get_page(r.page_id)
        with pytest.raises(ValueError, match="第.*行"):
            apply_manual_override(r, {"product_info": text, "order_remark": "改动",
                                      "tracking_no": "YT0000000800222"}, db)
        assert (vars(r), db.get_page(r.page_id)) == before
        assert db.load_active_pages()[0].items == r.items
