"""Milestone 1 核心验收单元测试：
1. 不可变 page_id 稳定性、SQLite WAL 500 单批量事务导入速度与正确性、清空后未打印同哈希可重载（不锁死）
2. print_batches / print_attempts 幂等保护、submitting 模拟崩溃重启转 unknown、人工 reconcile_batch（确认出纸 vs 未出纸重打）
3. GDI 通道与 XPS 重写器绝不双重叠加偏移/缩放/份数（含 XPS 失败回退 GDI 与校准页）+ GDI 失败调 AbortDoc 而非 EndDoc
4. 筛选态 QueueController：隐藏行不纳入打印、hidden_selected_count 准确、筛选下移动行按可见相邻交换、扫码返回全部重复匹配
5. 防串栏与安全默认勾选：URL+合法条码仅取合法运单号、仅 URL/分拣短码拦截、.wdp 优雅降级、订单号标签防误撞、异常单默认 selected=False
6. rules/*.json order + descending=True 未命中项不翻到最前；TSPL 共享 SIZE/GAP 头自动注入 & 含二进制 BITMAP 中文不乱码；单实例互斥锁
"""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from tests.approval014 import approved_output
import pytest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw
import zxingcpp

from src import batch_printer, gdi_print
from src.carriers import identify_carrier_and_tracking, is_valid_tracking_no
from src.history_db import (
    HistoryDB,
    IdempotencyConflictError,
    compute_file_sha256,
)
from src.mdparse import parse_file
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_HISTORY,
    DUPLICATE_KIND_SESSION,
    SOURCE_STATUS_ACTIVE,
    SOURCE_STATUS_CLEARED,
    SOURCE_STATUS_PRINTED,
    WaybillRecord,
    apply_safety_review_policy,
    make_page_id,
)
from src.print_settings import PrinterPrintSettings
from src.queue_controller import QueueController
from src.raw_parser import concat_raw_records, parse_raw_bytes
from src.rule_engine import JsonRuleLevel, apply_json_levels, load_rules_from_dir
from src.single_instance import SingleInstanceGuard, make_instance_mutex_name
from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    REL_REQUIRED_RES,
    _build_content_types_xml,
    _build_rels_xml,
    build_calibration_xps_bytes,
    build_reordered_xps_bytes,
)


def _build_multi_barcode_image_xps(
    output_path: Path,
    barcodes: list[tuple[str, zxingcpp.BarcodeFormat, bool]],
    *,
    width_dip: str = "287.24",
    height_dip: str = "491.34",
) -> Path:
    """构造无文字层图片 XPS，可放入多个条码（含二维码 URL、旋转 90° 一维码等）。"""
    canvas = Image.new("RGB", (900, 1200), (255, 255, 255))
    y_cursor = 50
    for text, fmt, rotate_90 in barcodes:
        bc = zxingcpp.create_barcode(text, fmt)
        zimg = bc.to_image(scale=4 if fmt == zxingcpp.BarcodeFormat.QRCode else 3)
        pil_bc = Image.frombytes("L", (zimg.shape[1], zimg.shape[0]), memoryview(zimg).tobytes()).convert("RGB")
        if rotate_90:
            pil_bc = pil_bc.rotate(90, expand=True)
        bx = max(20, (canvas.width - pil_bc.width) // 2)
        canvas.paste(pil_bc, (bx, y_cursor))
        y_cursor += pil_bc.height + 60

    png_buf = io.BytesIO()
    canvas.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    return _wrap_single_image_as_xps(output_path, "Documents/1/Resources/Images/page1.png", png_bytes, ".png", width_dip, height_dip)


def _wrap_single_image_as_xps(
    output_path: Path,
    img_part: str,
    img_bytes: bytes,
    ext: str,
    width_dip: str = "287.24",
    height_dip: str = "491.34",
) -> Path:
    fpage = (
        f'<FixedPage Width="{width_dip}" Height="{height_dip}" xmlns="{MSXPS_NS}" xml:lang="und">\n'
        f'  <Path Data="M 0,0 L {width_dip},0 {width_dip},{height_dip} 0,{height_dip} Z">\n'
        f'    <Path.Fill>\n'
        f'      <ImageBrush ImageSource="/{img_part}" Viewbox="0,0,900,1200" ViewboxUnits="Absolute" '
        f'Viewport="0,0,{width_dip},{height_dip}" ViewportUnits="Absolute" />\n'
        f'    </Path.Fill>\n'
        f'  </Path>\n'
        f'</FixedPage>'
    ).encode("utf-8")
    fdoc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocument xmlns="{MSXPS_NS}">\n'
        f'  <PageContent Source="/Documents/1/Pages/1.fpage" Width="{width_dip}" Height="{height_dip}" />\n'
        '</FixedDocument>'
    ).encode("utf-8")
    fdseq = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        '</FixedDocumentSequence>'
    ).encode("utf-8")
    parts = {
        "_rels/.rels": _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]),
        "FixedDocumentSequence.fdseq": fdseq,
        "Documents/1/FixedDocument.fdoc": fdoc,
        "Documents/1/Pages/1.fpage": fpage,
        "Documents/1/Pages/_rels/1.fpage.rels": _build_rels_xml([(img_part, REL_REQUIRED_RES)]),
        img_part: img_bytes,
    }
    ct = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
        "Documents/1/Pages/1.fpage": CONTENT_TYPE_BY_EXT[".fpage"],
        "Documents/1/Pages/_rels/1.fpage.rels": CONTENT_TYPE_BY_EXT[".rels"],
        img_part: CONTENT_TYPE_BY_EXT[ext],
    }
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return output_path


