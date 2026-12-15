"""聚合单打印助手核心模块单元测试（解析、省市提取、多级排序、XPS 重写页序、资源冲突隔离）。"""

from __future__ import annotations

import csv
import io
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from src.mdparse import WaybillRecord, parse_file, parse_province_city
from src.print_logger import append_print_log
from src.sorting import SortLevel, SortPreset, load_presets, sort_records, save_presets
from src.xps_rewriter import (
    MSXPS_NS,
    PageSpec,
    build_reordered_xps_bytes,
    build_reordered_xps_file,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"


def _make_synthetic_xps(
    path: Path,
    *,
    tracking_no: str,
    width: str = "287.24",
    height: str = "491.34",
    font_bytes: bytes = b"FONT-BYTES",
    image_bytes: bytes = b"IMG-BYTES",
    dict_tag: str = "DICT-A",
) -> Path:
    """构造一个带固定尺寸、同名资源（字体/图片/资源字典）的最小标准 XPS 包。"""
    font_uri = "/Documents/1/Resources/Fonts/11111111-2222-3333-4444-555555555555.odttf"
    img_uri = "/Documents/1/Resources/Images/1.JPG"
    dict_uri = "/Resources/_D1.dict"

    fpage = (
        f'<FixedPage Width="{width}" Height="{height}" xmlns="{MSXPS_NS}" xml:lang="und">'
        f'  <FixedPage.Resources><ResourceDictionary Source="{dict_uri}" /></FixedPage.Resources>'
        f'  <Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="12" '
        f'OriginX="10" OriginY="40" UnicodeString="{tracking_no}" />'
        f'  <Path Data="M 0,0 L 10,0 10,10 0,10 Z">'
        f'    <Path.Fill><ImageBrush ImageSource="{img_uri}" Viewbox="0,0,10,10" Viewport="0,0,10,10" /></Path.Fill>'
        f"  </Path>"
        f"</FixedPage>"
    )
    dict_xml = (
        f'<ResourceDictionary xmlns="{MSXPS_NS}" xmlns:x="{MSXPS_NS}/resourcedictionary-key">'
        f'  <!-- {dict_tag} -->'
        f'  <ImageBrush x:Key="B1" ImageSource="{img_uri}" Viewbox="0,0,10,10" Viewport="0,0,10,10" />'
        f"</ResourceDictionary>"
    )
    fpage_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'  <Relationship Target="{font_uri}" Id="R0" Type="{MSXPS_NS}/required-resource" />'
        f'  <Relationship Target="{img_uri}" Id="R1" Type="{MSXPS_NS}/required-resource" />'
        f'  <Relationship Target="{dict_uri}" Id="R2" Type="{MSXPS_NS}/required-resource" />'
        "</Relationships>"
    )
    fdoc = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<FixedDocument xmlns="{MSXPS_NS}">'
        f'  <PageContent Source="/Documents/1/Pages/1.fpage" Width="{width}" Height="{height}" />'
        "</FixedDocument>"
    )
    fdseq = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />'
        "</FixedDocumentSequence>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'  <Relationship Target="/FixedDocumentSequence.fdseq" Id="R0" Type="{MSXPS_NS}/fixedrepresentation" />'
        "</Relationships>"
    )
    ct = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '  <Override PartName="/_rels/.rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />'
        '  <Override PartName="/FixedDocumentSequence.fdseq" ContentType="application/vnd.ms-package.xps-fixeddocumentsequence+xml" />'
        '  <Override PartName="/Documents/1/FixedDocument.fdoc" ContentType="application/vnd.ms-package.xps-fixeddocument+xml" />'
        '  <Override PartName="/Documents/1/Pages/1.fpage" ContentType="application/vnd.ms-package.xps-fixedpage+xml" />'
        '  <Override PartName="/Documents/1/Pages/_rels/1.fpage.rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />'
        f'  <Override PartName="{font_uri}" ContentType="application/vnd.ms-package.obfuscated-opentype" />'
        f'  <Override PartName="{img_uri}" ContentType="image/jpeg" />'
        f'  <Override PartName="{dict_uri}" ContentType="application/vnd.ms-package.xps-resourcedictionary+xml" />'
        "</Types>"
    )

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("FixedDocumentSequence.fdseq", fdseq)
        zf.writestr("Documents/1/FixedDocument.fdoc", fdoc)
        zf.writestr("Documents/1/Pages/1.fpage", fpage)
        zf.writestr("Documents/1/Pages/_rels/1.fpage.rels", fpage_rels)
        zf.writestr(font_uri.lstrip("/"), font_bytes)
        zf.writestr(img_uri.lstrip("/"), image_bytes)
        zf.writestr(dict_uri.lstrip("/"), dict_xml)
    return path


