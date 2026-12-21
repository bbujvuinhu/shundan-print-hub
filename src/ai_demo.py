"""只在临时演练目录内构造当日真值。不会调用发货、打印或收单入口。"""
from datetime import timedelta
from .history_db import HistoryDB
from .dispatch import ShippingDesk, dump
from .models import WaybillRecord


def seed(folder, clock):
    path = folder / "demo.sqlite"
    if path.exists() or not folder.name.startswith("ai-demo-"):
        raise ValueError("演练需要独立目录")
    stamp = clock.replace(microsecond=0).isoformat()
    yesterday = (clock-timedelta(days=1)).isoformat()
    with HistoryDB(path) as db:
        desk = ShippingDesk(db)
        def row(i, order, sku, product, spec, units, shop="栖川店"):
            return dict(platform="模拟商城", shop=shop, order=order, tracking=f"YT9000000000{i:03}",
                        carrier="圆通", parcel=str(i), line=sku, sku=sku, product=product, spec=spec,
                        location="", qty=str(units), source="装箱表")
        data = [row(1,"101","001","帆布袋","原色",1),
                row(2,"101","001","帆布袋","原色",2),
                row(2,"102","002","手套","灰 · M",3),
                row(3,"101","003","围巾","海蓝","4","海风店"),
                row(4,"103","004","围巾","灰",""),
                row(5,"104","005","围巾","青","","海风店")]
        desk.ingest(data)
        desk.ingest(data)
        records = []
        for i in range(1,7):
            records.append(WaybillRecord(seq=i, page_id=f"demo-{i}", carrier="圆通",
                tracking_no=f"YT9000000000{i:03}", received_at=yesterday if i==5 else stamp))
        db.upsert_pages_batch(records)
        with db.batch_transaction() as c:
            c.execute("UPDATE dispatch_input SET raw=json_set(raw,'$._received',?)", (stamp,))
            c.execute("UPDATE dispatch_input SET raw=json_set(raw,'$._received',?) WHERE id=6", (yesterday,))
        groups = desk.pending(records)
        assert len(groups)==5 and all(not p["issue"] for p in groups[:3]), groups
        with db.batch_transaction() as c:
            for n,p in enumerate(groups[:2],1):
                c.execute("INSERT INTO dispatch_lock VALUES(?,?,?,?)",(p["key"],"demo",p["page_id"],n))
            c.execute("INSERT INTO dispatch_batch VALUES(?,?,?,?,?,?)",
                      ("demo","合成早班",stamp,"[]",dump(groups[:2]),"已发"))
            for i, kind in enumerate(("已发","补打","已发")):
                c.execute("INSERT INTO dispatch_event VALUES(?,?,?,?,?)",(str(i),"demo","",kind,stamp))
    return path
