"""Exact match, malformed numbers and exports round-tripped without Excel."""
from openpyxl import Workbook, load_workbook
from src import priority
from src.models import WaybillRecord


def test_bad_rows_separate_from_missing_and_preserve_exact_short_codes(tmp_path):
    f = tmp_path / "orders.csv"
    f.write_text("单号\n12\nP4\nbad\nYT0000000000111\nYT0000000000111\n000000000000000012\n", "utf-8-sig")
    report = priority.Result()
    known = {"P4", "000000000000000012"}
    codes = priority.parse(f, report, known=known)
    assert list(codes) == ["P4", "YT0000000000111", "000000000000000012"]
    assert len(report.bad) == 2 and len(report.repeated) == 1
    assert "12" in report.bad[0] and "bad" in report.bad[1]
    assert "第 6 行" in report.repeated[0]


def test_template_and_long_code_are_plain_text(tmp_path):
    path = tmp_path / "template.xlsx"
    priority.export(path)
    wb = load_workbook(path)
    sheet = wb.active
    assert sheet.cell(1, 1).value == "运单号"
    code = "000000000000123456"
    sheet.cell(2, 1).value = code
    sheet.cell(3, 1).value = "=A2"
    sheet.cell(4, 1).value = 123456789012345678
    wb.save(path)
    wb.close()
    report = priority.Result()
    assert priority.parse(path, report) == {code: 2}
    assert len(report.bad) == 2


def test_exported_details_never_become_formulas(tmp_path):
    path = tmp_path / "details.xlsx"
    code = "000000000000123456"
    row = WaybillRecord(tracking_no=code, source_file="sample.xps", remark="=2+2")
    priority.export(path, [row])
    wb = load_workbook(path)
    sheet = wb.active
    assert sheet["A2"].value == code
    assert not any(cell.data_type == "f" for cell in sheet[2])
    wb.close()
    assert priority.parse(path, priority.Result()) == {code: 2}
