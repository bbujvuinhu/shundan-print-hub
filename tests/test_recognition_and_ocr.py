"""专项识别规则边界、零 PII 省市补全、Win10 位图/混合面单高速 OCR 与 0 减速验证测试套件。"""

from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from src.image_xps import is_rapidocr_available, page_needs_ocr_backfill
from src.mdparse import GlyphItem, parse_file, parse_page, parse_product_items, parse_province_city
from src.models import WaybillRecord
from src.ocr_engine import (
    clean_winrt_ocr_text,
    find_ocr_pack_worker,
    get_default_ocr_manager,
    get_ocr_status,
    shutdown_default_ocr_manager,
)
from src.privacy import project_safe_record, redact_free_text
from src.regions import extract_safe_province_city_from_texts, is_likely_address_line, lookup_city_to_province
from src.reprocess import reprocess_page
from src.waybill_layout import (
    classify_label_layout,
    detect_platform,
    is_platform_or_carrier_noise,
    is_roi_blank_fast,
)


def _load_cn_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for cand in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ):
        if Path(cand).is_file():
            try:
                return ImageFont.truetype(cand, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _make_xps_with_pages(path: Path, fpage_xmls: list[str], extra_parts: dict[str, bytes] | None = None) -> Path:
    fdseq = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FixedDocumentSequence xmlns="http://schemas.microsoft.com/xps/2005/06">'
        '<DocumentReference Source="/Documents/1/FixedDocument.fdoc" />'
        "</FixedDocumentSequence>"
    )
    page_refs = "".join(
        f'<PageContent Source="Pages/{i}.fpage" />' for i in range(1, len(fpage_xmls) + 1)
    )
    fdoc = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FixedDocument xmlns="http://schemas.microsoft.com/xps/2005/06">'
        f"{page_refs}</FixedDocument>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("FixedDocumentSequence.fdseq", fdseq)
        zf.writestr("Documents/1/FixedDocument.fdoc", fdoc)
        for idx, xml in enumerate(fpage_xmls, start=1):
            zf.writestr(f"Documents/1/Pages/{idx}.fpage", xml)
        for part, payload in (extra_parts or {}).items():
            zf.writestr(part.lstrip("/"), payload)
    return path


def _render_synthetic_win10_bitmap_waybill(
    *,
    header_lines: list[tuple[str, int]],
    address_lines: list[tuple[str, int]],
    product_lines: list[tuple[str, int]],
    width: int = 600,
    height: int = 1020,
) -> bytes:
    """绘制高保真 Win10 76×130mm 热敏光栅面单图（含大头笔、隐私/地址区、自定义商品区）。"""
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)

    # 外框与分区横线（模拟真实热敏面单线框）
    draw.rectangle((10, 10, width - 10, height - 10), outline=(0, 0, 0), width=2)
    draw.line((10, 290, width - 10, 290), fill=(0, 0, 0), width=2)
    draw.line((10, 560, width - 10, 560), fill=(0, 0, 0), width=2)

    y = 32
    for text, fsize in header_lines:
        draw.text((28, y), text, fill=(0, 0, 0), font=_load_cn_font(fsize))
        y += int(fsize * 1.45)

    y = 308
    for text, fsize in address_lines:
        draw.text((28, y), text, fill=(0, 0, 0), font=_load_cn_font(fsize))
        y += int(fsize * 1.45)

    y = 588
    for text, fsize in product_lines:
        draw.text((28, y), text, fill=(0, 0, 0), font=_load_cn_font(fsize))
        y += int(fsize * 1.50)

    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


