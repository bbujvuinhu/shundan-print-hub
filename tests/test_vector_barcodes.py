"""Public XPS import and print checks using locally drawn Code 128 fixtures."""
import re
from zipfile import ZipFile

import pytest
import zxingcpp

from src.mdparse import parse_file
from src.models import NUMBER_CONFLICT

FIRST = "YT0000000080001"
SECOND = "YT0000000080002"
NUMERIC = "001234567890123456"


def bars(number, *, x=20, y=40, vertical=False, overdraw=False):
    code = zxingcpp.create_barcode(number, zxingcpp.BarcodeFormat.Code128)
    image = memoryview(zxingcpp.write_barcode_to_image(code, scale=1))
    height, width = image.shape
    row = image.cast("B")[height // 2 * width: (height // 2 + 1) * width].tobytes()
    result = []
    for match in re.finditer(b"\x00+", row):
        start, end = match.span()
        for p in (range(start, end) if overdraw else (start,)):
            l, t, r, b = ((x, y + p, x + 40, y + end) if vertical
                          else (x + p, y, x + end, y + 40))
            result.append(f'<Path Fill="#ff000000" Data="F0 M {l},{t} L {r},{t} {r},{b} {l},{b} {l},{t} z"/>')
    return "".join(result)


def document(folder, *pages, encoding="utf-8"):
    path = folder / "synthetic.xps"
    refs = "".join(f'<PageContent Source="p{i}.fpage"/>' for i in range(len(pages)))
    namespace = 'xmlns="http://schemas.microsoft.com/xps/2005/06"'
    with ZipFile(path, "w") as z:
        z.writestr("seq.fdseq", f'<FixedDocumentSequence {namespace}><DocumentReference Source="/doc.fdoc"/></FixedDocumentSequence>')
        z.writestr("doc.fdoc", f'<FixedDocument {namespace}>{refs}</FixedDocument>')
        for i, page in enumerate(pages):
            xml = f'<FixedPage {namespace} Width="720" Height="980"><Canvas>{page}</Canvas></FixedPage>'
            z.writestr(f"p{i}.fpage", xml.encode(encoding))
    return path


def test_vector_number_arrives_before_ocr(tmp_path, monkeypatch):
    from src.ocr_engine import get_default_ocr_manager
    from src import detail_sheet, image_xps
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(1)
        raise AssertionError("a structural barcode does not need OCR or a full-page render")

    for method in ("recognize_pil", "recognize_image_bytes"):
        monkeypatch.setattr(get_default_ocr_manager(), method, unexpected)
    monkeypatch.setattr(detail_sheet, "page_bars", unexpected)
    monkeypatch.setattr(image_xps, "_render_xps_page_for_ocr", unexpected)
    path = document(tmp_path, bars(FIRST, overdraw=True) + bars(FIRST, x=350, vertical=True, overdraw=True))
    for queued in (False, True):
        rec, = parse_file(path, enable_ocr=queued, defer_ocr=queued)
        assert rec.tracking_no == FIRST
        assert rec.selected and not rec.needs_review and not rec.detail_warning
        assert not rec.items and "未识别到条码" not in rec.remark
    assert not calls


@pytest.mark.parametrize("draw", [
    '<Canvas Opacity="0">{}</Canvas>',
    '<Canvas Opacity="0.6">{}</Canvas>',
    '<Canvas Clip="M0,100 L500,100 500,200 0,200 Z">{}</Canvas>',
    '<Canvas Clip="M0,0 L65,0 65,200 0,200 Z">{}</Canvas>',
    '<Canvas RenderTransform="1,0,0,1,800,0">{}</Canvas>',
    '<Canvas RenderTransform="0,0,0,0,0,0">{}</Canvas>',
    '<Canvas OpacityMask="{{StaticResource hidden}}">{}</Canvas>',
    '<Canvas><Canvas.Clip><PathGeometry Figures="M0,0 L5,5 10,10Z"/></Canvas.Clip>{}</Canvas>',
    '<Canvas.Resources><ResourceDictionary>{}</ResourceDictionary></Canvas.Resources>',
    '<Canvas>{}<Path Data="M0,10 L500,10 500,100 0,100z" Fill="#FFFFFFFF"/></Canvas>',
])
def test_hidden_number_never_owns_a_page(tmp_path, draw):
    hidden = draw.format(bars(SECOND))
    path = document(tmp_path, hidden, hidden + bars(FIRST, y=250))
    unknown, clear = parse_file(path)
    assert not unknown.tracking_no and not unknown.selected
    assert clear.tracking_no == FIRST and not clear.detail_warning


@pytest.mark.parametrize("overlay", ['Opacity="0"', 'OpacityMask="{StaticResource mask}"',
                                     'RenderTransform="1,0,0,1,0,2000"', 'Clip="M0,0 L1,0 1,1 0,1 z"'])
def test_invisible_path_not_read(tmp_path, overlay):
    path = document(tmp_path, bars(SECOND).replace("<Path ", f"<Path {overlay} "))
    rec, = parse_file(path)
    assert not rec.tracking_no


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_orthogonal_transform_and_leading_zero(tmp_path, encoding):
    frame = '<Canvas RenderTransform="0,1.5,-1.5,0,480,5" Clip="M0,0 L500,0 500,200 0,200 Z">{}</Canvas>'
    left = '<Canvas RenderTransform="1,0,0,1,10,12">{}</Canvas>'
    path = document(tmp_path, frame.format(left.format(bars(NUMERIC))), encoding=encoding)
    rec, = parse_file(path)
    assert rec.tracking_no == NUMERIC and not rec.detail_warning


def test_no_picking_between_two_distinct_strips(tmp_path):
    same_line = bars(FIRST) + bars(SECOND, x=325)
    cross = bars(FIRST) + bars(SECOND, x=325, vertical=True)
    separated = bars(FIRST) + bars(NUMERIC, y=230)
    for rec in parse_file(document(tmp_path, same_line, cross, separated)):
        assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected
        assert not rec.tracking_no


def glyphs(text):
    return f'<Glyphs FontRenderingEmSize="17" OriginX="23" OriginY="315" UnicodeString="{text}"/>'


@pytest.mark.parametrize("aux", ["755-A02-01", "SKU12345678901", "lh0000039750054", "https://a.invalid/123456789012"])
def test_full_code_required_and_auxiliary_tags_ignored(tmp_path, aux):
    first, invalid = parse_file(document(tmp_path, bars(FIRST) + bars(aux, y=180), bars(aux)))
    assert first.tracking_no == FIRST and first.selected and not first.detail_warning
    assert not invalid.tracking_no and not invalid.selected


def test_printed_text_must_agree_with_vector(tmp_path):
    path = document(tmp_path, glyphs(FIRST) + bars(SECOND), glyphs(FIRST) + bars(FIRST))
    for queued in (False, True):
        different, same = parse_file(path, enable_ocr=queued, defer_ocr=queued)
        assert different.tracking_no == FIRST and same.tracking_no == FIRST
        assert different.detail_warning == NUMBER_CONFLICT and not different.selected
        assert not same.detail_warning and same.selected


def test_vector_compared_with_bitmap_even_on_deferred_read(tmp_path):
    from tests.test_number_guard038 import labels
    image = "YT0000000001111"
    path = labels(tmp_path, [image])
    with ZipFile(path) as z:
        content = {name: z.read(name) for name in z.namelist()}
    for other in (FIRST, image):
        with ZipFile(path, "w") as z:
            for name, data in content.items():
                if name.endswith("1.fpage"):
                    data = data.replace(b"</FixedPage>", bars(other, y=470).encode() + b"</FixedPage>")
                z.writestr(name, data)
        for queued in (False, True):
            rec, = parse_file(path, enable_ocr=queued, defer_ocr=queued)
            assert rec.tracking_no == image
            assert (rec.detail_warning == NUMBER_CONFLICT) == (image != other)
            assert rec.selected == (image == other)


def test_old_queue_conflict_and_manual_number_survive_recheck(tmp_path, formal_session, monkeypatch):
    from src import waybill_numbers, print_plan, reader
    from src.reprocess import reprocess_page, apply_manual_override
    from src.dispatch import ShippingDesk
    from src.history_db import HistoryDB
    from src.print_settings import PrinterPrintSettings

    path = document(tmp_path, bars(FIRST), bars(SECOND) + bars(FIRST, y=200), bars(NUMERIC))
    clean, dual, plain = parse_file(path)
    assert clean.selected and dual.detail_warning and not plain.detail_warning
    dual.tracking_no = SECOND
    dual.needs_review = False
    dual.review_reasons = []
    store = tmp_path / "simulation.sqlite"
    with HistoryDB(store) as db:
        ShippingDesk(db)
        reader.install(db)
        db.record_received_batch([clean, dual, plain])
    monkeypatch.setattr(waybill_numbers, "_checks", waybill_numbers.OrderedDict())
    with HistoryDB(store) as db:
        rows = db.load_active_pages()
        assert len(rows) == 3 and not any(r.detail_warning for r in rows)
        pages, _ = print_plan.capture(db, rows, "queue")
        assert [p.check_number for p in pages] == [False, True, False]
        assert not any(r.detail_warning for r in db.load_active_pages())
        for route in ("home", "queue", "sync"):
            with pytest.raises(ValueError, match="主单号"):
                print_plan.approve(route, pages, rows, "合成队列", PrinterPrintSettings(), authorized=True)
        assert not db.list_print_batches()
        # A later manual value cannot inherit a clean cached decision for another number.
        apply_manual_override(rows[0], {"tracking_no": "YT0000000080003"}, db)
        reprocess_page(rows[0], db, enable_ocr=False)
        assert rows[0].tracking_no == "YT0000000080003" and rows[0].manual_verified
        rows = db.load_active_pages()
        pages, _ = print_plan.capture(db, rows, "queue")
        assert [p.check_number for p in pages] == [True, True, False]
        assert not db.list_print_batches()


def test_manual_recheck_can_restore_a_missing_number(tmp_path):
    from src.reprocess import reprocess_page
    rec, = parse_file(document(tmp_path, bars(FIRST)))
    pid = rec.page_id
    rec.tracking_no = ""
    rec.carrier = "待确认"
    rec.add_review_reason("缺失运单号")
    reprocess_page(rec, enable_ocr=False)
    assert rec.page_id == pid and rec.tracking_no == FIRST and rec.selected
    assert not rec.detail_warning and not rec.items


def test_repeated_vectors_skip_render_only_when_independent_and_complete(tmp_path, monkeypatch):
    from src import detail_sheet
    rendered = []

    def render(blob, index):
        rendered.append(index)
        return [SECOND] if index == 2 else []

    monkeypatch.setattr(detail_sheet, "page_bars", render)
    notice = glyphs("商品详单另出")
    across = bars(FIRST)
    down = bars(FIRST, x=390, vertical=True)
    pair, single, duplicate = parse_file(document(
        tmp_path, notice + across + down, notice + across, notice + across + across))
    assert pair.tracking_no == FIRST and pair.selected and not pair.items
    assert pair.detail["valid"] and "等待详单" in pair.goods_review
    assert not single.selected and single.detail_warning
    assert not single.detail["valid"]
    assert duplicate.tracking_no == FIRST and not duplicate.detail_warning
    assert rendered == [2, 3]


def test_one_scale_cannot_vouch_for_the_number(tmp_path, monkeypatch):
    from types import SimpleNamespace
    responses = iter([(FIRST,), (), (), (FIRST,), (FIRST,), (SECOND,)])

    def unstable(*args, **kwargs):
        return [SimpleNamespace(text=n, valid=True) for n in next(responses)]

    monkeypatch.setattr(zxingcpp, "read_barcodes", unstable)
    single, split = parse_file(document(tmp_path, bars(FIRST), bars(FIRST)))
    assert not single.tracking_no and not single.selected
    assert not split.tracking_no and not split.selected and split.detail_warning == NUMBER_CONFLICT
    assert "未识别到条码" not in split.remark


def test_unavailable_vector_reader_does_not_cache_clearance(tmp_path, monkeypatch):
    from src import waybill_numbers
    path = document(tmp_path, bars(FIRST) + bars(SECOND, y=170))
    native = zxingcpp.read_barcodes

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(zxingcpp, "read_barcodes", fail)
    rec, = parse_file(path)
    assert not rec.tracking_no and not rec.selected
    assert (rec.file_sha256, rec.page_index) not in waybill_numbers._checks
    monkeypatch.setattr(zxingcpp, "read_barcodes", native)
    waybill_numbers.check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT


def test_explicit_second_label_blocks_an_old_or_manual_match(tmp_path, monkeypatch):
    from src import waybill_numbers
    candidate = bars(FIRST) + glyphs("运单号：" + SECOND)
    rec, = parse_file(document(tmp_path, candidate))
    rec.tracking_no = FIRST
    rec.review_reasons = []
    monkeypatch.setattr(waybill_numbers, "_checks", waybill_numbers.OrderedDict())
    waybill_numbers.check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT


def converted(number, style):
    paths = []
    for data in re.findall(r'Data="F0 ([^"]+)"', bars(number)):
        x, y, right, _, _, bottom, *_ = map(float, re.findall(r"\d+", data))
        if style == "stroke":
            paths.append(f'<Path Stroke="#000000" StrokeThickness="{right-x}" Data="M{(x+right)/2},{y} V{bottom}"/>')
        else:
            paths.append(f"M{x},{y}H{right}V{bottom}H{x}Z")
    if style == "stroke":
        return "".join(paths)
    figures = " ".join(paths)
    if style == "geometry":
        return f'<Path Fill="#000000"><Path.Data><PathGeometry Figures="{figures}"/></Path.Data></Path>'
    return f'<Path Fill="#000000" Data="F1{figures}"/>'


@pytest.mark.parametrize("style", ["compound", "geometry", "stroke"])
def test_common_driver_geometry_and_mixed_styles(tmp_path, style):
    single = converted(FIRST, style)
    conflict = single + bars(SECOND, x=370, vertical=True)
    one, two = parse_file(document(tmp_path, single, conflict))
    assert one.tracking_no == FIRST and not one.detail_warning
    assert two.detail_warning == NUMBER_CONFLICT and not two.selected


@pytest.mark.parametrize("scale", [.4, .7, 2, 3])
def test_print_scaling_is_independent_of_code_width(tmp_path, scale):
    path = document(tmp_path, f'<Canvas RenderTransform="{scale},0,0,{scale},0,0">{bars(FIRST)}</Canvas>')
    row, = parse_file(path)
    assert row.tracking_no == FIRST and not row.detail_warning


def test_filled_shapes_with_holes_are_not_ink(tmp_path):
    shapes = converted(SECOND, "compound").split('Data="F1')[1].split('"')[0]
    empty = f'<Path Fill="#000000" Data="F0 {shapes} {shapes}"/>'
    # Even-odd fill cancels exact overpaint inside ONE geometry. Adjacent Path elements do not.
    hidden, shown = parse_file(document(tmp_path, empty, empty + bars(FIRST, y=200)))
    assert not hidden.tracking_no
    assert shown.tracking_no == FIRST and not shown.detail_warning


def test_shape_resources_and_decorations_do_not_create_tracking(tmp_path):
    invalid = bars(SECOND).replace('Fill="#ff000000"', 'Fill="#00000000"')
    invalid += converted(SECOND, "stroke").replace('Stroke="#000000"', 'Stroke="#ffffffff"')
    invalid += '<Path Fill="#000000" Data="M 0,0 C30,0 40,40 20,80 Z"/>'
    invalid += '<Path Data="{StaticResource signature}" Fill="#000000"/>'
    row, = parse_file(document(tmp_path, invalid + bars(FIRST, y=360)))
    assert row.tracking_no == FIRST and not row.detail_warning


def test_vector_workbench_mixed_preview_direct_and_reopen(tmp_path, monkeypatch):
    disputed = bars(SECOND) + bars(NUMERIC, x=420, vertical=True)
    source = document(tmp_path, bars(FIRST), disputed)
    exercise_mixed_desk(tmp_path, monkeypatch, source)


def exercise_mixed_desk(tmp_path, monkeypatch, source):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication
    from src import batch_printer, isolated_guard, mdparse, runtime
    from src.ui.dialogs import BatchPrintConfirmDialog
    from tests.test_queue015 import click, header, select, settle, ui, until, wait

    app = QApplication.instance() or QApplication([])
    folder = tmp_path / "desk"
    sent = []
    previews = []

    def preview(d):
        previews.append([r.tracking_no for r in d.get_confirmed_records()])
        return d.DialogCode.Rejected

    def receive(payload, printer, **kwargs):
        assert isolated_guard.active() and printer == "QR-368BT"
        sent.append(payload)
        return dict(ok=True, job_id=48)

    monkeypatch.setattr(batch_printer, "print_xps_bytes", receive)
    monkeypatch.setattr(batch_printer, "verify_spool_jobs_completion", lambda *a, **k: dict(ok=True, state="verified"))
    monkeypatch.setattr(BatchPrintConfirmDialog, "exec", preview)
    w = ui(folder)
    try:
        w.print_settings_store.ocr_enabled = False
        w.import_paths([source], "隔离演练")
        until(lambda: len(w.records) == 2 and not w.async_jobs.recognition_depth(), 25)
        wait(150)
        first, dual = w.records
        assert first.tracking_no == FIRST and dual.detail_warning == NUMBER_CONFLICT
        assert not first.items and not dual.items
        monkeypatch.setattr(runtime, "formal", lambda: True)
        import src.main_window as compat_ui
        import src.ui.main_window as main_ui
        # Other suites can preload the compatibility re-export.
        for ui_module in (compat_ui, main_ui):
            monkeypatch.setattr(ui_module, "inspect_physical_printer_status", lambda p: SimpleNamespace(has_fault=False))
        w._preflight_physical_printer = lambda p: p == "QR-368BT"
        w.cb_printer.clear()
        w.cb_printer.addItem("QR-368BT")
        if not all(r.selected for r in w.records):
            header(w)
        assert all(r.selected for r in w.records)
        click(w.btn_print)
        settle(w)
        assert previews == [[FIRST]] and not sent
        assert not w.history_db.list_print_batches()
        select(w, 0)
        click(w.btn_direct)
        settle(w)
        assert not sent and "主单号" in w.side.hint.text()
        click(w.side.collapse)
        select(w, 1)
        select(w, 0)
        click(w.btn_direct)
        settle(w)
        assert len(sent) == 1 and len(w.records) == 1 and w.records[0].page_id == dual.page_id, (
            w.lbl_status_left.text(), w.side.hint.text(), w.side.print_flow.issues,
            [(r.selected, r.tracking_no, r.detail_warning) for r in w.records],
            w.side.print_flow.screen, w.side.print_flow.revision, w.side.print_flow.version)
        assert len(w.book.rows) == 1 and not w.book.rows[0]["goods"]
        _, _, printed = mdparse.load_xps_pages_with_parts(sent[0])[0]
        from src.vector_barcodes import scan
        assert scan(printed).confirmed == (FIRST,)
        assert w.history_db.count_completed_tasks() == 1
    finally:
        w.force_quit()
        app.processEvents()
    monkeypatch.setattr(runtime, "formal", lambda: False)
    w = ui(folder)
    try:
        wait(200)
        assert w.history_db.count_completed_tasks() == 1 and len(sent) == 1
        assert len(w.records) == 1 and w.records[0].detail_warning == NUMBER_CONFLICT
    finally:
        w.force_quit()
        app.processEvents()


def test_opaque_box_with_a_border_replaces_the_underlying_ink(tmp_path):
    cover = '<Path Data="M 0,0 L 500,0 500,104 0,104 Z" Fill="#ffffffff" Stroke="#ffffff" StrokeThickness="1"/>'
    hidden = bars(SECOND) + cover
    empty, normal = parse_file(document(tmp_path, hidden, hidden + bars(FIRST, y=230)))
    assert not empty.tracking_no and not empty.selected
    assert normal.tracking_no == FIRST and normal.selected


@pytest.mark.parametrize("parts", [("运单号：", NUMERIC), ("快递单号", NUMERIC[:9], NUMERIC[9:])])
def test_split_visible_numeric_label_needs_cross_check(tmp_path, parts):
    label = "".join(f'<Glyphs FontRenderingEmSize="13" OriginX="{20+i*98}" OriginY="400" UnicodeString="{s}"/>'
                    for i, s in enumerate(parts))
    row, = parse_file(document(tmp_path, glyphs(FIRST) + bars(FIRST) + label))
    assert row.detail_warning == NUMBER_CONFLICT and not row.selected


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be", "utf-8"])
def test_reopened_bitmap_and_vector_must_agree_in_both_xml_encodings(tmp_path, encoding, monkeypatch):
    from src import waybill_numbers
    from tests.test_number_guard038 import labels
    path = labels(tmp_path, [SECOND])
    with ZipFile(path) as z:
        content = {name: z.read(name) for name in z.namelist()}
    with ZipFile(path, "w") as z:
        for name, data in content.items():
            if name.endswith("1.fpage"):
                xml = data.decode().replace("</FixedPage>", bars(FIRST, y=330) + "</FixedPage>")
                if encoding == "utf-8":
                    xml = xml.replace('"', "'")
                data = xml.encode(encoding)
            z.writestr(name, data)
    rec, = parse_file(path)
    assert rec.detail_warning == NUMBER_CONFLICT
    rec.tracking_no = FIRST
    rec.review_reasons = []
    monkeypatch.setattr(waybill_numbers, "_checks", waybill_numbers.OrderedDict())
    waybill_numbers.check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT


def test_nested_rectangular_clip_does_not_hide_second_visible_code(tmp_path):
    second = ('<Canvas><Canvas.Clip><PathGeometry Figures="M0,0 L700,0 700,900 0,900 Z"/>'
              '</Canvas.Clip>' + bars(SECOND, y=205) + '</Canvas>')
    rec, = parse_file(document(tmp_path, bars(FIRST) + second))
    assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected


@pytest.mark.parametrize("n", [12, 15, 18, 19, 20, 21, 22])
def test_full_numeric_code_is_preserved_without_substring_or_carrier_guess(tmp_path, n):
    number = "0012345678901234567890"[:n]
    row, = parse_file(document(tmp_path, bars(number)))
    assert row.tracking_no == number and not row.detail_warning
    assert row.carrier in ("待确认", "未知")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_three_lines_reads_vectors_without_a_working_preview(tmp_path, monkeypatch, encoding):
    from src import reader, three_lines
    from threading import Event
    rendered = []
    good = bars(FIRST) + bars(FIRST, x=460, vertical=True)
    bad = bars(FIRST) + bars(SECOND, y=180)
    single = converted(NUMERIC, "compound")
    monkeypatch.setattr(three_lines, "page_bars", lambda _, page: rendered.append(page) or [])
    monkeypatch.setattr(three_lines, "rendered_address", lambda *_: "")
    normal, two, plain = parse_file(document(tmp_path, good, bad, single, encoding=encoding))
    two.tracking_no = FIRST
    two.review_reasons = []
    for row, expected in ((normal, FIRST), (two, ""), (plain, NUMERIC)):
        out = reader.read(row, 1, reader.Query(three=True, fill=True), None, False, Event())
        assert not out.attempts and not out.proposed and not row.items
        if expected:
            assert out.triplet[1] == expected
        else:
            assert "冲突" in out.reason and not out.triplet
    assert 1 not in rendered


def test_three_lines_does_not_fill_if_a_different_vector_is_present(tmp_path, monkeypatch):
    from src import reader, three_lines
    from threading import Event
    from tests.test_number_guard038 import labels
    monkeypatch.setattr(three_lines, "page_bars", lambda *args: [])
    monkeypatch.setattr(three_lines, "rendered_address", lambda *_: "")
    path = labels(tmp_path, [FIRST])
    with ZipFile(path) as z:
        content = {name: z.read(name) for name in z.namelist()}
    with ZipFile(path, "w") as z:
        for name, data in content.items():
            if name.endswith("1.fpage"):
                data = data.replace(b"</FixedPage>", bars(SECOND, y=310).encode() + b"</FixedPage>")
            z.writestr(name, data)
    row, = parse_file(path)
    row.review_reasons = []
    monkeypatch.setattr(three_lines, "raster_lines", lambda *_: (["商品名称：纸杯 2件"], False))
    out = reader.read(row, 1, reader.Query(three=True, fill=True), None, False, Event())
    assert not out.proposed and not out.triplet and "冲突" in out.reason
    assert not out.attempts and not row.items
