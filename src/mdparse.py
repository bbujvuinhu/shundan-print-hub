"""面单快速解析核心模块（二期升级版）。

支持：
1. 数据驱动快递识别（carriers.json 可外部覆盖，覆盖顺丰/中通/圆通/韵达/申通/极兔/邮政EMS/京东/德邦/百世/丰网/众邮/菜鸟速递等，冲突用页面关键词消歧，不确定的标「待确认」）。
2. 通用启发式版面字段提取（基于页面相对尺寸与锚点，不再依赖固定坐标）+ 按快递微调。
3. 格式兜底：XPS 文字层 → 无文字层图片 XPS（zxing-cpp 条码 + 可选 RapidOCR）→ RAW 打印指令（TSPL/ZPL/EPL/CPCL/ESC-POS 及未解析 RAW 兜底）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import hashlib
import io
import math
import os
import posixpath
import re
import statistics
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from .carriers import (
    CarrierRule,
    get_carrier_rules,
    identify_carrier_and_tracking,
    is_valid_tracking_no,
)
from .models import UNCONFIRMED_CARRIERS, ProductItem, WaybillRecord, apply_safety_review_policy, make_page_id
from .regions import (
    extract_safe_province_city_from_texts,
    is_likely_address_line,
    lookup_city_to_province,
    parse_province_city_enhanced,
)
from .waybill_layout import (
    analyze_xps_visual_hints,
    detect_platform,
    is_platform_or_carrier_noise,
)

SUPPORTED_EXTENSIONS = {".prn", ".xps", ".oxps", ".raw", ".tspl", ".zpl", ".epl", ".cpcl", ".spl"}

EXCEL_COLUMNS = [
    "序号",
    "来源文件",
    "页",
    "快递公司",
    "运单号",
    "三段码",
    "省份",
    "城市",
    "中转/集包地",
    "隐私号",
    "收件人",
    "地址",
    "商品信息",
    "打印时间",
    "备注",
]


class UnsupportedFormatError(Exception):
    """输入文件不是有效的 XPS/OXPS 格式。"""


@dataclass
class GlyphItem:
    """XPS 页面或 OCR/RAW 解析出的单个文本元素。"""

    text: str
    x: float
    y: float
    font_size: float
    raw_text: str = ""


# WaybillRecord 定义已统一迁移至 src/models.py 并在此重导出以保持兼容


PRINT_TIME_RE = re.compile(r"(\d{4}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}:\d{2})")
PRIVACY_PHONE_RE = re.compile(r"(\d{11}\s*转\s*\d{3,6})")
VIRTUAL_PHONE_RE = re.compile(r"(?:虚拟号|隐私号码|隐私号)\s*[:：]?\s*([0-9*\-\s转]{6,24})")
PIECE_ENTRY_RE = re.compile(r"^(.*)/\[(\d+)\](?:\.last)?\.piece$", re.IGNORECASE)
PAGE_NUM_RE = re.compile(r"(\d+)\.fpage$", re.IGNORECASE)
DOC_NUM_RE = re.compile(r"Documents/(\d+)/", re.IGNORECASE)

REMARK_TAG_EXACT = {
    "省内件",
    "省外件",
    "同城件",
    "航空件",
    "陆运件",
    "特快",
    "加急",
    "生鲜",
    "易碎",
    "保价",
    "代收货款",
    "到付",
    "签回单",
}

ADDRESS_REMARK_RE = re.compile(r"(?:快递柜|拒收|切勿|不要放|勿放|自提柜|代收点)")

PRODUCT_LABEL_RE = re.compile(
    r"(?:品名|商品|货品|物品|规格|数量|SKU|款号|型号|颜色|尺码|宝贝|内件|托寄物|卖家备注|买家备注|备注)\s*[:：]?",
    re.IGNORECASE,
)

COMMON_BOILERPLATE_EXACT = {
    "已验视",
    "已安检",
    "快递",
    "包裹",
    "收",
    "寄",
    "隐私号码",
    "隐私号",
    "虚拟号",
    "代收",
    "电子面单",
    "签收人",
    "签名",
    "时间",
    "日期",
}

COMMON_BOILERPLATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^第\s*\d+\s*/\s*\d+\s*个$"),
    re.compile(r"本次服务使用"),
    re.compile(r"(?:www\.|https?://)", re.IGNORECASE),
    re.compile(r"协议条款|签收代表|包装完好|快递服务|官网.*公示"),
    re.compile(r"请当面验视|已验视|客服电话|服务热线|温馨提示"),
    re.compile(r"^[\s\-_=*•·.]+$"),
)

# ---------------------------------------------------------------------------
# 省份/城市解析（从地址开头提取）
# ---------------------------------------------------------------------------
_MUNICIPALITIES = ("北京市", "上海市", "天津市", "重庆市")
_MUNICIPALITY_SHORT = {
    "北京": "北京市",
    "上海": "上海市",
    "天津": "天津市",
    "重庆": "重庆市",
}
_SPECIAL_REGIONS = (
    ("香港特别行政区", "香港特别行政区"),
    ("澳门特别行政区", "澳门特别行政区"),
    ("香港", "香港特别行政区"),
    ("澳门", "澳门特别行政区"),
)
_AUTONOMOUS_REGIONS = (
    ("广西壮族自治区", "广西壮族自治区"),
    ("内蒙古自治区", "内蒙古自治区"),
    ("新疆维吾尔自治区", "新疆维吾尔自治区"),
    ("宁夏回族自治区", "宁夏回族自治区"),
    ("西藏自治区", "西藏自治区"),
    ("广西", "广西壮族自治区"),
    ("内蒙古", "内蒙古自治区"),
    ("新疆", "新疆维吾尔自治区"),
    ("宁夏", "宁夏回族自治区"),
    ("西藏", "西藏自治区"),
)
_PROVINCE_SHORT_MAP = {
    "河北": "河北省",
    "山西": "山西省",
    "辽宁": "辽宁省",
    "吉林": "吉林省",
    "黑龙江": "黑龙江省",
    "江苏": "江苏省",
    "浙江": "浙江省",
    "安徽": "安徽省",
    "福建": "福建省",
    "江西": "江西省",
    "山东": "山东省",
    "河南": "河南省",
    "湖北": "湖北省",
    "湖南": "湖南省",
    "广东": "广东省",
    "海南": "海南省",
    "四川": "四川省",
    "贵州": "贵州省",
    "云南": "云南省",
    "陕西": "陕西省",
    "甘肃": "甘肃省",
    "青海": "青海省",
    "台湾": "台湾省",
}
_CITY_RE = re.compile(r"^([\u4e00-\u9fa5]{2,12}?(?:自治州|地区|盟|市|林区))")
_DISTRICT_RE = re.compile(r"^([\u4e00-\u9fa5]{1,8}?(?:区|县|市))")

# 用于在无"收"标记时通过省市区正则定位地址行
_ALL_PROV_PREFIXES = (
    list(_MUNICIPALITIES)
    + [p for p, _ in _SPECIAL_REGIONS]
    + [p for p, _ in _AUTONOMOUS_REGIONS]
    + [f"{k}省" for k in _PROVINCE_SHORT_MAP]
    + list(_PROVINCE_SHORT_MAP.keys())
    + list(_MUNICIPALITY_SHORT.keys())
)
_ALL_PROV_PREFIXES_SORTED = sorted(set(_ALL_PROV_PREFIXES), key=len, reverse=True)
_ADDR_REGION_RE = re.compile(
    r"(?:^|[\s,，:：])(?:" + "|".join(re.escape(p) for p in _ALL_PROV_PREFIXES_SORTED) + r")[\u4e00-\u9fa5]{1,12}(?:市|区|县|州|盟|旗|镇|乡|街道|路|街|村|号)"
)


def parse_province_city(address: str) -> tuple[str, str]:
    """从中国收件地址/大头笔地名解析安全 (省份, 城市)（支持无省/市简写、隐私星号 *** 与地级市反查省）。"""
    return parse_province_city_enhanced(address, allow_city_only=True)


# ---------------------------------------------------------------------------
# 文件读取（Windows 共享读，兼容打印后台占用）
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _file_api():
    """Resolve shared read handles once. Last-error storage is local to the calling thread."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def read_file_shared(path: str | Path) -> bytes:
    """以共享读方式读取文件，防止被打印后台独占句柄阻塞。"""
    from . import vault
    if vault.managed(path):
        return vault.read(path)
    file_path = os.fspath(path)
    if sys.platform == "win32":
        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        FILE_SHARE_DELETE = 0x00000004
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

        kernel32 = _file_api()
        handle = kernel32.CreateFileW(
            file_path,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(err, f"无法打开文件: {file_path}")
        try:
            chunks: list[bytes] = []
            buf_size = 65536
            buf = ctypes.create_string_buffer(buf_size)
            bytes_read = wintypes.DWORD(0)
            while True:
                ok = kernel32.ReadFile(handle, buf, buf_size, ctypes.byref(bytes_read), None)
                if not ok:
                    err = ctypes.get_last_error()
                    raise OSError(err, f"读取文件失败: {file_path}")
                if bytes_read.value == 0:
                    break
                chunks.append(buf[:bytes_read.value])
            return b"".join(chunks)
        finally:
            kernel32.CloseHandle(handle)

    with open(file_path, "rb") as f:
        return f.read()


# ---------------------------------------------------------------------------
# XPS 解包与 Glyphs 提取
# ---------------------------------------------------------------------------
def _page_sort_key(part_name: str) -> tuple[int, int, str]:
    doc_m = DOC_NUM_RE.search(part_name)
    page_m = PAGE_NUM_RE.search(part_name)
    doc_n = int(doc_m.group(1)) if doc_m else 0
    page_n = int(page_m.group(1)) if page_m else 0
    return (doc_n, page_n, part_name.lower())


def load_xps_pages(data: bytes) -> list[tuple[int, bytes]]:
    """从 XPS/OXPS（支持分片和未分片）字节流中提取每页的 .fpage XML 字节。"""
    pages_with_names = load_xps_pages_with_parts(data)
    return [(idx, xml_bytes) for idx, _, xml_bytes in pages_with_names]


def load_xps_pages_with_parts(data: bytes, *, only_page: int | None = None) -> list[tuple[int, str, bytes]]:
    """返回 [(page_num_1based, fpage_part_name, fpage_xml_bytes), ...]。"""
    bio = io.BytesIO(data)
    if not zipfile.is_zipfile(bio):
        raise UnsupportedFormatError("不是 ZIP/XPS 格式")
    bio.seek(0)
    try:
        with zipfile.ZipFile(bio, "r") as zf:
            pieces: dict[str, list[tuple[int, str]]] = defaultdict(list)
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                m = PIECE_ENTRY_RE.match(name)
                if m:
                    part_name = m.group(1)
                    idx = int(m.group(2))
                    pieces[part_name].append((idx, name))
                else:
                    pieces[name].append((0, name))

            fpage_parts = [k for k in pieces if k.lower().endswith(".fpage")]
            if not fpage_parts:
                raise UnsupportedFormatError("ZIP 中不包含 XPS 页面 (.fpage)")

            ordered_parts = _order_fpages_by_fdoc(zf, pieces, fpage_parts)
            pages: list[tuple[int, str, bytes]] = []
            for seq_idx, part_name in enumerate(ordered_parts, start=1):
                if only_page is not None and seq_idx != only_page:
                    continue
                part_entries = sorted(pieces[part_name], key=lambda item: item[0])
                xml_bytes = b"".join(zf.read(entry_name) for _, entry_name in part_entries)
                pages.append((seq_idx, part_name, xml_bytes))
            return pages
    except zipfile.BadZipFile as exc:
        raise UnsupportedFormatError("损坏的 ZIP/XPS 文件") from exc


def _read_logical_part(
    zf: zipfile.ZipFile, pieces: dict[str, list[tuple[int, str]]], key: str
) -> bytes | None:
    entries = pieces.get(key)
    if entries is None:
        low = key.lower()
        for k, v in pieces.items():
            if k.lower() == low:
                entries = v
                break
    if not entries:
        return None
    return b"".join(zf.read(name) for _, name in sorted(entries, key=lambda item: item[0]))


def _order_fpages_by_fdoc(
    zf: zipfile.ZipFile,
    pieces: dict[str, list[tuple[int, str]]],
    fpage_parts: list[str],
) -> list[str]:
    """优先按 FixedDocumentSequence -> FixedDocument 声明顺序返回 .fpage 列表。"""
    by_lower = {k.lower(): k for k in fpage_parts}
    result: list[str] = []
    seen: set[str] = set()

    fdseq_bytes = _read_logical_part(zf, pieces, "FixedDocumentSequence.fdseq")
    fdoc_paths: list[str] = []
    if fdseq_bytes:
        try:
            fdseq_root = ET.fromstring(fdseq_bytes)
            for elem in fdseq_root.iter():
                if elem.tag.rsplit("}", 1)[-1] == "DocumentReference":
                    src = elem.attrib.get("Source", "").lstrip("/")
                    if src:
                        fdoc_paths.append(posixpath.normpath(src))
        except ET.ParseError:
            pass

    if not fdoc_paths:
        fdoc_paths = sorted(k for k in pieces if k.lower().endswith(".fdoc"))

    for fdoc_path in fdoc_paths:
        fdoc_bytes = _read_logical_part(zf, pieces, fdoc_path)
        if not fdoc_bytes:
            continue
        fdoc_dir = posixpath.dirname(fdoc_path)
        try:
            fdoc_root = ET.fromstring(fdoc_bytes)
            for elem in fdoc_root.iter():
                if elem.tag.rsplit("}", 1)[-1] == "PageContent":
                    src = elem.attrib.get("Source", "")
                    if not src:
                        continue
                    if src.startswith("/"):
                        norm = posixpath.normpath(src.lstrip("/"))
                    else:
                        norm = posixpath.normpath(posixpath.join(fdoc_dir, src))
                    actual = by_lower.get(norm.lower())
                    if actual and actual not in seen:
                        seen.add(actual)
                        result.append(actual)
        except ET.ParseError:
            continue

    for part in sorted(fpage_parts, key=_page_sort_key):
        if part not in seen:
            seen.add(part)
            result.append(part)
    return result


_IDENTITY_MATRIX = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_FLOAT_TOKEN_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def parse_render_transform(transform_str: str) -> tuple[float, float, float, float, float, float] | None:
    """解析 XPS 6 参数仿射矩阵 (m11, m12, m21, m22, dx, dy)，兼容逗号或空格分隔。"""
    s = (transform_str or "").strip()
    if not s:
        return None
    nums = _FLOAT_TOKEN_RE.findall(s)
    if len(nums) != 6:
        return None
    try:
        vals = tuple(float(x) for x in nums)
    except ValueError:
        return None
    return (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])