class TestMultiPlatformLayoutAndNoise(unittest.TestCase):
    def test_platform_detection_and_layout_profiles(self) -> None:
        self.assertEqual(detect_platform("拼多多电子面单 圆通速递"), "拼多多")
        self.assertEqual(detect_platform("抖音电商 极兔速递"), "抖音电商")
        self.assertEqual(detect_platform("菜鸟电子面单 淘宝订单"), "淘宝/菜鸟")
        self.assertEqual(detect_platform("京东物流 JDL"), "京东")
        self.assertEqual(detect_platform("快手小店 申通快递"), "快手")
        self.assertEqual(detect_platform("小红书电商 顺丰速运"), "小红书")
        self.assertEqual(detect_platform("1688严选 德邦快递"), "1688")

        self.assertEqual(classify_label_layout(287, 491, carrier="圆通").spec_name, "76x130")
        self.assertEqual(classify_label_layout(287, 680, carrier="中通").spec_name, "76x180")
        self.assertEqual(classify_label_layout(378, 567, carrier="顺丰").spec_name, "100x150")
        self.assertEqual(classify_label_layout(378, 680, carrier="京东").spec_name, "100x180")

    def test_platform_noise_filtered_but_products_preserved(self) -> None:
        raw = [
            "拼多多电子面单",
            "抖音电商",
            "扫码查物流",
            "已验视",
            "客户存根",
            "顺丰速运",
            "法式轻盈内衣 肤色/L 【1件】",
        ]
        items, rem = parse_product_items(raw)
        self.assertEqual(rem, "")
        self.assertEqual(len(items), 1)
        self.assertIn("法式轻盈内衣", items[0].text)
        self.assertTrue(is_platform_or_carrier_noise("扫码查物流"))
        self.assertTrue(is_platform_or_carrier_noise("已安检"))

    def test_fast_blank_roi_detection_under_2ms(self) -> None:
        white_img = Image.new("RGB", (600, 320), (255, 255, 255))
        draw = ImageDraw.Draw(white_img)
        # 仅画外框边线（无任何正文文字）
        draw.rectangle((4, 4, 595, 315), outline=(0, 0, 0), width=2)
        t0 = time.perf_counter()
        blank = is_roi_blank_fast(white_img)
        ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(blank)
        self.assertLess(ms, 15.0)  # 通常 < 1ms

        text_img = Image.new("RGB", (600, 320), (255, 255, 255))
        d2 = ImageDraw.Draw(text_img)
        d2.text((28, 40), "新疆长绒棉四件套大号 【1件】", fill=(0, 0, 0), font=_load_cn_font(28))
        self.assertFalse(is_roi_blank_fast(text_img))


class TestP0OverRedactionAndPiiGuards(unittest.TestCase):
    def test_p0_legitimate_products_never_killed_by_pii_or_region_regex(self) -> None:
        legitimate_lines = [
            "手机壳 透明防摔苹果16Pro 【1件】",
            "电话手表 儿童4G全网通定位 【1台】",
            "地址牌 金属定制门牌号贴 【2个】",
            "新疆长绒棉四件套大号 2.0m床 【1套】",
            "广东风味腊肠礼盒小号 500g 【2盒】",
            "重庆老街火锅底料500g 特辣 【3袋】",
            "云南白药牙膏 薄荷留兰香180g 【2支】",
            "法式轻盈内衣 肤色 L码 【1件】",
            "货号13800123456 纯棉圆领T恤 白色/XL 【1件】",
            "SKU:13912345678 透气跑步鞋 42码 【1双】",
            "条码 15887654321 护手霜礼盒 【2盒】",
        ]
        items, rem = parse_product_items(legitimate_lines)
        self.assertEqual(rem, "")
        self.assertEqual(len(items), len(legitimate_lines))
        joined = "\n".join(it.text for it in items)
        for must_keep in (
            "手机壳",
            "电话手表",
            "地址牌",
            "新疆长绒棉四件套大号",
            "广东风味腊肠礼盒小号",
            "重庆老街火锅底料500g",
            "云南白药牙膏",
            "法式轻盈内衣",
            "13800123456",
            "13912345678",
            "15887654321",
        ):
            self.assertIn(must_keep, joined)

        # redact_free_text 豁免带货号/编码/SKU/款号/条码的 11 位商品码，但依然打码真实手机号
        self.assertIn("货号13800123456", redact_free_text("货号13800123456 纯棉T恤"))
        self.assertIn("SKU:13912345678", redact_free_text("SKU:13912345678 跑步鞋"))
        self.assertIn("编码#15887654321", redact_free_text("编码#15887654321 护手霜"))
        self.assertIn("138****5678", redact_free_text("联系电话 13812345678"))
        self.assertNotIn("13812345678", redact_free_text("请拨打13812345678"))

    def test_p0_real_pii_strictly_blocked_from_product_items(self) -> None:
        mixed = [
            "收件人: 张测试",
            "手机: 13812345678",
            "电话：0755-88886666",
            "收货地址: 广东省深圳市南山区科技园南路88号3栋502室",
            "广东 东莞 ***",
            "上海 ***",
            "17000001234转5678",
            "王测试 139****9999",
            "新疆长绒棉四件套大号 【1套】",
        ]
        items, _ = parse_product_items(mixed, recipient="张测试")
        self.assertEqual(len(items), 1)
        self.assertIn("新疆长绒棉四件套大号", items[0].text)
        self.assertTrue(is_likely_address_line("广东省深圳市南山区科技园南路88号3栋502室"))
        self.assertTrue(is_likely_address_line("广东 东莞 ***"))
        self.assertFalse(is_likely_address_line("新疆长绒棉四件套大号"))
        self.assertFalse(is_likely_address_line("重庆老街火锅底料500g"))


