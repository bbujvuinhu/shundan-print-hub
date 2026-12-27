"""Run under tests/conftest.py, sending disposable images to an ephemeral loopback port only."""
from io import BytesIO
from http.server import BaseHTTPRequestHandler
import http.client,base64,secrets,socket,threading,time,json,os
from urllib.parse import urlsplit
from urllib.error import HTTPError
from zipfile import ZipFile
from pathlib import Path
from email.parser import BytesParser
from email.policy import default
from PIL import Image,ImageDraw,ImageFont
import pytest
from PySide6.QtWidgets import QApplication,QPushButton,QMessageBox
from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from src import runtime,goods_review
from src.ui.reader import outcome
from src.ui.recognition import RecognitionDialog
from src.ui.recognition_smoke import synthetic,LINE,reply_flash,reply_ocr
from src.ui.table_model import COL_TRACKING
from src.recognition_cloud import CHAT_URL,OCR_URL
from tests.test_queue015 import ui,until,wait,select

TEA="商品名称：茶杯【2件】"
VALID=dict(line=LINE,name="毛巾",spec="蓝色",qty=2)
class Trace:
    def __init__(self):
        self.key=secrets.token_hex(18)
        self.calls=[]
        self.mode="ok"
    def open(self,req,timeout):
        assert req.full_url in (CHAT_URL,OCR_URL) and req.method=="POST" and 0<timeout<=21
        assert req.get_header('Authorization')=="Bearer "+self.key
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=.15 if self.mode=="timeout" else timeout)
        conn._create_connection=lambda address,timeout,*_:socket.create_connection(address,timeout)
        conn.request("POST",urlsplit(req.full_url).path,body=req.data,headers=dict(req.header_items()))
        r=conn.getresponse()
        if r.status!=200:raise HTTPError(req.full_url,r.status,"test",{},r)
        return r

@pytest.fixture
def server(local_gateway):
    t=Trace()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            assert self.headers.get("Authorization")=="Bearer "+t.key
            data=self.rfile.read(int(self.headers["Content-Length"]))
            assert b"YT0000" not in data and b"LOCAL-ONLY" not in data
            note={"url":self.path,"case":t.mode}
            answer=reply_flash()
            png=None
            if self.path=="/chat/completions":
                b=json.loads(data)
                content=b["messages"][1]["content"]
                assert not b["stream"] and b["response_format"]=={"type":"json_object"}
                note.update(model=b["model"],thinking=b["thinking"]["type"])
                answer["model"]=b["model"]
                if isinstance(content,str):
                    assert "连通测试" in content and not json.loads(content)["商品代号"]
                    value=dict(op="why",order=[],level="")
                    note.update(input="text")
                else:
                    assert len(content)==2 and content[0]["type"]=="text" and content[1]["type"]=="image_url"
                    assert b["model"]=="deepseek-flash"
                    u=content[1]["image_url"]["url"]
                    assert u.startswith("data:image/png;base64,")
                    png=base64.b64decode(u.split(",")[1],validate=True)
                    note.update(input="text+image_url",fast=b["thinking"]["type"]=="disabled")
                    value=(dict(line=TEA,name="茶杯",spec=None,qty=2) if png==goods_review.test_png() else VALID)
                    if t.mode=="desc":value="这是一张印有毛巾的商品图片。"
                    if t.mode=="upload":value="请上传图片或提供文字描述。"
                    if t.mode=="desc_json":value={"description":"这是一张示例图片"}
                    if t.mode=="addr":value=dict(line="合成路123号",name="合成路",spec=None,qty=2)
                    if t.mode=="empty":value="   "
                    if t.mode=="wrong":value=dict(value,qty=9)
                    if t.mode=="model":answer["model"]="deepseek-v4-pro"
                    if t.mode=="length":answer["choices"][0]["finish_reason"]="length"
                answer["choices"][0]["message"]["content"]=value if isinstance(value,str) else json.dumps(value)
            else:
                assert self.path=="/v1/tools/ocr"
                msg=BytesParser(policy=default).parsebytes(("Content-Type: "+self.headers["Content-Type"]+"\r\n\r\n").encode()+data)
                purpose,file=msg.iter_parts()
                assert file.get_filename()=="goods.png" and purpose.get_payload(decode=True)==b"text_recognition"
                png=file.get_payload(decode=True)
                answer=reply_ocr(TEA if png==goods_review.test_png() else LINE)
                note.update(input="multipart")
            if png:
                im=Image.open(BytesIO(png));im.load()
                assert im.format=="PNG" and im.mode=="L" and not im.info and im.height<110 and im.width<590
                note.update(shape=im.size,bytes=len(png))
            t.calls.append(note)
            code=t.mode if type(t.mode)==int else 200
            if t.mode=="timeout":time.sleep(.45)
            payload=json.dumps(answer).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Length",str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:pass
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        t.port=sock.getsockname()[1]
        sock.settimeout(.1)
        sock.listen(4)
        stop=threading.Event()
        def loop():
            while not stop.is_set():
                try:client,_=sock.accept()
                except TimeoutError:continue
                with client:Handler(client,None,None)
        th=threading.Thread(target=loop,daemon=True)
        th.start()
        try:yield t
        finally:stop.set();th.join(2)