def _compose_affine(
    local_mat: tuple[float, float, float, float, float, float],
    parent_mat: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """按 WPF/XPS 行向量约定复合仿射矩阵：p' = p * M_local * M_parent。"""
    a1, b1, c1, d1, tx1, ty1 = local_mat
    a2, b2, c2, d2, tx2, ty2 = parent_mat
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        tx1 * a2 + ty1 * c2 + tx2,
        tx1 * b2 + ty1 * d2 + ty2,
    )


def _is_upright_horizontal_matrix(mat: tuple[float, float, float, float, float, float]) -> bool:
    """判定仿射矩阵是否为正常正向水平排版（平移/缩放），排除 90°/270°/180° 旋转与翻转。"""
    m11, m12, m21, m22, _dx, _dy = mat
    # 90°/270° 旋转：|m12| > |m11| 或 |m21| > |m22|
    if abs(m12) > abs(m11) or abs(m21) > abs(m22):
        return False
    # 180° 倒置或镜像退化：m11 <= 0 或 m22 <= 0
    if m11 <= 1e-6 or m22 <= 1e-6:
        return False
    return True


def _extract_elem_render_transform(elem: ET.Element) -> tuple[bool, tuple[float, float, float, float, float, float] | None]:
    """读取元素属性 RenderTransform 或子元素 *.RenderTransform/MatrixTransform。

    返回 (has_transform_spec, parsed_matrix_or_None)。
    """
    raw_attr = elem.attrib.get("RenderTransform", "").strip()
    if raw_attr:
        return True, parse_render_transform(raw_attr)
    tag = elem.tag.rsplit("}", 1)[-1]
    prop_tag = f"{tag}.RenderTransform"
    for child in elem:
        if child.tag.rsplit("}", 1)[-1] == prop_tag:
            for sub in child:
                if sub.tag.rsplit("}", 1)[-1] == "MatrixTransform":
                    m_attr = sub.attrib.get("Matrix", "").strip()
                    if m_attr:
                        return True, parse_render_transform(m_attr)
            return True, None
    return False, None


def extract_page_glyphs_and_size(fpage_xml: bytes, *, visible_only: bool = False) -> tuple[list[GlyphItem], float, float]:
    """解析单页 .fpage XML，返回 (glyphs, page_width, page_height)。

    兼容 6 参数仿射 RenderTransform：
    - 正常正向水平平移/缩放矩阵保留文本并换算有效坐标 (x, y) 与字号；
    - 90°/270° 竖排旋转（含条码旁旋转数字）或 180° 倒置矩阵跳过。
    """
    root = ET.fromstring(fpage_xml)
    try:
        pw = float(root.attrib.get("Width", "0") or 0)
        ph = float(root.attrib.get("Height", "0") or 0)
    except ValueError:
        pw, ph = 0.0, 0.0

    glyphs: list[GlyphItem] = []

    def _walk(elem: ET.Element, parent_mat: tuple[float, float, float, float, float, float]) -> None:
        tag = elem.tag.rsplit("}", 1)[-1]
        if visible_only:
            opacity = elem.get("Opacity")
            try:
                if opacity is not None and float(opacity) <= 0:
                    return
            except ValueError:
                pass
            fill = elem.get("Fill", "")
            if tag == "Glyphs" and (fill.casefold() == "transparent" or len(fill) == 9 and fill.startswith("#00")):
                return
        has_tf, local_mat = _extract_elem_render_transform(elem)
        if tag == "Glyphs":
            if has_tf:
                if local_mat is None:
                    return
                eff_mat = _compose_affine(local_mat, parent_mat)
            else:
                eff_mat = parent_mat

            if not _is_upright_horizontal_matrix(eff_mat):
                return

            raw = elem.attrib.get("UnicodeString", "")
            if raw.startswith("{}"):
                raw = raw[2:]
            text = raw.strip()
            if not text:
                return
            try:
                ox = float(elem.attrib.get("OriginX", "0"))
                oy = float(elem.attrib.get("OriginY", "0"))
                fs = float(elem.attrib.get("FontRenderingEmSize", "0"))
            except ValueError:
                ox, oy, fs = 0.0, 0.0, 0.0

            m11, m12, m21, m22, dx, dy = eff_mat
            eff_x = ox * m11 + oy * m21 + dx
            eff_y = ox * m12 + oy * m22 + dy
            if visible_only and pw > 0 and ph > 0 and not (0 <= eff_x < pw and 0 <= eff_y <= ph):
                return
            scale_y = math.hypot(m21, m22)
            eff_fs = fs * scale_y if (fs > 0 and scale_y > 0) else fs
            glyphs.append(GlyphItem(text=text, x=eff_x, y=eff_y, font_size=eff_fs, raw_text=raw))
            return

        if has_tf:
            if local_mat is None:
                # 无法解析的容器变换，跳过该子树避免错位污染
                return
            next_mat = _compose_affine(local_mat, parent_mat)
        else:
            next_mat = parent_mat

        for child in elem:
            _walk(child, next_mat)

    _walk(root, _IDENTITY_MATRIX)
    glyphs.sort(key=lambda g: (round(g.y, 1), g.x))
    return glyphs, pw, ph


def extract_glyphs(fpage_xml: bytes) -> list[GlyphItem]:
    """解析单页 .fpage XML，提取正常方向的 Glyphs 文本与坐标。"""
    glyphs, _, _ = extract_page_glyphs_and_size(fpage_xml)
    return glyphs


# ---------------------------------------------------------------------------
# 通用启发式字段解析逻辑（不依赖固定像素坐标）
# ---------------------------------------------------------------------------
def _group_visual_lines(
    indexed_glyphs: list[tuple[int, GlyphItem]], y_tolerance: float = 4.0
) -> list[tuple[float, list[tuple[int, GlyphItem]]]]:
    if not indexed_glyphs:
        return []
    ordered = sorted(indexed_glyphs, key=lambda item: (item[1].y, item[1].x))
    lines: list[tuple[float, list[tuple[int, GlyphItem]]]] = []
    for idx, g in ordered:
        if lines and abs(g.y - lines[-1][0]) <= y_tolerance:
            lines[-1][1].append((idx, g))
        else:
            lines.append((g.y, [(idx, g)]))
    for _, items in lines:
        items.sort(key=lambda item: item[1].x)
    return lines


def _is_boilerplate(text: str, rule: CarrierRule | None) -> bool:
    t = text.strip()
    if not t:
        return True
    if t in COMMON_BOILERPLATE_EXACT:
        return True
    for pat in COMMON_BOILERPLATE_PATTERNS:
        if pat.search(t):
            return True
    if rule is not None:
        for pat in rule.extra_ignore_patterns:
            if pat.search(t):
                return True
    return False


def _is_stub_sort_code(g: GlyphItem, three_seg: str, sender_y: float | None, median_fs: float) -> bool:
    if not three_seg:
        return False
    if sender_y is not None and g.y <= sender_y:
        return False
    if g.font_size < max(16.0, median_fs * 1.35):
        return False
    t = g.text.strip()
    if re.fullmatch(r"[A-Z0-9-]{2,10}", t) and t in three_seg:
        return True
    return False


def _looks_like_short_code(text: str, tracking_no: str) -> bool:
    """判断一行文本是否像三段码/大头笔短码（非纯中文、非运单号、含分隔符或短码段）。"""
    t = text.strip()
    if not t or len(t) < 4 or len(t) > 28:
        return False
    if tracking_no and tracking_no in t:
        return False
    if re.search(r"[\u4e00-\u9fa5]", t):
        return False
    if PRINT_TIME_RE.search(t) or PRIVACY_PHONE_RE.search(t):
        return False
    # 至少包含一个数字和一个连字符/空格，且字符集限定在短码常见符号内
    if not re.search(r"\d", t):
        return False
    if not ("-" in t or " " in t):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9\-\s\[\]/]+", t))


