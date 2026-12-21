"""只造隔离台账。没有发货动作，没有模拟正式权限。"""
from datetime import datetime,timedelta
from contextlib import closing
import json,sqlite3
import pytest
from src import runtime
from src.dispatch import ShippingDesk,assignment
from src.history_db import HistoryDB
from src.work_tasks import interpret

AT=datetime(2026,12,18,13,5,7)
DAY="2026-12-18"

@pytest.fixture
def ledger(tmp_path):
    assert not runtime.formal()
    with HistoryDB(tmp_path/"演练.sqlite") as db:
        ShippingDesk(db)
        yield db


def row(order="01",name="围巾",qty=1,store="夏日店",line="01"):
    return dict(platform="模拟",shop=store,order=order,sku="A"+name,product=name,spec="蓝",qty=str(qty),
                packing="1",line=line,location="A1",carrier="圆通",parcel="",tracking="")


def put(db, tag, groups, events, status="已发",created=None):
    with db.batch_transaction() as con:
        parcels=[]
        for i,group in enumerate(groups,1):
            tracking=f"YT{tag:010}{i:03}"
            items=[dict(r,tracking=tracking,parcel=str(i),_id=f"test_{tag}_{i}_{n}") for n,r in enumerate(group)]
            key=assignment(items[0])
            page=f"pg_{tag}_{i}"
            parcels.append(dict(page_id=page,key=key,items=items,issue=""))
            con.execute("INSERT INTO dispatch_lock VALUES(?,?,?,?)",(key,str(tag),page,i))
        con.execute("INSERT INTO dispatch_batch VALUES(?,?,?,?,?,?)",
                    (str(tag),f"合成班次{tag}",created or "2026-12-10T00:00:00","[]",json.dumps(parcels),status))
        for i,(kind,at,*key) in enumerate(events):
            con.execute("INSERT INTO dispatch_event VALUES(?,?,?,?,?)",
                        (f"{tag}-{i}",str(tag),key[0] if key else "",kind,at))
    return parcels


def read(db):
    from src.shipped import read_today
    before=db._conn.total_changes
    result=read_today(db,AT)
    assert db._conn.total_changes==before
    return result


def test_empty_and_no_inference(ledger):
    assert "本试用库暂无已发记录，未查询正式库" in read(ledger).headline
    for i,kind in enumerate(["已打印","核验打印","预检","打印结果未知","补打","已导出","未提交"]):
        put(ledger,i,[[row()]],[(kind,AT.isoformat())],"已打印" if i<2 else "待发")
    snap=read(ledger)
    assert not snap.lines and "0 件" not in snap.headline and DAY in snap.date
    assert not runtime.formal()


def test_scope_split_combine_day_and_repetition(ledger):
    stamp="2026-12-18T00:00:00"
    put(ledger,1,[[row(qty=2)],[row(qty=3),row("02","手套",qty=1)]],
        [("已打印","2026-12-17T23:50:00"),("已发",stamp),("补打",AT.isoformat()),("已发",AT.isoformat())])
    put(ledger,2,[[row(store="分店",qty=4)]],[("已发",AT.isoformat())])
    put(ledger,3,[[row(qty=99)]],[("已发","2026-12-17T23:59:59"),("已发",stamp),("补打",stamp)])
    put(ledger,4,[[row(qty=99)]],[("已发",stamp),("撤销发货",AT.isoformat())],"待发")
    put(ledger,5,[[row(qty=99)]],[("已发",stamp),("冲正",AT.isoformat())],"已冲正")
    snap=read(ledger)
    assert (snap.orders,snap.packages,snap.units,snap.batches)==(3,3,10,2)
    assert len(snap.goods)==2 and sum(snap.goods.values())==10 and not snap.warnings
    assert {x.batch for x in snap.lines}=={"合成班次1","合成班次2"}
    assert "模拟" in snap.scope and "10 件" in snap.headline
    assert snap.lines[0].at==stamp
    assert read(ledger)==snap


