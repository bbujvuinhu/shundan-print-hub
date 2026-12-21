"""Milestone 2 全链路合成测试与验收套件。

覆盖：
1. RenderTransform 水平平移/缩放正文保留 + 90°/270°/180° 旋转条码过滤；
2. 8 家主流快递（圆通、中通、顺丰、极兔、韵达、申通、邮政/EMS、京东）合成面单解析（含 76×130mm 与 100×180mm）；
3. 一单多款（3 款含前导零 SKU 001234、规格、数量、单位 + 独立买家/卖家备注 + 无隐私污染）解析、保序、SQLite 持久化与 ERP 同步；
4. 单页补识别 reprocess_page 与人工核正 apply_manual_override（保 page_id/顺序、写回 SQLite、即时重算重复与待核）；
5. privacy.py 脱敏投影完整断言；
6. excel_export.py 按筛选屏幕顺序导出严格文本 .xlsx（含 500 页多款压测与打印台账 .xlsx）+ openpyxl 回读校验；
7. PersistentWpfPreviewWorker 真实本机常驻渲染实测（PID 复用、冷/热耗时、快速连切抛弃陈旧请求、崩溃自动重启、shutdown 零残留）；
8. AsyncJobManager 在真实 Qt 事件循环下验证异步导入、重识别、打印、导出、预览与过时令牌丢弃（全程 mock，绝不触碰真实打印队列）。
"""

from __future__ import annotations

import ctypes
import io
import os
import tempfile
import threading
import time
import unittest
import pytest
import zipfile
from pathlib import Path

import openpyxl
from PIL import Image, ImageDraw
import zxingcpp

from src.async_jobs import AsyncJobManager
from src.erp_import import ErpColumnMapping, merge_erp_into_records
from src.excel_export import export_print_ledger_xlsx, export_screen_order_xlsx
from src.history_db import HistoryDB
from src.mdparse import (
    extract_page_glyphs_and_size,
    parse_file,
    parse_page,
    parse_product_items,
    parse_render_transform,
)
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    DUPLICATE_KIND_HISTORY,
    DUPLICATE_KIND_NONE,
    DUPLICATE_KIND_SESSION,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
    make_page_id,
)
from src.preview_worker import PersistentWpfPreviewWorker, PreviewRenderResult
from src.privacy import mask_address, mask_name, mask_phone, project_safe_record, redact_free_text
from src.reprocess import apply_manual_override, reprocess_page
from src.xps_preview import render_xps_file_page_png, shutdown_preview_worker
from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    REL_REQUIRED_RES,
    _build_content_types_xml,
    _build_rels_xml,
)
from tests.gen_synthetic_samples import generate_image_only_barcode_xps


def _make_text_waybill_xps(
    path: Path,
    pages: list[dict],
) -> Path:
    """构造多页纯合成标准 MS XPS（含自定义纸型尺寸、Glyphs 文本层与可选 RenderTransform）。"""
    font_uri = "/Documents/1/Resources/Fonts/11111111-2222-3333-4444-555555555555.odttf"
    fpage_rels = _build_rels_xml([(font_uri.lstrip("/"), REL_REQUIRED_RES)])
    page_contents: list[str] = []
    ct_map: dict[str, str] = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
        font_uri.lstrip("/"): CONTENT_TYPE_BY_EXT[".odttf"],
    }

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(font_uri.lstrip("/"), b"SYNTH-FONT")
        for idx, spec in enumerate(pages, start=1):
            w = str(spec.get("width", "287.24"))
            h = str(spec.get("height", "491.34"))
            glyph_xmls: list[str] = []
            for g in spec.get("glyphs", []):
                tf = f' RenderTransform="{g["transform"]}"' if g.get("transform") else ""
                glyph_xmls.append(
                    f'  <Glyphs Fill="#ff000000" FontUri="{font_uri}" '
                    f'FontRenderingEmSize="{g.get("fs", 10)}" '
                    f'OriginX="{g.get("x", 15)}" OriginY="{g.get("y", 20)}"'
                    f'{tf} UnicodeString="{g["text"]}" />'
                )
            fpage = (
                f'<FixedPage Width="{w}" Height="{h}" xmlns="{MSXPS_NS}" xml:lang="und">\n'
                + "\n".join(glyph_xmls)
                + "\n</FixedPage>"
            ).encode("utf-8")
            part = f"Documents/1/Pages/{idx}.fpage"
            rels_part = f"Documents/1/Pages/_rels/{idx}.fpage.rels"
            zf.writestr(part, fpage)
            zf.writestr(rels_part, fpage_rels)
            ct_map[part] = CONTENT_TYPE_BY_EXT[".fpage"]
            ct_map[rels_part] = CONTENT_TYPE_BY_EXT[".rels"]
            page_contents.append(f'  <PageContent Source="/{part}" Width="{w}" Height="{h}" />')

        fdoc = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<FixedDocument xmlns="{MSXPS_NS}">\n'
            + "\n".join(page_contents)
            + "\n</FixedDocument>"
        ).encode("utf-8")
        fdseq = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
            '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
            "</FixedDocumentSequence>"
        ).encode("utf-8")
        zf.writestr("_rels/.rels", _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]))
        zf.writestr("FixedDocumentSequence.fdseq", fdseq)
        zf.writestr("Documents/1/FixedDocument.fdoc", fdoc)
        zf.writestr("[Content_Types].xml", _build_content_types_xml(ct_map))
    return path