def _make_text_xps(output_path: Path, tracking_nos: list[str]) -> Path:
    font_uri = "/Documents/1/Resources/Fonts/AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE.odttf"
    width, height = "287.24", "491.34"
    page_contents: list[str] = []
    ct_map = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
        font_uri.lstrip("/"): CONTENT_TYPE_BY_EXT[".odttf"],
    }
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, tn in enumerate(tracking_nos, start=1):
            fpage = (
                f'<FixedPage Width="{width}" Height="{height}" xmlns="{MSXPS_NS}" xml:lang="und">'
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="12" OriginX="15" OriginY="40" UnicodeString="顺丰速运 95338" />'
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="12" OriginX="15" OriginY="70" UnicodeString="{tn}" />'
                f'</FixedPage>'
            ).encode("utf-8")
            zf.writestr(f"Documents/1/Pages/{idx}.fpage", fpage)
            zf.writestr(
                f"Documents/1/Pages/_rels/{idx}.fpage.rels",
                _build_rels_xml([(font_uri, REL_REQUIRED_RES)]),
            )
            page_contents.append(f'  <PageContent Source="/Documents/1/Pages/{idx}.fpage" Width="{width}" Height="{height}" />')
            ct_map[f"Documents/1/Pages/{idx}.fpage"] = CONTENT_TYPE_BY_EXT[".fpage"]
            ct_map[f"Documents/1/Pages/_rels/{idx}.fpage.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
        zf.writestr("_rels/.rels", _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]))
        zf.writestr(
            "FixedDocumentSequence.fdseq",
            f'<?xml version="1.0" encoding="UTF-8"?><FixedDocumentSequence xmlns="{MSXPS_NS}"><DocumentReference Source="/Documents/1/FixedDocument.fdoc" /></FixedDocumentSequence>',
        )
        zf.writestr(
            "Documents/1/FixedDocument.fdoc",
            f'<?xml version="1.0" encoding="UTF-8"?><FixedDocument xmlns="{MSXPS_NS}">' + "".join(page_contents) + "</FixedDocument>",
        )
        zf.writestr(font_uri.lstrip("/"), b"FAKE-FONT")
        zf.writestr("[Content_Types].xml", _build_content_types_xml(ct_map))
    return output_path


class TestPageIdAndWalPersistence(unittest.TestCase):
    def test_page_id_stability_wal_500_batch_and_clear_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            xps_path = _make_text_xps(tmp_dir / "two_pages.xps", ["SF1000000000001", "SF1000000000002"])
            sha = compute_file_sha256(xps_path)

            # 1. 不可变 page_id 跨重复解析完全一致（0-based index）
            recs_a = parse_file(xps_path)
            recs_b = parse_file(xps_path)
            self.assertEqual(recs_a[0].page_id, f"pg_{sha[:16]}_0000")
            self.assertEqual(recs_a[1].page_id, f"pg_{sha[:16]}_0001")
            self.assertEqual([r.page_id for r in recs_a], [r.page_id for r in recs_b])

            db_path = tmp_dir / "history.sqlite"
            with HistoryDB(db_path) as db:
                # 2. 验证 WAL 模式开启
                self.assertEqual(db.get_journal_mode(), "wal")

                # 3. 500 单单事务批量导入性能与正确性验证
                bulk_records: list[WaybillRecord] = []
                base_sha = "a1b2c3d4e5f60708" * 4
                for i in range(500):
                    rec = WaybillRecord(
                        seq=i + 1,
                        orig_order=i + 1,
                        source_file="bulk500.xps",
                        source_path=str(xps_path),
                        page=i + 1,
                        page_index=i + 1,
                        carrier="顺丰",
                        tracking_no=f"SF202600000{i:04d}",
                        file_sha256=base_sha,
                        page_id=make_page_id(base_sha, i),
                    )
                    bulk_records.append(rec)

                t0 = time.perf_counter()
                inserted = db.record_received_batch(bulk_records)
                elapsed = time.perf_counter() - t0
                self.assertEqual(inserted, 500)
                self.assertLess(elapsed, 3.0, f"500 单单事务批量导入耗时过长: {elapsed:.3f}s")

                # 4. 严格拒绝分拣码/空单号/URL 写入 waybill_history
                self.assertEqual(db.record_received(tracking_no=""), 0)
                self.assertEqual(db.record_received(tracking_no="646-P06-00-229"), 0)
                self.assertEqual(db.record_received(tracking_no="https://example.com/123456"), 0)
                self.assertIsNone(db.query_tracking_summary("646-P06-00-229"))

                # 5. 清空列表后未打印同哈希原件可重新导入（不再永久锁死）
                active_hashes: set[str] = set()
                dec1 = db.check_source_file_load_status(sha, active_session_hashes=active_hashes)
                self.assertEqual(dec1.action, "load_new")
                db.register_source_file(sha, xps_path.name, str(xps_path), status=SOURCE_STATUS_ACTIVE)
                active_hashes.add(sha)

                # 当前活跃会话内重复拖入 -> skip_active
                dec_dup = db.check_source_file_load_status(sha, active_session_hashes=active_hashes)
                self.assertEqual(dec_dup.action, "skip_active")

                # 清空工作台 -> 未打印文件标为 cleared
                cleared_cnt = db.mark_unprinted_source_files_cleared(list(active_hashes))
                self.assertEqual(cleared_cnt, 1)
                active_hashes.clear()
                sf_row = db.get_source_file_by_hash(sha)
                self.assertEqual(sf_row["status"], SOURCE_STATUS_CLEARED)

                # 再次导入同一未打印原件 -> 允许 reload_cleared！
                dec_reload = db.check_source_file_load_status(sha, active_session_hashes=active_hashes)
                self.assertEqual(dec_reload.action, "reload_cleared")
                self.assertFalse(dec_reload.already_printed)

                # 标记为已打印后再载入 -> 返回 reload_printed 且 already_printed=True，绝不静默丢弃
                db.mark_source_files_printed([sha])
                sf_printed = db.get_source_file_by_hash(sha)
                self.assertEqual(sf_printed["status"], SOURCE_STATUS_PRINTED)
                dec_printed = db.check_source_file_load_status(sha, active_session_hashes=active_hashes)
                self.assertEqual(dec_printed.action, "reload_printed")
                self.assertTrue(dec_printed.already_printed)

                # 6. 人工核正覆盖值 + 排序权重跨重启恢复
                db.update_page_manual_overrides(bulk_records[0].page_id, {"carrier": "中通", "sku": "MANUAL-SKU-1"})
                db.update_page_sort_orders([bulk_records[1].page_id, bulk_records[0].page_id])

            # 重新打开 DB 验证队列与人工覆盖持久恢复
            with HistoryDB(db_path) as db2:
                loaded = db2.load_active_pages()
                self.assertEqual(len(loaded), 500)
                self.assertEqual(loaded[0].page_id, bulk_records[1].page_id)
                self.assertEqual(loaded[1].page_id, bulk_records[0].page_id)
                self.assertEqual(loaded[1].carrier, "中通")
                self.assertEqual(loaded[1].sku, "MANUAL-SKU-1")


