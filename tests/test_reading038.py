"""Synthetic goods, the released UI and an isolated loopback service."""
from copy import deepcopy
from threading import Event
from urllib.error import URLError

import pytest

from src import goods_review, reader, reading_cloud, reprocess, print_plan
from src.models import ProductItem
from src.recognition_cloud import CloudError, Policy
from src.ui.recognition_smoke import LINE
from tests.test_ai03 import stub, case
from tests.test_product_evidence import page


@pytest.mark.parametrize("missing",[None,""])
def test_unprinted_specification(missing):
    plain="商品名称：毛巾购2件"
    result=goods_review.validate(plain,plain,dict(line=plain,name="毛巾",spec=missing,qty=2))
    assert (result.name,result.quantity,result.specification)==("毛巾",2,"")
    for printed in (LINE,):
        with pytest.raises(CloudError):
            goods_review.validate(printed,printed,dict(line=printed,name="毛巾",spec=missing,qty=2))
        with pytest.raises(CloudError):
            goods_review.validate(printed,printed,dict(line=plain,name="毛巾",spec=missing,qty=2))


def test_single_read_even_without_number(case,stub):
    p,api,token,cancel=case
    p.visible=LINE.replace('2件','?件')
    from src.page_evidence import Word
    p.words=[Word("商品/数量",p.visible,(50,610,700,681),.98,"CPU")]
    item,method,_=reading_cloud.corroborate(*case)
    assert item.name=='毛巾' and item.quantity is None
    assert method=="Flash" and stub.calls==["/chat/completions"]
    reading_cloud.authorize(api,False)
    assert not reading_cloud.corroborate(*case)[0] and len(stub.calls)==1


def test_confirmed_connection_refusal_is_retriable(case,stub,monkeypatch):
    p,api,token,cancel=case
    api.meter.save(Policy(2))
    old=stub.open
    def refused(*args,**kwargs):
        raise URLError(ConnectionRefusedError())
    monkeypatch.setattr(stub,'open',refused)
    with pytest.raises(CloudError,match="未建立连接"):
        reading_cloud.corroborate(*case)
    assert not stub.calls and api.received()==0 and api.activity()==(1,0)
    monkeypatch.setattr(stub,'open',old)
    api.cooldown=0
    assert reading_cloud.corroborate(*case)[0].quantity==2
    assert len(stub.calls)==1


def test_uncertain_send_remains_blocked(case,stub):
    p,api,token,cancel=case
    api.meter.save(Policy(2))
    stub.error="timeout"
    with pytest.raises(CloudError,match="保留预占"):
        reading_cloud.corroborate(*case)
    api.cooldown=0
    stub.error=0
    with pytest.raises(CloudError,match="结果未知"):
        reading_cloud.corroborate(*case)
    assert not stub.calls and api.activity()==(1,0)


@pytest.mark.parametrize('legacy',[False,True])
def test_single_reprocess_equivalent(tmp_path,legacy):
    r=page(tmp_path,[LINE])
    original=deepcopy(r.items)
    assert original and original[0].quantity==2
    r.items[0].text='毛巾 · 蓝色 × 2件'
    if legacy:r.product_issue='新识别商品与原值冲突，已保留原值'
    saved=deepcopy(r.items)
    result=reprocess.reprocess_page(r)
    assert result.items==saved and not result.product_issue


@pytest.mark.parametrize("change",[
    {"quantity":3},{"unit":"双"},{"name":"毛币"},{"specification":"红色"},{"sku":"B-1"}])
def test_reprocess_never_replaces_real_discrepancies(tmp_path,change):
    r=page(tmp_path,[LINE+" SKU：B-01"])
    for k,v in change.items():setattr(r.items[0],k,v)
    old=deepcopy(r.items)
    reprocess.reprocess_page(r)
    assert r.items==old and '冲突' in r.product_issue
    assert r.goods_reason!='关联冲突'


def test_reprocess_preserves_exact_assignments_and_source(tmp_path):
    r=page(tmp_path,["商品名称：毛巾（蓝色XL）×2件 SKU：AB-01","商品名称：手套（黑色）×3件 SKU：CD-02"])
    assert len(r.items)==2
    r.items[0].sku='ab - 01'
    r.items[0].specification='蓝色，xl'
    r.items.reverse()
    r.sku='CD-02、ab - 01'
    saved=deepcopy(r.items)
    reprocess.reprocess_page(r)
    assert r.items==saved and not r.product_issue and r.sku=='CD-02、ab - 01'
    r.items[0].quantity,r.items[1].quantity=r.items[1].quantity,r.items[0].quantity
    saved=deepcopy(r.items)
    reprocess.reprocess_page(r)
    assert r.items==saved and '冲突' in r.product_issue


