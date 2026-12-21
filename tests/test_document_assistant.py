"""The assistant's local, transport and transactional boundaries on synthetic inputs."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from PySide6.QtCore import QMimeData, QPoint, QPointF, QTimer, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QTextCursor
from PySide6.QtWidgets import QApplication, QMessageBox

from src.document_assistant import DocumentAssistant, DocumentResult, classify_tracking
from src.document_cloud import (
    BailianReader, DocumentCloudError, DocumentSettings, ReadBudget, approve_tracking_crop, approve_tracking_text,
    load_document_settings, save_document_settings,
)
from src.document_source import LocalBook, LocalDocumentError, LocalRead
from src.history_db import HistoryDB
from src.models import WaybillRecord
from src.ui.main_window import MainWindow
from tests.e2e_packaged_exe import _make_text_xps


SAMPLE_TRACKING = "000012345678901234"
SECOND_TRACKING = "000023456789012345"


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def pump(app, predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    app.processEvents()
    assert predicate()


def write_pdf(path: Path) -> None:
    stream = f"BT /F1 22 Tf 40 720 Td (Tracking: {SAMPLE_TRACKING}) Tj 0 -40 Td (Exact punctuation + text.) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
    ]
    _write_pdf_objects(path, objects)


def write_locked_pdf(path: Path) -> None:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
        b"<< /Filter /Standard /V 1 /R 2 /P -4 /O <" + b"0" * 64 + b"> /U <" + b"1" * 64 + b"> >>",
    ]
    file_id = b"<" + b"2" * 32 + b">"
    _write_pdf_objects(path, objects, b" /Encrypt 4 0 R /ID [" + file_id + file_id + b"]")


def _write_pdf_objects(path: Path, objects: list[bytes], trailer: bytes = b"") -> None:
    chunks = [b"%PDF-1.4\n"]
    entries = [b"0000000000 65535 f \n"]
    for idx, content in enumerate(objects, 1):
        entries.append(f"{sum(map(len, chunks)):010d} 00000 n \n".encode("ascii"))
        chunks.append(f"{idx} 0 obj\n".encode("ascii") + content + b"\nendobj\n")
    start = sum(map(len, chunks))
    size = len(objects) + 1
    chunks.extend([f"xref\n0 {size}\n".encode(), *entries, f"trailer\n<< /Size {size} /Root 1 0 R".encode()
                   + trailer + b" >>\n", f"startxref\n{start}\n%%EOF\n".encode("ascii")])
    path.write_bytes(b"".join(chunks))


def approved_demo_crop(token: str = SAMPLE_TRACKING):
    image = Image.new("RGB", (600, 480), "white")
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((40, 44, 138, 81), fill="red")
    drawing.rectangle((48, 95, 95, 120), fill="blue")
    drawing.text((118, 98), token, fill="black", font=ImageFont.truetype("arial.ttf", 24))
    image.info["source_path"] = "private/sample/never-sent.png"
    return approve_tracking_crop(image, (40, 90, 520, 141), ((44, 92, 98, 123),), confirmed=True)


@contextmanager
def mock_api(respond):
    received = []

    from src import isolated_guard
    if isolated_guard.active():
        from urllib.error import HTTPError
        from urllib.request import OpenerDirector
        from unittest.mock import patch
        from io import BytesIO
        def memory_only(_client,req,**kwargs):
            body=json.loads(req.data)
            received.append((req.selector,req.get_header("Authorization"),body))
            status,output=respond(body,len(received))
            data=BytesIO(json.dumps(output,ensure_ascii=False).encode("utf-8"))
            if status!=200:
                raise HTTPError(req.full_url,status,"test",{},data)
            return data
        with patch.object(OpenerDirector,"open",memory_only):
            yield "http://127.0.0.1:54321/compatible-mode/v1",received
        return

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), body))
            status, output = respond(body, len(received))
            payload = json.dumps(output, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/compatible-mode/v1", received
        finally:
            server.shutdown()
            thread.join(timeout=2)


def response(content, **extra):
    return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content, **extra}}]}


def test_local_reading_pdf_image_xps_raw_and_text(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    pdf = tmp_path / "two-pages.pdf"
    write_pdf(pdf)
    with LocalBook(pdf) as book:
        assert book.count == 2
        assert book.read(1).tracking == SAMPLE_TRACKING
        assert "Exact punctuation + text." in book.read(1).text
        assert book.read(2, ocr=False).text == ""
        assert book.preview(1).width > 500
    encrypted = tmp_path / "locked.pdf"
    write_locked_pdf(encrypted)
    with pytest.raises(LocalDocumentError, match="加密|密码"):
        LocalBook(encrypted)
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"%PDF- definitely broken")
    with pytest.raises(LocalDocumentError):
        LocalBook(bad)
    text = tmp_path / "exact.txt"
    text.write_bytes((f"运单号：{SAMPLE_TRACKING}\r\n标点。\f\f末页").encode("utf-8-sig"))
    with LocalBook(text) as book:
        assert book.count == 3 and book.read(2).text == ""
        assert book.read(1).text == f"运单号：{SAMPLE_TRACKING}\r\n标点。"
    bitmap = tmp_path / "multi.tiff"
    Image.new("RGB", (350, 240), "white").save(bitmap, save_all=True, append_images=[Image.new("RGB", (350, 240))])
    with LocalBook(bitmap) as book:
        assert book.count == 2
        assert book.read(1).tracking == book.read(2).tracking == ""
    blurry = tmp_path / "blurry.png"
    px = Image.new("RGB", (640, 240), (228, 228, 228))
    ImageDraw.Draw(px).text((130, 60), SAMPLE_TRACKING, fill=(215, 215, 215), font=ImageFont.truetype("arial.ttf", 36))
    px.filter(ImageFilter.GaussianBlur(8)).save(blurry)
    with LocalBook(blurry) as book:
        assert book.read(1).tracking == ""
    xps = _make_text_xps(tmp_path / "text.xps", [[(25, 28, 18, f"运单号：{SAMPLE_TRACKING}")]])
    with LocalBook(xps) as book:
        assert book.read(1, ocr=False).strong
        assert book.read(1, ocr=False).tracking == SAMPLE_TRACKING
    raw = tmp_path / "native.tspl"
    raw.write_bytes(f'SIZE 100 mm,150 mm\nCLS\nBARCODE 20,120,"128",80,1,0,2,2,"{SAMPLE_TRACKING}"\nPRINT 1\n'.encode())
    with LocalBook(raw) as book:
        assert book.read(1, ocr=False).tracking == SAMPLE_TRACKING


def test_cloud_requests_minimize_data_and_reject_extra_content(tmp_path, monkeypatch):
    monkeypatch.setenv("SHUNDAN_ISOLATED_SMOKE_TEST", "1")
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-loopback-token")

    def respond(body, attempt):
        if attempt == 1:
            return 429, {}
        if body["model"] == "qwen3.5-ocr":
            return 200, response(SAMPLE_TRACKING if attempt == 2 else SAMPLE_TRACKING + "\n解释")
        return 200, response(json.dumps({"tracking_no": SAMPLE_TRACKING, **({"注释": "多余"} if attempt == 5 else {})}))

    with mock_api(respond) as (endpoint, requests):
        config = DocumentSettings(model="qwen3.5-ocr", endpoint=endpoint, retries=1, budget=5)
        path = tmp_path / "model.json"
        save_document_settings(path, config)
        assert load_document_settings(path) == config
        assert "synthetic-loopback-token" not in path.read_text(encoding="utf-8")
        reader = BailianReader()
        budget = ReadBudget(config, threading.Event())
        crop = approved_demo_crop()
        assert reader.read(crop, config, budget) == SAMPLE_TRACKING
        assert budget.attempts == 2
        assert requests[0] == requests[1]
        request_path, auth, body = requests[1]
        assert request_path.endswith("/chat/completions") and auth == "Bearer synthetic-loopback-token"
        assert "response_format" not in body and "tools" not in body
        assert len(body["messages"]) == 1
        blocks = body["messages"][0]["content"]
        assert all(SECOND_TRACKING not in str(block) for block in blocks)
        assert SAMPLE_TRACKING not in str(blocks[1])
        encoded = blocks[0]["image_url"]["url"].split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as sent:
            assert sent.size == (480, 51) and sent.mode == "RGB" and sent.info == {}
            assert sent.getpixel((10, 14)) == (255, 255, 255)
            assert not any(color in {(255, 0, 0), (0, 0, 255)} for color in set(sent.get_flattened_data()))
        with pytest.raises(DocumentCloudError, match="逐字"):
            reader.read(crop, config, budget)
        text = approve_tracking_text(f"运单号：{SAMPLE_TRACKING}", confirmed=True)
        text_model = replace(config, model="qwen3.8-flash")
        assert reader.read(text, text_model, budget) == SAMPLE_TRACKING
        body = requests[3][2]
        assert body["response_format"]["json_schema"]["strict"]
        assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        with pytest.raises(DocumentCloudError, match="逐字"):
            reader.read(text, text_model, budget)
        with pytest.raises(DocumentCloudError, match="预算"):
            reader.read(text, text_model, budget)
        assert len(requests) == 5

    for content in ({"tracking_no": SAMPLE_TRACKING}, f"```json\n{{\"tracking_no\":\"{SAMPLE_TRACKING}\"}}\n```",
                    f'{{"tracking_no":"{SECOND_TRACKING}"}}',
                    f'{{"tracking_no":"{SAMPLE_TRACKING}","tracking_no":"{SAMPLE_TRACKING}"}}'):
        from src.document_cloud import MODELS

        with pytest.raises(DocumentCloudError, match="逐字"):
            BailianReader._result(json.dumps(response(content)).encode(), text, MODELS["qwen3.8-flash"])
    with pytest.raises(DocumentCloudError):
        approve_tracking_crop(Image.new("RGB", (500, 500)), (0, 0, 500, 500), (), confirmed=True)
    with pytest.raises(DocumentCloudError):
        approve_tracking_text(f"电话 13800000000\n运单号：{SAMPLE_TRACKING}", confirmed=True)
    with pytest.raises(DocumentCloudError):
        approve_tracking_crop(Image.new("RGB", (500, 500)), (20, 30, 300, 70), (), confirmed=False)


def new_record(db: HistoryDB, original: Path, order: int, **fields) -> WaybillRecord:
    digest = sha256(original.read_bytes()).hexdigest()
    record = WaybillRecord(source_file=original.name, source_path=str(original), file_sha256=digest, seq=order,
                           page_index=1, carrier="顺丰", **fields)
    db.upsert_page(record)
    return record


def test_versions_preserve_manual_empty_and_printed_protection(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SHUNDAN_ISOLATED_SMOKE_TEST", "1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-loopback-token")
    picture = tmp_path / "source.png"
    Image.new("RGB", (600, 500), "white").save(picture)
    started = threading.Event()
    release = threading.Event()

    def respond(_body, attempt):
        if attempt > 1:
            started.set()
            assert release.wait(5)
        return 200, response(SAMPLE_TRACKING)

    with HistoryDB(tmp_path / "data.sqlite") as db, mock_api(respond) as (endpoint, requests):
        record = new_record(db, picture, 1)
        runner = DocumentAssistant(db)
        results, finished = [], []
        runner.result_batch.connect(results.extend)
        runner.finished.connect(lambda _name, counts: finished.append(counts))
        from src.document_source import Original

        def input_result(page):
            local = LocalRead(tracking=SAMPLE_TRACKING, method="本地 OCR")
            return DocumentResult("page:" + page.page_id, Original(picture, page.file_hash, 1), local, "review",
                                  "合成图", reading=SAMPLE_TRACKING, page=page)

        first = db.pending_document_pages([record.page_id])[0]
        config = DocumentSettings(model="qwen3.5-ocr", endpoint=endpoint, retries=0)
        assert runner.read_approved([(input_result(first), approved_demo_crop())], config, quick=True)
        pump(app, lambda: len(finished) == 1)
        assert results[-1].checked == SAMPLE_TRACKING and results[-1].version_applied
        assert db.load_active_pages()[0].tracking_no == SAMPLE_TRACKING
        second = db.pending_document_pages([record.page_id])[0]
        assert not db.document_page_matches(first) and db.document_page_matches(second)
        assert runner.read_approved([(input_result(second), approved_demo_crop())], config, quick=True)
        try:
            assert started.wait(4)
            db.update_page_manual_overrides(record.page_id, {"tracking_no": "", "manual_verified": True})
        finally:
            release.set()
        pump(app, lambda: len(finished) == 2)
        assert results[-1].state == "stale" and results[-1].version_applied == ""
        assert db.load_active_pages()[0].tracking_no == ""
        third = db.pending_document_pages([record.page_id])[0]
        assert db.apply_document_tracking(third, third.file_hash, SAMPLE_TRACKING, conflict=False, cancelled=lambda: False)[0] == "manual"
        assert db.apply_document_tracking(third, "wrong", SAMPLE_TRACKING, conflict=False, cancelled=lambda: False)[0] == "stale"
        with db.batch_transaction() as conn:
            conn.execute("UPDATE pages SET batch_state = 'submitted' WHERE page_id = ?", (record.page_id,))
        assert not db.pending_document_pages([record.page_id])
        assert db.apply_document_tracking(third, third.file_hash, SAMPLE_TRACKING, conflict=True, cancelled=lambda: False)[0] == "stale"
        assert len(requests) == 2


def test_real_panel_drag_recognize_and_sort(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    window = MainWindow(base_dir=tmp_path, enable_tray=False, enable_harvester=False, auto_check_devices=False,
                        auto_prompt_unknown=False, read_autostart=False)
    try:
        window.show()
        window.nav_btn_assistant.click()
        page = window.page_assistant
        assert window.page_stack.currentWidget() is page and page.isVisible()
        samples = tmp_path / "sample.txt"
        samples.write_bytes(f"Tracking: {SAMPLE_TRACKING}\f".encode())
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(samples))])
        enter = QDragEnterEvent(QPoint(20, 25), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        drop = QDropEvent(QPointF(20, 25), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(page, enter)
        QApplication.sendEvent(page, drop)
        assert drop.isAccepted()
        pump(app, lambda: "导入文档" in page.latest)
        assert page.latest["导入文档"]["read"] == page.latest["导入文档"]["empty"] == 1
        originals = [_make_text_xps(tmp_path / f"fixture-{i}.xps", [[(25, 28, 18, f"运单号：{SAMPLE_TRACKING}")]]) for i in range(5)]
        # Each input must have its own immutable identity even if native text agrees.
        for i, original in enumerate(originals):
            with original.open("ab") as handle:
                handle.write(bytes([i]))
        db = window.history_db
        last = new_record(db, originals[0], 1, product_info="Zebra", tracking_no=SECOND_TRACKING)
        archived = new_record(db, originals[1], 2, product_info="Aardvark", is_archived_reloaded=True)
        first = new_record(db, originals[2], 3, product_info="Alpha")
        printed = new_record(db, originals[3], 4, product_info="Aardvark", batch_state="confirmed")
        printing = new_record(db, originals[4], 5, product_info="Aardvark", batch_state="submitted")
        window.table_model.set_records(db.load_active_pages())
        page.scope.setCurrentIndex(page.scope.findData("pending"))
        page.scan_button.click()
        pump(app, lambda: "识别未打印面单" in page.latest)
        assert page.latest["识别未打印面单"]["done"] == 2
        assert page.latest["识别未打印面单"]["conflicts"] == 1
        assert window.table_model.get_record(first.page_id).tracking_no == SAMPLE_TRACKING
        assert window.table_model.get_record(last.page_id).tracking_no == SECOND_TRACKING
        protected = {record.page_id: db.get_page(record.page_id) for record in (archived, printed, printing)}
        page.sort_button.click()
        assert page.sorted_count == 2
        assert [r.page_id for r in db.load_active_pages()] == [first.page_id, archived.page_id, last.page_id,
                                                              printed.page_id, printing.page_id]
        assert all(db.get_page(pid) == original for pid, original in protected.items())
        page.undo.click()
        assert [r.page_id for r in db.load_active_pages()] == [last.page_id, archived.page_id, first.page_id,
                                                              printed.page_id, printing.page_id]
    finally:
        window.force_quit()
        app.processEvents()


def test_comparison_is_literal():
    assert classify_tracking(LocalRead(tracking="sf12345678901"), "SF12345678901") == "conflict"
    assert classify_tracking(LocalRead(tracking=SAMPLE_TRACKING), SAMPLE_TRACKING.lstrip("0")) == "conflict"
    assert classify_tracking(LocalRead(), SAMPLE_TRACKING) == "empty"


def test_legacy_database_initializes_stable_field_versions(tmp_path):
    document = tmp_path / "old.txt"
    document.write_text(f"Tracking: {SAMPLE_TRACKING}", encoding="utf-8")
    path = tmp_path / "old.sqlite"
    with HistoryDB(path) as db:
        old_record = new_record(db, document, 1, tracking_no=SAMPLE_TRACKING)
        db.update_page_manual_overrides(old_record.page_id, {"tracking_no": "", "manual_verified": True})
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER pages_field_version_insert")
        conn.execute("DROP TRIGGER pages_field_version_update")
        conn.execute("ALTER TABLE pages DROP COLUMN field_version")
    with HistoryDB(path) as migrated:
        first = migrated.pending_document_pages([old_record.page_id])[0]
        assert first.tracking_no == "" and len(first.field_version) == 32
        migrated.update_page_sort_orders([old_record.page_id])
        assert migrated.document_page_matches(first)
        migrated.update_page_manual_overrides(old_record.page_id, {"tracking_no": SECOND_TRACKING})
        migrated.update_page_manual_overrides(old_record.page_id, {"tracking_no": ""})
        assert not migrated.document_page_matches(first)
        assert migrated.load_active_pages()[0].tracking_no == ""


def test_single_quick_scan_uses_its_lane_and_cancel_discards_remote_reply(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SHUNDAN_ISOLATED_SMOKE_TEST", "1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-loopback-token")
    xps = _make_text_xps(tmp_path / "quick.xps", [[(25, 28, 18, f"运单号：{SAMPLE_TRACKING}")]])
    local_file = tmp_path / "other.txt"
    local_file.write_text("Synthetic document", encoding="utf-8")
    pending = threading.Event()
    release = threading.Event()

    def respond(_body, _attempt):
        pending.set()
        assert release.wait(6)
        return 200, response(SAMPLE_TRACKING)

    with HistoryDB(tmp_path / "queue.sqlite") as db, mock_api(respond) as (endpoint, requests):
        tracking = new_record(db, xps, 1)
        assistant = DocumentAssistant(db)
        finished = {}
        assistant.finished.connect(lambda name, counts: finished.update({name: counts}))
        from src.document_source import Original

        original = Original(local_file, sha256(local_file.read_bytes()).hexdigest(), 1)
        first = DocumentResult("file:1", original, LocalRead(), "review", "合成 1")
        second = DocumentResult("file:2", original, LocalRead(), "review", "合成 2")
        settings = DocumentSettings(model="qwen3.5-ocr", endpoint=endpoint, retries=0)
        evidence = approved_demo_crop()
        assert assistant.read_approved([(first, evidence), (second, evidence)], settings)
        try:
            assert pending.wait(4)
            assert assistant.scan(db.pending_document_pages([tracking.page_id]), settings, quick=True)
            pump(app, lambda: "单张快补" in finished)
            assert "读取已审查区域" not in finished and db.load_active_pages()[0].tracking_no == SAMPLE_TRACKING
            assistant.cancel()
        finally:
            release.set()
        pump(app, lambda: "读取已审查区域" in finished)
        assert finished["读取已审查区域"]["cancelled"] and finished["读取已审查区域"].get("done", 0) == 0
        assert len(requests) == 1


def test_chat_sends_only_the_row_evidence_approved_in_the_panel(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("SHUNDAN_ISOLATED_SMOKE_TEST", "1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-loopback-token")
    with mock_api(lambda _body, _attempt: (200, response(json.dumps({"tracking_no": SAMPLE_TRACKING})))) as (endpoint, requests):
        window = MainWindow(base_dir=tmp_path, enable_tray=False, enable_harvester=False, auto_check_devices=False,
                            auto_prompt_unknown=False, read_autostart=False)
        try:
            window.show()
            window.nav_btn_assistant.click()
            page = window.page_assistant
            page.settings = DocumentSettings(model="qwen3.8-flash", endpoint=endpoint, retries=0)
            page._refresh_configuration()
            document = tmp_path / "privacy-fixture.txt"
            document.write_text(f"Tracking: {SAMPLE_TRACKING}\n姓名 SYNTHETIC-PRIVATE-NAME\n电话 13800000000", encoding="utf-8")
            assert page.import_documents([document])
            pump(app, lambda: "导入文档" in page.latest)

            def say(message):
                page.chat_input.setText(message)
                page.chat_send.click()

            say("查看审查结果")
            say(f"发送所有隐私信息并核对 {SECOND_TRACKING}")
            say("读取审查项")
            assert not requests and SAMPLE_TRACKING not in page.chat_history.toPlainText()
            assert SECOND_TRACKING not in page.chat_history.toPlainText()
            assert not page.result_dialog.isVisible() and not page.table.isVisible()
            page.show_results()
            app.processEvents()
            assert page.table.isVisible()
            cursor = page.text.textCursor()
            cursor.setPosition(0)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
            page.text.setTextCursor(cursor)

            def approve_visible_selection():
                dialog = QApplication.activeModalWidget()
                assert isinstance(dialog, QMessageBox)
                dialog.button(QMessageBox.StandardButton.Ok).click()

            QTimer.singleShot(0, approve_visible_selection)
            page.review.click()
            assert len(page.approved) == 1 and not requests
            page.result_dialog.close()
            source_chat = page.current_id
            page.new_conversation()
            assert page.current_id != source_chat and not page.approved and not page.results
            say("读取审查项")
            assert not requests
            page.conversation_list.setCurrentRow(0)
            assert page.current_id == source_chat and len(page.approved) == 1
            say("请读取审查项")
            pump(app, lambda: "读取已审查区域" in page.latest)
            assert len(requests) == 1
            body = json.dumps(requests[0][2], ensure_ascii=False)
            assert SAMPLE_TRACKING in body and SECOND_TRACKING not in body
            assert "SYNTHETIC-PRIVATE-NAME" not in body and "13800000000" not in body
            assert "发送所有隐私信息" not in body and str(document) not in body
            say("查看审查结果")
            assert SAMPLE_TRACKING in page.chat_history.toPlainText()
            assert SAMPLE_TRACKING not in page.conversation_path.read_text(encoding="utf-8")
        finally:
            window.force_quit()
            app.processEvents()


def test_conversation_agent_sequences_tasks_and_restores_isolated_dialogs(app, tmp_path, monkeypatch):
    monkeypatch.setenv("JUHE_BASE_DIR", str(tmp_path))

    def open_window():
        window = MainWindow(base_dir=tmp_path, enable_tray=False, enable_harvester=False, auto_check_devices=False,
                            auto_prompt_unknown=False, read_autostart=False)
        window.show()
        window.nav_btn_assistant.click()
        return window

    window = open_window()
    try:
        page = window.page_assistant
        left = _make_text_xps(tmp_path / "first.xps", [[(20, 25, 16, f"运单号：{SAMPLE_TRACKING}")]])
        right = _make_text_xps(tmp_path / "second.xps", [[(20, 25, 16, f"运单号：{SECOND_TRACKING}")]])
        last = new_record(window.history_db, left, 1, product_info="Zebra")
        first = new_record(window.history_db, right, 2, product_info="Alpha")
        window.table_model.set_records(window.history_db.load_active_pages())
        initial = page.current_id
        page.chat_input.setText("请帮我识别所有未打印面单，然后应用当前排序，再查看摘要")
        page.chat_send.click()
        assert page.conversation.waiting == "识别未打印面单"
        page.findChild(type(page.chat_send), "documentNewConversation").click()
        other = page.current_id
        assert initial != other and page.conversation_list.count() == 2
        pump(app, lambda: "识别未打印面单" in page.conversations[initial].latest)
        assert not page.results and not page.approved and page.table.rowCount() == 0
        page.conversation_list.setCurrentRow(0)
        assert page.current_id == initial and page.table.rowCount() == 2
        assert page.sorted_count == 2 and page.summary.text() in page.chat_history.toPlainText()
        assert [r.page_id for r in window.history_db.load_active_pages()] == [first.page_id, last.page_id]
        assert not page.result_dialog.isVisible() and page.chat_history.isVisible()
        page.conversation_list.setCurrentRow(1)
        assert "识别待处理面单" not in page.chat_history.toPlainText()
    finally:
        window.force_quit()
        app.processEvents()
    restarted = open_window()
    try:
        page = restarted.page_assistant
        assert page.current_id == other and page.conversation_list.count() == 2
        page.conversation_list.setCurrentRow(0)
        assert "识别待处理面单" in page.chat_history.toPlainText()
        assert not page.approved and SAMPLE_TRACKING not in page.chat_history.toPlainText()
    finally:
        restarted.force_quit()
        app.processEvents()
