"""Different paper layouts must give the same shipping decision on the same evidence."""
from io import BytesIO
from zipfile import ZipFile

from PIL import Image, ImageDraw, ImageOps
import pytest
import zxingcpp

from src.document_source import LocalBook
from src.mdparse import parse_file
from src.models import NUMBER_CONFLICT
from tests.test_vector_barcodes import FIRST, SECOND, bars, document
from tests.test_number_guard038 import labels

MOTHER, CHILD = "SF1000080000021", "SF1000080000023"
STOCK = "1234567890128"


def text(value, y=283, x=15):
    return f'<Glyphs FontRenderingEmSize="15" OriginX="{x}" OriginY="{y}" UnicodeString="{value}"/>'


def tile(value, kind="Code128", scale=3):
    code = zxingcpp.create_barcode(value, getattr(zxingcpp.BarcodeFormat, kind))
    raw = memoryview(zxingcpp.write_barcode_to_image(code, scale=scale))
    return Image.frombytes("L", raw.shape[::-1], raw.tobytes())


def raster(folder, *tiles, native=""):
    im = Image.new("L", (900, 1200), 255)
    for i, code in enumerate(tiles):
        im.paste(code, (41, 50 + i * 225))
    buf = BytesIO()
    im.save(buf, "PNG")
    original = labels(folder, [FIRST])
    path = folder / "label.xps"
    with ZipFile(original) as template, ZipFile(path, "w") as z:
        for name in template.namelist():
            data = template.read(name)
            if name.endswith("goods.png"):
                data = buf.getvalue()
            if name.endswith("1.fpage"):
                data = data.replace(b"</FixedPage>", native.encode() + b"</FixedPage>")
            z.writestr(name, data)
    return path


def read(path, defer=False):
    rec, = parse_file(path, enable_ocr=defer, defer_ocr=defer)
    return rec


@pytest.mark.parametrize("kind,value", [
    ("EAN13", STOCK), ("QRCode", STOCK), ("QRCode", FIRST), ("DataMatrix", FIRST),
])
def test_retail_and_matrix_symbols_cannot_supply_a_waybill(tmp_path, kind, value):
    im = tile(value, kind)
    assert any(b.text == value for b in zxingcpp.read_barcodes(im))
    path = raster(tmp_path, im)
    for defer in (False, True):
        rec = read(path, defer)
        assert not rec.tracking_no
        assert not rec.selected
    with LocalBook(path) as book:
        assert not book.read(1, ocr=False).strong


@pytest.mark.parametrize("kind,value", [
    ("EAN13", STOCK), ("QRCode", STOCK), ("QRCode", "https://shop.invalid/item/123456789012"),
    ("QRCode", FIRST), ("DataMatrix", STOCK),
])
def test_waybill_beside_other_symbologies(tmp_path, kind, value):
    path = raster(tmp_path, tile(value, kind), tile(FIRST))
    rec = read(path)
    assert rec.tracking_no == FIRST and NUMBER_CONFLICT not in rec.review_reasons and rec.selected


@pytest.mark.parametrize("label", [
    "商品编码", "商品条码", "货号", "SKU", "平台订单号", "交易号", "商家编码", "批次号", "订单编号",
])
def test_explicitly_non_shipment_text_is_not_a_waybill(tmp_path, label):
    rec = read(document(tmp_path, text(label + "：" + FIRST)))
    assert not rec.tracking_no and not rec.selected


@pytest.mark.parametrize("label", ["订单号", "商品编码", "SKU"])
def test_bars_echoing_only_an_order_or_sku_are_not_confirmation(tmp_path, label):
    path = document(tmp_path, bars(FIRST) + text(label + "：") + text(FIRST, x=105))
    rec = read(path)
    assert not rec.selected and NUMBER_CONFLICT in rec.review_reasons
    with LocalBook(path) as book:
        assert not book.read(1, ocr=False).strong


@pytest.mark.parametrize("other", ["订单编号：", "货号：", "SKU："])
def test_dispatch_id_separate_from_order_identifier(tmp_path, other):
    native = text(other + SECOND, y=90) + text("运单号：" + FIRST)
    rec = read(document(tmp_path, native + bars(FIRST)))
    assert rec.tracking_no == FIRST and rec.selected and NUMBER_CONFLICT not in rec.review_reasons


@pytest.mark.parametrize("title", ["运单号：", "运单编号：", "Tracking No. ", "AWB: "])
def test_image_does_not_override_native_labels_or_vice_versa(tmp_path, title):
    path = raster(tmp_path, tile(FIRST), native=text(title + SECOND))
    rec = read(path)
    assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected
    with LocalBook(path) as book:
        result = book.read(1, ocr=False)
        assert result.conflict and not result.strong


