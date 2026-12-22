"""Synthetic v0.3 regression cases. Never open a business endpoint."""
import pytest
from src.mdparse import parse_product_items,parse_page,GlyphItem
from src.models import ProductItem,WaybillRecord
from src import reader, page_evidence, goods_review, reading_cloud
from src.reading_source import Line
from src.image_xps import product_lines
from src.ocr_engine import OcrRunResult,OcrTextItem,get_default_ocr_manager

CODE="ZT91-QX-456-KLM"
PAIR=[CODE+"薄款内衣肤","色,M(1);"+CODE+"薄款内衣","肤色,L(1)[2]件","共2件"]
SINGLE=[CODE+"肤","色，M（1）","共1件"]

def attrs(items):
    return [(x.sku,x.name,x.specification,x.quantity) for x in items]

def test_sized_lines():
    expected=[(CODE,"薄款内衣","肤色 M",1),(CODE,"薄款内衣","肤色 L",1)]
    assert attrs(parse_product_items(PAIR)[0])==expected
    assert attrs(product_lines(PAIR,WaybillRecord())[0])==expected
    assert attrs(parse_product_items(SINGLE)[0])==[(CODE,"","肤色 M",1)]
    assert attrs(parse_product_items(["商品名称：薄款内衣 肤色 M(1)","薄款内衣 肤色 L(1) 合计2件"])[0])==[("",n,s,q) for k,n,s,q in expected]
    assert attrs(parse_product_items(["SKU:AX-03-12-7内衣 黑色,L(1);","AX-03-12-7内衣 黑色，M（1)","合计2件"])[0])==[("AX-03-12-7","内衣","黑色 L",1),("AX-03-12-7","内衣","黑色 M",1)]

@pytest.mark.parametrize("text",["件","商品：件","共2件","[2]件","测试路一号楼三单元","示例街55号4栋702室","测试镇演示村三组","幸福小区东门驿站","商品：合成路123号×2","收件地址：测试区示范街3号"])
def test_debris(text):
    assert not parse_product_items([text])[0]

@pytest.mark.parametrize("lines",[PAIR[:-1]+["合计3件"],SINGLE[:-1],SINGLE[:-1]+["共0件"],[CODE+"肤色,M(1);"+CODE+"肤色,M(1)","共2件"],[CODE+"黑","示例路1号","色,M(1)","共1件"],[CODE+"肤色,M(1)","共1件",CODE+"肤色,L(2)","共2件"]])
def test_incomplete(lines):
    assert not parse_product_items(lines)[0]

def test_sheet():
    glyphs=[GlyphItem("YT0000000003001",10,64,12),GlyphItem("寄",10,245,12)]+[GlyphItem(v,10,423+16*i,12) for i,v in enumerate(PAIR)]
    rec=parse_page(glyphs,"test.xps",1,page_width=287,page_height=491)
    assert [i.quantity for i in rec.items]==[1,1]
    page=page_evidence.native(rec,glyphs,287,491)
    lines,reason=reader.proof(page)
    assert not reason and attrs([i.item for i in lines])==attrs(rec.items)
    assert not page.crop

def test_matching():
    base=[ProductItem("内衣",sku=CODE,specification=s) for s in ("肤色 M","肤色 L")]
    lines=[Line(ProductItem("内衣",sku=CODE,specification=s,quantity=q),"test") for s,q in [("肤色 L",2),("肤色 M",1)]]
    merged,why=reader.combine(base,lines,reader.NAMES)
    assert not why and [x.quantity for x in merged]==[1,2]
    base[0].quantity=3
    assert reader.combine(base,lines,reader.NAMES)[1]
    assert base[0].quantity==3 and base[1].quantity is None

def test_clear_count():
    for marker in ("购","计","共"):
        s="商品名称：测试毛巾（蓝色）"+marker+"2件"
        r=parse_page([GlyphItem("YT0000000003001",10,64,12),GlyphItem("寄",10,245,12),GlyphItem(s,12,390,11)],"t.xps",1,page_width=287,page_height=491)
        assert attrs(r.items)==[("","测试毛巾","蓝色",2)]
        assert attrs(product_lines([s],WaybillRecord())[0])==attrs(r.items)

def test_worker_start_fallback(monkeypatch):
    from src import ocr_engine as oe
    mgr=oe.OcrEngineManager()
    def fail(*a,**k):raise OSError()
    monkeypatch.setattr(oe.PersistentRapidOcrPackWorker,"send_command",fail)
    monkeypatch.setattr(oe,"is_local_rapidocr_installed",lambda:False)
    monkeypatch.setattr(mgr,"_probe_winrt_available",lambda:True)
    monkeypatch.setattr(oe.PersistentWindowsOcrWorker,"send_command",lambda *a,**k:dict(ok=True,items=[dict(text="商品名称：茶杯【2件】")]))
    try:
        assert mgr.recognize_image_bytes(goods_review.test_png()).engine_id=="windows_ocr"
        assert not mgr.recognize_image_bytes(goods_review.test_png(),allow_winrt_fallback=False).ok
    finally:mgr.shutdown()

def test_raster_recheck(monkeypatch):
    from PIL import Image
    im=Image.new("RGB",(660,166),"white")
    def result(q,score):
        rows=[CODE+"薄款内衣肤色,M("+str(q)+")","共"+str(q)+"件"]
        return OcrRunResult(True,[OcrTextItem(s,10,40*j+10,440,28,score) for j,s in enumerate(rows)],660,166,engine_id="rapidocr_pack")
    mgr=get_default_ocr_manager()
    for qty,ok in [(2,False),(1,True)]:
        stream=iter([result(1,.92),result(qty,.99)])
        monkeypatch.setattr(mgr,"recognize_pil",lambda *a,**kw:next(stream))
        im.putpixel((2,2),(0,0,0))
        p=page_evidence.Sheet(287,491,"XPS")
        p.raster(im,WaybillRecord(),(0,600,840,200))
        lines,why=reader.proof(p)
        assert bool(lines)==ok and not p.crop
