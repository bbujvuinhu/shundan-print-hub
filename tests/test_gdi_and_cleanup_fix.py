"""回归单元测试：GDI 打印防盘满裁剪/64位签名/三级兜底、XPS 重复 PrintTicket (0x80520205) 修复、
GDI 通道自动记忆，以及清理确认弹窗（必须输入「确认」）与全部历史记录安全清理。"""

from __future__ import annotations

import ctypes
import io
import os
import sys
import tempfile
import unittest
import pytest
import hashlib
from tests.approval014 import approved_output
import zipfile
from ctypes import wintypes
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw
from PySide6.QtWidgets import QApplication

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src import batch_printer, gdi_print
from src.history_db import HistoryDB
from src.models import WaybillRecord
from src.print_settings import PrinterPrintSettings, PrintSettingsStore
from src.ui.dialogs import CleanupConfirmDialog
from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    REL_PRINTTICKET,
    PageSpec,
    _build_content_types_xml,
    _build_rels_xml,
    build_reordered_xps_bytes,
)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_xps_with_page_print_ticket(path: Path, pages: int = 2) -> Path:
    """生成自带页级 PrintTicket 关系的匿名合成 XPS（模拟 MXDC 产出的双 PrintTicket 冲突场景）。"""
    parts: dict[str, bytes] = {}
    ct: dict[str, str] = {}

    parts["_rels/.rels"] = _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)])
    ct["_rels/.rels"] = CONTENT_TYPE_BY_EXT[".rels"]

    parts["FixedDocumentSequence.fdseq"] = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        f'  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        f"</FixedDocumentSequence>"
    ).encode("utf-8")
    ct["FixedDocumentSequence.fdseq"] = CONTENT_TYPE_BY_EXT[".fdseq"]

    fdoc_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<FixedDocument xmlns="{MSXPS_NS}">',
    ]
    sample_pt = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<psf:PrintTicket xmlns:psf="http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework" version="1"/>'
    )
    for i in range(1, pages + 1):
        fpage_path = f"Documents/1/Pages/{i}.fpage"
        pt_path = f"Documents/1/Metadata/Page{i}_PT.xml"
        rels_path = f"Documents/1/Pages/_rels/{i}.fpage.rels"
        parts[fpage_path] = (
            f'<FixedPage Width="816" Height="1056" xmlns="{MSXPS_NS}" xml:lang="und">'
            f'<Path Data="M 10,10 L 200,10 200,200 10,200 Z" Fill="#FF000000" />'
            f"</FixedPage>"
        ).encode("utf-8")
        ct[fpage_path] = CONTENT_TYPE_BY_EXT[".fpage"]
        parts[pt_path] = sample_pt
        ct[pt_path] = CONTENT_TYPE_BY_EXT[".xml"]
        parts[rels_path] = _build_rels_xml([(pt_path, REL_PRINTTICKET)])
        ct[rels_path] = CONTENT_TYPE_BY_EXT[".rels"]
        fdoc_lines.append(f'  <PageContent Source="/{fpage_path}" Width="816" Height="1056" />')
    fdoc_lines.append("</FixedDocument>")
    parts["Documents/1/FixedDocument.fdoc"] = "\n".join(fdoc_lines).encode("utf-8")
    ct["Documents/1/FixedDocument.fdoc"] = CONTENT_TYPE_BY_EXT[".fdoc"]
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return path


