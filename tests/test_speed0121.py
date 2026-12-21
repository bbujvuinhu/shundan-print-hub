"""Only synthetic cases, in-memory device boundary. Use run_isolated081.py."""
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from src import isolated_guard, runtime
from src import page_evidence as pe
from src.adaptive import Store
from src.async_jobs import AsyncJobManager
from src.history_db import HistoryDB
from src.image_xps import PageImages
from src.mdparse import parse_file
from src.ocr_engine import OcrEngineManager, get_default_ocr_manager
from src.preview_worker import PersistentWpfPreviewWorker, PreviewRenderResult
from tests.bench_cpu06 import fixture

assert isolated_guard.active() and not runtime.formal()


def test_coalesced_map_version_context_and_retry(tmp_path,monkeypatch):
    path = fixture(tmp_path,451,"文字层","水杯 【3件】")
    rec = parse_file(path)[0]
    entered, resume = Event(), Event()
    calls = []
    actual = pe.extract
    def extract(*a,**kw):
        calls.append(1)
        entered.set()
        assert resume.wait(10)
        page = actual(*a,**kw)
        if len(calls)==1:
            page.note = "本机 OCR 未能读取本区"
        return page
    monkeypatch.setattr(pe,"extract",extract)
    with ThreadPoolExecutor(4) as pool:
        future=pool.submit(pe.inspect,rec)
        assert entered.wait(5)
        import time
        rest=[pool.submit(pe.inspect,rec) for _ in range(3)]
        time.sleep(.1)
        resume.set()
        assert all(r.result() is future.result() for r in rest)
    assert len(calls)==1 and future.result().note
    assert not pe.inspect(rec).note
    assert pe.inspect(rec).words and len(calls)==2
    rec.shop_name="不同门店"
    pe.inspect(rec)
    rec.rotation=180
    pe.inspect(rec)
    get_default_ocr_manager().clear_cache()
    pe.inspect(rec)
    assert len(calls)==5
    fixture(tmp_path,451,"文字层","水杯 【9件】")
    with pytest.raises(ValueError,match="原件已变"):
        pe.inspect(rec)
    assert parse_file(path)[0].items[0].quantity==9


def test_preview_geometry_content_and_budget(tmp_path,monkeypatch):
    p=Path(tmp_path)/"x.xps"
    p.write_bytes(Path("assets/drill/7.xps").read_bytes())
    w=PersistentWpfPreviewWorker()
    calls=[]
    def render(*a,**kw):
        calls.append(kw["max_width"])
        return PreviewRenderResult(True, b"sample")
    monkeypatch.setattr(w,"render_standard_xps",render)
    assert w.render_file_page(p,1,page_id="same").ok
    assert w.render_file_page(p,1,page_id="same").from_cache
    assert w.render_file_page(p,2,page_id="same").ok
    w.render_file_page(p,1,page_id="same",max_width=1080)
    w.render_file_page(p,1,page_id="same",trim_margins=False)
    p.write_bytes(Path("assets/drill/4.xps").read_bytes())
    assert not w.render_file_page(p,1,page_id="same").from_cache and len(calls)==5
    for i in range(20):
        w._cache_put(((i,),1),PreviewRenderResult(True,b"A"*1024**2))
    assert w.cache_size<=16
    w.shutdown()


def test_engine_config_replaced(tmp_path,monkeypatch):
    folder=tmp_path/"ocr_pack"
    base=folder/"_internal"/"rapidocr_onnxruntime"
    base.mkdir(parents=True)
    (folder/"shundan_ocr_worker.exe").write_bytes(b"never executed")
    config=base/"config.yaml"
    config.write_bytes(b"first")
    monkeypatch.setenv("SHUNDAN_OCR_PACK_DIR",str(folder))
    mgr=OcrEngineManager()
    stamp=mgr.cache_identity()
    mgr.remember_evidence("sample",1,"old",("proof","line"))
    config.write_bytes(b"replacement")
    assert mgr.cache_identity()!=stamp and not mgr.evidence("sample",1)
    assert not mgr.detect_engine().worker_running


def test_withdrawn_recipe_during_write_cannot_commit(tmp_path,monkeypatch):
    job=AsyncJobManager()
    started, resume = Event(), Event()
    from src import async_jobs
    actual=async_jobs.compute_file_sha256
    def delay(path):
        result=actual(path)
        started.set()
        assert resume.wait(15)
        return result
    monkeypatch.setattr(async_jobs,"compute_file_sha256",delay)
    with HistoryDB(tmp_path/"history.sqlite") as db:
        store=Store(db)
        pack=json.loads(Path("assets/drill/recipe.json").read_text("utf8"))
        store.install(pack)
        store.choose(pack["layout"],1)
        rec=parse_file(Path("assets/drill/6.xps"),enable_ocr=True,defer_ocr=True)[0]
        db.record_received_batch([rec])
        job.submit_ocr_backfill([rec],history_db=db)
        assert started.wait(20)
        store.choose(pack["layout"])
        resume.set()
        assert job.wait_for_done(20000)
        saved=db.load_active_pages()[0]
        assert not saved.items and "适配版本已变" in saved.goods_review
    job.shutdown(shutdown_ocr=False)


def test_retry_does_not_keep_raw_pixels(tmp_path):
    from zipfile import ZipFile
    f=fixture(tmp_path,452,"整页位图","毛巾 【2件】")
    with ZipFile(f) as z:
        block=z.read("Documents/1/Resources/goods.png")
    parts=PageImages()
    parts.append(("one",block))
    assert parts.open(block)[0] is parts.open(block)[0]
    assert 0<=parts.available<16*1024*1024
    assert not PageImages().decoded


def test_open_one_page_reads_only_its_parts(monkeypatch):
    from zipfile import ZipFile
    from src.mdparse import load_xps_pages_with_parts
    data = Path("assets/drill/7.xps").read_bytes()
    expected = load_xps_pages_with_parts(data)
    reads = []
    read = ZipFile.read
    def watch(z, name, *args, **kwargs):
        if str(name).endswith(".fpage"):
            reads.append(name)
        return read(z, name, *args, **kwargs)
    monkeypatch.setattr(ZipFile,"read",watch)
    assert load_xps_pages_with_parts(data,only_page=3)==[expected[2]]
    assert reads == [expected[2][1]]


def test_manual_browse_preserves_unopened_evidence(monkeypatch):
    from collections import OrderedDict
    from types import SimpleNamespace
    monkeypatch.setattr(pe,"_cache",OrderedDict())
    monkeypatch.setattr(pe,"_key",lambda key:key)
    def load():
        return SimpleNamespace(calls=1,words=[],crop=b"",note="")
    first=pe._inspect("unopened",load,incoming=True)
    for k in range(28):
        pe._inspect(k,load)
    assert len(pe._cache)==16
    assert pe._inspect("unopened",load) is first
    for k in range(30,50):
        pe._inspect(k,load)
    assert "unopened" not in pe._cache