class TestPrintBatchIdempotencyAndCrashRecovery(unittest.TestCase):
    def test_idempotency_crash_recovery_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.sqlite"
            sha = "1234567890abcdef" * 4
            r1 = WaybillRecord(
                seq=1, page=1, page_index=1, carrier="顺丰", tracking_no="SF3000000000001",
                source_file="f.xps", source_path="f.xps", file_sha256=sha,
                page_id=make_page_id(sha, 0),
            )
            r2 = WaybillRecord(
                seq=2, page=2, page_index=2, carrier="顺丰", tracking_no="SF3000000000002",
                source_file="f.xps", source_path="f.xps", file_sha256=sha,
                page_id=make_page_id(sha, 1),
            )

            with HistoryDB(db_path) as db:
                db.register_source_file(sha, "f.xps", "f.xps")
                db.record_received_batch([r1, r2])

                # 1. 开启批次（submitting）
                b1 = db.begin_print_batch("idem-key-001", [r1.page_id, r2.page_id], "Thermal-1", channel="xps")
                self.assertEqual(b1["status"], "submitting")
                self.assertEqual(len(b1["attempts"]), 2)
                with db.batch_transaction() as c:
                    for seq, record in enumerate((r1, r2), 1):
                        c.execute("INSERT INTO run_source(run,seq,pid,wave,origin,channel) VALUES(?,?,?,?,?,?)",
                                  (b1["batch_id"], seq, record.page_id, "合成", "demo.xps", "xps"))

                # 2. 相同 idempotency_key 重复提交被严格拒绝
                with self.assertRaises(IdempotencyConflictError):
                    db.begin_print_batch("idem-key-001", [r1.page_id, r2.page_id], "Thermal-1", channel="xps")

                # 模拟进程崩溃退出（未调用 update_batch_attempts 直接关闭连接）

            # 3. 进程重启，调用 recover_interrupted_batches()
            with HistoryDB(db_path) as db_restarted:
                recovered = db_restarted.recover_interrupted_batches()
                self.assertEqual(len(recovered), 1)
                self.assertEqual(recovered[0]["batch_id"], b1["batch_id"])
                self.assertEqual(recovered[0]["status"], BATCH_STATE_UNKNOWN)
                self.assertTrue(all(a["status"] == BATCH_STATE_UNKNOWN for a in recovered[0]["attempts"]))

                # 加载工作台页面：处于 unknown 状态且强制取消默认勾选、标 needs_review
                pages_loaded = db_restarted.load_active_pages()
                self.assertTrue(all(p.batch_state == BATCH_STATE_UNKNOWN for p in pages_loaded))
                self.assertTrue(all(not p.selected and p.needs_review for p in pages_loaded))

                # 4a. 人工核对第一页确认已出纸（按 attempt_id 精细核对）
                att1_id = recovered[0]["attempts"][0]["attempt_id"]
                att2_id = recovered[0]["attempts"][1]["attempt_id"]
                rec_res1 = db_restarted.reconcile_batch(b1["batch_id"], "confirmed", attempt_ids=[att1_id])
                self.assertEqual(rec_res1["attempts"][0]["status"], BATCH_STATE_CONFIRMED)
                self.assertEqual(rec_res1["attempts"][1]["status"], BATCH_STATE_UNKNOWN)
                summary1 = db_restarted.query_tracking_summary("SF3000000000001")
                self.assertIsNotNone(summary1)
                self.assertEqual(summary1.print_count, 1)

                # 4b. 人工核对第二页未出纸（允许重新勾选重打，但保持 selected=0 绝不自动重打）
                rec_res2 = db_restarted.reconcile_batch(b1["batch_id"], "not_printed", attempt_ids=[att2_id])
                self.assertEqual(rec_res2["attempts"][1]["status"], BATCH_STATE_FAILED)
                self.assertEqual(rec_res2["status"], "partial_failed")
                p2_row = db_restarted.get_page(r2.page_id)
                self.assertEqual(p2_row["batch_state"], BATCH_STATE_PENDING)
                self.assertEqual(p2_row["selected"], 0)
                summary2 = db_restarted.query_tracking_summary("SF3000000000002")
                self.assertEqual(summary2.print_count, 0)

                # 5. 全批次核对为 not_printed (failed) 后，允许以相同 idempotency_key 重新提交
                b2 = db_restarted.begin_print_batch("idem-key-retry", [r2.page_id], "Thermal-1", channel="gdi")
                db_restarted.recover_interrupted_batches()
                db_restarted.reconcile_batch(b2["batch_id"], "not_printed")
                b2_retry = db_restarted.begin_print_batch("idem-key-retry", [r2.page_id], "Thermal-1", channel="gdi")
                self.assertNotEqual(b2_retry["batch_id"], b2["batch_id"])


