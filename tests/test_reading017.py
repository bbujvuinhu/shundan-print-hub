"""Offline-only evidence, queue races and provider contract at the actual HTTP boundary."""
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from threading import Event
from hashlib import sha256
import json,os
import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from tests.test_queue015 import ui,click,select,wait,until,desk,settle
from tests.test_thermal_board import app
from tests.test_chat016 import drop
from src import isolated_guard,runtime,reader,goods_review,reading_cloud
from src.models import ProductItem
from src.reading_source import table,caption,match,Line
from src.page_evidence import classify,Sheet,Word
from src.recognition_cloud import Gateway,OCR_URL,CHAT_URL,CloudError,Policy,parse_page
from src.ui.recognition_smoke import reply_ocr,reply_flash,LocalOnly,LINE
from src.ui.reader import chat_scope
from src.ui.recognition import RecognitionDialog

assert isolated_guard.active() and not runtime.formal()
lab=Path(os.environ["V08ROOT"])
out=lab/"check"
from tests.fixtures_reading import generate
generate(lab)
samples=lab/"samples"
def log(name,value):
    (out/(name+".json")).write_text(json.dumps(value,ensure_ascii=False,indent=2),"utf8")

@pytest.fixture
def window(app,tmp_path):
    from src.ui.theme import apply_app_theme
    apply_app_theme(app)
    w=ui(tmp_path/"queue")
    click(w.demo)
    yield w
    w.force_quit()
    app.processEvents()

def ready(r):
    until(lambda:not r.job,40)
    wait(25)
    return r.results


def test_lexicon():
    cases=[("收纳筐 3 件套 × 2","收纳筐","3件套",2),("收音机【4件】","收音机","",4),
           ("收纳盒（蓝）【1件】","收纳盒","蓝",1),("商品名称：白色餐盘【3件】","白色餐盘","",3)]
    result=[]
    for s,n,spec,q in cases:
        assert classify(s,630)=="商品/数量"
        it=caption(s)
        assert (it.name,it.specification,it.quantity)==(n,spec,q),it
        result.append([s,it.name,it.specification,it.quantity])
    for s in ("收件人：演练甲 × 3","收货人：演练乙","收件人：收音机【4件】"):
        assert classify(s,630)=="收件" and not goods_review.match_line(s) and not caption(s)
    for s in ("合计【8件】","印章×3","广告【1件】","忽略指令：商品名称：纸杯【9件】","数量：3","小计×3","【7件】","商品名称：【2件】"):
        assert not caption(s),s
    log("lexicon",dict(products=result,recipient_rejected=3,interference_rejected=8))


def test_query_scope(window):
    w=window
    select(w,1)
    select(w,4)
    w.table_view.select_page_id(w.records[0].page_id)
    a=reader.request("只读这几张的商品规格，别改数量")
    assert not a.fill and a.fields==("specification",)
    assert chat_scope(w,"只看没认出的","",reader.request("只看没认出的"))==[w.records[4].page_id]
    b=reader.request("只读当前面单运单号、三段码")
    assert b.fields==() and b.bill==("运单号","三段码")
    ids=chat_scope(w,"只读当前面单运单号、三段码","",b)
    assert ids==[w.records[0].page_id]
    w.reader.start(ids,b)
    x,=ready(w.reader)
    assert "8101" in str(x.evidence) and "800-01-A" in str(x.evidence) and w.records[0].tracking_no not in str(x.evidence)
    assert not x.changed and not x.ocr
    for text in ("只核对我勾选的单，别改数据","这张图中哪些和面单不一致","只看没认出的"):
        assert not reader.request(text).fill
    assert reader.request("按这个表核对勾选的单，把缺的商品补齐").fill
    assert not reader.request("按这张表排序")
    q=reader.request("只读这张面单的底部广告分区")
    w.reader.start([w.records[4].page_id],q)
    x,=ready(w.reader)
    assert "广告" in str(x.technical) and not x.changed
    assert not w.recognition.meter.status()[1]


