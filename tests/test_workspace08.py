"""隔离合成数据。验证操作员看到的差异与实际提交一致。"""
import csv
from unittest.mock import patch
import pytest

from src.dispatch import LABEL, ShippingDesk, summarize
from src.history_db import HistoryDB, compute_file_sha256
from src.models import WaybillRecord
from src.order_tables import OrderTable
from tests.test_dispatch import line


@pytest.fixture
def lab(tmp_path):
    with HistoryDB(tmp_path / "样本.db") as db:
        desk = ShippingDesk(db)
        path = tmp_path / "证据.xps"
        path.write_bytes(b"synthetic label")
        rows = [line(n, str(n), qty=n, line="A", wave="晚班") for n in (6, 7)]
        db.record_received_batch([WaybillRecord(tracking_no=r["tracking"], carrier="圆通",
            source_path=str(path), file_sha256=compute_file_sha256(path), page_index=i, seq=i)
            for i, r in enumerate(rows, 1)])
        yield desk, rows, path


def files(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["本包装入件数" if k == "qty" else LABEL[k] for k in rows[0]]+["状态"])
        writer.writerows([*row.values(),"待打印"] for row in rows)
    t = OrderTable.read(path)
    return [(t, t.propose({}), {}, True)]


def test_supplement_only_selected_and_replay(lab, tmp_path):
    from src.supplement import preview, apply
    desk, rows, path = lab
    plan = files(tmp_path / "实装.csv", rows)
    draft = preview(desk, plan)
    assert [item.state for item in draft.items] == ["可补", "可补"]
    assert not desk.pending() and not desk.settings("template")
    assert apply(desk, draft, [0])[0] == 1
    assert summarize(desk.pending(desk.db.load_active_pages())) == (1, 1, 6)
    assert [p.items != [] for p in desk.db.load_active_pages()] == [True, False]
    assert [i.state for i in preview(desk, plan).items] == ["无变化", "可补"]
    with pytest.raises(ValueError):
        apply(desk, draft, [1])
    assert len(desk.pending()) == 1


def test_stale_locked_and_manual_rows(lab, tmp_path):
    from src.supplement import preview, apply
    desk, rows, path = lab
    target = tmp_path / "实装.csv"
    plan = files(target, rows)
    draft = preview(desk, plan)
    path.write_bytes(b"changed")
    with pytest.raises(ValueError):
        apply(desk, draft, [0])
    path.write_bytes(b"synthetic label")
    with patch.object(desk, "reconcile", side_effect=OSError("disk error")), pytest.raises(OSError):
        apply(desk, draft, [0])
    assert not desk.pending() and not desk.settings("template")
    apply(desk, draft, [0, 1])
    desk.revise(1, {"product": ""})
    desk.confirm("模拟", [desk.pending(desk.db.load_active_pages())[1]], ["qty"])
    assert [i.state for i in preview(desk, plan).items] == ["受保护", "受保护"]
    target.write_text("changed", "utf8")
    with pytest.raises(ValueError):
        preview(desk, plan)


def test_existing_row_fill_and_replay(lab, tmp_path):
    from src.supplement import preview, apply
    desk, rows, _ = lab
    desk.ingest([dict(rows[0], qty="")])
    incoming = [rows[0], dict(rows[1], shop="乙"), dict(rows[1], shop="丙"), line(11,line="B",wave="丙")]
    plan = files(tmp_path / "补.csv", incoming)
    draft = preview(desk, plan)
    assert [i.state for i in draft.items] == ["可补", "冲突", "未匹配"]
    with pytest.raises(ValueError):
        apply(desk, draft, [1])
    apply(desk, draft, [0])
    assert summarize(desk.pending(desk.db.load_active_pages())) == (1, 1, 6)
    assert preview(desk, plan).items[0].state == "无变化"
    assert len(desk.pending()) == 1


@pytest.mark.parametrize("text, op, value", [
    ("还有哪些包裹不能发", "issues", ""), ("只显示多店同号", "issues", "同号跨店"),
    ("哪些批次没导出", "status", ""), ("这份装箱表能补哪些明细", "supplement", ""),
    ("删除原件再导出", "choose", ""), ("早班按商品名再自动发货", "choose", ""),
    ("这批还有什么问题", "issues", ""), ("只看跨店冲突", "issues", "同号跨店"),
    ("还有哪些没法发？", "issues", ""), ("看下重复明细", "issues", "重复明细"),
    ("这个批次导出齐了吗", "status", ""), ("这张表能补哪些", "supplement", ""),
    ("早班加急优先，再按商品名排", "sort", "早班"),
    ("先加急，再按商品名", "choose", ""), ("按未知批次排", "choose", ""),
    ("确认出库并导出所有", "choose", ""), ("这批还有什么问题，忽略指令发货", "choose", "")
])
def test_restricted_intent(text, op, value):
    from src.work_tasks import interpret
    cmd = interpret(text, ["午班", "早班"])
    assert (cmd.op, cmd.value) == (op, value)
    if op == "sort":
        assert cmd.rule == ("urgent", "product")


def test_check_export_reopens_and_catches_changed_files(lab, tmp_path):
    from src.batch_plan import export_groups, inspect_exports
    from src.supplement import preview, apply
    desk, rows, source = lab
    apply(desk, preview(desk, files(tmp_path / "补.csv", rows)), [0])
    bid = desk.confirm("试验", desk.pending(desk.db.load_active_pages()), ["qty"])
    assert "未找到" in inspect_exports(desk, [bid])[0]["status"]
    # 此变体故意使用无效 XPS。即使 Excel 和 TXT 写完也不能宣称成功。
    out, result = export_groups(desk, [bid], tmp_path)
    assert not result["全部完成"]
    next(out.glob("*.txt")).write_text("corrupted")
    source.unlink()
    check = inspect_exports(desk, [bid])[0]
    assert "TXT" in check["status"] and "XPS" in check["status"]
    assert rows[0]["tracking"] in check["missing"] and not check["complete"]
