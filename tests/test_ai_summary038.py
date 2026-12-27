"""Exercise the public reader with synthetic XPS, queue rows and the guarded service fixture."""
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import pytest

from src import reader
from src.models import ProductItem
from src.recognition_cloud import Policy
from tests.test_ai03 import case, stub
from tests.test_product_evidence import page

BLACK="商品名称：手套 SKU：05-L 规格：黑色 数量：4双"
WHITE="商品名称：手套 SKU：05-L 规格：白色 数量：2双"


def queued(tmp_path, lines):
    rec=page(tmp_path,lines)
    rec.items=[]
    rec.sku=rec.product_info=rec.product_source=""
    rec.product_issue="疑似漏读，商品行未读全"
    return rec


@pytest.mark.parametrize("three",[False,True])
@pytest.mark.parametrize("lines",[
    [BLACK,WHITE,"合计7双"],[BLACK,WHITE,"合计6套"],[BLACK,"合计6双"],
    [BLACK,WHITE,"合计6件"],[BLACK,WHITE,"合计?双"]])
def test_total_mismatch_cannot_fill(tmp_path,three,lines):
    rec=queued(tmp_path,lines)
    decision=reader.read(rec,1,reader.Query(three=three),None,True,Event())
    assert decision.reason and not decision.failed and not decision.proposed and not decision.attempts
    assert not rec.items and rec.goods_review
    if three:
        assert len(decision.triplet)==3 and decision.triplet[1]==rec.tracking_no
        assert "合计" in decision.reason


@pytest.mark.parametrize("three",[False,True])
def test_proven_total_keeps_the_two_printed_variants(tmp_path,three):
    # Non-件 native text totals are not a verified bitmap. A normal validated
    # image guard for 双 is covered separately below.
    unit="双" if three else "件"
    rec=queued(tmp_path,[BLACK.replace("双",unit),WHITE.replace("双",unit),"合计6"+unit])
    decision=reader.read(rec,1,reader.Query(three=three),None,True,Event())
    assert [(x.sku,x.specification,x.quantity,x.unit) for x in decision.proposed or []]==[
        ("05-L","黑色",4,unit),("05-L","白色",2,unit)]
    assert not decision.attempts and not decision.failed and not rec.items


@pytest.mark.parametrize("three",[False,True])
@pytest.mark.parametrize("manual",[False,True])
def test_previous_values_survive_a_disputed_reread(tmp_path,three,manual):
    rec=queued(tmp_path,[BLACK,WHITE,"合计7双"])
    rec.items=[ProductItem("手套","05-L","黑色",4,"双",BLACK),
               ProductItem("手套","05-L","白色",2,"双",WHITE)]
    rec.sku="05-L"
    rec.product_issue=""
    rec.product_source="人工核正" if manual else "AI 阅读 · 本机 OCR"
    rec.manual_verified=manual
    before=deepcopy(rec.items)
    decision=reader.read(rec,1,reader.Query(three=three),None,True,Event())
    assert rec.items==before and not decision.proposed and not decision.attempts
    assert rec.manual_verified==manual
    if not manual or three:
        assert "合计" in decision.reason


def test_ambiguous_total_stops_before_flash(tmp_path,case,stub,monkeypatch):
    image,api,token,cancel=case
    api.meter.save(Policy(2))
    image.summary_guard=""
    assert not image.totals and image.crop and image.goods()
    rec=queued(tmp_path,[image.visible])
    monkeypatch.setattr(reader,"inspect",lambda _:image)
    decision=reader.read(rec,1,reader.Query(),None,True,cancel,api=api,token=token,
                         db=SimpleNamespace(document_page_matches=lambda version:True))
    assert not decision.attempts and not stub.calls and not decision.proposed
    assert "合计" in decision.reason and "未调用" in decision.cloud_status


@pytest.mark.parametrize("agreement",[True,False])
def test_bound_sheet_requires_the_original_rows(tmp_path,monkeypatch,agreement):
    from src.label_rows import summary_key
    from src.page_evidence import Sheet,Word
    rec=queued(tmp_path,[BLACK,WHITE])
    image=Sheet(920,1480,"CPU")
    image.words=[Word("商品/数量",text,(70,550+n*60,780,595+n*60),1,"CPU")
                 for n,text in enumerate((BLACK,WHITE))]
    proof=[ProductItem("手套","05-L","黑色",4,"双",BLACK),
           ProductItem("手套","05-L","白色",2 if agreement else 3,"双",WHITE)]
    image.summary_guard=summary_key(proof)
    monkeypatch.setattr(reader,"inspect",lambda _:image)
    decision=reader.read(rec,1,reader.Query(),None,True,Event())
    if agreement:
        assert [x.quantity for x in decision.proposed or []]==[4,2]
    else:
        assert "合计" in decision.reason and not decision.proposed


@pytest.mark.parametrize("three",[False,True])
@pytest.mark.parametrize("state",["exact","overlap","unbound","wrong","absent","manual","changed","low"])
def test_verified_repeats_are_read_only(tmp_path,monkeypatch,three,state):
    from src import label_rows
    from src.page_evidence import Sheet,Word
    line=BLACK.replace("双","件")
    rec=queued(tmp_path,[line,line,"合计8件"])
    rec.product_source="局部识别"
    rec.product_issue=""
    rec.items=[ProductItem("手套","05-L","黑色",4,"件",line) for _ in range(2)]
    rec.sku="05-L"
    assert label_rows.reconcile(rec,[(line,550,595,1),(line,610,655,1),("合计8件",700,745,1)])
    assert label_rows.checked_total(rec)==8
    image=Sheet(920,1480,"CPU")
    image.totals=[] if state=="absent" else [7 if state=="wrong" else 8]
    if state=="manual":rec.manual_verified=True
    if state=="unbound":rec.detail.pop("repeat_proof")
    for y in (550,550 if state=="overlap" else 610):
        image.words.append(Word("商品/数量",line.replace("黑色","白色") if state=="changed" else line,
                                (70,y,780,y+45),.91 if state=="low" else 1,"CPU"))
    monkeypatch.setattr(reader,"inspect",lambda _:image)
    before=deepcopy(rec.items)
    decision=reader.read(rec,1,reader.Query(three=three),None,True,Event())
    assert not decision.proposed and not decision.attempts and rec.items==before
    if state=="exact":
        assert not decision.failed and decision.reason in ("","收件地址未读全")
    else:
        assert decision.reason and decision.reason!="收件地址未读全"
