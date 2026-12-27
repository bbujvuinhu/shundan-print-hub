"""Offline component smoke. Run with the locked main interpreter and a staged ocr_pack."""
from __future__ import annotations

import ast
from io import BytesIO
import os
from pathlib import Path
import runpy
import ssl
import sys
from tempfile import TemporaryDirectory

from runtime_check import check_environment, check_dist


ROOT = Path(__file__).resolve().parents[1]


def check_qt():
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QFontDatabase, QFontMetrics, QPainter, QPdfWriter
    from PySide6.QtPdf import QPdfDocument
    from PySide6.QtWidgets import QApplication

    # No direct registration or raw font file path in the desktop application.
    for file in [ROOT / "main.py", *(ROOT / "src").rglob("*.py")]:
        tree = ast.parse(file.read_text("utf-8-sig"))
        for node in ast.walk(tree):
            symbols = (getattr(node, "id", ""), getattr(node, "attr", ""), getattr(node, "name", ""))
            if {"addApplicationFont", "addApplicationFontFromData", "QRawFont", "FontLoader"} & set(symbols):
                raise ValueError(f"Review custom font source in {file.name}")
    runpy.run_path(str(ROOT / "packaging/qt_fonts.py"))
    # Sentinels must never reach Qt's native font loaders.
    assert QFontDatabase.addApplicationFont(object()) == -1
    assert QFontDatabase.addApplicationFontFromData(object()) == -1
    app = QApplication([])
    assert QFontMetrics(app.font()).horizontalAdvance("顺单 038") > 0
    with TemporaryDirectory() as tmp:
        target = str(Path(tmp) / "synthetic.pdf")
        pdf = QPdfWriter(target)
        painter = QPainter(pdf)
        painter.drawText(100, 400, "Synthetic 038")
        painter.end()
        del painter, pdf
        doc = QPdfDocument()
        assert doc.load(target) == QPdfDocument.Error.None_
        assert doc.pageCount() == 1 and not doc.render(0, QSize(300, 420)).isNull()
        doc.close()
        del doc
    print("Qt font policy, installed font metrics and one-page PDF render PASS")


def main(pack):
    import zxingcpp
    import openpyxl
    from PIL import Image, ImageDraw, ImageFont
    from src.ocr_engine import OcrEngineManager
    from src import ocr_choice

    check_environment("main")
    check_dist(pack, "ocr")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    sheet = openpyxl.Workbook()
    sheet.active["A1"] = "合成 038"
    stream = BytesIO()
    sheet.save(stream)
    stream.seek(0)
    assert openpyxl.load_workbook(stream).active["A1"].value == "合成 038"
    code = zxingcpp.create_barcode("SYNTHETIC-038", zxingcpp.BarcodeFormat.QRCode)
    assert zxingcpp.read_barcode(zxingcpp.write_barcode_to_image(code, scale=4)).text == "SYNTHETIC-038"
    print("TLS client defaults, XLSX and QR roundtrip PASS")
    check_qt()
    image = Image.new("RGB", (640, 140), "white")
    ImageDraw.Draw(image).text((40, 28), "TEST 123456", fill="black", font=ImageFont.load_default(size=56))
    manager = OcrEngineManager()
    try:
        def recognize():
            result = manager.recognize_pil(image, allow_winrt_fallback=False, use_cls=True)
            assert result.ok and result.engine_id == "rapidocr_pack"
            assert "123456" in "".join(x.text for x in result.items).replace(" ", "")
        recognize()
        with TemporaryDirectory() as folder:
            candidate = ocr_choice.stage(pack, Path(folder), (pack / ocr_choice.NAME).read_bytes())
            try:
                manager.switch_candidate(candidate)
                recognize()
                assert manager.candidate == candidate
            finally:
                manager.switch_candidate(None)
        recognize()
        print("Frozen CPU OCR v4 -> v3/v4 -> v4 synthetic image PASS")
    finally:
        manager.shutdown()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    sys.path.insert(0, str(ROOT))
    target = Path(sys.argv[1]).resolve(strict=True)
    os.environ.update(SHUNDAN_OCR_PACK_DIR=str(target), QT_QPA_PLATFORM="offscreen",
                      SHUNDAN_DISABLE_WINRT_OCR="1", CUDA_VISIBLE_DEVICES="-1",
                      OPENCV_OPENCL_RUNTIME="disabled")
    main(target)
