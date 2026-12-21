"""Protected synthetic GUI regression. Use tests/run_isolated081.py."""
from copy import deepcopy
from hashlib import sha256
import json,os
from pathlib import Path
from threading import Event
from time import monotonic
from zipfile import ZipFile
import pytest
from PySide6.QtCore import Qt,QPoint,QTimer
from tests.test_queue015 import ui,click,select,wait,until
from tests.test_thermal_board import app
from tests.test_reading017 import window,ready
from src import reader,review_edit,isolated_guard,runtime,reading_memory as memory
from src.models import WaybillRecord,ProductItem,make_page_id
from src.mdparse import parse_product_items
from src.ui.table_model import COL_AI,COL_TRACKING,COL_STATUS,COL_PRODUCTS,ROLE_PAGE_ID
from src.ui.theme import apply_app_theme

assert isolated_guard.active() and not runtime.formal()
out=Path(os.environ["V08ROOT"])/"check"

def shot(w,name):
    wait(35)
    assert w.grab().save(str(out/(name+".png")))

def cell(w,pid,col=COL_AI):
    i=w.proxy_model.proxy_row_for_page_id(pid)
    index=w.proxy_model.index(i,col)
    assert index.data(ROLE_PAGE_ID)==pid
    return index.data()

def seed(w,n,qty=3,shop="栖川店",text="",existing=False):
    tracking=f"YT0000812{n:06d}"
    title=text or f"商品名称：茶杯（白）×{qty}件"
    xml=('<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
        f'<Glyphs OriginX="10" OriginY="60" FontRenderingEmSize="11" UnicodeString="{tracking}"/>'
        f'<Glyphs OriginX="10" OriginY="300" FontRenderingEmSize="11" UnicodeString="{title}"/></FixedPage>')
    path=w.dirs["inbox"]/f"demo{n}.xps"
    if text:
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFont
        im=Image.new("RGB",(620,116),"white")
        font=ImageFont.truetype(os.path.join(os.environ["SystemRoot"],"Fonts","msyh.ttc"),27)
        ImageDraw.Draw(im).multiline_text((12,13),text.replace(" ","\n",1),font=font,fill="black")
        png=BytesIO()
        im.save(png,"PNG")
        with ZipFile("assets/drill/4.xps") as src, ZipFile(path,"w") as z:
            for part in src.namelist():
                data=src.read(part)
                if part.endswith(".fpage"):
                    data=data.decode().replace("YT0000000003076",tracking).replace("店铺：栖川店","店铺：").encode()
                if part.endswith("goods.png"):data=png.getvalue()
                z.writestr(part,data)
    else:
        with ZipFile(path,"w") as z:z.writestr("Documents/1/Pages/1.fpage",xml)
    h=sha256(path.read_bytes()).hexdigest()
    items=parse_product_items([title])[0] if existing else []
    x=WaybillRecord(seq=len(w.records)+1,orig_order=len(w.records)+1,source_file=path.name,
        source_path=str(path),page_index=1,page=1,source_hash=h,file_sha256=h,page_id=make_page_id(h,0),
        tracking_no=tracking,carrier="圆通",items=items,product_info=title if existing else "",
        shop_name=shop,shop_platform="云集市",label_wave=f"批次{n}",selected=False)
    w.history_db.record_received_batch([x])
    w.table_model.append_records([x])
    return x.page_id

def read(w,pid):
    w.reader.start([pid])
    assert "正在识别" in cell(w,pid)
    x,=ready(w.reader)
    print(pid,w.lbl_status_left.text(),x.reason,x.method)
    return x

def detail(w):
    click(w.reader.detail)
    until(lambda:not w.side.busy,35)
    assert w.reader.box.isVisible()
    return w.reader.explain.toPlainText()

def prefs(w):
    with w.history_db.batch_transaction(read_only=True) as c:
        return [list(r) for r in c.execute("SELECT k,v FROM read_preference WHERE k GLOB ?",(memory.PREFIX+"*",))]

