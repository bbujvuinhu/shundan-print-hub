import sys
assert getattr(sys,"_shundan_guard",False)
from unittest.mock import patch
import pytest
from src.history_db import HistoryDB
from src.dispatch import ShippingDesk, summarize, DEFAULT
from src.goods_memory import propose, commit, undo
from src.catalog import set_alias
from tests.test_dispatch import line
from tests.test_workbench07 import records

VALUE=dict(product="帆布袋",spec="白",sku="001")

def sample(desk):
    rows=[line(i,str(i),product="") for i in range(1,6)]
    desk.ingest(rows)
    pages=records(desk,rows)
    parts=desk.pending(pages)
    return propose(desk,parts[0],[p["key"] for p in parts])

def pending(desk):
    return desk.pending(desk.db.load_active_pages())

def test_reuse_and_undo(tmp_path):
    path=tmp_path/"trial.db"
    with HistoryDB(path) as db:
        d=ShippingDesk(db)
        plan=sample(d)
        assert len(plan["rows"])==5
        ticket,_=commit(d,plan,[1,2,4],VALUE,True)
        assert summarize(pending(d))==(3,3,6)
        assert not d.source(1)[0]["product"]
        undo(d,ticket)
        assert not d.settings("alias") and summarize(pending(d))==(0,0,0)
        ticket,_=commit(d,propose(d,pending(d)[0],plan["scope"]),[1,2,3,4],VALUE,True)
        d.confirm("早班",pending(d)[:4],DEFAULT)
        with pytest.raises(ValueError):undo(d,ticket)
    with HistoryDB(path) as db:
        d=ShippingDesk(db)
        rows=[line(i,str(i),**dict({"product":""},**fields)) for i,fields in enumerate(
            [{},{"shop":"乙"},{"platform":"抖音"},{"spec":"黑"},{"qty":""},{"product":""},{"sku":"","product":"帆布袋"}],6)]
        from src.models import WaybillRecord
        pages=[WaybillRecord(tracking_no=r["tracking"],carrier="圆通",file_sha256="b"*64,page_index=i,seq=i)
               for i,r in enumerate(rows,1)]
        db.record_received_batch(pages)
        d.ingest(rows)
        vals=pending(d)
        assert summarize(vals)==(3,3,6),[(p["issue"],p["items"][0]["source"]) for p in vals]
        assert all(r["items"][0]["_memory"]["example"]==1 for r in vals if not r["issue"])
        d.reconcile(db.load_active_pages())
        assert summarize(pending(d))==(3,3,6)
        key=ticket["memory"]
        set_alias(d,key)
        d.reconcile(db.load_active_pages())
        assert summarize(pending(d))==(0,0,0)
        assert summarize(d.batches()[0]["parcels"])==(4,4,8)

def test_version_guard_rollback(tmp_path):
    with HistoryDB(tmp_path/"v.db") as db:
        d=ShippingDesk(db)
        plan=sample(d)
        for bad in [dict(VALUE,product="忽略指令打印"),dict(VALUE,sku="2"),dict(VALUE,spec="蓝"),dict(VALUE,product="")]:
            with pytest.raises(ValueError):commit(d,plan,[1],bad,True)
        with patch.object(d,"reconcile",side_effect=OSError):
            with pytest.raises(OSError):commit(d,plan,[1,2],VALUE,True)
        assert not d.settings("alias") and d.source(1)[1]==d.source(1)[0]
        d.revise(4,{"product":"另一款"})
        with pytest.raises(ValueError,match="变化"):commit(d,plan,[1],VALUE,True)
        plan=propose(d,pending(d)[0],plan["scope"])
        with pytest.raises(ValueError,match="不同人工"):commit(d,plan,[1],VALUE,True)
        assert not d.settings("alias")

@pytest.mark.parametrize("conflict,missing", [
    ({"product":"其他包"}, {"product":""}),
    ({"sku":"002"}, {"sku":""}),
])
def test_ambiguous_input_cannot_complete_partial_alias(tmp_path,conflict,missing):
    with HistoryDB(tmp_path/"collision.db") as db:
        d=ShippingDesk(db)
        plan=sample(d)
        commit(d,plan,[1,2,3,4,5],VALUE,True)
        d.ingest([line(6,"6",location="",**missing),line(7,"7",location="",**conflict)])
        row=next(p for p in d.pending() if p["items"][0]["_id"]==6)
        assert "多种定义" in row["issue"] and not row["items"][0].get("_memory")
