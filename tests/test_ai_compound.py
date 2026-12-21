"""Offline integration tests, authorized only through run_isolated081.py."""
from dataclasses import replace
from datetime import date,datetime,timedelta
import threading
from pathlib import Path
import pytest

from src import ai_tasks as ai, ai_word, ai_sort, ai_queue, isolated_guard
from src.ui.accept091 import until, wait
from tests.test_ai_sort import sample
from tests.test_live091 import win,deliver,idle

assert isolated_guard.active()
TODAY=date(2026,12,19)
PRIMARY="按照这张表格整理今天的订单，同款放一起，按照优先级排序，然后生成一份 Word 报告。"
SHORT="按这个表给当前面单排序，再把结果写成 Word"
GOODS="读一下这批面单，把商品整理成文字，顺便做一份 Word 报告"
RULE="商品,优先级\n围巾,1\n帆布袋,3\n收纳袋,2\n"


@pytest.mark.parametrize("text,steps",[
    (PRIMARY,("table","order","word")),
    (SHORT,("table","order","word")),
    ("按这张表整理今日订单。先按优先级调序，同款排一起。最后写一份 world 报告。",("table","order","word")),
    ("根据当前表格按优先级排序，顺带把结果写成 docx",("table","order","word")),
    ("帮我按照此表格写一份排序规则，然后完成自定义排序，再生成一份 Word 报告。",("table","order","word")),
    (GOODS,("goods","word")),
    ("把本批面单的商品提取成文本，最后生成报告",("goods","word")),
    ("归纳一下今天同款商品，写成 Word",("collect","word")),
    ("按照此表格写一份排序规则",("rule",)),
    ("按表只写调序规则",("rule",)),
    ("按表只调序，不要生成文件",("order",)),
    ("今天有多少单",("overview",)),
    ("暂停识别",("control",)),("继续识别",("control",)),("重试失败项",("control",)),
    ("按刚才的规则再排一次",("repeat",)),("撤销刚才的排序",("undo",)),
    ("检查这批为什么没有商品信息，定位到第一张有问题的面单",("diagnose","locate")),
])
def test_sequence_plans(text,steps):
    p=ai.plan(text,TODAY)
    assert p.steps==steps
    if text==PRIMARY:
        assert p.day==TODAY
    if text==SHORT:
        assert p.day is None


@pytest.mark.parametrize("text",[
    PRIMARY+"再发货",SHORT+"并把报告发给同事",GOODS+"并打印","按表排序再检查系统进程",
    "先生成订单报告再按这张表排序","把昨天和今天订单按表排序写报告",
    "按表中顺序和优先级调序写成报告","按表试排但不移动并生成报告","打开商品库然后删除全部",
    "读取这批面单，按表调整商品文字并生成报告","今天订单报告然后计算利润",
    "按表排序，然后重试识别","把订单按表排序后发邮件","按表排序并撤销","按表排序然后打开cmd"])
def test_reject_whole_plan(text):
    with pytest.raises(ai.TaskError):
        ai.plan(text,TODAY)


def test_order_scope_ranks_and_grouping():
    now=datetime(2026,12,19,9,10)
    old=(now-timedelta(days=1)).isoformat()
    records=[replace(sample(k,sku=s),received=now.isoformat()) for k,s in
             (("a","001"),("b","002"),("c","003"),("d","001"),("e","007"),("f","008"),("g","009"),("h","000"))]
    records[1]=replace(records[1],received=old)
    records[4]=replace(records[4],orders=(("甲","店","01",old,True),))
    records[5]=replace(records[5],issue="缺装箱表")
    records[6]=replace(records[6],locked=True,group="lock:1")
    records[7]=replace(records[7],received="")
    arg=ai.plan(PRIMARY,TODAY).arg
    scope=ai_queue.select(records,arg,TODAY,now,"早班",sorting=True)
    assert [r.pid for r in scope.lines]==["a","c","d","f"]
    assert set(scope.excluded)=={("b","其他收单日"),("e","其他收单日"),("g","锁批保护，未调整"),("h","时间缺证")}
    rule=ai_sort.compile_rule("商品,优先级\n围巾,1\n",arg)
    assert rule.cluster
    proposal=ai_sort.propose(scope.lines,rule)
    assert proposal.after==("a","d","c")
    saved=ai_sort.compile_rule(rule.csv,rule.title)
    assert ai_sort.propose(scope.lines,saved).after==proposal.after
    result=ai_queue.sort_report(scope,rule,proposal,[("a",1),("d",3),("c",4)])
    assert [row[0] for row in result.tables[0][2]]==["1","3","4"]
    with pytest.raises(ai.TaskError,match="回读"):
        ai_queue.sort_report(scope,rule,proposal,[("d",1),("a",3),("c",4)])


def work(win,tmp_path):
    # The fixture mocks dispatch permissions only for the in-memory legacy receiver.
    # No business session is opened. All input is from assets/drill.
    deliver(win,1)
    idle(win)
    path=tmp_path/"排序.csv"
    path.write_text(RULE,"utf-8-sig")
    driver=win.page_assistant.tasks
    driver.attach([path])
    return driver,path


def tails(win):
    return [r.tail for r in win.home.queue.lines]


def settle(driver):
    until(lambda:not driver.job and not driver.moving)


