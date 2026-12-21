"""Run only with tests/run_isolated081.py."""
import sys
assert sys._shundan_guard
import os
from dataclasses import replace
from pathlib import Path
import pytest
from src import picking as p, ai_word
from src.picking_command import parse
from src.ai_tasks import TaskError

@pytest.fixture
def book(tmp_path):
    b = p.Ledger(tmp_path, p.DEMO)
    yield b
    b.db.close()


def test_product_revision(book):
    b = book
    initial = b.plan(b.waves)
    assert len(initial.before) == 9 and len(initial.issues) == 5
    b.reset_demo()
    with pytest.raises(TaskError):
        b.commit(initial)
    plan = b.plan(b.waves)
    assert [r.tail for r in plan.after] == ["4102","4203","4201","4204","4103","4101","4202","4206","4207"]
    assert [r.sku for r in plan.after] == ["B20"]*4+["G30","W10","T40","T60","T60"]
    assert sum(int(r.qty) for r in plan.after) == 17
    assert len({r.key for r in plan.after}) == 7
    assert len({(r.platform, r.shop, r.order) for r in plan.after}) == 9
    b.commit(plan)
    with pytest.raises(TaskError):
        b.commit(plan)
    assert b.plan(b.waves).before == plan.after
    reopened = p.Ledger(b.base, p.DEMO)
    assert reopened.plan(b.waves).before == plan.after
    reopened.undo()
    assert reopened.plan(b.waves).before == plan.before
    with pytest.raises(TaskError):
        reopened.undo()
    assert reopened.plan(b.waves).before == initial.before
    reopened.db.close()


def test_multi_scope_late_duplicates(book):
    b = p.Ledger(book.base, p.COPY)
    extra = replace(book.items[0], uid="extra", wave="午班", tracking="ABC56789")
    assert b.add([*book.items,extra]) == 15
    assert b.add(book.items) == 0
    assert len(b.waves) == 3
    p1 = b.plan(("早班","午班"), False)
    assert all(r.wave != "晚班" for r in p1.after)
    b.add([replace(extra, uid="late", tracking="ABC56790")])
    with pytest.raises(TaskError):
        b.commit(p1)
    full = b.plan(b.waves, False)
    assert len(full.before) == 11
    b.commit(full)
    b.add([replace(extra, uid="later", tracking="ABC56791")])
    b.undo()
    assert b.items[-1].uid == "later"
    assert len(b.plan(b.waves, False).before) == 12
    book.reset_demo()
    assert not book.state["memory"] and len(b.items) == 17
    with pytest.raises(TaskError):
        b.reset_demo()
    b.db.close()


def test_original_files_and_rules(tmp_path):
    f = tmp_path / "test.csv"
    f.write_text(p.SAMPLE, "utf-8-sig")
    rows = p.import_copy(f, tmp_path, {})
    assert len(rows) == 14 and f.read_text("utf-8-sig") == p.SAMPLE
    from openpyxl import Workbook
    wb = Workbook()
    for row in p.SAMPLE.strip().splitlines():
        wb.active.append(row.split(","))
    x = tmp_path / "test.xlsx"
    wb.save(x)
    assert len(p.import_copy(x, tmp_path, {})) == 14
    wb.active["A2"] = "=1+2"
    wb.save(x)
    with pytest.raises(TaskError):
        p.import_copy(x, tmp_path, {})
    f.write_text("货号,优先级\nA01,1\nA01,2","utf-8")
    with pytest.raises(TaskError):
        p.priority(f)
    (tmp_path / p.runtime.MARK).write_text("other")
    with pytest.raises(TaskError):
        p.import_copy(f, tmp_path, {})


def test_xps(tmp_path):
    original = Path.cwd() / "assets/drill/1.xps"
    f = tmp_path / "sample.xps"
    f.write_bytes(original.read_bytes())
    rows = p.import_copy(f, tmp_path, dict(platform="测试",shop="门店",wave="早班"))
    assert len(rows) >= 1 and rows[0].tracking and rows[0].product
    assert not p.basic_issue(rows[0])


def test_word(book):
    plan = book.plan(book.waves)
    book.commit(plan)
    s = book.report(plan, True)
    f = ai_word.publish(book.base, s, (), lambda: None, lambda x: None)
    ai_word.verify(f, s, ())
    assert [r[3] for r in s.tables[0][2]] == [r.tail for r in plan.after]
    assert "合成演练" in s.scope


@pytest.mark.parametrize("text", [
    p.EXAMPLE, "两批一起汇总，同款拣货", "帮我把这两批的商品汇总，同款放在一起，按优先级排序，生成一份world报告",
    "将早班和晚班合并，先按优先级表排，再出一份拣货单", "合并所有批次同款聚合，然后打开打印预览",
    "合并这三个批次，按自然顺序试排", "把刚才的结果写成 Word", "撤销刚才的排序",
    "合并两批，同款聚合", "预览打印", "定位第一张缺商品的面单", "查看异常",
    "按刚才的规则再排一次", "把勾选的2批一起汇总，按优先表排好，同款聚合，写成word"])
def test_requests(text):
    assert parse(text).action


@pytest.mark.parametrize("text", ["合并两批再删除", "把两批打出来", "同款聚合并发货", "合并批次并打印面单",
                                  "合并后运行脚本", "合并两批，按货位降序", "先报道再合并", "合并三批和两批"])
def test_forbidden(text):
    with pytest.raises(TaskError):
        parse(text)
