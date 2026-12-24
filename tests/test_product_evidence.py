"""No live credentials or service. Only temporary XPS, SQLite and guarded loopback."""
from io import BytesIO
import json
from threading import Event
from zipfile import ZipFile

import pytest
from PIL import Image
from src import desk_queue, goods_review, mdparse, reader, reading_cloud
from src.history_db import HistoryDB
from src.models import ProductItem
from src.page_evidence import Sheet, Word
from src.recognition_cloud import CloudError, Gateway, Policy
from src.ui.reader import outcome
from src.ui.recognition_smoke import LINE, reply_flash, synthetic
from tests.test_ai03 import stub


@pytest.mark.parametrize("line", [
    "商品名称:毛巾(蓝色)购2件", "商品名称：毛巾（蓝色）购 2 件", "商品名称：毛巾（蓝色）×2件",
])
def test_equivalent_returns_literal_local_text(line):
    answer = dict(line=line, name="毛巾", spec="蓝色", qty=2)
    assert goods_review.validate(LINE, LINE, answer).text == LINE


@pytest.mark.parametrize("key,value", [
    ("qty", True), ("qty", "2"), ("qty", 3), ("spec", "红色"), ("line", LINE.replace("2", "3")),
    ("line", LINE + "地址"), ("name", "浴巾"), ("spec", None), ("extra", "x"),
])
def test_invalid_or_conflicting_fields_never_accepted(key, value):
    answer = dict(line=LINE, name="毛巾", spec="蓝色", qty=2)
    with pytest.raises(CloudError):
        goods_review.validate(LINE, LINE, answer | {key:value})


@pytest.mark.parametrize("other,ok", [
    ("ab-01",True), ("AB - 01",True), ("AB‐01",True), ("AB01",False),
    ("AB-1",False), ("AB-02",False), ("AB 01",False), ("AB--01",False),
])
def test_join_does_not_rewrite_old_sku_or_size(other,ok):
    a = ProductItem("毛巾",other,"蓝色 xl")
    b = ProductItem("毛巾","AB-01","蓝色XL",2,"件")
    merged,why = reader.combine([a],[reader.Line(b,"")],reader.NAMES)
    assert bool(why) != ok
    assert a.quantity is None and merged[0].sku == other and merged[0].specification == "蓝色 xl"
    if ok:
        assert merged[0].quantity == 2 and merged[0].unit == "件"


def test_multiple_unique_rows_and_units():
    old = [ProductItem("手套","A-02","黑色 M"), ProductItem("毛巾","B-01","蓝色XL")]
    new = [ProductItem("毛巾","B-01","蓝色 xl",2,"件"), ProductItem("手套","A-02","黑色M",3,"件")]
    def merge():
        return reader.combine(old,[reader.Line(x,"") for x in new],reader.NAMES)
    merged,why = merge()
    assert not why and [x.quantity for x in merged] == [3,2]
    old[1].unit = "双"
    assert "单位" in merge()[1]
    old[1].unit = ""
    new[0].sku = "a-02"
    assert merge()[1]
    assert not any(x.quantity for x in old)


def page(tmp_path, lines):
    path = tmp_path / "order.xps"
    original = tmp_path / "synthetic.xps"
    if not original.exists(): synthetic(original)
    glyphs = "".join(f'<Glyphs OriginX="10" OriginY="{310+i*21}" FontRenderingEmSize="10" UnicodeString="{s}"/>'
                     for i,s in enumerate(lines))
    with ZipFile(original) as z, ZipFile(path,"w") as out:
        for k in z.namelist():
            if k.endswith(".png"): continue
            data = z.read(k)
            if k.endswith(".fpage"):
                data = data.decode().split("<Path")[0] + glyphs + "</FixedPage>"
            out.writestr(k,data)
    return mdparse.parse_file(path,enable_ocr=False)[0]


@pytest.mark.parametrize("second,total,writes", [
    ("3","合计5件",True), ("3","合计6件",False), ("?","合计5件",False), ("?","",False),
])
def test_same_total_fence_for_readers(tmp_path,second,total,writes):
    r = page(tmp_path,["商品名称：毛巾（蓝色）×2件", f"商品名称：手套（黑色）×{second}件",total])
    if total:
        assert bool(r.items)==writes
    r.items=[]
    r.product_info=r.product_source=r.product_issue=""
    for three in (False,True):
        result=reader.read(r,1,reader.Query(three=three),None,True,Event())
        assert not result.failed and not result.attempts
        assert bool(result.proposed)==writes
        if writes: assert [i.quantity for i in result.proposed]==[2,3]


def test_quantity_fragment_is_not_a_second_product(tmp_path):
    r = page(tmp_path,["商品名称：毛巾（蓝色）","购2件"])
    assert len(r.items)<=1 and not any(i.name.startswith("购") for i in r.items)


