"""Only a local fixture opener, never an external call. Compare exact outbound crops."""
import base64
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from threading import Event

from PIL import Image
import pytest

from src import goods_review,reader,reading_cloud
from src.history_db import HistoryDB
from src.models import WaybillRecord,ProductItem
from src.page_evidence import Sheet,Word
from src.recognition_cloud import Gateway,Policy,CloudError,CHAT_URL


def png(n):
    buf=BytesIO()
    im=Image.new("L",(320,44),255)
    im.putpixel((n%315,10),0)
    im.save(buf,"PNG")
    return buf.getvalue()


def label(n):
    name=["毛巾","茶杯","手套","围裙"][n%4]
    return dict(line=f"商品名称：{name}（蓝色）购{n%8+1}件",name=name,spec="蓝色",qty=n%8+1)


class Reply(BytesIO):
    status=200


class Capture:
    def __init__(self):
        self.posts=[]
        self.items={}
        self.mutate=lambda data:data
        self.after=lambda:None

    def open(self,req,timeout):
        body=json.loads(req.data)
        self.posts.append(body)
        assert req.full_url==CHAT_URL and body["model"]=="deepseek-flash"
        assert body["thinking"]=={"type":"disabled"} and not body["stream"]
        assert b"YT0000" not in req.data
        chunks=body["messages"][1]["content"]
        images=[base64.b64decode(p["image_url"]["url"].split(",")[1])
                for p in chunks if p["type"]=="image_url"]
        vals=[deepcopy(self.items[p]) for p in images]
        out=vals[0] if len(vals)==1 else {"rows":[dict(id=i,**v) for i,v in enumerate(vals,1)]}
        out=self.mutate(out)
        self.after()
        resp={"id":f"fixture-{len(self.posts)}","model":"deepseek-flash",
              "choices":[dict(index=0,finish_reason="stop",
                         message={"role":"assistant","content":json.dumps(out,ensure_ascii=False)})],
              "usage":{"prompt_tokens":123,"completion_tokens":26}}
        return Reply(json.dumps(resp).encode("utf8"))


@pytest.fixture
def group(tmp_path,monkeypatch):
    from src import quick_read
    api=Gateway(tmp_path/"meter.sqlite")
    api.set_key("fixture-only-no-external")
    api._opener=sink=Capture()
    token=reading_cloud.authorize(api,True)
    pages={}
    logs=[]
    def inspect(r):
        logs.append(r.page_id)
        return pages[r.page_id]
    monkeypatch.setattr(reader,"inspect",inspect)
    with HistoryDB(tmp_path/"history.sqlite") as db:
        from src import desk_queue
        from src.dispatch import ShippingDesk
        ShippingDesk(db)
        desk_queue.install(db)
        reader.install(db)
        def build(count=3,unclear=(0,1),ready=()):
            records=[]
            for i in range(count):
                f=tmp_path/f"{i}.xps"
                data=f"fixture-{i}".encode()
                f.write_bytes(data)
                known=label(i)
                rec=WaybillRecord(page_index=1,file_sha256=sha256(data).hexdigest(),carrier="圆通",
                    tracking_no=f"YT000000090{i:04d}",source_format="XPS",source_path=str(f))
                if i in ready:
                    rec.items=[ProductItem(name=known["name"],specification="蓝色",unit="件",quantity=known["qty"])]
                    rec.product_source="面单文字"
                records.append(rec)
            db.record_received_batch(records)
            for i,r in enumerate(records):
                known=label(i)
                img=png(i)
                sink.items[img]=known
                score=.92 if i in unclear else .99
                pages[r.page_id]=Sheet(400,600,"XPS",words=[Word("商品/数量",known["line"],
                    (40,580,670,656),score,"CPU")],crop=img,visible=known["line"],calls=1)
            return [(r,db.pending_document_page(r.page_id),True) for r in records]
        cancel=Event()
        run=lambda targets:quick_read.scan(targets,api,token,cancel,db)
        yield build,run,pages,sink,api,db,logs,cancel


def test_61_documents_read_once_only_two_images(group):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(61,(0,20),set(range(1,61))-{20,51})
    result=run(jobs)
    assert len(logs)==3 and len(set(logs))==3
    assert len(result)==61 and [x.pid for x in result]==[r.page_id for r,v,u in jobs]
    assert len(sink.posts)==1 and sum(x.attempts for x in result)==sum(x.responses for x in result)==1
    parts=sink.posts[0]["messages"][1]["content"]
    assert [base64.b64decode(x["image_url"]["url"].split(",")[1])
            for x in parts if x["type"]=="image_url"]==[png(0),png(20)]
    assert [i for i,d in enumerate(result) if d.cloud_token]==[0,20]
    assert [i for i,d in enumerate(result) if d.proposed]==[0,20,51]
    assert not any(d.failed or d.reason for d in result)
    with db.batch_transaction() as c:
        for (r,v,u),d in zip(jobs,result):
            if d.proposed:reader.write(db,c,"test",d,r)
    assert sorted(x.items[0].quantity for x in db.load_active_pages())==sorted(label(i)["qty"] for i in range(61))
    assert api.meter.tokens()[:2]==(123,26)