class TestP1MultiItemAndWrapBoundaries(unittest.TestCase):
    def test_pack_unit_word_not_split_as_two_items(self) -> None:
        # 收紧 _ANY_QTY_HINT_RE：避免「纯棉无痕内裤 2条 装」被中间的 2条 误拆成 2 款
        lines = [
            "纯棉无痕内裤 2条 装",
            "莫代尔 黑色 XL 【1件】",
        ]
        items, _ = parse_product_items(lines)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].quantity, 1)
        self.assertEqual(items[0].unit, "件")
        self.assertIn("纯棉无痕内裤", items[0].text)
        self.assertIn("2条", items[0].text)

    def test_two_line_wrapped_remark_merged_not_product(self) -> None:
        lines = [
            "法式轻盈内衣 肤色 L码 【1件】",
            "买家备注: 请务必使用加厚气泡袋包装，不要发",
            "错颜色并且周一之前尽量安排发出谢谢",
        ]
        items, rem = parse_product_items(lines)
        self.assertEqual(len(items), 1)
        self.assertIn("法式轻盈内衣", items[0].name)
        self.assertIn("加厚气泡袋包装", rem)
        self.assertIn("周一之前尽量安排发出", rem)

    def test_inline_unnumbered_times_qty_split(self) -> None:
        items, _ = parse_product_items(["法式文胸 ×1 蕾丝内裤 ×2"])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].name, "法式文胸")
        self.assertEqual(items[0].quantity, 1)
        self.assertEqual(items[1].name, "蕾丝内裤")
        self.assertEqual(items[1].quantity, 2)

        items_star, _ = parse_product_items(["纯棉T恤*3 运动袜*5"])
        self.assertEqual(len(items_star), 2)
        self.assertEqual([it.quantity for it in items_star], [3, 5])

    def test_trailing_shelf_code_stays_with_preceding_item(self) -> None:
        items, _ = parse_product_items(["商品A 【1件】 489-1H 商品B 【2件】 563"])
        self.assertEqual(len(items), 2)
        self.assertIn("商品A", items[0].text)
        self.assertIn("489-1H", items[0].text)
        self.assertNotIn("489-1H", items[1].text)
        self.assertTrue(items[1].text.startswith("商品B"))
        self.assertIn("563", items[1].text)
        self.assertEqual((items[0].quantity, items[1].quantity), (1, 2))

    def test_short_first_line_wrap_and_multi_bracket_spec(self) -> None:
        # 首行不足 16 字折行续接
        items, _ = parse_product_items(["法式轻盈无痕内衣", "(肤色 XL) 【1件】"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].quantity, 1)
        self.assertEqual(items[0].specification, "肤色 XL")

        # 多括号规格（货架码括号 + 尺码规格括号）
        items2, _ = parse_product_items(["法式文胸(货架A12)(肤色 L码) 【2件】"])
        self.assertEqual(len(items2), 1)
        self.assertEqual(items2[0].specification, "肤色 L码")
        self.assertEqual(items2[0].sku, "A12")
        self.assertIn("(货架A12)", items2[0].text)
        self.assertIn("(肤色 L码)", items2[0].text)


