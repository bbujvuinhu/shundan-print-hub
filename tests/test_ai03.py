"""Real Qt commands, disposable SQLite, local loopback HTTP only. No app endpoint overrides."""
from io import BytesIO
import base64,json,http.client,secrets,threading,socket
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from urllib.error import HTTPError,URLError
from urllib.parse import urlsplit
from zipfile import ZipFile
import pytest
from PIL import Image, ImageDraw, ImageFont
from PySide6.QtWidgets import QApplication,QMenu
from src.ui.recognition_smoke import synthetic,LINE,reply_flash,reply_ocr
from src.ui.recognition import RecognitionDialog
from src.ui.table_model import COL_TRACKING
from src import runtime,reading_cloud,reader,goods_review
from src.recognition_cloud import Gateway,Policy,CloudError,CHAT_URL,OCR_URL
from src.page_evidence import Sheet,Word
from tests.test_queue015 import ui,until,wait

class Local:
    def __init__(self):
        self.calls=[]
        self.error=0
        self.bad=False
        self.key=secrets.token_hex(16)
    def open(self,req,timeout):
        assert req.full_url in (CHAT_URL,OCR_URL) and 0<timeout<=21
        assert req.get_header('Authorization')=='Bearer '+self.key
        if self.error=="timeout":raise TimeoutError()
        if self.error=="offline":raise URLError("local test")
        if req.full_url==CHAT_URL:
            body=json.loads(req.data)
            assert body["model"]=="deepseek-flash" and body["thinking"]=={"type":"disabled"}
            encoded=body["messages"][1]["content"][1]["image_url"]["url"]
            im=Image.open(BytesIO(base64.b64decode(encoded.split(',')[1])))
            assert not im.info and im.mode=='L' and im.height<95 and im.width<560
        else:
            assert b'text_recognition' in req.data and b'goods.png' in req.data
        assert b'YT0000' not in req.data
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=timeout)
        conn._create_connection=lambda address,timeout,*_:socket.create_connection(address,timeout)
        conn.request("POST",urlsplit(req.full_url).path,body=req.data,headers=dict(req.header_items()))
        response=conn.getresponse()
        if response.status!=200:
            raise HTTPError(req.full_url,response.status,"local",{},response)
        return response