def test_two_distinct_native_labels_require_review_without_any_code(tmp_path):
    path = document(tmp_path, text("快递单号：" + FIRST) + text("运单号：" + SECOND, y=452))
    rec = read(path)
    assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected


def test_child_label_plus_its_own_code_is_not_the_parent_label(tmp_path):
    native = text("母单号：" + MOTHER, y=100) + text("子单号：" + CHILD, y=210)
    for path in (document(tmp_path, native + bars(CHILD)), raster(tmp_path, tile(CHILD), native=native)):
        rec = read(path)
        assert rec.tracking_no == CHILD and rec.selected and NUMBER_CONFLICT not in rec.review_reasons
        with LocalBook(path) as book:
            result = book.read(1, ocr=False)
            assert result.strong and not result.conflict and result.tracking == CHILD


@pytest.mark.parametrize("drawn", ["", bars(MOTHER), bars(MOTHER) + bars(CHILD, y=350)])
def test_parent_child_needs_the_single_matching_child_code(tmp_path, drawn):
    native = text("母单号：" + MOTHER, y=120) + text("子单号：" + CHILD)
    rec = read(document(tmp_path, native + drawn))
    assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected


def test_spaced_label_is_checked_not_concatenated_at_random(tmp_path):
    native = text("运单号：SF 1000 0800 0002 1") + text("收件 12345 67890", y=384)
    rec = read(document(tmp_path, native + bars(CHILD)))
    assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected
    rec = read(document(tmp_path, text("123456 7890 12345")))
    assert not rec.tracking_no


@pytest.mark.parametrize("digits", ["0000000011112222333", "0000000011112222333344"])
def test_keep_whole_long_numbers_in_bitmap_too(tmp_path, digits):
    path = raster(tmp_path, tile(digits))
    assert read(path).tracking_no == digits


def test_assistant_compares_vector_code_before_trusting_text(tmp_path):
    with LocalBook(document(tmp_path, bars(FIRST))) as book:
        result = book.read(1, ocr=False)
        assert result.tracking == FIRST and result.strong
    with LocalBook(document(tmp_path, text("运单号：" + SECOND) + bars(FIRST))) as book:
        result = book.read(1, ocr=False)
        assert not result.strong and result.conflict


def narrow(value, width, frame):
    source = tile(value, scale=4)
    left, _, right, _ = ImageOps.invert(source).getbbox()
    center = source.crop((left, 0, right, source.height))
    scaled = center.resize((width, 53), Image.Resampling.LANCZOS)
    result = ImageOps.expand(scaled, (4 if frame else 35, 10), 255)
    if frame:
        ImageDraw.Draw(result).rectangle((0, 0, result.width - 1, result.height - 1), outline=0)
    return result


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("frame", [True, False])
def test_read_low_resolution_or_boxed_bar_strips(tmp_path, angle, frame):
    image = narrow(FIRST, 179, frame).rotate(angle, expand=True)
    path = raster(tmp_path, tile("https://example.invalid", "QRCode"), image)
    rec = read(path)
    assert rec.tracking_no == FIRST and rec.selected
    with LocalBook(path) as book:
        result = book.read(1, ocr=False)
        assert result.strong and result.tracking == FIRST


def test_faint_second_bar_cannot_be_ignored_when_a_clear_bar_is_present(tmp_path):
    path = raster(tmp_path, tile(SECOND), narrow(FIRST, 179, True))
    rec = read(path)
    assert not rec.selected and NUMBER_CONFLICT in rec.review_reasons


@pytest.mark.parametrize("frame", [False, True])
def test_strip_recovery_needs_a_complete_code(tmp_path, frame):
    shape = narrow(FIRST, 179, frame)
    cut = shape.crop((60, 0, shape.width - 20, shape.height))
    ruled = Image.new("L", (410, 65), 255)
    for x in range(0, 410, 5):
        ImageDraw.Draw(ruled).line(((x, 0), (x, 64)), fill=0, width=2)
    path = raster(tmp_path, cut, ruled)
    rec = read(path)
    assert not rec.tracking_no and not rec.selected


def test_explicit_carrier_disagreement_in_secondary_code_stays_for_review(tmp_path):
    rec = read(raster(tmp_path, tile(FIRST), tile(SECOND, "QRCode")))
    assert rec.tracking_no == FIRST and not rec.selected and NUMBER_CONFLICT in rec.review_reasons


