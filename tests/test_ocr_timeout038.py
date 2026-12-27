"""Check the real pipe retry loops and ordered scheduler without starting a device."""
import io
import json
from threading import Event
from types import SimpleNamespace

import pytest
from src import ocr_engine as oe
from src.ocr_schedule import Pool, Plan


@pytest.mark.parametrize("event,starts", [
    ("healthy", ["lane"]),
    ("timeout", ["lane", "fallback", "lane"]),
    ("late", ["lane", "fallback", "lane"]),
    ("exit", ["lane", "lane"]),
    ("cancel", ["lane"]),
    ("unavailable", ["lane", "fallback", "fallback", "lane"]),
])
def test_ocr_recovery_preserves_order_and_bounds_start_count(tmp_path, monkeypatch, event, starts):
    exe = tmp_path/"empty.test"
    exe.touch()
    m = oe.OcrEngineManager()
    m._pack_exe = exe
    stop = Event()
    spawned, reads = [], []
    def spawn(worker):
        spawned.append("lane" if worker.lane else "fallback")
        proc = SimpleNamespace(pid=len(spawned), poll=lambda:None, stdin=io.BytesIO(),
                               stdout=io.BytesIO(), terminate=lambda:None, wait=lambda **kw:0)
        worker._proc = proc
        return proc
    def reply(worker, proc, timeout):
        assert timeout == (15 if worker.lane else 25)
        req = json.loads(proc.stdin.getvalue().splitlines()[-1])
        index = {"QQ==":"A", "Qg==":"B", "Qw==":"C"}[req["image_b64"]]
        reads.append(index)
        pid = proc.pid
        if index == "B":
            if worker.lane and event=="timeout":
                return None
            if worker.lane and event=="late":
                pid -= 1
                index = "stale"
            if event=="exit" and proc.pid==1:
                return b""
            if event=="cancel":
                stop.set()
            if event=="unavailable":
                return None
        return json.dumps(dict(ok=True,pid=pid,items=[
            dict(text=index,score=.999,box=[[0,0],[100,20]])])).encode()
    monkeypatch.setattr(oe.PersistentRapidOcrPackWorker, "_spawn_locked", spawn)
    monkeypatch.setattr(oe.PersistentRapidOcrPackWorker, "_readline_timeout", reply)
    monkeypatch.setattr(oe, "is_local_rapidocr_installed", lambda: False)
    monkeypatch.setattr(oe, "get_default_ocr_manager", lambda:m)
    monkeypatch.setattr(m, "cache_identity", lambda:1)
    pool = Pool()
    try:
        results = list(pool.ordered(lambda page:m.recognize_image_bytes(page,allow_winrt_fallback=False),
                      [b"A",b"B",b"C"],stop.is_set,fixed=Plan(1,1,"test")))
        print(event, "spawns",spawned,"reads",reads)
        assert spawned == starts
        assert reads.count("A")==1
        if event=="cancel":
            assert reads==["A","B"] and len(results)==1
            assert results[0].items[0].text=="A"
            return
        assert reads.count("C")==1
        assert len(results)==3 and results[0].items[0].text=="A" and results[2].items[0].text=="C"
        if event=="unavailable":
            assert not results[1].ok and results[1].error and not results[1].items
        else:
            assert results[1].ok and results[1].items[0].text=="B"
    finally:
        pool.close()
        m.shutdown()