def click(b):
    assert b.isEnabled()
    b.click()
    wait(45)

def log(s,**d):
    print("CASE "+json.dumps(dict(step=s,**d),ensure_ascii=False),flush=True)

def files(folder,num,kind="clear"):
    base=folder/"base.xps"
    synthetic(base)
    paths=[]
    for i in range(num):
        path=folder/f"test{i}.xps"
        with ZipFile(base) as a,ZipFile(path,"w") as z:
            for n in a.namelist():
                data=a.read(n)
                if n.endswith(".fpage"):
                    data=data.replace(b"YT0000000000301",("YT00000000003%02d"%(i+1)).encode())
                if n.endswith("goods.png"):
                    im=Image.new("RGB",(600,146),"white")
                    line={"blank":"","description":"商品名称：图片中的毛巾购2件","address":"商品名称：示例路123号","unknown":LINE.replace("2件","?件")}.get(kind,LINE)
                    draw=ImageDraw.Draw(im)
                    draw.text((22,30),line,"black",font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc",32+i))
                    if kind=="faint":
                        for y in range(33,70,5):draw.line([(0,y),(590,y)],fill="white",width=3)
                    buf=BytesIO()
                    im.save(buf,"PNG");data=buf.getvalue()
                z.writestr(n,data)
        paths.append(path)
    return paths

class Desk:
    def __init__(self,folder,s,mp):
        self.mp,self.s,self.folder=mp,s,folder
        self.app=QApplication.instance() or QApplication([])
        mp.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.Yes)
        self.start()
    def start(self):
        self.mp.setattr(runtime,"formal",lambda:False)
        self.w=w=ui(self.folder/"ui")
        self.mp.setattr(w.print_settings_store,"ocr_enabled",False)
        self.mp.setattr(runtime,"formal",lambda:True)
        w.recognition._opener=self.s
    def stop(self):
        self.mp.setattr(runtime,"formal",lambda:False)
        self.w.force_quit()
        self.app.processEvents()
    def sort(self,key=True):
        self.w.open_sort_chat()
        a=self.w.side.assistant
        click(a.settings)
        if key:a.key.setText(self.s.key)
        a.authorize.setChecked(True)
        a.model.setCurrentIndex(0 if self.w.recognition.reading_token else 1)
        a.calls.setValue(50)
        a.cents.setValue(100)
        click(a.test)
        until(lambda:not a.job,8)
        log("test",ui=a.status.text(),calls=self.s.calls,authorized=bool(self.w.recognition.reading_token))
        assert "通过" in a.status.text()
        click(a.test)
        until(lambda:not a.job,8)
        log("repeat-text",ui=a.status.text(),count=len(self.s.calls))
        if hasattr(a,"recognition_link"):
            assert "缓存" in a.status.text() and "未联网" in a.status.text()
        click(next(b for b in a.cfg.findChildren(QPushButton) if b.text()=="保存设置"))
        log("saved",policy=str(self.w.recognition.meter.status()[0]),authorized=bool(self.w.recognition.reading_token))
        self.w.side.hide()
        wait(50)
    def dialog(self):
        d=RecognitionDialog(self.w)
        d.show()
        until(lambda:not d.busy,10)
        return d
    def apply(self,mode=2,enable=True,key=True,calls=50):
        d=self.dialog()
        if key:d.key.setText(self.s.key)
        d.mode.setCurrentIndex(mode)
        d.calls.setValue(calls)
        d.reading.setChecked(enable)
        click(d.save)
        until(lambda:not d.busy,10)
        log("apply",mode=mode,key=self.w.recognition.key_source(),authorized=bool(self.w.recognition.reading_token))
        return d
    def load(self,n,kind="clear"):
        self.w.load_xps_files(files(self.folder,n,kind))
        wait(110)
        assert len(self.w.records)==n and not any(r.items or r.needs_review for r in self.w.records)
    def read(self,index=0,batch=False):
        w=self.w
        before=len(self.s.calls)
        def trigger():
            m=self.app.activePopupWidget()
            if not m:return
            m.close()
            a=next(a for a in m.actions() if a.text().startswith("AI 读写"))
            assert a.isEnabled()
            a.trigger()
        if batch:
            for i,r in enumerate(w.records):
                if bool(r.selected)!=(i in index):select(w,i)
            assert [i for i,r in enumerate(w.records) if r.selected]==index
            QTimer.singleShot(80,trigger)
            w._show_more_queue_menu()
        else:
            idx=w.proxy_model.index(index,COL_TRACKING)
            w.table_view.scrollTo(idx)
            wait(30)
            QTimer.singleShot(80,trigger)
            w.table_view._on_context_menu(w.table_view.visualRect(idx).center())
        until(lambda:not w.reader.job,30)
        ds=w.reader.results
        assert len(ds)==(len(index) if batch else 1)
        saved=w.history_db.load_active_pages()
        fields=[[(x.name,x.specification,x.quantity) for x in r.items] for r in saved]
        assert all(f in ([],[("毛巾","蓝色",2)],[("毛巾","蓝色",None)]) for f in fields)
        log("batch" if batch else "right",case=self.s.mode,requests=self.s.calls[before:],
            outcome=[outcome(d)[:2] for d in ds],reason=[d.reason for d in ds],
            cloud=[getattr(d,"cloud_status","-") for d in ds],db=fields)
        return ds[0]

