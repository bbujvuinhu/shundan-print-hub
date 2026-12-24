"""全链路隔离测试。只把 bytes 注入接受完成的连接，不调用 start、不访问设备。"""
from io import BytesIO
import sys
import threading
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from copy import deepcopy
from unittest.mock import Mock
import pytest
from PySide6.QtCore import QTimer, QPoint, Qt
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from src import isolated_guard, runtime, batch_printer as output
from src.ui.main_window import MainWindow
from src.ui.intake import source_status
from src.ui.accept091 import wait, until
from src.ui.dialogs import BatchPrintConfirmDialog
from src.printer_manager import LocalTcpPrintReceiver, VirtualPrinterStatus
from src.print_settings import PrinterPrintSettings
from src.mdparse import parse_file
from src.dispatch import DEFAULT
from src.history_db import compute_file_sha256

assert isolated_guard.active() and sys._shundan_guard
SAMPLE=Path("assets/drill")


class Memory:
    def __init__(self,data):
        self.reader=BytesIO(data)
    def settimeout(self,_):pass
    def close(self):self.reader.close()
    def recv(self,n):return self.reader.read(min(n,17083))


def data(n, changes=()):
    b=(SAMPLE/f"{n}.xps").read_bytes()
    if not changes:return b
    out=BytesIO()
    with ZipFile(BytesIO(b)) as src, ZipFile(out,"w",ZIP_DEFLATED) as dest:
        for name in src.namelist():
            part=src.read(name)
            if name.endswith(".fpage"):
                for a,x in changes:
                    part=part.replace(a.encode(),x.encode())
            dest.writestr(name,part)
    return out.getvalue()


def deliver(w,n,changes=()):
    assert LocalTcpPrintReceiver.start.__name__=="forbidden"
    w._tcp_receiver._handle_client(Memory(data(n,changes)),("memory",0),n)


def idle(w):
    h=w.home
    until(lambda:not w.intake.busy and not h.projection and not h.dirty and not h.print_job)
    assert not w.intake.error,w.intake.error


def pick_current(h):
    """主动点接收详情的「全选当前」，核对本页顺序，不能替等待或收件做选择。"""
    expected=[r.pid for r in h.queue.lines]
    assert expected and h.pick.isVisible() and h.pick.isEnabled()
    assert h.pick.text()=="全选当前"
    QTest.mouseClick(h.pick,Qt.MouseButton.LeftButton)
    assert [r.pid for r in h.selected()]==expected


def check_preview_then_cancel(h,monkeypatch,expected):
    """核对预览表、锁定原页和放行范围。空选时不应打开对话框。"""
    captured=[]
    def cancel(d):
        table=d.preview_table
        assert [table.item(i,2).text() for i in range(table.rowCount())]==[r.tracking for r in expected]
        assert [r.page_id for r in d._locked_records]==[r.pid for r in expected]
        if d._shipping_ids:
            assert not d.btn_confirm.isEnabled() and not d.get_confirmed_records()
            d.chk_authorize_risk.click()
        assert d.btn_confirm.isEnabled()
        assert [r.page_id for r in d.get_confirmed_records()]==[r.pid for r in expected]
        captured.append(True)
        return d.DialogCode.Rejected
    with monkeypatch.context() as patch:
        patch.setattr(BatchPrintConfirmDialog,"exec",cancel)
        assert h.cta.isEnabled()==bool(expected)
        h.preview()
    assert len(captured)==int(bool(expected))
    assert [r.pid for r in h.selected()]==[r.pid for r in expected]
    assert not h.print_job and not h.host.history_db.list_print_batches()


def create(base):
    assert runtime.formal() and isolated_guard.active()
    w=MainWindow(base,enable_harvester=False,enable_tray=False,auto_check_devices=False,
                 read_autostart=False,auto_prompt_unknown=False)
    w.resize(1092,540)
    w._apply_printer_list(["隔离输出"])
    w._preflight_physical_printer=lambda p:p=="隔离输出"
    w.start_workbench()
    idle(w)
    return w