@pytest.fixture
def stub(local_gateway):
    local=Local()
    class Responder(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            assert self.headers.get("Authorization")=="Bearer "+local.key
            local.calls.append(self.path)
            if self.path=="/chat/completions":
                doc=reply_flash()
                if local.bad:
                    doc["choices"][0]["message"]["content"]=json.dumps(dict(line=LINE,name="毛巾",spec="蓝色",qty=9))
            else:
                assert self.path=="/v1/tools/ocr"
                doc=reply_ocr()
            data=json.dumps(doc).encode()
            self.send_response(local.error or 200)
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        local.port=sock.getsockname()[1]
        sock.settimeout(.15)
        sock.listen(2)
        stop=threading.Event()
        def serve():
            while not stop.is_set():
                try:client,addr=sock.accept()
                except TimeoutError:continue
                with client:Responder(client,addr,None)
        thread=threading.Thread(target=serve,daemon=True)
        thread.start()
        try:yield local
        finally:stop.set();thread.join(2)

@pytest.fixture
def case(tmp_path,stub):
    api=Gateway(tmp_path/'budget.sqlite')
    api._opener=stub
    api.set_key(stub.key)
    token=reading_cloud.authorize(api,True)
    page=Sheet(300,500,"XPS")
    page.visible=LINE
    page.words=[Word("商品/数量",LINE,(50,610,700,681),.99,"CPU")]
    page.crop=goods_review.test_png()
    return page,api,token,threading.Event()

def test_cloud_priority(case,stub):
    page,api,token,cancel=case
    assert not reading_cloud.corroborate(*case)[0] and not stub.calls
    api.meter.save(Policy(2))
    assert reading_cloud.corroborate(*case)[0].quantity==2
    assert stub.calls==["/chat/completions"]
    assert reading_cloud.corroborate(*case)[0].quantity==2
    assert len(stub.calls)==1
    reading_cloud.authorize(api,False)
    assert not reading_cloud.corroborate(*case)[0] and len(stub.calls)==1

def test_missing_count(case,stub):
    page,api,token,cancel=case
    page.visible=LINE.replace("2件","?件")
    page.words=[Word("商品/数量",page.visible,(50,610,700,681),.98,"CPU")]
    item,method,_=reading_cloud.corroborate(*case)
    assert item.name=="毛巾" and item.quantity is None
    assert method=="Flash" and stub.calls==["/chat/completions"]
    assert item.text==page.visible and not item.unit

@pytest.mark.parametrize("code,text",[(401,"密钥"),(403,"权限"),(402,"余额"),(429,"限流"),(503,"繁忙"),("timeout","超时"),("offline","联网")])
def test_failures(case,stub,code,text):
    page,api,token,cancel=case
    api.meter.save(Policy(2))
    stub.error=code
    with pytest.raises(CloudError,match=text):reading_cloud.corroborate(*case)
    assert len(stub.calls)<=1
    with pytest.raises(CloudError):reading_cloud.corroborate(*case)
    assert len(stub.calls)<=1

@pytest.mark.parametrize("kind", ["normal","conflict","auth"])
def test_menus(stub,tmp_path,monkeypatch,kind):
    app=QApplication.instance() or QApplication([])
    w=ui(tmp_path/"ui")
    try:
        files=[]
        for i in range(3):
            source=tmp_path/f'from{i}.xps'
            synthetic(source)
            target=tmp_path/f'bill{i}.xps'
            with ZipFile(source) as z,ZipFile(target,'w') as out:
                for f in z.namelist():
                    data=z.read(f)
                    if f.endswith('.fpage'):
                        data=data.replace(b"YT0000000000301",("YT000000000030"+str(i+1)).encode())
                    if f.endswith("goods.png"):
                        im=Image.new("RGB",(600,146),"white")
                        font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc",32+i)
                        ImageDraw.Draw(im).text((22,30),LINE,"black",font=font)
                        buf=BytesIO()
                        im.save(buf,"PNG")
                        data=buf.getvalue()
                    out.writestr(f,data)
            files.append(target)
        monkeypatch.setattr(w.print_settings_store,"ocr_enabled",False)
        w.load_xps_files(files)
        assert len(w.records)==3 and not any(r.items or r.needs_review for r in w.records)
        wait(100)
        w.recognition._opener=stub
        monkeypatch.setattr(runtime,"formal",lambda:True)
        dialog=RecognitionDialog(w)
        dialog.key.setText(stub.key)
        dialog.mode.setCurrentIndex(2)
        dialog.reading.setChecked(True)
        dialog.apply()
        dialog.reject()
        from PySide6.QtCore import QTimer
        def trigger():
            m=app.activePopupWidget()
            if not m:return
            m.close()
            a=next(a for a in m.actions() if a.text().startswith("AI 读写"))
            assert a.isEnabled()
            a.trigger()

        def single(index):
            idx=w.proxy_model.index(index,COL_TRACKING)
            w.table_view.scrollTo(idx)
            wait(30)
            QTimer.singleShot(80,trigger)
            w.table_view._on_context_menu(w.table_view.visualRect(idx).center())
            until(lambda:not w.reader.job,15)
            assert len(w.reader.results)==1
            return w.reader.results[0]
        if kind=="conflict":
            stub.bad=True
            d=single(0)
            assert not d.changed and "冲突" in d.reason and "未采纳" in d.cloud_status
            assert len(stub.calls)==1 and not any(r.items for r in w.history_db.load_active_pages())
            return
        if kind=="auth":
            stub.error=401
            d=single(0)
            assert not d.cloud_token and "密钥" in d.cloud_status and len(stub.calls)==1
            assert d.changed and w.records[0].items[0].quantity==2
            assert not any(r.items for r in w.records[1:])
            return
        a=single(0)
        assert a.changed and a.cloud_token and len(stub.calls)==1,(a.reason,a.method,a.evidence,stub.calls)
        assert w.records[0].items[0].quantity==2 and not w.records[1].items
        for i,r in enumerate(w.records):r.selected=i>=1
        QTimer.singleShot(80,trigger)
        w._show_more_queue_menu()
        until(lambda:not w.reader.job,15)
        assert len(w.reader.results)==2 and all(x.changed and x.cloud_token for x in w.reader.results)
        assert len(stub.calls)==3 and all(r.items[0].quantity==2 for r in w.history_db.load_active_pages())
        w.reader.rollback()
        until(lambda:not w.reader.job,15)
        assert w.records[0].items and not any(r.items for r in w.records[1:])
        dialog=RecognitionDialog(w)
        stub.bad=True
        stub.key=secrets.token_hex(16)
        dialog.key.setText(stub.key)
        dialog.reading.setChecked(True)
        dialog.apply()
        dialog.reject()
        # Today's meter blocks a repeated request even after changing the session credential.
        d=single(1)
        assert len(stub.calls)==3 and not d.cloud_token and "未调用" in d.cloud_status
    finally:
        monkeypatch.setattr(runtime,"formal",lambda:False)
        w.force_quit()
        app.processEvents()