def raw(tmp_path, language, fields):
    if language == "TSPL":
        commands = ["SIZE 76 mm,130 mm", "CLS"]
        for index, (key, value) in enumerate(fields):
            x, y = 20, 42 + 112 * index
            command = {
                "linear": f'BARCODE {x},{y},"128",70,1,0,2,2,"{value}"',
                "retail": f'BARCODE {x},{y},"EAN13",70,1,0,2,2,"{value}"',
                "matrix": f'QRCODE {x},{y},H,4,A,0,"{value}"',
                "print": f'TEXT {x},{y},"3",0,1,1,"{value}"',
            }
            commands.append(command[key])
        payload = "\r\n".join([*commands, "PRINT 1,1", ""])
    else:
        operations = {"linear": "^BCN,70,Y,N,N", "retail": "^BEN,80,Y,N",
                      "matrix": "^BQN,2,4", "print": "^A0N,24,24"}
        parts = [f"^FO20,{i * 125 + 30}{operations[k]}^FD{v}^FS" for i, (k, v) in enumerate(fields)]
        payload = "^XA" + "".join(parts) + "^XZ"
    f = tmp_path / ("protected." + language.lower())
    f.write_bytes(payload.encode())
    return f


@pytest.mark.parametrize("language", ["TSPL", "ZPL"])
@pytest.mark.parametrize("fields,expected,conflict", [
    ([("linear", FIRST)], FIRST, False),
    ([("matrix", "123456789012")], "", False),
    ([("retail", "123456789012")], "", False),
    ([("linear", FIRST), ("matrix", STOCK)], FIRST, False),
    ([("retail", "123456789012"), ("linear", FIRST)], FIRST, False),
    ([("linear", FIRST), ("linear", FIRST)], FIRST, False),
    ([("linear", FIRST), ("linear", SECOND)], FIRST, True),
    ([("print", "Tracking No. " + SECOND), ("linear", FIRST)], FIRST, True),
])
def test_printer_language_preserves_original_commands_and_checks_conflicts(
        tmp_path, language, fields, expected, conflict):
    path = raw(tmp_path, language, fields)
    original = path.read_bytes()
    rec = read(path)
    assert rec.tracking_no == expected
    assert (NUMBER_CONFLICT in rec.review_reasons) == conflict
    assert rec.selected == bool(expected and not conflict)
    assert rec.raw_payload == original == path.read_bytes()
    with LocalBook(path) as book:
        item = book.read(1, ocr=False)
        assert item.conflict == conflict
        assert item.tracking == ("" if conflict else expected)


def test_local_picture_reads_code_before_ocr_and_compares_every_frame(tmp_path, monkeypatch):
    from src import document_source
    monkeypatch.setattr(document_source, "_local_ocr", lambda im: pytest.fail("unnecessary OCR"))
    first = Image.new("L", (900, 850), 255)
    first.paste(tile(FIRST), (45, 20))
    mixed = first.copy()
    mixed.paste(tile(SECOND), (45, 300))
    first.paste(tile(STOCK, "QRCode"), (50, 550))
    path = tmp_path / "multi.tiff"
    first.save(path, save_all=True, append_images=[mixed])
    with LocalBook(path) as book:
        for ocr in (False, True):
            item = book.read(1, ocr=ocr, tracking_only=True)
            assert item.strong and item.tracking == FIRST and not item.conflict
            other = book.read(2, ocr=ocr, tracking_only=True)
            assert other.conflict and not other.strong