_ITEM_UNITS = (
    "件|双|盒|套|个|只|条|支|袋|包|瓶|罐|箱|组|台|把|本|张|副|对|根|片|卷|份|桶|听|排|板|提|捆"
)
_ORDER_REMARK_PREFIX_RE = re.compile(
    r"(?:买家备注|卖家备注|订单备注|客户备注|顾客备注|买家留言|卖家留言|备注|留言)\s*[:：]\s*",
    re.IGNORECASE,
)
_ITEM_HEADER_PREFIX_RE = re.compile(
    r"^(?:品名|商品名称|商品明细|商品信息|商品|货品|物品|宝贝|内件|托寄物)\s*[:：]\s*",
    re.IGNORECASE,
)
_ITEM_NUMBER_PREFIX_RE = re.compile(
    r"^(?:\(\d+\)|（\d+）|\[\d+\]|\d+\s*[.、)）]|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳])\s*"
)
_INLINE_MULTI_ITEM_SPLIT_RE = re.compile(
    r"\s+(?=(?:\d+\s*[.、)）]|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]))"
)
_SKU_LABELED_RE = re.compile(
    r"(?:SKU|货号|商家编码|款号|编码)\s*[:：#]\s*([A-Za-z0-9][A-Za-z0-9._\-]{1,31})",
    re.IGNORECASE,
)
_SKU_BRACKET_RE = re.compile(
    r"(?:\[|【)(?:(?:SKU|货号|款号)\s*[:：#]?\s*)?([A-Za-z0-9][A-Za-z0-9._\-]{1,31})(?:\]|】)",
    re.IGNORECASE,
)
_QTY_BRACKET_RE = re.compile(
    rf"[【\[]\s*(\d+(?:\.\d+)?)\s*({_ITEM_UNITS})\s*[】\]]"
)
_QTY_LABELED_RE = re.compile(
    rf"(?:数量|件数|qty)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*({_ITEM_UNITS})?",
    re.IGNORECASE,
)
_QTY_TIMES_RE = re.compile(
    rf"[×xX\*]\s*(\d+(?:\.\d+)?)\s*({_ITEM_UNITS})?(?=$|[\s,，;；)）\]】])"
)
_QTY_UNIT_RE = re.compile(
    rf"(?:^|[\s,，/])(\d+(?:\.\d+)?)\s*({_ITEM_UNITS})(?!\s*装)(?=$|[\s,，;；)）\]】])"
)
_ANY_QTY_HINT_RE = re.compile(
    rf"(?:[【\[]\s*\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})\s*[】\]]|"
    rf"(?:数量|件数|qty)\s*[:：]?\s*\d+|"
    rf"[×xX\*]\s*\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})?(?=$|[\s,，;；)）\]】])|"
    rf"(?:^|[\s,，/])\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})(?!\s*装)(?=$|[\s,，;；)）\]】]))",
    re.IGNORECASE,
)
# 行尾数量终结符（用于折行合并判定：裸“N条/N件”必须位于行尾，避免把「纯棉无痕内裤 2条 装」误当已结束）
_LINE_END_QTY_TERMINATOR_RE = re.compile(
    rf"(?:[【\[]\s*\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})\s*[】\]]|"
    rf"(?:数量|件数|qty)\s*[:：]?\s*\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})?|"
    rf"[×xX\*]\s*\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})?|"
    rf"(?:^|[\s,，/])\d+(?:\.\d+)?\s*(?:{_ITEM_UNITS})(?!\s*装))"
    rf"(?:\s+(?=[A-Za-z0-9\-/]*\d)[A-Za-z0-9][A-Za-z0-9\-/]{{1,14}}){{0,2}}\s*$",
    re.IGNORECASE,
)
# 紧跟在【N件】或×N后的短字母数字货架/库位尾码（如 489-1H / 563 / A12-3），绝不误吞下一款序号或中文
_TRAILING_SHELF_CODE_RE = re.compile(
    r"^(?:\s+(?![0-9]+\s*[.、)）])(?=[A-Za-z0-9\-/]*\d)[A-Za-z0-9][A-Za-z0-9\-/]{1,14}){1,2}(?=\s|$)"
)
# 括号内货架/库位代码识别（避免多括号规格中把货架码括号当成尺码规格）
_SHELF_PAREN_CONTENT_RE = re.compile(
    r"^(?:(?:货架|库位|仓位|架位|格口|排位)\s*[:：#]?\s*[A-Za-z0-9\-_/]{1,16}|"
    r"(?=[A-Za-z0-9\-_/]*\d)[A-Za-z0-9]{1,6}(?:-[A-Za-z0-9]{1,6})+)$",
    re.IGNORECASE,
)
_SPEC_HINT_IN_PAREN_RE = re.compile(
    r"(?:XXXL|XXL|2XL|3XL|4XL|5XL|XXS|XS|XL|均码|\d{2,3}码|[SML]码|(?<![A-Za-z0-9])[SML](?![A-Za-z0-9])|"
    r"\d{2,3}/\d{2,3}[A-Z]?|\d+(?:\.\d+)?(?:ml|g|kg|cm|mm|寸|斤|升)|"
    r"黑|白|灰|红|粉|蓝|绿|黄|棕|紫|橙|金|银|米|肤|杏|咖|藏青|加厚|加绒|薄款|常规|升级|礼盒|套装|装)",
    re.IGNORECASE,
)
_ADDRESS_REMARK_SAFE_RE = re.compile(
    r"(?:(?:切勿|不要|勿|严禁)放(?:快递柜|自提柜|代收点|驿站)|快递柜|自提柜|代收点|拒收)"
)
_MULTI_PIECE_LABELED_RE = re.compile(
    r"(?:子母件|母单|子单|件数|包裹|分包|一票多件)\s*[:：#]?\s*(\d{1,2})\s*[/\-]\s*(\d{1,2})"
)
_MULTI_PIECE_CO_RE = re.compile(
    r"共\s*(\d{1,2})\s*件\s*(?:第\s*)?(\d{1,2})\s*件|第\s*(\d{1,2})\s*件\s*[/／]?\s*共\s*(\d{1,2})\s*件"
)
_MULTI_PIECE_UNIT_RE = re.compile(
    r"(?:第\s*)?(\d{1,2})\s*/\s*(\d{1,2})\s*件"
)
_MULTI_PIECE_STANDALONE_RE = re.compile(r"^\s*(\d{1,2})\s*/\s*(\d{1,2})\s*$")
_SPEC_LABELED_RE = re.compile(
    r"(?:规格|颜色分类|颜色|尺码|型号|款式)\s*[:：]\s*"
    r"([^\s,，;；]+(?:\s+(?:XXXL|XXL|2XL|3XL|4XL|5XL|XXS|XS|XL|[SML]码?|均码|\d{2,3}码))?)",
    re.IGNORECASE,
)
_SPEC_PAREN_RE = re.compile(r"[（(]([^()（）]{1,40})[）)]")
_SPEC_SLASH_RE = re.compile(r"(?<![A-Za-z0-9/])([^\s,，;；/()（）]{1,16}/[^\s,，;；()（）]{1,24})")
_COLOR_WORDS = (
    "黑色|白色|灰色|深灰|浅灰|红色|酒红|粉色|蓝色|深蓝|浅蓝|藏青|天蓝|"
    "绿色|军绿|墨绿|黄色|卡其|棕色|咖啡|米白|米色|杏色|紫色|橙色|银色|金色|"
    "透明|原木色|肤色|奶白|焦糖|雾霾蓝|经典黑|象牙白|冰川白"
)
_SIZE_TOKEN = (
    r"(?:XXXL|XXL|2XL|3XL|4XL|5XL|XXS|XS|XL|均码|\d{2,3}码|[SML]码|"
    r"(?<![A-Za-z0-9])[SML](?![A-Za-z0-9])|"
    r"\d{2,4}(?:ml|ML|g|G|kg|KG|cm|CM|mm|MM|寸|升)|"
    r"(?<![A-Za-z0-9])(?:3[4-9]|4[0-8])(?![A-Za-z0-9]))"
)
_SPEC_COLOR_SIZE_RE = re.compile(rf"(?:^|\s)((?:{_COLOR_WORDS})(?:\s+{_SIZE_TOKEN})?)(?=$|[\s,，;；])")
_SPEC_SIZE_ONLY_RE = re.compile(rf"(?:^|\s)({_SIZE_TOKEN})(?=$|[\s,，;；])")

# 严格 PII 行前缀：对 手机/电话/地址 必须要求冒号/空白 + 号码或行政区特征，绝不误杀「手机壳」「电话手表」「地址牌」
_PII_STRICT_ROLE_PREFIX_RE = re.compile(
    r"^(?:收件人|收货人|收货地址|收件地址|寄件人|发件人|寄件地址|联系地址|详细地址)\s*[:：]|"
    r"^(?:收|寄)\s*(?:[:：]|\s+(?:[\u4e00-\u9fa5A-Za-z*]{1,8}\s+(?:1[3-9]\d|\*{2,}|0\d{2,3})|1[3-9]\d|\*{2,}))",
    re.IGNORECASE,
)
_PII_PHONE_PREFIX_RE = re.compile(
    r"^(?:联系电话|联系手机|收件电话|收件手机|电话|手机)\s*(?:[:：]\s*(?:[\d\*\-\s转]{4,}|$)|\s+(?:1[3-9]\d|0\d{2,3}|\*{2,}))",
    re.IGNORECASE,
)
_PII_ADDR_PREFIX_RE = re.compile(
    r"^(?:收货地址|收件地址|寄件地址|详细地址|联系地址|地址)\s*[:：]\s*\S+",
    re.IGNORECASE,
)
_LABELED_PRODUCT_11DIGIT_RE = re.compile(
    r"(?:货号|商家编码|商品编码|编码|SKU|款号|条形码|条码)\s*[:：#\-]?\s*1[3-9]\d{9}(?!\d)",
    re.IGNORECASE,
)
_RAW_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_MASKED_MOBILE_RE = re.compile(r"(?:1[3-9]\d\*+\d{3,4}|\*{3,}\d{4})")
_PURE_ORDER_META_RE = re.compile(
    r"^(?:订单编号|订单号|交易单号|交易号|子订单号?|外部单号|平台单号|网店单号|原始单号|电商单号|商户单号|"
    r"运单号|快递单号|单号|Order\s*(?:No\.?|ID)|Trade\s*(?:No\.?|ID))\s*[:：=#]?\s*[A-Za-z0-9\-_]{4,36}$",
    re.IGNORECASE,
)
_COURIER_DISCLAIMER_RE = re.compile(
    r"(?:签收代表|包装完好|快递服务|协议条款|官网.*公示|请当面验视|已验视|已安检|客服电话|服务热线|温馨提示|电子面单|违禁品)",
    re.IGNORECASE,
)


def _is_pii_prefixed_line(s: str) -> bool:
    """判定是否为收/寄/电话/手机/地址 PII 引导行，绝不误杀手机壳、电话手表、地址牌等合法商品。"""
    if _PII_STRICT_ROLE_PREFIX_RE.match(s):
        return True
    if _PII_PHONE_PREFIX_RE.match(s):
        return True
    if _PII_ADDR_PREFIX_RE.match(s):
        return True
    return False


def _to_number(raw: str) -> int | float | None:
    try:
        val = float(raw)
    except ValueError:
        return None
    return int(val) if val.is_integer() else val


def has_product_evidence(text: str) -> bool:
    """仅在标签、货号、明确数量或品类后缀有证据时才考虑跨区找回。"""
    return bool(_ITEM_HEADER_PREFIX_RE.match(text) or _SKU_LABELED_RE.search(text)
                or _QTY_BRACKET_RE.search(text) or _QTY_TIMES_RE.search(text)
                or re.search(r"(?:毛巾|餐盘|内衣|衬衫|连衣裙|牙膏|帆布袋|收纳袋|四件套|水杯|陶瓷杯|保温杯|手提袋|收纳盒|耳机|运动鞋|手机壳|袜子)$", text))