@pytest.fixture
def desk(tmp_path,server,monkeypatch):
    d=Desk(tmp_path,server,monkeypatch)
    try:yield d
    finally:d.stop()

def test_route(desk):
    f=desk;s=f.s
    f.sort()
    assert len(s.calls)==1 and s.calls[0]["input"]=="text"
    f.load(4)
    f.read(0)
    assert len(s.calls)==1
    d=f.dialog()
    d.reading.setChecked(True)
    d.mode.setCurrentIndex(2)
    d.reject()
    f.read(1)
    assert len(s.calls)==1
    d=f.apply(key=False)
    d.reject()
    f.read(2)
    f.read([2,3],True)
    f.stop()
    f.start()
    log("restart",rows=len(f.w.records),key=f.w.recognition.key_source(),authorized=bool(f.w.recognition.reading_token),policy=str(f.w.recognition.meter.status()[0]))
    before=len(s.calls)
    f.read(0)
    assert before==len(s.calls)
    d=f.apply()
    d.reject()
    f.read(1)
    f.sort()
    log("reenter-key",authorized=bool(f.w.recognition.reading_token))
    f.read(3)
    if hasattr(f.w.side.assistant,"recognition_link"):
        assert f.w.recognition.reading_token
        s.key=secrets.token_hex(18)
        a=f.w.side.assistant
        f.w.open_sort_chat()
        click(a.settings)
        a.key.setText(s.key)
        click(next(b for b in a.cfg.findChildren(QPushButton) if b.text()=="保存设置"))
        assert not f.w.recognition.reading_token and not f.w.recognition.auto_generation

def test_probe(desk):
    f=desk;s=f.s
    d=f.apply(enable=False)
    s.mode="wrong"
    click(d.probe)
    until(lambda:not d.busy,10)
    log("wrong-synthetic",ui=d.message.text(),calls=s.calls)
    first=d.message.text()
    s.mode="ok"
    click(d.probe_ocr)
    until(lambda:not d.busy,10)
    log("ocr",ui=d.message.text(),calls=s.calls[-1:])
    d.reject()
    assert "通过" not in first

@pytest.mark.parametrize("case",["desc","upload","desc_json","empty","addr","wrong","model","length",401,422,429,"timeout","ok"])
def test_replies(desk,case):
    f=desk;s=f.s
    f.apply().reject()
    f.load(1)
    s.mode=case
    d=f.read()
    if case=="ok":assert d.changed and d.cloud_token and len(s.calls)==1
    if case in ("wrong","addr","model","desc","upload","desc_json"):
        assert not d.changed and not d.cloud_token and len(s.calls)==1
    if case in ("upload","desc","desc_json"):
        assert "图片" in d.cloud_status
    if case in (401,422,429,"timeout"):
        assert d.changed and not d.cloud_token and len(s.calls)==1
        assert (str(case) if type(case)==int else "超时") in d.cloud_status
    if case in ("empty","length"):
        assert not d.changed and not d.cloud_token and len(s.calls)==1