def test_fast_read_and_empty_scope(window):
    w=window
    pid=w.records[1].page_id
    select(w,1)
    click(w.btn_proof)
    a=w.side.assistant
    beats=[]
    t=QTimer(w)
    t.timeout.connect(lambda:beats.append(monotonic()))
    t.start(20)
    start=monotonic()
    d=read(w,pid)
    t.stop()
    assert not d.changed and len(beats)>7 and monotonic()-start>=.55 and not prefs(w)
    assert cell(w,pid)=="识别完成 · 沿用记录"
    assert "马克杯" in a.messages.toPlainText() and "未改" in a.messages.toPlainText()
    assert w.table_view.current_page_id()==pid
    shot(w,"已有结果与助手")
    a.line.setText("只看没认出的")
    click(a.go)
    assert "没有待识别" in a.messages.toPlainText() and not w.reader.job
    assert "请先勾选" not in a.messages.toPlainText()
    assert "没有待识别" in w.lbl_status_left.text() and cell(w,pid)=="识别完成 · 沿用记录"
    shot(w,"筛空无待识别")

@pytest.mark.parametrize("n,title,expected",[
    (11,"演示笔袋白色系列 黑色(单件),20/45 【1件】 801",("黑色","单件","20/45")),
    (12,"演示款背包 蓝色-套装,22/55AB 【1件】",("蓝色-套装","22/55AB"))])
def test_no_shop(app,tmp_path,n,title,expected):
    apply_app_theme(app)
    w=ui(tmp_path/"anonymous")
    try:
        pid=seed(w,n,shop="",text=title,existing=True)
        prior=deepcopy(w.records[0].items)
        assert prior[0].quantity==1
        select(w,0)
        click(w.btn_proof)
        a=w.side.assistant
        a.line.setText("商品名、颜色、尺码和数量")
        click(a.go)
        d,=ready(w.reader)
        reply=a.messages.toPlainText()
        print(reply)
        assert "原记录" in reply and all(t in reply for t in expected) and "801 件" not in reply
        assert not d.changed and w.records[0].items==prior and cell(w,pid)=="识别完成 · 仅查看"
        shot(w,f"匿名原记录{n}")
        assert title in detail(w) and w.side.view.scene().items()
        w.side.view.fit()
        w.side.view.zoom(2.0)
        w.side.view.centerOn(w.side.view.sceneRect().width()/2,w.side.view.sceneRect().height()*.63)
        shot(w,f"匿名原件{n}")
        assert not w.reader.remember.isVisible()
        click(w.side.fix)
        spec="黑色 单件 20/45" if n==11 else "蓝色-套装 22/55AB"
        w.side.inputs[0].setText("演示笔袋白色系列" if n==11 else "演示款背包")
        w.side.inputs[1].setText(spec)
        click(w.side.save)
        assert w.records[0].items[0].specification==spec,w.side.message.text()
        assert title in w.reader.explain.toPlainText() and "人工更正" in w.reader.explain.toPlainText()
        assert not prefs(w) and "已更正" in cell(w,pid)
        assert w.reader.explain.toPlainText().count(title)==1
        shot(w,f"匿名更正{n}")
    finally:w.force_quit()