def _make_renderable_multipage_xps(path: Path, page_count: int = 10) -> Path:
    """生成可供真实 Windows WPF XpsDocument 打开并渲染的多页矢量/图片标准 MS XPS。"""
    w, h = "287.24", "491.34"
    ct_map: dict[str, str] = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
    }
    page_contents: list[str] = []

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx in range(1, page_count + 1):
            # 每页绘制带独特编号条纹与边框的真实 PNG 图片，确保 WPF 渲染出不同内容
            im = Image.new("RGB", (400, 680), (255, 255, 255))
            draw = ImageDraw.Draw(im)
            draw.rectangle([12, 12, 388, 668], outline=(20, 40, 80), width=4)
            # 按页码绘制不同条块位置，验证渲染页差异
            y_bar = 40 + (idx * 45) % 520
            draw.rectangle([40, y_bar, 360, y_bar + 36], fill=(30 + idx * 15, 90, 180))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            img_part = f"Documents/1/Resources/Images/p{idx}.png"
            zf.writestr(img_part, buf.getvalue())
            ct_map[img_part] = CONTENT_TYPE_BY_EXT[".png"]

            fpage = (
                f'<FixedPage Width="{w}" Height="{h}" xmlns="{MSXPS_NS}" xml:lang="und">\n'
                f'  <Path Data="M 0,0 L {w},0 {w},{h} 0,{h} Z">\n'
                f'    <Path.Fill>\n'
                f'      <ImageBrush ImageSource="/{img_part}" Viewbox="0,0,400,680" '
                f'ViewboxUnits="Absolute" Viewport="0,0,{w},{h}" ViewportUnits="Absolute" />\n'
                f'    </Path.Fill>\n'
                f'  </Path>\n'
                f'</FixedPage>'
            ).encode("utf-8")
            part = f"Documents/1/Pages/{idx}.fpage"
            rels_part = f"Documents/1/Pages/_rels/{idx}.fpage.rels"
            zf.writestr(part, fpage)
            zf.writestr(rels_part, _build_rels_xml([(img_part, REL_REQUIRED_RES)]))
            ct_map[part] = CONTENT_TYPE_BY_EXT[".fpage"]
            ct_map[rels_part] = CONTENT_TYPE_BY_EXT[".rels"]
            page_contents.append(f'  <PageContent Source="/{part}" Width="{w}" Height="{h}" />')

        fdoc = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<FixedDocument xmlns="{MSXPS_NS}">\n'
            + "\n".join(page_contents)
            + "\n</FixedDocument>"
        ).encode("utf-8")
        fdseq = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
            '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
            "</FixedDocumentSequence>"
        ).encode("utf-8")
        zf.writestr("_rels/.rels", _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]))
        zf.writestr("FixedDocumentSequence.fdseq", fdseq)
        zf.writestr("Documents/1/FixedDocument.fdoc", fdoc)
        zf.writestr("[Content_Types].xml", _build_content_types_xml(ct_map))
    return path