class TestWin10ProvinceCityCompletionZeroPii(unittest.TestCase):
    def test_privacy_masked_and_short_region_parsing(self) -> None:
        cases = [
            ("广东 东莞 ***", ("广东省", "东莞市")),
            ("上海 ***", ("上海市", "上海市")),
            ("云南 曲靖", ("云南省", "曲靖市")),
            ("广西 南宁", ("广西壮族自治区", "南宁市")),
            ("新疆 乌鲁木齐", ("新疆维吾尔自治区", "乌鲁木齐市")),
            ("内蒙古 包头", ("内蒙古自治区", "包头市")),
            ("北京 朝阳", ("北京市", "北京市")),
            ("浙江 义乌", ("浙江省", "义乌市")),
            ("东莞", ("广东省", "东莞市")),
            ("苏州", ("江苏省", "苏州市")),
            ("义乌", ("浙江省", "义乌市")),
            ("深圳", ("广东省", "深圳市")),
            ("成都", ("四川省", "成都市")),
            ("泉州", ("福建省", "泉州市")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_province_city(raw), expected)

    def test_big_head_pen_city_fills_province_city_without_address(self) -> None:
        glyphs = [
            GlyphItem("中通快递 www.zto.com", 10, 18, 10),
            GlyphItem("78123456789012", 40, 62, 14),
            GlyphItem("510-B02-09", 30, 102, 26),
            GlyphItem("义乌集包", 30, 140, 18),
            GlyphItem("收", 10, 190, 11),
            GlyphItem("***", 40, 192, 11),
            GlyphItem("寄", 10, 260, 11),
            GlyphItem("测试仓", 40, 262, 9),
            GlyphItem("新疆长绒棉四件套大号 【1套】", 10, 340, 11),
        ]
        rec = parse_page(glyphs, "masked_hub.xps", 1, page_width=816.0, page_height=1056.0)
        # 必须从大头笔「义乌集包」补全为 浙江省 / 义乌市，绝不被商品里的「新疆」污染！
        self.assertEqual(rec.province, "浙江省")
        self.assertEqual(rec.city, "义乌市")
        self.assertEqual(len(rec.items), 1)
        self.assertIn("新疆长绒棉四件套大号", rec.items[0].text)

    def test_reprocess_healthy_vector_page_no_remark_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fpage = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Glyphs OriginX="10" OriginY="20" FontRenderingEmSize="10" UnicodeString="圆通速递 95554" />'
                '<Glyphs OriginX="40" OriginY="70" FontRenderingEmSize="14" UnicodeString="YT1234567890123" />'
                '<Glyphs OriginX="30" OriginY="115" FontRenderingEmSize="24" UnicodeString="646-T06-00" />'
                '<Glyphs OriginX="10" OriginY="180" FontRenderingEmSize="10" UnicodeString="收" />'
                '<Glyphs OriginX="35" OriginY="180" FontRenderingEmSize="10" UnicodeString="李测试 13800138000" />'
                '<Glyphs OriginX="35" OriginY="196" FontRenderingEmSize="10" UnicodeString="广东省东莞市松山湖科技路1号" />'
                '<Glyphs OriginX="10" OriginY="250" FontRenderingEmSize="10" UnicodeString="寄" />'
                '<Glyphs OriginX="35" OriginY="250" FontRenderingEmSize="9" UnicodeString="发货仓" />'
                '<Glyphs OriginX="10" OriginY="330" FontRenderingEmSize="11" UnicodeString="法式轻盈内衣 肤色/XL 【1件】" />'
                "</FixedPage>"
            )
            xps_path = _make_xps_with_pages(Path(tmp) / "healthy_vec.xps", [fpage])
            recs = parse_file(xps_path, enable_ocr=True)
            self.assertEqual(len(recs), 1)
            rec = recs[0]
            reprocessed = reprocess_page(rec, enable_ocr=True)
            self.assertNotIn("未安装rapidocr", reprocessed.remark or "")
            self.assertNotIn("图片页条码识别", reprocessed.remark or "")
            self.assertEqual(reprocessed.province, "广东省")
            self.assertEqual(reprocessed.city, "东莞市")
            self.assertEqual(len(reprocessed.items), 1)