def test_learning_default_off_restart_and_undo(app,tmp_path):
    apply_app_theme(app)
    path=tmp_path/"preference"
    for expected in (True,False):
        w=ui(path)
        try:
            click(w.btn_proof)
            a=w.side.assistant
            click(a.learn)
            assert a.train.isChecked()==expected and not a.authorize.isChecked() and not a.granted
            assert not w.recognition.reading_token and not w.recognition.key()
            shot(w,"初始学习" if expected else "关闭重启")
            if not expected:
                click(w.side.collapse)
                pid=seed(w,41)
                assert read(w,pid).changed
                detail(w)
                assert not w.reader.remember.isVisible()
                click(w.side.fix)
                w.side.inputs[0].setText("水杯")
                click(w.side.save)
                assert not prefs(w)
                click(w.side.collapse)
                click(w.btn_proof)
                click(a.learn)
            click(a.train,QPoint(9,a.train.height()//2))
            assert a.train.isChecked()!=expected
        finally:w.force_quit()
    w=ui(path)
    try:
        pid=seed(w,42)
        assert read(w,pid).changed and not prefs(w)
        detail(w)
        click(w.reader.remember)
        assert len(prefs(w))==1 and "确认" in w.reader.explain.toPlainText()
        click(w.side.collapse)
        click(w.reader.undo)
        assert ready(w.reader)[0].changed and not prefs(w)
        assert not w.table_model.get_record(pid).items and cell(w,pid)=="—"
    finally:w.force_quit()

def test_correction_next_batch_and_revoke(app,tmp_path):
    apply_app_theme(app)
    path=tmp_path/"reuse"
    w=ui(path)
    try:
        pid=seed(w,51,2)
        assert read(w,pid).changed
        detail(w)
        for word in ("白瓷杯","白茶杯"):
            click(w.side.fix)
            w.side.inputs[0].setText(word)
            click(w.side.save)
            assert w.records[0].items[0].name==word,w.side.message.text()
            assert len(prefs(w))==1
        assert w.reader.remember.text()=="撤回记忆"
        data=json.loads(prefs(w)[0][1])
        assert data["from"]==["茶杯","白"] and data["to"]==["白茶杯","白"]
        assert set(data)=={"revision","from","to"}
        assert w.records[0].tracking_no not in str(prefs(w))
        shot(w,"更正链")
    finally:w.force_quit()
    w=ui(path)
    try:
        click(w.btn_proof)
        a=w.side.assistant
        click(a.learn)
        click(a.train,QPoint(9,a.train.height()//2))
        paused=seed(w,50,9)
        assert not read(w,paused).memory and w.records[-1].items[0].name=="茶杯"
        click(a.train,QPoint(9,a.train.height()//2))
        click(w.side.collapse)
        for n,shop in enumerate(("甲店","","未知店铺","栖川店"),52):
            new=seed(w,n,7,shop)
            result=read(w,new)
            item=w.table_model.get_record(new).items[0]
            expect=shop=="栖川店"
            assert bool(result.memory)==expect and result.changed
            assert item.quantity==7 and item.name==("白茶杯" if expect else "茶杯")
        assert "本店记忆" in cell(w,new) and "7 件" in w.lbl_status_left.text()
        assert "人工改为" in detail(w)
        shot(w,"跨批重开复用")
        click(w.reader.remember)
        assert not prefs(w) and "此记忆已撤回" in w.reader.explain.toPlainText()
        assert "此记忆已撤回" in detail(w)
        other=seed(w,57,6)
        assert not read(w,other).memory and w.records[-1].items[0].name=="茶杯"
    finally:w.force_quit()

@pytest.mark.parametrize("case",["cancel","worker","stale","removed","conflict","single","mismatch","missing","submit"])
def test_late_and_failure(window,case,monkeypatch):
    w=window
    r=w.reader
    pid=w.records[4].page_id
    other=w.records[1].page_id
    select(w,1)
    click(w.btn_proof)
    a=w.side.assistant
    if case=="missing":Path(w.records[4].source_path).unlink()
    def fail(*args,**kwargs):raise RuntimeError("synthetic worker failed")
    if case=="submit":monkeypatch.setattr(w.async_jobs,"submit_dispatch",fail)
    real=reader.read
    begin,end=Event(),Event()
    def hold(*args,**kw):
        d=real(*args,**kw)
        begin.set()
        assert end.wait(35)
        if case=="worker":fail()
        if case=="conflict":d.reject("商品不一致")
        if case=="mismatch":d.pid=other
        return d
    monkeypatch.setattr(reader,"read",hold)
    r.start([pid])
    if case!="submit":
        until(begin.is_set,30)
        try:
            old=r.job
            r.start([pid])
            assert r.job==old and "正在识别" in cell(w,pid)
            r.done("stale","dispatch",[])
            r.failed("stale","dispatch","bad")
            if case=="cancel":click(r.stop)
            if case=="stale":
                w.records[4].items=[ProductItem(name="手填",quantity=9)]
                w.records[4].manual_verified=True
            if case=="removed":w.table_model.set_records([x for x in w.records if x.page_id!=pid])
            if case=="single":
                w.table_model.reorder_records(list(reversed(w.records)))
                w.table_view.select_page_id(other)
        finally:end.set()
    ready(r)
    assert not r.claims and cell(w,other)=="—" and not prefs(w)
    assert [x.page_id for x in w.records if x.selected]==[other]
    msg=w.lbl_status_left.text()
    print(case,msg)
    assert msg in a.messages.toPlainText()
    if case=="single":
        assert "识别完成" in msg and "识别完成" in cell(w,pid)
        assert "茶杯" in cell(w,pid,COL_PRODUCTS) and cell(w,pid,COL_STATUS)=="待打印"
        assert w.table_view.current_page_id()==other
    else:
        assert "识别完成" not in msg and "补齐" not in msg
        if case!="removed":assert "识别完成" not in cell(w,pid) and "正在" not in cell(w,pid)
        if case=="stale":assert w.table_model.get_record(pid).items[0].name=="手填"
    shot(w,"反馈-"+case)


def test_confirmed_memory_conflict_and_version(app,tmp_path):
    apply_app_theme(app)
    w=ui(tmp_path/"conflicting")
    try:
        first=seed(w,60,2)
        second=seed(w,61,4)
        assert read(w,first).changed and read(w,second).changed
        for pid,name in ((first,"白茶杯"),(second,"白瓷杯")):
            w.side.original(pid)
            until(lambda:not w.side.busy,30)
            click(w.side.fix)
            w.side.inputs[0].setText(name)
            click(w.side.save)
            click(w.side.collapse)
        assert len(prefs(w))==2
        new=seed(w,62,7)
        d=read(w,new)
        assert "冲突" in d.reason and not d.changed and not w.records[-1].items
        assert "有冲突" in cell(w,new)
        with w.history_db.batch_transaction() as c:
            memory.forget(c,second)
        # Revoke the only rule while the result is waiting at the GUI write fence.
        w.reader.start([new])
        until(lambda:len(w.reader.job)==32,5)
        with w.history_db.batch_transaction() as c:
            memory.forget(c,first)
        result,=ready(w.reader)
        assert result.skipped and not result.changed and not w.records[-1].items
        assert not prefs(w)
        assert read(w,new).changed and w.records[-1].items[0].name=="茶杯"
    finally:w.force_quit()


def test_compact_restore(app,tmp_path):
    from src.ui.table_model import COL_REMARK
    from src.config import load_table_column_config
    apply_app_theme(app)
    w=ui(tmp_path/"layout")
    try:
        w.resize(1092,540)
        seed(w,70)
        wait(100)
        v=w.table_view
        before=v.export_column_config()
        click(w.btn_proof)
        wait(120)
        assert v.isColumnHidden(COL_REMARK)
        for col in (COL_TRACKING,COL_AI,COL_STATUS,COL_PRODUCTS):
            assert not v.isColumnHidden(col)
            assert v.columnViewportPosition(col)+v.columnWidth(col)<=v.viewport().width()
        v.setColumnWidth(COL_AI,77)
        v._on_header_column_resized(COL_AI,77)
        after=load_table_column_config(w.settings_path)
        assert after.hidden==before.hidden and after.widths[COL_AI]==77
        click(w.side.collapse)
        assert not v.isColumnHidden(COL_REMARK) and v.columnWidth(COL_AI)==77
    finally:w.force_quit()