class TestGdi64BitAndDibCorrectness(unittest.TestCase):
    def test_gdi32_64bit_argtypes_and_restype_complete(self) -> None:
        gdi32 = gdi_print._get_gdi32()
        required_apis = [
            "CreateDCW",
            "DeleteDC",
            "GetDeviceCaps",
            "StartDocW",
            "EndDoc",
            "AbortDoc",
            "StartPage",
            "EndPage",
            "SetStretchBltMode",
            "SetBrushOrgEx",
            "StretchDIBits",
            "CreateCompatibleDC",
            "CreateDIBSection",
            "SelectObject",
            "DeleteObject",
            "BitBlt",
            "StretchBlt",
        ]
        for api in required_apis:
            fn = getattr(gdi32, api)
            self.assertIsNotNone(fn.argtypes, f"{api}.argtypes 必须显式声明")
            self.assertIsNotNone(fn.restype, f"{api}.restype 必须显式声明")
        self.assertEqual(gdi32.CreateDCW.restype, wintypes.HDC)
        self.assertEqual(gdi32.CreateCompatibleDC.restype, wintypes.HDC)
        self.assertEqual(gdi32.CreateDIBSection.restype, wintypes.HBITMAP)
        self.assertEqual(gdi32.SelectObject.restype, wintypes.HGDIOBJ)
        self.assertEqual(gdi32.StretchDIBits.argtypes[0], wintypes.HDC)

    def test_dib_24bpp_bottom_up_stride_and_orientation_not_inverted(self) -> None:
        # 宽度 5px（非 4 的倍数：5*3=15 -> 需补 1 字节填充到 16 字节对齐）
        im = Image.new("RGB", (5, 3), (255, 255, 255))
        # 顶行 (y=0) 放红色 (255, 0, 0)，底行 (y=2) 放蓝色 (0, 0, 255)
        for x in range(5):
            im.putpixel((x, 0), (255, 0, 0))
            im.putpixel((x, 2), (0, 0, 255))

        bmi, dib = gdi_print._pil_to_dib_24bpp(im)
        self.assertEqual(bmi.biWidth, 5)
        self.assertEqual(bmi.biHeight, 3)  # 正数表示 bottom-up
        self.assertEqual(bmi.biBitCount, 24)
        self.assertEqual(len(dib), 16 * 3)  # 每行 16 字节对齐

        # bottom-up 存储：DIB 第 0 行应为原图底行 (y=2, 蓝色 BGR = 255,0,0)
        row0 = dib[0:16]
        self.assertEqual(row0[0:3], bytes([255, 0, 0]))
        self.assertEqual(row0[15:16], b"\x00")
        # bottom-up 存储：DIB 最后一行应为原图顶行 (y=0, 红色 BGR = 0,0,255)
        row2 = dib[32:48]
        self.assertEqual(row2[0:3], bytes([0, 0, 255]))

    def test_dib_8bpp_gray_lossless_and_4byte_aligned(self) -> None:
        im = Image.new("RGB", (5, 2), (255, 255, 255))
        im.putpixel((0, 0), (10, 10, 10))  # 顶行左像素暗灰
        im.putpixel((4, 1), (200, 200, 200))  # 底行右像素浅灰
        self.assertTrue(gdi_print._is_pure_grayscale(im))

        bmi, dib = gdi_print._pil_to_dib_8bpp_gray(im)
        self.assertEqual(bmi.biWidth, 5)
        self.assertEqual(bmi.biHeight, 2)
        self.assertEqual(bmi.biBitCount, 8)
        self.assertEqual(len(dib), 8 * 2)  # 5 -> 8 字节对齐
        # bottom-up：DIB 第 0 行为原图底行 (y=1)，x=4 为 200
        self.assertEqual(dib[4], 200)
        # DIB 第 1 行为原图顶行 (y=0)，x=0 为 10
        self.assertEqual(dib[8], 10)
        # 256 级恒等灰度调色板校验
        self.assertEqual((bmi.bmiColors[123].rgbRed, bmi.bmiColors[123].rgbGreen, bmi.bmiColors[123].rgbBlue), (123, 123, 123))

    def test_clip_and_align_shrinks_oversized_letter_canvas_for_thermal_printer(self) -> None:
        # 模拟 PDD/MXDC 产出的 1726×2233 Letter 大画布，仅左上 600×968 含热敏面单内容
        big = Image.new("RGB", (1726, 2233), (255, 255, 255))
        ImageDraw.Draw(big).rectangle([0, 25, 599, 992], outline=(0, 0, 0), width=4)

        clipped, dx, dy, dw, dh = gdi_print.clip_and_align_gdi_bitmap(
            big,
            0,
            0,
            1726,
            2233,
            dev_w=607,
            dev_h=1039,
        )
        self.assertEqual((dx, dy), (0, 25))
        self.assertEqual((dw, dh), (600, 968))
        self.assertEqual(clipped.size, (600, 968))
        # 验证体积大幅下降：原 24bpp 11.57MB -> 裁剪后 24bpp 仅 1.74MB / 无损 8bpp 仅 0.58MB
        _, dib8 = gdi_print._pil_to_dib_8bpp_gray(clipped)
        self.assertLess(len(dib8), 700_000)