def test_no_description():
    from src.mdparse import parse_product_items
    from src.reading_source import caption
    from src.image_xps import product_lines
    from src.models import WaybillRecord
    for value in ("这是一张图片说明","图片中的毛巾购2件","请上传图片","请提供文字描述","图片显示蓝色毛巾购2件","示例街道5号","这张图片中是毛巾（蓝色）购2件"):
        line="商品名称："+value
        assert not parse_product_items([line])[0] and not caption(line) and not goods_review.match_line(line)
        assert not product_lines([line],WaybillRecord())[0]

def test_right_check(desk):
    f=desk;s=f.s
    d=f.apply(enable=False)
    def probe(stage):
        click(d.right_probe)
        until(lambda:not d.busy,20)
        log(stage,ui=d.message.text(),requests=s.calls)
        assert not f.w.records and not f.w.history_db.load_active_pages()
        return d.message.text()
    assert "授权" in probe("off") and not s.calls
    d.reading.setChecked(True)
    assert "应用" in probe("pending") and not s.calls
    d.mode.setCurrentIndex(1)
    click(d.save)
    assert "混合" in probe("mixed") and not s.calls
    d.mode.setCurrentIndex(2)
    d.calls.setValue(0)
    click(d.save)
    assert "预算" in probe("zero") and not s.calls
    d.calls.setValue(20)
    click(d.save)
    result=probe("right-test")
    assert "通过" in result and "临时" in result and "毛巾" in result and len(s.calls)==1
    assert "未联网" in probe("right-cache") and len(s.calls)==1
    assert s.calls[0]["fast"] and s.calls[0]["input"]=="text+image_url"
    d.reject()

@pytest.mark.parametrize("case",["desc","wrong","model",401])
def test_probe_reject(desk,case):
    f=desk;s=f.s
    d=f.apply()
    s.mode=case
    click(d.right_probe)
    until(lambda:not d.busy,15)
    log("negative-self-test",ui=d.message.text(),requests=s.calls)
    assert len(s.calls)==1 and "核对通过" not in d.message.text() and "自检通过" not in d.message.text()
    assert "失败" in d.message.text() and not f.w.history_db.load_active_pages()
    d.reject()

def test_mix_and_budget(desk):
    f=desk;s=f.s
    f.apply(mode=1).reject()
    f.load(3)
    d=f.read(0)
    assert not s.calls and "混合" in d.cloud_status
    f.apply(calls=0,key=False).reject()
    d=f.read(1)
    assert not s.calls and "预算" in d.cloud_status
    f.apply(mode=0,enable=False,key=False).reject()
    d=f.read(2)
    assert not s.calls and "离线" in d.cloud_status

def test_live_restart(server,monkeypatch):
    path=os.environ.get("TEST_REOPEN")
    if not path:
        pytest.skip("Separate process restart is run as a two-step check with TEST_REOPEN")
    folder=Path(path)
    assert folder.is_absolute() and folder.name.startswith("live-reopen-") and not folder.is_symlink()
    assert folder.resolve().parent==Path(__file__).resolve().parents[2]/"qa"
    folder.mkdir(exist_ok=True)
    f=Desk(folder,server,monkeypatch)
    try:
        if not f.w.records:
            f.sort()
            f.apply(key=False).reject()
            f.load(3)
            f.read(0)
        else:
            api=f.w.recognition
            log("new-process",rows=len(f.w.records),key=api.key_source(),authorized=bool(api.reading_token),policy=str(api.meter.status()[0]))
            assert not api.key() and not api.reading_token and api.meter.status()[0].mode==2
            f.read(1)
            assert not server.calls
            f.apply().reject()
            f.read([1,2],True)
            if hasattr(api,"activity"):assert len(server.calls)==2
    finally:f.stop()



@pytest.mark.parametrize("kind,case",[("blank","ok"),("address","ok"),("description","ok"),("unknown","ok"),("faint","ok"),("faint","desc"),("faint","wrong"),("faint",401)])
def test_evidence(desk,kind,case):
    from src import reader
    f=desk
    s=f.s
    f.apply().reject()
    f.load(1,kind)
    s.mode=case
    sheet=reader.inspect(f.w.records[0])
    log("sheet",kind=kind,score=[w.score for w in sheet.goods()],safe=bool(sheet.crop))
    d=f.read()
    if kind=="faint":
        assert .90<=sheet.goods()[0].score<.95 and len(s.calls)==1
        if case=="ok":assert d.changed and d.cloud_token
        else:assert not d.changed
    elif kind=="unknown":
        assert [x["url"] for x in s.calls]==["/chat/completions"]
        assert d.changed and d.cloud_token and not f.w.records[0].items[0].quantity
    else:assert not s.calls and not d.changed
    if hasattr(d,"attempts"):
        assert d.attempts==len(s.calls)
        f.w.reader.detail.click()
        wait(150)
        assert d.cloud_status in f.w.reader.explain.toPlainText()
        if hasattr(d,"trace"):assert d.trace() in f.w.reader.explain.toPlainText()

