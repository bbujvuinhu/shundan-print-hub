"""No remote model. Intercept urllib at the configured gateway after constructing real HTTP requests."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from threading import Event
from copy import deepcopy
from time import perf_counter
import json,os
import pytest
from PySide6.QtCore import QMimeData,QUrl,QPointF,QPoint,Qt
from PySide6.QtGui import QDropEvent,QDragEnterEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from src import arrange as core, arrange_demo, intent, runtime, isolated_guard, book
from src.recognition_cloud import Gateway,Policy
from src.ui.accept091 import wait,until
from tests.test_queue015 import ui,click,desk
from tests.test_thermal_board import app

assert isolated_guard.active() and not runtime.formal()
out=Path(os.environ["ARC_EVIDENCE"])/"chat"
out.mkdir(exist_ok=True)
assert out.is_relative_to(Path(os.environ["V08ROOT"]))


def save(name,v):
    (out/f"{name}.json").write_text(json.dumps(v,ensure_ascii=False,indent=2,default=str),"utf8")


def drop(b,path):
    mime=QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    drag=QDragEnterEvent(QPoint(10,10),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
    QApplication.sendEvent(b,drag)
    assert drag.isAccepted()
    e=QDropEvent(QPointF(10,10),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
    QApplication.sendEvent(b,e)
    assert e.isAccepted()
    until(lambda:not b.job,50)
    assert b.ref,b.messages.toPlainText()


def send(b,text):
    b.line.setText(text)
    QTest.keyClick(b.line,Qt.Key_Return)
    until(lambda:not b.job,20)
    wait(35)


def order(b):
    return [(r.items[0].name,r.items[0].quantity) for r in b.rows()]


@pytest.fixture
def panel(app,tmp_path):
    w=ui(tmp_path/"sort")
    click(w.btn_proof)
    b=w.side.assistant
    click(b.practice)
    yield b
    w.force_quit()
    app.processEvents()


def test_offline_dialog_and_learning(panel,tmp_path):
    b=panel
    w=b.w
    arrange_demo.examples(tmp_path)
    original=order(b)
    drop(b,tmp_path/"顺序.csv")
    send(b,"按这个表先排，同款小件在前")
    assert b.pending and order(b)==original
    click(b.apply)
    first=order(b)
    assert first==[("浴巾",2),("帆布袋",2),("茶杯",1),("茶杯",3),("马克杯",1)]
    assert not b.ref
    send(b,"茶杯挪到最前面，别动其他的")
    second=order(b)
    assert second==[("茶杯",1),("茶杯",3),("浴巾",2),("帆布袋",2),("马克杯",1)]
    send(b,"怎么排的")
    assert "上次按 茶杯" in b.messages.toPlainText()
    click(b.undo)
    assert order(b)==first
    send(b,"茶杯最先，别动其他的")
    assert order(b)==second
    click(b.learn)
    assert b.train.isChecked()
    b.alias.setText("小杯=茶杯")
    click(b.record)
    assert "少件优先" in b.rule_text.toPlainText()
    rule=b.rule(b.rows())
    assert not any(r.tracking_no in json.dumps(rule) for r in w.records)
    assert not core.learned(w.shipping,("云集市","别家店"))
    assert not core.learned(w.shipping,("其他平台","晴川店"))
    b.show_panel()
    before=[r.page_id for r in b.rows()]
    click(b.practice)
    assert not set(before)&{r.page_id for r in b.rows()}
    fresh=order(b)
    send(b,"按我的习惯排")
    assert order(b)==second+[("收纳盒",1)]
    after=order(b)
    click(b.undo)
    assert order(b)==fresh
    send(b,"小杯挪最前")
    assert order(b)[0][0]=="茶杯"
    send(b,"按我的习惯排")
    pids=[r.page_id for r in w.records]
    w.force_quit()
    wait(70)
    w=ui(tmp_path/"sort")
    try:
        assert [r.page_id for r in w.records]==pids
        click(w.btn_proof)
        b=w.side.assistant
        b.scope.setCurrentIndex(b.scope.findData("练习 2"))
        assert b.rule(b.rows())==rule
        click(b.learn)
        click(b.disable)
        assert not b.rule(b.rows())["enabled"]
        click(b.forget)
        assert not b.rule(b.rows())
        click(b.restore)
        assert b.rule(b.rows()) and not b.rule(b.rows())["enabled"]
        click(b.restore)
        assert b.rule(b.rows())==rule
        save("learning",dict(original=original,by_file=first,adjust=second,rule=rule,unseen=fresh,applied=after,reopened=True))
    finally:w.force_quit()


@pytest.mark.parametrize("ext",["png","jpg","xlsx"])
def test_ocr_and_sheet(panel,tmp_path,ext):
    b=panel
    arrange_demo.examples(tmp_path)
    path=tmp_path/(("顺序" if ext=="xlsx" else "排单参考")+"."+ext)
    raw=path.read_bytes()
    p=tmp_path/(uuid4().hex+"."+ext)
    p.write_bytes(raw)
    drop(b,p)
    result=b.ref
    send(b,"按这张图表从上到下排")
    assert b.pending,b.messages.toPlainText()
    click(b.apply)
    now=order(b)
    if ext!="xlsx":
        assert result["engine"]=="rapidocr_pack" and len(result["text"])>=3
        assert [v[0] for v in now]==["帆布袋","茶杯","茶杯","浴巾","马克杯"],(result["text"],now)
    else:assert now[0][0]=="浴巾"
    save(ext,dict(engine=result.get("engine"),text=result["text"],new=now,file=p.name))


def test_scope_late_and_ambiguity(panel,tmp_path):
    b=panel
    w=b.w
    original=[r.page_id for r in w.records]
    send(b,"只排我勾选的，茶杯放最前")
    assert "先勾选" in b.messages.toPlainText() and original==[r.page_id for r in w.records]
    send(b,"尾号8101排前")
    assert "唯一" in b.messages.toPlainText() and original==[r.page_id for r in w.records]
    for i in (0,1,3):w.table_model.set_record_selected(original[i],True)
    send(b,"只排我勾选的，茶杯挪到最前面")
    assert [r.page_id for r in w.records]==[original[i] for i in (1,3,2,0,4)]
    wave=arrange_demo.batch(w)
    ids=[r.page_id for r in w.records]
    send(b,"改成帆布袋最前面")
    assert [r.page_id for r in w.records][5:]==ids[5:]
    w.table_model.set_page_ids_selected(original,False)
    b.options("")
    b.reset()
    send(b,"只排本批的茶杯优先")
    assert "多个批次" in b.messages.toPlainText()
    send(b,wave)
    assert order(b)[0][0]=="茶杯"
    before=core.stamp(b.rows())
    with w.history_db.batch_transaction() as c:
        c.execute("INSERT INTO dispatch_lock VALUES('locked','batch',?,1)",(before[0][0],))
    assert not any(r.page_id==before[0][0] for r in b.rows())
    w.nav_btn_ledger.click()
    w.book.demo.click()
    click(w.nav_btn_workbench)
    send(b,"今天哪些单还没发")
    assert "首打待发 3 包" in b.messages.toPlainText()
    send(b,"那昨天呢")
    assert "首打待发 0 包" in b.messages.toPlainText()
    save("scope",b.messages.toPlainText())


def test_conflicts_and_tracking(panel,tmp_path):
    b=panel
    rows=b.rows()
    r=deepcopy(rows[0])
    r.items[0].specification="白色"
    r.items[0].sku="BD02"
    with pytest.raises(ValueError,match="同名"):core.plan(rows+[r],"帆布袋最先",None,{})
    table=tmp_path/"demo.csv"
    table.write_text("运单号,顺序,无关列\n"+rows[3].tracking_no+",1,private\n"+rows[0].tracking_no+",2,x","utf8")
    ref=core.file_data(table,Event())
    plan=core.plan(rows,"按表",ref,{})[0]
    assert plan==[rows[i] for i in (3,0,1,2,4)]
    assert "private" not in repr(ref)
    table.write_text("单号,顺序\n=cmd,1","utf8")
    with pytest.raises(ValueError):core.file_data(table,Event())


class Transport:
    def __init__(self):
        self.requests=[]
        self.answer=dict(op="move",order=[1],level="")
        self.finish="stop"
        self.before_read=None
        self.error=False

    def open(self,req,timeout):
        assert req.get_method()=="POST" and req.full_url=="https://api.deepseek.com/chat/completions"
        assert req.get_header("Authorization")=="Bearer placeholder-demo-key"
        assert 0<timeout<=20
        data=json.loads(req.data)
        self.requests.append(data)
        assert data["response_format"]=={"type":"json_object"} and data["stream"] is False
        if self.error:raise TimeoutError()
        content=json.dumps(self.answer) if isinstance(self.answer,dict) else self.answer
        self.data=json.dumps(dict(id=uuid4().hex,usage=dict(prompt_tokens=360,completion_tokens=70),
                     choices=[dict(finish_reason=self.finish,message=dict(content=content))])).encode()
        return self

    def __enter__(self):return self
    def __exit__(self,*a):pass
    status=200

    def read1(self,n):
        if self.before_read:
            self.before_read()
            self.before_read=None
        chunk,self.data=self.data[:n],self.data[n:]
        return chunk


def test_http_ui_and_history(panel,monkeypatch,tmp_path):
    b=panel
    w=b.w
    api=w.recognition
    t=Transport()
    monkeypatch.setattr(api,"_opener",t)
    send(b,"茶杯最先")
    assert not t.requests
    click(b.undo)
    monkeypatch.setattr(runtime,"formal",lambda:True)
    click(b.settings)
    b.key.setText("placeholder-demo-key")
    b.authorize.setChecked(True)
    t.answer=dict(op="why",order=[],level="")
    click(b.test)
    until(lambda:not b.job)
    assert "连接通过" in b.status.text(),b.status.text()
    b.configure(False)
    t.answer=dict(op="move",order=[2],level="")
    send(b,"师傅那边浴室用品等着用，能把那款大浴巾排在头里吗")
    assert b.pending and order(b)[0][0]=="帆布袋",b.messages.toPlainText()
    click(b.apply)
    assert order(b)[0][0]=="浴巾"
    t.answer=dict(op="move",order=[2],level="少件优先")
    send(b,"还是喝茶那套更着急，按刚才的范围先处理它，件数少的先来")
    assert b.pending,b.messages.toPlainText()
    click(b.apply)
    assert order(b)[0]==("茶杯",1)
    context=json.loads(t.requests[-1]["messages"][1]["content"])
    assert context["上次"]["顺序"][0]=="浴巾" and context["上次"]["张数"]==5
    assert not any(r.tracking_no in str(t.requests) or r.shop_name in str(t.requests) for r in w.records)
    t.answer=dict(op="pending",order=[],level="")
    send(b,"还有多少包裹等着交给快递员")
    assert "首打待发 0 包" in b.messages.toPlainText()
    t.answer=dict(op="move",order=[2],level="")
    click(b.settings)
    b.model.setCurrentIndex(1)
    b.mode.setCurrentIndex(1)
    b.configure(False)
    send(b,"原来第二位的款改成最前")
    assert t.requests[-1]["thinking"]["type"]=="enabled" and t.requests[-1]["model"]=="deepseek-v4-pro"
    click(b.settings)
    b.authorize.setChecked(False)
    b.configure(False)
    assert not b.pending and not b.granted
    count=len(t.requests)
    send(b,"茶杯最先")
    assert len(t.requests)==count
    assert b"placeholder-demo-key" not in api.meter.path.read_bytes()
    save("wire",dict(requests=t.requests,meter=api.meter.tokens(),real_network=False))


@pytest.mark.parametrize("scenario",["empty","truncated","injected","bad-id","over-limit","revoked","timeout","no-key","private","image"])
def test_transport_rules(panel,tmp_path,monkeypatch,scenario):
    b=panel
    api=Gateway(tmp_path/"meter.sqlite")
    api.set_key("placeholder-demo-key")
    t=Transport()
    api._opener=t
    cancel=Event()
    monkeypatch.setattr(runtime,"formal",lambda:True)
    text="把白釉那款放前面"
    ref=None
    if scenario=="image":
        arrange_demo.examples(tmp_path)
        ref=core.file_data(tmp_path/"排单参考.png",cancel)
        text="按图中顺序排"
        t.answer=dict(op="move",order=[0,1,2],level="")
    if scenario=="empty":t.answer="   "
    if scenario=="truncated":t.finish="length"
    if scenario=="injected":t.answer=dict(op="print",order=[],level="",code="execute")
    if scenario=="bad-id":t.answer["order"]=[999]
    if scenario=="over-limit":api.meter.save(Policy(cents=0))
    if scenario=="revoked":t.before_read=cancel.set
    if scenario=="timeout":t.error=True
    if scenario=="no-key":api.set_key("")
    if scenario=="private":text="收件地址在某街道，电话13800000000"
    def run():return intent.interpret(api,api.generation,cancel,"deepseek-flash",False,text,b.rows(),"",ref,bool(ref))
    if scenario=="image":
        assert run()["order"]==[0,1,2]
        req=t.requests[0]
        segment=req["messages"][1]["content"][1]
        assert segment["type"]=="image_url" and segment["image_url"]["url"].startswith("data:image/png;base64,")
        segment["image_url"]["url"]=segment["image_url"]["url"][:32]+"…"
        save("vision",req)
    else:
        with pytest.raises(ValueError):run()
        assert len(t.requests)==(0 if scenario in ("no-key","over-limit","private") else 1)
    assert not b.w.history_db.list_print_batches()