def test_invalid_and_stale_confirmation(win,tmp_path):
    d,path=work(win,tmp_path)
    before=tails(win)
    d.submit(SHORT+"再自动发货")
    assert d.states[d.owner].error and not d.job and tails(win)==before
    win.home.move(0,1)
    before=tails(win)
    d.submit(SHORT)
    settle(d)
    state=d.states[d.owner]
    assert not state.error and "确认" in state.title and tails(win)==before
    path.write_text(RULE+"B03,1\n","utf8")
    dict(state.actions)["确认调序"]()
    settle(d)
    assert "变化" in d.states[d.owner].title and tails(win)==before
    assert not list(win.base_dir.rglob("*.docx"))


def test_cancel_and_switch_before_commit(win,tmp_path,monkeypatch):
    d,_=work(win,tmp_path)
    before=tails(win)
    orig=ai_sort.read_table
    parked=threading.Event()
    release=threading.Event()
    def pause(*args):
        parked.set()
        assert release.wait(5)
        return orig(*args)
    monkeypatch.setattr(ai_sort,"read_table",pause)
    d.submit(SHORT)
    until(parked.is_set)
    d.cancel()
    release.set()
    settle(d)
    assert d.states[d.owner].error and tails(win)==before and not win.home.history
    old=d.owner
    d.submit(SHORT)
    win.page_assistant.new_conversation()
    settle(d)
    assert tails(win)==before and "切换" in d.states[old].title
    d.submit("按刚才的规则再排一次")
    assert d.states[d.owner].error and not d.job
    assert not list(win.base_dir.rglob("*.docx"))


def test_late_receipt_retry_only_word_and_undo(win,tmp_path,monkeypatch):
    d,_=work(win,tmp_path)
    h=win.home
    before=tails(win)
    real=ai_word.write
    def fail(*args):
        raise OSError("injected")
    monkeypatch.setattr(ai_word,"write",fail)
    d.submit(SHORT)
    settle(d)
    assert len(h.history)==1 and tails(win)!=before
    previous=d.queue_results[d.owner]
    assert d.states[d.owner].error and not previous.file
    assert not list(win.base_dir.rglob("*.docx"))
    deliver(win,3)
    idle(win)
    assert tails(win)[-1]=="3078"
    monkeypatch.setattr(ai_word,"write",real)
    d.submit(SHORT)
    settle(d)
    current=d.queue_results[d.owner]
    assert current.file and current.snapshot is previous.snapshot and len(h.history)==1
    assert "3078" not in current.snapshot.text
    ai_word.verify(current.file,current.snapshot,current.plan.steps)
    d.submit("把刚才结果写成 Word")
    assert not d.job and len(list(win.base_dir.rglob("*.docx")))==1
    d.submit("撤销刚才的排序")
    assert tails(win)==before+["3078"]
    d.submit("撤销刚才的排序")
    assert d.states[d.owner].error and tails(win)==before+["3078"]
    assert not win.history_db.list_print_batches()


def test_cancel_after_move_and_resume(win,tmp_path,monkeypatch):
    d,_=work(win,tmp_path)
    real=ai_word.verify
    parked=threading.Event()
    release=threading.Event()
    def pause(*args):
        parked.set()
        assert release.wait(5)
        return real(*args)
    monkeypatch.setattr(ai_word,"verify",pause)
    d.submit(SHORT)
    until(parked.is_set)
    d.cancel()
    release.set()
    settle(d)
    proof=d.queue_results[d.owner]
    assert not proof.file and d.states[d.owner].error and len(win.home.history)==1
    assert not list(win.base_dir.rglob("*.part")) and not list(win.base_dir.rglob("*.docx"))
    retry=dict(d.states[d.owner].actions)["仅重试报告"]
    retry()
    retry()
    settle(d)
    retry()
    assert len(win.home.history)==1 and len(list(win.base_dir.rglob("*.docx")))==1
    assert d.queue_results[d.owner].snapshot is proof.snapshot


def test_inline_choice_continues_with_report(win,tmp_path):
    d,_=work(win,tmp_path)
    before=tails(win)
    d.submit("按照表中顺序和优先级调序并写成报告")
    assert not d.job and not win.home.history and tails(win)==before
    state=d.states[d.owner]
    assert not list(win.base_dir.rglob("*.docx"))
    dict(state.actions)["按优先级继续"]()
    settle(d)
    assert d.queue_results[d.owner].file and len(win.home.history)==1
    assert tails(win)==["3075","3073","3067","3062"]


def test_reject_dates_and_unknown_commands_before_writes(win,tmp_path):
    d,_=work(win,tmp_path)
    before=tails(win)
    for text in (SHORT+"另存到外部路径",PRIMARY+"马上打印",SHORT+"然后做个库存盘点",GOODS+"再发送"):
        d.submit(text)
        assert d.states[d.owner].error and not d.job and not d.moving
        assert tails(win)==before and not win.home.history
    assert not list(win.base_dir.rglob("*.docx"))


def test_full_order_as_text_and_followup_inside_session(win,tmp_path):
    d,_=work(win,tmp_path)
    d.submit("按表只调序，不要生成报告")
    settle(d)
    prior=d.queue_results[d.owner]
    assert not prior.file and not list(win.base_dir.rglob("*.docx"))
    owner=d.owner
    win.page_assistant.new_conversation()
    d.submit("撤销刚才的排序")
    assert d.states[d.owner].error and len(win.home.history)==1
    win.page_assistant._select_conversation(owner)
    d.submit("把刚才结果写成 Word")
    settle(d)
    assert d.queue_results[owner].file and d.queue_results[owner].snapshot is prior.snapshot
    assert len(win.home.history)==1