@pytest.mark.parametrize("printed", ["", FIRST, SECOND])
def test_local_pdf_checks_vector_bars_even_with_text(tmp_path, printed):
    from PySide6.QtWidgets import QApplication
    from tests.test_document_assistant import _write_pdf_objects
    app = QApplication.instance() or QApplication([])
    assert app is not None
    path = tmp_path / "strips.pdf"
    image = tile(FIRST, scale=2)
    commands = " ".join(f"{x+10} 380 1 70 re f" for x in range(image.width)
                        if image.getpixel((x, image.height // 2)) == 0)
    if printed:
        commands += f" BT /F1 14 Tf 25 320 Td (Tracking: {printed}) Tj ET"
    stream = commands.encode()
    _write_pdf_objects(path, [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 460 680] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
    ])
    with LocalBook(path) as book:
        out = book.read(1, ocr=False)
        if printed == SECOND:
            assert out.conflict and not out.strong
        else:
            assert out.tracking == FIRST and out.strong
        if printed:
            assert printed in out.text


@pytest.mark.parametrize("value,width,pad,reverse", [
    ("SF0000861034353", 224, 3, False),
    ("JT0000001024935", 279, 4, True),
    ("JD0000053024901", 157, 7, True),
    ("YT0000008976543", 174, 5, False),
])
def test_unreadable_thin_frame_with_close_quiet_zone_is_not_a_clean_single(
        tmp_path, value, width, pad, reverse):
    source = tile(value, scale=5)
    left, _, right, _ = ImageOps.invert(source).getbbox()
    region = source.crop((left, 0, right, source.height)).resize((width, 62), Image.Resampling.BICUBIC)
    im = ImageOps.expand(region, (pad, 11), 255)
    ImageDraw.Draw(im).rectangle((0, 0, im.width - 1, im.height - 1), outline=0)
    if reverse:
        im = im.transpose(Image.Transpose.TRANSPOSE)
    rec = read(raster(tmp_path, tile(FIRST), im))
    assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected


@pytest.mark.parametrize("fmt", ["EAN13", "QRCode", "DataMatrix"])
@pytest.mark.parametrize("cache", [False, True])
def test_old_queue_barcode_from_a_store_is_not_permission_to_print(tmp_path, fmt, cache):
    from src.waybill_numbers import check_originals, _checks
    path = raster(tmp_path, tile(STOCK, fmt))
    row = read(path)
    # Simulate the exact bytes in an older queue. Never rewrite a saved/manual ID.
    row.tracking_no = STOCK
    row.carrier = "邮政/EMS"
    row.manual_verified = True
    row.review_reasons = []
    if not cache:
        _checks.clear()
    check_originals([row])
    assert row.tracking_no == STOCK and row.manual_verified
    assert row.detail_warning == NUMBER_CONFLICT


@pytest.mark.parametrize("language", ["TSPL", "ZPL"])
@pytest.mark.parametrize("fields,original", [
    ([("linear", FIRST), ("linear", SECOND)], FIRST),
    ([("matrix", STOCK)], STOCK),
    ([("linear", FIRST)], SECOND),
])
def test_legacy_printer_job_does_not_inherit_the_old_number_decision(tmp_path, language, fields, original):
    from src.waybill_numbers import check_originals
    path = raw(tmp_path, language, fields)
    row = read(path)
    row.tracking_no = original
    row.review_reasons = []
    check_originals([row])
    assert row.detail_warning == NUMBER_CONFLICT and row.tracking_no == original
    assert row.raw_payload == path.read_bytes()


def test_parent_number_in_a_saved_job_is_never_replaced_by_the_child(tmp_path):
    from src.waybill_numbers import check_originals
    row = read(document(tmp_path, text("母单号：" + MOTHER) + text("子单号：" + CHILD, 160) + bars(CHILD)))
    row.tracking_no = MOTHER
    row.is_archived_reloaded = True
    row.review_reasons = []
    check_originals([row])
    assert row.tracking_no == MOTHER and row.detail_warning == NUMBER_CONFLICT


def test_known_label_cannot_vouch_for_an_edited_number_without_bars(tmp_path):
    from src.waybill_numbers import check_originals
    rec = read(document(tmp_path, text("物流单号：" + FIRST)))
    rec.tracking_no = SECOND
    rec.review_reasons = []
    check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT and rec.tracking_no == SECOND


def test_an_alpha_hidden_bar_must_not_identify_a_page(tmp_path):
    path = raster(tmp_path, tile(FIRST))
    with ZipFile(path) as z:
        files = {name: z.read(name) for name in z.namelist()}
    with ZipFile(path, "w") as z:
        for name, data in files.items():
            if name.endswith("goods.png"):
                img = Image.open(BytesIO(data)).convert("RGBA")
                img.putalpha(0)
                stream = BytesIO()
                img.save(stream, format="PNG")
                data = stream.getvalue()
            z.writestr(name, data)
    rec = read(path)
    assert not rec.tracking_no and not rec.selected


def alter_page(path, change):
    with ZipFile(path) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    with ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, change(data.decode()).encode() if name.endswith("1.fpage") else data)
    return path


@pytest.mark.parametrize("mask", [
    'Opacity="0"', 'RenderTransform="1,0,0,1,800,0"', 'Clip="M0,300 H287 V460 H0 Z"',
])
def test_unprinted_xps_brush_never_supplies_a_number(tmp_path, mask):
    path = alter_page(raster(tmp_path, tile(FIRST)),
                      lambda xml: xml.replace("<Path Data=", f"<Path {mask} Data="))
    rec = read(path)
    assert not rec.tracking_no and not rec.selected
    with LocalBook(path) as book:
        assert not book.read(1, ocr=False).tracking


@pytest.mark.parametrize("attribute", ['Opacity="0"', 'Fill="#00000000"', 'Fill="Transparent"'])
def test_invisible_text_cannot_compete_with_the_only_visible_code(tmp_path, attribute):
    hidden = text(SECOND).replace("<Glyphs ", f"<Glyphs {attribute} ")
    rec = read(document(tmp_path, hidden + bars(FIRST)))
    assert rec.tracking_no == FIRST and rec.selected and not rec.detail_warning


def test_off_sheet_sibling_cannot_supply_a_tracking_number(tmp_path):
    rec = read(document(tmp_path, text(SECOND, y=2400) + bars(FIRST)))
    assert rec.tracking_no == FIRST and rec.selected and not rec.detail_warning


@pytest.mark.parametrize("view,expected", [("0,0,900,231", FIRST), ("0,250,900,240", SECOND)])
def test_two_labels_in_one_image_use_only_the_printed_viewbox(tmp_path, view, expected):
    path = raster(tmp_path, tile(FIRST), tile(SECOND))
    alter_page(path, lambda xml: xml.replace('Viewbox="0,0,900,1200"', f'Viewbox="{view}"'))
    rec = read(path)
    assert rec.tracking_no == expected and rec.selected and not rec.detail_warning
    with LocalBook(path) as book:
        found = book.read(1, ocr=False)
        assert found.tracking == expected and found.strong


def test_unused_relationship_is_not_a_second_order(tmp_path):
    path = raster(tmp_path, tile(FIRST))
    stream = BytesIO()
    tile(SECOND).save(stream, "PNG")
    with ZipFile(path, "a") as z:
        z.writestr("Documents/1/Resources/unused.png", stream.getvalue())
        z.writestr("Documents/1/Pages/_rels/1.fpage.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="u" Type="http://schemas.microsoft.com/xps/2005/06/required-resource" '
            'Target="/Documents/1/Resources/unused.png"/></Relationships>'))
    rec = read(path)
    assert rec.tracking_no == FIRST and not rec.detail_warning and rec.selected


