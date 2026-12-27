"""All images and records are synthetic. Only an in-process HTTP boundary is used."""
import base64
from hashlib import sha256
import io
import json
from threading import Event

from PIL import Image
import pytest

from src.recognition_cloud import Gateway, Policy, CloudError, CHAT_URL, MAX_GROUP, reservation
from tests.test_quick_read import png, label, Reply


class ProfileHTTP:
    credential = "offline-fixture-only"

    def __init__(self, items=()):
        self.posts = []
        self.items = dict(items)
        self.change = lambda result: result
        self.during = lambda: None
        self.status = 200
        self.n = 0

    def open(self, request, *, timeout):
        self.n += 1
        body = json.loads(request.data)
        self.posts.append(body)
        assert request.full_url == CHAT_URL and body["model"] == "deepseek-flash"
        assert body["thinking"] == {"type":"disabled"} and not body["stream"]
        assert "reasoning_effort" not in body
        parts = body["messages"][1]["content"]
        rows = []
        for i in range(0, len(parts), 2):
            tag = json.loads(parts[i]["text"])
            assert set(tag) == {"id", "y"} and tag["id"] == 1 + i // 2
            data = base64.b64decode(parts[i+1]["image_url"]["url"].split(",")[1], validate=True)
            a, b = tag["y"]
            item = self.items[data] if isinstance(self.items, dict) else self.items[len(rows)]
            rows.append(dict(id=tag["id"], **item, plan=[a-12, b+12, 2]))
        result = self.change({"rows": rows})
        self.during()
        content = json.dumps(result, ensure_ascii=False)
        doc = {"id":f"isolated-{self.n}", "model":"deepseek-flash",
               "choices":[dict(index=0, finish_reason="stop",
                               message=dict(role="assistant", content=content))],
               "usage":{"prompt_tokens":690, "completion_tokens":76}}
        reply = Reply(json.dumps(doc).encode())
        reply.status = self.status
        return reply


@pytest.fixture
def remote(tmp_path):
    api = Gateway(tmp_path / "cost.sqlite")
    api.set_key(ProfileHTTP.credential)
    api._opener = ProfileHTTP((png(i), label(i)) for i in range(MAX_GROUP))
    return api


def combined(api, n):
    return api.read_layouts([(png(i), 610, 680) for i in range(n)],
                            cancel=Event(), generation=api.generation)


