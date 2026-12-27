"""Isolated, synthetic transfer gaps. Existing layouts are a precondition, never an answer."""
from io import BytesIO
from zipfile import ZipFile

from PIL import Image, ImageDraw
from src.page_evidence import inspect
from tests.test_automatic_labels import (
    desk, opened, train, item, ready, push, custom, quantities, wait, authorize, ProfileHTTP,
)
from tests.test_live091 import Memory


def damaged(n, title, *, rows=2, at=47, extra="", **opts):
    payload = custom(n, title, extra=extra, **opts)
    buffer = BytesIO()
    with ZipFile(BytesIO(payload)) as z, ZipFile(buffer, "w") as out:
        for key in z.infolist():
            raw = z.read(key)
            if key.filename.endswith("/goods.png"):
                im = Image.open(BytesIO(raw)).convert("RGB")
                ImageDraw.Draw(im).rectangle((0,at,im.width-1,at+rows-1),fill="white")
                b = BytesIO()
                im.save(b, "PNG")
                raw = b.getvalue()
            out.writestr(key,raw)
    return buffer.getvalue()


def send(win, n, *values, **opts):
    raw = damaged(n, item(*values)["line"], **opts)
    win._tcp_receiver._handle_client(Memory(raw), ("memory",0), n)


def test_missed_heading_only_after_learning_no_post_no_other_shop(formal_session, tmp_path):
    with opened(tmp_path) as win:
        remote = train(win)
        assert remote.n==1
        # Different physical label and product than either teaching example.
        send(win,3,"茶杯","红",11)
        send(win,4,"抱枕","天蓝",16,shop="错店")
        # No new item should come from a shifted strip, a conflicting total, or another packing slip.
        send(win,5,"茶杯","红",11,shift=38)
        for i,text in enumerate(("合计 7 件","合计 11 双","商品详单另出"),6):
            send(win,i,"茶杯","红",11,extra=f'<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{text}"/>')
        ready(win,8)
        got = quantities(win)
        assert remote.n==1 and not win.history_db.list_print_batches()
        assert got[3:]==[[]]*5
        assert got[2]==[("茶杯","红",11)]
        assert "版式" in win.records[2].product_source and not win.records[2].manual_verified
        # The shared original evidence stays redacted. No recovered line for upload.
        page=inspect(win.records[2])
        assert not page.goods() and not page.crop
        assert all(w.text=="已遮盖" for w in page.words if w.source=="CPU")
        with win.history_db.batch_transaction(read_only=True) as c:
            assert c.execute("SELECT COUNT(*) FROM read_preference WHERE k GLOB 'xps_band/*'").fetchone()[0]==2
    with opened(tmp_path) as win:
        win.recognition._opener=remote
        wait(450)
        assert quantities(win)==got and remote.n==1
        assert not win.recognition.key()
        send(win,9,"手套","灰色",3)
        ready(win,9)
        assert quantities(win)[-1]==[("手套","灰色",3)]
        assert remote.n==1 and not win.history_db.list_print_batches()


def test_no_bridge_on_an_unlearned_layout(desk):
    remote=ProfileHTTP()
    remote.items=[item("雨伞","黄",8)]
    authorize(desk,remote)
    send(desk,1,"雨伞","黄",8)
    ready(desk,1)
    assert quantities(desk)==[[]] and not remote.n


def test_rule_removal_prevents_new_repair(desk):
    from src.ui.recognition import RecognitionDialog
    remote = train(desk)
    desk.recognition.set_key("")
    settings = RecognitionDialog(desk)
    settings.forget_bands.click()
    settings.reject()
    send(desk, 3, "茶杯", "红", 11)
    ready(desk, 3)
    assert quantities(desk)[2:] == [[]] and remote.n == 1


def test_only_the_intersecting_overlay_blocks_the_item(desk):
    remote=train(desk)
    desk.recognition.set_key("")
    # Text painted over a bitmap can change what the package on paper says.
    for i,(y,text) in enumerate(((315,"备注：作废"), (314,"9"), (380,"备注：加急")),3):
        send(desk,i,"茶杯","红",11,
             extra=f'<Glyphs OriginX="176" OriginY="{y}" FontRenderingEmSize="12" UnicodeString="{text}"/>')
    ready(desk,5)
    assert quantities(desk)[2:]==[[],[],[("茶杯","红",11)]]
    assert remote.n==1


def test_wider_gap_cannot_be_bridged(desk):
    remote=train(desk)
    send(desk,3,"雨衣","蓝",6,rows=4)
    send(desk,4,"雨衣","蓝",6,rows=5)
    ready(desk,4)
    assert remote.n==1
    assert quantities(desk)[2:]==[[],[]]

def test_overpaint_is_not_an_eligible_cloud_crop(desk):
    remote = ProfileHTTP()
    remote.items = [item("手套", "白", 8)]
    authorize(desk, remote)
    for n, text in enumerate(("备注：作废", "6"), 1):
        push(desk, n, item("手套", "白", 8), extra=(
            f'<Glyphs OriginX="174" OriginY="316" FontRenderingEmSize="12" UnicodeString="{text}"/>'))
    ready(desk, 2)
    assert not remote.n and quantities(desk) == [[], []]
    assert all(not inspect(r).crop for r in desk.records)