def test_small_band_recovery_precedes_whole_page_rotations(tmp_path, monkeypatch):
    path = raster(tmp_path, narrow(FIRST, 179, True))
    original = zxingcpp.read_barcodes
    passes = []

    def watch(image, *args, **kwargs):
        if isinstance(image, Image.Image) and min(image.size) > 500:
            passes.append(image.size)
        return original(image, *args, **kwargs)

    monkeypatch.setattr(zxingcpp, "read_barcodes", watch)
    rec = read(path)
    assert rec.tracking_no == FIRST and rec.selected
    assert passes == [(900, 1200)]


def test_not_only_the_first_good_region_matters(tmp_path):
    rec = read(raster(tmp_path, narrow(FIRST, 179, True), narrow(SECOND, 226, True)))
    assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected


@pytest.mark.parametrize("p,c", [
    ("母件单号", "子件单号"), ("母件运单号", "子件运单号"),
    ("母运单号", "子运单号"), ("母单号", "子单号"),
])
def test_parent_reference_works_in_both_label_orders(tmp_path, p, c):
    parent = text(f"{p}：{MOTHER}", y=140)
    child = text(f"{c}：{CHILD}", y=226)
    for native in (parent + child, child + parent):
        rec = read(document(tmp_path, native + bars(CHILD)))
        assert rec.tracking_no == CHILD and not rec.detail_warning and rec.selected
        rec = read(document(tmp_path, native + bars(CHILD) + bars(MOTHER, y=370)))
        assert rec.detail_warning and not rec.selected


@pytest.mark.parametrize("suffix", ["-1-2-", "-2-3-", "/2", "_01"])
def test_do_not_strip_parcel_identifiers_into_a_primary_number(tmp_path, suffix):
    # A parcel or SKU containing this sequence is not a complete number.
    rec = read(raster(tmp_path, tile(FIRST + suffix)))
    assert not rec.tracking_no and not rec.selected
    rec = read(document(tmp_path, text("运单号：" + FIRST + suffix)))
    assert not rec.selected


