"""Construct tiny synthetic XPS pages in the temporary profile. No external inputs."""
from threading import Event
from zipfile import ZipFile

import pytest

from src import detail_links, reader, three_lines, vault
from src.history_db import HistoryDB
from src.mdparse import parse_file

NUMBER = "YT0000000000341"
ADDRESS = "示例省测试市合成区演示路8号"


def page(folder, kind, *, shop="样例店", number=NUMBER):
    path = folder / (kind + ".xps")
    lines = [
        "商品详单" if kind == "sheet" else "圆通速递",
        "运单号：" + number,
        "店铺：" + shop,
    ]
    if kind == "sheet":
        lines += ["商品名称：样例毛巾 SKU：DEMO-1 规格：蓝色 数量：2件"]
    else:
        lines += ["收件地址：" + ADDRESS, "寄件地址：演示省测试市样例街1号",
                  "内容超出打印项，已生成商品详单。" if kind == "main" else "商品名称：样例笔 ×3件"]
    glyphs = "".join(
        f'<Glyphs OriginX="24" OriginY="{40 + i * 80}" FontRenderingEmSize="14" UnicodeString="{text}"/>'
        for i, text in enumerate(lines)
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("Documents/1/Pages/1.fpage",
                         '<FixedPage Width="400" Height="640" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                         + glyphs + "</FixedPage>")
    record, = parse_file(path, enable_ocr=False)
    return record


def test_pair_read_and_split(tmp_path):
    main = page(tmp_path, "main")
    sheet = page(tmp_path, "sheet")
    with HistoryDB(tmp_path / "test.sqlite") as db:
        reader.install(db)
        db.record_received_batch([sheet, main])
        assert detail_links.reconcile(db) == {main.page_id, sheet.page_id}
        row, = db.load_active_pages()
        assert row.page_id == main.page_id and row.detail["pages"] == [sheet.page_id]
        assert [(item.sku, item.quantity) for item in row.items] == [("DEMO-1", 2)]
        query = reader.request("只阅读商品信息、运单号、地址信息")
        result = reader.read(row, 1, query, False, True, Event(), db=db)
        entry, = three_lines.report([result])
        assert entry["state"] == "完整" and not entry["written"] and entry["calls"] == 0
        assert three_lines.text(entry, True).splitlines() == [
            "商品信息：样例毛巾 SKU DEMO-1 蓝色 ×2件", "运单号：" + NUMBER, "地址信息：" + ADDRESS]
        assert NUMBER not in three_lines.text(entry) and ADDRESS not in three_lines.text(entry)
        three_lines.save(db, [entry])
        assert three_lines.load(db) == three_lines.unpack(three_lines.pack([entry]))
        detail_links.separate(db, row.page_id, row.detail["pages"])
        assert not detail_links.reconcile(db)
        assert {r.page_id for r in db.load_active_pages()} == {main.page_id, sheet.page_id}
        assert not db.list_print_batches()


@pytest.mark.parametrize("variation", [{"shop": "另一家合成店"}, {"number": "YT0000000100341"}])
def test_cross_shop_and_same_tail_stay_separate(tmp_path, variation):
    with HistoryDB(tmp_path / "test.sqlite") as db:
        db.record_received_batch([page(tmp_path, "main"), page(tmp_path, "sheet", **variation)])
        assert not detail_links.reconcile(db)
        assert len(db.load_active_pages()) == 2


def test_read_only_and_fill_are_distinct(tmp_path):
    row = page(tmp_path, "ordinary")
    row.items = []
    row.product_info = row.sku = ""
    for fill in (False, True):
        result = reader.read(row, 1, reader.Query(three=True, fill=fill), False, True, Event())
        assert result.triplet[1:] == (NUMBER, ADDRESS)
        assert not result.attempts
        assert bool(result.proposed) == fill
        if fill:
            item, = result.proposed
            assert item.quantity == 3 and ADDRESS not in item.text and NUMBER not in item.text


def test_renamed_encrypted_original_rejected(tmp_path):
    path = tmp_path / "sample.prn"
    path.write_bytes(vault.HEADER + b"synthetic")
    with pytest.raises(vault.ProtectedOriginal):
        vault.check_import_file(path)


def test_negative_detail_cache_only_keeps_a_flag(tmp_path, monkeypatch):
    from src import detail_sheet
    from src.ocr_engine import get_default_ocr_manager
    from tests.bench_cpu06 import fixture

    manager = get_default_ocr_manager()
    manager.clear_cache()
    path = fixture(tmp_path, 12, "普通图", "品名：样例笔")
    row, = parse_file(path, enable_ocr=False)
    data = path.read_bytes()
    part = "Documents/1/Pages/1.fpage"
    with ZipFile(path) as archive:
        xml = archive.read(part)
    replies = iter([([], False), (["品名：样例笔"], True), (["品名：样例笔"], False)])
    monkeypatch.setattr(detail_sheet, "raster_lines", lambda image: next(replies))
    for _ in range(4):
        assert not detail_sheet.read(row, data, part, xml, None, ocr=True)
    keys = [k for k in manager._cache if k[2].startswith("no-detail:")]
    assert len(keys) == 1 and manager.cache_get(keys[0]) is True

    calls = []

    def with_notice(image):
        calls.append(image.size)
        return ["内容超出打印项，已生成商品详单。"], False

    monkeypatch.setattr(detail_sheet, "raster_lines", with_notice)
    assert detail_sheet.read(row, data, part, xml, None, ocr=True, refresh=True)
    assert detail_sheet.read(row, data, part, xml, None, ocr=True)
    assert row.detail["role"] == "main" and len(calls) == 2
    manager.clear_cache()