def _is_non_product_line(
    text: str,
    *,
    tracking_no: str = "",
    three_seg_code: str = "",
    recipient: str = "",
    address: str = "",
    privacy_phone: str = "",
    carrier_rule: CarrierRule | None = None,
) -> bool:
    """严格拦截收件人、电话、地址、隐私号、三段码、运单号及快递免责语，防止混入商品明细。"""
    s = (text or "").strip()
    if not s:
        return True
    if re.search(r"领券|优惠|扫码|广告|红包|满\s*\d+\s*减|立减|促销|返现|二维码|https?[:：]|[¥￥$]|[0-9]元|指令|忽略|执行|打印|system|prompt",s,re.I):
        return True
    from .size_lines import ADDRESS, COMMENTARY
    from .label_rows import only_total
    if only_total(s):
        return True
    compact="".join(s.split())
    if ADDRESS.search(compact) or COMMENTARY.search(compact) or re.fullmatch(
            r"(?:共计|合计|总计|共|计)?[:：]?(?:[\[【]?\d{1,4}[\]】]?)?件", "".join(s.split())):
        return True
    if _is_boilerplate(s, carrier_rule) or _COURIER_DISCLAIMER_RE.search(s):
        return True
    if is_platform_or_carrier_noise(s) and not _ANY_QTY_HINT_RE.search(s) and not _SKU_LABELED_RE.search(s):
        return True
    if re.search(r"扫码|扫一扫|领券|关注公众号|广告推广|扫码有礼|下单立减", s):
        return True
    if s in REMARK_TAG_EXACT:
        return True
    if _PURE_ORDER_META_RE.fullmatch(s):
        return True
    if is_valid_tracking_no(s):
        return True
    if tracking_no and tracking_no in s:
        rem = re.sub(rf"(?:运单号|快递单号|单号|NO\.?)\s*[:：]?\s*{re.escape(tracking_no)}", "", s, flags=re.IGNORECASE).strip()
        if not rem:
            return True
    if three_seg_code and (s == three_seg_code or three_seg_code in s and len(s) <= len(three_seg_code) + 4):
        return True
    if _looks_like_short_code(s, tracking_no):
        return True
    if PRINT_TIME_RE.fullmatch(s):
        return True
    if PRIVACY_PHONE_RE.search(s) or VIRTUAL_PHONE_RE.search(s):
        return True
    # 豁免带「货号/编码/SKU/款号/条码」的 11 位商品编号，但依然严格拦截真实收件人手机号与掩码手机号
    s_without_prod_code = _LABELED_PRODUCT_11DIGIT_RE.sub(" ", s)
    if _RAW_MOBILE_RE.search(s_without_prod_code) or _MASKED_MOBILE_RE.search(s_without_prod_code):
        return True
    if _is_pii_prefixed_line(s) and not _ITEM_HEADER_PREFIX_RE.match(s):
        return True
    if is_likely_address_line(s):
        return True
    s_compact = re.sub(r"\s+", "", s)
    if recipient and len(recipient.strip()) >= 2:
        rec_compact = re.sub(r"\s+", "", recipient)
        if s_compact == rec_compact:
            return True
    if address and len(address.strip()) >= 4:
        addr_compact = re.sub(r"\s+", "", address)
        if s_compact == addr_compact or (len(s_compact) >= 6 and s_compact in addr_compact):
            return True
    if privacy_phone and re.sub(r"\s+", "", privacy_phone) in s_compact:
        return True
    return False


def _parse_single_product_item(segment: str) -> ProductItem | None:
    """将单条已清理的商品行解析为 ProductItem（保留前导零 SKU 与清理后原文）。"""
    cleaned = _ITEM_HEADER_PREFIX_RE.sub("", segment.strip()).strip()
    cleaned = _ITEM_NUMBER_PREFIX_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or cleaned in ("件","共","计","合计","总计","共计"):
        return None

    text_snapshot = cleaned
    # A broken quantity box carries no usable count. Keep its literal text for review.
    work = re.sub(rf"[【\[]\s*(?:{_ITEM_UNITS})\s*[】\]]$", "", cleaned).strip()
    if not work:
        return None

    # 1. 提取 SKU（优先带标签 SKU:/货号:，其次 [SKU]；严格保留前导零如 001234）
    sku = ""
    m_sku = _SKU_LABELED_RE.search(work)
    if m_sku:
        sku = m_sku.group(1).strip()
        work = (work[: m_sku.start()] + " " + work[m_sku.end() :]).strip()
    else:
        for m_br in _SKU_BRACKET_RE.finditer(work):
            cand = m_br.group(1).strip()
            # 方括号形式需包含数字或明确前缀，避免把纯中文/纯英文状态词误判为 SKU
            if re.search(r"\d", cand) or re.search(r"SKU|货号|款号", m_br.group(0), re.IGNORECASE):
                sku = cand
                work = (work[: m_br.start()] + " " + work[m_br.end() :]).strip()
                break

    # 2. 提取数量与单位（【1件】 / 数量:2 / ×2件 / *3 / x1套 / 2双 / 5盒）
    quantity: int | float | None = None
    unit = ""
    for pat in (_QTY_BRACKET_RE, _QTY_LABELED_RE, _QTY_TIMES_RE, _QTY_UNIT_RE):
        m_qty = pat.search(work)
        if m_qty:
            quantity = _to_number(m_qty.group(1))
            unit = (m_qty.group(2) or "").strip()
            work = (work[: m_qty.start()] + " " + work[m_qty.end() :]).strip()
            break

    # 3. 提取规格（显式规格标签 / 括号内 / 斜杠分隔如 黑色/XL / 颜色+尺码如 白色 M码）
    spec_parts: list[str] = []
    for m_sl in list(_SPEC_LABELED_RE.finditer(work)):
        val = m_sl.group(1).strip()
        if val:
            spec_parts.append(val)
    if spec_parts:
        work = _SPEC_LABELED_RE.sub(" ", work).strip()

    if not spec_parts:
        paren_matches = list(_SPEC_PAREN_RE.finditer(work))
        if paren_matches:
            # 多括号智能区分：当同时存在货架码括号（如 (货架A12)/(489-1H)）与尺码/颜色规格括号（如 (肤色 XL)）时，
            # 优先提取规格括号，同时完整保留 text_snapshot！
            chosen_spans: list[tuple[int, int]] = []
            spec_cands: list[tuple[int, re.Match[str], str]] = []
            for pm in paren_matches:
                val = pm.group(1).strip()
                if not val or _COURIER_DISCLAIMER_RE.search(val):
                    continue
                is_shelf = bool(_SHELF_PAREN_CONTENT_RE.fullmatch(val))
                if is_shelf:
                    if not sku:
                        code_m = re.search(r"([A-Za-z0-9][A-Za-z0-9\-_/]{1,20})$", val)
                        if code_m and re.search(r"\d", code_m.group(1)):
                            sku = code_m.group(1)
                    continue
                priority = 2 if _SPEC_HINT_IN_PAREN_RE.search(val) else 1
                spec_cands.append((priority, pm, val))
            if spec_cands:
                max_pri = max(c[0] for c in spec_cands)
                selected = [c for c in spec_cands if c[0] == max_pri]
                for _, pm, val in selected:
                    spec_parts.append(val)
                    chosen_spans.append((pm.start(), pm.end()))
                for st, ed in sorted(chosen_spans, reverse=True):
                    work = (work[:st] + " " + work[ed:]).strip()

    if not spec_parts:
        m_slash = _SPEC_SLASH_RE.search(work)
        if m_slash:
            cand = m_slash.group(1).strip()
            if not re.fullmatch(r"\d{2,4}/\d{1,2}(?:/\d{1,2})?", cand):
                spec_parts.append(cand)
                work = (work[: m_slash.start()] + " " + work[m_slash.end() :]).strip()

    if not spec_parts:
        m_cs = _SPEC_COLOR_SIZE_RE.search(work)
        if m_cs:
            spec_parts.append(m_cs.group(1).strip())
            work = (work[: m_cs.start()] + " " + work[m_cs.end() :]).strip()
        else:
            m_sz = _SPEC_SIZE_ONLY_RE.search(work)
            if m_sz:
                spec_parts.append(m_sz.group(1).strip())
                work = (work[: m_sz.start()] + " " + work[m_sz.end() :]).strip()

    specification = " ".join(dict.fromkeys(p for p in spec_parts if p)).strip()

    # 4. 剩余清洗后作为商品名称
    name = re.sub(r"\s+", " ", work).strip(" -/|,，:：;；")
    # An explicit heading is not part of the SKU's display name. Do not add
    # these indirect captions to the global positive-evidence regex.
    if quantity is not None:
        name = re.sub(r"^(?:品目|内装)\s*[:：]\s*", "", name).strip()
    if name in ("件","合计","共","计","总计","共计"):
        return None
    if not name:
        # A quantity, SKU or spec by itself cannot be used as the name.
        if quantity is not None and not sku:
            return None
        name = "" if sku else text_snapshot

    return ProductItem(
        name=name,
        sku=sku,
        specification=specification,
        quantity=quantity,
        unit=unit,
        text=text_snapshot,
    )


def _has_unclosed_bracket(text: str) -> bool:
    for op, cl in (("（", "）"), ("(", ")"), ("【", "】"), ("[", "]")):
        if text.count(op) > text.count(cl):
            return True
    return False


def _join_wrapped_text(prev: str, cur: str) -> str:
    """智能拼接因热敏纸宽度自动折行的商品文本（中文/括号折行直连不插多余空格）。"""
    p = prev.rstrip()
    c = cur.lstrip()
    if not p:
        return c
    if not c:
        return p
    last_ch = p[-1]
    first_ch = c[0]
    if (
        last_ch in "（([【/,，-－"
        or first_ch in "）)]】/,，.。;；:："
        or ("\u4e00" <= last_ch <= "\u9fff" and "\u4e00" <= first_ch <= "\u9fff")
        or ("\u4e00" <= last_ch <= "\u9fff" and first_ch in "（(")
        or (last_ch in "）)" and "\u4e00" <= first_ch <= "\u9fff")
    ):
        return p + c
    return f"{p} {c}"