def dictionary_label(path, external, *, opacity=1, clip="", native="", view="0,250,900,240"):
    ref = "/Documents/1/Resources/image.dict"
    ns = "http://schemas.microsoft.com/xps/2005/06"
    brush = (
        f'<ResourceDictionary xmlns="{ns}" xmlns:x="{ns}/resourcedictionary-key">'
        f'<ImageBrush x:Key="label" Opacity="{opacity}" ImageSource="/Documents/1/Resources/goods.png" '
        f'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="{view}" ViewboxUnits="Absolute"/>'
        '</ResourceDictionary>')
    use = f'<ResourceDictionary Source="{ref}"/>' if external else brush
    alter_page(path, lambda xml: xml[:xml.index("<Path")] +
               f'<FixedPage.Resources>{use}</FixedPage.Resources>'
               f'<Path {clip} Fill="{{StaticResource label}}" Data="M0,0 H287 V491 H0 Z"/>'
               + native + "</FixedPage>")
    if external:
        with ZipFile(path, "a") as z:
            z.writestr(ref[1:], brush.replace("/Documents/1/Resources/goods.png", "goods.png"))
            z.writestr("Documents/1/Pages/_rels/1.fpage.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="d" Type="{ns}/required-resource" Target="{ref}"/></Relationships>'))
    return path


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("mode", ["cropped", "clipped", "invisible", "native"])
def test_dictionary_visible_window_is_used_for_old_and_new_jobs(tmp_path, external, mode):
    from src.waybill_numbers import _checks, check_originals
    path = raster(tmp_path, tile(FIRST), tile(SECOND))
    kwargs = {
        "cropped": {},
        "clipped": dict(clip='Clip="M0,100 H287 V202 H0 Z"', view="0,0,900,1200"),
        "invisible": dict(opacity=0),
        "native": dict(native=text("运单号：" + FIRST)),
    }[mode]
    rec = read(dictionary_label(path, external, **kwargs))
    with LocalBook(path) as book:
        found = book.read(1, ocr=False)
    if mode == "invisible":
        assert not rec.tracking_no and not found.tracking
        return
    if mode == "native":
        assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected
        assert found.conflict
    else:
        assert rec.tracking_no == SECOND and not rec.detail_warning and rec.selected
        assert found.tracking == SECOND and found.strong
    _checks.clear()
    rec.tracking_no = FIRST
    rec.review_reasons = []
    check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT and rec.tracking_no == FIRST


def test_unpainted_page_relationships_supply_no_code(tmp_path):
    path = alter_page(raster(tmp_path, tile(FIRST)),
                      lambda xml: xml[:xml.index("<Path")] + '<Path Fill="#000000" Data="M0,0 H287 V2 H0 Z"/></FixedPage>')
    with ZipFile(path, "a") as z:
        z.writestr("Documents/1/Pages/_rels/1.fpage.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="d" Type="http://schemas.microsoft.com/xps/2005/06/required-resource" '
            'Target="/Documents/1/Resources/goods.png"/></Relationships>'))
    assert not read(path).tracking_no
    with LocalBook(path) as book:
        assert not book.read(1, ocr=False).tracking


def printer_stream(path, language, fields):
    commands = {
        "CPCL": ["! 0 200 200 1000 1"], "EPL": ["N"],
        "TSPL": ["SIZE 76 mm,130 mm", "CLS"], "ZPL": ["^XA"],
    }[language]
    for mode, x, y, value in fields:
        if language == "CPCL":
            cmd = {"code": "BARCODE 128 2 1 60", "other": "B EAN13 2 1 60",
                   "vertical": "VB 128 2 1 60", "text": "TEXT 4 0"}[mode]
            commands.append(f"{cmd} {x} {y} {value}")
        elif language == "EPL":
            typ = {"code": "0,1", "other": "0,E30", "vertical": "1,1"}.get(mode)
            commands.append(f'B{x},{y},{typ},2,4,60,B,"{value}"' if typ else f'A{x},{y},0,3,1,1,N,"{value}"')
        elif language == "TSPL":
            commands.append(f'TEXT {x},{y},"3",0,1,1,"{value}"' if mode == "text" else
                            f'BARCODE {x},{y},"128",70,1,0,2,2,"{value}"')
        else:
            cmd = "^A0N,22,22" if mode == "text" else "^BCN,60,Y,N,N"
            commands.append(f"^FO{x},{y}{cmd}^FD{value}^FS")
    commands.append({"CPCL": "PRINT", "EPL": "P1", "TSPL": "PRINT 1,1", "ZPL": "^XZ"}[language])
    source = path / ("sample." + language.lower())
    source.write_bytes(("\r\n".join(commands) + "\r\n").encode())
    return source


@pytest.mark.parametrize("language", ["CPCL", "EPL"])
@pytest.mark.parametrize("fields,expected,conflict", [
    ([("code", FIRST)], FIRST, False),
    ([("vertical", FIRST)], FIRST, False),
    ([("other", STOCK)], "", False),
    ([("other", STOCK), ("code", FIRST)], FIRST, False),
    ([("code", FIRST), ("vertical", SECOND)], FIRST, True),
])
def test_printer_symbology_is_part_of_the_field(tmp_path, language, fields, expected, conflict):
    path = printer_stream(tmp_path, language, [(k, 25, y * 150 + 60, v) for y, (k, v) in enumerate(fields)])
    rec = read(path)
    assert rec.raw_lang == language and rec.raw_payload == path.read_bytes()
    assert rec.tracking_no == expected and rec.selected == bool(expected and not conflict)
    assert bool(rec.detail_warning) == conflict
    with LocalBook(path) as book:
        item = book.read(1, ocr=False)
        assert item.tracking == ("" if conflict else expected) and item.conflict == conflict