class TestGdiFallbackChains(unittest.TestCase):
    def test_disk_full_win32_112_reports_clear_error_and_aborts_doc(self) -> None:
        cfg = PrinterPrintSettings(dpi=203)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p1.png"
            im = Image.new("RGB", (200, 200), (255, 255, 255))
            ImageDraw.Draw(im).rectangle([10, 10, 190, 190], outline=(0, 0, 0), width=3)
            im.save(p)

            fake_gdi = mock.MagicMock()
            fake_gdi.CreateDCW.return_value = 1234
            caps = {
                gdi_print.HORZRES: 607,
                gdi_print.VERTRES: 1039,
                gdi_print.LOGPIXELSX: 203,
                gdi_print.LOGPIXELSY: 203,
                gdi_print.PHYSICALOFFSETX: 0,
                gdi_print.PHYSICALOFFSETY: 0,
            }
            fake_gdi.GetDeviceCaps.side_effect = lambda _hdc, idx: caps.get(idx, 0)
            fake_gdi.StartDocW.return_value = 55
            fake_gdi.StartPage.return_value = 1

            def _fail_disk_full(*_args):
                ctypes.set_last_error(gdi_print.ERROR_DISK_FULL)
                return 0

            fake_gdi.StretchDIBits.side_effect = _fail_disk_full
            qt_mock = mock.MagicMock()

            with mock.patch.object(gdi_print, "_prepare_devmode", return_value=None):
                res = gdi_print.print_bitmaps_via_gdi(
                    [p],
                    "MockQR368",
                    settings=cfg,
                    gdi32_lib=fake_gdi,
                    allow_qt_fallback=True,
                    qt_fallback_fn=qt_mock,
                )

            self.assertFalse(res["ok"])
            self.assertEqual(res.get("win32_error"), gdi_print.ERROR_DISK_FULL)
            self.assertIn("Win32=112", res["error"])
            self.assertIn("ERROR_DISK_FULL", res["error"])
            self.assertIn("空间不足", res["error"])
            fake_gdi.AbortDoc.assert_called_once_with(1234)
            fake_gdi.EndDoc.assert_not_called()
            # 磁盘满时不应无效重试 Qt 兜底
            qt_mock.assert_not_called()

    def test_stretchdibits_failure_falls_back_to_dibsection_bitblt(self) -> None:
        cfg = PrinterPrintSettings(dpi=203)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p1.png"
            im = Image.new("RGB", (200, 200), (255, 255, 255))
            ImageDraw.Draw(im).rectangle([10, 10, 190, 190], outline=(0, 0, 0), width=3)
            im.save(p)

            fake_gdi = mock.MagicMock()
            fake_gdi.CreateDCW.return_value = 2001
            caps = {
                gdi_print.HORZRES: 607,
                gdi_print.VERTRES: 1039,
                gdi_print.LOGPIXELSX: 203,
                gdi_print.LOGPIXELSY: 203,
                gdi_print.PHYSICALOFFSETX: 0,
                gdi_print.PHYSICALOFFSETY: 0,
            }
            fake_gdi.GetDeviceCaps.side_effect = lambda _hdc, idx: caps.get(idx, 0)
            fake_gdi.StartDocW.return_value = 66
            fake_gdi.StartPage.return_value = 1
            fake_gdi.StretchDIBits.return_value = 0  # 模拟 StretchDIBits 失败
            fake_gdi.EndPage.return_value = 1
            fake_gdi.EndDoc.return_value = 1

            with (
                mock.patch.object(gdi_print, "_prepare_devmode", return_value=None),
                mock.patch.object(gdi_print, "_blit_via_dib_section", return_value=(True, 0, "BitBlt")) as fb_mock,
            ):
                res = gdi_print.print_bitmaps_via_gdi(
                    [p],
                    "MockQR368",
                    settings=cfg,
                    gdi32_lib=fake_gdi,
                    allow_qt_fallback=False,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["job_id"], 66)
            self.assertEqual(res["render_backend"], "DIBSection+BitBlt")
            fb_mock.assert_called_once()
            fake_gdi.EndDoc.assert_called_once_with(2001)
            fake_gdi.AbortDoc.assert_not_called()

    def test_win32_gdi_failure_after_start_does_not_double_print_via_qt(self) -> None:
        cfg = PrinterPrintSettings(dpi=203)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p1.png"
            Image.new("RGB", (100, 100), (255, 255, 255)).save(p)

            fake_gdi = mock.MagicMock()
            fake_gdi.CreateDCW.return_value = 3001
            caps = {
                gdi_print.HORZRES: 607,
                gdi_print.VERTRES: 1039,
                gdi_print.LOGPIXELSX: 203,
                gdi_print.LOGPIXELSY: 203,
                gdi_print.PHYSICALOFFSETX: 0,
                gdi_print.PHYSICALOFFSETY: 0,
            }
            fake_gdi.GetDeviceCaps.side_effect = lambda _hdc, idx: caps.get(idx, 0)
            fake_gdi.StartDocW.return_value = 77
            fake_gdi.StartPage.return_value = 1
            fake_gdi.StretchDIBits.return_value = 0

            qt_mock = mock.MagicMock(
                return_value={
                    "ok": True,
                    "status": "已打印",
                    "job_id": None,
                    "channel": "GDI(Qt)",
                    "render_backend": "QtQPainter",
                    "pages_printed": 1,
                    "error": "",
                }
            )
            with (
                mock.patch.object(gdi_print, "_prepare_devmode", return_value=None),
                mock.patch.object(gdi_print, "_blit_via_dib_section", return_value=(False, 87, "BitBlt 失败")),
            ):
                res = gdi_print.print_bitmaps_via_gdi(
                    [p],
                    "MockQR368",
                    settings=cfg,
                    gdi32_lib=fake_gdi,
                    allow_qt_fallback=True,
                    qt_fallback_fn=qt_mock,
                )

            self.assertFalse(res["ok"])
            self.assertTrue(res["unknown"])
            self.assertEqual(res["job_id"], 77)
            fake_gdi.AbortDoc.assert_called_once_with(3001)
            fake_gdi.DeleteDC.assert_called_once_with(3001)
            qt_mock.assert_not_called()