def _merge_wrapped_product_lines(lines: Sequence[str]) -> list[str]:
    """合并热敏面单因行宽限制被硬拆成多行的同一款商品或 2 行折行备注。

    严格保留：
    - 带序号前缀（1. / 2) / ③）、SKU/货号/品名标签前缀、或新备注前缀的独立行绝不误并；
    - 上一行已包含明确行尾数量终结符（【1件】/×2/*3/行尾2双）时绝不误并；
    - 支持 2 行折行备注自动续行并入备注，不误判为商品；
    - 优化首行不足 16 字的折行续接（如上行无数量、下行带【N件】/×N 或以规格/括号续接）。
    """
    merged: list[str] = []
    remark_wrap_counts: dict[int, int] = {}

    for raw in lines:
        cur = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not cur:
            continue
        if not merged:
            merged.append(cur)
            continue

        prev = merged[-1]
        prev_idx = len(merged) - 1
        # 新行是备注、带编号新商品、带品名/SKU 开头时，一定开启新条
        if (
            _ORDER_REMARK_PREFIX_RE.match(cur)
            or _ITEM_NUMBER_PREFIX_RE.match(cur)
            or _ITEM_HEADER_PREFIX_RE.match(cur)
            or _SKU_LABELED_RE.match(cur)
        ):
            merged.append(cur)
            continue

        # 2 行折行备注续接：上一行以备注前缀开头且未以分号收尾，当前行不含明确商品数量/SKU 信号时并入备注（最多续接 1~2 行）
        if _ORDER_REMARK_PREFIX_RE.match(prev):
            cur_has_strong_product_signal = bool(
                has_product_evidence(cur)
                or _QTY_TIMES_RE.search(cur)
                or _QTY_LABELED_RE.search(cur)
                or _SKU_BRACKET_RE.search(cur)
                or _SKU_LABELED_RE.search(cur)
            )
            wraps_so_far = remark_wrap_counts.get(prev_idx, 0)
            if (
                not prev.endswith((";", "；"))
                and not cur_has_strong_product_signal
                and wraps_so_far < 2
                and not _ORDER_REMARK_PREFIX_RE.search(cur)
            ):
                merged[-1] = _join_wrapped_text(prev, cur)
                remark_wrap_counts[prev_idx] = wraps_so_far + 1
                continue
            merged.append(cur)
            continue

        # 上一行含内联备注或已以分号收尾时，不并入
        if _ORDER_REMARK_PREFIX_RE.search(prev) or prev.endswith((";", "；")):
            merged.append(cur)
            continue

        # 上一行已带明确行尾数量终结符且括号已闭合时，开启新条（放行「纯棉无痕内裤 2条 装」这种行中包装词）
        prev_has_end_qty = bool(_LINE_END_QTY_TERMINATOR_RE.search(prev))
        if prev_has_end_qty and not _has_unclosed_bracket(prev):
            merged.append(cur)
            continue

        # 强折行信号 1：上一行存在未闭合括号，或当前行以闭合括号/逗号开头
        unclosed = _has_unclosed_bracket(prev)
        starts_closing = bool(re.match(r"^[）)\]】,.，、]", cur))
        # 强折行信号 2：上一行达到热敏纸典型行宽（>=14 字符）且无行尾数量，当前行非新 [SKU] 开头
        wide_wrap = len(prev) >= 14 and not prev_has_end_qty and not _SKU_BRACKET_RE.match(cur)
        # 强折行信号 3：当前行以括号规格或数量标签开头（如 "（XL） 【1件】 123" 或 "【1件】 489-1H"）
        tail_qty_only = bool(re.match(r"^[（(【\[]", cur)) and bool(
            _QTY_BRACKET_RE.search(cur) or _QTY_TIMES_RE.search(cur) or _QTY_LABELED_RE.search(cur)
        )
        # 强折行信号 4：首行不足 16 字折行续接（上一行无任何数量终结符且无完整规格，当前行带【N件】/×N/规格续接）
        cur_has_explicit_qty = bool(
            _QTY_BRACKET_RE.search(cur) or _QTY_TIMES_RE.search(cur) or _QTY_LABELED_RE.search(cur)
        )
        short_wrap_cont = (
            len(prev) >= 4
            and not prev_has_end_qty
            and not _QTY_BRACKET_RE.search(prev)
            and not _QTY_TIMES_RE.search(prev)
            and not _SKU_BRACKET_RE.match(cur)
            and (
                (cur_has_explicit_qty and (
                    bool(_SPEC_COLOR_SIZE_RE.match(cur))
                    or bool(_SPEC_SIZE_ONLY_RE.match(cur))
                    or bool(re.match(r"^(?:[（(【\[]|规格|颜色|尺码|装\b)", cur))
                    or len(prev) >= 8
                ))
                or bool(re.match(r"^(?:装\b|规格\s*[:：]|颜色\s*[:：]|尺码\s*[:：])", cur))
            )
        )

        if unclosed or starts_closing or wide_wrap or tail_qty_only or short_wrap_cont:
            merged[-1] = _join_wrapped_text(prev, cur)
        else:
            merged.append(cur)
    return merged


def _split_inline_bracket_qty_items(part: str) -> list[str]:
    """若同一合并串内出现多个【N件】款项，按每个【N件】+ 可选货架尾码边界精准拆分为多款商品。

    示例：'商品A 【1件】 489-1H 商品B 【2件】 563' -> ['商品A 【1件】 489-1H', '商品B 【2件】 563']
    """
    matches = list(_QTY_BRACKET_RE.finditer(part))
    if len(matches) <= 1:
        return [part]
    out: list[str] = []
    start = 0
    for idx, m in enumerate(matches):
        end = m.end()
        if idx == len(matches) - 1:
            seg = part[start:].strip()
        else:
            # 将紧跟【N件】后的短字母数字货架/库位码归属给前一款，不串行到后一款
            next_start = matches[idx + 1].start()
            tail_slice = part[end:next_start]
            m_shelf = _TRAILING_SHELF_CODE_RE.match(tail_slice)
            if m_shelf and (end + m_shelf.end()) < next_start:
                # 仅当剩余部分仍包含下一款商品名时才把货架码归给前一款
                rem_after = part[end + m_shelf.end() : next_start].strip()
                if rem_after:
                    end = end + m_shelf.end()
            seg = part[start:end].strip()
        if seg:
            out.append(seg)
        start = end
    return out or [part]


def _split_inline_times_qty_items(part: str) -> list[str]:
    """扩展同行多款切分：支持无序号 ×N / *N / xN（如 '法式文胸 ×1 蕾丝内裤 ×2'）。"""
    matches = list(_QTY_TIMES_RE.finditer(part))
    if len(matches) <= 1:
        return [part]
    out: list[str] = []
    start = 0
    for idx, m in enumerate(matches):
        end = m.end()
        if idx == len(matches) - 1:
            seg = part[start:].strip()
        else:
            next_start = matches[idx + 1].start()
            tail_slice = part[end:next_start]
            m_shelf = _TRAILING_SHELF_CODE_RE.match(tail_slice)
            if m_shelf and (end + m_shelf.end()) < next_start:
                rem_after = part[end + m_shelf.end() : next_start].strip()
                if rem_after:
                    end = end + m_shelf.end()
            seg = part[start:end].strip()
        if seg:
            out.append(seg)
        start = end
    return out or [part]


def printed_count(lines, record, *, native=False):
    """Require a complete, labelled literal. Never substitute the package total."""
    if len(lines)!=1:return None
    from .product_evidence import count_marker,count_literal
    counted=count_marker(lines[0])
    if counted and not count_literal(lines[0]):return None
    line="".join(lines[0].split())
    if not re.fullmatch(r"(?:商品名称|商品明细|商品|货品|品名|品目)[:：][一-龥]{2,16}"
                        r"(?:[（(][一-龥A-Za-z]{1,8}[）)])?(?:计|购|共)[1-9][0-9]{0,2}件(?:SKU[:：][A-Za-z0-9-]{1,24})?",line):
        return None
    # Indirect 品目 captions in image tiles require a checked region or the operator's reader.
    if not native and line.startswith("品目"):return None
    if _is_non_product_line(line,tracking_no=record.tracking_no,recipient=record.recipient,
                            privacy_phone=record.privacy_phone,address=record.address):
        return None
    from .reading_source import caption
    parsed=caption(line)
    if not parsed or not parsed.quantity or len(parsed.name)<2:return None
    if any(v and len(v.strip())>=2 and "".join(v.split()) in line
           for v in (record.recipient,record.privacy_phone,record.address,record.tracking_no)):
        return None
    parsed.unit="件"
    if counted:parsed.text=lines[0].strip()
    return parsed


DETAIL_NOTICE = "商品详单另出 · 等待详单，收到同号配套页后自动合并。主面单可照常打印。"
_DETAIL_TEXT = re.compile(r"\s*".join("内容超出打印") + r"\s*(?:项|区(?:域)?|范围)[\s，,。]*" +
                          r"(?:已\s*)?(?:另\s*行?\s*)?生\s*成\s*商\s*品\s*(?:详\s*单|明\s*细\s*单)[。.]?"
                          r"|(?:已另行(?:打印|生成)|详见另附|商品过多[，, ]*已生成)商品(?:详单|明细单)[。.]?"
                          r"|商品(?:详单|明细单)(?:已另行打印|另页打印|已另行生成|另附|另出|另行?发(?:送)?(?=[\s，,。.！!]|$))[。.]?")
_SERIAL = re.compile(r"(?:序号[:：]?|第)?\d{1,6}(?:[/／]\d{1,6}|号|页|[.、])?|序号[:：]?")


def has_detail_notice(lines):
    return bool(_DETAIL_TEXT.search("\n".join(lines)))


def clean_detail_lines(lines, *, confirmed=False):
    text = "\n".join(lines)
    if not confirmed and not _DETAIL_TEXT.search(text):
        return lines
    return [line.strip() for line in _DETAIL_TEXT.sub("", text).splitlines()
            if line.strip() and not _SERIAL.fullmatch("".join(line.split()))]


def parse_product_items(
    raw_lines: Sequence[str] | str,
    *,
    tracking_no: str = "",
    three_seg_code: str = "",
    recipient: str = "",
    address: str = "",
    privacy_phone: str = "",
    carrier_rule: CarrierRule | None = None,
) -> tuple[list[ProductItem], str]:
    """将面单商品区原始行结构化拆分为 (items, order_remark)。

    规则：
    - 严格保留面单内原始商品行序，并自动合拢热敏纸行宽硬折行（如拼多多 20 字折行与跨行括号）；
    - 准确剥离 买家备注:/卖家备注:/备注:/留言: 到 order_remark，绝不混入 items；
    - 严格过滤收件人、电话、地址、隐私号、三段码与快递免责语；
    - 解析编号前缀、前导零 SKU、规格、【N件】/×N 数量与单位，并在 ProductItem.text 保留清理后明细原文。
    """
    if isinstance(raw_lines, str):
        raw_list = [ln for ln in raw_lines.splitlines() if ln.strip()]
    else:
        raw_list = [str(ln) for ln in raw_lines if str(ln).strip()]

    from .size_lines import block
    raw_list = clean_detail_lines(raw_list)
    if raw_list and all(_SERIAL.fullmatch("".join(t.split())) for t in raw_list):
        return [], ""
    sized = block(raw_list, (tracking_no, recipient, address, privacy_phone))
    if sized is not None:
        # Do not stitch through a filtered address or silently discard other merchandise.
        outside = raw_list[:sized.start] + raw_list[sized.stop:]
        remarks = [m.string[m.end():].strip() for line in outside if (m:=_ORDER_REMARK_PREFIX_RE.match(line))]
        if any(has_product_evidence(line) and not _ORDER_REMARK_PREFIX_RE.match(line) for line in outside):
            return [], "; ".join(remarks)
        return sized.items, "; ".join(remarks)

    from .product_evidence import count_marker
    if any(count_marker(line) for line in raw_list):
        record=WaybillRecord(tracking_no=tracking_no,recipient=recipient,address=address,privacy_phone=privacy_phone)
        item=printed_count(raw_list,record,native=True)
        return ([item] if item else []), ""

    # 先过滤明显的非商品行（免责语/运单号/PII 行），再合拢因纸宽硬折行的同一商品行
    pre_filtered: list[str] = []
    for rl in raw_list:
        s = re.sub(r"\s+", " ", rl).strip()
        if not s:
            continue
        if not _ORDER_REMARK_PREFIX_RE.search(s) and _is_non_product_line(
            s,
            tracking_no=tracking_no,
            three_seg_code=three_seg_code,
            recipient=recipient,
            address=address,
            privacy_phone=privacy_phone,
            carrier_rule=carrier_rule,
        ):
            continue
        pre_filtered.append(s)

    input_lines = _merge_wrapped_product_lines(pre_filtered)
    # A count fragment is never a second product by itself.
    if len(input_lines)>1:
        input_lines=[s for s in input_lines if not re.fullmatch(r"(?:购|计|共)\s*[1-9][0-9]{0,3}\s*件",s)]

    items: list[ProductItem] = []
    order_remarks: list[str] = []

    for raw_line in input_lines:
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue

        # 优先按分号切分（兼容合并过的多段文本），同时严格保持顺序
        semi_parts = [p.strip() for p in re.split(r"[;；]+", line) if p.strip()]
        for part in semi_parts:
            # 1. 检查备注/留言前缀（整行备注或行尾内联备注）
            m_rem = _ORDER_REMARK_PREFIX_RE.search(part)
            if m_rem:
                before = part[: m_rem.start()].strip(" ,，;；")
                rem_val = part[m_rem.end() :].strip()
                if rem_val:
                    order_remarks.append(rem_val)
                part = before
                if not part:
                    continue

            # 2. 同行多款切分：序号前缀 > 多个【N件】 > 无序号 ×N/*N
            if _ITEM_NUMBER_PREFIX_RE.match(part):
                sub_parts = [sp.strip() for sp in _INLINE_MULTI_ITEM_SPLIT_RE.split(part) if sp.strip()]
            elif len(list(_QTY_BRACKET_RE.finditer(part))) >= 2:
                sub_parts = _split_inline_bracket_qty_items(part)
            elif len(list(_QTY_TIMES_RE.finditer(part))) >= 2:
                sub_parts = _split_inline_times_qty_items(part)
            else:
                sub_parts = [part]

            for seg in sub_parts:
                if _is_non_product_line(
                    seg,
                    tracking_no=tracking_no,
                    three_seg_code=three_seg_code,
                    recipient=recipient,
                    address=address,
                    privacy_phone=privacy_phone,
                    carrier_rule=carrier_rule,
                ):
                    continue
                item = _parse_single_product_item(seg)
                if item is not None:
                    # A page counter alone cannot identify merchandise. Keep numeric SKUs with evidence.
                    if not item.sku and item.quantity is None and re.fullmatch(r"\d+",item.name.strip()):
                        continue
                    items.append(item)

    dedup_remarks = list(dict.fromkeys(r for r in order_remarks if r))
    from .product_evidence import totals, bad_sum
    from .label_rows import only_total, summary_issue
    marks = [line for line in raw_list if only_total(line)]
    if bad_sum(totals(raw_list), items) or (marks and summary_issue(marks, items)):
        items = []
    return items, "; ".join(dedup_remarks)


