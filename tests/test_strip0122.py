"""Guard-only parity tests for reuse of merchandise strips."""
from copy import deepcopy
from PIL import Image
import pytest
from src import isolated_guard
from src.mdparse import parse_file
from src.ocr_engine import OcrTextItem, OcrRunResult, get_default_ocr_manager
from src.page_evidence import remember_strip, strip_result
assert isolated_guard.active()


def test_exact_local_strip_scope_and_fallback():
    r = parse_file("assets/drill/7.xps")[0]
    im = Image.new("RGB", (600, 146), "white")
    engine = get_default_ocr_manager()
    revision = engine.cache_identity()
    good = OcrRunResult(True,[OcrTextItem("手套(藏青)【2件】",10,20,300,40,.98)],*im.size,engine_id="rapidocr_pack")
    for change in (dict(score=.919),dict(x=350),dict(text="手套(藏青)【4件】"),
                   dict(text="扫码领券"),dict(text="联系收件人")):
        bad = deepcopy(good)
        for name, value in change.items():
            setattr(bad.items[0], name, value)
        remember_strip(r, im, bad, revision)
        assert not strip_result(r, im)
    remember_strip(r, im, good, revision)
    assert strip_result(r, im).items == good.items
    for name,value in (("page_index",2),("file_sha256","new"),("shop_name","异店"),
                       ("label_wave","新批"),("manual_verified",True),("rotation",180)):
        other = deepcopy(r)
        setattr(other,name,value)
        assert not strip_result(other, im)
    other = deepcopy(r)
    other.items[0].quantity = 3
    assert not strip_result(other, im)
    altered = im.copy()
    altered.putpixel((10,10),(1,2,3))
    assert not strip_result(r, altered)
    engine.clear_cache()
    assert not strip_result(r, im)