def _make_multipage_synthetic_xps(path: Path, pages_spec: list[dict[str, str]]) -> Path:
    """构造多页纯合成标准 MS XPS（含真实圆通/中通文本层、字体、图片、资源字典），不依赖外部真实样本。"""
    font_uri = "/Documents/1/Resources/Fonts/11111111-2222-3333-4444-555555555555.odttf"
    img_uri = "/Documents/1/Resources/Images/1.JPG"
    dict_uri = "/Resources/_D1.dict"
    width, height = "287.24", "491.34"

    dict_xml = (
        f'<ResourceDictionary xmlns="{MSXPS_NS}" xmlns:x="{MSXPS_NS}/resourcedictionary-key">'
        f'  <ImageBrush x:Key="B1" ImageSource="{img_uri}" Viewbox="0,0,10,10" Viewport="0,0,10,10" />'
        f"</ResourceDictionary>"
    )
    fpage_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'  <Relationship Target="{font_uri}" Id="R0" Type="{MSXPS_NS}/required-resource" />'
        f'  <Relationship Target="{img_uri}" Id="R1" Type="{MSXPS_NS}/required-resource" />'
        f'  <Relationship Target="{dict_uri}" Id="R2" Type="{MSXPS_NS}/required-resource" />'
        "</Relationships>"
    )
    page_contents: list[str] = []
    ct_entries = [
        '  <Override PartName="/_rels/.rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />',
        '  <Override PartName="/FixedDocumentSequence.fdseq" ContentType="application/vnd.ms-package.xps-fixeddocumentsequence+xml" />',
        '  <Override PartName="/Documents/1/FixedDocument.fdoc" ContentType="application/vnd.ms-package.xps-fixeddocument+xml" />',
        f'  <Override PartName="{font_uri}" ContentType="application/vnd.ms-package.obfuscated-opentype" />',
        f'  <Override PartName="{img_uri}" ContentType="image/jpeg" />',
        f'  <Override PartName="{dict_uri}" ContentType="application/vnd.ms-package.xps-resourcedictionary+xml" />',
    ]

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, spec in enumerate(pages_spec, start=1):
            glyph_lines = [
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="10" OriginX="15" OriginY="25" UnicodeString="{spec.get("brand", "")}" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="12" OriginX="15" OriginY="55" UnicodeString="{spec["tracking_no"]}" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="26" OriginX="15" OriginY="120" UnicodeString="{spec.get("three_seg", "646-P06-00-229")}" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="10" OriginX="15" OriginY="210" UnicodeString="收" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="10" OriginX="35" OriginY="210" UnicodeString="{spec.get("recipient", "张三 138****0001")}" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="10" OriginX="35" OriginY="228" UnicodeString="{spec["address"]}" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="10" OriginX="15" OriginY="310" UnicodeString="寄" />',
                f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="9" OriginX="35" OriginY="310" UnicodeString="发货仓 13900000000" />',
            ]
            if spec.get("stub_code"):
                glyph_lines.append(
                    f'<Glyphs Fill="#ff000000" FontUri="{font_uri}" FontRenderingEmSize="20" OriginX="20" OriginY="390" UnicodeString="{spec["stub_code"]}" />'
                )
            fpage = (
                f'<FixedPage Width="{width}" Height="{height}" xmlns="{MSXPS_NS}" xml:lang="und">'
                f'  <FixedPage.Resources><ResourceDictionary Source="{dict_uri}" /></FixedPage.Resources>'
                + "".join(glyph_lines)
                + f'  <Path Data="M 0,0 L 10,0 10,10 0,10 Z"><Path.Fill><ImageBrush ImageSource="{img_uri}" Viewbox="0,0,10,10" Viewport="0,0,10,10" /></Path.Fill></Path>'
                + "</FixedPage>"
            )
            zf.writestr(f"Documents/1/Pages/{idx}.fpage", fpage)
            zf.writestr(f"Documents/1/Pages/_rels/{idx}.fpage.rels", fpage_rels)
            page_contents.append(f'  <PageContent Source="/Documents/1/Pages/{idx}.fpage" Width="{width}" Height="{height}" />')
            ct_entries.append(
                f'  <Override PartName="/Documents/1/Pages/{idx}.fpage" ContentType="application/vnd.ms-package.xps-fixedpage+xml" />'
            )
            ct_entries.append(
                f'  <Override PartName="/Documents/1/Pages/_rels/{idx}.fpage.rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />'
            )

        fdoc = f'<?xml version="1.0" encoding="UTF-8"?><FixedDocument xmlns="{MSXPS_NS}">' + "".join(page_contents) + "</FixedDocument>"
        fdseq = f'<?xml version="1.0" encoding="UTF-8"?><FixedDocumentSequence xmlns="{MSXPS_NS}"><DocumentReference Source="/Documents/1/FixedDocument.fdoc" /></FixedDocumentSequence>'
        root_rels = f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/FixedDocumentSequence.fdseq" Id="R0" Type="{MSXPS_NS}/fixedrepresentation" /></Relationships>'
        ct = '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' + "".join(ct_entries) + "</Types>"

        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("FixedDocumentSequence.fdseq", fdseq)
        zf.writestr("Documents/1/FixedDocument.fdoc", fdoc)
        zf.writestr(font_uri.lstrip("/"), b"SYNTH-FONT")
        zf.writestr(img_uri.lstrip("/"), b"SYNTH-IMG")
        zf.writestr(dict_uri.lstrip("/"), dict_xml)
    return path