@pytest.fixture
def win(formal_session,tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    def blocked(*a,**kw):
        raise AssertionError("未设置设备前截获")
    for name in ("print_xps_bytes","print_xps_via_gdi","print_raw_bytes","verify_spool_jobs_completion"):
        monkeypatch.setattr(output,name,blocked)
    w=create(tmp_path/"trial")
    yield w
    w.force_quit()
    app.processEvents()


def test_live_states(win):
    w=win
    assert not source_status(w)[1]
    receiver=w._tcp_receiver
    receiver.is_listening=True
    assert not source_status(w)[1]
    status=VirtualPrinterStatus(True,True,True,"local",None,"",state="tcp_ready",tcp_port_ok=True,listener_alive=True)
    w._apply_virtual_status(status)
    assert source_status(w)[1]
    receiver.is_listening=False
    assert not source_status(w)[1]
    assert w._received_job_count==0


def test_memory_tcp_dedup_same_name_partial_and_replay(win):
    w=win
    deliver(w,1)
    deliver(w,1)
    dest=w.dirs["inbox"]/"spl_20261101_120000_001.xps"
    dest.write_bytes(data(2)[:300])
    w._harvester_bridge.job_arrived.emit(str(dest),"货单","补收")
    until(lambda:w.intake.waiting and len(w.records)==4)
    dest.write_bytes(data(2))
    idle(w)
    assert len(w.records)==5 and w._received_job_count==2
    assert not w.home.selected()
    pick_current(w.home)
    orig=w.records[-1]
    dest.write_bytes(data(3))
    w._harvester_bridge.job_arrived.emit(str(dest),"换件","补收")
    idle(w)
    assert compute_file_sha256(orig.source_path)==orig.file_sha256
    assert len(w.records)==6 and len(w.home.selected())==5
    pick_current(w.home)
    assert len(w.records)==6 and len(w.home.selected())==6 and sum(bool(r.issue) for r in w.home.selected())==1
    assert all(not r.issue or r.tail=="3076" for r in w.home.lines)
    q=w.home.queue
    w.home.sort()
    q.focus(1)
    QTest.keyClick(q,Qt.Key.Key_Up,Qt.KeyboardModifier.AltModifier)
    idle(w)
    expected=[r.page_id for r in w.records]
    base=w.base_dir
    w.force_quit()
    # 模拟接收文件已原子落盘，回调前中断。
    (base/"inbox/tcp_20261208_123456_001.xps").write_bytes(data(3,[("3078","3101")]))
    x=create(base)
    try:
        assert len(x.records)==7 and [r.page_id for r in x.records[:-1]]==expected
        assert not x.home.selected() and not x.home.cta.isEnabled()
        assert x._received_job_count==1
        deliver(x,3)
        idle(x)
        assert len(x.records)==7 and not x.home.selected()
        with x.history_db.batch_transaction() as con:
            assert con.execute("SELECT count(*) FROM waybill_history").fetchone()[0]==7
    finally:
        x.force_quit()


def test_sort_drag_undo_filter_new_delivery(win):
    w=win
    h=w.home
    deliver(w,1)
    idle(w)
    pick_current(h)
    q=h.queue
    q.focus(1)
    h.toggle()
    pid=q.current
    h.sort()
    h.search.setText("帆布袋")
    h.search.setFocus()
    deliver(w,3)
    idle(w)
    assert q.current==pid and q.current in q.omitted and h.search.text()=="帆布袋"
    assert len(q.lines)==2 and h.search.hasFocus()
    h.search.clear()
    h.restore()
    assert [r.tail for r in q.lines]==["3062","3067","3073","3075","3078"]
    idle(w)
    w._prefs["reduce_motion"]=True
    first=QPoint(352,30)
    last=first+QPoint(0,120)
    QTest.mousePress(q.viewport(),Qt.MouseButton.LeftButton,pos=first)
    QTest.mouseMove(q.viewport(),last)
    QTest.mouseRelease(q.viewport(),Qt.MouseButton.LeftButton,pos=last)
    assert q.lines[2].tail=="3062" and not q.moving
    assert len(h.selected())==3 and q.lines[-1].pid in q.omitted


def confirmation(monkeypatch,before=lambda:None):
    def accept(d):
        if d._shipping_ids:
            assert not d.btn_confirm.isEnabled() and not d.get_confirmed_records()
            d.chk_authorize_risk.click()
        before()
        assert d.btn_confirm.isEnabled()
        return d.DialogCode.Accepted
    monkeypatch.setattr(BatchPrintConfirmDialog,"exec",accept)


def test_preview_late_arrival_cancel_while_printing(win,monkeypatch,tmp_path):
    w=win
    h=w.home
    deliver(w,1)
    idle(w)
    pick_current(h)
    h.sort()
    idle(w)
    ids=[r.pid for r in h.selected()]
    monkeypatch.setattr(BatchPrintConfirmDialog,"exec",lambda dlg:dlg.DialogCode.Rejected)
    h.preview()
    assert not h.print_job and not w.history_db.list_print_batches()
    pending=threading.Event()
    accepted=[]
    def submit(payload,printer,**kw):
        accepted.append(payload)
        assert pending.wait(10)
        return dict(ok=True,job_id=21)
    monkeypatch.setattr(output,"print_xps_bytes",submit)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=True,state="verified"))
    def during():
        deliver(w,3)
        idle(w)
        h.move(0,1)
    confirmation(monkeypatch,during)
    h.preview()
    try:
        until(lambda:bool(accepted))
        deliver(w,3,[("3078","3102")])
        until(lambda:len(w.records)==6 and not h.projection and not h.dirty)
        remaining=[r.page_id for r in w.records if r.page_id not in ids]
        assert len(remaining)==len(set(remaining))==2
        assert [r.pid for r in h.lines]==remaining and not any(r.issue for r in h.lines)
        h.preview()
        assert len(accepted)==1
    finally:
        pending.set()
    idle(w)
    assert len(w.records)==len(h.lines)==len(h.queue.lines)==2
    assert [r.page_id for r in w.records]==[r.pid for r in h.lines]==[r.pid for r in h.queue.lines]==remaining
    assert [r.tail for r in h.queue.lines]==["3078","3102"]
    assert not h.selected() and not any(r.selected for r in w.records)
    batch=w.history_db.list_print_batches()[0]["batch_id"]
    assert w.history_db.get_print_batch(batch)["locked_page_ids"]==ids
    path=tmp_path/"output.xps"
    path.write_bytes(accepted[0])
    assert [r.tracking_no[-4:] for r in parse_file(path)]==["3075","3067","3062","3073"]
    assert not w.shipping.batches()


