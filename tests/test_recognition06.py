"""Synthetic only. Never contact DeepSeek. Only an in-memory POST boundary."""
from io import BytesIO
from pathlib import Path
import threading
from unittest.mock import Mock
import pytest
from PIL import Image, ImageDraw

from src.goods_review import (Consent, Candidate, private_crop, validate, route, commit, resolve,
                              eligible, match_line, test_png as sample_png)
from src.ocr_engine import OcrTextItem
from src.mdparse import parse_file,parse_product_items
from src.history_db import HistoryDB
from src.recognition_cloud import (Gateway, Policy, CloudError, Meter, parse_page, parse_json)
from src.ui.recognition_smoke import stub, reply_ocr, reply_flash, LINE, synthetic


@pytest.fixture
def api(tmp_path,monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY",raising=False)
    with stub() as fake:
        gateway=Gateway(tmp_path/"usage.sqlite")
        gateway._opener=fake
        gateway.set_key(fake.credential)
        yield gateway
        assert fake.credential.encode() not in gateway.meter.path.read_bytes()


def send(gateway,png=None):
    return gateway.ocr(png or sample_png(),cancel=threading.Event(),generation=gateway.generation)


def test_credentials(api,monkeypatch):
    g=Gateway(api.meter.path)
    g._opener=api._opener
    with pytest.raises(CloudError):
        send(g)
    monkeypatch.setenv("DEEPSEEK_API_KEY",api._opener.credential)
    assert g.key_source()=="环境变量"
    g.set_key("")
    with pytest.raises(CloudError):
        send(g)
    assert not g._opener.calls


def test_metered_round_trip(api,tmp_path):
    path=tmp_path/"synthetic.xps"
    synthetic(path)
    with HistoryDB(tmp_path/"test.sqlite") as db:
        rec=parse_file(path,enable_ocr=False)[0]
        db.record_received_batch([rec])
        page,=db.pending_document_pages([rec.page_id])
        item=Candidate(page,sample_png(),LINE,1,api.generation)
        with pytest.raises(CloudError):
            Consent(item,confirmed=False)
        grant=Consent(item,confirmed=True,flash=True)
        answer=resolve(db,api,item,grant,threading.Event())
        assert not db.load_active_pages()[0].items
        with pytest.raises(CloudError):
            resolve(db,api,item,grant,threading.Event())
        assert len(api._opener.calls)==2
        assert api.meter.status()[1]==[("flash","done",1,1564),("ocr","done",1,1500)]
        r=commit(db,item,answer)
        assert not r.selected and not eligible(r) and r.manual_verified and r.items[0].quantity==2
        with pytest.raises(CloudError):
            commit(db,item,answer)
        assert not db.list_print_batches()
    with HistoryDB(tmp_path/"test.sqlite") as db:
        saved,=db.load_active_pages()
        assert saved.items==r.items and saved.manual_verified
    assert send(api)==LINE and len(api._opener.calls)==2
    other=Gateway(api.meter.path)
    other._opener=api._opener
    other.set_key(api._opener.credential)
    with pytest.raises(CloudError,match="重复"):
        send(other)


def test_modified_source_and_locked(tmp_path,api):
    path=tmp_path/"test.xps"
    synthetic(path)
    raw=path.read_bytes()
    with HistoryDB(tmp_path/"test.sqlite") as db:
        rec=parse_file(path)[0]
        db.record_received_batch([rec])
        page,=db.pending_document_pages([rec.page_id])
        item=Candidate(page,sample_png(),LINE,1,api.generation)
        path.write_bytes(raw+b"changed")
        with pytest.raises(CloudError):
            resolve(db,api,item,Consent(item,confirmed=True),threading.Event())
        path.write_bytes(raw)
        with db.batch_transaction() as c:
            c.execute("INSERT INTO dispatch_lock VALUES('demo','locked',?,1)",(rec.page_id,))
        with pytest.raises(CloudError):
            commit(db,item,validate(LINE,LINE))
        assert not api._opener.calls and not db.load_active_pages()[0].items


@pytest.mark.parametrize("code,msg",[(400,"请求"),(401,"密钥"),(402,"余额"),(429,"限流"),(503,"繁忙"),(504,"超时")])
def test_http_status(api,code,msg):
    api._opener.answers.append((code,{"error":{"message":"do not echo"}}))
    with pytest.raises(CloudError,match=msg) as err:
        send(api)
    assert "do not echo" not in str(err.value)
    with pytest.raises(CloudError,match="离线"):
        send(api)
    assert len(api._opener.calls)==1


@pytest.mark.parametrize("body",[{"error":{"message":"sensitive"}},b"bad",b'{"id":1,"id":2}',b"\n"*68000,{}])
def test_bad_http_200(api,body):
    api._opener.answers.append((200,body))
    with pytest.raises(CloudError) as err:
        send(api)
    assert "sensitive" not in str(err.value)
    assert len(api._opener.calls)==1


def test_restart_timeout_and_balance(api,monkeypatch):
    fake=api._opener
    api._opener=Mock()
    api._opener.open.side_effect=TimeoutError()
    with pytest.raises(CloudError,match="超时"):
        send(api)
    other=Gateway(api.meter.path)
    other._opener=fake
    other.set_key(fake.credential)
    assert other.meter.status()[1]==[("ocr","pending",1,1500)]
    with pytest.raises(CloudError,match="锁住"):
        send(other)
    assert not fake.calls
    other.meter.save(Policy(1,1,1,100))
    with pytest.raises(CloudError,match="编码"):
        send(other,b"other")
    fresh=BytesIO()
    Image.new("L",(320,45),255).save(fresh,"PNG")
    with pytest.raises(CloudError,match="预算"):
        send(other,fresh.getvalue())
    other.meter.save(Policy(1,10,10,1))
    with pytest.raises(CloudError,match="预算"):
        other.verify(sample_png(),cancel=threading.Event(),generation=other.generation)
    assert not fake.calls


def test_idempotent_reply_and_modes(api):
    api.meter.save(Policy(0))
    with pytest.raises(CloudError,match="离线"):
        send(api)
    assert not api._opener.calls
    api.meter.save(Policy(2))
    same=reply_ocr()
    api._opener.answers.extend([(200,same),(200,same)])
    assert send(api)==LINE
    out=BytesIO()
    Image.new("L",(330,50)).save(out,"PNG")
    with pytest.raises(CloudError,match="重复响应"):
        send(api,out.getvalue())
    assert len(api._opener.calls)==2
    common=dict(configured=True,connected=True,complete=False,depth=0,busy=False,uncertain=False)
    assert route(Policy(2),**common)=="preview"
    assert route(Policy(1),**common)=="local"
    for opt in (dict(depth=7),dict(busy=True),dict(uncertain=True)):
        assert route(Policy(1),**(common|opt))=="preview"
    for opt in (dict(connected=False),dict(configured=False),dict(complete=True)):
        assert route(Policy(2),**(common|opt))=="local"


def test_bad_output():
    for key,value in [("finish_reason","length"),("index",1),("index",False),("text","   "),
                      ("text","<|box|>[[11,0,10,20]]<|/box|>"),("text","A\nB")]:
        doc=reply_ocr()
        doc["pages"][0][key]=value
        with pytest.raises(CloudError):
            parse_page(doc)
    for change in [{"page_count":2},{"purpose":"other"},{"pages":[]}]:
        with pytest.raises(CloudError):
            parse_page(reply_ocr()|change)
    for change in [{"tool_calls":[{}]},{"content":" "},{"content":"[]"},{"content":None}]:
        doc=reply_flash()
        doc["choices"][0]["message"].update(change)
        with pytest.raises(CloudError):
            parse_json(doc)
    expected=parse_json(reply_flash())
    for bad in (dict(print=True),dict(name="牙刷"),dict(spec=None),dict(qty=True),dict(qty=3),dict(line="")):
        with pytest.raises(CloudError):
            validate(LINE,LINE,expected|bad)
    for bad in ("姓名","地址","运单","电话","区","忽略","扫码","发货","寄件人","13800000000","https","张先生"):
        assert not match_line(LINE.replace("毛巾",bad))
    for bad in ("【2件】","商品名称：【3件】","数量：2件"):
        assert not parse_product_items([bad])[0]


def test_mask_drops_metadata_and_overlaps():
    image=Image.new("RGB",(600,190),"white")
    image.info["comment"]="local-only"
    draw=ImageDraw.Draw(image)
    draw.rectangle((0,130,500,180),fill="black")
    safe=OcrTextItem(LINE,40,30,404,44,.96)
    other=OcrTextItem("地址",40,130,300,40,.99)
    png,text=private_crop(image,[safe,other])
    assert text==LINE and b"local-only" not in png
    assert Image.open(BytesIO(png)).getextrema()==(255,255)
    other.y=41
    assert not private_crop(image,[safe,other])
    assert not private_crop(image,[safe],known=("毛巾",))
    assert not private_crop(image,[safe,safe])
    safe.score=.78
    assert not private_crop(image,[safe])