class TestParsing(unittest.TestCase):
    def test_province_city_extraction(self) -> None:
        cases = [
            ("广东省汕头市潮南区陈店镇", ("广东省", "汕头市")),
            ("广西壮族自治区贺州市八步区", ("广西壮族自治区", "贺州市")),
            ("北京市北京市海淀区西北旺万象汇", ("北京市", "北京市")),
            ("上海市浦东新区张江路1号", ("上海市", "上海市")),
            ("云南省西双版纳傣族自治州勐海县", ("云南省", "西双版纳傣族自治州")),
            ("内蒙古自治区呼和浩特市赛罕区", ("内蒙古自治区", "呼和浩特市")),
            ("浙江杭州市西湖区文三路", ("浙江省", "杭州市")),
            ("香港特别行政区九龙塘", ("香港特别行政区", "香港特别行政区")),
            ("", ("", "")),
        ]
        for addr, expected in cases:
            with self.subTest(addr=addr):
                self.assertEqual(parse_province_city(addr), expected)

    def test_parse_synthetic_multipage_xps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xps_path = _make_multipage_synthetic_xps(
                Path(tmp) / "synth_multi.xps",
                [
                    {
                        "brand": "圆通速递 95554",
                        "tracking_no": "YT1000000000949",
                        "three_seg": "K50-17-01",
                        "address": "安徽省淮南市田家庵区1号",
                        "stub_code": "K50-17",
                    },
                    {
                        "brand": "圆通速递 95554",
                        "tracking_no": "YT1000000000950",
                        "three_seg": "510-B02-09",
                        "address": "云南省西双版纳傣族自治州勐海县",
                    },
                    {
                        "brand": "中通快递 www.zto.com 95311",
                        "tracking_no": "78000000000180",
                        "three_seg": "501-E5",
                        "address": "广西壮族自治区玉林市玉州区",
                    },
                ],
            )
            recs = parse_file(xps_path)
            self.assertEqual(len(recs), 3)
            self.assertEqual([r.carrier for r in recs], ["圆通", "圆通", "中通"])
            self.assertEqual(recs[0].page_index, 1)
            self.assertEqual(recs[0].tracking_no, "YT1000000000949")
            self.assertEqual(recs[0].province, "安徽省")
            self.assertEqual(recs[0].city, "淮南市")
            self.assertEqual(recs[0].product_info, "")  # 存根简码 K50-17 不应落入商品信息
            self.assertEqual(recs[1].province, "云南省")
            self.assertEqual(recs[1].city, "西双版纳傣族自治州")
            self.assertEqual(recs[2].tracking_no, "78000000000180")
            self.assertEqual(recs[2].province, "广西壮族自治区")
            self.assertEqual(recs[2].city, "玉林市")