@pytest.mark.usefixtures("formal_session")
class TestBug1NoDoubleGeometryAndAbortDoc(unittest.TestCase):
    def test_gdi_channel_and_fallback_never_double_apply_offset_scale_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xps_path = _make_text_xps(Path(tmp) / "one.xps", ["SF4000000000001"])
            rec = parse_file(xps_path)[0]
            cfg = PrinterPrintSettings(
                paper_preset="100x150",
                width_mm=100.0,
                height_mm=150.0,
                orientation="portrait",
                scale_mode="fit",
                offset_x_mm=4.0,
                offset_y_mm=-3.0,
                copies=2,
                compat_gdi=True,
                dpi=203,
            )

            captured_xps: list[bytes] = []
            captured_settings: list[PrinterPrintSettings] = []

            def _fake_gdi(xps_bytes, printer_name, *, settings=None, job_name=""):
                captured_xps.append(xps_bytes)
                captured_settings.append(settings)
                return {"ok": True, "status": "已提交", "job_id": 101, "error": ""}

            with (
                mock.patch.object(batch_printer, "build_reordered_xps_bytes", wraps=build_reordered_xps_bytes) as spy_build,
                mock.patch.object(batch_printer, "print_xps_via_gdi", side_effect=_fake_gdi),
            ):
                res = approved_output([rec], "MockThermal", settings=cfg)
                self.assertTrue(res["ok"])
                # 验证调用参数明确传 apply_geometry=False, print_settings=None
                spy_build.assert_called_once()
                _, kwargs = spy_build.call_args
                self.assertIsNone(kwargs.get("print_settings"))
                self.assertFalse(kwargs.get("apply_geometry"))

            # 检查真正送进 GDI 的 XPS 字节流：绝不含 RenderTransform 也不含 Metadata/Job_PT.xml
            self.assertEqual(len(captured_xps), 1)
            with zipfile.ZipFile(io.BytesIO(captured_xps[0]), "r") as zf:
                self.assertNotIn("Metadata/Job_PT.xml", zf.namelist())
                fpage_txt = zf.read("Documents/1/Pages/1.fpage").decode("utf-8")
                self.assertNotIn("RenderTransform=", fpage_txt)
            # 偏移/缩放/份数只交给 GDI 通道一次
            self.assertEqual(captured_settings[0].offset_x_mm, 4.0)
            self.assertEqual(captured_settings[0].copies, 2)

            # 2. 验证 XPS 通道失败自动回退 GDI 时，会重建干净无几何变换的 XPS
            cfg_xps = PrinterPrintSettings(
                paper_preset="100x150",
                scale_mode="fit",
                offset_x_mm=5.0,
                offset_y_mm=2.0,
                copies=3,
                compat_gdi=False,
            )
            fallback_xps: list[bytes] = []

            def _fake_gdi_fb(xps_bytes, printer_name, *, settings=None, job_name=""):
                fallback_xps.append(xps_bytes)
                return {"ok": True, "status": "已提交", "job_id": 202, "error": ""}

            with (
                mock.patch.object(batch_printer, "build_reordered_xps_bytes", wraps=build_reordered_xps_bytes) as spy_build2,
                mock.patch.object(batch_printer, "print_xps_bytes", return_value={"ok": False, "error": "mock xps fail"}),
                mock.patch.object(batch_printer, "print_xps_via_gdi", side_effect=_fake_gdi_fb),
            ):
                res_fb = approved_output([rec], "MockThermal", settings=cfg_xps)
                self.assertTrue(res_fb["ok"])
                self.assertEqual(spy_build2.call_count, 2)
                # 第 1 次给 XPS 原生通道：apply_geometry=True
                self.assertTrue(spy_build2.call_args_list[0].kwargs.get("apply_geometry"))
                # 第 2 次回退 GDI 通道：apply_geometry=False, print_settings=None
                self.assertFalse(spy_build2.call_args_list[1].kwargs.get("apply_geometry"))
                self.assertIsNone(spy_build2.call_args_list[1].kwargs.get("print_settings"))
                with zipfile.ZipFile(io.BytesIO(fallback_xps[0]), "r") as zf:
                    self.assertNotIn("Metadata/Job_PT.xml", zf.namelist())
                    self.assertNotIn("RenderTransform=", zf.read("Documents/1/Pages/1.fpage").decode("utf-8"))

            # 3. 校准页在 GDI 模式下也不提前烘焙偏移
            cal_gdi = build_calibration_xps_bytes(cfg, printer_name="MockThermal", apply_geometry=False)
            with zipfile.ZipFile(io.BytesIO(cal_gdi), "r") as zf:
                self.assertNotIn("Metadata/Job_PT.xml", zf.namelist())
                self.assertNotIn("RenderTransform=", zf.read("Documents/1/Pages/1.fpage").decode("utf-8"))

    def test_gdi_single_offset_placement_and_abort_doc_on_failure(self) -> None:
        cfg = PrinterPrintSettings(scale_mode="actual", offset_x_mm=2.54, offset_y_mm=5.08, copies=1, dpi=200)
        # 2.54mm @ 200dpi = 20px, 5.08mm @ 200dpi = 40px; 物理不可打印边距 (4, 6)
        dx, dy, dw, dh = gdi_print.compute_gdi_page_placement(
            400, 600,
            dev_w=600, dev_h=1000,
            dev_dpi_x=200, dev_dpi_y=200,
            phys_off_x=4, phys_off_y=6,
            settings=cfg,
        )
        self.assertEqual((dx, dy, dw, dh), (16, 34, 400, 600))

        # Mock gdi32 测试 StretchDIBits 失败 -> 必须调用 AbortDoc 且绝不调用 EndDoc
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "p1.png"
            Image.new("RGB", (100, 100), (255, 255, 255)).save(img_path)

            fake_gdi = mock.MagicMock()
            fake_gdi.CreateDCW.return_value = 999
            caps = {
                gdi_print.HORZRES: 600,
                gdi_print.VERTRES: 1000,
                gdi_print.LOGPIXELSX: 200,
                gdi_print.LOGPIXELSY: 200,
                gdi_print.PHYSICALOFFSETX: 4,
                gdi_print.PHYSICALOFFSETY: 6,
            }
            fake_gdi.GetDeviceCaps.side_effect = lambda _hdc, idx: caps.get(idx, 0)
            fake_gdi.StartDocW.return_value = 77
            fake_gdi.StartPage.return_value = 1
            fake_gdi.StretchDIBits.return_value = 0  # 模拟绘制失败

            with mock.patch.object(gdi_print, "_prepare_devmode", return_value=None):
                res_fail = gdi_print.print_bitmaps_via_gdi([img_path], "MockThermal", settings=cfg, gdi32_lib=fake_gdi)
                self.assertFalse(res_fail["ok"])
                fake_gdi.AbortDoc.assert_called_once_with(999)
                fake_gdi.EndDoc.assert_not_called()
                fake_gdi.DeleteDC.assert_called_once_with(999)

            # 正常成功路径：调用 EndDoc、不调用 AbortDoc，且 StretchDIBits 收到精确单次偏移 (16, 34)
            fake_gdi_ok = mock.MagicMock()
            fake_gdi_ok.CreateDCW.return_value = 888
            fake_gdi_ok.GetDeviceCaps.side_effect = lambda _hdc, idx: caps.get(idx, 0)
            fake_gdi_ok.StartDocW.return_value = 88
            fake_gdi_ok.StartPage.return_value = 1
            fake_gdi_ok.StretchDIBits.return_value = 100
            fake_gdi_ok.EndPage.return_value = 1
            fake_gdi_ok.EndDoc.return_value = 1

            with mock.patch.object(gdi_print, "_prepare_devmode", return_value=None):
                res_ok = gdi_print.print_bitmaps_via_gdi([img_path], "MockThermal", settings=cfg, gdi32_lib=fake_gdi_ok)
                self.assertTrue(res_ok["ok"])
                fake_gdi_ok.EndDoc.assert_called_once_with(888)
                fake_gdi_ok.AbortDoc.assert_not_called()
                call_args = fake_gdi_ok.StretchDIBits.call_args[0]
                self.assertEqual((call_args[1], call_args[2]), (16, 34))