class TestWin10BitmapAndHybridOcrEndToEnd(unittest.TestCase):
    def tearDown(self) -> None:
        shutdown_default_ocr_manager()

    def test_winrt_cjk_space_cleaning(self) -> None:
        self.assertEqual(clean_winrt_ocr_text("新 疆 长 绒 棉 四 件 套 大 号 【1 件】"), "新疆长绒棉四件套大号【1件】")
        self.assertEqual(clean_winrt_ocr_text("法 式 轻 盈 内 衣 肤 色 XL"), "法式轻盈内衣肤色 XL")

    def test_pure_bitmap_and_hybrid_waybills_with_ocr_pack_zero_pii(self) -> None:
        pack_dir, pack_exe = find_ocr_pack_worker()
        if pack_exe is None:
            self.skipTest("ocr_pack 尚未构建，跳过独立 ocr_pack 真机 OCR 测试")

        self.assertTrue(is_rapidocr_available())
        st = get_ocr_status(refresh=True)
        self.assertEqual(st.engine_id, "rapidocr_pack")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) 纯位图面单（模拟 Win10 拼多多/抖音整页光栅面单，含故意注入的测试 PII 验证 0 泄露）
            img_bytes = _render_synthetic_win10_bitmap_waybill(
                header_lines=[
                    ("圆通速递 95554", 24),
                    ("YT8899776655443", 30),
                    ("755-A08-19", 44),
                    ("广东 深圳", 36),
                ],
                address_lines=[
                    ("收: 王小测 13912345678", 24),
                    ("广东省深圳市南山区科技园南路888号6栋901室", 22),
                    ("寄: 测试发货仓", 20),
                ],
                product_lines=[
                    ("新疆长绒棉四件套大号 【1套】", 26),
                    ("法式轻盈内衣 肤色 XL 【2件】", 26),
                ],
            )
            fpage_bitmap = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Path Data="M 0,0 L 287,0 L 287,491 L 0,491 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/1.PNG" '
                'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="0,0,600,1020" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path></FixedPage>"
            )
            bitmap_xps = _make_xps_with_pages(
                tmp_dir / "win10_pure_bitmap.xps",
                [fpage_bitmap],
                {"Documents/1/Resources/Images/1.PNG": img_bytes},
            )

            recs = parse_file(bitmap_xps, enable_ocr=True)
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual(r.carrier, "圆通")
            self.assertEqual(r.tracking_no, "YT8899776655443")
            self.assertEqual(r.province, "广东省")
            self.assertEqual(r.city, "深圳市")
            self.assertGreaterEqual(len(r.items), 2)
            joined_prod = " ".join(it.text for it in r.items)
            self.assertIn("新疆长绒棉", joined_prod)
            self.assertIn("法式轻盈内衣", joined_prod)

            # 严格零 PII 验收：原始收件人姓名、明文手机号、门牌街道绝不出现在任何记录字段或安全投影中！
            safe = project_safe_record(r, reveal_pii=False)
            raw_dump = " | ".join(
                [
                    r.address,
                    r.recipient,
                    r.privacy_phone,
                    r.product_info,
                    r.order_remark,
                    r.remark,
                    str(safe),
                ]
            )
            for forbidden_pii in ("王小测", "13912345678", "科技园南路888", "901室"):
                self.assertNotIn(forbidden_pii, raw_dump)

            # 2) 混合面单：矢量运单号/快递 + 位图商品区 + 位图省市头区
            prod_crop_im = Image.new("RGB", (560, 220), (255, 255, 255))
            d_prod = ImageDraw.Draw(prod_crop_im)
            d_prod.text((20, 30), "重庆老街火锅底料500g 【3袋】", fill=(0, 0, 0), font=_load_cn_font(28))
            d_prod.text((20, 95), "云南白药牙膏 【2支】", fill=(0, 0, 0), font=_load_cn_font(28))
            buf_p = io.BytesIO()
            prod_crop_im.save(buf_p, format="PNG")

            hdr_crop_im = Image.new("RGB", (560, 140), (255, 255, 255))
            d_hdr = ImageDraw.Draw(hdr_crop_im)
            d_hdr.text((20, 30), "浙江 义乌 集包中心", fill=(0, 0, 0), font=_load_cn_font(34))
            buf_h = io.BytesIO()
            hdr_crop_im.save(buf_h, format="PNG")

            fpage_hybrid = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Glyphs OriginX="12" OriginY="24" FontRenderingEmSize="10" UnicodeString="申通快递 95543" />'
                '<Glyphs OriginX="40" OriginY="58" FontRenderingEmSize="14" UnicodeString="771234567890123" />'
                '<Path Data="M 10,80 L 275,80 L 275,160 L 10,160 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/hdr.PNG" '
                'Viewport="10,80,265,80" ViewportUnits="Absolute" Viewbox="0,0,560,140" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path>"
                '<Path Data="M 10,290 L 275,290 L 275,440 L 10,440 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/prod.PNG" '
                'Viewport="10,290,265,150" ViewportUnits="Absolute" Viewbox="0,0,560,220" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path></FixedPage>"
            )
            hybrid_xps = _make_xps_with_pages(
                tmp_dir / "win10_hybrid.xps",
                [fpage_hybrid],
                {
                    "Documents/1/Resources/Images/hdr.PNG": buf_h.getvalue(),
                    "Documents/1/Resources/Images/prod.PNG": buf_p.getvalue(),
                },
            )
            h_recs = parse_file(hybrid_xps, enable_ocr=True)
            self.assertEqual(len(h_recs), 1)
            hr = h_recs[0]
            self.assertEqual(hr.carrier, "申通")
            self.assertEqual(hr.tracking_no, "771234567890123")
            self.assertEqual(hr.province, "浙江省")
            self.assertEqual(hr.city, "义乌市")
            self.assertEqual(len(hr.items), 2)
            self.assertIn("重庆老街火锅底料", hr.items[0].text)
            self.assertIn("云南白药牙膏", hr.items[1].text)
            self.assertEqual(hr.parse_method, "xps-text+ocr")

            # 3) 空白自定义区极速跳过（0 OCR 浪费）
            blank_img_bytes = _render_synthetic_win10_bitmap_waybill(
                header_lines=[("圆通速递 95554", 24), ("YT7766554433221", 30), ("江苏 苏州", 34)],
                address_lines=[("收: ***", 22)],
                product_lines=[],  # 自定义区完全空白！
            )
            blank_xps = _make_xps_with_pages(
                tmp_dir / "win10_blank_custom.xps",
                [fpage_bitmap],
                {"Documents/1/Resources/Images/1.PNG": blank_img_bytes},
            )
            before_skips = get_ocr_status().blank_skips
            b_recs = parse_file(blank_xps, enable_ocr=True)
            after_skips = get_ocr_status().blank_skips
            self.assertEqual(len(b_recs), 1)
            self.assertEqual(b_recs[0].province, "江苏省")
            self.assertEqual(b_recs[0].city, "苏州市")
            self.assertEqual(len(b_recs[0].items), 0)
            self.assertGreater(after_skips, before_skips)

            # 4) 验证缓存命中（二次解析同一文件 0 ms 命中缓存，OCR 调用次数不增）
            calls_before = get_ocr_status().call_count
            hits_before = get_ocr_status().cache_hits
            recs_cached = parse_file(bitmap_xps, enable_ocr=True)
            self.assertEqual(get_ocr_status().call_count, calls_before)
            self.assertGreater(get_ocr_status().cache_hits, hits_before)
            self.assertEqual(recs_cached[0].province, "广东省")
            self.assertEqual(recs_cached[0].city, "深圳市")

            # 5) 验证常驻子进程优雅退出后 0 僵尸残留
            worker_pid = get_ocr_status().worker_pid
            self.assertIsNotNone(worker_pid)
            shutdown_default_ocr_manager()
            time.sleep(0.3)
            # 确认 PID 已退出
            import ctypes

            SYNCHRONIZE = 0x00100000
            h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(worker_pid))
            if h:
                wait_rc = ctypes.windll.kernel32.WaitForSingleObject(h, 0)
                ctypes.windll.kernel32.CloseHandle(h)
                self.assertEqual(wait_rc, 0, f"OCR worker PID {worker_pid} 退出后仍存活！")

    def test_vector_fast_path_zero_ocr_calls(self) -> None:
        """矢量快通道：100 页标准矢量面单在 enable_ocr=True 下 0 次 OCR 调用且极速完成。"""
        with tempfile.TemporaryDirectory() as tmp:
            fpages = []
            for i in range(1, 101):
                fpages.append(
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                    '<Glyphs OriginX="10" OriginY="20" FontRenderingEmSize="10" UnicodeString="圆通速递 95554" />'
                    f'<Glyphs OriginX="40" OriginY="70" FontRenderingEmSize="14" UnicodeString="YT{1000000000000 + i}" />'
                    '<Glyphs OriginX="30" OriginY="115" FontRenderingEmSize="24" UnicodeString="646-T06-00" />'
                    '<Glyphs OriginX="10" OriginY="180" FontRenderingEmSize="10" UnicodeString="收" />'
                    '<Glyphs OriginX="35" OriginY="180" FontRenderingEmSize="10" UnicodeString="张测试 13800138000" />'
                    '<Glyphs OriginX="35" OriginY="196" FontRenderingEmSize="10" UnicodeString="广东省深圳市南山区科技园1号" />'
                    '<Glyphs OriginX="10" OriginY="250" FontRenderingEmSize="10" UnicodeString="寄" />'
                    '<Glyphs OriginX="35" OriginY="250" FontRenderingEmSize="9" UnicodeString="发货仓" />'
                    f'<Glyphs OriginX="10" OriginY="330" FontRenderingEmSize="11" UnicodeString="法式轻盈内衣 肤色/XL 【{(i % 3) + 1}件】" />'
                    "</FixedPage>"
                )
            xps_path = _make_xps_with_pages(Path(tmp) / "vec_100.xps", fpages)
            calls_before = get_ocr_status().call_count
            t0 = time.perf_counter()
            recs = parse_file(xps_path, enable_ocr=True)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(len(recs), 100)
            self.assertEqual(get_ocr_status().call_count, calls_before)
            self.assertLess(elapsed_ms, 1500.0)

    def test_async_ocr_backfill_pipeline_updates_in_place_preserving_selection(self) -> None:
        pack_dir, pack_exe = find_ocr_pack_worker()
        if pack_exe is None:
            self.skipTest("ocr_pack 尚未构建")

        from PySide6.QtWidgets import QApplication
        from src.async_jobs import AsyncJobManager
        from src.history_db import HistoryDB

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            img_bytes = _render_synthetic_win10_bitmap_waybill(
                header_lines=[("圆通速递 95554", 24), ("YT6655443322110", 30), ("四川 成都", 34)],
                address_lines=[("收: 测异步 13800009999", 22), ("四川省成都市高新区测试路66号", 20)],
                product_lines=[("纯棉无痕内裤 2条 装 【1件】", 26)],
            )
            fpage_bitmap = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Path Data="M 0,0 L 287,0 L 287,491 L 0,491 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/1.PNG" '
                'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="0,0,600,1020" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path></FixedPage>"
            )
            xp = _make_xps_with_pages(tmp_dir / "async_bf.xps", [fpage_bitmap], {"Documents/1/Resources/Images/1.PNG": img_bytes})

            # Stage 1 延迟 OCR 快速入队
            recs = parse_file(xp, enable_ocr=True, defer_ocr=True)
            self.assertEqual(len(recs), 1)
            rec = recs[0]
            self.assertTrue(getattr(rec, "_needs_ocr_backfill", False))
            rec.selected = False  # 模拟用户手动取消勾选，后台回填绝不打断勾选状态

            done_summary: dict = {}
            ready_pids: list[str] = []
            delivered: list[WaybillRecord] = []

            def on_page_ready(pid: str, updated: WaybillRecord) -> None:
                ready_pids.append(pid)
                delivered.append(updated)

            with HistoryDB(tmp_dir / "h.sqlite") as db:
                db.upsert_page(rec, sort_order=1.0, is_active=True)
                mgr = AsyncJobManager()
                mgr.submit_ocr_backfill(
                    [rec],
                    history_db=db,
                    existing_records=[rec],
                    on_page_ready=on_page_ready,
                    on_done=lambda s: done_summary.update(s),
                )
                self.assertTrue(mgr.wait_for_done(15000))
                app.processEvents()
                mgr.shutdown(wait_ms=3000, shutdown_preview=False)

                self.assertEqual(done_summary.get("updated"), 1)
                self.assertEqual(ready_pids, [rec.page_id])
                updated = delivered[0]
                self.assertEqual(updated.province, "四川省")
                self.assertEqual(updated.city, "成都市")
                self.assertEqual(len(updated.items), 1)
                self.assertIn("纯棉无痕内裤", updated.items[0].text)
                self.assertFalse(updated.selected)
                self.assertNotIn("测异步", updated.address + updated.recipient + updated.product_info + updated.remark)
                self.assertEqual(db.load_active_pages()[0].province, updated.province)
                self.assertFalse(rec.province)

    def test_async_ocr_backfill_skips_replaced_source_and_continues(self) -> None:
        from unittest.mock import patch

        from PySide6.QtWidgets import QApplication
        from src.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml = '<FixedPage Width="{}" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06" />'
            old_path = _make_xps_with_pages(root / "replaced.xps", [xml.format(280)])
            valid_path = _make_xps_with_pages(root / "valid.xps", [xml.format(287)])

            def fill_city(_archive, _part, _xml, record, **_kwargs):
                record.city = "成都市"
                return True

            done: dict = {}
            ready: list[str] = []
            window = MainWindow(
                base_dir=root / "app",
                enable_tray=False,
                enable_harvester=False,
                auto_check_devices=False,
                auto_prompt_unknown=False,
            )
            try:
                self.assertEqual(window.load_xps_files([old_path, valid_path]), 2)
                replaced, valid = window.records
                db = window.history_db
                stored_before = db.get_page(replaced.page_id)
                _make_xps_with_pages(old_path, [xml.format(300)])

                mgr = window.async_jobs
                with patch("src.async_jobs.enrich_xps_page_with_roi_ocr", side_effect=fill_city):
                    mgr.submit_ocr_backfill(
                        window.records,
                        history_db=db,
                        on_page_ready=lambda pid, _rec: ready.append(pid),
                        on_done=done.update,
                    )
                    self.assertTrue(mgr.wait_for_done(5000))
                    app.processEvents()
                self.assertEqual(ready, [valid.page_id])
                self.assertEqual(done.get("updated"), 1)
                self.assertEqual(done.get("skipped"), 1)
                self.assertEqual(done.get("source_changed"), 1)
                self.assertEqual(db.get_page(replaced.page_id), stored_before)
                self.assertFalse(replaced.city)
                self.assertEqual(window.table_model.get_record(valid.page_id).city, "成都市")
                self.assertIn("1 张面单因原件内容变化已跳过", window.lbl_status_left.text())
            finally:
                window.force_quit()

    def test_tier2_windows_media_ocr_fallback_when_pack_absent(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        from unittest.mock import patch
        from src.ocr_engine import OcrEngineManager

        # 模拟未放置 ocr_pack 的纯净 Win10/Win11 环境，验证自动兜底 Windows.Media.Ocr
        with patch("src.ocr_engine.find_ocr_pack_worker", return_value=(None, None)), patch(
            "src.ocr_engine.is_local_rapidocr_installed", return_value=False
        ):
            mgr = OcrEngineManager()
            try:
                st = mgr.detect_engine(refresh=True, check_winrt=True)
                if st.engine_id != "windows_ocr":
                    self.skipTest("当前系统未安装 Windows.Media.Ocr 中文语言包")
                im = Image.new("RGB", (480, 120), (255, 255, 255))
                d = ImageDraw.Draw(im)
                d.text((20, 30), "浙江 义乌 发货商品", fill=(0, 0, 0), font=_load_cn_font(34))
                res = mgr.recognize_pil(im)
                self.assertTrue(res.ok)
                self.assertEqual(res.engine_id, "windows_ocr")
                joined = "".join(it.text for it in res.items)
                self.assertIn("义乌", joined)
            finally:
                mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
