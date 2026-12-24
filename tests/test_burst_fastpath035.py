"""No OCR on intake. A failed process retries once through the standard CPU client."""
from io import BytesIO
from zipfile import ZipFile

from PIL import Image
import zxingcpp

from src.mdparse import parse_file
from src.ocr_engine import get_default_ocr_manager, PersistentRapidOcrPackWorker
from src.ocr_schedule import Pool
from tests.bench_cpu06 import fixture


def test_text_and_barcode_before_ocr(tmp_path,monkeypatch):
    def forbidden(*a,**k):
        raise AssertionError("heavy OCR entered the admission pass")
    manager=get_default_ocr_manager()
    monkeypatch.setattr(manager,"recognize_pil",forbidden)
    monkeypatch.setattr(manager,"recognize_image_bytes",forbidden)
    f=fixture(tmp_path,211,"文字层","商品名称：茶杯【2件】")
    r,=parse_file(f,enable_ocr=True,defer_ocr=True)
    assert r.tracking_no=="YT0000000000211" and r.items[0].quantity==2
    f=fixture(tmp_path,212,"整页位图","茶杯【1件】")
    with ZipFile(f) as z:
        data={k:z.read(k) for k in z.namelist()}
    code="YT0000000000212"
    sample=zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(code,zxingcpp.BarcodeFormat.Code128),scale=2)
    raster=Image.frombytes("L",(sample.shape[1],sample.shape[0]),bytes(sample))
    sheet=Image.new("L",(600,1000),255)
    sheet.paste(raster,(30,150))
    buf=BytesIO()
    sheet.save(buf,"PNG")
    data["Documents/1/Resources/goods.png"]=buf.getvalue()
    with ZipFile(f,"w") as z:
        for k,v in data.items():
            z.writestr(k,v)
    r,=parse_file(f,enable_ocr=True,defer_ocr=True)
    assert r.tracking_no==code and r.product_issue=="待补识别" and not r.items


def test_failure_downgrades_and_retries_once(monkeypatch):
    manager=get_default_ocr_manager()
    manager.cache_identity()
    if not manager._pack_exe:
        import pytest
        pytest.skip("requires the installed CPU worker")
    calls=[]
    def request(worker,payload):
        calls.append(bool(worker.lane))
        if worker.lane:
            raise OSError("simulated process failure")
        return dict(ok=True,items=[dict(text="样品",score=.99,box=[[0,0],[50,20]])])
    monkeypatch.setattr(PersistentRapidOcrPackWorker,"send_command",request)
    pool=Pool()
    try:
        output,=list(pool.ordered(lambda data: manager.recognize_image_bytes(data),[b"simulated"],lambda:False))
        assert output.ok and output.items[0].text=="样品"
        assert calls==[True,False] and pool.plan().reason=="引擎降级"
        assert (pool.plan().workers,pool.plan().threads)==(1,1)
    finally:
        pool.close()