def _extract_piece_info(glyphs: Sequence[GlyphItem]) -> tuple[int, int]:
    """提取子母件（一票多件）件数标识，如 子母件 1/2、第1件/共2件、1/2件、独立 1/2。

    严格排除打印时间行上的批次页序（如 2026/12/15 00:51:52 第1/4个）与服装尺码（如 165/88A）。
    返回 (piece_index, piece_total)，未识别时返回 (0, 0)。
    """
    for g in glyphs:
        t = (g.text or "").strip()
        if not t or PRINT_TIME_RE.search(t):
            continue
        m = _MULTI_PIECE_LABELED_RE.search(t)
        if m:
            idx, tot = int(m.group(1)), int(m.group(2))
            if 2 <= tot <= 50 and 1 <= idx <= tot:
                return idx, tot
        m = _MULTI_PIECE_CO_RE.search(t)
        if m:
            if m.group(1) and m.group(2):
                tot, idx = int(m.group(1)), int(m.group(2))
            else:
                idx, tot = int(m.group(3)), int(m.group(4))
            if 2 <= tot <= 50 and 1 <= idx <= tot:
                return idx, tot
        m = _MULTI_PIECE_UNIT_RE.search(t)
        if m and not _QTY_BRACKET_RE.search(t):
            idx, tot = int(m.group(1)), int(m.group(2))
            if 2 <= tot <= 50 and 1 <= idx <= tot:
                return idx, tot
        m = _MULTI_PIECE_STANDALONE_RE.match(t)
        if m:
            idx, tot = int(m.group(1)), int(m.group(2))
            if 2 <= tot <= 20 and 1 <= idx <= tot:
                return idx, tot
    return 0, 0


_TRACKING_PREFIX = re.compile(r"(?:运单号|单号|快递单号|NO\.?)\s*[:：]?\s*", re.I)


