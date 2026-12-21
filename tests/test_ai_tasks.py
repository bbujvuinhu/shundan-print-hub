import json
from pathlib import Path
import threading
from datetime import datetime, timedelta
from unittest.mock import Mock
import pytest
from src import isolated_guard, runtime, ai_tasks as ai
from src.ai_demo import seed
from src.dispatch import ShippingDesk
from src.dispatch_ai import DeepSeek
from src.history_db import HistoryDB
from src.models import WaybillRecord

assert isolated_guard.active()
NOW = datetime(2026,12,18,0,0,0)
TODAY = NOW.date()


def run(root,text,previous=None,check=lambda:None,progress=lambda s:None,demo=True):
    return ai.execute(root,ai.plan(text,TODAY),previous,check,progress,demo=demo,now=NOW)


def test_registry():
    for k,skill in ai.SKILLS.items():
        assert k in ai.plan(skill.example,TODAY).steps
    assert ai.plan("今天有多少单，顺便做个 Word 日报",TODAY).steps==("overview","word")
    assert ai.plan("先看今日待核，再给我一份按商品分的备货清单",TODAY).steps==("issues","stock")
    assert ai.plan("把昨天的异常按店铺汇总写成报告",TODAY).day==TODAY-timedelta(days=1)


@pytest.mark.parametrize("text",["今天的订单并打印","今天有多少单然后执行SQL","昨天和今天的订单","查查今天订单改成表格",
                                 "今天订单和销售额","把今天订单写成Word发给张三","查今天的订单并关机","打开cmd","导出到外部路径",
                                 "查询明天的订单","昨天物流异常和退款","暂停系统进程","按照此表排序并发货","修改打印设置"])
def test_unsupported(text):
    with pytest.raises(ai.TaskError):
        ai.plan(text,TODAY)


def test_word_snapshot(tmp_path):
    r=run(tmp_path,ai.EXAMPLE)
    s=r.snapshot
    assert (s.orders,s.parcels,s.pieces,s.split,s.merged,s.review,s.labels,s.sent)==(3,3,10,1,1,2,1,(2,2,6))
    assert s.shops[0][-3:]==(2,2,6) and s.goods[0][-1]==4
    assert s.demo and not (tmp_path/"data").exists()
    with ai.ai_word.ZipFile(r.file) as z:
        xml=z.read("word/document.xml").decode()
        assert "模拟报告" in xml and "YT9000" not in xml and "栖川店" in xml and "<w:tbl>" in xml
    r2=run(tmp_path,"把昨天的异常按店铺汇总写成报告")
    assert r2.snapshot.review==1 and r2.snapshot.orders==0
    assert r2.file!=r.file and r.file.is_file()
    with pytest.raises(ValueError):
        ai.ai_word.verify(r.file,r2.snapshot,r2.plan.steps)


def test_concurrent_receipt_and_follow_up(tmp_path):
    p=tmp_path/"data"/"history.sqlite"
    with HistoryDB(p) as db:
        ShippingDesk(db)
        def arrival(msg):
            if msg=="已锁定只读快照":
                db.upsert_page(WaybillRecord(page_id="late",tracking_no="YT55555555555",received_at=NOW.isoformat()))
        r=run(tmp_path,"今天有多少单",progress=arrival,demo=False)
        assert r.snapshot.empty and not r.file and not (tmp_path/"AI报告").exists()
        current=run(tmp_path,"今天有多少单",demo=False)
        assert current.snapshot.labels==1 and current.snapshot.orders==0 and not current.snapshot.empty
        last=run(tmp_path,"把刚才结果写成 Word",previous=r,demo=False)
        assert last.snapshot is r.snapshot and last.file.exists()
        with pytest.raises(ai.TaskError,match="本对话"):
            run(tmp_path,"把刚才结果写成 Word",demo=False)


def test_missing_failed_cancel(tmp_path):
    with pytest.raises(ai.TaskError,match="快照"):
        run(tmp_path,ai.EXAMPLE,demo=False)
    stop=threading.Event()
    def check():
        if stop.is_set():
            raise ai.Cancelled("取消")
    with pytest.raises(ai.Cancelled):
        run(tmp_path,ai.EXAMPLE,check=check,progress=lambda s:stop.set() if "回读" in s else None)
    assert not list(tmp_path.rglob("*.docx")) and not list(tmp_path.rglob("*.part"))
    other=tmp_path/"库"
    other.mkdir()
    (other/"AI报告").write_text("x")
    with pytest.raises(ai.TaskError,match="保存"):
        run(other,ai.EXAMPLE)


def test_model():
    m=Mock()
    adapter=DeepSeek(gateway=m)
    ok={"day":str(TODAY),"steps":["overview","word"]}
    m.flash.return_value=ok
    assert "模型规划" in ai.plan(ai.EXAMPLE,TODAY,adapter=adapter).mode
    for bad in [dict(ok,path="../x"),dict(ok,steps=["word"]),dict(ok,steps=["overview","print"]),{},dict(ok,day="2025-01-01")]:
        m.flash.return_value=bad
        p=ai.plan(ai.EXAMPLE,TODAY,adapter=DeepSeek(gateway=m))
        assert p.steps==("overview","word") and "未采用" in p.mode
    m.flash.side_effect=TimeoutError()
    assert "未采用" in ai.plan(ai.EXAMPLE,TODAY,adapter=DeepSeek(gateway=m)).mode