class TestBug2QueueControllerFilteredSemantics(unittest.TestCase):
    def _make_records(self) -> list[WaybillRecord]:
        specs = [
            ("pg_01", "圆通", "YT1000000000001", True),
            ("pg_02", "中通", "78100000000002", True),
            ("pg_03", "圆通", "YT1000000000003", True),
            ("pg_04", "顺丰", "SF1000000000004", True),
            ("pg_05", "圆通", "YT1000000000001", True),  # 与 pg_01 同单号重复
            ("pg_06", "中通", "YT1000000000001", False),  # 第 3 条同单号
        ]
        recs = []
        for idx, (pid, carrier, tn, sel) in enumerate(specs, start=1):
            recs.append(
                WaybillRecord(
                    seq=idx,
                    orig_order=idx,
                    page=idx,
                    page_index=idx,
                    page_id=pid,
                    carrier=carrier,
                    tracking_no=tn,
                    source_path="fake.xps",
                    selected=sel,
                )
            )
        return recs

    def test_visible_only_selection_filtered_move_and_duplicate_barcode_locate(self) -> None:
        qc = QueueController(self._make_records())
        # 筛选仅看「圆通」 -> 可见 pg_01, pg_03, pg_05；隐藏 pg_02(已选), pg_04(已选), pg_06(未选)
        qc.search_query = "圆通"
        vis_ids = qc.get_visible_page_ids()
        self.assertEqual(vis_ids, ["pg_01", "pg_03", "pg_05"])

        # 1. 可见打印选择集：绝不包含被隐藏的 pg_02 / pg_04，且精确返回 hidden_selected_count=2
        sel = qc.get_printable_selection(visible_only=True)
        self.assertEqual(sel.page_ids, ["pg_01", "pg_03", "pg_05"])
        self.assertEqual(sel.hidden_selected_count, 2)
        self.assertEqual(sel.hidden_selected_page_ids, ["pg_02", "pg_04"])

        # 2. 筛选态下将 pg_01 下移 1 格：必须与下一个可见行 pg_03 交换，而非挪进隐藏行 pg_02 缝隙
        moved = qc.move_selected_in_view("pg_01", +1)
        self.assertTrue(moved)
        self.assertEqual(qc.get_visible_page_ids(), ["pg_03", "pg_01", "pg_05"])
        # 隐藏行相对位置保持完整
        all_ids = [r.page_id for r in qc.all_records]
        self.assertEqual(all_ids.index("pg_02"), 1)
        self.assertEqual(all_ids.index("pg_04"), 3)

        # 3. 扫码重复运单号返回全部 3 条匹配（含可见 2 条 + 隐藏 1 条），并支持循环跳转
        lookup = qc.locate_all_by_barcode("YT1000000000001")
        self.assertEqual(lookup.total_matches, 3)
        self.assertEqual(lookup.visible_matches, 2)
        self.assertEqual(lookup.hidden_matches, 1)
        self.assertEqual(lookup.matched_page_ids, ["pg_01", "pg_05", "pg_06"])

        _, pid1, pos1 = qc.next_barcode_match("YT1000000000001")
        _, pid2, pos2 = qc.next_barcode_match("YT1000000000001")
        _, pid3, pos3 = qc.next_barcode_match("YT1000000000001")
        _, pid4, pos4 = qc.next_barcode_match("YT1000000000001")
        self.assertEqual([(pid1, pos1), (pid2, pos2), (pid3, pos3), (pid4, pos4)], [
            ("pg_01", 1), ("pg_05", 2), ("pg_06", 3), ("pg_01", 1)
        ])


