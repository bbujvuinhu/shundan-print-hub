from pathlib import Path
import pytest
from openpyxl import load_workbook
from src.history_db import HistoryDB
from src.dispatch import ShippingDesk, summarize, sort_parcels, translate_rule, assignment, export_batch
from src.models import WaybillRecord
from src.erp_import import ErpColumnMapping, merge_erp_into_records

def line(n=1, order="001", sku="001", qty=2, **kw):
    return dict(dict(platform="淘宝",shop="甲",carrier="圆通",tracking="YT"+str(n).zfill(13),
                     order=order,sku=sku,product="帆布袋",spec="白",qty=str(qty),location="A1",
                     source="装箱表",parcel=str(n)),**kw)

def test_unique_allocation_replay_and_conflicts(tmp_path):
    with HistoryDB(tmp_path/"s.db") as db:
        s=ShippingDesk(db)
        rows=[line(),line(2,qty=1),line(3,"002",shop="乙"),line(3,"003","002",1,shop="乙")]
        assert s.ingest(rows)==4
        assert s.ingest(rows)==0
        p=s.pending()
        assert summarize(p)==(3,3,6)
        assert not any(a["issue"] for a in p)
        assert s.ingest([line(qty=9)])==1
        assert "冲突" in s.pending()[0]["issue"]
        assert not s.pending()[1]["issue"]
        assert s.ingest([line(4,shop="乙",order="001",qty="")])==1
        assert s.pending()[-1]["issue"]

def test_legacy_split_does_not_duplicate_erp():
    a,b=[WaybillRecord(tracking_no=line()["tracking"],piece_index=i,piece_total=2) for i in (1,2)]
    merge_erp_into_records([a,b],[line()],ErpColumnMapping("tracking","product","sku","qty"))
    assert not a.items and not b.items and a.goods_review and b.goods_review

@pytest.mark.usefixtures("formal_session")
def test_frozen_batch_retains_order_and_text(tmp_path):
    with HistoryDB(tmp_path/"old.db") as db:
        s=ShippingDesk(db)
        x=line(order="000123456789012345678",product="=T()",tracking="00000000001234567890",location="A10")
        y=line(2,order="000123456789012345678",shop="乙",location="A2")
        s.ingest([x,y])
        rule=translate_rule("先按店铺、再按商品编码")
        pages=[WaybillRecord(tracking_no=row["tracking"],carrier="圆通",file_sha256="d"*64,
                             page_index=i,seq=i) for i,row in enumerate((x,y),1)]
        db.record_received_batch(pages)
        parcels=sort_parcels(s.pending(pages),rule)
        assert parcels[0]["items"][0]["shop"]=="乙"
        bid=s.confirm("测试",parcels,rule)
        assert s.event(bid,"补打",parcels[0]["key"],"once")
        assert not s.event(bid,"补打",parcels[0]["key"],"once")
        s.ingest([dict(x,wave="另批")])
        assert not s.pending()
        with pytest.raises(ValueError):
            s.confirm("另批",parcels,rule)
    with HistoryDB(tmp_path/"old.db") as db:
        s=ShippingDesk(db)
        batch=s.batches()[0]
        assert batch["parcels"][0]["reprints"]==1
        assert export_batch(batch,tmp_path/"a.xlsx")== (2,2,4)
        wb=load_workbook(tmp_path/"a.xlsx")
        assert wb["纯运单"]["A3"].value==x["tracking"]
        assert wb["发货明细"]["E3"].value==x["order"]
        assert wb["发货明细"]["J3"].data_type=="s"
        assert wb["发货明细"]["J3"].value=="=T()"
        wb.close()
        with pytest.raises(ValueError):
            translate_rule("先按货位，然后自动打印")

def test_alias_undo_and_reconcile(tmp_path):
    with HistoryDB(tmp_path/"d.db") as db:
        s=ShippingDesk(db)
        r=WaybillRecord(tracking_no=line()["tracking"],carrier="圆通",file_sha256="a"*64,page_index=1)
        db.record_received_batch([r])
        s.ingest([line(location="",product="")])
        parcel=s.pending([r])[0]
        assert parcel["issue"]
        alias=parcel["items"][0]["_alias"]
        s.save("alias",alias,{"product":"帆布袋"})
        assert not s.pending([r])[0]["issue"]
        updated=s.reconcile([r])
        assert not r.items and updated[0].items[0].sku=="001"
        assert db.load_active_pages()[0].items[0].quantity==2
        s.save("alias",alias,None)
        assert s.pending(updated)[0]["issue"]
        original,current=s.source(parcel["items"][0]["_id"])
        assert original==current and not original["location"]

