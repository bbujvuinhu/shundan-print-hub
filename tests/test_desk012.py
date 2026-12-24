"""Drive the real receiver handler and intercept only immediately before the device."""
from pathlib import Path
from zipfile import ZipFile
from io import BytesIO
from unittest.mock import Mock
import json

from tests.test_live091 import win,deliver,idle,confirmation,create,output,parse_file,pick_current,check_preview_then_cancel
from src.picking import packing,SAMPLE,tally,Ledger
from src.print_settings import PrintSettingsStore
from src.dispatch import map_rows,suggest


def test_waves_device_bytes_restart_and_double_click(win,monkeypatch,tmp_path):
    w=win
    h=w.home
    assert not w.records and not h.selected()
    check_preview_then_cancel(h,monkeypatch,[])
    deliver(w,1)
    idle(w)
    assert len(h.queue.lines)==4 and not any(r.selected for r in w.records)
    check_preview_then_cancel(h,monkeypatch,[])
    pick_current(h)
    first=list(h.selected())
    deliver(w,3,[("早班","晚班")])
    idle(w)
    assert h.batch.currentData()=="*" and len(h.queue.lines)==5
    assert len(first)==len(h.selected())==4
    check_preview_then_cancel(h,monkeypatch,first)
    pick_current(h)
    h.sort()
    idle(w)
    expected=[x.tail for x in h.selected()]
    assert expected==["3075","3067","3078","3062","3073"]
    ordered=[r.pid for r in h.queue.lines]
    assert len(set(ordered))==5
    check_preview_then_cancel(h,monkeypatch,list(h.queue.lines))
    base=w.base_dir
    w.force_quit()
    x=create(base)
    try:
        h=x.home
        assert [r.pid for r in h.queue.lines]==ordered
        assert [r.tail for r in h.queue.lines]==expected
        assert not any(r.selected for r in x.records) and not h.selected()
        check_preview_then_cancel(h,monkeypatch,[])
        idle(x)
        assert not h.selected() and not h.cta.isEnabled()
        pick_current(h)
        assert [r.tail for r in h.selected()]==expected
        check_preview_then_cancel(h,monkeypatch,list(h.queue.lines))
        x._apply_printer_list(["QR-368BT"])
        x._preflight_physical_printer=lambda p: p=="QR-368BT"
        confirmation(monkeypatch,lambda:h.preview())
        send=Mock(return_value=dict(ok=True,job_id=88))
        monkeypatch.setattr(output,"print_xps_bytes",send)
        monkeypatch.setattr(output,"verify_spool_jobs_completion",lambda *a,**k:dict(ok=True,state="verified"))
        h.preview()
        h.preview()
        idle(x)
        assert send.call_count==1
        batches=x.history_db.list_print_batches()
        assert len(batches)==1 and x.history_db.get_print_batch(batches[0]["batch_id"])["locked_page_ids"]==ordered
        payload=send.call_args.args[0]
        dest=tmp_path/"verified.xps"
        dest.write_bytes(payload)
        actual=[r.tracking_no[-4:] for r in parse_file(dest)]
        assert actual==expected
        with ZipFile(BytesIO(payload)) as archive:
            ticket=next(archive.read(k) for k in archive.namelist() if k.endswith("Job_PT.xml"))
            assert b"76000" in ticket and b"130000" in ticket
        with x.history_db.batch_transaction() as db:
            assert [r[0] for r in db.execute("SELECT wave FROM run_source ORDER BY seq")]==["早班","早班","晚班","早班","早班"]
        assert not h.selected()
    finally:
        x.force_quit()


def test_change_during_preview(win,monkeypatch):
    deliver(win,3)
    idle(win)
    pick_current(win.home)
    send=Mock()
    monkeypatch.setattr(output,"print_xps_bytes",send)
    confirmation(monkeypatch,lambda:Path(win.records[0].source_path).write_bytes(b"changed"))
    win.home.preview()
    idle(win)
    assert not send.called and not win.history_db.list_print_batches()


def test_unknown_status_and_counts(tmp_path):
    rows=SAMPLE.splitlines()
    text="\n".join(line.rsplit(",",1)[0] for line in rows)
    assert all(r.status=="缺状态列" for r in packing(text,"test"))
    book=Ledger(tmp_path,"合成演练")
    book.reset_demo()
    plan=book.plan(book.waves)
    assert tally(plan.before,plan.issues)=="13 单号 / 14 行　可核 9 包　待处理 2　保护 2"
    row={"商品名":"杯子","运单号":"10002354","本包装入件数":"1"}
    assert list(map_rows([row],suggest(row)))[0]["_state"]=="状态未知"