class TestBug3AntiCrossColumnAndSafetyDefaults(unittest.TestCase):
    def test_barcode_url_rejection_and_rotated_valid_barcode_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. URL 二维码 + 旋转 90° 合法顺丰一维码 -> 仅取顺丰运单号（同时验证不再提前 break）
            mixed_xps = _build_multi_barcode_image_xps(
                tmp_dir / "url_plus_sf.xps",
                [
                    ("https://weixin.qq.com/r/track?code=12345", zxingcpp.BarcodeFormat.QRCode, False),
                    ("SF1234567890123", zxingcpp.BarcodeFormat.Code128, True),
                ],
            )
            recs = parse_file(mixed_xps, enable_ocr=False)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].tracking_no, "SF1234567890123")
            self.assertEqual(recs[0].carrier, "顺丰")
            self.assertFalse(recs[0].needs_review)
            self.assertTrue(recs[0].selected)

            # 2. 仅含 URL 二维码 + 分拣短码 -> tracking_no 必须为空，needs_review=True, selected=False
            bad_xps = _build_multi_barcode_image_xps(
                tmp_dir / "url_and_sortcode_only.xps",
                [
                    ("https://track.example.com/waybill?x=1", zxingcpp.BarcodeFormat.QRCode, False),
                    ("755-A02-01", zxingcpp.BarcodeFormat.Code128, False),
                ],
            )
            bad_recs = parse_file(bad_xps, enable_ocr=False)
            self.assertEqual(len(bad_recs), 1)
            self.assertEqual(bad_recs[0].tracking_no, "")
            self.assertEqual(bad_recs[0].carrier, "待确认")
            self.assertTrue(bad_recs[0].needs_review)
            self.assertFalse(bad_recs[0].selected)
            self.assertIn("条码未匹配合法运单规则", bad_recs[0].review_reasons)

            # 3. .wdp 不可解码图片优雅降级而非静默跳过
            wdp_xps = _wrap_single_image_as_xps(
                tmp_dir / "wdp_page.xps",
                "Documents/1/Resources/Images/page1.wdp",
                b"NOT-A-DECODABLE-WDP-STREAM",
                ".wdp",
            )
            wdp_recs = parse_file(wdp_xps, enable_ocr=False)
            self.assertEqual(len(wdp_recs), 1)
            self.assertEqual(wdp_recs[0].tracking_no, "")
            self.assertTrue(wdp_recs[0].needs_review)
            self.assertFalse(wdp_recs[0].selected)
            self.assertTrue(any(".wdp" in r for r in wdp_recs[0].review_reasons))

    def test_order_id_anti_collision_and_safety_default_selection(self) -> None:
        # 订单号标签旁的 18 位和 14 位数字绝不能误当运单号
        _, tn_only_order, carrier_only_order = identify_carrier_and_tracking(
            "订单号: 781234567890123456\n子订单号: 3112345678901\n交易号: 78000000000180\n品名: T恤"
        )
        self.assertEqual(tn_only_order, "")
        self.assertEqual(carrier_only_order, "待确认")

        # 同页同时有订单号与真实运单号时，精准跳过订单号提取真实运单号
        _, tn_mixed, carrier_mixed = identify_carrier_and_tracking(
            "订单号: 781234567890123456\n圆通速递 运单号: YT1000000000949"
        )
        self.assertEqual(tn_mixed, "YT1000000000949")
        self.assertEqual(carrier_mixed, "圆通")

        # 运单号合法性校验拒绝三段码/URL/中文/前缀
        self.assertFalse(is_valid_tracking_no("646-P06-00-229"))
        self.assertFalse(is_valid_tracking_no("https://zto.com/78123456789012"))
        self.assertFalse(is_valid_tracking_no("ORD123456789012"))
        self.assertTrue(is_valid_tracking_no("YT1000000000949"))

        # 五大风险条件全部强制 selected=False 且 needs_review=True
        cases = [
            WaybillRecord(page_index=1, carrier="顺丰", tracking_no="SF1234567890123", duplicate_kind=DUPLICATE_KIND_SESSION, is_duplicate=True),
            WaybillRecord(page_index=1, carrier="顺丰", tracking_no="SF1234567890123", duplicate_kind=DUPLICATE_KIND_HISTORY, is_duplicate=True),
            WaybillRecord(page_index=1, carrier="顺丰", tracking_no=""),
            WaybillRecord(page_index=1, carrier="待确认", tracking_no="5512345678901"),
            WaybillRecord(page_index=1, carrier="RAW 未解析", tracking_no="", source_format="RAW", raw_payload=b"RAW"),
            WaybillRecord(page_index=1, carrier="顺丰", tracking_no="SF1234567890123", batch_state=BATCH_STATE_UNKNOWN),
        ]
        for rec in cases:
            apply_safety_review_policy(rec)
            self.assertFalse(rec.selected, f"风险单不应默认勾选: {rec}")
            self.assertTrue(rec.needs_review, f"风险单必须标记 needs_review: {rec}")
            self.assertTrue(len(rec.review_reasons) >= 1)

        # 正常单默认勾选放行
        ok_rec = WaybillRecord(page_index=1, carrier="顺丰", tracking_no="SF1234567890123")
        apply_safety_review_policy(ok_rec)
        self.assertTrue(ok_rec.selected)
        self.assertFalse(ok_rec.needs_review)