@pytest.mark.parametrize("fault",["swapped","repeated","short","outofrange","bad_qty","extra","null"])
def test_mixed_up_or_incomplete_response_never_swaps_rows(group,fault):
    build,run,pages,sink,api,db,logs,cancel=group
    def tamper(data):
        rows=data["rows"]
        if fault=="swapped":rows[0]["id"],rows[1]["id"]=2,1
        if fault=="repeated":rows[0]["id"]=2
        if fault=="short":rows.pop()
        if fault=="outofrange":rows[1]["id"]=3
        if fault=="bad_qty":rows[0]["qty"]=True
        if fault=="extra":rows[1]["notes"]="补全"
        if fault=="null":rows[1]["line"]=None
        return data
    sink.mutate=tamper
    jobs=build()
    first=run(jobs)
    assert len(sink.posts)==1
    assert all(not x.proposed and x.reason and not x.cloud_token for x in first[:2])
    assert first[-1].proposed
    again=run(jobs)
    assert len(sink.posts)==1 and all(not x.proposed for x in again[:2])


@pytest.mark.parametrize("state",["cancel","noauth","lowbudget","revoked","timeout","changed"])
def test_group_guard(group,state):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(2)
    if state=="cancel":cancel.set()
    if state=="noauth":reading_cloud.authorize(api,False)
    if state=="lowbudget":api.meter.save(Policy(1,10,5,1))
    if state=="revoked":sink.after=lambda:reading_cloud.authorize(api,False)
    if state=="timeout":sink.after=lambda:(_ for _ in ()).throw(TimeoutError())
    if state=="changed":
        def change():
            from src.reprocess import apply_manual_override
            apply_manual_override(jobs[0][0],{"order_remark":"变更"},db)
        sink.after=change
    out=run(jobs)
    assert not any(x.proposed for x in out)
    assert len(sink.posts)==int(state in ("timeout","changed","revoked"))
    if state=="timeout":
        assert [s for k,s,n,c in api.meter.status()[1]]==["pending"]
        api.cooldown=0
        with pytest.raises(CloudError,match="未知|重发|已锁"):
            api.verify(png(1),cancel=cancel,generation=api.generation,fast=True)
        assert len(sink.posts)==1


def test_clear_rows_unsafe_rows_and_legacy_are_not_transmitted(group):
    build,run,pages,sink,api,db,logs,cancel=group
    api.meter.save(Policy(2))
    jobs=build(7,range(1,7))
    pages[jobs[1][0].page_id].crop=b""
    pages[jobs[2][0].page_id].note="不可分离"
    pages[jobs[3][0].page_id].summary_guard=""
    jobs[4][0].manual_verified=True
    jobs[5][0].quantity_issue="旧单数量待核"
    jobs[6]=(jobs[6][0],jobs[6][1],False)
    rows=run(jobs)
    assert not sink.posts and not rows[0].reason and rows[0].proposed
    assert not any(d.proposed for d in rows[1:])

