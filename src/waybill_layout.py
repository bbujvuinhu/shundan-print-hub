"""多平台 × 多快递面单版式边界知识库、安全几何分区（ROI）与极速空白区检测器。

覆盖：
- 主流电商平台：拼多多、抖音电商、淘宝/天猫/菜鸟、京东、快手、小红书、1688
- 主流快递：圆通、中通、韵达、申通、极兔、顺丰、邮政/EMS、京东物流、德邦、菜鸟速递/丹鸟、丰网、百世、众邮
- 主流热敏面单规格：76×130mm 一联单、76×180mm / 100×150mm / 100×180mm 两联单/三联单
- 兼容 MXDC 把 76×130mm（287×491 DIPs）画在 US Letter（816×1056 DIPs）左上角的真实画布偏移！
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Sequence

from PIL import Image

# ---------------------------------------------------------------------------
# 1. 平台识别特征与平台广告/水印/免责语边界表
# ---------------------------------------------------------------------------
PLATFORM_SIGNATURES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("拼多多", ("拼多多", "pinduoduo", "pdd", "多多买菜", "拼多多电子面单")),
    ("抖音电商", ("抖音", "抖店", "字节", "douyin", "抖音电商", "抖音小店")),
    ("淘宝/菜鸟", ("菜鸟", "淘宝", "天猫", "cainiao", "taobao", "tmall", "裹裹", "菜鸟电子面单")),
    ("京东", ("京东物流", "京东快递", "京东商城", "jd.com", "jdl.com", "jdwl.com", "京配", "京东自营")),
    ("快手", ("快手", "快手小店", "kuaishou", "快手电商")),
    ("小红书", ("小红书", "xiaohongshu", "redbook", "小红书电商")),
    ("1688", ("1688", "阿里巴巴", "alibaba", "诚信通", "1688严选")),
)

# 跨平台通用广告水印 / 平台 Logo / 扫码提示 / 免责声明（严禁误判为商品明细）
PLATFORM_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:拼多多|抖音|抖店|快手|小红书|淘宝|天猫|菜鸟|京东|1688)\s*(?:电子面单|官方|商城|小店|电商|快递|物流|裹裹|严选|精选|特卖)?$", re.IGNORECASE),
    re.compile(r"^(?:扫码|微信扫码|支付宝扫码|打开.{0,6}扫一扫).{0,18}(?:查物流|领红包|关注|寄件|下单|验真|查件|签收)?$"),
    re.compile(r"(?:关注公众号|扫码查物流|扫码查件|扫码寄件|极速理赔|运费险|隐私保护|号码保护|安全号|虚拟号码保护)"),
    re.compile(r"^(?:已验视|已安检|已实名|实名已核验|实名认证|核验通过|安检通过|禁止寄递|违禁品|验视人|收寄员)\s*[:：]?.*$"),
    re.compile(r"^(?:签收栏|签收人|收件人签字|本人签收|代签人|客户签收|快件送达|签收时间)\s*[:：]?.*$"),
    re.compile(r"^(?:保价金额|代收金额|代收货款|运费|重量|计费重量|付款方式|月结账号|寄付现结|到付|寄付月结|定时派送)\s*[:：]?.*$"),
    re.compile(r"^(?:标准快递|特快专递|电商标快|特惠件|标快|经济快递|陆运包裹|航空件|冷链|生鲜速配|次日达|隔日达|当日达|极速达|普快|一联单|二联单|三联单)$"),
    re.compile(r"^(?:商家自定义区|自定义区|自定义区域|商品明细区|客户存根|留存联|派件联|存根联|副联)$"),
    re.compile(r"^(?:温馨提示|重要提示|安全提示|注意事项|特别声明|服务承诺|投诉电话|全国统一客服)\s*[:：]?.*$"),
    re.compile(r"^(?:圆通速递|中通快递|韵达快递|申通快递|极兔速递|顺丰速运|中国邮政|邮政快递包裹|EMS|德邦快递|菜鸟速递|丹鸟|丰网速运|百世快递|众邮快递)$", re.IGNORECASE),
    re.compile(r"^(?:YTO|ZTO|YUNDA|STO|J&T|JT|SF|EMS|JD|JDL|DEPPON|CN|DN|BEST|FW)\s*(?:EXPRESS)?$", re.IGNORECASE),
    re.compile(r"^(?:95554|95311|95546|95543|956025|95338|11183|11185|950616|95353|9519666|95320|400[\-\s]?\d{3}[\-\s]?\d{4})$"),
)


def detect_platform(full_text: str) -> str:
    """根据页面文本识别电商平台（拼多多/抖音电商/淘宝/菜鸟/京东/快手/小红书/1688/通用）。"""
    low = (full_text or "").lower()
    if not low:
        return "通用"
    for name, kws in PLATFORM_SIGNATURES:
        for kw in kws:
            if kw.lower() in low:
                return name
    return "通用"


def is_platform_or_carrier_noise(text: str) -> bool:
    """判断一行文本是否为电商平台水印、Logo 标语、验视/签收栏或快递免责语。"""
    s = (text or "").strip()
    if not s:
        return True
    for pat in PLATFORM_NOISE_PATTERNS:
        if pat.search(s):
            return True
    return False


# ---------------------------------------------------------------------------
# 2. 面单规格（76×130 / 76×180 / 100×150 / 100×180）与安全几何分区（ROI）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class NormalizedBox:
    """相对有效面单内容框的归一化矩形 (x0, y0, x1, y1)，范围 0.0~1.0。"""

    x0: float
    y0: float
    x1: float
    y1: float

    def to_pixel_box(self, width: int, height: int) -> tuple[int, int, int, int]:
        lx = max(0, min(width - 1, int(round(self.x0 * width))))
        ty = max(0, min(height - 1, int(round(self.y0 * height))))
        rx = max(lx + 1, min(width, int(round(self.x1 * width))))
        by = max(ty + 1, min(height, int(round(self.y1 * height))))
        return (lx, ty, rx, by)


@dataclass(frozen=True)
class LabelLayoutProfile:
    """面单规格与分区边界模型。"""

    spec_name: str  # "76x130" | "76x180" | "100x150" | "100x180" | "generic"
    ply_kind: str   # "one_ply" | "two_ply" | "three_ply"
    header_dest_roi: NormalizedBox    # 上联大头笔/集包地/三段码与省市标头区（零PII省市提取首选）
    address_hint_roi: NormalizedBox   # 上联收件省市首行区（仅内存提省市即焚，绝不落库）
    custom_product_roi: NormalizedBox # 下联/自定义商品明细区


# 按规格与快递版式微调的 ROI 知识库
LAYOUT_PROFILES: dict[str, LabelLayoutProfile] = {
    "76x130": LabelLayoutProfile(
        spec_name="76x130",
        ply_kind="one_ply",
        header_dest_roi=NormalizedBox(0.0, 0.04, 1.0, 0.44),
        address_hint_roi=NormalizedBox(0.0, 0.28, 1.0, 0.56),
        custom_product_roi=NormalizedBox(0.0, 0.54, 1.0, 0.90),
    ),
    "76x130_bottom_custom": LabelLayoutProfile(
        spec_name="76x130",
        ply_kind="one_ply",
        header_dest_roi=NormalizedBox(0.0, 0.04, 1.0, 0.44),
        address_hint_roi=NormalizedBox(0.0, 0.28, 1.0, 0.58),
        custom_product_roi=NormalizedBox(0.0, 0.58, 1.0, 0.98),
    ),
    "76x180": LabelLayoutProfile(
        spec_name="76x180",
        ply_kind="two_ply",
        header_dest_roi=NormalizedBox(0.0, 0.03, 1.0, 0.36),
        address_hint_roi=NormalizedBox(0.0, 0.24, 1.0, 0.48),
        custom_product_roi=NormalizedBox(0.0, 0.62, 1.0, 0.98),
    ),
    "100x150": LabelLayoutProfile(
        spec_name="100x150",
        ply_kind="two_ply",
        header_dest_roi=NormalizedBox(0.0, 0.03, 1.0, 0.38),
        address_hint_roi=NormalizedBox(0.0, 0.26, 1.0, 0.52),
        custom_product_roi=NormalizedBox(0.0, 0.60, 1.0, 0.98),
    ),
    "100x180": LabelLayoutProfile(
        spec_name="100x180",
        ply_kind="three_ply",
        header_dest_roi=NormalizedBox(0.0, 0.03, 1.0, 0.34),
        address_hint_roi=NormalizedBox(0.0, 0.22, 1.0, 0.46),
        custom_product_roi=NormalizedBox(0.0, 0.64, 1.0, 0.98),
    ),
}


def classify_label_layout(
    content_width: float,
    content_height: float,
    *,
    carrier: str = "",
    platform: str = "",
    has_bottom_barcode: bool = False,
) -> LabelLayoutProfile:
    """根据有效面单宽高比（及快递/平台特征）自动匹配 76×130 / 76×180 / 100×150 / 100×180 分区模型。"""
    w = max(1.0, float(content_width or 0.0))
    h = max(1.0, float(content_height or 0.0))
    ratio = w / h

    # 76×180mm ratio ≈ 0.422
    if ratio < 0.48:
        return LAYOUT_PROFILES["76x180"]
    # 100×150mm ratio ≈ 0.667
    if ratio > 0.63:
        return LAYOUT_PROFILES["100x150"]
    # 100×180mm (ratio ≈ 0.556, height in DIPs ≈ 680) vs 76×130mm (ratio ≈ 0.585, height in DIPs ≈ 491)
    if h >= 620.0 and w >= 330.0:
        return LAYOUT_PROFILES["100x180"]

    # 76×130mm：若底部有横条码（如拼多多圆通/中通一联单），自定义区位于 0.54..0.88；否则延展到底部 0.58..0.98
    if has_bottom_barcode or platform == "拼多多" or carrier in ("圆通", "中通"):
        return LAYOUT_PROFILES["76x130"]
    return LAYOUT_PROFILES["76x130_bottom_custom"]


# ---------------------------------------------------------------------------
# 3. XPS 页面视觉元素快速结构探针（纯 XML 扫描 <0.5ms，绝不误触发 OCR！）
# ---------------------------------------------------------------------------
_VIEWPORT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")
_PATH_COORD_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)")


@dataclass
class XpsImageBox:
    """XPS 页面中一个 ImageBrush 的来源与布局矩形（DIPs 坐标）。"""

    image_source: str
    x: float
    y: float
    w: float
    h: float

    @property
    def area(self) -> float:
        return max(0.0, self.w) * max(0.0, self.h)

    @property
    def aspect(self) -> float:
        return (self.w / self.h) if self.h > 1e-3 else 0.0


@dataclass
class XpsPageVisualHints:
    """XPS 单页的轻量化几何与视觉元素摘要，用于判断是否值得触发局部 ROI OCR。"""

    page_width: float
    page_height: float
    content_x0: float
    content_y0: float
    content_x1: float
    content_y1: float
    image_boxes: list[XpsImageBox]
    full_page_image_sources: list[str]
    custom_area_has_raster: bool
    header_area_has_raster: bool
    custom_area_has_text_paths: bool
    header_area_has_text_paths: bool
    missing_unicode_glyph_count: int
    has_bottom_barcode: bool

    @property
    def content_width(self) -> float:
        return max(1.0, self.content_x1 - self.content_x0)

    @property
    def content_height(self) -> float:
        return max(1.0, self.content_y1 - self.content_y0)

    @property
    def has_any_ocr_candidate_for_product(self) -> bool:
        return bool(
            self.full_page_image_sources
            or self.custom_area_has_raster
            or self.custom_area_has_text_paths
            or self.missing_unicode_glyph_count >= 2
        )

    @property
    def has_any_ocr_candidate_for_region(self) -> bool:
        return bool(
            self.full_page_image_sources
            or self.header_area_has_raster
            or self.header_area_has_text_paths
            or self.missing_unicode_glyph_count >= 2
        )


def _is_small_icon_or_barcode_strip(box: XpsImageBox, content_w: float, content_h: float) -> bool:
    """识别快递面单上的小图标（收/寄圆标、小二维码、快递 Logo）或纯条码扁条。"""
    # 极小图标（如 20×20 收/寄标、49×49 二维码）
    if box.w <= 68.0 and box.h <= 68.0:
        return True
    # 顶部小 Logo（高度 <= 36 DIPs 且靠顶）
    if box.h <= 38.0 and box.w <= content_w * 0.45:
        return True
    # 典型一维条码横条（很宽但很扁，高宽比极小且高 <= 62 DIPs）
    if box.aspect >= 3.2 and box.h < 36.0:
        return True
    return False


def analyze_xps_visual_hints(
    fpage_xml: bytes,
    *,
    glyphs: Sequence[Any] = (),
    page_width: float = 0.0,
    page_height: float = 0.0,
) -> XpsPageVisualHints:
    """快速分析单页 .fpage XML（<0.5ms）：计算有效面单包围盒并判断自定义区/上联区是否存在未读位图、矢量字轮廓或无 UnicodeString 字体。"""
    root = ET.fromstring(fpage_xml)
    pw = page_width
    ph = page_height
    if pw <= 0 or ph <= 0:
        try:
            pw = float(root.attrib.get("Width", "0") or 0)
            ph = float(root.attrib.get("Height", "0") or 0)
        except ValueError:
            pw, ph = 0.0, 0.0

    image_boxes: list[XpsImageBox] = []
    missing_unicode_glyph_count = 0
    complex_path_ys: list[float] = []

    xs: list[float] = [float(g.x) for g in glyphs]
    ys: list[float] = [float(g.y) for g in glyphs]

    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "ImageBrush":
            src = (elem.attrib.get("ImageSource") or "").strip()
            vp = (elem.attrib.get("Viewport") or "").strip()
            if src:
                m = _VIEWPORT_RE.match(vp)
                if m:
                    ix, iy, iw, ih = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
                else:
                    # 无显式 Viewport 时默认整页铺满
                    ix, iy, iw, ih = 0.0, 0.0, pw or 288.0, ph or 491.0
                if iw > 1.0 and ih > 1.0:
                    image_boxes.append(XpsImageBox(src, ix, iy, iw, ih))
                    xs.extend((ix, ix + iw))
                    ys.extend((iy, iy + ih))
        elif tag == "Glyphs":
            # 只有「非空白」或「带多个字形 Indices 但缺 UnicodeString」才算缺 Unicode 映射字体
            u = elem.attrib.get("UnicodeString", "")
            indices = (elem.attrib.get("Indices") or "").strip()
            if not u.strip() and indices:
                # 排除单空格字形（如 u=' ' 且 indices='1' 或无分号单索引）
                if u == "" or (";" in indices and len(indices) >= 6):
                    missing_unicode_glyph_count += 1
        elif tag == "Path":
            # 复杂曲线路径（如文字转曲 Path，通常含大量贝塞尔 C/Q/L 指令，长度 > 260）
            data = elem.attrib.get("Data", "")
            if len(data) >= 260 and ("C" in data or "c" in data or "Q" in data):
                # 取首个坐标估算 y 位置
                mc = _PATH_COORD_RE.search(data)
                if mc:
                    try:
                        py = float(mc.group(2))
                        complex_path_ys.append(py)
                        ys.append(py)
                    except ValueError:
                        pass

    if xs and ys:
        cx0 = max(0.0, min(xs))
        cy0 = max(0.0, min(ys))
        cx1 = max(xs)
        cy1 = max(ys)
        # 修正仅有左侧 OriginX 造成的右边界偏窄
        if (cx1 - cx0) < 220.0 and pw >= 260.0:
            cx1 = min(pw, max(cx1, cx0 + 287.0))
        if (cy1 - cy0) < 300.0 and ph >= 420.0:
            cy1 = min(ph, max(cy1, cy0 + 491.0))
    else:
        cx0, cy0 = 0.0, 0.0
        cx1 = pw if pw > 20.0 else 287.0
        cy1 = ph if ph > 20.0 else 491.0

    cw = max(1.0, cx1 - cx0)
    ch = max(1.0, cy1 - cy0)

    full_page_sources: list[str] = []
    custom_has_raster = False
    header_has_raster = False
    has_bottom_barcode = False

    custom_y_start = cy0 + ch * 0.50
    custom_y_end = cy0 + ch * 0.99
    header_y_end = cy0 + ch * 0.56

    for box in image_boxes:
        rel_w = box.w / cw
        rel_h = box.h / ch
        # 底部横条码检测（如拼多多圆通/中通）
        if box.aspect >= 2.8 and (box.y - cy0) / ch >= 0.78:
            has_bottom_barcode = True

        # 整页或大半页光栅面单图（典型 Win10 整页位图面单）
        if rel_w >= 0.65 and rel_h >= 0.55:
            if box.image_source not in full_page_sources:
                full_page_sources.append(box.image_source)
            custom_has_raster = True
            header_has_raster = True
            continue

        # A Chinese product strip may be just one line high. Exclude the footer.
        if rel_w >= .58 and 20 <= box.h < 36 and .50 <= (box.y-cy0)/max(ch,ph-cy0) < .84:
            custom_has_raster = True
        if _is_small_icon_or_barcode_strip(box, cw, ch):
            continue

        # 局部大块位图覆盖自定义商品区或上联地址区
        box_y0 = box.y
        box_y1 = box.y + box.h
        if box_y1 > custom_y_start and box_y0 < custom_y_end and box.h >= 36.0 and box.w >= cw * 0.30:
            # 排除底部纯条码区（若完全落在底部 0.84 以后且扁宽）
            if not ((box_y0 - cy0) / ch >= 0.84 and box.aspect >= 2.4):
                custom_has_raster = True
        if box_y0 < header_y_end and box.h >= 36.0 and box.w >= cw * 0.30:
            header_has_raster = True

    custom_text_paths = sum(1 for y in complex_path_ys if custom_y_start <= y <= custom_y_end)
    header_text_paths = sum(1 for y in complex_path_ys if y <= header_y_end)

    return XpsPageVisualHints(
        page_width=pw,
        page_height=ph,
        content_x0=cx0,
        content_y0=cy0,
        content_x1=cx1,
        content_y1=cy1,
        image_boxes=image_boxes,
        full_page_image_sources=full_page_sources,
        custom_area_has_raster=custom_has_raster,
        header_area_has_raster=header_has_raster,
        custom_area_has_text_paths=custom_text_paths >= 3,
        header_area_has_text_paths=header_text_paths >= 3,
        missing_unicode_glyph_count=missing_unicode_glyph_count,
        has_bottom_barcode=has_bottom_barcode,
    )


# ---------------------------------------------------------------------------
# 4. 极速非白像素密度检测（< 2ms，零拷贝 C 级直方图跳过纯白空白自定义区）
# ---------------------------------------------------------------------------
def measure_non_white_density(
    pil_img: Image.Image,
    *,
    white_threshold: int = 235,
    inset_ratio: float = 0.05,
) -> tuple[float, int]:
    """极速测算 ROI 内部（裁去外框边线）的非白像素比例与数量（纯 Pillow C 直方图，通常 < 0.6ms）。

    返回 (dark_ratio, dark_pixel_count)。
    """
    w, h = pil_img.size
    if w < 8 or h < 8:
        return 0.0, 0

    mx = int(w * inset_ratio)
    my = int(h * inset_ratio)
    if w - 2 * mx >= 8 and h - 2 * my >= 8:
        inner = pil_img.crop((mx, my, w - mx, h - my))
    else:
        inner = pil_img

    # 大图先做近邻降采样至宽度 <= 360，进一步压低耗时至 < 0.4ms
    iw, ih = inner.size
    if iw > 360:
        scale = 360.0 / iw
        inner = inner.resize((360, max(8, int(ih * scale))), Image.Resampling.NEAREST)

    gray = inner.convert("L")
    hist = gray.histogram()
    total = gray.width * gray.height
    if total <= 0:
        return 0.0, 0
    dark_count = sum(hist[: max(1, min(255, int(white_threshold)))])
    return dark_count / float(total), dark_count


def is_roi_blank_fast(
    pil_img: Image.Image,
    *,
    min_dark_ratio: float = 0.0022,
    min_dark_pixels: int = 36,
    white_threshold: int = 235,
) -> bool:
    """在 < 2ms 内判定裁剪后的自定义区/目标 ROI 是否为空白（仅纯白背景或极细分隔线）。"""
    ratio, count = measure_non_white_density(pil_img, white_threshold=white_threshold)
    return count < min_dark_pixels or ratio < min_dark_ratio