def test_conflict_does_not_skip_locked_shipment(tmp_path):
    with HistoryDB(tmp_path/"dispatch.db") as db:
        desk=ShippingDesk(db)
        desk.ingest([line()])
        page=WaybillRecord(tracking_no=line()["tracking"],carrier="圆通",file_sha256="e"*64,page_index=1)
        db.record_received_batch([page])
        desk.confirm("首批",desk.pending([page]),["sku"])
        desk.ingest([line(qty=8)])
        assert len(desk.pending())==1 and "已入批" in desk.pending()[0]["issue"]
        assert summarize(desk.batches()[0]["parcels"])==(1,1,2)

def test_batch_lock_snapshot_and_corrected_order(tmp_path):
    from src.reprocess import apply_manual_override
    with HistoryDB(tmp_path/"d.db") as db:
        desk=ShippingDesk(db)
        page=WaybillRecord(tracking_no=line()["tracking"],carrier="圆通",file_sha256="a"*64,
                           source_path=str(tmp_path/"dummy.xps"),page_index=1)
        db.record_received_batch([page])
        desk.ingest([line()])
        current=desk.reconcile([page])
        pending=desk.pending(current)
        desk.revise(pending[0]["items"][0]["_id"],{"qty":"7"})
        refreshed=desk.reconcile(current)
        assert refreshed and refreshed[0].items[0].quantity==7
        desk.confirm("核正",desk.pending(refreshed),["sku"])
        with pytest.raises(ValueError):
            apply_manual_override(refreshed[0],{"product_info":"修改"},db)
        assert not db.pending_document_pages([page.page_id])
        assert not db.reorder_document_pages([page.page_id],[page.page_id])
        assert desk.batches()[0]["parcels"][0]["label"]["sha"]=="a"*64

def test_specs_and_units_cannot_silently_swap(tmp_path):
    from src.models import ProductItem
    with HistoryDB(tmp_path/"d.db") as db:
        s=ShippingDesk(db)
        r=WaybillRecord(tracking_no=line()["tracking"],carrier="圆通",file_sha256="a"*64,page_index=1,
             items=[ProductItem(name="帆布袋",specification="白",quantity=4),
                    ProductItem(name="帆布袋",specification="黑",quantity=2)])
        s.ingest([line(),line(spec="黑",qty=4)])
        assert "冲突" in s.pending([r])[0]["issue"]

def test_legacy_book_groups_by_original_attempt_and_never_counts_sibling(tmp_path):
    with HistoryDB(tmp_path/"b.db") as db:
        recs=[WaybillRecord(tracking_no=line()["tracking"],carrier="圆通",file_sha256="b"*64,
            page_index=i,seq=i,piece_index=i,piece_total=2,is_multi_piece=True) for i in (1,2)]
        db.record_received_batch(recs)
        reverse=list(reversed(recs))
        db.begin_print_batch("test",[r.page_id for r in reverse],"offline",batch_id="A")
        db.update_batch_attempts("A",[dict(page_id=r.page_id,status="confirmed") for r in reverse],batch_status="confirmed")
        db.record_printed_batch(reverse,"offline")
        db.archive_pages_to_completed(reverse,batch_id="A",completed_at="2020-01-01 00:00:00")
        t=db.get_shipping_book_tasks("A")
        assert [x["page_index"] for x in t]==[2,1]
        assert [x["print_count"] for x in t]==[1,1]
        for _ in range(2):
            db.increment_completed_task_print_count([t[0]["id"]],batch_id="R")
        assert not db.get_shipping_book_tasks("R")
        assert [r["print_count"] for r in db.get_shipping_book_tasks("A")]==[2,1]

@pytest.mark.usefixtures("formal_session")
def test_verified_print_events_idempotent(tmp_path):
    with HistoryDB(tmp_path/"b.db") as db:
        s=ShippingDesk(db)
        pages=[WaybillRecord(tracking_no=line(i)["tracking"],carrier="圆通",file_sha256="c"*64,
                    page_index=i,seq=i) for i in (1,2)]
        db.record_received_batch(pages)
        s.ingest([line(),line(2)])
        ids=[r.page_id for r in pages]
        s.confirm("测试",s.pending(pages),["sku"])
        s.registered_print("x",ids[:1])
        assert s.batches()[0]["status"]=="待发"
        s.registered_print("y",ids[1:])
        s.registered_print("x",ids[:1])
        assert s.batches()[0]["status"]=="已打印"
        for _ in range(2):
            s.registered_print("z",ids[1:],reprint=True)
        assert [p["reprints"] for p in s.batches()[0]["parcels"]]==[0,1]
        assert summarize(s.batches()[0]["parcels"])==(1,2,4)