def test_conflict_before_upload(desk):
    from src.models import ProductItem
    f=desk
    f.apply().reject()
    f.load(1)
    r=f.w.records[0]
    r.items=[ProductItem(name="毛巾",specification="蓝色",quantity=9)]
    f.w.history_db.upsert_page(r,sort_order=0,is_active=True)
    # A previous nonempty field must survive. Use the actual single-page menu.
    w=f.w
    def trigger():
        m=f.app.activePopupWidget()
        m.close()
        next(a for a in m.actions() if a.text().startswith("AI 读写")).trigger()
    idx=w.proxy_model.index(0,COL_TRACKING)
    QTimer.singleShot(80,trigger)
    w.table_view._on_context_menu(w.table_view.visualRect(idx).center())
    until(lambda:not w.reader.job,20)
    d=w.reader.results[0]
    assert not d.changed and not f.s.calls and w.history_db.load_active_pages()[0].items[0].quantity==9
    log("prior",outcome=outcome(d),reason=d.reason,cloud=getattr(d,"cloud_status","-"),qty=9,requests=len(f.s.calls))
    assert "不一致" in d.reason



def test_encrypted_probe(server,monkeypatch,tmp_path):
    from src import vault,product_probe,reading_cloud
    from src.recognition_cloud import Gateway,Policy
    from src.history_db import HistoryDB
    monkeypatch.setenv("JUHE_BASE_DIR",str(tmp_path))
    store=vault.Store.create()
    store.verify(init=True)
    assert store.root.is_relative_to(tmp_path)
    monkeypatch.setattr(vault,"active",store)
    monkeypatch.setattr(runtime,"_root",store.root)
    monkeypatch.setattr(runtime,"formal",lambda:True)
    api=Gateway(store.root/"data"/"recognition.sqlite")
    api.set_key(server.key)
    api.meter.save(Policy(2))
    api._opener=server
    tok=reading_cloud.authorize(api,True)
    status=product_probe.run(api,tok,threading.Event())
    log("encrypted",ui=status,requests=server.calls)
    assert "右键自检通过" in status and len(server.calls)==1
    assert not list((store.root/"tmp").glob("goods-check-*"))
    assert not api.meter.path.read_bytes().startswith(b"SQLite")
    with HistoryDB(store.root/vault.DB) as db:
        assert not db.load_active_pages() and not db.list_print_batches()
    store.verify()

def test_edit_revokes(desk):
    f=desk
    d=f.apply()
    assert f.w.recognition.reading_token
    d.key.setFocus()
    QTest.keyClicks(d.key,"replacement")
    assert not f.w.recognition.reading_token and not d.reading.isChecked()
    assert "撤销" in d.message.text()
    d.reject()

def test_claimed_probe_cancel(desk):
    f=desk
    d=f.apply()
    f.mp.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.No)
    click(d.right_probe)
    assert not d.busy and not f.s.calls and not f.w.recognition.meter.status()[1]
    d.reject()

def test_preflight_and_retry(desk):
    f=desk
    f.apply().reject()
    f.load(2)
    f.s.mode="timeout"
    a=f.read(0)
    assert a.attempts==1 and a.responses==0 and len(f.s.calls)==1
    f.s.mode="ok"
    b=f.read(1)
    assert b.attempts==0 and "离线降级" in b.cloud_status and len(f.s.calls)==1
    f.stop()
    f.start()
    f.apply().reject()
    c=f.read(0)
    assert c.attempts==0 and "锁住" in c.cloud_status and len(f.s.calls)==1

def test_wrong_image_shape(desk):
    f=desk
    f.apply().reject()
    f.load(1)
    from src import reader
    sheet=reader.inspect(f.w.records[0])
    assert sheet.crop
    f.mp.setattr(sheet,"crop",b"invalid")
    d=f.read()
    assert "编码" in d.cloud_status and not d.attempts and not f.s.calls
    assert not f.w.recognition.meter.status()[1]

def test_open_from_assistant(desk):
    f=desk
    f.sort()
    f.w.open_sort_chat()
    a=f.w.side.assistant
    click(a.settings)
    seen=[]
    def opened():
        panel=f.app.activeModalWidget()
        if isinstance(panel,RecognitionDialog):
            seen.append(panel.right_probe.isEnabled())
            panel.reject()
    QTimer.singleShot(160,opened)
    click(a.recognition_link)
    assert seen==[True] and len(f.s.calls)==1