@pytest.mark.parametrize("issue",["同一货号两处识别品名冲突，请核对原件","新识别商品与原值冲突，已保留原值","商品行无法唯一识别"])
def test_goods_issue_is_not_parcel_ambiguity(tmp_path,issue,formal_session):
    from src.history_db import HistoryDB
    from src.dispatch import ShippingDesk
    from src.ui.queue_print import review
    from src.print_settings import PrinterPrintSettings
    r=page(tmp_path,[LINE])
    r.product_issue=issue
    with HistoryDB(tmp_path/'db') as db:
        ShippingDesk(db)
        db.record_received_batch([r])
        items,_=print_plan.capture(db,[r],'queue')
        assert not items[0].conflict and items[0].line.issue==issue
        ok,reasons=review(db,[r],'preview',PrinterPrintSettings())
        assert r.page_id in ok and not reasons
        r.product_issue="同运单跨店铺或平台冲突"
        assert print_plan.capture(db,[r],'queue')[0][0].conflict
        r.product_issue=issue
        r.source_path=str(tmp_path/'missing.xps')
        ok,reasons=review(db,[r],'preview',PrinterPrintSettings())
        assert not ok and reasons


@pytest.mark.parametrize('three',[False,True])
def test_safe_recheck_of_previous_conflict_only(tmp_path,three):
    r=page(tmp_path,[LINE])
    r.product_issue="新识别商品与原值冲突，已保留原值"
    r.items[0].text="毛巾 × 2"
    result=reader.read(r,1,reader.Query(three=three),None,True,Event())
    assert result.proposed==r.items and not result.attempts
    for attrs in [dict(manual_verified=True),dict(last_attempt_id='old'),dict(batch_state='submitted'),
                  dict(product_issue="同一货号两处识别品名冲突，请核对原件")]:
        old=deepcopy(r)
        for key,value in attrs.items():setattr(old,key,value)
        assert not reader.read(old,1,reader.Query(three=three),None,True,Event()).proposed
    r.items[0].quantity=7
    assert not reader.read(r,1,reader.Query(three=three),None,True,Event()).proposed


def test_complete_page_can_restore_a_missing_row(tmp_path):
    lines=["商品名称：毛巾 SKU：A26 规格：蓝色 数量：2件","商品名称：手套 SKU：B82 规格：大号 数量：3件"]
    r=page(tmp_path,lines)
    r.product_source='局部识别'
    r.items=[ProductItem("手套","B82","大号",3,"件","手套 B82 大号 ×3件")]
    r.product_issue=""
    r.sku="B82"
    for three in (False,True):
        def result(row):
            return reader.read(row,1,reader.Query(three=three),None,True,Event())
        d=result(r)
        assert d.proposed and [(x.sku,x.quantity) for x in d.proposed]==[("A26",2),("B82",3)]
        assert d.proposed[1]==r.items[0] and not d.attempts
        for k,v in (("quantity",4),("name","手套A"),("unit","双"),("sku","B082"),("specification","小号")):
            old=deepcopy(r)
            setattr(old.items[0],k,v)
            assert not result(old).proposed
        old=deepcopy(r)
        old.manual_verified=True
        assert not result(old).proposed


@pytest.mark.parametrize('late',["lock","manual","shipped","new_file"])
def test_previous_recheck_cannot_commit_over_late_changes(tmp_path,late):
    from src import desk_queue
    from src.history_db import HistoryDB
    from src.dispatch import ShippingDesk
    r=page(tmp_path,[LINE])
    r.product_issue="新识别商品与原值冲突，已保留原值"
    with HistoryDB(tmp_path/'test.sqlite') as db:
        ShippingDesk(db)
        desk_queue.install(db)
        reader.install(db)
        db.record_received_batch([r])
        r,=db.load_active_pages()
        d=reader.read(r,db.pending_document_page(r.page_id),reader.Query(),None,True,Event(),db=db)
        assert d.rechecked and d.proposed and not d.attempts
        if late=="lock":
            with db.batch_transaction() as con:
                con.execute("INSERT INTO dispatch_lock VALUES('hold','one',?,1)",(r.page_id,))
        elif late=="manual":
            x=deepcopy(r)
            x.items[0].quantity=8
            reprocess.apply_manual_override(x,{"items":x.items},db)
        elif late=="new_file":
            from pathlib import Path
            Path(r.source_path).write_bytes(b"changed synthetic fixture")
        else:
            with db.batch_transaction() as con:
                con.execute("UPDATE pages SET batch_state='confirmed' WHERE page_id=?",(r.page_id,))
        with db.batch_transaction() as con,pytest.raises(ValueError):
            reader.write(db,con,'stale',d,r)
        assert not reader.latest(db)
        stored=db._row_to_waybill_record(db.get_page(r.page_id))
        if late=="manual":
            assert stored.manual_verified and stored.items[0].quantity==8
        else:
            assert stored.product_issue and stored.items[0].quantity==2