def _is_win_pid_alive(pid: int) -> bool:
    """使用 Win32 OpenProcess + GetExitCodeProcess 精确检查指定 PID 是否仍存活。"""
    if os.name != "nt" or not pid:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class TestRenderTransformAndCarriers(unittest.TestCase):
    def test_render_transform_keeps_horizontal_and_skips_rotated(self) -> None:
        self.assertEqual(parse_render_transform("1,0,0,1,15,25"), (1.0, 0.0, 0.0, 1.0, 15.0, 25.0))
        self.assertEqual(parse_render_transform("1.5 0 0 1.5 10 40"), (1.5, 0.0, 0.0, 1.5, 10.0, 40.0))

        fpage_xml = f"""
        <FixedPage Width="287.24" Height="491.34" xmlns="{MSXPS_NS}">
          <Glyphs FontRenderingEmSize="10" OriginX="5" OriginY="5" RenderTransform="1,0,0,1,10,20" UnicodeString="顺丰速运 95338" />
          <Glyphs FontRenderingEmSize="12" OriginX="0" OriginY="0" RenderTransform="1 0 0 1 15 55" UnicodeString="SF1234567890123" />
          <Glyphs FontRenderingEmSize="14" OriginX="10" OriginY="10" RenderTransform="2,0,0,2,0,100" UnicodeString="755-A02-01" />
          <Glyphs FontRenderingEmSize="10" OriginX="10" OriginY="10" RenderTransform="0,1,-1,0,260,80" UnicodeString="998877665544332" />
          <Glyphs FontRenderingEmSize="10" OriginX="10" OriginY="10" RenderTransform="0 -1 1 0 270 200" UnicodeString="ROTATED_270_DIGITS" />
          <Glyphs FontRenderingEmSize="10" OriginX="10" OriginY="10" RenderTransform="-1,0,0,-1,120,120" UnicodeString="INVERTED_180" />
          <Canvas RenderTransform="1,0,0,1,0,10">
            <Glyphs FontRenderingEmSize="10" OriginX="15" OriginY="200" UnicodeString="收" />
            <Glyphs FontRenderingEmSize="10" OriginX="35" OriginY="200" UnicodeString="张三丰 13812345678" />
            <Glyphs FontRenderingEmSize="10" OriginX="35" OriginY="218" UnicodeString="广东省深圳市南山区科技园路88号" />
          </Canvas>
          <Glyphs FontRenderingEmSize="10" OriginX="15" OriginY="310" UnicodeString="寄" />
          <Glyphs FontRenderingEmSize="9" OriginX="35" OriginY="310" UnicodeString="深圳总仓 13900000000" />
          <Glyphs FontRenderingEmSize="10" OriginX="0" OriginY="0" RenderTransform="1,0,0,1,15,380" UnicodeString="1. [001234] 机械键盘 黑色/87键 ×1件" />
        </FixedPage>
        """.encode("utf-8")

        glyphs, pw, ph = extract_page_glyphs_and_size(fpage_xml)
        texts = [g.text for g in glyphs]
        self.assertIn("顺丰速运 95338", texts)
        self.assertIn("SF1234567890123", texts)
        self.assertIn("755-A02-01", texts)
        self.assertIn("1. [001234] 机械键盘 黑色/87键 ×1件", texts)
        # 90°/270°/180° 旋转文本必须被过滤
        self.assertNotIn("998877665544332", texts)
        self.assertNotIn("ROTATED_270_DIGITS", texts)
        self.assertNotIn("INVERTED_180", texts)

        # 验证缩放矩阵正确换算坐标与字号：Origin(10,10) * 2 + (0,100) = (20, 120), fs=14*2=28
        seg_g = next(g for g in glyphs if g.text == "755-A02-01")
        self.assertAlmostEqual(seg_g.x, 20.0, places=2)
        self.assertAlmostEqual(seg_g.y, 120.0, places=2)
        self.assertAlmostEqual(seg_g.font_size, 28.0, places=2)

        rec = parse_page(glyphs, "tf.xps", 1, page_width=pw, page_height=ph)
        self.assertEqual(rec.carrier, "顺丰")
        self.assertEqual(rec.tracking_no, "SF1234567890123")
        self.assertEqual(rec.three_seg_code, "755-A02-01")
        self.assertEqual(rec.province, "广东省")
        self.assertEqual(rec.city, "深圳市")
        self.assertEqual(len(rec.items), 1)
        self.assertEqual(rec.items[0].sku, "001234")
        self.assertEqual(rec.items[0].quantity, 1)

    def test_eight_major_carriers_76x130_and_100x180(self) -> None:
        """测试 8 家主流快递在 76×130mm 与 100×180mm 两种纸型下的完整解析。"""
        specs = [
            ("圆通", "圆通速递 95554", "YT1000000000949", "646-P06-00-229", "广东省汕头市潮南区陈店镇1号", "广东省", "汕头市", "287.24", "491.34"),
            ("中通", "中通快递 www.zto.com 95311", "78123456789012", "501-E5 02", "浙江省杭州市西湖区文三路88号", "浙江省", "杭州市", "287.24", "491.34"),
            ("顺丰", "顺丰速运 95338", "SF1234567890123", "755A-B12-09", "广东省深圳市南山区科技园路100号", "广东省", "深圳市", "377.95", "680.31"),
            ("极兔", "极兔速递 956025", "JT5201314000001", "210-B15-08", "江苏省苏州市工业园区星湖街66号", "江苏省", "苏州市", "287.24", "491.34"),
            ("韵达", "韵达快递 95546", "4312345678901", "310-A08-12", "上海市浦东新区张江高科技园区99号", "上海市", "上海市", "377.95", "680.31"),
            ("申通", "申通快递 www.sto.cn 95543", "773123456789012", "100-C09-03", "北京市海淀区中关村大街10号", "北京市", "北京市", "287.24", "491.34"),
            ("邮政/EMS", "中国邮政 EMS 11183", "EA123456789CN", "510-001-09", "四川省成都市武侯区天府大道8号", "四川省", "成都市", "377.95", "680.31"),
            ("京东", "京东物流 950616", "JDVA12345678901", "020-JD05-12", "湖北省武汉市洪山区光谷大道50号", "湖北省", "武汉市", "377.95", "680.31"),
        ]
        pages = []
        for idx, (_exp_c, brand, tn, seg, addr, _p, _c, w, h) in enumerate(specs, start=1):
            is_large = float(h) > 600
            y_scale = 1.35 if is_large else 1.0
            pages.append(
                {
                    "width": w,
                    "height": h,
                    "glyphs": [
                        {"text": brand, "x": 15, "y": round(22 * y_scale, 1), "fs": 10},
                        {"text": tn, "x": 15, "y": round(52 * y_scale, 1), "fs": 12},
                        {"text": seg, "x": 15, "y": round(115 * y_scale, 1), "fs": 26},
                        {"text": "收", "x": 15, "y": round(205 * y_scale, 1), "fs": 10},
                        {"text": f"客户{idx} 138****000{idx}", "x": 36, "y": round(205 * y_scale, 1), "fs": 10},
                        {"text": addr, "x": 36, "y": round(225 * y_scale, 1), "fs": 10},
                        {"text": "寄", "x": 15, "y": round(305 * y_scale, 1), "fs": 10},
                        {"text": "品牌总仓 13900001111", "x": 36, "y": round(305 * y_scale, 1), "fs": 9},
                        {"text": f"1. [00{idx:04d}] 测试商品{idx} 黑色/L ×{idx}件", "x": 15, "y": round(395 * y_scale, 1), "fs": 10},
                        {"text": f"买家备注: 测试备注{idx}", "x": 15, "y": round(415 * y_scale, 1), "fs": 9},
                    ],
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            xps_path = _make_text_waybill_xps(Path(tmp) / "eight_carriers.xps", pages)
            recs = parse_file(xps_path)
            self.assertEqual(len(recs), 8)
            for idx, (rec, exp) in enumerate(zip(recs, specs), start=1):
                exp_carrier, _brand, exp_tn, exp_seg, _addr, exp_prov, exp_city, _w, _h = exp
                with self.subTest(carrier=exp_carrier):
                    self.assertEqual(rec.carrier, exp_carrier)
                    self.assertEqual(rec.tracking_no, exp_tn)
                    self.assertEqual(rec.three_seg_code, exp_seg)
                    self.assertEqual(rec.province, exp_prov)
                    self.assertEqual(rec.city, exp_city)
                    self.assertEqual(len(rec.items), 1)
                    self.assertEqual(rec.items[0].sku, f"00{idx:04d}")
                    self.assertEqual(rec.items[0].quantity, idx)
                    self.assertEqual(rec.items[0].unit, "件")
                    self.assertEqual(rec.order_remark, f"测试备注{idx}")
                    self.assertFalse(rec.needs_review)
                    self.assertTrue(rec.selected)


class TestMultiItemParsingPersistenceAndErp(unittest.TestCase):
    def test_multi_item_3_skus_remark_separation_no_pii_and_sqlite_roundtrip(self) -> None:
        raw_lines = [
            "1. [001234] 纯棉短袖T恤 黑色/XL ×2件",
            "2) SKU:005678 休闲长裤 (白色 M码) *3",
            "③ 货号:009012 运动船袜 5双",
            "买家备注: 请发顺丰，不要放驿站",
            "卖家备注: 赠品已放入",
            # 故意混入干扰/隐私/免责语，必须全部拦截不得混入 items
            "收: 张三丰 13812345678",
            "13812345678 转 1234",
            "广东省深圳市南山区科技园路88号A栋",
            "646-P06-00-229",
            "您对此单的签收代表您已收到快件包装完好无损",
            "本次服务使用中通官网 www.zto.com 公示的快递服务协议条款",
        ]
        items, order_remark = parse_product_items(
            raw_lines,
            tracking_no="YT1000000000949",
            three_seg_code="646-P06-00-229",
            recipient="张三丰 13812345678",
            address="广东省深圳市南山区科技园路88号A栋",
            privacy_phone="13812345678转1234",
        )
        self.assertEqual(len(items), 3)
        # 严格保持原序与前导零 SKU
        self.assertEqual([it.sku for it in items], ["001234", "005678", "009012"])
        self.assertEqual(items[0].name, "纯棉短袖T恤")
        self.assertEqual(items[0].specification, "黑色/XL")
        self.assertEqual(items[0].quantity, 2)
        self.assertEqual(items[0].unit, "件")
        self.assertIn("001234", items[0].text)

        self.assertEqual(items[1].name, "休闲长裤")
        self.assertEqual(items[1].specification, "白色 M码")
        self.assertEqual(items[1].quantity, 3)

        self.assertEqual(items[2].name, "运动船袜")
        self.assertEqual(items[2].quantity, 5)
        self.assertEqual(items[2].unit, "双")

        self.assertIn("请发顺丰，不要放驿站", order_remark)
        self.assertIn("赠品已放入", order_remark)

        # 确认无任何隐私/三段码/免责语混入 items
        joined_items = " ".join(it.text for it in items)
        for forbidden in ("张三丰", "13812345678", "科技园路", "646-P06-00-229", "包装完好", "协议条款", "买家备注", "卖家备注"):
            self.assertNotIn(forbidden, joined_items)

        # SQLite pages 表 items_json 与 order_remark 持久化回读验证
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.sqlite"
            sha = "abcdef0123456789" * 4
            rec = WaybillRecord(
                seq=1,
                orig_order=1,
                page=1,
                page_index=1,
                source_file="multi.xps",
                source_path="multi.xps",
                file_sha256=sha,
                page_id=make_page_id(sha, 0),
                carrier="圆通",
                tracking_no="YT1000000000949",
                three_seg_code="646-P06-00-229",
                product_info="; ".join(it.text for it in items),
                items=items,
                order_remark=order_remark,
            )
            with HistoryDB(db_path) as db:
                db.upsert_page(rec, sort_order=1.0, is_active=True)
                raw_row = db.get_page(rec.page_id)
                self.assertIsNotNone(raw_row)
                self.assertIn("001234", raw_row["items_json"])
                self.assertEqual(raw_row["order_remark"], order_remark)

            with HistoryDB(db_path) as db2:
                loaded = db2.load_active_pages()
                self.assertEqual(len(loaded), 1)
                self.assertEqual([it.sku for it in loaded[0].items], ["001234", "005678", "009012"])
                self.assertEqual([it.quantity for it in loaded[0].items], [2, 3, 5])
                self.assertEqual(loaded[0].order_remark, order_remark)

    def test_erp_merge_updates_items_and_order_remark(self) -> None:
        rec = WaybillRecord(tracking_no="SF1234567890123", product_info="")
        rows = [
            {"运单号": "SF1234567890123", "品名": "蓝牙耳机", "SKU": "001234", "数量": "2件", "备注": "礼盒装"},
            {"运单号": "SF1234567890123", "品名": "硅胶保护套", "SKU": "005678", "数量": "1个", "备注": "不要放快递柜"},
        ]
        mapping = ErpColumnMapping(
            tracking_col="运单号", product_col="品名", sku_col="SKU", qty_col="数量", remark_col="备注"
        )
        matched, total = merge_erp_into_records([rec], rows, mapping)
        self.assertEqual((matched, total), (1, 1))
        self.assertEqual(len(rec.items), 2)
        self.assertEqual([it.sku for it in rec.items], ["001234", "005678"])
        self.assertEqual([it.quantity for it in rec.items], [2, 1])
        self.assertEqual([it.unit for it in rec.items], ["件", "个"])
        self.assertIn("礼盒装", rec.order_remark)
        self.assertIn("不要放快递柜", rec.order_remark)


class TestReprocessAndManualOverride(unittest.TestCase):
    def test_reprocess_page_and_manual_override_with_db_and_duplicate_recalc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "history.sqlite"
            img_xps = generate_image_only_barcode_xps(tmp_dir / "barcode_page.xps", tracking_no="SF9998887776661")
            sha_other = "1111222233334444" * 4

            # 先解析拿到稳定 page_id，再模拟该页处于识别缺失状态并夹在队列中间位置（orig_order=2, sort_order=2.0）
            initial_rec = parse_file(img_xps)[0]
            stable_pid = initial_rec.page_id
            initial_rec.tracking_no = ""
            initial_rec.carrier = "待确认"
            initial_rec.orig_order = 2
            initial_rec.seq = 2
            apply_safety_review_policy(initial_rec)
            self.assertTrue(initial_rec.needs_review)
            self.assertFalse(initial_rec.selected)

            rec1 = WaybillRecord(
                seq=1, orig_order=1, page=1, page_index=1,
                source_file="other.xps", source_path="other.xps",
                file_sha256=sha_other, page_id=make_page_id(sha_other, 0),
                carrier="圆通", tracking_no="YT8888888888888",
            )
            rec3 = WaybillRecord(
                seq=3, orig_order=3, page=2, page_index=2,
                source_file="other.xps", source_path="other.xps",
                file_sha256=sha_other, page_id=make_page_id(sha_other, 1),
                carrier="中通", tracking_no="78123456789099",
            )
            all_recs = [rec1, initial_rec, rec3]

            with HistoryDB(db_path) as db:
                db.upsert_pages_batch(all_recs, is_active=True)
                # 记录一个历史已打印运单号，用于测试人工核正触发历史重复校验
                db.record_printed_batch(
                    [WaybillRecord(carrier="顺丰", tracking_no="SF7777777777777", page_index=1, page_id="pg_hist_0000")],
                    printer_name="MockPrinter",
                    printed_at="2026-12-14 09:00:00",
                )

                # 1. 单页补识别：恢复条码运单号与快递公司，保持 page_id、orig_order 与 SQLite sort_order 不变
                reprocessed = reprocess_page(initial_rec, history_db=db, existing_records=all_recs)
                self.assertIs(reprocessed, initial_rec)
                self.assertEqual(reprocessed.page_id, stable_pid)
                self.assertEqual(reprocessed.orig_order, 2)
                self.assertEqual(reprocessed.seq, 2)
                self.assertEqual(reprocessed.tracking_no, "SF9998887776661")
                self.assertEqual(reprocessed.carrier, "顺丰")
                self.assertFalse(reprocessed.needs_review)
                self.assertTrue(reprocessed.selected)
                row_after_rp = db.get_page(stable_pid)
                self.assertEqual(float(row_after_rp["sort_order"]), 2.0)

                # 2. 人工核正：修正多款商品、订单备注、三段码 -> 持久化并标记 manual_verified
                ov_items = [
                    ProductItem(name="加厚卫衣", sku="001234", specification="深灰/XL", quantity=2, unit="件", text="[001234] 加厚卫衣 深灰/XL ×2件")
                ]
                apply_manual_override(
                    initial_rec,
                    {
                        "carrier": "顺丰",
                        "tracking_no": "SF9998887776661",
                        "three_seg_code": "755-A09-02",
                        "items": ov_items,
                        "order_remark": "人工核正：优先发出",
                    },
                    history_db=db,
                    existing_records=all_recs,
                )
                self.assertTrue(initial_rec.manual_verified)
                self.assertEqual(initial_rec.three_seg_code, "755-A09-02")
                self.assertEqual(initial_rec.items[0].sku, "001234")
                self.assertEqual(initial_rec.order_remark, "人工核正：优先发出")
                self.assertFalse(initial_rec.needs_review)
                self.assertEqual(initial_rec.duplicate_kind, DUPLICATE_KIND_NONE)

                # 3. 人工改单号撞车队列中 rec1 -> 即时重算为 session 重复 & needs_review=True & selected=False
                apply_manual_override(
                    initial_rec,
                    {"carrier": "圆通", "tracking_no": "YT8888888888888"},
                    history_db=db,
                    existing_records=all_recs,
                )
                self.assertTrue(initial_rec.is_duplicate)
                self.assertEqual(initial_rec.duplicate_kind, DUPLICATE_KIND_SESSION)
                self.assertTrue(initial_rec.needs_review)
                self.assertFalse(initial_rec.selected)

                # 4. 人工改单号撞车历史已打印单号 -> 即时重算为 history 重复
                apply_manual_override(
                    initial_rec,
                    {"carrier": "顺丰", "tracking_no": "SF7777777777777"},
                    history_db=db,
                    existing_records=all_recs,
                )
                self.assertTrue(initial_rec.is_duplicate)
                self.assertEqual(initial_rec.duplicate_kind, DUPLICATE_KIND_HISTORY)
                self.assertTrue(initial_rec.needs_review)
                self.assertFalse(initial_rec.selected)

            # 5. 重启重读 SQLite 验证排序位与人工核正字段完整保留
            with HistoryDB(db_path) as db2:
                loaded = db2.load_active_pages()
                self.assertEqual([r.page_id for r in loaded], [rec1.page_id, stable_pid, rec3.page_id])
                mid = loaded[1]
                self.assertTrue(mid.manual_verified)
                self.assertEqual(mid.tracking_no, "SF7777777777777")
                self.assertEqual(mid.three_seg_code, "755-A09-02")
                self.assertEqual(mid.items[0].sku, "001234")
                self.assertEqual(mid.order_remark, "人工核正：优先发出")
                self.assertEqual(mid.duplicate_kind, DUPLICATE_KIND_HISTORY)


class TestPrivacyProjection(unittest.TestCase):
    def test_masking_functions_and_safe_record_projection(self) -> None:
        self.assertEqual(mask_name("张三丰"), "张*丰")
        self.assertEqual(mask_name("李四"), "李*")
        self.assertEqual(mask_name("张三丰 13812345678"), "张*丰 138****5678")

        self.assertEqual(mask_phone("13812345678"), "138****5678")
        self.assertEqual(mask_phone("13812345678 转 1234"), "138****5678 转 ****")
        self.assertEqual(mask_phone("17000001234转5678"), "170****1234转****")

        masked_addr = mask_address("广东省深圳市南山区科技园路88号A栋1201室", "广东省", "深圳市")
        self.assertEqual(masked_addr, "广东省深圳市***（已脱敏）")
        self.assertNotIn("南山区", masked_addr)
        self.assertNotIn("科技园路", masked_addr)
        self.assertNotIn("1201", masked_addr)
        self.assertEqual(mask_address("北京市海淀区中关村大街1号", "北京市", "北京市"), "北京市***（已脱敏）")

        redacted = redact_free_text("联系13812345678或13900001111 转 5678，单号001234567890123456")
        self.assertIn("138****5678", redacted)
        self.assertIn("139****1111 转 ****", redacted)
        self.assertIn("001234567890123456", redacted)
        self.assertNotIn("13812345678", redacted)
        self.assertNotIn("5678，", redacted)

        rec = WaybillRecord(
            page_id="pg_privacy_0001",
            page_index=1,
            carrier="顺丰",
            tracking_no="SF1234567890123",
            three_seg_code="755A-B12-09",
            province="广东省",
            city="深圳市",
            recipient="张三丰",
            privacy_phone="13812345678 转 1234",
            address="广东省深圳市南山区科技园路88号A栋1201室",
            product_info="[001234] 耳机（联系13812345678）",
            items=[ProductItem(name="耳机", sku="001234", specification="白色", quantity=1, unit="件", text="[001234] 耳机 13812345678")],
            order_remark="送前电联13812345678",
            needs_review=True,
            review_reasons=["测试待核"],
            duplicate_kind=DUPLICATE_KIND_SESSION,
            batch_state=BATCH_STATE_PENDING,
        )
        safe = project_safe_record(rec, reveal_pii=False)
        self.assertEqual(safe["recipient"], "张*丰")
        self.assertEqual(safe["privacy_phone"], "138****5678 转 ****")
        self.assertEqual(safe["address"], "广东省深圳市***（已脱敏）")
        self.assertNotIn("13812345678", safe["product_info"])
        self.assertNotIn("13812345678", safe["order_remark"])
        self.assertNotIn("13812345678", safe["items"][0]["text"])
        # 业务关键字段完整保留
        self.assertEqual(safe["page_id"], "pg_privacy_0001")
        self.assertEqual(safe["carrier"], "顺丰")
        self.assertEqual(safe["tracking_no"], "SF1234567890123")
        self.assertEqual(safe["three_seg_code"], "755A-B12-09")
        self.assertEqual(safe["province"], "广东省")
        self.assertEqual(safe["city"], "深圳市")
        self.assertEqual(safe["items"][0]["sku"], "001234")
        self.assertTrue(safe["needs_review"])
        self.assertEqual(safe["review_reasons"], ["测试待核"])
        self.assertEqual(safe["duplicate_kind"], DUPLICATE_KIND_SESSION)
        self.assertEqual(safe["batch_state"], BATCH_STATE_PENDING)

        revealed = project_safe_record(rec, reveal_pii=True)
        self.assertEqual(revealed["recipient"], "张三丰")
        self.assertEqual(revealed["address"], "广东省深圳市南山区科技园路88号A栋1201室")


class TestExcelExportStrictTextAndLedger(unittest.TestCase):
    def test_screen_order_xlsx_multi_item_text_cells_and_500_row_scale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. 空表导出合法 .xlsx
            empty_xlsx = tmp_dir / "empty.xlsx"
            empty_res = export_screen_order_xlsx([], empty_xlsx, filters_summary="快递=圆通")
            self.assertEqual(empty_res["total_pages"], 0)
            self.assertEqual(empty_res["total_rows"], 0)
            wb_e = openpyxl.load_workbook(empty_xlsx)
            try:
                self.assertEqual(wb_e.sheetnames, ["面单明细", "汇总与筛选"])
                self.assertEqual(wb_e["面单明细"].max_row, 1)
                self.assertEqual(wb_e["面单明细"].cell(1, 1).value, "屏序")
            finally:
                wb_e.close()

            # 2. 多款保序 + 18 位前导零运单号 + 前导零 SKU + 待核无 items 页 + 零隐私明文
            rec_a = WaybillRecord(
                page_id="pg_screen_0001",
                page_index=1,
                source_file="batch_a.xps",
                carrier="中通",
                tracking_no="001234567890123456",  # 18 位前导零长单号
                three_seg_code="001-A02-003",
                province="浙江省",
                city="杭州市",
                recipient="张三丰",
                privacy_phone="13812345678 转 4321",
                address="浙江省杭州市西湖区文三路999号8栋302",
                order_remark="急件勿放驿站 联系13812345678",
                items=[
                    ProductItem(name="纯棉T恤", sku="001234", specification="黑色/XL", quantity=2, unit="件", text="[001234] 纯棉T恤 黑色/XL ×2件"),
                    ProductItem(name="牛仔裤", sku="000099", specification="深蓝/32", quantity=1, unit="条", text="[000099] 牛仔裤 深蓝/32 ×1条"),
                    ProductItem(name="船袜", sku="008800", specification="白色/均码", quantity=5, unit="双", text="[008800] 船袜 白色/均码 ×5双"),
                ],
            )
            rec_b = WaybillRecord(
                page_id="pg_screen_0002",
                page_index=2,
                source_file="batch_b.xps",
                carrier="待确认",
                tracking_no="",
                three_seg_code="010-B05",
                province="广东省",
                city="深圳市",
                recipient="李四",
                address="广东省深圳市南山区高新南一道18号",
                product_info="散装配件未拆分",
                needs_review=True,
                review_reasons=["缺失运单号", "快递待确认/未知"],
            )

            out_xlsx = tmp_dir / "screen_order.xlsx"
            res = export_screen_order_xlsx(
                [rec_a, rec_b],
                out_xlsx,
                include_review=True,
                redact_pii=True,
                filters_summary={"快递筛选": "全部", "仅看异常": "否"},
            )
            self.assertEqual(res["total_pages"], 2)
            self.assertEqual(res["total_rows"], 4)
            self.assertEqual(res["review_count"], 1)

            wb = openpyxl.load_workbook(out_xlsx)
            try:
                ws = wb["面单明细"]
                headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
                self.assertEqual(ws.freeze_panes, "A2")
                self.assertIsNotNone(ws.auto_filter.ref)
                # 默认脱敏不包含收件人/隐私号/地址列
                self.assertNotIn("收件人", headers)
                self.assertNotIn("隐私号", headers)
                self.assertNotIn("地址", headers)

                col = {h: i + 1 for i, h in enumerate(headers)}
                self.assertEqual(ws.max_row, 5)  # 1 表头 + 3 款 + 1 无款待核行

                # 验证屏序与同页 3 款连续保原序
                self.assertEqual([ws.cell(r, col["屏序"]).value for r in range(2, 6)], [1, 1, 1, 2])
                self.assertEqual([ws.cell(r, col["款序"]).value for r in range(2, 5)], [1, 2, 3])
                self.assertEqual([ws.cell(r, col["SKU"]).value for r in range(2, 5)], ["001234", "000099", "008800"])

                # 绝对文本单元格红线断言（运单号、三段码、SKU、page_id）
                for r in range(2, 5):
                    for col_name, expected in (
                        ("运单号", "001234567890123456"),
                        ("三段码", "001-A02-003"),
                        ("page_id", "pg_screen_0001"),
                    ):
                        cell = ws.cell(r, col[col_name])
                        self.assertIs(type(cell.value), str)
                        self.assertEqual(cell.value, expected)
                        self.assertEqual(cell.data_type, "s")
                        self.assertEqual(cell.number_format, "@")
                    sku_cell = ws.cell(r, col["SKU"])
                    self.assertIs(type(sku_cell.value), str)
                    self.assertEqual(sku_cell.data_type, "s")
                    self.assertEqual(sku_cell.number_format, "@")

                # 无 items 待核页保留 product_info 与待核原因
                self.assertEqual(ws.cell(5, col["商品明细原文"]).value, "散装配件未拆分")
                self.assertIn("缺失运单号", ws.cell(5, col["待核原因"]).value)

                # 全表零明文隐私泄露
                all_cells_text = "\n".join(
                    str(ws.cell(r, c).value or "")
                    for r in range(1, ws.max_row + 1)
                    for c in range(1, ws.max_column + 1)
                )
                for pii in ("张三丰", "李四", "13812345678", "文三路999号", "高新南一道18号", "4321"):
                    self.assertNotIn(pii, all_cells_text)

                # 汇总与筛选表校验
                ws_sum = wb["汇总与筛选"]
                sum_kv = {ws_sum.cell(r, 1).value: ws_sum.cell(r, 2).value for r in range(2, ws_sum.max_row + 1)}
                self.assertEqual(sum_kv["总页数"], 2)
                self.assertEqual(sum_kv["总明细行数"], 4)
                self.assertEqual(sum_kv["待核数"], 1)
            finally:
                wb.close()

            # 3. 500 行多款压测（250 页 × 2 款 = 500 明细行）
            bulk_recs: list[WaybillRecord] = []
            for i in range(1, 251):
                bulk_recs.append(
                    WaybillRecord(
                        page_id=f"pg_bulk_{i:04d}",
                        page_index=i,
                        source_file="bulk500.xps",
                        carrier="圆通",
                        tracking_no=f"00{i:016d}",
                        three_seg_code=f"001-B{i:03d}-01",
                        province="广东省",
                        city="广州市",
                        items=[
                            ProductItem(name=f"上衣{i}", sku=f"00{i:04d}", specification="黑色/L", quantity=1, unit="件", text=f"[00{i:04d}] 上衣{i}"),
                            ProductItem(name=f"下装{i}", sku=f"01{i:04d}", specification="蓝色/M", quantity=2, unit="条", text=f"[01{i:04d}] 下装{i}"),
                        ],
                    )
                )
            bulk_xlsx = tmp_dir / "bulk_500_rows.xlsx"
            t0 = time.perf_counter()
            bulk_res = export_screen_order_xlsx(bulk_recs, bulk_xlsx)
            bulk_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(bulk_res["total_pages"], 250)
            self.assertEqual(bulk_res["total_rows"], 500)
            self.assertLess(bulk_ms, 15000.0)

            wb_bulk = openpyxl.load_workbook(bulk_xlsx)
            try:
                ws_b = wb_bulk["面单明细"]
                self.assertEqual(ws_b.max_row, 501)
                self.assertEqual(ws_b.cell(2, 4).value, "000000000000000001")
                self.assertEqual(ws_b.cell(2, 4).number_format, "@")
                self.assertEqual(ws_b.cell(501, 10).value, "010250")
                self.assertEqual(ws_b.cell(501, 10).number_format, "@")
            finally:
                wb_bulk.close()

            # 4. 打印台账 .xlsx 校验
            ledger_xlsx = tmp_dir / "print_ledger.xlsx"
            batches = [
                {
                    "batch_id": "bat_000123456789",
                    "idempotency_key": "000123456789012345",
                    "printer_name": "MockThermal",
                    "channel": "xps",
                    "total_pages": 2,
                    "status": BATCH_STATE_CONFIRMED,
                    "is_reprint": 0,
                    "created_at": "2026-12-14 10:00:00",
                    "updated_at": "2026-12-14 10:00:05",
                    "error_message": "",
                }
            ]
            attempts = [
                {
                    "attempt_id": "att_0001",
                    "batch_id": "bat_000123456789",
                    "seq_in_batch": 1,
                    "page_id": "pg_screen_0001",
                    "tracking_no": "001234567890123456",
                    "carrier": "中通",
                    "status": BATCH_STATE_CONFIRMED,
                    "spool_job_id": "00042",
                    "reprint_flag": 0,
                    "error_message": "",
                    "created_at": "2026-12-14 10:00:00",
                    "updated_at": "2026-12-14 10:00:05",
                }
            ]
            led_res = export_print_ledger_xlsx(batches, attempts, ledger_xlsx)
            self.assertEqual(led_res["batch_count"], 1)
            self.assertEqual(led_res["attempt_count"], 1)

            wb_l = openpyxl.load_workbook(ledger_xlsx)
            try:
                self.assertEqual(wb_l.sheetnames, ["打印批次汇总", "逐页打印明细"])
                c_bid = wb_l["打印批次汇总"].cell(2, 1)
                self.assertEqual(c_bid.value, "bat_000123456789")
                self.assertEqual(c_bid.number_format, "@")
                c_tn = wb_l["逐页打印明细"].cell(2, 6)
                self.assertIs(type(c_tn.value), str)
                self.assertEqual(c_tn.value, "001234567890123456")
                self.assertEqual(c_tn.number_format, "@")
                self.assertEqual(c_tn.data_type, "s")
            finally:
                wb_l.close()


class TestPersistentWpfPreviewWorker(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "WPF preview worker requires Windows")
    def test_persistent_process_reuse_debounce_restart_and_clean_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xps_10 = _make_renderable_multipage_xps(Path(tmp) / "ten_pages.xps", page_count=10)
            worker = PersistentWpfPreviewWorker(max_cache_size=4, debounce_ms=40)
            child_pid: int | None = None
            restarted_pid: int | None = None
            try:
                # 1. 冷启动首帧渲染 + 连续热渲染复用同一 PID
                t_cold0 = time.perf_counter()
                r1 = worker.render_standard_xps(xps_10, page_index_0based=0, dpi=150, max_width=720, page_id="pg_01")
                cold_ms = (time.perf_counter() - t_cold0) * 1000.0
                self.assertTrue(r1.ok, f"冷启动渲染失败: {r1.error}")
                self.assertTrue(r1.png_bytes and r1.png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertGreater(r1.width, 0)
                self.assertGreater(r1.height, 0)
                child_pid = r1.pid
                self.assertIsNotNone(child_pid)
                self.assertEqual(worker.pid, child_pid)

                t_warm0 = time.perf_counter()
                r2 = worker.render_standard_xps(xps_10, page_index_0based=1, dpi=150, max_width=720, page_id="pg_02")
                warm_ms = (time.perf_counter() - t_warm0) * 1000.0
                self.assertTrue(r2.ok, f"热渲染失败: {r2.error}")
                self.assertEqual(r2.pid, child_pid, "连续渲染必须复用同一个常驻 PowerShell PID")
                self.assertNotEqual(r1.png_bytes, r2.png_bytes)

                # 2. LRU 缓存命中验证
                r1_cached = worker.render_standard_xps(xps_10, page_index_0based=0, dpi=150, max_width=720, page_id="pg_01")
                self.assertTrue(r1_cached.ok and r1_cached.from_cache)
                self.assertEqual(r1_cached.png_bytes, r1.png_bytes)

                # 3. 兼容 xps_preview.render_xps_file_page_png 接口复用该 worker
                via_facade = render_xps_file_page_png(xps_10, 3, page_id="pg_03", worker=worker)
                self.assertTrue(via_facade and via_facade.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(worker.pid, child_pid)

                # 4. 快速连切 10 页：最新请求优先防抖/抛弃陈旧请求
                worker.clear_cache()
                before_renders = worker.render_count
                before_drops = worker.dropped_count
                futs = [
                    worker.submit_latest(
                        xps_10,
                        page_index_1based=idx,
                        page_id=f"rapid_{idx:02d}",
                        dpi=150,
                        max_width=720,
                        direct_standard_xps=True,
                    )
                    for idx in range(1, 11)
                ]
                final_res = futs[-1].result(timeout=15.0)
                early_results = [f.result(timeout=5.0) for f in futs[:-1]]
                self.assertTrue(final_res.ok, f"最新页渲染失败: {final_res.error}")
                self.assertEqual(final_res.cache_key, "rapid_10")
                self.assertEqual(final_res.pid, child_pid)
                dropped_early = sum(1 for er in early_results if er.dropped)
                self.assertGreaterEqual(dropped_early, 8, f"应抛弃绝大多数陈旧请求，实际仅抛弃 {dropped_early}")
                self.assertGreaterEqual(worker.dropped_count - before_drops, 8)
                self.assertLessEqual(worker.render_count - before_renders, 2)

                # 5. 模拟常驻子进程意外退出 -> 自动透明重启并恢复渲染
                with worker._proc_lock:
                    assert worker._proc is not None
                    worker._proc.terminate()
                    worker._proc.wait(timeout=3.0)
                r_recovered = worker.render_standard_xps(
                    xps_10, page_index_0based=4, dpi=150, max_width=720, page_id="pg_05", use_cache=False
                )
                self.assertTrue(r_recovered.ok, f"崩溃自动重启后渲染失败: {r_recovered.error}")
                restarted_pid = r_recovered.pid
                self.assertIsNotNone(restarted_pid)
                self.assertNotEqual(restarted_pid, child_pid)
                self.assertGreaterEqual(worker.restart_count, 1)

                # 记录冷/热耗时信息供观测
                self.assertGreater(cold_ms, 0.0)
                self.assertGreater(warm_ms, 0.0)
            finally:
                worker.shutdown()
                shutdown_preview_worker()

            # 6. 验证 shutdown() 后子进程彻底退出，0 僵尸残留
            time.sleep(0.15)
            self.assertIsNone(worker.pid)
            if child_pid:
                self.assertFalse(_is_win_pid_alive(child_pid), f"旧子进程 PID={child_pid} 仍有残留")
            if restarted_pid:
                self.assertFalse(_is_win_pid_alive(restarted_pid), f"重启子进程 PID={restarted_pid} 仍有残留")


@pytest.mark.usefixtures("formal_session")
class TestAsyncJobManagerQtLoop(unittest.TestCase):
    def test_async_import_reprocess_print_export_preview_and_stale_generation_drop(self) -> None:
        from PySide6.QtCore import QCoreApplication

        app = QCoreApplication.instance() or QCoreApplication([])

        def _pump_until(pred, timeout_sec: float = 15.0) -> bool:
            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                app.processEvents()
                if pred():
                    return True
                time.sleep(0.01)
            app.processEvents()
            return bool(pred())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "async_history.sqlite"
            xps_path = generate_image_only_barcode_xps(tmp_dir / "async_barcode.xps", tracking_no="SF5556667778889")
            xlsx_out = tmp_dir / "async_export.xlsx"

            mgr = AsyncJobManager(max_threads=4)
            try:
                with HistoryDB(db_path) as db:
                    # 1. 异步导入 + 进度回调 + 单事务 WAL 入库
                    imp_done: list[dict] = []
                    imp_prog: list[tuple[int, int, str]] = []
                    mgr.import_finished.connect(lambda _jid, res: imp_done.append(res))
                    mgr.job_progress.connect(lambda _jid, cur, tot, msg: imp_prog.append((cur, tot, msg)))

                    mgr.submit_import([xps_path], history_db=db)
                    self.assertTrue(_pump_until(lambda: len(imp_done) == 1), "异步导入超时")
                    self.assertEqual(len(imp_done[0]["records"]), 1)
                    self.assertGreaterEqual(len(imp_prog), 1)
                    rec = imp_done[0]["records"][0]
                    self.assertEqual(rec.tracking_no, "SF5556667778889")

                    # 2. 异步单页补识别（原地按 page_id 回报）
                    rec.tracking_no = ""
                    rec.carrier = "待确认"
                    reproc_done: list[tuple[str, WaybillRecord]] = []
                    mgr.reprocess_finished.connect(lambda _jid, pid, r: reproc_done.append((pid, r)))
                    mgr.submit_reprocess(rec, history_db=db, existing_records=[rec])
                    self.assertTrue(_pump_until(lambda: len(reproc_done) == 1), "异步补识别超时")
                    self.assertEqual(reproc_done[0][0], rec.page_id)
                    self.assertEqual(reproc_done[0][1].tracking_no, "SF5556667778889")

                    # 3. 异步打印（全程 mock，严禁触碰真实打印机）+ 锁定顺序验证
                    prt_done: list[dict] = []
                    captured_order: list[str] = []

                    def _mock_print(locked_recs, printer_name, **_kw):
                        captured_order.extend([r.page_id for r in locked_recs])
                        return {"ok": True, "printer": printer_name, "count": len(locked_recs)}

                    mgr.print_finished.connect(lambda _jid, res: prt_done.append(res))
                    src_list = [rec]
                    mgr.submit_print(src_list, "MockVirtualPrinter", print_fn=_mock_print)
                    src_list.clear()  # 立即清空调用方列表，验证后台已锁定快照
                    self.assertTrue(_pump_until(lambda: len(prt_done) == 1), "异步打印超时")
                    self.assertTrue(prt_done[0]["ok"])
                    self.assertEqual(captured_order, [rec.page_id])

                    # 4. 异步导出 .xlsx
                    exp_done: list[dict] = []
                    mgr.export_finished.connect(lambda _jid, res: exp_done.append(res))
                    mgr.submit_export_xlsx([rec], xlsx_out)
                    self.assertTrue(_pump_until(lambda: len(exp_done) == 1), "异步导出超时")
                    self.assertTrue(xlsx_out.is_file())
                    self.assertEqual(exp_done[0]["total_pages"], 1)

                    # 5. 异步打印机枚举任务（全程 mock）
                    dev_done: list[tuple[str, object]] = []
                    mgr.printer_task_finished.connect(lambda _jid, act, res: dev_done.append((act, res)))
                    mgr.submit_printer_task("list_printers", task_fn=lambda: ["MockPrinterA", "MockPrinterB"])
                    self.assertTrue(_pump_until(lambda: len(dev_done) == 1), "异步设备任务超时")
                    self.assertEqual(dev_done[0], ("list_printers", ["MockPrinterA", "MockPrinterB"]))

                    # 6. 异步预览 + 单调 generation 过时令牌丢弃验证
                    gate = threading.Event()
                    prv_ready: list[tuple[str, int, PreviewRenderResult]] = []
                    mgr.preview_ready.connect(lambda key, gen, res: prv_ready.append((key, gen, res)))

                    def _slow_render(src, p_idx, *, page_id="", **_kw):
                        if page_id != "pg_gen_5":
                            gate.wait(timeout=2.0)
                        return PreviewRenderResult(ok=True, png_bytes=b"\x89PNG\r\n\x1a\nFAKE", width=100, height=150, cache_key=page_id)

                    gens: list[int] = []
                    for k in range(1, 6):
                        _jid, g = mgr.submit_preview(xps_path, 1, page_id=f"pg_gen_{k}", render_fn=_slow_render)
                        gens.append(g)
                    gate.set()

                    self.assertTrue(_pump_until(lambda: len(prv_ready) >= 1 and mgr.wait_for_done(50)), "异步预览超时")
                    # 只允许最新 generation (第 5 次) 触发 preview_ready，前 4 次过时响应被彻底丢弃
                    self.assertEqual(len(prv_ready), 1)
                    self.assertEqual(prv_ready[0][0], "pg_gen_5")
                    self.assertEqual(prv_ready[0][1], gens[-1])
                    self.assertGreaterEqual(mgr.stale_preview_dropped, 4)
            finally:
                mgr.shutdown(wait_ms=5000, shutdown_preview=False)


if __name__ == "__main__":
    unittest.main()