class TestBug4RulesDescendingTsplAndSingleInstance(unittest.TestCase):
    def test_json_rule_order_with_descending_keeps_unmatched_last(self) -> None:
        recs = [
            WaybillRecord(orig_order=1, carrier="德邦", tracking_no="DPK1"),
            WaybillRecord(orig_order=2, carrier="中通", tracking_no="ZTO1"),
            WaybillRecord(orig_order=3, carrier="极兔", tracking_no="JT1"),
            WaybillRecord(orig_order=4, carrier="顺丰", tracking_no="SF1"),
            WaybillRecord(orig_order=5, carrier="圆通", tracking_no="YT1"),
            WaybillRecord(orig_order=6, carrier="", tracking_no="EMPTY1"),
        ]
        lv = JsonRuleLevel(field="carrier", order=["中通", "圆通", "顺丰"], descending=True, empty_last=True)
        out = apply_json_levels(recs, [lv])
        # 命中 order 反转后为 顺丰 -> 圆通 -> 中通；未命中项(德邦/极兔)始终在其后，空值最后！
        self.assertEqual([r.carrier for r in out[:3]], ["顺丰", "圆通", "中通"])
        self.assertEqual(set(r.carrier for r in out[3:5]), {"德邦", "极兔"})
        self.assertEqual(out[5].carrier, "")

        # Python 插件开关验证
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "r.json").write_text(json.dumps({"name": "J", "levels": [{"field": "carrier"}]}), encoding="utf-8")
            (d / "p.py").write_text("name='P'\ndef sort_key(r): return (r.orig_order,)\n", encoding="utf-8")
            only_json, errs = load_rules_from_dir(d, allow_python_plugins=False)
            self.assertEqual(errs, [])
            self.assertEqual([r.kind for r in only_json], ["json"])

    def test_tspl_shared_header_injection_and_binary_bitmap_chinese_decoding(self) -> None:
        # 构造共享头部（仅第 1 张有 SIZE/GAP/DIRECTION）+ 含二进制 BITMAP 数据块（含非法 UTF-8 字节）的 TSPL
        raw_bitmap_bytes = bytes([0xFF, 0x80, 0xFE, 0x00, 0xAA, 0x55, 0xC3, 0x0A])  # 含 0x0A 与高字节
        label1 = (
            b'SIZE 76 mm,130 mm\r\n'
            b'GAP 2 mm,0 mm\r\n'
            b'DIRECTION 1\r\n'
            b'CLS\r\n'
            + 'TEXT 20,20,"TSS24.BF2",0,1,1,"顺丰速运 95338"\r\n'.encode("utf-8")
            + b'BITMAP 10,100,4,2,0,' + raw_bitmap_bytes + b'\r\n'
            + b'BARCODE 40,60,"128",80,1,0,2,2,"SF1002003004005"\r\n'
            + 'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 张三 13800138001"\r\n'.encode("utf-8")
            + 'TEXT 20,290,"TSS24.BF2",0,1,1,"广东省深圳市南山区科技园1号"\r\n'.encode("utf-8")
            + b'PRINT 1,1\r\n'
        )
        # 第 2 张无 SIZE/GAP，且使用 GB18030 中文 + 二进制 BITMAP
        label2 = (
            b'CLS\r\n'
            + 'TEXT 20,20,"TSS24.BF2",0,1,1,"极兔速递 956025"\r\n'.encode("gb18030")
            + b'BITMAP 10,100,4,2,0,' + raw_bitmap_bytes + b'\r\n'
            + b'BARCODE 40,60,"128",80,1,0,2,2,"JT5201314000001"\r\n'
            + 'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 李四 13900139002"\r\n'.encode("gb18030")
            + 'TEXT 20,290,"TSS24.BF2",0,1,1,"浙江省杭州市西湖区文三路88号"\r\n'.encode("gb18030")
            + b'PRINT 1,1\r\n'
        )
        full_stream = label1 + label2

        recs = parse_raw_bytes(full_stream, source_file="shared_tspl.raw")
        self.assertEqual(len(recs), 2)
        # 验证 UTF-8 与 GB18030 中文均无乱码
        self.assertEqual(recs[0].carrier, "顺丰")
        self.assertEqual(recs[0].tracking_no, "SF1002003004005")
        self.assertEqual(recs[0].province, "广东省")
        self.assertEqual(recs[0].city, "深圳市")
        self.assertEqual(recs[1].carrier, "极兔")
        self.assertEqual(recs[1].tracking_no, "JT5201314000001")
        self.assertEqual(recs[1].province, "浙江省")
        self.assertEqual(recs[1].city, "杭州市")

        # 原序拼接严格逐字节一致
        self.assertEqual(concat_raw_records(recs), full_stream)

        # 重排后第 2 张排到第 1 位：自动在其前注入 SIZE/GAP/DIRECTION 全局初始化头！
        reordered_bytes = concat_raw_records([recs[1], recs[0]])
        expected_header = b"SIZE 76 mm,130 mm\r\nGAP 2 mm,0 mm\r\nDIRECTION 1\r\n"
        self.assertTrue(reordered_bytes.startswith(expected_header))
        self.assertEqual(reordered_bytes, expected_header + label2 + label1)

    def test_single_instance_mutex_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            self.assertNotEqual(make_instance_mutex_name(tmp1), make_instance_mutex_name(tmp2))

            g1 = SingleInstanceGuard(tmp1)
            g2 = SingleInstanceGuard(tmp1)
            g_other = SingleInstanceGuard(tmp2)
            try:
                self.assertTrue(g1.acquire())
                # 同目录二次获取被拦截
                self.assertFalse(g2.acquire())
                # 不同便携目录互不干扰
                self.assertTrue(g_other.acquire())
            finally:
                g2.release()
                g_other.release()
                g1.release()

            # 释放后同目录可再次获取
            g3 = SingleInstanceGuard(tmp1)
            try:
                self.assertTrue(g3.acquire())
            finally:
                g3.release()