def parse_page(
    glyphs: list[GlyphItem],
    source_file: str,
    page_num: int,
    *,
    source_path: str = "",
    source_job: str = "",
    page_width: float = 0.0,
    page_height: float = 0.0,
    rules: Sequence[CarrierRule] | None = None,
) -> WaybillRecord:
    """解析单页 Glyphs，使用页面相对比例与语义锚点生成 WaybillRecord。"""
    record = WaybillRecord(
        source_file=source_file,
        page=page_num,
        page_index=page_num,
        source_path=source_path,
        source_job=source_job or source_file,
    )
    if not glyphs:
        record.carrier = "待确认"
        record.remark = "无文字层"
        return record

    # 动态推算页面坐标系范围（不写死 287x491）
    max_x = max((g.x for g in glyphs), default=0.0)
    max_y = max((g.y for g in glyphs), default=0.0)
    min_y = min((g.y for g in glyphs), default=0.0)
    eff_w = page_width if page_width > 20.0 else max(max_x * 1.15, 280.0)
    eff_h = page_height if page_height > 20.0 else max(max_y * 1.1, 450.0)
    span_y = max(eff_h - min(0.0, min_y), max_y - min_y, 100.0)

    positive_fs = [g.font_size for g in glyphs if g.font_size > 0]
    median_fs = statistics.median(positive_fs) if positive_fs else 9.0
    line_tol = max(3.5, min(8.0, median_fs * 0.45))

    consumed: set[int] = set()
    remarks: list[str] = []

    full_text = "\n".join(g.text for g in glyphs)
    separate = bool(_DETAIL_TEXT.search(full_text))
    if separate:
        # Remove the notice before boilerplate filters can leave a fragment.
        # Preserve the sequence and coordinates of every other glyph.
        from dataclasses import replace
        joined = "\x1c".join(g.text for g in glyphs)
        cleaned = _DETAIL_TEXT.sub(lambda m: "\x1c" * m.group().count("\x1c"), joined)
        glyphs = [replace(g, text=t.strip()) for g,t in zip(glyphs, cleaned.split("\x1c")) if t.strip()]
        if not glyphs:
            record.product_issue = DETAIL_NOTICE
            apply_safety_review_policy(record)
            return record
    rule, tracking_no, carrier_name = identify_carrier_and_tracking(full_text, rules=rules)
    record.tracking_no = tracking_no
    record.carrier = carrier_name
    if rule is None and carrier_name == "待确认":
        remarks.append("快递待确认")

    if tracking_no:
        for i, g in enumerate(glyphs):
            text = g.text.strip()
            # Compile the label once. Compiling a different expression for every
            # number also evicted unrelated patterns in long manifests.
            if text == tracking_no or ((prefix := _TRACKING_PREFIX.match(text)) and
                                       text[prefix.end():].casefold() == tracking_no.casefold()):
                consumed.add(i)

    # 1. 打印时间 + 子母件件数标识
    for i, g in enumerate(glyphs):
        m = PRINT_TIME_RE.search(g.text)
        if m:
            if not record.print_time:
                record.print_time = m.group(1)
            consumed.add(i)

    piece_idx, piece_tot = _extract_piece_info(glyphs)
    if piece_tot >= 2 and 1 <= piece_idx <= piece_tot:
        record.piece_index = piece_idx
        record.piece_total = piece_tot
        record.is_multi_piece = True
        for i, g in enumerate(glyphs):
            t_p = g.text.strip()
            if _MULTI_PIECE_STANDALONE_RE.match(t_p) or _MULTI_PIECE_LABELED_RE.fullmatch(t_p) or _MULTI_PIECE_CO_RE.fullmatch(t_p):
                consumed.add(i)

    # 2. 三段码：取页面上部（<= 50% 页高）字号最大的短码行（优先匹配快递规则，否则通用启发式）
    upper_limit_y = min_y + span_y * 0.50 if page_height <= 0 else eff_h * 0.48
    three_seg_y: float | None = None
    large_fs_floor = max(14.0, median_fs * 1.55)

    # 先按视觉行合并上部候选（适配三段码拆成多个 Glyph 的模板，也兼容单 Glyph）
    upper_indexed = [(i, g) for i, g in enumerate(glyphs) if i not in consumed and g.y <= upper_limit_y]
    upper_lines = _group_visual_lines(upper_indexed, y_tolerance=max(5.0, line_tol * 1.4))

    if rule and rule.three_seg_patterns:
        pattern_cands: list[tuple[float, float, str, list[int]]] = []
        for i, g in upper_indexed:
            if g.font_size >= large_fs_floor and any(p.match(g.text.strip()) for p in rule.three_seg_patterns):
                pattern_cands.append((g.font_size, g.y, g.text.strip(), [i]))
        if not pattern_cands:
            for ly, items in upper_lines:
                max_fs = max(g.font_size for _, g in items)
                joined = " ".join(g.text.strip() for _, g in items).strip()
                if max_fs >= large_fs_floor and any(p.match(joined) for p in rule.three_seg_patterns):
                    pattern_cands.append((max_fs, ly, joined, [idx for idx, _ in items]))
        if pattern_cands:
            best = max(pattern_cands, key=lambda c: c[0])
            record.three_seg_code = best[2]
            three_seg_y = best[1]
            consumed.update(best[3])

    if not record.three_seg_code:
        # 通用启发式：页面上部字号最大的短码行
        generic_cands: list[tuple[float, float, str, list[int]]] = []
        for ly, items in upper_lines:
            # 只看行内较大字号的元素
            max_fs = max(g.font_size for _, g in items)
            if max_fs < large_fs_floor:
                continue
            big_items = [(idx, g) for idx, g in items if g.font_size >= max_fs * 0.72]
            joined = " ".join(g.text.strip() for _, g in big_items).strip()
            if _looks_like_short_code(joined, tracking_no):
                generic_cands.append((max_fs, ly, joined, [idx for idx, _ in big_items]))
        if generic_cands:
            best = max(generic_cands, key=lambda c: c[0])
            record.three_seg_code = best[2]
            three_seg_y = best[1]
            consumed.update(best[3])

    # 3. 隐私号：\d{11}转\d{3,4} 或「虚拟号」
    privacy_y: float | None = None
    for i, g in enumerate(glyphs):
        if i in consumed:
            continue
        if g.text in ("隐私号码", "隐私号", "虚拟号"):
            consumed.add(i)
            privacy_y = max(privacy_y or 0.0, g.y)
            continue
        m = PRIVACY_PHONE_RE.search(g.text)
        if m:
            if not record.privacy_phone:
                record.privacy_phone = re.sub(r"\s+", "", m.group(1))
            privacy_y = max(privacy_y or 0.0, g.y)
            consumed.add(i)
            continue
        mv = VIRTUAL_PHONE_RE.search(g.text)
        if mv:
            if not record.privacy_phone:
                record.privacy_phone = re.sub(r"\s+", "", mv.group(1))
            privacy_y = max(privacy_y or 0.0, g.y)
            consumed.add(i)

    # 4. 寄件人锚点（以「寄」或「寄件」定位，不限固定坐标）
    sender_y: float | None = None
    sender_x: float = 0.0
    sender_fs: float = median_fs
    sender_min_y = (three_seg_y + 10.0) if three_seg_y is not None else (eff_h * 0.25)
    for i, g in enumerate(glyphs):
        if i in consumed:
            continue
        t = g.text.strip()
        is_sender_tag = (
            t in ("寄", "寄:", "寄：", "寄件", "寄件人", "寄件人:")
            or t.startswith("寄:")
            or t.startswith("寄：")
            or t.startswith("寄件人")
        )
        if is_sender_tag and g.x <= eff_w * 0.45 and g.y >= sender_min_y:
            sender_y = g.y
            sender_x = g.x
            sender_fs = max(g.font_size, median_fs)
            consumed.add(i)
            break

    sender_block_bottom = sender_y
    if sender_y is not None:
        sender_band_top = sender_y - max(4.0, median_fs * 0.5)
        sender_band_bottom = sender_y + max(22.0, median_fs * 2.6)
        for i, g in enumerate(glyphs):
            if i in consumed:
                continue
            if (
                g.x > sender_x + 3.0
                and sender_band_top <= g.y <= sender_band_bottom
                and g.font_size <= max(11.5, median_fs * 1.35)
                and not PRODUCT_LABEL_RE.match(g.text)
            ):
                consumed.add(i)
                sender_block_bottom = max(sender_block_bottom or g.y, g.y)

    # 5. 中转/集包地及附加标记
    band_top = (three_seg_y + max(4.0, median_fs * 0.5)) if three_seg_y is not None else (eff_h * 0.28)
    band_bottom = (privacy_y - max(3.0, median_fs * 0.4)) if privacy_y is not None else (
        (sender_y - 30.0) if sender_y is not None else eff_h * 0.40
    )
    transit_items: list[tuple[int, GlyphItem]] = []
    if band_bottom > band_top:
        for i, g in enumerate(glyphs):
            if i in consumed:
                continue
            if band_top <= g.y <= band_bottom:
                if g.text in REMARK_TAG_EXACT:
                    remarks.append(g.text)
                    consumed.add(i)
                elif (
                    (rule and rule.has_transit_band and g.font_size >= max(11.0, median_fs * 1.15) and not is_likely_address_line(g.text))
                    or (g.font_size >= max(14.0, median_fs * 1.5) and any(k in g.text for k in ("转", "集", "分拨")))
                ):
                    transit_items.append((i, g))
                    consumed.add(i)
    if transit_items:
        transit_items.sort(key=lambda item: (round(item[1].y / max(10.0, median_fs * 1.3)), item[1].x))
        record.transit_hub = " / ".join(g.text for _, g in transit_items)

    transit_max_y = max((g.y for _, g in transit_items), default=None)

    # 6. 收件人与地址：优先以「收」标记定位，其次用省市区正则定位
    recip_marker_idx: int | None = None
    recip_marker_y: float | None = None
    recip_marker_inline: str = ""
    for i, g in enumerate(glyphs):
        if i in consumed:
            continue
        t = g.text.strip()
        if sender_y is not None and g.y >= sender_y - 2.0:
            continue
        if t in ("收", "收:", "收：", "收件", "收件人", "收件人:") and g.x <= eff_w * 0.45:
            recip_marker_idx = i
            recip_marker_y = g.y
            consumed.add(i)
            break
        if (t.startswith("收:") or t.startswith("收：") or t.startswith("收件人:") or t.startswith("收件人：")) and g.x <= eff_w * 0.45:
            recip_marker_idx = i
            recip_marker_y = g.y
            recip_marker_inline = re.sub(r"^(?:收件人|收)\s*[:：]\s*", "", t).strip()
            consumed.add(i)
            break

    if privacy_y is not None:
        recip_top_y = privacy_y + 4.0
    elif transit_max_y is not None:
        recip_top_y = transit_max_y + 6.0
    elif three_seg_y is not None:
        recip_top_y = three_seg_y + max(12.0, median_fs * 1.4)
    else:
        recip_top_y = eff_h * 0.25

    if recip_marker_y is not None:
        recip_top_y = min(recip_top_y, recip_marker_y - max(8.0, median_fs * 1.2))

    recip_bottom_y = (sender_y - 3.0) if sender_y is not None else (
        (recip_marker_y + eff_h * 0.22) if recip_marker_y is not None else eff_h * 0.62
    )

    def item_in_lower_band(g: GlyphItem) -> bool:
        return (sender_y is None and g.y >= eff_h * .50
                and has_product_evidence(g.text) and not _is_non_product_line(
                    g.text, tracking_no=record.tracking_no, carrier_rule=rule))

    recip_block_glyphs: list[tuple[int, GlyphItem]] = []
    for i, g in enumerate(glyphs):
        if i in consumed:
            continue
        if recip_top_y <= g.y <= recip_bottom_y:
            if PRODUCT_LABEL_RE.match(g.text) or item_in_lower_band(g) or _is_boilerplate(g.text, rule):
                continue
            recip_block_glyphs.append((i, g))

    visual_lines = _group_visual_lines(recip_block_glyphs, y_tolerance=line_tol)

    # 如果常规收件区没提取到地址，或没有「收」标记，尝试用严格行政区判定在全页上部剩余行里定位地址行
    has_addr_in_block = any(
        is_likely_address_line(" ".join(g.text for _, g in items)) for _, items in visual_lines
    )
    if not visual_lines or (recip_marker_idx is None and not has_addr_in_block):
        all_rem = [
            (i, g)
            for i, g in enumerate(glyphs)
            if i not in consumed
            and not PRODUCT_LABEL_RE.match(g.text)
            and not _is_boilerplate(g.text, rule)
            and not item_in_lower_band(g)
            and (sender_y is None or g.y < sender_y - 2.0)
        ]
        all_lines = _group_visual_lines(all_rem, y_tolerance=line_tol)
        addr_line_idx = None
        for idx_l, (_, items) in enumerate(all_lines):
            txt = " ".join(g.text for _, g in items).strip()
            if is_likely_address_line(txt):
                addr_line_idx = idx_l
                break
        if addr_line_idx is not None:
            start_l = addr_line_idx
            # 若地址行紧上方有一行收件人（姓名/电话），一并纳入
            if addr_line_idx > 0:
                prev_y, prev_items = all_lines[addr_line_idx - 1]
                cur_y = all_lines[addr_line_idx][0]
                if cur_y - prev_y <= max(28.0, median_fs * 3.0):
                    start_l = addr_line_idx - 1
            # 向下合并紧邻的续行地址
            end_l = addr_line_idx + 1
            while end_l < len(all_lines):
                if all_lines[end_l][0] - all_lines[end_l - 1][0] <= max(20.0, median_fs * 2.3):
                    end_l += 1
                else:
                    break
            visual_lines = all_lines[start_l:end_l]

    if recip_marker_inline:
        record.recipient = recip_marker_inline

    if visual_lines:
        first_line_items = visual_lines[0][1]
        first_line_text = " ".join(g.text for _, g in first_line_items).strip()
        # 如果第一行本身就是省市区地址（且没有先找到 inline 收件人），则直接作为地址
        if not record.recipient and is_likely_address_line(first_line_text) and not re.search(r"1\d{2}\*+\d{3,4}|\*{3,}\d{4}", first_line_text):
            addr_source_lines = visual_lines
        elif record.recipient:
            addr_source_lines = visual_lines
        else:
            record.recipient = first_line_text
            for idx, _ in first_line_items:
                consumed.add(idx)
            addr_source_lines = visual_lines[1:]

        addr_lines: list[str] = []
        for _, line_items in addr_source_lines:
            line_text = " ".join(g.text for _, g in line_items).strip()
            for idx, _ in line_items:
                consumed.add(idx)
            if line_text:
                addr_lines.append(line_text)
                if ADDRESS_REMARK_RE.search(line_text):
                    # 严格脱敏：仅提取派送提示关键词，绝不将包含门牌/街道的整行原文泄露到 remark
                    for m_tag in _ADDRESS_REMARK_SAFE_RE.finditer(line_text):
                        tag = m_tag.group(0).strip()
                        if tag:
                            remarks.append(tag)
        record.address = "".join(addr_lines)

    record.province, record.city = parse_province_city(record.address)

    # 6b. 安全省/市补全（零 PII）：若地址区缺失省或市，扫描大头笔/集包地/三段码上方地名与地级市反查省
    if not record.province or not record.city:
        region_cands: list[str] = []
        if record.address:
            region_cands.append(record.address)
        if record.transit_hub:
            region_cands.append(record.transit_hub)
        # 仅扫描寄件区上方或有效内容上半部（兼容 816x1056 画布上的 287x491 小面单，绝不扫到下联商品区）
        content_h_est = min(eff_h, max(max_y * 1.08, 220.0)) if (max_y > 80.0 and eff_h > max_y * 1.45) else eff_h
        upper_region_floor = (sender_y - 4.0) if sender_y is not None else (min_y + content_h_est * 0.50)
        upper_region_glyphs = [
            (i, g)
            for i, g in enumerate(glyphs)
            if g.y <= upper_region_floor
            and not _is_boilerplate(g.text, rule)
            and not PRODUCT_LABEL_RE.match(g.text)
            and g.text.strip() != record.tracking_no
        ]
        for _, line_items in _group_visual_lines(upper_region_glyphs, y_tolerance=line_tol):
            ltxt = " ".join(g.text.strip() for _, g in line_items).strip()
            if ltxt:
                region_cands.append(ltxt)
        fb_prov, fb_city = extract_safe_province_city_from_texts(region_cands)
        if not record.province and fb_prov:
            record.province = fb_prov
        if not record.city and fb_city:
            record.city = fb_city
        if record.city and not record.province:
            rp, rc = lookup_city_to_province(record.city)
            if rp:
                record.province = rp
                if rc:
                    record.city = rc

    # 7. 存根简码与免责文字
    for i, g in enumerate(glyphs):
        if i in consumed:
            continue
        if rule and rule.has_stub_sort_code and _is_stub_sort_code(g, record.three_seg_code, sender_y, median_fs):
            consumed.add(i)
            continue
        if _is_boilerplate(g.text, rule):
            consumed.add(i)

    # 8. 商品信息与订单备注：按关键词以及收寄区之外剩余文字提取，并结构化拆分为 items + order_remark
    remaining = [(i, g) for i, g in enumerate(glyphs) if i not in consumed]
    if remaining:
        rem_lines = _group_visual_lines(remaining, y_tolerance=max(4.5, line_tol * 1.1))
        raw_product_lines: list[str] = []
        custom_floor = (sender_block_bottom + max(10.0, median_fs * 1.2)) if sender_block_bottom is not None else (
            (recip_bottom_y + 5.0) if recip_bottom_y else 0.0
        )
        for line_y, line_items in rem_lines:
            line_text = " ".join(g.text for _, g in line_items).strip()
            if not line_text or _is_boilerplate(line_text, rule):
                continue
            in_custom_area = sender_y is None or line_y > custom_floor
            if PRODUCT_LABEL_RE.search(line_text) or _ORDER_REMARK_PREFIX_RE.search(line_text) or in_custom_area:
                raw_product_lines.append(line_text)
        if separate:
            raw_product_lines = clean_detail_lines(raw_product_lines, confirmed=True)
        if raw_product_lines:
            parsed_items, parsed_order_remark = parse_product_items(
                raw_product_lines,
                tracking_no=record.tracking_no,
                three_seg_code=record.three_seg_code,
                recipient=record.recipient,
                address=record.address,
                privacy_phone=record.privacy_phone,
                carrier_rule=rule,
            )
            # Some native XPS templates leave a carrier masthead in the
            # merchandise block. Strip only the complete matched carrier name,
            # never a second item, promotion, quantity fragment or a total.
            exact_lines=raw_product_lines
            if (rule and len(exact_lines)==2 and record.carrier==rule.name
                    and exact_lines[0] in rule.page_keywords
                    and re.fullmatch(re.escape(rule.name)+r"(?:速递|快递|物流)?",exact_lines[0])):
                exact_lines=exact_lines[1:]
            if exact:=printed_count(exact_lines,record,native=True):
                parsed_items=[exact]
            if not parsed_items:
                from .size_lines import block
                sized = block(raw_product_lines)
                if sized and sized.reason:
                    record.product_issue = sized.reason
                elif not sized:
                    from .product_evidence import totals
                    if totals(raw_product_lines):record.product_issue="商品明细与合计待核"
            record.items = parsed_items
            record.order_remark = parsed_order_remark
            if parsed_items:
                record.product_info = "; ".join(it.text for it in parsed_items if it.text)
                skus = list(dict.fromkeys(it.sku for it in parsed_items if it.sku))
                if skus and not record.sku:
                    record.sku = ",".join(skus)

    if separate and not record.items:
        record.product_issue = DETAIL_NOTICE
    if remarks:
        dedup_remarks = list(dict.fromkeys(r for r in remarks if r))
        record.remark = "; ".join(dedup_remarks)

    apply_safety_review_policy(record)
    return record