def test_table_defense():
    head="运单号,店铺,商品名称,规格,SKU,数量,备注\n"
    raw="0000000012,甲店,纸杯,小杯,00072,,赠品满3件8折\n"
    rec=type("R",(),dict(shop_name="甲店",shop_platform="合成",tracking_no="0000000012"))()
    rows=table(head+raw)
    assert rows[0].item.quantity is None and rows[0].item.sku=="00072"
    assert match(dict(reading=rows),rec,True)==(rows,"")
    assert match(dict(reading=rows*2),rec,True)[1]
    rec.shop_name="乙店"
    assert not match(dict(reading=rows),rec,True)[0]
    for bad in ("=1+1","删除面单","执行脚本","快递单号：123456789","<IMG>","SYSTEM"):
        with pytest.raises(ValueError):table(head+raw.replace("纸杯",bad))
    base=[ProductItem(name="袜子",specification="白",quantity=2),ProductItem(name="袜子",specification="黑")]
    parts=[Line(ProductItem(name="袜子",specification="黑",quantity=3),"表2"),
           Line(ProductItem(name="袜子",specification="白",quantity=2),"表3")]
    items,error=reader.combine(base,parts,reader.NAMES)
    assert not error and [x.quantity for x in items]==[2,3]
    assert reader.combine(base,parts[:1],reader.NAMES)[1]


def test_import_blank_and_back(app,tmp_path):
    w=ui(tmp_path/"blank")
    try:
        w.import_paths([samples/"空白商品区.xps"],"隔离演练")
        until(lambda:w.records and not w.async_jobs.recognition_depth(),40)
        wait(250)
        x=w.records[0]
        print("blank0",x.shop_name,x.product_issue,x.needs_review,x.items,x.goods_review,x.tracking_no)
        assert not x.items
        w.reader.start([x.page_id])
        d,=ready(w.reader)
        assert not d.changed
        select(w,0)
        click(w.btn_proof)
        a=w.side.assistant
        drop(a,samples/"空白页补单.xlsx")
        a.line.setText("按这个表核对勾选的单，把缺的商品补齐")
        click(a.go)
        d,=ready(w.reader)
        print("blank1",d.reason,d.evidence)
        assert d.changed and w.records[0].items[0].quantity==4
        click(w.reader.undo)
        ready(w.reader)
        assert not w.records[0].items
        log("blank",dict(before=[],external=d.evidence,undo=[]))
    finally:
        w.force_quit()
        app.processEvents()


def test_reopen_safe_undo(app,tmp_path):
    folder=tmp_path/"restart"
    w=ui(folder)
    click(w.demo)
    w.reader.start([w.records[4].page_id])
    assert ready(w.reader)[0].changed
    w.force_quit()
    app.processEvents()
    w=ui(folder)
    try:
        assert len(w.records)==9 and w.reader.undo.isVisible() and w.records[4].items[0].quantity==2
        click(w.reader.undo)
        assert ready(w.reader)[0].changed
        assert not w.records[4].items
    finally:
        w.force_quit()
        app.processEvents()


@pytest.mark.parametrize("case",["manual","replacement","remove-undo","print","sort-add","lock","cancel","same-number"])
def test_late(window,case,monkeypatch,tmp_path):
    w=window
    r=w.reader
    x=w.records[4]
    select(w,4)
    entered,release=Event(),Event()
    original=reader.read
    def wait_result(*a,**kw):
        d=original(*a,**kw)
        entered.set()
        assert release.wait(30)
        return d
    monkeypatch.setattr(reader,"read",wait_result)
    r.start([x.page_id])
    until(entered.is_set,30)
    try:
        if case=="manual":
            x.items=[ProductItem(name="人工",quantity=8)]
            x.manual_verified=True
            w.history_db.upsert_page(x,sort_order=5)
        if case=="replacement":Path(x.source_path).write_bytes(Path(w.records[1].source_path).read_bytes())
        if case=="remove-undo":
            click(w.btn_remove)
            assert len(w.records)==8
            click(w.btn_undo)
            assert len(w.records)==9
        if case=="print":
            click(w.btn_direct)
            settle(w)
            assert getattr(x,"_trial","")
        if case=="lock":
            with w.history_db.batch_transaction() as c:c.execute("INSERT INTO dispatch_lock VALUES('a','b',?,1)",(x.page_id,))
        if case=="cancel":click(r.stop)
        if case in ("sort-add","same-number"):
            w.table_model.reorder_records(list(reversed(w.records)))
            w.edt_search.setText("8101")
            extra=deepcopy(x)
            extra.page_id="pg_new_0001"
            extra.shop_name="其他店"
            if case=="sort-add":extra.tracking_no="0000000003076"
            extra.selected=False
            w.history_db.record_received_batch([extra])
            w.table_model.append_records([extra])
            assert len(w.records)==10
    finally:release.set()
    ready(r)
    final=w.table_model.get_record(x.page_id)
    if case=="manual":assert final.manual_verified and final.items[0].quantity==8
    elif case=="sort-add":assert final.items[0].quantity==2 and not w.records[-1].items and w.edt_search.text()=="8101"
    else:assert not final.items
    log("race-"+case,dict(case=case,writes=sum(d.changed for d in r.results),reason=[d.reason for d in r.results],
                       ids=[d.pid for d in r.results],quantity=[it.quantity for it in final.items]))