@pytest.mark.parametrize("n", [1, 3, MAX_GROUP])
def test_flash_layout_and_goods_in_one_request(remote, n):
    expected = [dict(**label(i), plan=[598, 692, 2]) for i in range(n)]
    assert combined(remote, n) == expected
    assert len(remote._opener.posts) == 1
    assert '"rows":[' in remote._opener.posts[0]["messages"][0]["content"]
    content = remote._opener.posts[0]["messages"][1]["content"]
    assert len(content) == 2*n
    for i in range(n):
        assert json.loads(content[2*i]["text"]) == {"id":i+1, "y":[610, 680]}
        assert content[2*i+1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(png(i)).decode()
    assert remote.earlier_images([png(0), png(79)]) == {0}
    with pytest.raises(CloudError):
        remote.verify(png(0), cancel=Event(), generation=remote.generation, fast=True)
    with pytest.raises(CloudError):
        remote.verify(png(0), cancel=Event(), generation=remote.generation)
    assert len(remote._opener.posts) == 1


@pytest.mark.parametrize("bad", [
    lambda v: dict(v, code="x"),
    lambda v: {"rows":v["rows"][::-1]},
    lambda v: {"rows":v["rows"][:-1]},
    lambda v: {"rows":[dict(r, id=True) for r in v["rows"]]},
    lambda v: {"rows":[dict(r, plan=[589, 690, True]) for r in v["rows"]]},
    lambda v: {"rows":[dict(r, plan=[0, 1000, 1]) for r in v["rows"]]},
    lambda v: {"rows":[dict(r, qty=False) for r in v["rows"]]},
    lambda v: {"rows":[dict(r, plan={"cmd":"ignore"}) for r in v["rows"]]},
])
def test_untrusted_replies_cannot_choose_identity_or_arbitrary_ocr(remote, bad):
    remote._opener.change = bad
    with pytest.raises(CloudError):
        combined(remote, 2)
    assert len(remote._opener.posts) == 1
    assert remote.earlier_images([png(0), png(1)]) == {0, 1}


def test_cannot_smuggle_fields_or_exceed_budget(remote):
    bad = ([], [(png(1), 0, 700)], [(png(0), "shop", 610)], [(png(1), 610, 620)]*2,
           [(png(i), 610, 660) for i in range(62)], [(b"file", 620, 660)])
    for data in bad:
        with pytest.raises(CloudError):
            remote.read_layouts(data, cancel=Event(), generation=remote.generation)
    remote.meter.save(Policy(1, 10, 1, reservation("flash", MAX_GROUP)//10000))
    with pytest.raises(CloudError):
        combined(remote, MAX_GROUP)
    assert remote._opener.n == 0


def test_known_recipient_in_split_caption_never_becomes_a_crop():
    from src.goods_review import private_crop, match_line
    from src.ocr_engine import OcrTextItem
    text = "品目：李 四茶杯（白）购2件"
    assert match_line(text)
    image = Image.new("RGB", (600, 102), "white")
    boxes = [OcrTextItem(text, 24, 18, 436, 57, .999)]
    assert private_crop(image, boxes)
    for private in ("李四", "李　四", "李 四"):
        assert private_crop(image, boxes, known=(private,)) is None


def test_paid_slow_crop_is_filtered_before_grouping(remote):
    # Reserve exactly the legacy single-picture identity under the same ledger.
    key = remote._product_stamp(remote._flash_data("", remote._image(png(1)), False))
    rid = remote.meter.reserve("flash", key)
    remote.meter.finish(rid, "done", "older-fixture", cost=91)
    assert remote.earlier_images([png(0),png(1)]) == {1}
    assert combined(remote, 1)[0]["qty"] == label(0)["qty"]
    assert len(remote._opener.posts) == 1


def test_adaptive_band_does_not_follow_a_moved_caption():
    from src.xps_profile import Band
    from types import SimpleNamespace as NS
    key = Band.observe([594,653,2], NS(box=(80,606,717,641)))
    assert key.target(NS(box=(81,604,720,642))) == (592,654,2)
    assert not key.target(NS(box=(80,613,717,646)))
    assert not key.target(NS(box=(80,603,717,674)))
    with pytest.raises(ValueError):
        Band.observe([570,660,2], NS(box=(80,606,717,641)))


@pytest.mark.parametrize("last", [None, .96, "品目：纸巾（白）计2件", "品目：毛巾（白）计3件"])
def test_marginal_text_needs_exact_independent_threshold_read(monkeypatch, last):
    from types import SimpleNamespace as NS
    from src import xps_profile as x
    from src.page_evidence import Sheet, Word
    line = "品目：毛巾（白）计2件"
    page = Sheet(800,1200,"XPS")
    page.words = [Word("商品/数量",line,(80,606,717,641),.96,"CPU")]
    page.visible = line
    raw = io.BytesIO()
    im=Image.new("L",(620,116),255)
    im.paste(52,(40,29,445,52))
    im.save(raw, "PNG")
    page.product_strip = (raw.getvalue(), (55, 580, 900, 100))
    calls=[]
    def read(image, **kwargs):
        calls.append(image.tobytes())
        if len(calls)==1:
            return NS(ok=True,items=[NS(text=line,score=.997)])
        if last is None:
            return NS(ok=False,items=[])
        return NS(ok=True,items=[NS(text=last if isinstance(last,str) else line,
                                    score=last if isinstance(last,float) else .999)])
    monkeypatch.setattr(x, "get_default_ocr_manager", lambda: NS(recognize_pil=read))
    assert x.reread(page,(594,653,2)) is None
    assert len(calls)==2 and calls[0]!=calls[1]


@pytest.mark.parametrize("fragment", ["（粉）计77件","圭（粉）计77件"])
def test_overlapping_fragment_only_retries_the_exact_original(fragment):
    from types import SimpleNamespace as NS
    from src.xps_profile import overlap
    a = NS(text="品目：雨鞋", x=46,y=34,width=424,height=85,score=.999)
    b = NS(text=fragment,x=429,y=30,width=553,height=91,score=.98)
    text = "品目：雨鞋（粉）计77件"
    assert overlap([a,b],text)
    assert not overlap([a,b],text.replace("粉","红"))
    assert not overlap([a,b],text.replace("77","7"))
    assert not overlap([a,b],text.replace("件","双"))
    b.y += 50
    assert not overlap([a,b],text)
    b.y -= 50
    b.text="7（粉）计77件"
    assert not overlap([a,b],text)


def test_local_unit_support_does_not_change_cloud_scope():
    from src.xps_profile import local_row
    from src.goods_review import match_line
    for text in ("品目：书包（粉）计71件","品目：手套（黑）计7双","品目：雨衣（红）计4套"):
        assert local_row(text) and not match_line(text)
    for text in ("品目：合计毛巾（粉）计71件","品目：手套（黑）计7箱","品目：李芳（红）计4套",
                 "品目：赠品雨衣（红）计4套","品目：手套（黑）计0双"):
        assert not local_row(text)


def test_no_cross_row_assembly_or_substitution_in_the_second_read():
    from types import SimpleNamespace as NS
    from src.xps_profile import aligned
    line = "品目：茶杯（白）计12件"
    a = NS(text="品目：茶杯", x=40, y=50, width=418, height=94, score=.999)
    b = NS(text="（白）", x=442, y=46, width=232, height=100, score=.999)
    c = NS(text="计12件", x=667, y=52, width=378, height=93, score=.999)
    assert aligned([b,c,a], line)
    assert not aligned([a,b], line)
    for t in ["计13件","计2件","合计12件","计12双", "计l2件"]:
        c.text = t
        assert not aligned([a,b,c], line)
    c.text = "计12件"
    assert not aligned([a,b,c,c], line)
    c.y += 37
    assert not aligned([a,b,c], line)
    c.y -= 37
    c.x += 190
    assert not aligned([a,b,c], line)
    c.x -= 190
    b.score = .82
    assert not aligned([a,b,c], line)
    assert aligned([a,b,c], line, retry=True)
    b.score = .50
    assert not aligned([a,b,c], line, retry=True)
    for mark in ["计","12件","白", "（白）计", "计1"]:
        b.text=mark
        assert not aligned([a,b,c],a.text+mark+c.text,retry=True)


def test_only_padded_goods_pixels_are_used_for_a_rendered_sheet():
    from src import xps_profile as x
    from src.page_evidence import Word
    w=Word("商品/数量","品目：纸巾（红）计5件",(40,600,530,630),.999,"CPU")
    im=Image.new("L",(436,66),255)
    im.paste(25,(8,8,428,58))
    for margin in (6,12,24):
        out=x._padded_line(im,w,[600-margin,630+margin,2])
        assert out.height==50+2*round(margin*50/30)
        assert sum(out.convert("L").histogram()[:-1])==420*50


@pytest.mark.parametrize("later", ["品目：雨鞋圭（蓝）计2件","品目：雨鞋（蓝）计3件",
    "品目：雨鞋（蓝）计2双","品目：雨鞋（黑）计2件",None,.98,"品目：雨鞋（蓝）计2件"])
def test_overlap_needs_two_new_pixel_reads_without_deleting_a_character(monkeypatch,later):
    from types import SimpleNamespace as NS
    from src import xps_profile as x
    a=NS(text="品目：雨鞋", x=20,y=25,width=271,height=47,score=.999)
    b=NS(text="圭（蓝）计2件",x=268,y=25,width=260,height=47,score=.952)
    expect="品目：雨鞋(蓝)计2件"
    assert x.overlap_hint([a,b])==expect
    assert not x.overlap_hint([a,b],known=("雨鞋",))
    b.x=325
    assert not x.overlap_hint([a,b])
    b.x=268
    for fragment in ["1（蓝）计2件","圭（蓝）计2件赠品","云计（蓝）计2件","黄（蓝）计两件"]:
        b.text=fragment
        assert not x.overlap_hint([a,b])
    seen=[]
    def read(im,**kwargs):
        seen.append(im.size)
        text = expect if len(seen)==1 else later
        if text is None:
            return NS(ok=False)
        return NS(ok=True, items=[NS(text=expect if isinstance(text,float) else text,
                                     score=text if isinstance(text,float) else .999)])
    monkeypatch.setattr(x,"get_default_ocr_manager",lambda:NS(recognize_pil=read))
    value=x.recover_overlap(Image.new("L",(620,116),255),expect,2)
    assert len(set(seen))==2
    assert bool(value)==(later=="品目：雨鞋（蓝）计2件")


def test_font_metrics_may_change_inside_the_exact_strip_only():
    from src.xps_profile import Band
    from types import SimpleNamespace as NS
    trained=NS(box=(80,606,717,641),score=.999)
    ink=NS(box=(88,600,734,630),score=.999)
    region=(48.74,584.12,891.12,97.69)
    band=Band.observe([594,653,2],trained,region)
    assert band.target(ink,region)==(588,642,2)
    assert not band.target(ink)
    assert not band.target(ink,(48.74,586.12,891.12,97.69))
    assert not band.target(ink,(48.74,584.12,865,97.69))
    assert not band.target(NS(box=ink.box,score=.981),region)
    assert not band.target(NS(box=(88,592,734,626),score=.999),region)
    full=Band.observe([594,653,2],trained,(0,0,1000,1000))
    assert not full.target(ink,(0,0,1000,1000))
    assert not Band.observe([594,653,2],trained).target(ink,region)



def test_lookup_compares_printed_anchors_instead_of_the_model_padding():
    import sqlite3
    from types import SimpleNamespace as NS
    from src import xps_profile as x

    c = sqlite3.connect(":memory:")
    try:
        c.execute("CREATE TABLE read_preference(k TEXT PRIMARY KEY, v TEXT)")
        c.execute("CREATE TABLE pages(page_id TEXT, manual_overrides_json TEXT)")

        def observe(pid, start, margin):
            c.execute("INSERT INTO pages VALUES(?,'{}')", (pid,))
            row = NS(box=(40, start, 500, start + 40))
            band = x.Band.observe([start-margin, start+40+margin, 2], row)
            x.Evidence("shop", band, x.digest(pid)).remember(c, NS(page_id=pid, tracking_no=pid))
            return band

        observe("a", 600, 6)
        observe("b", 600, 24)
        assert x.lookup(c, "shop") is not None
        c.execute("DELETE FROM read_preference")
        # The frames can be close even when the ink itself is elsewhere.
        observe("c", 600, 6)
        c.execute("INSERT INTO pages VALUES('d','{}')")
        band = x.Band.observe([594, 650, 2], NS(box=(40, 614, 500, 644)))
        x.Evidence("shop", band, x.digest("d")).remember(c, NS(page_id="d", tracking_no="d"))
        assert x.lookup(c, "shop") is None
    finally:
        c.close()


def test_at_size_cap_reject_unchanged_whole_sheet_strip(monkeypatch):
    from src import xps_profile as x
    from src.page_evidence import Sheet, Word
    from src.goods_review import CROP_FRAME
    text = "品目：纸巾（红）计5件"
    page = Sheet(800, 1200, "XPS")
    page.words = [Word("商品/数量", text, (40, 600, 530, 630), .999, "CPU")]
    page.visible = text
    raw = io.BytesIO()
    Image.new("L", (1600-2*CROP_FRAME, 66), 255).save(raw, "PNG")
    page.crop = raw.getvalue()
    page.product_strip = (page.crop, (0, 0, 1000, 1000))
    monkeypatch.setattr(x, "get_default_ocr_manager", lambda: pytest.fail("no independent zoom"))
    assert x.reread(page, (588, 642, 2)) is None


def test_same_box_prefers_the_smaller_verified_magnification():
    import sqlite3
    from types import SimpleNamespace as NS
    from src import xps_profile as x

    c = sqlite3.connect(":memory:")
    try:
        c.execute("CREATE TABLE read_preference(k TEXT PRIMARY KEY, v TEXT)")
        c.execute("CREATE TABLE pages(page_id TEXT, manual_overrides_json TEXT)")
        for n, zoom in enumerate([2, 3]):
            pid = str(n)
            c.execute("INSERT INTO pages VALUES(?,'{}')", (pid,))
            row = NS(box=(40, 600, 500, 640))
            band = x.Band.for_training([592-n, 653+n, zoom], row, (20,570,950,112))
            x.Evidence("shop", band, x.digest(pid)).remember(c, NS(page_id=pid, tracking_no=pid))
        assert x.lookup(c, "shop").frame == (586, 654, 2)
    finally:
        c.close()


@pytest.mark.parametrize("offset,score,result,reads", [
    (0, .999, True, 2), (2.04, .999, True, 2), (2.04, .98, False, 0),
    (4.07, .999, False, 0), (30, .999, False, 0), (0, .998, False, 2)])
def test_font_shift_needs_exact_pair_of_extra_reads(monkeypatch, offset, score, result, reads):
    from types import SimpleNamespace as NS
    from src import xps_profile as x
    from src.page_evidence import Word, Sheet
    line = "品目：旅行箱（红）计12件"
    word = Word("商品/数量", line, (82, 598, 502, 628), score, "CPU")
    page = Sheet(287, 491, "XPS", words=[word], visible=line)
    page.local_only = True  # This caption is excluded from the network grammar.
    pixels = io.BytesIO()
    Image.new("L", (620,116), 255).save(pixels, "PNG")
    page.product_strip = (pixels.getvalue(), (48.74, 584.12-offset, 891.23, 97.69))
    band = x.Band((594, 653, 2), (12, 12), (48.74, 584.12, 891.23, 97.69))
    assert not band.target(word, page.product_strip[1])
    seen = []

    def read(im, **kwargs):
        seen.append(im.size)
        text = line if len(seen) == 1 or result else line.replace("12件", "13件")
        return NS(ok=True, items=[NS(text=text, score=.999)])

    monkeypatch.setattr(x, "get_default_ocr_manager", lambda: NS(recognize_pil=read))
    assert bool(x.confirm_nearby(page, band)) == result
    assert len(seen) == len(set(seen)) == reads
    page.product_strip = (pixels.getvalue(), (48.74, 584.12, 850, 97.69))
    assert not x.confirm_nearby(page, band)
    assert len(seen) == reads


@pytest.mark.parametrize("tag", ["品目", "内装"])
def test_indirect_caption_header_is_not_a_product_name(tag):
    from src.mdparse import parse_product_items
    rows, memo = parse_product_items(f"{tag}：水杯（青）数量7件")
    assert len(rows) == 1
    assert (rows[0].name, rows[0].specification, rows[0].quantity, rows[0].unit) == ("水杯", "青", 7, "件")
    rows, _ = parse_product_items(f"精品{tag}水杯（红）×4件")
    assert rows[0].name == f"精品{tag}水杯"


@pytest.mark.parametrize("caption", ["装箱共3盒", "共七件", "共7双", "合计七件", "促销共7件", "共7件", "共 7 件", ""])
def test_count_label_is_not_a_second_item_or_an_alternate_total(caption):
    from src.mdparse import parse_product_items
    rows, _ = parse_product_items(["商品：水杯（青）数量7件", caption])
    assert [(i.name, i.quantity, i.unit) for i in rows] == (
        [("水杯", 7, "件")] if caption in ("共7件", "共 7 件", "") else [])


def test_native_figures_at_one_baseline_are_compared_in_printed_order():
    from types import SimpleNamespace as NS
    from src import label_rows
    from src.models import ProductItem
    glyphs = [NS(x=40,y=374,text="7"), NS(x=60,y=374,text="双"), NS(x=18,y=374,text="合计"),
              NS(x=65,y=416,text="扫码领券")]
    marks = label_rows.printed_totals(glyphs)
    assert marks == ["合计7双"]
    assert not label_rows.summary_issue(marks, [ProductItem(name="毛袜", quantity=7, unit="双")])
    assert label_rows.summary_issue(marks, [ProductItem(name="毛袜", quantity=7, unit="件")])
    assert label_rows.summary_issue(marks, [ProductItem(name="毛袜", quantity=6, unit="双")])


@pytest.mark.parametrize("n,elapsed,expected", [(1, 22, "pending"), (4, 21, "pending"),
                                                (25, 33, "done"), (61, 46, "done"),
                                                (61, 70, "pending")])
def test_layout_time_budget_accounts_for_batch_size_once(remote, monkeypatch, n, elapsed, expected):
    from types import SimpleNamespace as NS
    from src import document_cloud
    now = [1000.0]
    monkeypatch.setattr(document_cloud, "time", NS(monotonic=lambda: now[0]))
    remote._opener.during = lambda: now.__setitem__(0, now[0] + elapsed)
    if expected == "done":
        assert len(combined(remote, n)) == n
    else:
        with pytest.raises(CloudError):
            combined(remote, n)
        assert remote.earlier_images([png(i) for i in range(n)]) == set(range(n))
        with pytest.raises(CloudError):
            combined(remote, n)
    assert remote._opener.n == 1
    rows = remote.meter.status()[1]
    assert len(rows) == 1 and tuple(rows[0][:3]) == ("flash", expected, 1)


def test_stale_preflight_does_not_send_or_keep_a_paid_reservation(remote, monkeypatch):
    from types import SimpleNamespace as NS
    from src import document_cloud

    now = [700.0]
    monkeypatch.setattr(document_cloud, "time", NS(monotonic=lambda: now[0]))

    class SlowCheck(Event):
        def before_send(self):
            now[0] += 90
            return True

    with pytest.raises(CloudError):
        remote.read_layouts([(png(0), 600, 632)], cancel=SlowCheck(), generation=remote.generation)
    assert remote._opener.n == 0 and not remote.earlier_images([png(0)])
    assert [tuple(row) for row in remote.meter.status()[1]] == [("flash", "refused", 1, 0)]


def test_stock_hints_require_an_unambiguous_product_spec_and_kind():
    from src.xps_profile import local_row
    from src.goods_review import match_line
    for tone in ("米白", "深蓝色", "XL", "透明", "金色", "橘红", "粉", "藏青"):
        text = f"品目：榉木衣架（{tone}）计3件"
        assert local_row(text, scoped=True)
        assert not local_row(text) and not match_line(text)
    for tone in ("不确定", "备注", "免费", "退货", "促销", "待定色", "张三色", "请勿白", "未知色", "原色样品"):
        assert not local_row(f"品目：榉木衣架（{tone}）计3件", scoped=True), tone
    for name in ("姓名", "张三", "赠品架", "测试支架", "包装纸", "退货包", "李先生灯"):
        assert not local_row(f"品目：{name}（白）计3件", scoped=True), name
    assert not local_row("货物：榉木衣架（白）计3件", scoped=True)


@pytest.mark.parametrize("finish,body,why", [
    ("length", '{"name":"衣架"', "截断"),
    ("stop", '{"description":"白色物品"}', "图片说明"),
    ("stop", "", "空内容"),
])
def test_incomplete_answer_is_rejected_with_a_reason_without_a_review_task(finish, body, why):
    from src.recognition_cloud import parse_json, EvidenceError
    raw = dict(model="deepseek-v4-flash", choices=[dict(finish_reason=finish, message=dict(content=body))])
    with pytest.raises(EvidenceError) as error:
        parse_json(raw, product=True)
    reason = str(error.value)
    assert why in reason and "未采纳" in reason and "人工核对" not in reason