def test_missing_conflicted_partial_and_invalid_evidence(ledger):
    stamp=AT.isoformat()
    put(ledger,1,[[row()]],[])
    put(ledger,2,[[row()]],[("已发","坏日期")])
    put(ledger,3,[[row()]],[("已发",stamp)],"已打印")
    put(ledger,4,[[row()]],[("已发",stamp,"partial")])
    put(ledger,5,[[row(qty=0)]],[("已发",stamp)])
    put(ledger,6,[[row()]],[("已发",stamp)])
    put(ledger,7,[[row()]],[("已发",stamp),("撤销",stamp)])
    put(ledger,8,[[row(),row()]],[("已发",stamp)])
    put(ledger,9,[[row(order="09",qty=6)]],[("已发",stamp)])
    with ledger.batch_transaction() as con:
        con.execute("DELETE FROM dispatch_lock WHERE batch='6'")
    snap=read(ledger)
    assert snap.units==6 and len(snap.warnings)==8
    assert "无法核实" in snap.headline and "已核实部分" in snap.headline


def test_late_reversal_reissue_and_unknown_action(ledger):
    put(ledger,10,[[row(qty=9)]],[("已发","2026-12-17T15:30:01"),("冲正","2026-12-17T17:00:01"),
                              ("已发",AT.isoformat())])
    put(ledger,11,[[row(qty=111)]],[("已发",AT.isoformat()),("部分作废",AT.isoformat())])
    snap=read(ledger)
    assert snap.units==9 and len(snap.warnings)==1


def test_read_does_not_create_missing_db(tmp_path):
    from src.shipped import read_today
    from types import SimpleNamespace
    db=SimpleNamespace(db_path=tmp_path/"absent.sqlite")
    assert "无法核实" in read_today(db,AT).headline
    assert not db.db_path.exists()


@pytest.mark.parametrize("text",["今天发了多少货？","今日发货汇总","今天发了多少单","帮我查一下今天的发货量",
                                   "今天发了多少货？根据实际台账汇总订单、商品及件数","今天已发多少件"])
def test_queries(text):
    assert interpret(text).op=="today"


@pytest.mark.parametrize("text",["今天发了多少货并登记已发","昨天发了多少货","查全部仓库今日销量","今天发了多少货，自动导出"])
def test_unsafe_or_outside_day(text):
    assert interpret(text).op=="choose"



def test_normal_confirmation_is_not_shipment_and_readback_uses_frozen_rows(ledger):
    from src.models import WaybillRecord
    desk=ShippingDesk(ledger)
    items=[dict(row(qty=2),tracking="YT23334444555566"),dict(row("02","杯子",3),tracking="YT22334444555566")]
    pages=[WaybillRecord(tracking_no=r["tracking"],carrier=r["carrier"],file_sha256="9"*64,page_index=i,seq=i)
           for i,r in enumerate(items,1)]
    ledger.record_received_batch(pages)
    desk.ingest(items)
    bid=desk.confirm("合成晚班",desk.pending(pages),["qty"])
    assert not read(ledger).lines
    with ledger.batch_transaction() as con:
        con.execute("UPDATE dispatch_batch SET status='已发',created=? WHERE id=?",("2026-12-17T21:31:09",bid))
        con.execute("INSERT INTO dispatch_event VALUES(?,?,?,?,?)",("only",bid,"","已发",AT.isoformat()))
    snap=read(ledger)
    assert [snap.orders,snap.packages,snap.units]==[2,2,5] and not snap.warnings
    assert snap.goods["A杯子","杯子","蓝"]==3
    assert not runtime.formal()


def test_split_no_packing_is_unverified(ledger):
    put(ledger,1,[[dict(row(),packing="")],[row()]],[("已发",AT.isoformat())])
    snap=read(ledger)
    assert len(snap.warnings)==1 and not snap.lines


def test_wrong_ledger_scope_rejected(ledger,tmp_path,monkeypatch):
    monkeypatch.setattr(runtime,"root",lambda:tmp_path/"different-trial")
    assert "无法核实" in read(ledger).headline
    assert not (tmp_path/"different-trial").exists()