def test_preview_ocr_revision_requires_review(win,monkeypatch):
    w=win
    deliver(w,1)
    idle(w)
    pick_current(w.home)
    submit=Mock()
    monkeypatch.setattr(output,"print_xps_bytes",submit)
    def change():
        r=deepcopy(w.records[0])
        r.product_issue="图片补读内容变化"
        w.history_db.upsert_page(r,sort_order=1)
        w._on_async_ocr_backfill_page_ready("memory",r.page_id,r)
    confirmation(monkeypatch,change)
    w.home.preview()
    idle(w)
    assert not submit.called and not w.history_db.list_print_batches()


@pytest.mark.parametrize("status",["failed","unknown","unverified"])
def test_no_silent_retry(win,monkeypatch,status):
    w=win
    deliver(w,3)
    idle(w)
    pick_current(w.home)
    printer=Mock(return_value=dict(ok=status=="unverified",job_id=15 if status=="unverified" else None,
                                  unknown=status=="unknown",error="timeout"))
    fallback=Mock(return_value=dict(ok=False,error="offline"))
    monkeypatch.setattr(output,"print_xps_bytes",printer)
    monkeypatch.setattr(output,"print_xps_via_gdi",fallback)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *args,**kwargs:dict(ok=False,detail="unknown"))
    confirmation(monkeypatch)
    w.home.preview()
    idle(w)
    assert printer.call_count==1 and fallback.call_count==(status=="failed")
    assert w.records[0].batch_state==("failed" if status=="failed" else "unknown")
    assert not w.home.selected()
    assert len(w.history_db.list_print_batches())==1