class TestSorting(unittest.TestCase):
    def setUp(self) -> None:
        self.items = [
            WaybillRecord(orig_order=1, carrier="圆通", three_seg_code="646-P06-00-229", province="广东省", city="汕头市", tracking_no="YT1", product_info="T恤"),
            WaybillRecord(orig_order=2, carrier="中通", three_seg_code="501-E5", province="山东省", city="滨州市", tracking_no="792", product_info=""),
            WaybillRecord(orig_order=3, carrier="圆通", three_seg_code="106-B02-00-547", province="北京市", city="北京市", tracking_no="YT3", product_info="外套"),
            WaybillRecord(orig_order=4, carrier="中通", three_seg_code="155-Y6", province="广东省", city="湛江市", tracking_no="794", product_info="T恤"),
            WaybillRecord(orig_order=5, carrier="圆通", three_seg_code="630-104-00-905", province="广东省", city="东莞市", tracking_no="YT5", product_info="帽子"),
        ]

    def test_multi_level_carrier_then_three_seg(self) -> None:
        sorted_items = sort_records(
            self.items,
            [SortLevel("carrier", False), SortLevel("three_seg_code", False)],
        )
        self.assertEqual(
            [r.tracking_no for r in sorted_items],
            ["794", "792", "YT3", "YT5", "YT1"],
        )

    def test_three_level_province_city_desc(self) -> None:
        sorted_items = sort_records(
            self.items,
            [
                SortLevel("province", False),
                SortLevel("city", True),
                SortLevel("orig_order", False),
            ],
        )
        # 北京市 -> 山东省 -> 广东省(湛江市 > 汕头市 > 东莞市)
        gd_cities = [r.city for r in sorted_items if r.province == "广东省"]
        self.assertEqual(gd_cities, ["湛江市", "汕头市", "东莞市"])

    def test_empty_values_go_last(self) -> None:
        sorted_items = sort_records(self.items, [SortLevel("product_info", False)])
        self.assertEqual(sorted_items[-1].tracking_no, "792")

    def test_preset_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "presets.json"
            custom = [SortPreset("我的方案", [SortLevel("province", False), SortLevel("three_seg_code", True)])]
            save_presets(cfg, custom)
            loaded = load_presets(cfg)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].name, "我的方案")
            self.assertEqual(loaded[0].levels[1], SortLevel("three_seg_code", True))