@pytest.mark.parametrize("language", ["EPL", "CPCL"])
@pytest.mark.parametrize("dual", [True, False])
def test_saved_legacy_printer_job_is_rechecked(tmp_path, language, dual):
    from src.waybill_numbers import check_originals
    fields = [("code", 15, 32, FIRST), ("code", 15, 158, SECOND)] if dual else [("other", 15, 32, STOCK)]
    rec = read(printer_stream(tmp_path, language, fields))
    saved = FIRST if dual else STOCK
    rec.tracking_no = saved
    rec.review_reasons = []
    check_originals([rec])
    assert rec.detail_warning == NUMBER_CONFLICT and rec.tracking_no == saved


@pytest.mark.parametrize("language", ["TSPL", "ZPL", "CPCL", "EPL"])
@pytest.mark.parametrize("caption", ["订单号", "SKU", "运单号"])
def test_split_fields_in_same_print_row(tmp_path, language, caption):
    path = printer_stream(tmp_path, language, [
        ("text", 18, 43, caption + "："), ("text", 105, 43, FIRST), ("code", 12, 202, FIRST)])
    rec = read(path)
    assert rec.selected == (caption == "运单号")
    assert (NUMBER_CONFLICT in rec.review_reasons) == (caption != "运单号")
    with LocalBook(path) as book:
        assert book.read(1, ocr=False).strong == (caption == "运单号")


@pytest.mark.parametrize("manual_refresh", [False, True])
@pytest.mark.parametrize("line,score,conflict", [
    ("运单号：" + SECOND, .991, True),
    ("Tracking No. " + SECOND, .961, True),
    ("运单号：" + FIRST, .997, False),
    ("物流单号：" + SECOND, .84, False),
    ("商品编码：" + SECOND, .999, False),
    ("订单号：" + FIRST, .998, True),
    ("客服热线：1234567890128", .998, False),
])
def test_ordinary_image_number_rechecked_when_late_ocr_arrives(
        tmp_path, monkeypatch, line, score, conflict, manual_refresh):
    from src import detail_sheet, waybill_numbers
    from tests.test_number_resume038 import backfill
    rec, decoded, _, resume = backfill(tmp_path, monkeypatch, [FIRST])
    found = detail_sheet.RasterLines()
    found.rows.append((line, 290., 341., score))
    if score >= .90:
        found.append(line)
    monkeypatch.setattr(detail_sheet, "raster_lines", lambda im: (found, score < .90))
    completed = resume(refresh=manual_refresh)
    assert bool(rec.detail_warning) == conflict
    assert rec.tracking_no == FIRST and not rec.items and len(decoded) == 1 + int(manual_refresh)
    if conflict:
        assert completed and rec.detail_warning == NUMBER_CONFLICT
        rec.review_reasons = []
        waybill_numbers.check_originals([rec])
        assert rec.detail_warning == NUMBER_CONFLICT