def test_two_pixel_variants_both_need_one_high_confidence_line(monkeypatch):
    from types import SimpleNamespace
    from src import strip_gap, ocr_engine
    gray = Image.new("L", (620, 116), "white")
    draw = ImageDraw.Draw(gray)
    for column in range(19, 564, 23):
        draw.rectangle((column, 21, column+7, 72), fill="black")
    draw.rectangle((0, 47, 620, 48), fill="white")
    assert strip_gap._interruption(gray) == (47, 49)
    untouched = gray.tobytes()
    text = "品目:茶杯(红)计11件"
    good = SimpleNamespace(text=text, score=.999)
    def attempt(rows):
        def once(im, **params):
            assert im.size == gray.size and im.mode == "RGB"
            assert params == dict(max_side_len=1600, allow_winrt_fallback=False, verbatim=True)
            calls.append(im.tobytes())
            answer = next(data)
            return SimpleNamespace(ok=answer is not None, items=answer)
        data = iter(rows)
        calls = []
        monkeypatch.setattr(ocr_engine, "get_default_ocr_manager",
                            lambda: SimpleNamespace(recognize_pil=once))
        result = strip_gap._reads(gray, 47, 49)
        assert gray.tobytes() == untouched and 1 <= len(calls) <= 2
        if len(calls) == 2:
            assert calls[0] != calls[1]
        return result
    assert attempt(([good], [good])) == text
    for bad in (None, [], [good, good], [SimpleNamespace(text=text, score=.989)],
                [SimpleNamespace(text=text.replace("11","1"), score=.999)]):
        assert not attempt(([good], bad)) and not attempt((bad, [good]))


def test_first_read_never_allows_a_substituted_product_or_number(desk, monkeypatch):
    from copy import copy
    from dataclasses import replace
    from src import strip_gap
    remote = train(desk)
    send(desk, 3, "茶杯", "红", 11)
    ready(desk, 3)
    rec = copy(desk.records[-1])
    page = inspect(rec)
    assert rec.items and page.ink_gap and remote.n == 1
    correct = "品目:茶杯(红)计11件"
    def try_line(line, sheet=page):
        monkeypatch.setattr(strip_gap, "_reads", lambda *args: line)
        return strip_gap.recover(desk.history_db, rec, sheet)
    assert not try_line(correct)  # A later pass cannot change an existing record.
    rec.items = []
    assert try_line(correct)[0].quantity == 11
    for old, new in (("品目","品名"), ("茶杯","雨伞"), ("红","灰"), ("11","1"), ("件","双")):
        assert not try_line(correct.replace(old,new))
    changed = copy(page)
    changed.ink_gap = replace(page.ink_gap, pixels=bytes(32))
    assert not try_line(correct, changed)
    original = rec.file_sha256
    rec.file_sha256 = "a"*64
    assert not try_line(correct)
    rec.file_sha256 = original
    assert not desk.history_db.list_print_batches()
    assert remote.n == 1 and quantities(desk)[-1] == [("茶杯","红",11)]

def test_a_later_solid_cover_blocks_the_independent_image(desk):
    remote = train(desk)
    cover = '<Path Data="M 172,289 L 258,289 L 258,334 L 172,334 Z" Fill="#FFFFFF"/>'
    push(desk, 3, item("手套", "白", 8), extra=cover)
    send(desk, 4, "茶杯", "红", 11, extra=cover)
    push(desk, 5, item("手套", "白", 8), extra='<Canvas RenderTransform="1,0,0,1,0,92">'+cover+'</Canvas>')
    ready(desk, 5)
    assert quantities(desk)[2:] == [[], [], [("手套", "白", 8)]]
    assert all(not inspect(r).crop for r in desk.records[2:4]) and remote.n == 1

def test_local_quantity_cannot_come_from_behind_a_mask(desk):
    glyph = '<Glyphs OriginX="170" OriginY="314" FontRenderingEmSize="12" UnicodeString="9"/>'
    cover = '<Path Data="M 172,289 L 258,289 L 258,334 L 172,334 Z" Fill="#FFFFFF"/>'
    for n,xml in enumerate(("",glyph,cover),1):
        payload = custom(n, "商品名称：毛巾【3件】", extra=xml)
        desk._tcp_receiver._handle_client(Memory(payload), ("memory",0), n)
    ready(desk,3)
    actual = quantities(desk)
    assert actual == [[("毛巾","",3)], [], []], actual


def test_overprinted_source_bytes_remain_available_for_barcode_checks():
    from src.image_xps import extract_page_images_with_names
    from src.mdparse import load_xps_pages_with_parts

    def picture(after):
        payload = custom(87, item("毛巾","蓝",3)["line"], extra=after)
        _, part, xml = load_xps_pages_with_parts(payload)[0]
        images = extract_page_images_with_names(payload, part, xml)
        assert len(images) == 1
        raw = images[0][1]
        return raw, images.open(raw)[0] is not None

    cover = '<Path Data="M 160,299 L 240,299 L 240,322 L 160,322 Z" Fill="#000000"/>'
    glyph = '<Glyphs OriginX="175" OriginY="317" FontRenderingEmSize="11" UnicodeString="4"/>'
    raw, eligible = picture("")
    assert eligible and raw.startswith(b"\x89PNG")
    assert picture(cover) == (raw, False)
    assert picture(glyph) == (raw, False)
    assert picture(cover.replace("#000000","#00000000")) == (raw, True)
    for paint in (cover, glyph):
        assert picture('<Canvas Opacity="0">'+paint+'</Canvas>') == (raw, True)
        assert picture('<Canvas Clip="M 0,0 L 120,0 L 120,400 L 0,400 Z">'+paint+'</Canvas>') == (raw, True)
        assert picture('<Canvas RenderTransform="1,0,0,1,0,60">'+paint+'</Canvas>') == (raw, True)