@pytest.mark.usefixtures("formal_session")
class TestXpsSinglePrintTicketAndGdiMemory(unittest.TestCase):
    def test_xps_rewriter_never_emits_duplicate_page_print_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_xps = _make_xps_with_page_print_ticket(Path(tmp) / "mxdc_with_pt.xps", pages=2)
            # paper_preset="original"（即 effective_paper_mm() is None）曾触发双 REL_PRINTTICKET -> 0x80520205
            cfg = PrinterPrintSettings(paper_preset="original")
            out_bytes = build_reordered_xps_bytes(
                [PageSpec(str(src_xps), 1), PageSpec(str(src_xps), 2)],
                print_settings=cfg,
                apply_geometry=True,
            )
            with zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zf:
                pt_targets_seen: set[str] = set()
                for page_idx in (1, 2):
                    rels_xml = zf.read(f"Documents/1/Pages/_rels/{page_idx}.fpage.rels").decode("utf-8")
                    self.assertEqual(rels_xml.count(REL_PRINTTICKET), 1, f"第 {page_idx} 页必须仅有 1 条 PrintTicket 关系")
                    expected_target = f"/Metadata/Page_{page_idx}_PT.xml"
                    self.assertIn(expected_target, rels_xml)
                    self.assertNotIn(expected_target, pt_targets_seen)
                    pt_targets_seen.add(expected_target)
                # Job_PT.xml 与页级 Page_*_PT.xml 互不共享 URI
                fdoc_rels = zf.read("Documents/1/_rels/FixedDocument.fdoc.rels").decode("utf-8")
                self.assertIn("/Metadata/Job_PT.xml", fdoc_rels)
                self.assertNotIn("/Metadata/Job_PT.xml", zf.read("Documents/1/Pages/_rels/1.fpage.rels").decode("utf-8"))

    def test_0x80520205_auto_fallback_remembers_gdi_for_subsequent_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src_xps = _make_xps_with_page_print_ticket(tdir / "sample.xps", pages=1)
            store = PrintSettingsStore(tdir / "print_settings.json")
            rec = WaybillRecord(
                source_file=src_xps.name,
                source_path=str(src_xps),
                page_index=1,
                source_format="XPS",
                tracking_no="TEST000000001",
                file_sha256=hashlib.sha256(src_xps.read_bytes()).hexdigest(),
            )

            xps_calls: list[str] = []
            gdi_calls: list[str] = []

            def _fake_xps(_data, pname, **_kw):
                xps_calls.append(pname)
                return {
                    "ok": False,
                    "status": "失败",
                    "job_id": 0,
                    "error": "打印作业未完成 completion=3 0x80520205",
                }

            def _fake_gdi(_data, pname, **_kw):
                gdi_calls.append(pname)
                return {"ok": True, "status": "已打印", "job_id": 201, "channel": "GDI", "error": ""}

            with (
                mock.patch.object(batch_printer, "print_xps_bytes", side_effect=_fake_xps),
                mock.patch.object(batch_printer, "print_xps_via_gdi", side_effect=_fake_gdi),
            ):
                res1 = approved_output([rec], "QR-368BT", store=store)
                self.assertTrue(res1["ok"])
                self.assertTrue(res1["auto_prefer_gdi"])
                self.assertIn("0x80520205", res1["auto_prefer_gdi_reason"])
                self.assertEqual(len(xps_calls), 1)
                self.assertEqual(len(gdi_calls), 1)

                # PrintSettingsStore 已持久化记住 QR-368BT 走 GDI 优先
                reloaded = PrintSettingsStore(tdir / "print_settings.json")
                cfg_saved = reloaded.get("QR-368BT")
                self.assertTrue(cfg_saved.compat_gdi)
                self.assertIn("0x80520205", cfg_saved.gdi_auto_enabled_reason)

                # 第二次打印同一台热敏机：直接走 GDI，绝不再白撞 XPS！
                res2 = approved_output([rec], "QR-368BT", store=reloaded)
                self.assertTrue(res2["ok"])
                self.assertEqual(len(xps_calls), 1)  # 未增加！
                self.assertEqual(len(gdi_calls), 2)
                self.assertEqual(res2["segments"][0]["channel"], "GDI")