def test_three_line_does_not_compete_with_a_sku_caption(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src import three_lines
    product = text("SKU：", y=125) + text(SECOND, x=93, y=125)
    label = text("运单号：" + FIRST, y=29)
    rec = read(document(tmp_path, product + label + bars(FIRST)))
    assert rec.tracking_no == FIRST and rec.selected
    monkeypatch.setattr(three_lines, "page_bars", lambda *a, **kw: [FIRST])
    monkeypatch.setattr(three_lines, "rendered_address", lambda *a, **kw: "")
    _, number, _, _, conflict, _ = three_lines.extract(rec, SimpleNamespace(ocr=0, goods_warning=""))
    assert not conflict and number == FIRST


@pytest.mark.parametrize("suffix", ["/2", "_01"])
def test_parcel_suffix_is_not_truncated_in_three_line(tmp_path, monkeypatch, suffix):
    from types import SimpleNamespace
    from src import three_lines
    rec = read(document(tmp_path, text("运单号：" + FIRST + suffix, y=84)))
    monkeypatch.setattr(three_lines, "page_bars", lambda *a: [])
    monkeypatch.setattr(three_lines, "rendered_address", lambda *a: "")
    _, number, _, _, _, _ = three_lines.extract(rec, SimpleNamespace(ocr=0, goods_warning=""))
    assert not number


@pytest.mark.parametrize("parts", ["SF 1000080000021", "SF10000800 00021", "SF 1000 0800 0002 1"])
@pytest.mark.parametrize("symbol", ["", MOTHER, FIRST])
def test_spaced_carrier_prefix_never_becomes_an_unrelated_postal_number(tmp_path, parts, symbol):
    label = text("运单号：" + parts, y=427)
    path = document(tmp_path, label + (bars(symbol) if symbol else ""))
    rec = read(path)
    with LocalBook(path) as book:
        local = book.read(1, ocr=False)
    if not symbol:
        assert not rec.tracking_no and not rec.selected and not local.strong
    elif symbol == MOTHER:
        assert rec.tracking_no == MOTHER and rec.selected
        assert local.strong and local.tracking == MOTHER
    else:
        assert NUMBER_CONFLICT in rec.review_reasons and not rec.selected
        assert local.conflict and not local.strong


@pytest.mark.parametrize("label", ["库存编号", "店铺编号", "商品ID", "订单ID", "交易流水号", "取件码", "退货码", "验证码"])
def test_business_references_do_not_identify_a_waybill(tmp_path, label):
    tag = text(label + "：" + SECOND)
    assert not read(document(tmp_path, tag)).tracking_no
    rec = read(document(tmp_path, tag + bars(FIRST)))
    assert rec.tracking_no == FIRST and rec.selected and not rec.detail_warning
    rec = read(document(tmp_path, tag + bars(SECOND)))
    assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected


def resized_bar(value, width):
    """A preview scaled by the driver with a one-pixel frame at source size."""
    return narrow(value, 154, True).resize((width, 130), Image.Resampling.LANCZOS)


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize("width", [505, 618, 731, 812])
def test_resized_strip_keeps_its_internal_spaces(tmp_path, angle, width):
    code = resized_bar(FIRST, width).rotate(angle, expand=True)
    path = raster(tmp_path, code)
    rec = read(path, defer=True)
    assert rec.tracking_no == FIRST and rec.selected and not rec.detail_warning
    with LocalBook(path) as book:
        assert book.read(1, ocr=False).tracking == FIRST


@pytest.mark.parametrize("gap", [12, 17, 32, 55])
@pytest.mark.parametrize("wide_first", [True, False])
def test_resized_strip_beside_a_narrower_waybill(tmp_path, gap, wide_first):
    wide = resized_bar(FIRST, 572)
    small = narrow(SECOND, 179, True)
    left, right = (wide, small) if wide_first else (small, wide)
    pair = Image.new("L", (left.width + gap + right.width, wide.height), 255)
    pair.paste(left, (0, (wide.height - left.height) // 2))
    pair.paste(right, (left.width + gap, (wide.height - right.height) // 2))
    rec = read(raster(tmp_path, pair))
    assert rec.detail_warning == NUMBER_CONFLICT and not rec.selected


@pytest.mark.parametrize("amount", [85, 155])
def test_resized_cut_strip_never_supplies_a_number(tmp_path, amount):
    strip = resized_bar(FIRST, 618)
    left = strip.crop((0, 0, strip.width - amount, strip.height))
    right = strip.crop((amount, 0, strip.width, strip.height))
    rec = read(raster(tmp_path, left, right))
    assert not rec.tracking_no and not rec.selected


@pytest.mark.parametrize("width,other", [(505, 812), (618, 618), (812, 731)])
@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_two_resized_boxed_labels_in_adjacent_cells(tmp_path, width, other, angle):
    pair = Image.new("L", (width + other + 12, 130), 255)
    pair.paste(resized_bar(FIRST, width), (0, 0))
    pair.paste(resized_bar(SECOND, other), (width + 12, 0))
    path = tmp_path / "adjacent.png"
    pair.rotate(angle, expand=True).save(path)
    with LocalBook(path) as book:
        result = book.read(1, ocr=False)
        assert result.conflict and not result.tracking


def test_resized_adjacent_cells_need_confirmation_in_print_queue(tmp_path, monkeypatch):
    from tests.test_vector_barcodes import exercise_mixed_desk
    adjacent = Image.new("L", (812 + 12 + 505, 130), 255)
    adjacent.paste(resized_bar(SECOND, 812), (0, 0))
    adjacent.paste(resized_bar("YT0000000080003", 505), (824, 0))
    buf = BytesIO()
    adjacent.save(buf, "PNG")
    disputed = ('<Path Data="M0,0 H665 V65 H0 Z"><Path.Fill>'
                '<ImageBrush ImageSource="/pair.png" Viewbox="0,0,1329,130" ViewboxUnits="Absolute" '
                'Viewport="0,0,665,65" ViewportUnits="Absolute"/></Path.Fill></Path>')
    source = document(tmp_path, bars(FIRST), disputed)
    with ZipFile(source, "a") as z:
        z.writestr("pair.png", buf.getvalue())
    exercise_mixed_desk(tmp_path, monkeypatch, source)