def test_largest_distinct_batch_obeys_budget_and_reuses_identical_png(group):
    from src.recognition_cloud import MAX_GROUP,reservation
    build,run,pages,sink,api,db,logs,cancel=group
    n=MAX_GROUP+2
    jobs=build(n,range(n))
    pages[jobs[8][0].page_id].crop=png(0)
    required=reservation("flash",MAX_GROUP)
    api.meter.save(Policy(1,10,1,required//10000))
    limited=run(jobs)
    assert not sink.posts and all(x.reason for x in limited)
    api.meter.save(Policy(1,10,1,required//10000+1))
    out=run(jobs)
    assert len(sink.posts)==1 and sum(x.attempts for x in out)==1
    images=[item for item in sink.posts[0]["messages"][1]["content"] if item["type"]=="image_url"]
    assert len(images)==MAX_GROUP and all(x.proposed for x in out[:-1]) and out[-1].reason
    assert out[8].proposed==out[0].proposed
    again=run(jobs)
    assert len(sink.posts)==1 and sum(d.cache_hits for d in again)==1
    assert sum(d.responses+d.attempts for d in again)==0
    with pytest.raises(CloudError):
        api.verify(png(1),generation=api.generation,cancel=cancel,fast=True)
    assert len(sink.posts)==1


def test_same_payload_wrong_content_never_goes_to_next_page(group):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(2)
    def swap(data):
        a,b=data["rows"]
        data["rows"]=[dict(b,id=1),dict(a,id=2)]
        return data
    sink.mutate=swap
    out=run(jobs)
    assert len(sink.posts)==1 and all(not d.proposed and d.reason for d in out)


def test_unprinted_quantity_never_comes_from_ai(group):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(2)
    page=pages[jobs[0][0].page_id]
    page.visible=page.visible.replace("购1件","购?件")
    page.words=[Word("商品/数量",page.visible,(40,580,670,656),.92,"CPU")]
    a,b=run(jobs)
    assert len(sink.posts)==1 and a.reason and a.proposed[0].quantity is None
    assert b.proposed[0].quantity==2


from tests.test_queue015 import desk,wait,until
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication


def test_menu_crosses_24_page_boundaries_only_once(desk,group,monkeypatch):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(61,(0,25,60),set(range(1,60))-{25,51})
    w=desk
    rows=[r for r,v,u in jobs]
    w.history_db.clear_active_pages()
    w.history_db.record_received_batch(rows)
    w.table_model.set_records(rows)
    monkeypatch.setattr(w,"recognition_queue",lambda:api)
    for r in rows:w.table_model.set_record_selected(r.page_id,True)
    wait(100)
    clicked=[]
    def choose():
        menu=QApplication.activePopupWidget()
        if not menu:return
        menu.close()
        a=next(x for x in menu.actions() if x.text().startswith("整批快读"))
        assert "61 张" in a.text() and a.isEnabled()
        a.trigger()
        clicked.append(a.text())
    QTimer.singleShot(80,choose)
    w._show_more_queue_menu()
    until(lambda:not w.reader.job,30)
    assert clicked and len(sink.posts)==1
    assert len(w.reader.results)==61 and len(logs)==4
    assert "请求 1 次" in w.lbl_status_left.text() and "附图核对 3 张" in w.lbl_status_left.text()
    assert all(x.items and x.items[0].quantity==label(i)["qty"] for i,x in enumerate(w.history_db.load_active_pages()))
    assert not w.sent

@pytest.mark.parametrize("unknown",[True,False])
def test_mix_of_new_and_previous_crop_only_posts_new_one(group,unknown):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(4,range(4))
    if unknown:sink.after=lambda:(_ for _ in ()).throw(TimeoutError())
    run(jobs[:2])
    api.cooldown=0
    sink.after=lambda:None
    a,b,c=run([jobs[1],jobs[0],jobs[3]])
    assert len(sink.posts)==2
    last=sink.posts[-1]["messages"][1]["content"]
    assert [base64.b64decode(x["image_url"]["url"].split(",")[1]) for x in last
            if x["type"]=="image_url"]==[png(3)]
    assert a.reason and b.reason and c.proposed and not a.proposed and not b.proposed


def test_fast_group_hashes_the_same_unchanged_original_once(group,monkeypatch):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(5,(),range(5))
    obs=[]
    original=goods_review.compute_file_sha256
    def track(path):
        obs.append(path)
        return original(path)
    monkeypatch.setattr(goods_review,"compute_file_sha256",track)
    # One document referenced from several records. An invalid claimed digest or a
    # changed file must still be rejected for that record.
    for r,v,u in jobs[1:]:
        r.source_path=jobs[0][0].source_path
    out=run(jobs)
    assert len(obs)==1 and not out[0].reason
    assert all(d.reason=="原件已换" for d in out[1:])


@pytest.mark.parametrize("mismatch",["","name","spec","line","local"])
def test_single_unknown_quantity_is_not_an_incomplete_batch(group,mismatch):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(2)
    page=pages[jobs[0][0].page_id]
    uncertain=page.visible.replace("购1件","购?件")
    if mismatch!="local":
        page.visible=uncertain
        page.words=[Word("商品/数量",page.visible,(40,580,670,656),.92,"CPU")]
    def unknown(data):
        first=data["rows"][0]
        first.update(qty=None,line=uncertain)
        if mismatch=="name":first["name"]="雨衣"
        if mismatch=="spec":first["spec"]="白色"
        if mismatch=="line":first["line"]=first["line"].replace("蓝色","白色")
        return data
    sink.mutate=unknown
    first,second=run(jobs)
    assert len(sink.posts)==1 and first.reason and not first.proposed
    if mismatch:
        assert not second.proposed and second.reason
    else:
        assert "数量" in first.reason
        assert second.proposed and second.proposed[0].quantity==2 and not second.reason


def test_tiny_caption_cannot_pass_by_confidence_alone(group):
    from src import quick_read
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(1,())
    page=pages[jobs[0][0].page_id]
    page.small_print=True
    draft,=quick_read.scan(jobs,api,None,cancel,db)
    assert not draft.proposed and "字过小" in draft.reason
    assert not sink.posts
    agreed,=run(jobs)
    assert len(sink.posts)==1 and agreed.proposed[0].name=="毛巾"
    assert agreed.cloud_token and not agreed.reason


@pytest.mark.parametrize("fault",["single","shift","wrong_qty","inconsistent","two"])
def test_tiny_product_name_mismatch_holds_only_if_unambiguous(group,fault):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(3,(1,2))
    for idx in (0,1):pages[jobs[idx][0].page_id].small_print=True
    def change(data):
        row,second,third=data["rows"]
        name="茶杯" if fault=="shift" else "雨衣"
        row.update(name=name,line=row["line"].replace("毛巾",name))
        if fault=="wrong_qty":row.update(qty=6,line=row["line"].replace("购1件","购6件"))
        if fault=="inconsistent":row["name"]="雨鞋"
        if fault=="two":second.update(name="浴巾",line=second["line"].replace("茶杯","浴巾"))
        return data
    sink.mutate=change
    a,b,c=run(jobs)
    assert len(sink.posts)==1 and a.reason and not a.proposed
    if fault=="single":
        assert "品名" in a.reason
        assert b.proposed[0].name=="茶杯" and c.proposed[0].name=="手套"
    else:
        assert b.reason and c.reason and not b.proposed and not c.proposed


@pytest.mark.parametrize("width,tiny",[(114,True),(141,False),(273,False)])
def test_small_raster_is_held_in_page_and_three_line_checks(monkeypatch,width,tiny):
    from types import SimpleNamespace
    from src import detail_sheet,ocr_engine,page_evidence
    text="商品名称：雨衣（红色）购1件"
    box=SimpleNamespace(text=text,score=.969,x=20,y=650,width=width,height=16)
    manager=SimpleNamespace(recognize_pil=lambda *a,**kw:SimpleNamespace(ok=True,engine_id="rapidocr_pack",items=[box]))
    monkeypatch.setattr(ocr_engine,"get_default_ocr_manager",lambda:manager)
    monkeypatch.setattr(page_evidence,"get_default_ocr_manager",lambda:manager)
    im=Image.new("RGB",(660,1000),"white")
    im.putpixel((40,656),(0,0,0))
    lines,low=detail_sheet.raster_lines(im)
    assert low==tiny and list(lines)==([] if tiny else [text])
    page=Sheet(660,1000,"XPS")
    page.raster(im,WaybillRecord())
    assert page.small_print==tiny
    items,warning=reader.proof(page)
    assert bool(items)!=tiny and bool(warning)==tiny


@pytest.mark.parametrize("source,word,expected",[
    ("原文","品名：测试杯1 SKU：C001 规格：绿色 数量：2件",("测试杯1","C001","绿色",2,"件")),
    ("CPU","品名：测试杯59SKU：C059规格：绿色数量：6件",("测试杯59","C059","绿色",6,"件")),
    ("原文","商品名称:手套 SKU:001-A 规格:蓝色 件数:2双",("手套","001-A","蓝色",2,"双")),
])
def test_one_complete_label_in_quick_read(group,source,word,expected):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(1)
    r=jobs[0][0]
    page=pages[r.page_id]
    page.visible=word
    page.words=[Word("商品/数量",word,(60,709,1000,733),.996 if source=="CPU" else 1,source)]
    d,=run(jobs)
    assert not d.reason and not sink.posts and len(logs)==1
    it,=d.proposed
    assert (it.name,it.sku,it.specification,it.quantity,it.unit)==expected


@pytest.mark.parametrize("fault",["small","low","sum","duplicate_count","misplaced","private",
                                  "ad","unit","separate","broken_caption","prior"])
def test_one_complete_label_still_requires_clean_local_evidence(group,fault):
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(1)
    r=jobs[0][0]
    page=pages[r.page_id]
    word="品名：测试杯1 SKU：C001 规格：绿色 数量：2件"
    if fault=="broken_caption":word=word.replace("规格：绿色","规格：")
    if fault=="duplicate_count":word=word.replace("绿色","绿色 数量：3件")
    if fault=="ad":word=word.replace("测试杯1","赠品扫码")
    if fault=="private":word=word.replace("绿色","联系电话")
    if fault=="unit":word=word[:-1]
    if fault=="prior":r.sku="C044"
    if fault=="sum":page.totals=[7]
    page.visible=word
    page.small_print=fault=="small"
    page.separate_detail=fault=="separate"
    top=185 if fault=="misplaced" else 709
    page.words=[Word("商品/数量",word,(60,top,1000,top+24),.96 if fault=="low" else .996,"CPU")]
    d,=run(jobs)
    assert d.reason and not d.proposed and not sink.posts
