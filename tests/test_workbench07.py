"""仅用隔离数据验证证据、排序、建议和批次事务。"""
import csv
import json
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
import pytest

from src.batch_plan import export_groups, frozen, group_plan
from src.catalog import approve, set_alias, suggestions
from src.dispatch import ShippingDesk, alias_key, sort_parcels, summarize
from src.history_db import HistoryDB
from src.models import WaybillRecord
from src.order_tables import OrderTable, import_tables
from tests.test_dispatch import line


@pytest.fixture
def desk(tmp_path):
    with HistoryDB(tmp_path/"desk.db") as db:
        yield ShippingDesk(db)


def records(desk, rows):
    pages = [WaybillRecord(tracking_no=r["tracking"], carrier="圆通", file_sha256="a"*64,
                           page_index=i, seq=i) for i,r in enumerate(rows,1)]
    desk.db.record_received_batch(pages)
    return pages


def test_profiles_require_matching_platform_and_shop(desk, tmp_path):
    source = tmp_path/"sample.csv"
    def read(shop, platform="淘宝"):
        with source.open("w",encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows([["平台","店铺","主订单号","件数","货位1","货位2"], [],
                                    [platform, shop, "00001", 2, "A01", "B01"]])
        return OrderTable.read(source)
    table = read("甲")
    profile = table.propose({})
    profile["mapping"]["location"] = "货位2"
    assert import_tables(desk,[(table,profile,{},True)],[])[0]==1
    saved = desk.settings("template")
    assert read("甲").propose(saved)["mapping"]["location"]=="货位2"
    for table in [read("乙"),read("甲","抖音"),read("")]:
        assert "location" not in table.propose(saved)["mapping"]
    raw=desk.source(1)[0]
    assert raw["order"]=="00001" and raw["_origin"]["row"]=="3" and raw["_origin"]["file"]==source.name
    with pytest.raises(ValueError,match="预览后被修改"):
        import_tables(desk,[(read("甲"),profile,{},True),(read("乙"),profile,{},True)],[])
    assert len(desk.pending())==1


def test_text_preserved_and_unsafe_number_rejected(tmp_path):
    path=tmp_path/"sheet.xlsx"
    w=Workbook()
    ws=w.active
    ws.append(["订单编号","SKU","本包装入件数"])
    ws.append([12,"0011",2])
    ws["A2"].number_format="000000"
    w.save(path)
    t=OrderTable.read(path)
    row=t.mapped(t.propose({}),{})[0]
    assert row["order"]=="000012" and row["sku"]=="0011" and row["packing"]=="1"
    ws["A2"]=10**16
    w.save(path)
    with pytest.raises(ValueError,match="长编号"):
        OrderTable.read(path)
    w.close()


def test_split_and_merge_need_explicit_evidence(desk):
    desk.ingest([line(1),line(2,source="订单表"),line(3,order="002",source="订单表"),
                 line(3,order="003"),line(4,order="004",parcel="1"),line(5,order="004",parcel="1")])
    p=desk.pending()
    assert len(p)==5 and all(x["issue"] for x in p)
    assert all("拆单" in x["issue"] for x in p[:2]) and "合包" in p[2]["issue"]
    assert all("冲突" in x["issue"] for x in p[-2:])
    desk.revise(2,{"location":"A02"})
    assert all("拆单" in x["issue"] for x in desk.pending()[:2])


def test_late_packing_evidence_and_replay(desk):
    rows=[line(i,source="订单表") for i in (1,2)]
    assert desk.ingest(rows)==2
    assert summarize(desk.pending())==(0,0,0)
    assert desk.ingest([line()])==0 and summarize(desk.pending())==(0,0,0)
    assert desk.ingest([line(2)])==0 and summarize(desk.pending())==(1,2,4)
    assert desk.ingest(rows)==0 and summarize(desk.pending())==(1,2,4)
    assert desk.source(1)[0]["source"]=="订单表" and desk.source(1)[1]["source"]=="装箱表"


def test_group_by_scope_never_splits_parcel(desk):
    rows=[line(1),line(2,shop="乙"),line(1,order="002",sku="002")]
    pages=records(desk,rows[:2])
    desk.ingest(rows)
    plan=group_plan(desk.pending(pages),fields=("platform","shop"))
    assert len(plan)==2 and [len(group) for name,group in plan]==[1,1]
    assert len(plan[0][1][0]["items"])==2


def test_missing_quantity_requires_a_unique_nonmanual_match(desk):
    from src.models import ProductItem
    pages=records(desk,[line(1),line(2,order="002")])
    desk.ingest([line(1),line(2,order="002")])
    for page in pages:
        page.items=[ProductItem("帆布袋",specification="白",quantity=None)]
    pages[1].manual_verified=True
    assert [bool(p["issue"]) for p in desk.pending(pages)]==[False,True]


def test_stopped_export_never_records_success(desk,tmp_path):
    pages=records(desk,[line()])
    desk.ingest([line()])
    ids=desk.confirm_groups(group_plan(desk.pending(pages)),["qty"])
    def stop(n,total,path):
        if n==1:
            raise InterruptedError
    with pytest.raises(InterruptedError):
        export_groups(desk,ids,tmp_path,stop)
    state=json.loads(next(tmp_path.rglob("导出结果.json")).read_text("utf8"))
    assert not state["全部完成"] and "停止" in str(state) and len(state["批次"][0]["文件"])==1
    assert len(frozen(desk,ids))==1


def test_alias_review_does_not_change_manual_values(desk):
    rows=[line(i,order=str(i),product="") for i in range(1,4)]
    desk.ingest(rows+[line(4,shop="乙",product="")])
    desk.revise(1,{"product":"购物袋"})
    candidate,=suggestions(desk)
    assert candidate["impact"]==["2","3"] and not candidate["conflict"]
    assert summarize(desk.pending())==(1,1,2)
    approve(desk,candidate)
    assert summarize(desk.pending())==(3,3,6)
    key=candidate["key"]
    set_alias(desk,key,dict(candidate["value"],product="手提袋"))
    assert desk.pending()[0]["items"][0]["product"]=="购物袋"
    set_alias(desk,key)
    assert summarize(desk.pending())==(1,1,2)
    desk.revise(2,{"product":"手拿包"})
    conflicting,=suggestions(desk)
    assert conflicting["conflict"]
    for v in [candidate,conflicting]:
        with pytest.raises(ValueError):
            approve(desk,v)
    assert not desk.settings("alias")


def test_stable_sort_atomic_groups_reopen_and_failure(desk,tmp_path):
    rows=[line(i,order=str(i),wave="早班" if i%2 else "午班") for i in range(1,7)]
    pages=records(desk,rows)
    desk.ingest(rows)
    pending=desk.pending(pages)
    rule=["product","spec","qty","platform","shop","carrier"]
    assert sort_parcels(pending,rule)==pending
    assert sort_parcels(pending[::-1],rule)==pending[::-1]
    plan=group_plan(pending)
    with pytest.raises(ValueError):
        desk.confirm_groups([plan[0],(plan[0][0],plan[1][1])],rule)
    assert not desk.batches()
    with pytest.raises(ValueError):
        desk.confirm_groups([plan[0],("重复",plan[0][1])],rule)
    desk.revise(2,{"qty":"3"})
    with pytest.raises(ValueError,match="变化"):
        desk.confirm_groups(plan,rule)
    assert not desk.batches()
    ids=desk.confirm_groups(group_plan(desk.pending(pages)),rule)
    with pytest.raises(ValueError):
        desk.revise(1,{"qty":"88"})
    folder,report=export_groups(desk,ids,tmp_path)
    assert not report["全部完成"] and report["完整批数"]==0
    for b,info in zip(frozen(desk,ids),report["批次"]):
        assert "缺失" in str(info["失败"]) and len(info["文件"])==2 and b["status"]=="待发"
        path=next(folder/n for n in info["文件"] if n.endswith(".txt"))
        assert path.read_text().splitlines()==[p["items"][0]["tracking"] for p in b["parcels"]]
    with desk.db.batch_transaction() as con:
        assert con.execute("SELECT count(*) FROM dispatch_event").fetchone()[0]==0
        con.execute("UPDATE dispatch_lock SET seq=0 WHERE seq=1")
    with pytest.raises(ValueError,match="锁定"):
        export_groups(desk,ids,tmp_path)


def test_format_and_partial_write(desk,tmp_path):
    pages=records(desk,[line()])
    pages[0].source_format="RAW"
    desk.db.upsert_page(pages[0],sort_order=0,is_active=True)
    desk.ingest([line()])
    ids=desk.confirm_groups(group_plan(desk.pending(pages)),["sku"])
    with patch("src.batch_plan.export_batch",side_effect=OSError("模拟不足")):
        folder,report=export_groups(desk,ids,tmp_path)
    assert not report["全部完成"] and len(report["批次"][0]["失败"])==2
    assert "非 XPS" in str(report) and "模拟不足" in str(report)
    assert not json.loads((folder/"导出结果.json").read_text("utf-8"))["全部完成"]
