"""Publishing must not include private material or lose hold of a print job."""
from io import BytesIO
from pathlib import Path
import runpy
import sqlite3
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

from src import continuity, priority
from src.mdparse import WaybillRecord, parse_file
from src.sample_exporter import export_sample_package
from src.ui import update_dialog, vault_dialog

ROOT = Path(__file__).resolve().parents[1]


def test_public_sample_never_includes_sibling_documents(tmp_path):
    rows = parse_file(ROOT / "assets/drill/1.xps", enable_ocr=False)
    assert len(rows) >= 2
    rec = rows[1]
    rec.source_file = "synthetic-private-file.xps"
    rec.recipient = "合成收件人"
    rec.address = "样例新区示例路"
    out, count = export_sample_package([rec], tmp_path / "sample.zip")
    assert count == 1
    with ZipFile(out) as z:
        assert set(z.namelist()) == {"pages/001.xps", "manifest.json"}
        index = z.read("manifest.json").decode()
        for forbidden in (rec.address, rec.recipient, rec.source_file, rec.tracking_no):
            assert forbidden and forbidden not in index
        with ZipFile(BytesIO(z.read("pages/001.xps"))) as page:
            assert len([n for n in page.namelist() if n.endswith(".fpage")]) == 1
            xml = b"".join(page.read(name) for name in page.namelist() if name.endswith(".fpage"))
            assert rec.tracking_no.encode() in xml and rows[0].tracking_no.encode() not in xml
    before = out.read_bytes()
    rec.file_sha256 = "0" * 64
    with pytest.raises((ValueError, RuntimeError)):
        export_sample_package([rows[0], rec], out)
    assert out.read_bytes() == before


def test_export_respects_privacy_preference():
    rec = WaybillRecord(recipient="测试甲", privacy_phone="13800138000", address="示例市演练街道88号",
                        tracking_no="000000000000123456")
    private = dict(zip(priority.HEADERS, priority.detail(1, rec)))
    full = dict(zip(priority.HEADERS, priority.detail(1, rec, redact_pii=False)))
    for column in ("收件人", "地址", "隐私电话"):
        assert full[column] and full[column] != private[column]
    assert full["运单号"] == private["运单号"] == rec.tracking_no


def test_missing_original_must_be_confirmed_and_not_in_use():
    c = sqlite3.connect(":memory:")
    try:
        c.executescript("""
            CREATE TABLE pages(page_id, file_hash, is_active, batch_state);
            CREATE TABLE print_batches(batch_id, verify_status);
            CREATE TABLE print_attempts(batch_id, page_id, status);
            INSERT INTO pages VALUES('p','hash',0,'confirmed');
        """)
        assert continuity.archived_only(c, "hash")
        assert not continuity.archived_only(c, "absent")
        c.execute("UPDATE pages SET is_active=1")
        assert not continuity.archived_only(c, "hash")
        c.execute("UPDATE pages SET is_active=0, batch_state='pending'")
        assert not continuity.archived_only(c, "hash")
        c.execute("UPDATE pages SET batch_state='confirmed'")
        for status in ("submitted", "unknown", "submitting"):
            c.execute("DELETE FROM print_attempts")
            c.execute("INSERT INTO print_attempts VALUES ('b','p',?)", (status,))
            assert not continuity.archived_only(c, "hash")
    finally:
        c.close()


def test_storage_switch_only_after_shutdown(monkeypatch):
    window, switch = MagicMock(), MagicMock()
    window._version_change = False
    window.page_assistant.jobs.busy = window.page_assistant.tasks.job = False
    window.page_thermal.preview = None
    monkeypatch.setattr(continuity, "switch", switch)
    monkeypatch.setattr(update_dialog, "busy", lambda w: True)
    assert not vault_dialog.switch_after_close(window, "copy")
    window.close.assert_not_called()
    monkeypatch.setattr(update_dialog, "busy", lambda w: False)
    window.close.return_value = False
    assert not vault_dialog.switch_after_close(window, "copy")
    assert not window._version_change and not window._force_quit
    switch.assert_not_called()
    window.close.return_value = True
    assert vault_dialog.switch_after_close(window, "copy")
    switch.assert_called_once_with("copy")


def test_public_build_rejects_stray_or_replaced_samples(tmp_path):
    mod = runpy.run_path(str(ROOT / "packaging/public_files.py"))
    for filename, _ in mod["assets"](ROOT):
        path = Path(filename)
        copy = tmp_path / "_internal" / path.relative_to(ROOT)
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(path.read_bytes())
    mod["check_dist"](tmp_path)
    extra = tmp_path / "_internal/assets/drill/unlisted.xps"
    extra.write_bytes(b"dummy")
    with pytest.raises(ValueError, match="Unlisted"):
        mod["check_dist"](tmp_path)
    extra.unlink()
    (extra.parent / "1.xps").write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unexpected change"):
        mod["check_dist"](tmp_path)


@pytest.mark.parametrize("source,staged,allowed", [
    (b"patched", b"wheel", True),
    (b"wheel", b"wheel", False),
    (b"damaged", b"wheel", False),
    (b"patched", b"unexpected", False),
])
def test_patched_gui_only_in_new_build(tmp_path, source, staged, allowed):
    """No wheel fallback or mutation of the supplied file."""
    import hashlib

    helpers = runpy.run_path(str(ROOT / "packaging/runtime_check.py"))
    load = helpers["read_gui"]
    stage = helpers["stage_gui"]
    vendor = hashlib.sha256(b"wheel").hexdigest()
    approved = hashlib.sha256(b"patched").hexdigest()
    assert helpers["WHEEL_GUI"] != helpers["MAIN"]["PySide6/Qt6Gui.dll"]
    supplied = tmp_path / "Qt6Gui.dll"
    supplied.write_bytes(source)
    target = tmp_path / "out" / "_internal" / "PySide6" / "Qt6Gui.dll"
    target.parent.mkdir(parents=True)
    target.write_bytes(staged)

    def build():
        data = load(supplied, expected=approved)
        stage(tmp_path / "out", data, original=vendor)

    if allowed:
        build()
    else:
        with pytest.raises(ValueError, match="Qt6Gui"):
            build()
    assert supplied.read_bytes() == source
    assert target.read_bytes() == (source if allowed else staged)