class TestXpsRewriterAndCollision(unittest.TestCase):
    def test_reorder_and_cross_job_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            job1 = _make_multipage_synthetic_xps(
                tmp_dir / "job1.xps",
                [
                    {"brand": "圆通速递", "tracking_no": "YT1000000000901", "address": "广东省深圳市南山区"},
                    {"brand": "中通快递", "tracking_no": "78000000000181", "address": "浙江省杭州市西湖区"},
                    {"brand": "圆通速递", "tracking_no": "YT1000000000903", "address": "江苏省南京市鼓楼区"},
                ],
            )
            job2 = _make_multipage_synthetic_xps(
                tmp_dir / "job2.xps",
                [
                    {"brand": "顺丰速运", "tracking_no": "SF1234567890101", "address": "北京市海淀区中关村"},
                    {"brand": "极兔速递", "tracking_no": "JT5201314000102", "address": "上海市浦东新区张江"},
                ],
            )
            r1 = parse_file(job1)
            r2 = parse_file(job2)

            # 跨作业混排：取 job1 第 3、2、1 页 + job2 第 2、1 页
            chosen = [r1[2], r1[1], r1[0], r2[1], r2[0]]
            specs = [PageSpec(r.source_path, r.page_index) for r in chosen]

            out_path = tmp_dir / "merged.xps"
            build_reordered_xps_file(specs, out_path)
            reparsed = parse_file(out_path)
            self.assertEqual(len(reparsed), 5)
            self.assertEqual(
                [r.tracking_no for r in reparsed],
                [r.tracking_no for r in chosen],
            )
            with zipfile.ZipFile(out_path, "r") as zf:
                names = zf.namelist()
                self.assertTrue(any(n.lower().endswith(".odttf") for n in names))
                self.assertTrue(any(n.lower().endswith((".jpg", ".png", ".tif")) for n in names))
                self.assertTrue(any(n.lower().endswith(".dict") for n in names))

    def test_resource_name_collision_and_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            job_a = _make_synthetic_xps(
                tmp_dir / "job_a.xps",
                tracking_no="YT1000000000001",
                width="287.24",
                height="491.34",
                font_bytes=b"FONT-A-PAYLOAD",
                image_bytes=b"IMAGE-A-PAYLOAD",
                dict_tag="DICT-FROM-A",
            )
            job_b = _make_synthetic_xps(
                tmp_dir / "job_b.xps",
                tracking_no="YT2000000000002",
                width="377.95",
                height="566.93",
                font_bytes=b"FONT-B-PAYLOAD",
                image_bytes=b"IMAGE-B-PAYLOAD",
                dict_tag="DICT-FROM-B",
            )

            out_bytes = build_reordered_xps_bytes([PageSpec(job_b, 1), PageSpec(job_a, 1)])
            with zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zf:
                names = zf.namelist()

                # 1. 验证两份不同内容的同名 .odttf 都被保留，且各自保留原始 GUID 文件名
                odttfs = [n for n in names if n.lower().endswith(".odttf")]
                self.assertEqual(len(odttfs), 2)
                for fn in odttfs:
                    self.assertTrue(fn.endswith("/11111111-2222-3333-4444-555555555555.odttf"))
                font_payloads = {zf.read(n) for n in odttfs}
                self.assertEqual(font_payloads, {b"FONT-A-PAYLOAD", b"FONT-B-PAYLOAD"})

                # 2. 验证两份不同内容的同名 1.JPG 都被保留且隔离
                imgs = [n for n in names if n.lower().endswith(".jpg")]
                self.assertEqual(len(imgs), 2)
                self.assertEqual({zf.read(n) for n in imgs}, {b"IMAGE-A-PAYLOAD", b"IMAGE-B-PAYLOAD"})

                # 3. 验证两份 _D1.dict 都被保留，且内部 ImageSource 各自指向正确的隔离图片
                dicts = sorted(n for n in names if n.lower().endswith(".dict"))
                self.assertEqual(len(dicts), 2)
                dict_texts = [zf.read(n).decode("utf-8") for n in dicts]
                self.assertTrue(any("DICT-FROM-A" in t for t in dict_texts))
                self.assertTrue(any("DICT-FROM-B" in t for t in dict_texts))
                for d_path in dicts:
                    txt = zf.read(d_path).decode("utf-8")
                    # s001 是 job_b（先被引用），s002 是 job_a
                    if "DICT-FROM-B" in txt:
                        self.assertIn("/Documents/1/Resources/Images/s001/1.JPG", txt)
                    else:
                        self.assertIn("/Documents/1/Resources/Images/s002/1.JPG", txt)

                # 4. 验证页序（第1页是 job_b，第2页是 job_a）与纸张尺寸保留（76x130mm 等）
                p1 = zf.read("Documents/1/Pages/1.fpage").decode("utf-8")
                p2 = zf.read("Documents/1/Pages/2.fpage").decode("utf-8")
                self.assertIn("YT2000000000002", p1)
                self.assertIn('Width="377.95"', p1)
                self.assertIn('Height="566.93"', p1)
                self.assertIn("YT1000000000001", p2)
                self.assertIn('Width="287.24"', p2)
                self.assertIn('Height="491.34"', p2)

                # 5. 验证 FixedDocument.fdoc 也保留了两页尺寸
                fdoc = ET.fromstring(zf.read("Documents/1/FixedDocument.fdoc"))
                page_elems = [e for e in fdoc.iter() if e.tag.endswith("PageContent")]
                self.assertEqual(len(page_elems), 2)
                self.assertEqual(page_elems[0].attrib.get("Width"), "377.95")
                self.assertEqual(page_elems[1].attrib.get("Width"), "287.24")
                self.assertEqual(page_elems[1].attrib.get("Height"), "491.34")


class TestPrintLogger(unittest.TestCase):
    def test_append_print_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "print-log.csv"
            recs = [
                WaybillRecord(tracking_no="YT111", page=1),
                WaybillRecord(tracking_no="79222", page=2),
            ]
            append_print_log(log_path, "TestPrinter", recs, "已提交", "JobId=9")
            with open(log_path, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0][:5], ["时间", "打印机", "运单号", "顺序", "状态"])
            self.assertEqual(rows[1][1:5], ["TestPrinter", "YT111", "1", "已提交"])
            self.assertEqual(rows[2][1:5], ["TestPrinter", "79222", "2", "已提交"])


if __name__ == "__main__":
    unittest.main()