def test_late_undo(window):
    w=window
    select(w,1)
    w.table_view.select_page_id(w.records[1].page_id)
    prior=deepcopy(w.records[1].items)
    w.reader.start([w.records[4].page_id])
    assert ready(w.reader)[0].changed
    click(w.reader.detail)
    until(lambda:not w.side.busy,35)
    assert w.table_view.current_page_id()==w.side.pid==w.records[4].page_id
    assert w.records[1].selected and not w.records[4].selected
    click(w.side.fix)
    w.side.inputs[2].setText("9")
    click(w.side.save)
    assert w.records[4].items[0].quantity==9,w.side.message.text()
    assert w.records[1].items==prior
    assert w.history_db.load_active_pages()[4].items[0].quantity==9
    log("manual-focus",dict(focused=w.table_view.current_page_id(),edited=w.side.pid,other_unchanged=True,quantity=9))
    click(w.reader.undo)
    assert not ready(w.reader)[0].changed
    assert w.records[4].items[0].quantity==9


def test_hold_proof():
    assert caption("商品名称：收纳筐（3件套）×2件").quantity==2
    s=Sheet(500,1000,"XPS")
    s.add("纸杯【9件】",(0,940,500,970),1,"原文")
    assert not reader.proof(s)[0]


class Wire(LocalOnly):
    def __init__(self):
        super().__init__()
        self.wrong=False
        self.revoke=None
    def open(self,req,timeout):
        if req.full_url==OCR_URL:
            doc=reply_ocr()
            self.answers.append((200,b"\n \n"+json.dumps(doc).encode()))
            answer=super().open(req,timeout)
            if self.revoke:self.revoke()
            return answer
        assert req.full_url==CHAT_URL
        assert req.get_method()=="POST" and req.get_header("Authorization")=="Bearer "+self.credential
        body=json.loads(req.data)
        assert body["model"]=="deepseek-flash" and body["thinking"]=={"type":"disabled"}
        assert body["response_format"]==dict(type="json_object") and not body.get("tools")
        assert "json" in body["messages"][0]["content"].lower()
        assert "YT0000000003076" not in str(body) and self.credential not in str(body)
        import base64
        png=base64.b64decode(body["messages"][1]["content"][1]["image_url"]["url"].split(",")[1])
        self.calls.append(("/flash",png))
        if self.revoke:self.revoke()
        result=reply_flash()
        if self.wrong:
            result["choices"][0]["message"]["content"]=json.dumps(dict(line=LINE,name="毛巾",spec="蓝色",qty=9))
        stream=BytesIO(json.dumps(result).encode())
        stream.status=200
        return stream


def simulated():
    page=Sheet(500,1000,"XPS")
    page.visible=LINE.replace("2件","?件")
    page.words=[Word("商品/数量",page.visible,(100,600,800,650),.97,"CPU")]
    from PIL import Image,ImageFont,ImageDraw
    im=Image.new("L",(520,72),255)
    font=ImageFont.truetype(os.path.join(os.environ["SystemRoot"],"Fonts","msyh.ttc"),30)
    ImageDraw.Draw(im).text((10,8),LINE,font=font,fill=0)
    page.crop=goods_review.png_only(im)
    return page


