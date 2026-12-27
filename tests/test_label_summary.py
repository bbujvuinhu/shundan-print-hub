"""Only complete, independently positioned ordinary labels can explain a local subtotal."""
import pytest
from src import label_rows
from src.models import WaybillRecord
from src.ocr_engine import OcrRunResult, OcrTextItem

NUMBER = 'YT0000000816234'
A = '商品名称：雨伞SKU：009-L规格：粉色数量：3件'
B = '商品名称：背包SKU：06-K规格：黄色数量：2件'
C = '商品名称：袜子SKU：007-L规格：黑色数量：5双'
D = '商品名称：袜子SKU：007-L规格：白色数量：2双'


def example(first=A, second=B, total="合计5件", *, outside=True):
    rec = WaybillRecord(tracking_no=NUMBER, product_source='局部识别',
        product_issue='商品明细与合计待核' if outside else '疑似漏读，商品行未读全')
    def word(s,y):
        return OcrTextItem(s,30,y,600,25,.993)
    rows = [word(first,490 if outside else 602),word(second,690),word(total,785)]
    view = [word(b.text,b.y-550) for b in rows if b.y>=550]
    full = OcrRunResult(True,[word(NUMBER,280),*rows],800,1000,engine_id='rapidocr_pack')
    crop = OcrRunResult(True,view,800,400,engine_id='rapidocr_pack')
    return rec,full,((0,550,800,950),crop)


def test_read_only_when_full_rows_account_for_the_original_total():
    rec,full,local = example()
    items = label_rows.confirmed_rows(rec,full,local)
    assert [(i.name,i.sku,i.specification,i.quantity,i.unit) for i in items] == [
        ('雨伞','009-L','粉色',3,'件'),('背包','06-K','黄色',2,'件')]
    rec,full,local = example(C,D,"合计7双",outside=False)
    items = label_rows.confirmed_rows(rec,full,local)
    assert [(i.sku,i.specification,i.quantity,i.unit) for i in items]==[
        ('007-L','黑色',5,'双'),('007-L','白色',2,'双')]


def test_units_are_not_exchangeable_and_no_total_is_not_a_conversion():
    from types import SimpleNamespace
    rec,full,local = example(C,D,"合计7双",outside=False)
    items = label_rows.confirmed_rows(rec,full,local)
    assert not label_rows.summary_issue([C,D,'合计7双'],items)
    assert not label_rows.summary_issue(SimpleNamespace(totals=[],summary_guard=label_rows.summary_key(items)),items)
    for text in ('合计8双','合计7件','合计7套','广告合计7双','装箱合计7双','合计7','合计?双'):
        assert label_rows.summary_issue([C,D,text],items)
    assert label_rows.summary_issue([C,D,'合计7双'],items[:1])
    assert label_rows.summary_issue(SimpleNamespace(totals=[],summary_guard=''),items)
    assert label_rows.summary_issue(SimpleNamespace(totals=[7]),items)
    items[0].unit='套'
    assert not label_rows.summary_issue([],items)
    assert label_rows.summary_issue(['合计7套'],items)


@pytest.mark.parametrize('line',[B.replace('黄色','白色'),B.replace('06-K','06-X'),
    B.replace('背包','箱包'),B.replace('2件','1件'),B.replace('2件','2套')])
def test_local_disagreement_is_never_filled(line):
    r,full,crop = example()
    crop[1].items[0].text = line
    assert not label_rows.confirmed_rows(r,full,crop)


@pytest.mark.parametrize('risk',['weak','local_weak','overlap','visible_missing',
    'crop_overlap','moved','barcode','missing','unknown','promo','other','low_total',
    'bad_unit','wrong_total','edited','already_sent','unlocated','clipped','new_attempt'])
def test_unverifiable_rows_remain_empty(risk):
    r,full,crop = example()
    r.detail = {'checked':True}
    boxes=full.items
    if risk=='weak': boxes[1].score=.8
    if risk=='local_weak': crop[1].items[0].score=.95
    if risk=='overlap': boxes[1].y=681
    if risk=='visible_missing': boxes[1].y=608
    if risk=='crop_overlap': crop[1].items[0].height=120
    if risk=='moved': crop[1].items[0].y+=60
    if risk=='barcode': boxes.insert(0,OcrTextItem("YT0000000816111",20,120,200,40,.998))
    if risk=='missing': del boxes[1]
    if risk=='unknown': boxes[1].text='非商品'
    if risk=='promo': boxes[1].text='广告'+boxes[1].text
    if risk=='other': boxes[0].text='YT0000000816100'
    if risk=='low_total': boxes[-1].score=.92
    if risk=='bad_unit': boxes[-1].text=crop[1].items[-1].text='合计5双'
    if risk=='wrong_total': boxes[-1].text=crop[1].items[-1].text='合计7件'
    if risk=='edited': r.manual_verified=True
    if risk=='already_sent': r.batch_state='submitted'
    if risk=='new_attempt': r.last_attempt_id='previous'
    if risk=='unlocated': crop=((1,550,801,950),crop[1])
    if risk=='clipped': boxes[1].y=535
    assert not label_rows.recover_summary(r,full,crop)
    assert not r.items and r.product_issue


def test_duplicate_without_total_or_conflicting_counts_not_cleared():
    from copy import copy
    r,full,crop = example()
    it=label_rows.confirmed_rows(r,full,crop)[0]
    other=copy(it)
    assert label_rows.summary_issue([A,A],[it,other])
    other.quantity=4
    assert label_rows.summary_issue([A,A.replace('3件','4件'),'合计7件'],[it,other])
