"""离线行为回归。只使用合成面单和临时 SQLite。"""
import zipfile
import io
import pytest
from PIL import Image, ImageDraw
from src.mdparse import parse_file, parse_page, parse_product_items, GlyphItem
from src.history_db import HistoryDB
from src.ocr_engine import get_default_ocr_manager, OcrTextItem, OcrRunResult
from src.reprocess import reprocess_page, apply_manual_override

TN = "YT" + "0" * 13
PRODUCT = "纯棉毛巾"

def fixture(path, text="", height=0):
    xml = ('<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
           f'<Glyphs OriginX="10" OriginY="60" FontRenderingEmSize="11" UnicodeString="{TN}"/>'
           '<Glyphs OriginX="10" OriginY="245" FontRenderingEmSize="11" UnicodeString="寄"/>')
    with zipfile.ZipFile(path,"w") as z:
        if text:
            xml+=f'<Glyphs OriginX="10" OriginY="285" FontRenderingEmSize="11" UnicodeString="{text}"/>'
        if height:
            im=Image.new("RGB",(600,145),"white")
            ImageDraw.Draw(im).rectangle((30,40,270,85),fill="black")
            buf=io.BytesIO()
            im.save(buf,format="PNG")
            z.writestr("Documents/1/goods.png",buf.getvalue())
            xml+=f'<Path><Path.Fill><ImageBrush ImageSource="/Documents/1/goods.png" Viewport="0,305,260,{height}"/></Path.Fill></Path>'
        z.writestr("Documents/1/Pages/1.fpage",xml+"</FixedPage>")
    return path

def test_position_and_remark_do_not_consume_product():
    for y in (300,304,305,330):
        r=parse_page([GlyphItem(TN,10,65,11),GlyphItem(PRODUCT,10,y,11)],"a.xps",1,page_width=287,page_height=491)
        assert r.product_info==PRODUCT and r.recipient!=PRODUCT and r.tracking_no==TN
    items,note=parse_product_items(["备注：轻放",PRODUCT])
    assert items[0].text==PRODUCT and note=="轻放"
    for unsafe in ("收件人：测试", "浙江省杭州市示例路8号", "扫码领券", TN, "联系手机：138****0000"):
        assert not parse_product_items([unsafe])[0]

def test_narrow_partial_and_failed_retry(tmp_path,monkeypatch):
    mgr=get_default_ocr_manager()
    mgr.clear_cache()
    def goods(*a,**kw):
        return OcrRunResult(True,[OcrTextItem(PRODUCT+" 【2件】",20,10,100,35)],engine_id="test")
    path=fixture(tmp_path/"a.xps",height=64)
    monkeypatch.setattr(mgr,"recognize_pil",lambda *a,**k: OcrRunResult(False,[],error="fail"))
    first=parse_file(path,enable_ocr=True)[0]
    assert not first.items
    monkeypatch.setattr(mgr,"recognize_pil",goods)
    assert reprocess_page(first,enable_ocr=True).items[0].quantity==2
    both=parse_file(fixture(path,"商品名称：茶杯 【1件】",65),enable_ocr=True)[0]
    assert len(both.items)==2
    assert len(reprocess_page(both,enable_ocr=True).items)==2
    partial=parse_file(path,enable_ocr=True,defer_ocr=True)[0]
    assert len(partial.items)==1 and len(reprocess_page(partial,enable_ocr=True).items)==2

def test_retry_keeps_manual_and_historical_identity(tmp_path):
    path=fixture(tmp_path/"d.xps")
    with HistoryDB(tmp_path/"d.sqlite") as db:
        r=parse_file(path)[0]
        db.record_received_batch([r])
        apply_manual_override(r,{"product_info":"茶杯\n毛巾"},db)
        assert len(r.items)==2
        reprocess_page(r,db)
        assert len(db.load_active_pages()[0].items)==2 and r.manual_verified
        apply_manual_override(r,{"product_info":""},db)
        assert not reprocess_page(r,db).items
        fixture(path,"商品名称：小熊")
        with pytest.raises(ValueError):
            reprocess_page(r,db)
        db.archive_pages_to_completed([r],batch_id="a")
        with pytest.raises(ValueError):
            reprocess_page(r,db)

def test_raw_bitmap_and_upper_strip(tmp_path,monkeypatch):
    import src.raw_parser as raw
    mgr=get_default_ocr_manager()
    def goods(*a,**kw):
        return OcrRunResult(True,[OcrTextItem(PRODUCT+" 【2件】",20,10,100,35)],engine_id="test")
    monkeypatch.setattr(mgr,"recognize_pil",goods)
    path=fixture(tmp_path/"a.xps",height=65)
    with zipfile.ZipFile(path) as z:
        data=[(k,z.read(k).replace(b"0,305,260",b"0,95,260")) for k in z.namelist()]
    with zipfile.ZipFile(path,"w") as z:
        for k,v in data:
            z.writestr(k,v)
    assert parse_file(path,enable_ocr=True)[0].items[0].quantity==2
    img=Image.new("1",(600,145),1)
    ImageDraw.Draw(img).rectangle((30,40,270,85),fill=0)
    data=img.tobytes()
    data=b"\r\nPRINT 1,1\r\n"+data[13:]
    payload=(f'SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"{TN}"\r\n'
              'BITMAP 10,340,75,145,0,').encode("ascii")+data+b"\r\nPRINT 1,1\r\n"
    path=tmp_path/"s.prn"
    path.write_bytes(payload)
    assert raw.split_tspl_labels(payload)==[payload]
    rec=parse_file(path,enable_ocr=True,defer_ocr=True)[0]
    assert getattr(rec,"_needs_ocr_backfill",False) and not rec.items
    assert reprocess_page(rec,enable_ocr=True).items[0].quantity==2
    assert rec.raw_payload==payload and path.read_bytes()==payload
    assert not parse_file(path,enable_ocr=False)[0].items