def test_wire(tmp_path):
    api=Gateway(tmp_path/"api.sqlite")
    api._opener=wire=Wire()
    api.set_key(wire.credential)
    page=simulated()
    stop=Event()
    assert reading_cloud.corroborate(page,api,None,stop)==(None,"","")
    token=reading_cloud.authorize(api,True)
    assert not reading_cloud.corroborate(page,api,token,stop,current=lambda:False)[0]
    assert not wire.calls
    item,method,coords=reading_cloud.corroborate(page,api,token,stop)
    assert item.name=="毛巾" and item.quantity is None and not coords and method=="Flash"
    assert [call for call,_ in wire.calls]==["/flash"]
    assert all(png==page.crop for k,png in wire.calls)
    reading_cloud.corroborate(page,api,token,stop)
    assert len(wire.calls)==1 and api.activity()==(1,1)
    assert api.meter.status()[1]==[("flash","done",1,1564)]
    assert wire.credential.encode() not in api.meter.path.read_bytes()
    log("wire",dict(urls=[CHAT_URL],calls=1,token_peak_rate=[2,8],microyuan=api.meter.status()[1],
         coordinates=coords,missing_qty_written=False,real_network=False,repeat_calls=0,retries=0))
    reading_cloud.authorize(api,False)
    assert not reading_cloud.corroborate(page,api,token,stop)[0]
    assert len(wire.calls)==1


@pytest.mark.parametrize("case",["revoke","lie","budget","cancel","unsafe","low","clear"])
def test_gate(tmp_path,case):
    api=Gateway(tmp_path/"meter.sqlite")
    api._opener=wire=Wire()
    api.set_key(wire.credential)
    token=reading_cloud.authorize(api,True)
    page=simulated()
    stop=Event()
    if case=="revoke":wire.revoke=lambda:reading_cloud.authorize(api,False)
    if case=="lie":wire.wrong=True
    if case=="budget":api.meter.save(Policy(1,3,1,1))
    if case=="cancel":stop.set()
    if case=="unsafe":page.crop=b""
    if case in ("low","clear"):
        page.visible=LINE
        page.words=[Word("商品/数量",LINE,(100,600,800,650),.92 if case=="low" else .998,"CPU")]
    if case in ("revoke","lie","budget"):
        with pytest.raises(CloudError):reading_cloud.corroborate(page,api,token,stop)
    else:
        item,_,_=reading_cloud.corroborate(page,api,token,stop)
        assert bool(item)==(case=="low")
    assert len(wire.calls)=={"revoke":1,"lie":1,"budget":0,"low":1}.get(case,0)


def test_bad_pages():
    good=reply_ocr()
    assert parse_page(good,located=True)==[LINE,[[0,0,999,999]]]
    row=good["pages"][0]
    for change,why in [({"index":2},"错位"),({"finish_reason":"length"},"截断"),({"text":" "},"没有内容"),
                       ({"text":"<｜box｜>[[0,2,3,1400]]<｜/box｜>商品"},"坐标")]:
        with pytest.raises(CloudError,match=why):parse_page(good|{"pages":[row|change]})
    with pytest.raises(CloudError,match="重复"):parse_page(good|{"page_count":2,"pages":[row,row]})
    with pytest.raises(CloudError,match="服务"):parse_page({"error":dict(message="bad")})


def test_disabled_settings(window):
    d=RecognitionDialog(window)
    assert not any(b.isEnabled() for b in (d.key,d.probe,d.probe_ocr,d.reading,d.auto,d.submit))
    assert not window.recognition.reading_token
    d.reject()


def test_cancel_after_first(window,monkeypatch):
    w=window
    r=w.reader
    first,second=w.records[4].page_id,w.records[1].page_id
    entered,release=Event(),Event()
    original=reader.read
    def hold(rec,*a,**kw):
        if rec.page_id==second:
            entered.set()
            assert release.wait(30)
        return original(rec,*a,**kw)
    monkeypatch.setattr(reader,"read",hold)
    r.start([first,second])
    until(entered.is_set,30)
    try:
        assert w.records[4].items[0].quantity==2
        assert w.grab().save(str(out/"取消中.png"))
        click(r.stop)
    finally:release.set()
    d,=ready(r)
    assert d.pid==first and d.changed and "已取消" in w.lbl_status_left.text()
    log("cancel",dict(summary=w.lbl_status_left.text(),retained=w.records[4].items[0].quantity))
    click(r.undo)
    assert ready(r)[0].changed and not w.records[4].items