def test_labelled_sku_and_notice(tmp_path):
    r = page(tmp_path,[LINE+" SKU：AB-01"])
    assert [(i.name,i.sku,i.quantity) for i in r.items]==[("毛巾","AB-01",2)]
    r = page(tmp_path,["商品详单另出"])
    assert not r.items and r.product_issue==mdparse.DETAIL_NOTICE


@pytest.mark.parametrize("width,height",[(600,82),(870,146)])
def test_thin_product_strip_is_local(tmp_path,width,height):
    from src.ocr_engine import find_ocr_pack_worker
    if not find_ocr_pack_worker()[1]:
        pytest.skip("requires the offline OCR pack")
    path=tmp_path/"thin.xps"
    original=tmp_path/"synthetic.xps"
    synthetic(original)
    with ZipFile(original) as z, ZipFile(path,"w") as out:
        for k in z.namelist():
            data=z.read(k)
            if k.endswith(".fpage"):
                data=data.replace(b"600,146",f"{width},{height}".encode())
            if k.endswith(".png"):
                image=Image.open(BytesIO(data)).convert("RGB")
                canvas=Image.new("RGB",(width,height),"white")
                canvas.paste(image)
                buffer=BytesIO()
                canvas.save(buffer,"PNG")
                data=buffer.getvalue()
            out.writestr(k,data)
    r,=mdparse.parse_file(path,enable_ocr=False)
    d=reader.read(r,1,reader.Query(three=True),None,True,Event())
    assert not d.failed and not d.attempts and d.proposed
    assert [(x.name,x.specification,x.quantity) for x in d.proposed]==[("毛巾","蓝色",2)]


def test_cross_line_triplet(tmp_path):
    r = page(tmp_path,["商品名称：AB-01-X毛巾蓝色XL(2)","CD-02-Y手套黑色M(3)","总计5件"])
    r.items=[]
    r.product_info=r.product_source=r.sku=""
    d=reader.read(r,1,reader.Query(three=True),None,True,Event())
    assert not d.failed and not d.attempts
    assert [(x.sku,x.quantity) for x in d.proposed]==[("AB-01-X",2),("CD-02-Y",3)]


@pytest.mark.parametrize("conflict",[False,True])
def test_real_http_retry_cache_and_write(tmp_path,monkeypatch,stub,conflict):
    source = tmp_path/"fixture.xps"
    synthetic(source)
    record, = mdparse.parse_file(source, enable_ocr=False)
    # Deterministic local evidence so the contract also runs without an OCR pack.
    with ZipFile(source) as z:
        im = Image.open(BytesIO(z.read("Documents/1/Resources/goods.png"))).convert("L")
    proof=Sheet(287,491,"XPS",words=[Word("商品/数量",LINE,(45,620,800,704),.99,"CPU")],
                crop=goods_review.png_only(im.crop((10,30,550,90))),visible=LINE)
    monkeypatch.setattr(reader,"inspect",lambda _:proof)
    def answer():
        doc=reply_flash()
        line=LINE.replace("：",":")
        if conflict:line=line.replace("2","3")
        doc["choices"][0]["message"]["content"]=json.dumps(dict(line=line,name="毛巾",spec="蓝色",qty=3 if conflict else 2))
        return doc
    monkeypatch.setattr("tests.test_ai03.reply_flash",answer)
    api=Gateway(tmp_path/"meter.sqlite")
    api._opener=stub
    api.set_key(stub.key)
    api.meter.save(Policy(2))
    with HistoryDB(tmp_path/"history.sqlite") as db:
        desk_queue.install(db)
        reader.install(db)
        db.record_received_batch([record])
        token=reading_cloud.authorize(api,True)
        def run():
            row,=db.load_active_pages()
            ver=db.pending_document_page(row.page_id)
            d=reader.read(row,ver,reader.Query(),None,True,Event(),api=api,token=token,db=db)
            if d.proposed:
                with db.batch_transaction() as c:
                    reader.write(db,c,"example",d,row)
                d.changed=True
            assert not d.failed
            return d
        first=run()
        assert (first.attempts,first.responses)==(1,1)
        assert first.changed != conflict
        second=run()
        assert second.cache_hits==1 and not second.changed
        if conflict:
            assert "数量冲突" in first.reason and outcome(second)[:2]==("有冲突","缓存未采纳")
        api.set_key("")
        api.set_key(stub.key)
        token=reading_cloud.authorize(api,True)
        again=run()
        assert not again.changed and not again.attempts and len(stub.calls)==1
        assert outcome(again)[:2]==("待核对","未重发")
        saved,=db.load_active_pages()
        assert [(i.name,i.specification,i.quantity) for i in saved.items]==([] if conflict else [("毛巾","蓝色",2)])