@pytest.mark.usefixtures("formal_session")
class TestMainWindowKernelIntegration(unittest.TestCase):
    def test_main_window_imports_clears_reloads_and_filters_headlessly(self) -> None:
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ["JUHE_MUTE_BEEP"] = "1"
        from PySide6.QtWidgets import QApplication
        from src import main_window
        from src.printer_manager import VirtualPrinterStatus

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            xps_file = _make_text_xps(tmp_dir / "gui_test.xps", ["SF5000000000001", "SF5000000000002"])
            with (
                mock.patch.object(
                    main_window,
                    "get_virtual_printer_status",
                    return_value=VirtualPrinterStatus(
                        installed=False,
                        driver_ok=False,
                        keep_printed_jobs=False,
                        port_name="",
                        spool_dir=None,
                        detail="未安装",
                    ),
                ),
                mock.patch.object(main_window, "list_printers", return_value=["MockThermal"]),
                mock.patch.object(main_window, "render_xps_file_page_png", return_value=None),
                mock.patch.object(main_window.SpoolHarvester, "poll_once", return_value=[]),
            ):
                win = main_window.MainWindow(
                    base_dir=tmp_dir / "appdata",
                    enable_tray=False, enable_harvester=False, read_autostart=False,
                    auto_check_devices=False, auto_prompt_unknown=False,
                )
                try:
                    # 1. 导入 2 页并校验不可变 page_id
                    added1 = win.load_xps_files([xps_file])
                    self.assertEqual(added1, 2)
                    self.assertEqual(len(win.records), 2)
                    pid0 = win.records[0].page_id
                    self.assertTrue(pid0.startswith("pg_"))

                    # 2. 同会话再次导入相同文件 -> 跳过
                    self.assertEqual(win.load_xps_files([xps_file]), 0)

                    # 3. 清空未打印列表后重新导入同一文件 -> 成功重载不锁死！
                    win._on_clear_all()
                    self.assertEqual(len(win.records), 0)
                    added2 = win.load_xps_files([xps_file])
                    self.assertEqual(added2, 2)
                    self.assertEqual(win.records[0].page_id, pid0)

                    # 4. 筛选仅显示第 2 页 -> 可见打印列表只含第 2 页，不偷打第 1 页
                    win.edt_search.setText("SF5000000000002")
                    app.processEvents()
                    printable = win.get_selected_printable_records(visible_only=True)
                    self.assertEqual([r.tracking_no for r in printable], ["SF5000000000002"])

                    # 5. 校准页在 GDI 模式下绝不提前烘焙偏移
                    gdi_cfg = PrinterPrintSettings(compat_gdi=True, offset_x_mm=3.0, offset_y_mm=2.0)
                    captured_cal: list[bytes] = []

                    def _fake_cal_gdi(xps_b, pname, *, settings=None, job_name=""):
                        captured_cal.append(xps_b)
                        return {"ok": True, "status": "已提交", "job_id": 1, "error": ""}

                    with mock.patch.object(main_window, "print_xps_via_gdi", side_effect=_fake_cal_gdi):
                        cal_res = win.print_calibration_page("MockThermal", gdi_cfg, silent=True)
                        self.assertTrue(cal_res["ok"])
                    with zipfile.ZipFile(io.BytesIO(captured_cal[0]), "r") as zf:
                        self.assertNotIn("Metadata/Job_PT.xml", zf.namelist())
                        self.assertNotIn("RenderTransform=", zf.read("Documents/1/Pages/1.fpage").decode("utf-8"))
                finally:
                    win.close()
                    app.processEvents()


if __name__ == "__main__":
    unittest.main()
