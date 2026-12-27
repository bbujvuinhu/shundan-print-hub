"""Full-page OCR may feed two local consumers once, never independent confirmation."""
from types import SimpleNamespace

import pytest
from PIL import Image

from src import ocr_engine as oe, ocr_schedule


@pytest.fixture
def reading(monkeypatch):
    rec = SimpleNamespace(file_sha256="a"*64, page_id="p", page_index=1, tracking_no="YT0000000796001")
    token = SimpleNamespace(is_cancelled=False)
    worker = SimpleNamespace(pid=43, worker_exe="pack")
    lane = SimpleNamespace(worker=worker, pool=SimpleNamespace(failed_until=0))
    monkeypatch.setattr(ocr_schedule.CONTEXT, "lane", lane, raising=False)
    calls = []
    mgr = oe.OcrEngineManager()
    mgr._pack_exe = "pack"
    rev = [1]
    monkeypatch.setattr(oe, "get_default_ocr_manager", lambda: mgr)
    monkeypatch.setattr(mgr, "cache_identity", lambda: rev[0])
    def recognize(raw, **kw):
        calls.append((raw, kw))
        return oe.OcrRunResult(True, [oe.OcrTextItem(rec.tracking_no, 5, 8, 80, 11, .994),
                                      oe.OcrTextItem("合计5件", 9, 45, 33, 12, .991)],
                               120, 160, engine_id="rapidocr_pack")
    monkeypatch.setattr(mgr, "recognize_image_bytes", recognize)
    return SimpleNamespace(**locals(), image=Image.new("RGB", (120, 160), "white"))


def test_one_read_shared_once_only_for_two_views(reading):
    f = reading
    page = oe.FullPageRead(f.rec, f.token)
    first = page.read(f.rec, f.image, capture=True)
    second = page.read(f.rec, f.image.copy(), capture=False)
    assert len(f.calls) == 1
    assert first.items == second.items and second.items[-1].score == .991
    page.read(f.rec, f.image, capture=False)
    oe.FullPageRead(f.rec, f.token).read(f.rec, f.image, capture=False)
    assert len(f.calls) == 3
    assert all(k == dict(use_cls=False, max_side_len=1600,
                         allow_winrt_fallback=False, verbatim=True) for _, k in f.calls)


@pytest.mark.parametrize("change", [
    "pixel", "mode", "size", "owner", "tracking", "file", "page", "engine", "cancel",
    "weak", "empty", "timeout", "cached", "fallback", "wrong_code", "other_thread",
    "worker", "degraded", "out_of_bounds", "two_codes", "bad_size",
])
def test_require_fresh_read_when_not_equivalent(reading, change):
    from copy import copy
    from concurrent.futures import ThreadPoolExecutor
    f = reading
    page = oe.FullPageRead(f.rec, f.token)
    first = page.read(f.rec, f.image, capture=True)
    if change == "pixel": f.image.putpixel((1, 1), (0, 0, 0))
    if change == "mode": f.image = f.image.convert("L")
    if change == "size": f.image = f.image.resize((119, 160))
    if change == "owner": f.rec = copy(f.rec)
    if change == "tracking": f.rec.tracking_no = "YT0000000796011"
    if change == "file": f.rec.file_sha256 = "f"*64
    if change == "page": f.rec.page_index = 2
    if change == "engine": f.rev[0] += 1
    if change == "cancel": f.token.is_cancelled = True
    if change == "worker": f.worker.pid += 1
    if change == "degraded": f.lane.pool.failed_until = float("inf")
    if change == "weak": first.items[1].score = .97
    if change == "empty": first.items.clear()
    if change == "timeout": first.error = "timeout"
    if change == "cached": first.from_cache = True
    if change == "fallback": first.engine_id = "windows_ocr"
    if change == "wrong_code": first.items[0].text = "YT0000000796011"
    if change == "out_of_bounds": first.items[1].x = 190
    if change == "two_codes": first.items.append(copy(first.items[0]))
    if change == "bad_size": first.width += 1
    if change == "other_thread":
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(page.read, f.rec, f.image, capture=False).result()
    else:
        page.read(f.rec, f.image, capture=False)
    assert len(f.calls) == 2