@pytest.mark.parametrize("order_first",[True,False])
def test_two_import_orders_and_lock(win,order_first):
    w=win
    def table():
        rows=[dict(tracking="YT0000000003076",order="00012",platform="淘宝",shop="北岸店",product="手套",
                   spec="藏青",sku="S001",qty="2",location="B03",wave="早班",carrier="圆通")]
        assert w.shipping.ingest(rows)==1
        assert w.shipping.ingest(rows)==0
        for r in w.shipping.reconcile(w.records):
            w.table_model.update_record_in_place(r)
        w.home.schedule()
    if order_first:table()
    deliver(w,2)
    idle(w)
    if not order_first:
        assert w.home.lines[0].issue
        table()
        idle(w)
    line=w.home.lines[0]
    assert not line.issue and line.quantity==2 and not line.location,line
    ps=w.shipping.pending(w.records)
    w.shipping.confirm("已锁批",ps,DEFAULT)
    deliver(w,1)
    idle(w)
    assert w.home.batch.count()==2 and not w.home.selected()
    pick_current(w.home)
    assert len(w.home.selected())==4 and not any(r.locked for r in w.home.selected())
    w.home.batch.setCurrentIndex(next(i for i in range(2) if "锁序" in w.home.batch.itemText(i)))
    assert not w.home.selected() and not w.home.cta.isEnabled()
    pick_current(w.home)
    assert len(w.home.selected())==1 and w.home.selected()[0].locked and not w.home.order.isEnabled()


def test_different_content_same_number_not_lost(win):
    w=win
    deliver(w,3)
    deliver(w,3,[("A01","C01")])
    idle(w)
    assert len(w.records)==2 and w.records[0].page_id!=w.records[1].page_id
    assert w.records[1].is_duplicate and not w.home.selected()


def test_gdi_two_copies_and_raw_restore(win,monkeypatch,tmp_path):
    w=win
    deliver(w,3)
    idle(w)
    pick_current(w.home)
    gdi=Mock(return_value=dict(ok=True,job_id=11))
    monkeypatch.setattr(output,"print_xps_via_gdi",gdi)
    monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *args,**kwargs:dict(ok=True))
    w.print_settings_store.set("隔离输出",PrinterPrintSettings(compat_gdi=True,copies=2,paper_preset="76x130"))
    confirmation(monkeypatch)
    w.home.preview()
    idle(w)
    assert gdi.call_count==1 and gdi.call_args.kwargs["settings"].copies==2
    path=tmp_path/"single.xps"
    path.write_bytes(gdi.call_args.args[0])
    recs=parse_file(path)
    assert len(recs)==1 and recs[0].tracking_no.endswith("3078")
    f=w.dirs["inbox"]/"spl_20261201_101010_018.raw"
    payload=('SIZE 76 mm,130 mm\r\nCLS\r\nBARCODE 20,65,"128",60,1,0,2,2,"YT0000000004151"\r\n'
             'TEXT 30,410,"TSS24.BF2",0,1,1,"商品名称：帆布袋(米白) ×2"\r\nPRINT 1,1\r\n').encode("gb18030")
    f.write_bytes(payload)
    w._harvester_bridge.job_arrived.emit(str(f),"合成RAW","补收")
    idle(w)
    assert w.records[-1].raw_payload==payload
    base=w.base_dir
    w.force_quit()
    x=create(base)
    try:
        r=x.records[-1]
        assert r.raw_payload==payload and r.tracking_no.endswith("4151")
        raw=Mock(return_value=dict(ok=True,job_id=12))
        monkeypatch.setattr(output,"print_raw_bytes",raw)
        from tests.approval014 import reviewed
        result=output.execute_batch_print([r],"隔离输出",history_db=x.history_db,
                     approval=reviewed(x.history_db,[r],settings=PrinterPrintSettings(copies=2)),
                     print_settings=PrinterPrintSettings(copies=2))
        assert result["ok"] and raw.call_count==1
        assert raw.call_args.args[0]==payload and raw.call_args.kwargs["copies"]==2
    finally:x.force_quit()