class TestCleanupConfirmDialogAndAllHistoryPurge(unittest.TestCase):
    def test_cleanup_confirm_dialog_requires_exact_confirm_text(self) -> None:
        _ensure_qapp()
        dlg = CleanupConfirmDialog(
            title="确认清理全部历史记录",
            summary_lines=["• 已完成任务：5 条", "• 历史操作日志：10 条"],
            warning_text="此操作不可撤销",
        )
        try:
            self.assertFalse(dlg.btn_confirm.isEnabled())
            self.assertFalse(dlg.is_confirmation_valid())

            for bad in ("", " ", "是", "确认清理", "OK", "confirm"):
                dlg.edt_confirm_text.setText(bad)
                self.assertFalse(dlg.btn_confirm.isEnabled(), f"输入 {bad!r} 不应解锁确认按钮")

            dlg.edt_confirm_text.setText(" 确认 ")
            self.assertTrue(dlg.is_confirmation_valid())
            self.assertTrue(dlg.btn_confirm.isEnabled())
        finally:
            dlg.close()

    def test_cleanup_all_history_records_clears_history_and_protects_active_workbench(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            inbox = tdir / "inbox"
            inbox.mkdir()
            active_file = inbox / "active_keep.xps"
            archived_file = inbox / "archived_delete.xps"
            active_file.write_bytes(b"ACTIVE_XPS_BYTES" * 10)
            archived_file.write_bytes(b"ARCHIVED_XPS_BYTES" * 10)

            log_csv = tdir / "print_log.csv"
            log_csv.write_text("时间,打印机,运单号,顺序,状态,备注\n2026-12-15 10:00:00,QR-368BT,TEST1,1,已打印,ok\n", encoding="utf-8-sig")

            db = HistoryDB(tdir / "history.sqlite")
            try:
                rec_active = WaybillRecord(
                    page_id="pg_active_001",
                    file_sha256="hash_active_001",
                    source_file=active_file.name,
                    source_path=str(active_file),
                    page_index=1,
                    tracking_no="YT1000000000001",
                    carrier="圆通",
                    print_status="待打印",
                )
                rec_done = WaybillRecord(
                    page_id="pg_done_001",
                    file_sha256="hash_done_001",
                    source_file=archived_file.name,
                    source_path=str(archived_file),
                    page_index=1,
                    tracking_no="YT1000000000002",
                    carrier="圆通",
                    print_status="已打印",
                )
                db.register_source_file("hash_active_001", active_file.name, str(active_file), "XPS")
                db.register_source_file("hash_done_001", archived_file.name, str(archived_file), "XPS")
                db.upsert_pages_batch([rec_active, rec_done], is_active=True)

                batch = db.begin_print_batch("idem_001", [rec_done.page_id], "QR-368BT", channel="gdi")
                db.update_batch_attempts(
                    batch["batch_id"],
                    [{"attempt_id": batch["attempts"][0]["attempt_id"],
                      "page_id": rec_done.page_id, "status": "submitted"}],
                    batch_status="submitted",
                )
                db.update_batch_verification(batch["batch_id"], verify_status="verified", log_event=False)
                db.record_printed_batch([rec_done], "QR-368BT")
                from copy import deepcopy
                stale = deepcopy(rec_done)
                stale.last_attempt_id = "a-different-submission"
                with self.assertRaisesRegex(ValueError, "已有新任务"):
                    db.archive_pages_to_completed([stale], batch_id=batch["batch_id"], printer_name="QR-368BT")
                self.assertEqual(db.count_completed_tasks(), 0)
                db.archive_pages_to_completed([rec_done], batch_id=batch["batch_id"], printer_name="QR-368BT")
                db.add_operation_log("print_submit", item_count=1, batch_id=batch["batch_id"], printer_name="QR-368BT", summary="测试打印")

                preview = db.cleanup_all_history_records(inbox, log_path=log_csv, dry_run=True)
                self.assertEqual(preview["completed_task_count"], 1)
                self.assertEqual(preview["batch_count"], 1)
                self.assertGreaterEqual(preview["operation_log_count"], 1)
                self.assertEqual(preview["history_count"], 1)
                self.assertEqual(preview["candidate_file_count"], 1)
                self.assertEqual(preview["inactive_page_count"], 1)
                # dry_run 不删除任何文件
                self.assertTrue(archived_file.is_file())
                self.assertTrue(active_file.is_file())

                res = db.cleanup_all_history_records(inbox, log_path=log_csv, dry_run=False)
                self.assertEqual(res["completed_task_count"], 1)
                self.assertEqual(res["batch_count"], 1)
                self.assertEqual(res["deleted_file_count"], 1)
                self.assertTrue(res["print_log_cleared"])

                # 归档原件已被删除，活跃工作台原件严格保留
                self.assertFalse(archived_file.is_file())
                self.assertTrue(active_file.is_file())

                # 数据库校验：所有历史表清空（操作日志仅剩 1 条新起点清理记录），活跃工作台 1 单完好无损
                active_pages = db.load_active_pages()
                self.assertEqual([r.page_id for r in active_pages], ["pg_active_001"])
                self.assertEqual(len(db.list_completed_tasks()), 0)
                self.assertEqual(len(db.list_print_batches()), 0)
                logs_after = db.list_operation_logs()
                self.assertEqual(len(logs_after), 1)
                self.assertEqual(logs_after[0]["event_type"], "cleanup")
                self.assertIn("已确认清理全部历史记录", logs_after[0]["summary"])

                # print_log.csv 仅剩表头
                csv_lines = log_csv.read_text(encoding="utf-8-sig").splitlines()
                self.assertEqual(len(csv_lines), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