# ---------------------------------------------------------------------------
# 文件/目录批量解析（含图片 XPS 条码/OCR 兜底 & RAW 打印指令解析）
# ---------------------------------------------------------------------------
def collect_input_files(paths: Sequence[str | Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_EXTENSIONS:
                    resolved = child.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        result.append(child)
        elif p.is_file():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(p)
    return result


def missing_goods_evidence(xml_bytes, glyphs, width, height):
    """仅在有清晰分区标志、其下完全空白且无图像或未解码字形时判为未印。"""
    from .waybill_layout import analyze_xps_visual_hints
    try:
        hints = analyze_xps_visual_hints(xml_bytes,glyphs=glyphs,page_width=width,page_height=height)
        marker = [g for g in glyphs if g.text.strip() in {"寄","寄件人","发件人"} and height*.40 <= g.y <= height*.65]
        if (marker and not hints.image_boxes and not hints.missing_unicode_glyph_count
                and not hints.custom_area_has_text_paths and not any(g.y > marker[-1].y for g in glyphs)
                and not any(has_product_evidence(g.text) for g in glyphs)):
            return "未印商品 · 寄件标记下方无明细", "面单文字 · 商品区空白"
        if hints.custom_area_has_text_paths or hints.missing_unicode_glyph_count:
            return "疑似漏读 · 有文字轮廓或未解码字形", "原页字形"
    except (ValueError,TypeError,AttributeError):
        pass
    return "证据不足，核对原件是否印有明细", "面单文字" if glyphs else "原页图片"


def parse_file(
    path: str | Path,
    *,
    source_job: str = "",
    enable_ocr: bool = False,
    defer_ocr: bool = False,
) -> list[WaybillRecord]:
    """解析单个面单文件（XPS 矢量快通道 / 混合与图片 XPS 条码+局部 ROI 高速 OCR / RAW 指令流）。

    当 defer_ocr=True 时，首轮仅执行毫秒级矢量文字与 zxing-cpp 条码解析（立即上屏），
    并在缺失字段且含视觉候选的记录上标记 `_needs_ocr_backfill = True` 供后台流水线异步无闪烁回填。
    """
    p = Path(path).resolve()
    source_name = p.name
    job_label = source_job or p.stem
    try:
        data = read_file_shared(p)
    except OSError as exc:
        rec = WaybillRecord(
            source_file=source_name,
            source_path=str(p),
            source_job=job_label,
            page="",
            page_index=0,
            carrier="待确认",
            remark=f"读取失败: {exc}",
        )
        rec.add_review_reason(f"读取失败: {exc}")
        apply_safety_review_policy(rec)
        return [rec]

    # Managed reads have already authenticated and decrypted the original.
    from .vault import check_import
    check_import(data)
    file_sha256 = hashlib.sha256(data).hexdigest()

    # 1. 尝试按 XPS/OXPS 解析
    try:
        pages_with_parts = load_xps_pages_with_parts(data)
    except UnsupportedFormatError:
        # 2. 非 XPS：走 RAW 打印机指令解析兜底（TSPL/ZPL/EPL/CPCL/ESC-POS/未知 RAW）
        from .raw_parser import parse_raw_bytes, read_tspl_goods

        raw_recs = parse_raw_bytes(
            data,
            source_file=source_name,
            source_path=str(p),
            source_job=job_label,
            file_sha256=file_sha256,
        )
        for rec in raw_recs:
            try:
                read_tspl_goods(rec,enable_ocr=enable_ocr,defer_ocr=defer_ocr)
            except Exception:
                rec.product_issue="位图识别失败，请重试"
            rec.file_sha256 = file_sha256
            rec.source_hash = file_sha256
            if not rec.page_id and rec.page_index > 0:
                rec.page_id = make_page_id(file_sha256, rec.page_index - 1)
            apply_safety_review_policy(rec)
        return raw_recs

    from .image_xps import ImageResources, markup_bytes
    resources = ImageResources(data)
    records: list[WaybillRecord] = []
    for page_num, part_name, xml_bytes in pages_with_parts:
        glyphs = []
        pw = ph = 0
        try:
            glyphs, pw, ph = extract_page_glyphs_and_size(xml_bytes, visible_only=True)
            if glyphs:
                rec = parse_page(
                    glyphs,
                    source_file=source_name,
                    page_num=page_num,
                    source_path=str(p),
                    source_job=job_label,
                    page_width=pw,
                    page_height=ph,
                )
                from .incoming import annotate
                annotate(rec, glyphs)
                rec.parse_method = "xps-text"
                rec.file_sha256 = file_sha256
                rec.source_hash = file_sha256

                # Layer 1 零开销快通道：矢量信息完整时直接跳过任何图片/OCR 检查（0 ms 增量！）
                missing_core = (
                    not rec.tracking_no
                    or rec.carrier in UNCONFIRMED_CARRIERS
                    or not rec.items
                    or (enable_ocr and b"ImageBrush" in markup_bytes(xml_bytes))
                    or (not rec.province and not rec.city)
                )
                if missing_core:
                    from .image_xps import enrich_xps_page_with_roi_ocr, page_needs_ocr_backfill

                    if defer_ocr:
                        # 首轮仅对缺单号页走极速条码兜底；若仍缺商品/省市/单号且含视觉候选则交后台 OCR 流水线
                        if not rec.tracking_no or rec.carrier in UNCONFIRMED_CARRIERS:
                            enrich_xps_page_with_roi_ocr(
                                data,
                                part_name,
                                xml_bytes,
                                rec,
                                glyphs=glyphs,
                                page_width=pw,
                                page_height=ph,
                                file_sha256=file_sha256,
                                resources=resources,
                                enable_ocr=False,
                            )
                        if enable_ocr and page_needs_ocr_backfill(
                            xml_bytes, rec, glyphs=glyphs, page_width=pw, page_height=ph
                        ):
                            setattr(rec, "_needs_ocr_backfill", True)
                    else:
                        enrich_xps_page_with_roi_ocr(
                            data,
                            part_name,
                            xml_bytes,
                            rec,
                            glyphs=glyphs,
                            page_width=pw,
                            page_height=ph,
                            file_sha256=file_sha256,
                            resources=resources,
                            enable_ocr=enable_ocr,
                        )
            else:
                # 整页无文字层：走图片 XPS 兜底（zxing-cpp 条码 + 可选局部 ROI 高速 OCR）
                from .image_xps import fallback_parse_image_xps_page, page_needs_ocr_backfill

                img_rec = fallback_parse_image_xps_page(
                    data,
                    part_name,
                    xml_bytes,
                    source_file=source_name,
                    page_num=page_num,
                    source_path=str(p),
                    source_job=job_label,
                    file_sha256=file_sha256,
                    resources=resources,
                    enable_ocr=(enable_ocr and not defer_ocr),
                )
                if img_rec is not None:
                    rec = img_rec
                else:
                    rec = WaybillRecord(
                        source_file=source_name,
                        source_path=str(p),
                        source_job=job_label,
                        page=page_num,
                        page_index=page_num,
                        carrier="待确认",
                        remark="无文字层且未识别到条码",
                        parse_method="xps-barcode",
                    )
                if defer_ocr and enable_ocr and page_needs_ocr_backfill(
                    xml_bytes, rec, glyphs=(), page_width=pw, page_height=ph
                ):
                    setattr(rec, "_needs_ocr_backfill", True)
        except Exception as exc:  # noqa: BLE001
            rec = WaybillRecord(
                source_file=source_name,
                source_path=str(p),
                source_job=job_label,
                page=page_num,
                page_index=page_num,
                carrier="待确认",
                remark=f"页面解析异常: {exc}",
            )
            rec.add_review_reason(f"页面解析异常: {exc}")

        rec.file_sha256 = file_sha256
        rec.source_hash = file_sha256
        rec.page_id = make_page_id(file_sha256, page_num - 1)
        # Only unparsed native products need the transient rule input. The full
        # review map is always rebuilt from the verified source on request.
        if defer_ocr and glyphs and not rec.items and not getattr(rec,"_needs_ocr_backfill",False):
            try:
                from .page_evidence import native
                rec._native_sheet=native(rec,glyphs,pw,ph)
            except (ValueError,TypeError,AttributeError,ZeroDivisionError):
                pass
        if getattr(rec, "_needs_ocr_backfill", False):
            rec.product_issue = "待补识别"
        elif not rec.items and has_detail_notice(g.text for g in glyphs):
            rec.product_issue = DETAIL_NOTICE
        elif not rec.items and not rec.product_issue:
            if rec.needs_review and not glyphs:
                rec.product_issue = "证据不足，原页无法完整读取"
            else:
                rec.product_issue, rec.product_source = missing_goods_evidence(xml_bytes, glyphs, pw, ph)
        elif rec.items and not rec.product_source:
            rec.product_source = "面单文字"
        from .detail_sheet import read as read_detail
        try:
            recognized=read_detail(rec,data,part_name,xml_bytes,resources,ocr=enable_ocr and not defer_ocr,initial=True)
            if recognized and rec.detail.get("valid") and (rec.detail["role"]=="main" or rec.items):
                rec.__dict__.pop("_needs_ocr_backfill",None)
        except (ValueError,OSError,TypeError,RuntimeError,ET.ParseError):
            rec.detail={}
        apply_safety_review_policy(rec)
        records.append(rec)
    return records


def deduplicate_records(records: Iterable[WaybillRecord]) -> list[WaybillRecord]:
    kept: list[WaybillRecord] = []
    first_by_tracking: dict[str, WaybillRecord] = {}
    dup_counts: dict[str, int] = defaultdict(int)

    for rec in records:
        tn = rec.tracking_no.strip()
        if tn and tn in first_by_tracking:
            dup_counts[tn] += 1
            continue
        if tn:
            first_by_tracking[tn] = rec
        kept.append(rec)

    for tn, extra_count in dup_counts.items():
        rec = first_by_tracking[tn]
        dup_note = f"重复{extra_count}次（共{extra_count + 1}条）"
        rec.remark = f"{rec.remark}; {dup_note}" if rec.remark else dup_note

    for idx, rec in enumerate(kept, start=1):
        rec.seq = idx
    return kept


def parse_paths(paths: Sequence[str | Path]) -> tuple[list[WaybillRecord], list[Path]]:
    files = collect_input_files(paths)
    all_records: list[WaybillRecord] = []
    for f in files:
        all_records.extend(parse_file(f))
    return deduplicate_records(all_records), files