def test_crash_confirmation_and_reprint(win,monkeypatch):
    w=win
    deliver(w,3)
    idle(w)
    pid=w.records[0].page_id
    batch=w.history_db.begin_print_batch("stop-start",[pid],"隔离输出")
    base=w.base_dir
    w.force_quit()
    x=create(base)
    try:
        assert x.history_db.get_print_batch(batch["batch_id"])["status"]=="unknown"
        assert x.pending_unknown_batches and not x.home.selected()
        x.history_db.reconcile_batch(batch["batch_id"],"confirmed")
        x._on_unknown_batch_reconciled(batch["batch_id"],"confirmed")
        x.home.schedule()
        idle(x)
        assert not x.home.selected()
        send=Mock(return_value=dict(ok=True,job_id=9))
        monkeypatch.setattr(output,"print_xps_bytes",send)
        from tests.approval014 import reviewed
        result=output.execute_batch_print([deepcopy(x.records[0])],"隔离输出",history_db=x.history_db,
                         approval=reviewed(x.history_db,[x.records[0]],original=batch["batch_id"]),
                         is_reprint=True,reprint_of_batch_id=batch["batch_id"])
        assert result["ok"] and send.call_count==1
        assert x.history_db.get_print_batch(result["batch_id"])["is_reprint"]
    finally:
        x.force_quit()


def test_cross_shop_and_split_parcels_survive_replay(win):
    w=win
    packets=[data(3,[("批次：早班",f"店铺：{name}")]) for name in ("甲店","乙店")]
    packets+=[data(3,[("3078","3199"),("批次：早班",f"子母件 {i}/2")]) for i in (1,2)]
    for packet in packets*2:
        w._tcp_receiver._handle_client(Memory(packet),("memory",0),1)
    idle(w)
    assert len(w.records)==len({r.page_id for r in w.records})==4
    assert {r.shop_name for r in w.records if r.tracking_no.endswith("3078")}=={"甲店","乙店"}
    assert {r.piece_index for r in w.records if r.is_multi_piece and r.tracking_no.endswith("3199")}=={1,2}
    pick_current(w.home)
    assert [x.tail for x in w.home.selected()]==["3199","3199"]
    assert [x.tail for x in w.home.lines if x.issue]==["3078","3078"]

def test_idle_preserves_partial_selection_and_excludes_late_page(win,monkeypatch):
    w=win
    h=w.home
    assert not w.records and not h.selected() and not h.cta.isEnabled()
    deliver(w,1)
    idle(w)
    assert len(h.queue.lines)==4 and not h.selected()
    check_preview_then_cancel(h,monkeypatch,[])
    original=list(h.queue.lines)
    for index in (1,3):
        h.queue.focus(index,True)
        QTest.keyClick(h.queue,Qt.Key.Key_Space)
    chosen=[original[1],original[3]]
    idle(w)
    check_preview_then_cancel(h,monkeypatch,chosen)
    deliver(w,3,[("早班","晚班")])
    idle(w)
    assert len(h.queue.lines)==5 and h.queue.lines[-1].tail=="3078"
    assert h.queue.lines[-1].pid in h.queue.omitted
    check_preview_then_cancel(h,monkeypatch,chosen)
    assert not any(r.selected for r in w.records)
    pick_current(h)
    check_preview_then_cancel(h,monkeypatch,list(h.queue.lines))
    assert h.pick.text()=="取消当前"
    QTest.mouseClick(h.pick,Qt.MouseButton.LeftButton)
    idle(w)
    check_preview_then_cancel(h,monkeypatch,[])
