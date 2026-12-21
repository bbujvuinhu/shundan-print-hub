"""二期核心功能单元测试：重复检测、搜索、13家快递正则与消歧、通用版面启发式、图片XPS条码、TSPL/ZPL切分解析、JSON规则/Python插件/CSV&Excel合并、混合批次分段、PrintTicket纸张、样本包导出。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from src.batch_printer import build_raw_concat_bytes, split_into_segments
from src.carriers import identify_carrier_and_tracking, load_carrier_rules
from src.erp_import import guess_column_mapping, merge_erp_into_records, read_tabular_file
from src.history_db import HistoryDB, check_record_duplicate, compute_file_sha256
from src.main_window import record_matches_query
from src.mdparse import GlyphItem, WaybillRecord, parse_file, parse_page
from src.print_settings import PrinterPrintSettings, PrintSettingsStore
from src.raw_parser import detect_raw_language, parse_raw_bytes
from src.rule_engine import load_rules_from_dir
from src.sample_exporter import export_sample_package
from src.xps_rewriter import PageSpec, build_calibration_xps_bytes, build_reordered_xps_bytes

from tests.gen_synthetic_samples import (
    ensure_synthetic_samples,
    generate_image_only_barcode_xps,
    generate_tspl_3_labels,
    generate_zpl_2_labels,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"
RULES_DIR = PROJECT_ROOT / "rules"


class TestDuplicateAndHistory(unittest.TestCase):
    def test_history_db_and_duplicate_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with HistoryDB(Path(tmp) / "history.sqlite") as db:
                # 1. 原件哈希查重
                f1 = Path(tmp) / "a.xps"
                f1.write_bytes(b"identical-xps-payload")
                h1 = compute_file_sha256(f1)
                self.assertIsNone(db.get_source_file_by_hash(h1))
                db.register_source_file(h1, "a.xps", str(f1), received_at="2026-12-14 10:00:00")
                seen = db.get_source_file_by_hash(h1)
                self.assertIsNotNone(seen)
                self.assertEqual(seen["file_name"], "a.xps")

                # 2. 首次收单不重复
                r1 = WaybillRecord(
                    tracking_no="YT1000000000949",
                    carrier="圆通",
                    source_file="a.xps",
                    page_index=1,
                    received_at="2026-12-14 10:00:00",
                )
                is_dup, occ, txt = check_record_duplicate(r1.tracking_no, existing_table_records=[], history_db=db)
                self.assertFalse(is_dup)
                r1.history_row_id = db.record_received(
                    tracking_no=r1.tracking_no,
                    carrier=r1.carrier,
                    source_file=r1.source_file,
                    source_hash=h1,
                    page_index=1,
                    received_at=r1.received_at,
                )

                # 3. 当前表格已存在 -> 判重复第 2 次
                is_dup2, occ2, txt2 = check_record_duplicate(r1.tracking_no, existing_table_records=[r1], history_db=db)
                self.assertTrue(is_dup2)
                self.assertEqual(occ2, 2)
                self.assertIn("重复（第 2 次", txt2)
                self.assertIn("2026-12-14 10:00:00", txt2)

                # 4. 打印后，即使表格清空，再次收到仍判重复并包含首次打印时间
                db.record_printed_batch([r1], "Thermal-Printer-1", printed_at="2026-12-14 10:05:00")
                summary = db.query_tracking_summary(r1.tracking_no)
                self.assertIsNotNone(summary)
                self.assertEqual(summary.print_count, 1)
                self.assertEqual(summary.last_printer, "Thermal-Printer-1")

                is_dup3, occ3, txt3 = check_record_duplicate(r1.tracking_no, existing_table_records=[], history_db=db)
                self.assertTrue(is_dup3)
                self.assertGreaterEqual(occ3, 2)
                self.assertIn("打印 2026-12-14 10:05:00", txt3)


class TestSearchFilter(unittest.TestCase):
    def test_multi_keyword_and_fuzzy_search(self) -> None:
        rec = WaybillRecord(
            carrier="圆通",
            tracking_no="YT1000000000395",
            three_seg_code="646-P06-00-229",
            province="广东省",
            city="汕头市",
            recipient="测* *******0001",
            privacy_phone="17000001234转5678",
            address="广东省汕头市潮南区陈店镇",
            product_info="纯棉T恤 黑色 L",
            sku="SKU-A01",
        )
        # 单关键词：电话尾号、运单号、三段码、商品、快递
        self.assertTrue(record_matches_query(rec, "0001"))
        self.assertTrue(record_matches_query(rec, "5678"))
        self.assertTrue(record_matches_query(rec, "646-p06"))
        self.assertTrue(record_matches_query(rec, "SKU-A01"))
        # 多关键词 AND
        self.assertTrue(record_matches_query(rec, "圆通 汕头 0001 T恤"))
        self.assertFalse(record_matches_query(rec, "圆通 汕头 9999"))
        self.assertFalse(record_matches_query(rec, "中通 汕头"))


class TestCarrierRulesAndDisambiguation(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = load_carrier_rules(PROJECT_ROOT / "carriers.json")

    def test_all_13_carriers_regex(self) -> None:
        cases = [
            ("顺丰速运 SF1234567890123", "顺丰", "SF1234567890123"),
            ("顺丰 SF123456789012345", "顺丰", "SF123456789012345"),
            ("中通快递 www.zto.com 78000000000180", "中通", "78000000000180"),
            ("圆通速递 YT1000000000949", "圆通", "YT1000000000949"),
            ("韵达快递 95546 4312345678901", "韵达", "4312345678901"),
            ("申通快递 95543 773123456789012", "申通", "773123456789012"),
            ("极兔速递 JT5201314000001", "极兔", "JT5201314000001"),
            ("中国邮政 EMS 11183 EA123456789CN", "邮政/EMS", "EA123456789CN"),
            ("中国邮政 9891234567890", "邮政/EMS", "9891234567890"),
            ("京东物流 950616 JDVA12345678901", "京东", "JDVA12345678901"),
            ("德邦快递 95353 DPK360123456789", "德邦", "DPK360123456789"),
            ("百世快递 95320 BS123456789012", "百世", "BS123456789012"),
            ("丰网速运 FW123456789012", "丰网", "FW123456789012"),
            ("众邮快递 ZY123456789012", "众邮", "ZY123456789012"),
            ("菜鸟速递 丹鸟 CN1234567890123", "菜鸟速递/丹鸟", "CN1234567890123"),
        ]
        for text, expected_carrier, expected_tn in cases:
            with self.subTest(carrier=expected_carrier, text=text):
                _, tn, carrier = identify_carrier_and_tracking(text, rules=self.rules)
                self.assertEqual(carrier, expected_carrier)
                self.assertEqual(tn, expected_tn)

    def test_conflict_disambiguation_and_unconfirmed(self) -> None:
        # 5512345678901 同时命中申通 (55\d{10,11}) 和百世 (55\d{11,13})
        # 无页面关键词 -> 必须标「待确认」，不能瞎猜
        _, tn_amb, carrier_amb = identify_carrier_and_tracking("运单号 5512345678901", rules=self.rules)
        self.assertEqual(tn_amb, "5512345678901")
        self.assertEqual(carrier_amb, "待确认")

        # 带申通关键词 -> 消歧为申通
        _, tn_sto, carrier_sto = identify_carrier_and_tracking("www.sto.cn 95543 5512345678901", rules=self.rules)
        self.assertEqual(tn_sto, "5512345678901")
        self.assertEqual(carrier_sto, "申通")

        # 带百世关键词 -> 消歧为百世
        _, tn_bs, carrier_bs = identify_carrier_and_tracking("800bestex 95320 5512345678901", rules=self.rules)
        self.assertEqual(tn_bs, "5512345678901")
        self.assertEqual(carrier_bs, "百世")

        # 外部 carriers.json 覆盖测试
        with tempfile.TemporaryDirectory() as tmp:
            custom_json = Path(tmp) / "carriers.json"
            custom_json.write_text(
                json.dumps(
                    {
                        "carriers": [
                            {
                                "name": "自建专线",
                                "tracking_patterns": [r"\bZX\d{10}\b"],
                                "page_keywords": ["自建专线"],
                                "strong_tracking_prefix": True,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            custom_rules = load_carrier_rules(custom_json)
            _, tn_c, c_name = identify_carrier_and_tracking("ZX1234567890", rules=custom_rules)
            self.assertEqual(c_name, "自建专线")
            self.assertEqual(tn_c, "ZX1234567890")


class TestGeneralizedLayoutHeuristics(unittest.TestCase):
    def test_non_fixed_coordinates_large_label(self) -> None:
        """在 100x180mm 大尺寸且完全不同 Y 坐标下验证通用启发式提取（无"收"字靠省市区正则定位）。"""
        glyphs = [
            GlyphItem(text="顺丰速运 95338", x=20, y=30, font_size=12),
            GlyphItem(text="SF1234567890123", x=20, y=75, font_size=13),
            GlyphItem(text="755A-B12-09", x=25, y=210, font_size=34),  # 远超一期 100..165 坐标
            GlyphItem(text="虚拟号：17012345678转4321", x=20, y=280, font_size=11),
            GlyphItem(text="陈先生 138****9988", x=30, y=325, font_size=12),
            GlyphItem(text="广东省广州市天河区体育西路101号", x=30, y=348, font_size=11),
            GlyphItem(text="寄", x=18, y=430, font_size=12),  # 远超一期 180..320 坐标
            GlyphItem(text="某某电商仓库 13900001111", x=45, y=430, font_size=9.5),
            GlyphItem(text="浙江省义乌市国际商贸城", x=45, y=446, font_size=9.5),
            GlyphItem(text="品名: 无线鼠标 SKU:MS-88 数量:2", x=20, y=540, font_size=10),
        ]
        rec = parse_page(glyphs, "large_100x180.xps", 1, page_width=377.95, page_height=680.31)
        self.assertEqual(rec.carrier, "顺丰")
        self.assertEqual(rec.tracking_no, "SF1234567890123")
        self.assertEqual(rec.three_seg_code, "755A-B12-09")
        self.assertIn("17012345678转4321", rec.privacy_phone)
        self.assertEqual(rec.recipient, "陈先生 138****9988")
        self.assertEqual(rec.province, "广东省")
        self.assertEqual(rec.city, "广州市")
        self.assertIn("无线鼠标", rec.product_info)
        self.assertNotIn("某某电商仓库", rec.product_info)

        # 确保圆通存根简码（如 K50-17）不会误落入商品信息（纯合成验证）
        stub_glyphs = [
            GlyphItem(text="圆通速递 95554", x=15, y=20, font_size=10),
            GlyphItem(text="YT1000000000949", x=15, y=50, font_size=12),
            GlyphItem(text="K50-17-01", x=15, y=110, font_size=26),
            GlyphItem(text="收", x=15, y=200, font_size=10),
            GlyphItem(text="李某 138****1234", x=35, y=200, font_size=10),
            GlyphItem(text="安徽省淮南市田家庵区1号", x=35, y=218, font_size=10),
            GlyphItem(text="寄", x=15, y=300, font_size=10),
            GlyphItem(text="发货仓 13900001111", x=35, y=300, font_size=9),
            GlyphItem(text="K50-17", x=20, y=390, font_size=20),
        ]
        stub_rec = parse_page(stub_glyphs, "synth_yto.xps", 1, page_width=287.24, page_height=491.34)
        self.assertEqual(stub_rec.product_info, "")


class TestImageXpsAndRawFormats(unittest.TestCase):
    def test_image_only_xps_barcode_decoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_xps = generate_image_only_barcode_xps(
                Path(tmp) / "img_only.xps", tracking_no="SF1234567890123"
            )
            recs = parse_file(img_xps, enable_ocr=False)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].tracking_no, "SF1234567890123")
            self.assertEqual(recs[0].carrier, "顺丰")
            self.assertEqual(recs[0].parse_method, "xps-barcode")

    def test_tspl_split_and_parse_byte_exact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = generate_tspl_3_labels(Path(tmp) / "tspl3.raw")
            orig_bytes = p.read_bytes()
            self.assertEqual(detect_raw_language(orig_bytes), "TSPL")
            recs = parse_file(p)
            self.assertEqual(len(recs), 3)
            self.assertEqual([r.tracking_no for r in recs], ["SF1002003004005", "JT5201314000001", "78123456789012"])
            self.assertEqual([r.carrier for r in recs], ["顺丰", "极兔", "中通"])
            self.assertEqual([r.province for r in recs], ["广东省", "浙江省", "北京市"])
            self.assertEqual(build_raw_concat_bytes(recs), orig_bytes)
            # 重排后拼接字节与原片完全一致
            reordered = [recs[2], recs[0], recs[1]]
            self.assertEqual(
                build_raw_concat_bytes(reordered),
                recs[2].raw_payload + recs[0].raw_payload + recs[1].raw_payload,
            )

    def test_zpl_split_and_parse_byte_exact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = generate_zpl_2_labels(Path(tmp) / "zpl2.raw")
            orig_bytes = p.read_bytes()
            self.assertEqual(detect_raw_language(orig_bytes), "ZPL")
            recs = parse_file(p)
            self.assertEqual(len(recs), 2)
            self.assertEqual([r.tracking_no for r in recs], ["YT9876543210123", "JDVA12345678901"])
            self.assertEqual([r.carrier for r in recs], ["圆通", "京东"])
            self.assertEqual([r.province for r in recs], ["上海市", "江苏省"])
            self.assertEqual(build_raw_concat_bytes(recs), orig_bytes)

    def test_unknown_raw_fallback(self) -> None:
        mystery = b"\x00\x01\x02BINARY_THERMAL_STREAM_9999\xff"
        recs = parse_raw_bytes(mystery, source_file="mystery.raw")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].carrier, "RAW 未解析")
        self.assertEqual(recs[0].source_format, "RAW")
        self.assertEqual(recs[0].raw_payload, mystery)


class TestRulesAndErpImport(unittest.TestCase):
    def test_project_rules_json_and_python_plugin(self) -> None:
        rules, errors = load_rules_from_dir(RULES_DIR)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(rules), 4)

        sample_recs = [
            WaybillRecord(orig_order=1, carrier="圆通", three_seg_code="646-P06-00-229", province="山东省", city="滨州市", product_info="款号:K002 尺码 XL", sku="B001", tracking_no="YT1"),
            WaybillRecord(orig_order=2, carrier="中通", three_seg_code="501-E5", province="广东省", city="深圳市", product_info="款号:K001 尺码 L", sku="A002", tracking_no="791"),
            WaybillRecord(orig_order=3, carrier="中通", three_seg_code="155-Y6", province="浙江省", city="杭州市", product_info="款号:K001 尺码 S", sku="A001", tracking_no="792"),
            WaybillRecord(orig_order=4, carrier="顺丰", three_seg_code="106-B02", province="广东省", city="广州市", product_info="款号:K002 尺码 M", sku="", tracking_no="SF1"),
        ]

        # 规则 1：快递优先级(中通→圆通→顺丰) + 三段码片区(155华南A区 < 501华北区)
        r1 = next(r for r in rules if r.source_path.name.startswith("01_"))
        res1 = r1.apply(sample_recs)
        self.assertEqual([r.tracking_no for r in res1], ["792", "791", "YT1", "SF1"])

        # 规则 2：省份优先级(广东省→浙江省→山东省)
        r2 = next(r for r in rules if r.source_path.name.startswith("02_"))
        res2 = r2.apply(sample_recs)
        self.assertEqual([r.province for r in res2], ["广东省", "广东省", "浙江省", "山东省"])

        # 规则 3：SKU库位映射 + 正则提取款号/尺码(S < L)
        r3 = next(r for r in rules if r.source_path.name.startswith("03_"))
        res3 = r3.apply(sample_recs)
        self.assertEqual([r.tracking_no for r in res3], ["792", "791", "YT1", "SF1"])

        # Python 插件：SKU 优先（空 SKU 排尾）
        py_rule = next(r for r in rules if r.kind == "python")
        res_py = py_rule.apply(sample_recs)
        self.assertEqual([r.tracking_no for r in res_py], ["792", "791", "YT1", "SF1"])

    def test_broken_plugin_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "bad_rule.json").write_text("{invalid json", encoding="utf-8")
            (d / "bad_plugin.py").write_text("def broken(:\n  pass\n", encoding="utf-8")
            (d / "good.py").write_text("name='正常插件'\ndef sort_key(r): return (r.orig_order,)\n", encoding="utf-8")
            rules, errors = load_rules_from_dir(d)
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0].name, "正常插件")
            self.assertEqual(len(errors), 2)

    def test_erp_csv_and_xlsx_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # CSV 测试
            csv_path = Path(tmp) / "orders.csv"
            csv_path.write_text(
                "运单号,商品名称,SKU,数量,备注\n"
                "YT1000000000949,纯棉短袖T恤,SKU-B02,2,加急发货\n"
                "78000000000180,防晒衣,SKU-A01,1,礼盒装\n",
                encoding="utf-8-sig",
            )
            headers, rows = read_tabular_file(csv_path)
            mapping = guess_column_mapping(headers)
            self.assertEqual(mapping.tracking_col, "运单号")
            self.assertEqual(mapping.sku_col, "SKU")

            recs = [
                WaybillRecord(tracking_no="YT1000000000949", product_info=""),
                WaybillRecord(tracking_no="78000000000180", product_info="已有商品信息"),
            ]
            matched, total = merge_erp_into_records(recs, rows, mapping)
            self.assertEqual((matched, total), (2, 2))
            self.assertEqual(recs[0].sku, "SKU-B02")
            self.assertIn("纯棉短袖T恤", recs[0].product_info)  # 空商品信息已补全
            self.assertEqual(recs[1].product_info, "已有商品信息")  # 非空保留原值
            self.assertEqual(recs[1].sku, "SKU-A01")

            # Excel (.xlsx) 测试
            import openpyxl

            xlsx_path = Path(tmp) / "orders.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["快递单号", "品名", "商家编码", "件数", "卖家备注"])
            ws.append(["SF1234567890123", "蓝牙音箱", "SPK-01", "3", "防震包装"])
            wb.save(xlsx_path)
            wb.close()

            xh, xrows = read_tabular_file(xlsx_path)
            xmap = guess_column_mapping(xh)
            xrecs = [WaybillRecord(tracking_no="SF1234567890123", product_info="")]
            xm, xt = merge_erp_into_records(xrecs, xrows, xmap)
            self.assertEqual((xm, xt), (1, 1))
            self.assertEqual(xrecs[0].sku, "SPK-01")
            self.assertIn("蓝牙音箱", xrecs[0].product_info)


class TestMixedSegmentsPrintTicketAndSampleExport(unittest.TestCase):
    def test_mixed_batch_segmentation(self) -> None:
        recs = [
            WaybillRecord(tracking_no="X1", source_format="XPS"),
            WaybillRecord(tracking_no="X2", source_format="XPS"),
            WaybillRecord(tracking_no="R1", source_format="RAW", raw_payload=b"R1"),
            WaybillRecord(tracking_no="R2", source_format="RAW", raw_payload=b"R2"),
            WaybillRecord(tracking_no="X3", source_format="XPS"),
            WaybillRecord(tracking_no="R3", source_format="RAW", raw_payload=b"R3"),
        ]
        segs = split_into_segments(recs)
        self.assertEqual([(s.kind, [r.tracking_no for r in s.records]) for s in segs], [
            ("XPS", ["X1", "X2"]),
            ("RAW", ["R1", "R2"]),
            ("XPS", ["X3"]),
            ("RAW", ["R3"]),
        ])

    def test_print_ticket_paper_size_and_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            synth_xps = generate_image_only_barcode_xps(
                Path(tmp) / "synth_pt.xps", tracking_no="YT1000000000949"
            )
            cfg = PrinterPrintSettings(
                paper_preset="100x150",
                width_mm=100.0,
                height_mm=150.0,
                orientation="portrait",
                scale_mode="fit",
                offset_x_mm=2.5,
                offset_y_mm=-1.5,
                copies=2,
            )
            out_bytes = build_reordered_xps_bytes([PageSpec(synth_xps, 1)], print_settings=cfg)
            with zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zf:
                names = zf.namelist()
                self.assertIn("Metadata/Job_PT.xml", names)
                pt_xml = zf.read("Metadata/Job_PT.xml").decode("utf-8")
                self.assertIn("psk:PageMediaSize", pt_xml)
                self.assertIn(">100000<", pt_xml)
                self.assertIn(">150000<", pt_xml)
                self.assertIn("psk:JobCopiesAllDocuments", pt_xml)
                self.assertIn(">2<", pt_xml)

                p1 = zf.read("Documents/1/Pages/1.fpage").decode("utf-8")
                self.assertIn('Width="377.95"', p1)
                self.assertIn('Height="566.93"', p1)
                self.assertIn("RenderTransform=", p1)

            # 校准页测试
            cal_bytes = build_calibration_xps_bytes(cfg, printer_name="TestThermal")
            with zipfile.ZipFile(io.BytesIO(cal_bytes), "r") as zf:
                self.assertIn("Documents/1/Pages/1.fpage", zf.namelist())
                self.assertIn("Documents/1/Resources/Images/calibration.png", zf.namelist())
                self.assertIn("Metadata/Job_PT.xml", zf.namelist())

            # 打印设置按打印机持久化测试
            store = PrintSettingsStore(Path(tmp) / "ps.json")
            store.set("PrinterA", cfg)
            store2 = PrintSettingsStore(Path(tmp) / "ps.json")
            loaded = store2.get("PrinterA")
            self.assertEqual(loaded.paper_preset, "100x150")
            self.assertEqual(loaded.copies, 2)
            self.assertAlmostEqual(loaded.offset_x_mm, 2.5)

    def test_export_sample_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = ensure_synthetic_samples(Path(tmp) / "samples")
            recs_img = parse_file(paths["image_xps"])
            recs_tspl = parse_file(paths["tspl"])
            out_zip = Path(tmp) / "pack.zip"
            zip_path, cnt = export_sample_package([recs_img[0], recs_tspl[0]], out_zip)
            self.assertEqual(cnt, 2)
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertIn("manifest.json", names)
                self.assertEqual(set(names), {"pages/001.xps", "pages/002.tspl", "manifest.json"})
                self.assertEqual(zf.read("pages/002.tspl"), recs_tspl[0].raw_payload)
                self.assertTrue(any(n.startswith("pages/") for n in names))
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                self.assertEqual(manifest["count"], 2)


if __name__ == "__main__":
    unittest.main()