def test_real_cross_store_conflict_still_blocks(tmp_path,formal_session):
    from src.history_db import HistoryDB
    from src.dispatch import ShippingDesk
    from src.ui.queue_print import review
    from src.print_settings import PrinterPrintSettings
    r=page(tmp_path,[LINE])
    r.product_issue='同一货号两处识别品名冲突，请核对原件'
    row=dict(platform="淘宝",shop="甲",carrier=r.carrier,order="001",tracking=r.tracking_no,
             sku="C01",product="毛巾",qty="2",location="A01",source="装箱表")
    with HistoryDB(tmp_path/'db') as db:
        service=ShippingDesk(db)
        db.record_received_batch([r])
        assert service.ingest([row,dict(row,shop="乙",order="002")])==2
        result,_=print_plan.capture(db,[r],'queue')
        assert result[0].conflict
        accepted,issues=review(db,[r],'preview',PrinterPrintSettings())
        assert not accepted and '归属冲突' in issues[r.page_id]


def test_late_authorization_change_invalidates_cached_answer(case,stub):
    p,api,token,cancel=case
    api.meter.save(Policy(2))
    assert reading_cloud.corroborate(*case)[0].quantity==2
    assert not reading_cloud.corroborate(*case,current=lambda:False)[0]
    reading_cloud.authorize(api,False)
    assert not reading_cloud.corroborate(*case)[0]
    assert api.activity()==(1,0) and len(stub.calls)==1


def test_no_edit_verification_checks_the_parcel_and_original(tmp_path):
    r=page(tmp_path,[LINE])
    r.product_issue=reader.REPROCESS_CONFLICT
    assert reader.confirmed_fields(r)["items"]==r.items
    wrong=deepcopy(r)
    wrong.tracking_no="YT9999999999999"
    with pytest.raises(ValueError):
        reader.confirmed_fields(wrong)


def test_no_automatic_repair_over_order_or_duplicate(tmp_path):
    r=page(tmp_path,[LINE])
    r.product_issue=reader.REPROCESS_CONFLICT
    duplicate=deepcopy(r)
    duplicate.page_id="second"
    reprocess.reprocess_page(r,existing_records=[r,duplicate])
    assert r.product_issue==reader.REPROCESS_CONFLICT
    r.product_source="订单表"
    assert reader.protected(r,recheck=True)


def test_unclear_multiple_quantities_are_not_complete_evidence():
    from src.page_evidence import Sheet,Word
    data=["商品名称：手套 SKU：B82 数量：3件","商品名称：毛巾 SKU：A26 数量：2件"]
    def rows(first):
        sheet=Sheet(920,1480,"CPU")
        sheet.words=[Word("商品/数量",text,(90,480+i*80,760,540+i*80),1,"CPU")
                     for i,text in enumerate([first,data[1]])]
        return reader.detailed_rows(sheet)
    assert len(rows(data[0]))==2
    assert not rows(data[0].replace("手套","手套×4件"))
    assert not rows(data[0].replace("手套","手套 商品名称：帽子"))


def test_legacy_missing_first_line_needs_full_local_confirmation(tmp_path):
    r=page(tmp_path,["商品名称：毛巾 SKU：A26 规格：蓝色 数量：2件",
                     "商品名称：手套 SKU：B82 规格：大号 数量：3件"])
    r.product_source="局部识别"
    r.product_issue=reader.REPROCESS_CONFLICT
    r.items=[ProductItem("手套","B82","大号",3,"件","手套 B82 大号 ×3件")]
    r.sku="B82"
    for three in (False,True):
        def result(record):
            return reader.read(record,1,reader.Query(three=three),None,True,Event())
        d=result(r)
        assert d.expanded and d.proposed[1]==r.items[0] and sum(x.quantity for x in d.proposed)==5
        for k,v in (("product_source","面单文字"),("product_issue","商品数量冲突"),
                    ("is_duplicate",True),("is_archived_reloaded",True)):
            old=deepcopy(r)
            setattr(old,k,v)
            assert not result(old).proposed
        old=deepcopy(r)
        old.items[0].unit="双"
        assert not result(old).proposed


def test_reprocess_protects_a_nonpartial_prefix(tmp_path):
    r=page(tmp_path,["商品名称：毛巾（蓝色）×2件","商品名称：手套（大号）×3件"])
    assert len(r.items)==2
    r.items.pop()
    r.product_source="AI 阅读 · 人工参考"
    old=deepcopy(r.items)
    reprocess.reprocess_page(r)
    assert r.items==old and r.product_issue==reader.REPROCESS_CONFLICT
