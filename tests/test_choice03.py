"""Network-free negative cases and real bundled CPU activity."""
import io
import hashlib
from pathlib import Path
from threading import Event
import pytest
from src import ocr_choice as c, ocr_engine as oe, goods_review

def quality(**kwargs):
    return c.Score(**dict(dict(first=500,batch=1600,warm=640,memory=135,exact=10),**kwargs))

@pytest.mark.parametrize("state,win",[
    (dict(warm=530),True),(dict(warm=600),False),(dict(warm=510,wrong=1),False),
    (dict(warm=510,exact=9),False),(dict(warm=510,first=700),False),
    (dict(warm=510,batch=1700),False),(dict(warm=510,memory=177),False),
    (dict(warm=500,stable=False),False),(dict(warm=500,memory=0),False)])
def test_choice(state,win):
    assert c.verdict(quality(),quality(**state))[0]==win

def test_pin_and_cache(tmp_path,monkeypatch):
    good=b"ok"
    monkeypatch.setattr(c,"MODEL_SIZE",len(good))
    monkeypatch.setattr(c,"MODEL",hashlib.sha256(good).hexdigest())
    monkeypatch.setattr(c,"fetch",lambda stop:b"no")
    with pytest.raises(c.Unavailable,match="SHA-256"):c.model(tmp_path,Event())
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(c,"fetch",lambda stop:good)
    assert c.model(tmp_path,Event())[0]==good
    def offline(stop):raise OSError()
    monkeypatch.setattr(c,"fetch",offline)
    assert "缓存" in c.model(tmp_path,Event())[1]
    (tmp_path/c.NAME).write_bytes(b"no")
    with pytest.raises(c.Unavailable,match="下载失败"):c.model(tmp_path,Event())
    assert not list(tmp_path.glob("tmp*"))

def test_network_guard(monkeypatch):
    with pytest.raises(c.Unavailable):c.NoRedirect().redirect_request()
    class Fake(io.BytesIO):
        status=200
        def geturl(self):return c.URL
        def open(self,url,timeout):
            assert url.startswith("https://files.pythonhosted.org/") and timeout==10
            return self
    monkeypatch.setattr(c,"build_opener",lambda *x:Fake(b"invalid"))
    with pytest.raises(c.Unavailable,match="校验失败"):c.fetch(Event())
    cancel=Event()
    cancel.set()
    with pytest.raises(c.Unavailable,match="取消"):c.fetch(cancel)

def test_no_load_on_busy(monkeypatch):
    monkeypatch.setattr(c,"fetch",lambda stop:pytest.fail())
    assert "正忙" in c.choose(Event(),lambda:1)

def test_missing_runtime(tmp_path,monkeypatch):
    monkeypatch.setattr(c,"get_base_dir",lambda:tmp_path)
    monkeypatch.setattr(oe,"find_ocr_pack_worker",lambda:(None,None))
    monkeypatch.setattr(c,"fetch",lambda stop:pytest.fail())
    assert "完整随包" in c.choose(Event(),lambda:0)

def test_failed_session_uses_bundled(monkeypatch,tmp_path):
    class Temp:
        cleaned=False
        def cleanup(self):self.cleaned=True
    token=Temp()
    exe=tmp_path/"blocked.exe"
    exe.touch()
    mgr=oe.OcrEngineManager()
    real=oe.PersistentRapidOcrPackWorker.send_command
    def send(self,*args,**kwargs):
        if self.worker_exe==exe:return {"ok":False}
        return real(self,*args,**kwargs)
    monkeypatch.setattr(oe.PersistentRapidOcrPackWorker,"send_command",send)
    try:
        mgr.switch_candidate((token,exe))
        assert mgr.candidate and mgr._pack_exe==exe
        result=mgr.recognize_image_bytes(goods_review.test_png(),allow_winrt_fallback=False)
        assert result.ok and result.items and not mgr.candidate and token.cleaned
    finally:mgr.shutdown()


def test_winrt_cannot_supply_goods(tmp_path,monkeypatch):
    from src import image_xps, mdparse
    from src.ui.recognition_smoke import synthetic,LINE
    path=tmp_path/"goods.xps"
    synthetic(path)
    called=[]
    def windows(*a,**kw):
        called.append(True)
        return oe.OcrRunResult(True,[oe.OcrTextItem(LINE,10,10,480,38,.85)],600,146,engine_id="windows_ocr")
    oe.get_default_ocr_manager().clear_cache()
    monkeypatch.setattr(image_xps,"_run_adaptive_roi_ocr",windows)
    record=mdparse.parse_file(path,enable_ocr=True)[0]
    assert called and not record.items and "Windows OCR" in record.product_issue


def test_frozen_lookup_ignores_old_worker_and_reuses_only_verified_model(tmp_path, monkeypatch):
    """Do not launch a worker in a stale inherited directory, even on fallback."""
    import sys
    current, old = tmp_path/"new"/"ocr_pack", tmp_path/"old"/"ocr_pack"
    for pack in (current, old):
        pack.mkdir(parents=True)
        (pack/oe.OCR_WORKER_EXE_NAME).write_bytes(b"fixture only, never launch")
    monkeypatch.setattr(oe, "get_exe_dir", lambda: current.parent)
    monkeypatch.setattr(oe, "get_app_dir", lambda: old.parent)
    monkeypatch.setattr(oe, "missing_media", lambda: False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("SHUNDAN_OCR_PACK_DIR", str(old))
    assert oe.find_ocr_pack_worker() == (current, current/oe.OCR_WORKER_EXE_NAME)
    good = b"synthetic detector"
    monkeypatch.setattr(c, "MODEL_SIZE", len(good))
    monkeypatch.setattr(c, "MODEL", hashlib.sha256(good).hexdigest())
    monkeypatch.setattr(c, "fetch", lambda stop: pytest.fail("must stay offline"))
    (tmp_path/c.NAME).write_bytes(b"x"*len(good))
    (current/c.NAME).write_bytes(good)
    assert c.model(tmp_path, Event()) == (good, "随包轻量模型校验通过")
    (current/oe.OCR_WORKER_EXE_NAME).unlink()
    assert oe.find_ocr_pack_worker() == (None, None)
    with pytest.raises(c.Unavailable, match="随包"):
        c.model(tmp_path, Event())