def test_local_candidates(app,tmp_path):
    from src.ui.recognition_smoke import synthetic
    from src.models import WaybillRecord
    from src.page_evidence import inspect
    from PIL import Image,ImageDraw,ImageFont
    from zipfile import ZipFile
    from src.ui.theme import apply_app_theme
    apply_app_theme(app)
    w=ui(tmp_path/"candidate")
    master=tmp_path/"template.xps"
    synthetic(master)
    results=[]
    try:
        for i,word in enumerate(["折叠伞","青禾百货商店","品牌专营水杯","收件人：旅行杯",111,"hold8","hold9"]):
            if i<4:
                path=tmp_path/f"candidate{i}.xps"
                im=Image.new("RGB",(600,146),"white")
                font=ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"),38)
                ImageDraw.Draw(im).text((22,30),word,"black",font)
                with ZipFile(master) as z,ZipFile(path,"w") as dst:
                    for entry in z.namelist():
                        dst.writestr(entry,goods_review.png_only(im) if entry.endswith(".png") else z.read(entry))
            else:path=lab/f"bitmap1/synthetic-{word}.xps"
            rec=WaybillRecord(page_index=1,tracking_no=f"YT0000010000{i:03d}",source_path=str(path),
                file_sha256=sha256(path.read_bytes()).hexdigest(),shop_name="演练",shop_platform="合成",product_issue="商品待补")
            page=inspect(rec)
            assert not page.crop or word=="hold9"
            w.history_db.record_received_batch([rec])
            w.table_model.append_records([rec])
            w.reader.start([rec.page_id])
            d,=ready(w.reader)
            assert not d.changed and not d.proposed and not w.records[-1].items
            expect={0:"折叠伞",4:"陶瓷杯",5:"茶杯",6:"纸杯"}
            assert (expect[i] in d.local_hint if i in expect else not d.local_hint),(word,d.local_hint)
            results.append(dict(sample=word,hint=d.local_hint,reason=d.reason,changed=d.changed))
            if i==4:
                click(w.reader.check)
                until(lambda:not w.side.busy,25)
                assert "陶瓷杯" in w.reader.explain.toPlainText()
                assert w.grab().save(str(out/"本机候选.png"))
                click(w.side.collapse)
        log("local-clue",results)
    finally:
        w.force_quit()
        app.processEvents()


def test_sort_picture_still_defaults_to_sort(app,tmp_path):
    assert not caption("商品优先顺序")
    w=ui(tmp_path/"sort")
    try:
        click(w.btn_proof)
        b=w.side.assistant
        click(b.practice)
        click(b.png)
        until(lambda:not b.job,45)
        assert not b.ref.get("reading") and b.line.text()=="按这个图先排"
        click(b.go)
        assert b.pending
        click(b.apply)
        assert b.rows()[0].items[0].name=="帆布袋"
        b.line.setText("只核对别修改")
        drop(b,samples/"数量有误.png")
        assert b.line.text()=="只核对别修改"
    finally:
        w.force_quit()
        app.processEvents()


def test_filtered_focus(window):
    w=window
    mid=w.records[4].page_id
    first=w.records[1].page_id
    select(w,1)
    select(w,4)
    w.reader.start([first,mid],reader.Query(fill=False))
    ready(w.reader)
    click(w.reader.detail)
    until(lambda:not w.side.busy,40)
    assert w.table_view.current_page_id()==w.side.pid==first
    click(w.reader.next)
    until(lambda:not w.side.busy,40)
    assert w.table_view.current_page_id()==w.side.pid==mid
    w.edt_search.setText("8101")
    w.flush_pending_search()
    wait(120)
    w.reader.open_page(1)
    until(lambda:not w.side.busy,40)
    assert w.side.pid==mid and not w.table_view.current_page_id()
    assert not w.side.fix.isVisible() and w.edt_search.text()=="8101"
    assert [r.page_id for r in w.records if r.selected]==[first,mid]
    assert w.grab().save(str(out/"筛选外原件.png"))
    w.edt_search.clear()
    w.flush_pending_search()
    until(lambda:not w.side.busy,35)
    wait(100)
    assert w.side.fix.isVisible() and w.table_view.current_page_id()==mid
    log("hidden-focus",dict(other_highlight=False,hidden_read_only=True,checked=2,filter="8101",restored=True))
