"""图片/混合 XPS 高速解析与 5 层零减速局部 ROI OCR 补全模块。

分层能力：
1. 条码全角度/多尺度 zxing-cpp 识别 + carriers.select_best_tracking_from_barcodes 严格校验；
2. 纯 XML 视觉探针（<0.5ms）+ 极速非白像素密度检测（<2ms），空白自定义区 0 OCR 浪费；
3. 局部 ROI 裁剪（仅裁自定义商品区 / 上联大头笔省市头区，面积 20%~35%）+ 自适应分辨率重试；
4. 严格零 PII：上联/地址区 OCR 仅在内存中提取安全的 (province, city) 与运单/三段码后立即丢弃原文，
   绝不把收件人姓名、手机号、详细门牌地址写入记录、备注、缓存或日志；
5. 分层离线 OCR 引擎：优先独立 `ocr_pack` RapidOCR 常驻子进程，无增强包时自动兜底 Windows.Media.Ocr。
"""

from __future__ import annotations

import io
import hashlib
import posixpath
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageOps

from .carriers import (
    CarrierRule,
    identify_carrier_and_tracking,
    is_valid_tracking_no,
    select_best_tracking_from_barcodes,
)
from .mdparse import (
    GlyphItem,
    PIECE_ENTRY_RE,
    _group_visual_lines,
    _ITEM_HEADER_PREFIX_RE,
    _is_non_product_line,
    _looks_like_short_code,
    parse_product_items,
    has_product_evidence,
)
from .models import UNCONFIRMED_CARRIERS, ProductItem, WaybillRecord, apply_safety_review_policy
from .ocr_engine import OcrRunResult, OcrTextItem, get_default_ocr_manager, get_ocr_status
from .regions import extract_safe_province_city_from_texts, lookup_city_to_province
from .waybill_layout import (
    NormalizedBox,
    XpsImageBox,
    XpsPageVisualHints,
    analyze_xps_visual_hints,
    classify_label_layout,
    detect_platform,
    is_roi_blank_fast,
)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".wdp", ".hdp"}


def markup_bytes(xml: bytes) -> bytes:
    """A UTF-8 view for markup searches only. Keep the original bytes for print and identity."""
    if b"\x00" not in xml[:8]:
        return xml
    if xml.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-16-be" if xml.startswith(b"\x00") else "utf-16-le"
    return xml.decode(encoding, errors="replace").encode("utf-8")


def has_image_reference(xml: bytes) -> bool:
    markup = markup_bytes(xml)
    return b"ImageBrush" in markup or b"StaticResource" in markup


def is_rapidocr_available() -> bool:
    """检测当前环境是否具备高速 RapidOCR（独立 ocr_pack 增强包或本机 rapidocr-onnxruntime）。"""
    st = get_ocr_status(refresh=False, check_winrt=False)
    return st.engine_id in ("rapidocr_pack", "rapidocr_local")


def is_any_ocr_available(*, check_winrt: bool = True) -> bool:
    """检测当前环境是否具备任一可用离线 OCR（RapidOCR 增强包 / 本机 RapidOCR / Windows 原生 OCR）。"""
    st = get_ocr_status(refresh=False, check_winrt=check_winrt)
    return bool(st.available)


def _resolve_xps_uri(base_part: str, uri: str) -> str:
    clean = uri.split("#", 1)[0].strip()
    if clean.startswith("/"):
        return posixpath.normpath(clean.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_part), clean))


class PageImages(list):
    """Decoded pixels belong to one pass on one page. Never keep the batch."""
    def __init__(self):
        super().__init__()
        self.decoded = {}
        self.overpainted = set()
        self.available = 16 * 1024 * 1024

    def open(self, raw):
        # Keep originals for barcode conflicts. A covered bottom layer is not
        # independent product evidence for the local, cloud or post-print reader.
        if id(raw) in self.overpainted:
            return None, "商品图被遮挡"
        if id(raw) in self.decoded:
            return self.decoded[id(raw)]
        pair = _open_image_safe(raw)
        im = pair[0]
        if im is not None:
            cost = im.width * im.height * (1 if im.mode == "L" else 4)
            if cost <= self.available:
                self.decoded[id(raw)] = pair
                self.available -= cost
        return pair


class ImageResources:
    """Per-source lazy index. Share only inside a parse or its single-file backfill."""
    def __init__(self, data: bytes):
        self.data = data
        self.archive = None
        self.parts = defaultdict(list)

    def read(self, name):
        if self.archive is None:
            stream = io.BytesIO(self.data)
            if not zipfile.is_zipfile(stream):
                return None
            self.archive = zipfile.ZipFile(stream)
            for path in self.archive.namelist():
                if path.endswith("/"):
                    continue
                match = PIECE_ENTRY_RE.match(path)
                key = match.group(1) if match else path
                key = posixpath.normpath(key.lstrip("/")).lower()
                self.parts[key].append((int(match.group(2)) if match else 0, path))
        parts = self.parts.get(name.lower())
        if not parts:
            return None
        if sum(self.archive.getinfo(p).file_size for _,p in parts)>32*1024*1024:
            raise ValueError("页面资源过大，本次未读取")
        return b"".join(self.archive.read(path) for _,path in sorted(parts))


def extract_page_images_with_names(
    xps_bytes: bytes, fpage_part_name: str, fpage_xml: bytes, resources: ImageResources | None = None,
) -> list[tuple[str, bytes]]:
    """Resolve part names and split pieces without opening an archive per page."""
    read_part = (resources or ImageResources(xps_bytes)).read
    from .xps_images import placements, visible_images
    if not has_image_reference(fpage_xml):
        return PageImages()

    def read_dictionary(ref):
        return read_part(_resolve_xps_uri(fpage_part_name, ref))

    # A .rels dependency can be unused or point to a full, uncropped asset.
    # Only follow placements and dictionary references actually painted here.
    windows = defaultdict(list)
    candidate_paths = []
    images = PageImages()
    painted, blocked = set(), set()
    windows_by_source = placements(fpage_xml, read_dictionary, overpainted=painted)
    for (ref, source), parts in windows_by_source.items():
        owner = _resolve_xps_uri(fpage_part_name, ref) if ref else fpage_part_name
        resolved = _resolve_xps_uri(owner, source)
        if posixpath.splitext(resolved)[1].lower() in _IMAGE_EXTS:
            windows[resolved.lower()].extend(parts)
            candidate_paths.append(resolved)
            if (ref, source) in painted:
                blocked.add(resolved.lower())

    seen: set[str] = set()
    for cp in candidate_paths:
        key = cp.lower()
        if key in seen:
            continue
        seen.add(key)
        raw = read_part(cp)
        if raw:
            for part in visible_images(raw, windows.get(key)):
                images.append((cp, part))
                if key in blocked:
                    images.overpainted.add(id(part))
    return images


def extract_page_images(xps_bytes: bytes, fpage_part_name: str, fpage_xml: bytes) -> list[bytes]:
    """向后兼容：返回指定页面引用的图片字节列表。"""
    return [raw for _, raw in extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml)]


def _open_image_safe(img_bytes: bytes) -> tuple[Image.Image | None, str]:
    try:
        pil = Image.open(io.BytesIO(img_bytes))
        if pil.width*pil.height > 16_000_000 or max(pil.size)>10000:
            return None, "位图尺寸超限，需核原件"
        pil.load()
        if "A" in pil.getbands() or "transparency" in pil.info:
            # Decode the pixels that survive printing on white label stock.
            layer = pil.convert("RGBA")
            pil = Image.new("RGB", layer.size, "white")
            pil.paste(layer, mask=layer.getchannel("A"))
        elif pil.mode not in ("L", "RGB"):
            pil = pil.convert("RGB")
        return pil, ""
    except Exception as exc:
        return None, str(exc)


def decode_barcodes_from_image_bytes(img_bytes: bytes, *, decoded=None,
                                     failures: list[str] | None = None) -> list[tuple[str, str]]:
    """使用 zxing-cpp 从图片字节中识别全部角度/尺度的一维码与二维码，返回 [(text, format_name), ...]。"""
    try:
        import zxingcpp
    except ImportError:
        if failures is not None:
            failures.append("decoder")
        return []

    pil = decoded if decoded is not None else _open_image_safe(img_bytes)[0]
    if pil is None:
        if failures is not None:
            failures.append("image")
        return []

    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    known = []

    def scan(var):
        try:
            results = zxingcpp.read_barcodes(var)
        except Exception:
            if failures is not None:
                failures.append("variant")
            return
        for r in results:
            txt = (r.text or "").strip()
            pair = (txt, str(r.format))
            if txt and pair not in seen:
                seen.add(pair)
                found.append(pair)
                if var is pil and str(r.format).replace(" ", "") == "Code128" and hasattr(r, "position"):
                    p = r.position
                    corners = (p.top_left, p.top_right, p.bottom_left, p.bottom_right)
                    xs, ys = zip(*((point.x, point.y) for point in corners))
                    known.append((min(xs), min(ys), max(xs), max(ys)))

    # Inspect other suspicious regions even if one clear code was found.
    # Only rotate the entire image if both the native and strip passes miss.
    scan(pil)
    if min(pil.size) < 500 and max(pil.size) < 4200:
        scan(pil.resize((pil.width * 2, pil.height * 2), Image.Resampling.NEAREST))
    from .barcode_strips import recover
    try:
        for number in recover(pil, zxingcpp, known):
            pair = (number, "Code 128")
            if pair not in seen:
                found.append(pair)
    except (OSError, ValueError, RuntimeError):
        if failures is not None:
            failures.append("strip")
    if not found:
        scan(pil.transpose(Image.Transpose.ROTATE_90))
    if not found:
        scan(pil.transpose(Image.Transpose.ROTATE_270))
    return found


# ---------------------------------------------------------------------------
# ROI 裁剪与自适应分辨率高速 OCR 辅助函数
# ---------------------------------------------------------------------------
def _ocr_items_to_lines(items: Sequence[OcrTextItem]) -> list[str]:
    """按视觉行聚合 OCR 文本框，返回从上到下、从左到右拼接的行文本列表。"""
    if not items:
        return []
    glyphs = [
        (i, GlyphItem(text=it.text, x=it.x, y=it.y, font_size=max(8.0, it.height), raw_text=it.text))
        for i, it in enumerate(items)
        if (it.text or "").strip()
    ]
    if not glyphs:
        return []
    heights = sorted(g.font_size for _, g in glyphs)
    med_h = heights[len(heights) // 2] if heights else 14.0
    tol = max(6.0, min(22.0, med_h * 0.55))
    lines = _group_visual_lines(glyphs, y_tolerance=tol)
    out: list[str] = []
    for _, line_items in lines:
        txt = " ".join(g.text.strip() for _, g in line_items if g.text.strip()).strip()
        if txt:
            out.append(txt)
    return out


def _rulings_only(image):
    """A thin full-width line can alias into a non-blank thumbnail."""
    from PIL import ImageChops
    w, h = image.size
    if w < 220 or h < 100:
        return False
    # Exclude less of the frame than the usual blank check. Prove that each
    # interior pixel is identical to its row's value, even for sparse strokes.
    margin = w // 25
    body = image.crop((margin, 0, w-margin, h)).convert("L")
    rows = body.resize((1, h), Image.Resampling.BOX)
    if rows.histogram()[255] < .98*h:
        return False
    return ImageChops.difference(body, rows.resize(body.size, Image.Resampling.NEAREST)).getbbox() is None


def _run_adaptive_roi_ocr(
    roi_img: Image.Image,
    *,
    fast_max_side: int = 800,
    retry_max_side: int = 1280,
) -> OcrRunResult:
    """局部 ROI 自适应分辨率高速识别：先高速轻量推理，仅当结果为空或低置信度时升采样重试一次。"""
    mgr = get_default_ocr_manager()
    if is_roi_blank_fast(roi_img) or _rulings_only(roi_img):
        mgr.record_blank_skip()
        return OcrRunResult(ok=True, items=[], width=roi_img.width, height=roi_img.height, engine_id="blank-skip")

    if max(roi_img.size) < 420:
        roi_img = roi_img.resize(tuple(v*2 for v in roi_img.size), Image.Resampling.LANCZOS)
    res = mgr.recognize_pil(roi_img, use_cls=True, max_side_len=fast_max_side)
    if not res.ok:
        return res

    # 自适应重试：非空白 ROI 若首次识别为空或平均置信度极低，局部升采样 + 对比度增强再试一次
    if not res.items or res.avg_score < 0.83:
        enlarged = roi_img.convert("RGB")
        if max(enlarged.width, enlarged.height) < retry_max_side:
            scale = min(1.6, float(retry_max_side) / float(max(1, max(enlarged.width, enlarged.height))))
            if scale > 1.15:
                enlarged = enlarged.resize(
                    (max(1, int(enlarged.width * scale)), max(1, int(enlarged.height * scale))),
                    Image.Resampling.BICUBIC,
                )
        enlarged = ImageOps.autocontrast(enlarged, cutoff=1)
        res2 = mgr.recognize_pil(enlarged, use_cls=True, max_side_len=retry_max_side)
        if res2.ok and (len(res2.items) > len(res.items) or res2.avg_score > res.avg_score):
            res2.enhanced = True
            return res2
    return res


def confirm_size_strip(image,result):
    """One bounded retry. Require the same printed codes, sizes, counts and grand total."""
    if (result.engine_id!="rapidocr_pack" or not result.items or max(image.size)>800 or
            image.height>image.width*.5 or not .90<=min(b.score for b in result.items)<.95):
        return result,0
    from .size_lines import block
    before=block(_ocr_items_to_lines(result.items))
    if not before or not before.items:return result,0
    scale=1.65
    enlarged=image.resize(tuple(round(v*scale) for v in image.size),Image.Resampling.LANCZOS)
    after=get_default_ocr_manager().recognize_pil(enlarged,use_cls=True,max_side_len=1340,
                                                  allow_winrt_fallback=False,verbatim=True)
    if after.ok and after.items and all(.95<=b.score<=1 for b in after.items):
        again=block(_ocr_items_to_lines(after.items))
        if again and again.items==before.items:
            # Preserve original coordinate space. This retry is local-only.
            words=[OcrTextItem(b.text,b.x/scale,b.y/scale,b.width/scale,b.height/scale,b.score)
                   for b in after.items]
            checked=OcrRunResult(True,words,*image.size,engine_id=after.engine_id)
            checked.enhanced=True
            return checked,1
    return result,1


def _crop_normalized(pil_img: Image.Image, box: NormalizedBox) -> Image.Image:
    px_box = box.to_pixel_box(pil_img.width, pil_img.height)
    return pil_img.crop(px_box)


def _find_matching_image_pil(
    fpage_part_name: str,
    named_images: Sequence[tuple[str, bytes]],
    source_uri: str,
) -> Image.Image | None:
    target = _resolve_xps_uri(fpage_part_name, source_uri).lower()
    for part_path, raw_bytes in named_images:
        if posixpath.normpath(part_path.lstrip("/")).lower() == target:
            pil, _ = getattr(named_images, "open", _open_image_safe)(raw_bytes)
            return pil
    return None


def _upper_strips(hints):
    """部分模板把商品条上移。只尝试较宽的独立位图，结果另需明确数量或编码。"""
    return [box for box in hints.image_boxes if box.w >= hints.content_width*.58
            and 20 <= box.h < hints.content_height*.35
            and box.y+box.h <= hints.content_y0+hints.content_height*.50
            and box.y >= hints.page_height*.10][:2]


def _select_zone_rasters(
    fpage_part_name: str,
    named_images: Sequence[tuple[str, bytes]],
    hints: XpsPageVisualHints,
    *,
    zone: str,  # "product" | "header"
) -> tuple[Image.Image | None, list[Image.Image]]:
    """返回 (full_page_pil_or_None, localized_zone_pils)。"""
    # 优先整页光栅图（Win10 整页位图面单）
    for src_uri in hints.full_page_image_sources:
        pil = _find_matching_image_pil(fpage_part_name, named_images, src_uri)
        if pil is not None:
            return pil, []

    # 否则找落在对应几何区域的局部大块位图（混合面单：矢量运单号 + 位图商品区 / 位图省市大头笔区）
    cw = hints.content_width
    ch = hints.content_height
    cy0 = hints.content_y0
    zone_y0 = cy0 + (ch * 0.50 if zone == "product" else 0.0)
    zone_y1 = cy0 + (ch * 0.99 if zone == "product" else ch * 0.58)

    local_boxes: list[XpsImageBox] = []
    for box in hints.image_boxes:
        if box.w <= 68.0 and box.h <= 68.0:
            continue
        narrow = zone == "product" and box.w >= cw*.58 and 20 <= box.h < 36
        if box.aspect >= 3.2 and box.h < 36.0 and not narrow:
            continue
        if zone == "product" and (box.y - cy0) / (max(ch,hints.page_height-cy0) if narrow else ch) >= 0.84 and box.aspect >= 2.4:
            continue
        by0, by1 = box.y, box.y + box.h
        if by1 > zone_y0 and by0 < zone_y1 and (narrow or box.h >= 34.0) and box.w >= cw * 0.25:
            local_boxes.append(box)

    local_boxes.sort(key=lambda b: (b.y, b.x))
    local_pils: list[Image.Image] = []
    for b in local_boxes:
        pil = _find_matching_image_pil(fpage_part_name, named_images, b.image_source)
        if pil is not None:
            local_pils.append(pil)
    return None, local_pils


def _render_xps_page_for_ocr(source_path: str, page_index_1based: int, *, dpi: int = 180) -> Image.Image | None:
    """仅当页面含矢量文字转曲 <Path> 或无 UnicodeString 字体且无嵌入式光栅图时，借助常驻 WPF 渲染单页。"""
    if not source_path or not Path(source_path).is_file():
        return None
    try:
        from .preview_worker import get_default_preview_worker

        worker = get_default_preview_worker()
        res = worker.render_file_page(
            Path(source_path),
            int(page_index_1based),
            dpi=int(dpi),
            # Retain native label resolution even when the canvas is US Letter.
            max_width=1600,
            max_dim=2200,
            trim_margins=True,
            use_cache=True,
        )
        if res.ok and res.png_bytes:
            pil, _ = _open_image_safe(res.png_bytes)
            if pil is not None and min(pil.size)>300:
                # A 1 px grey page border can defeat whitespace removal. Trim only
                # large white margins of an otherwise intact, portrait label.
                ink=pil.convert("L").point(lambda p:255 if p<235 else 0)
                box=ink.crop((2,2,pil.width-2,pil.height-2)).getbbox()
                if box:
                    l,t,r,b=(v+2 for v in box)
                    if r-l>=240 and b-t>=320 and r-l<pil.width*.68 and b-t<pil.height*.72 and .4<(r-l)/(b-t)<.92:
                        pil=pil.crop((max(0,l-12),max(0,t-12),min(pil.width,r+12),min(pil.height,b+12)))
            return pil
    except Exception:
        return None
    return None


def _extract_three_seg_from_ocr_lines(lines: Sequence[str], tracking_no: str, rule: CarrierRule | None) -> str:
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if rule and rule.three_seg_patterns:
            for pat in rule.three_seg_patterns:
                if pat.match(s):
                    return s
        if _looks_like_short_code(s, tracking_no):
            return s
    return ""


# ---------------------------------------------------------------------------
# Layer 2 极速判断：本页是否需要 OCR 补全（纯 XML <0.4ms，正常矢量单 & 空白自定义区直接 False）
# ---------------------------------------------------------------------------
def page_needs_ocr_backfill(
    fpage_xml: bytes,
    record: WaybillRecord,
    *,
    glyphs: Sequence[GlyphItem] = (),
    page_width: float = 0.0,
    page_height: float = 0.0,
) -> bool:
    """<0.5ms 判断单页是否确实缺失核心业务字段且页面存在可 OCR 的视觉候选（位图/文字路径/缺Unicode字体）。"""
    need_tracking = not (record.tracking_no or "").strip()
    need_carrier = (record.carrier or "").strip() in UNCONFIRMED_CARRIERS
    need_product = not record.items
    need_region = not (record.province or "").strip() and not (record.city or "").strip()

    # No visual candidate in a plain text page. Also keep the XML path
    # for encodings with interleaved NULs and for incomplete font maps.
    if not any(marker in fpage_xml for marker in (b"ImageBrush", b"Path", b"Indices", b"\x00")):
        return False

    # Layer 1 零开销快通道：矢量信息完整时直接 False
    if record.manual_verified or record.is_archived_reloaded or record.batch_state != "pending":
        return False

    try:
        hints = analyze_xps_visual_hints(
            fpage_xml, glyphs=glyphs, page_width=page_width, page_height=page_height
        )
    except Exception:
        return False

    if (hints.has_any_ocr_candidate_for_product or (need_product and _upper_strips(hints))) and not record.erp_product:
        return True
    if need_region and hints.has_any_ocr_candidate_for_region:
        return True
    if (need_tracking or need_carrier) and (hints.image_boxes or hints.has_any_ocr_candidate_for_region):
        return True
    return False


# ---------------------------------------------------------------------------
# Layer 3+4 局部 ROI OCR 精准补全（零 PII，带缓存，不污染正常矢量单备注）
# ---------------------------------------------------------------------------
def _product_box(full, profile):
    """Find the horizontal rule above the label's expected product block."""
    box = profile.custom_product_roi
    # Scan just a narrow band. A dark full-width rule is a much better boundary
    # than the nominal layout on resized or slightly shifted labels.
    lo = max(.45, box.y0 - .11)
    band = NormalizedBox(.04, lo, .96, box.y0).to_pixel_box(*full.size)
    strip = full.crop(band).convert("L")
    levels = strip.resize((1, strip.height), Image.Resampling.BOX).tobytes()
    rule = next((i for i in reversed(range(len(levels))) if levels[i] < 80), None)
    top = (band[1]+rule+1)/full.height if rule is not None else max(.45, box.y0-.07)
    return NormalizedBox(box.x0, min(top, box.y0), box.x1, box.y1)


def product_lines(lines, record, *, exact=True):
    from .mdparse import printed_count, clean_detail_lines
    from .label_rows import FOOTER, join_fields
    lines = [line for line in join_fields(clean_detail_lines(lines)) if not FOOTER.search(line)]
    from .product_evidence import count_marker
    if exact and (caption:=printed_count(lines,record)):
        return [caption], ""
    if any(count_marker(line) for line in lines):
        return [], ""
    parsed_items, parsed_rem = parse_product_items(
        lines, tracking_no=record.tracking_no, three_seg_code=record.three_seg_code,
        recipient=record.recipient, address=record.address, privacy_phone=record.privacy_phone)
    # 图片广告和错位地址缺乏可靠商品证据，转待核而不冒充商品。
    # The parser strips 品名： before returning ProductItem.text.
    # Preserve the name even without a count, but never infer a count.
    labels = {_ITEM_HEADER_PREFIX_RE.sub("",s).strip() for s in lines if _ITEM_HEADER_PREFIX_RE.match(s)}
    parsed_items = [i for i in parsed_items
                    if i.quantity is not None or i.sku or has_product_evidence(i.text)
                    or has_product_evidence(i.name)
                    or (i.text in labels and re.fullmatch(r"[\u4e00-\u9fffA-Za-z ]{2,32}",i.name)
                        and not _is_non_product_line(i.name,recipient=record.recipient,address=record.address))]
    return parsed_items, parsed_rem


def enrich_xps_page_with_roi_ocr(
    xps_bytes: bytes,
    fpage_part_name: str,
    fpage_xml: bytes,
    record: WaybillRecord,
    *,
    glyphs: Sequence[GlyphItem] = (),
    page_width: float = 0.0,
    page_height: float = 0.0,
    file_sha256: str = "",
    enable_ocr: bool = True,
    rules: Sequence[CarrierRule] | None = None,
    resources: ImageResources | None = None,
    image_parts: list[tuple[str,bytes]] | None = None,
    header_only: bool = False,
    local_summary=None,
) -> bool:
    """对存在缺失字段（商品 / 省市 / 运单号 / 快递）且含视觉候选的 XPS 页面执行局部 ROI OCR 补全。

    严格零 PII：
    - 上联/地址区 OCR 仅在内存中提取安全的 (province, city) 与快递/运单/三段码，随后立即丢弃原文；
    - 绝不向 record.address / record.recipient / record.privacy_phone / record.remark 写入任何原始 OCR 地址或姓名电话；
    - 返回 True 表示本次至少补全了一个字段。
    """
    need_tracking = not (record.tracking_no or "").strip()
    need_carrier = (record.carrier or "").strip() in UNCONFIRMED_CARRIERS
    need_product = not record.items
    need_region = not (record.province or "").strip() and not (record.city or "").strip()

    if record.manual_verified or record.is_archived_reloaded or record.batch_state != "pending":
        return False

    try:
        hints = analyze_xps_visual_hints(
            fpage_xml, glyphs=glyphs, page_width=page_width, page_height=page_height
        )
    except Exception:
        return False

    can_barcode = bool(hints.image_boxes) and (need_tracking or need_carrier)
    need_product = not record.erp_product and (hints.has_any_ocr_candidate_for_product or (need_product and bool(_upper_strips(hints))))
    can_product_ocr = enable_ocr and need_product and not header_only
    can_region_ocr = enable_ocr and (need_region or need_tracking or need_carrier) and hints.has_any_ocr_candidate_for_region

    if not (can_barcode or can_product_ocr or can_region_ocr):
        return False

    changed = False
    named_images = image_parts
    if named_images is None:
        named_images = extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml, resources) if hints.image_boxes else []
    ocr_used = False

    # Step A: 若缺单号或快递未确认，优先高速条码识别（带 sha 缓存，无需启动 OCR）
    if can_barcode and named_images:
        from .label_decision import linear_numbers
        digest = file_sha256 or record.file_sha256
        bc_cache_key = (digest, int(record.page_index or record.page or 1), "barcode_full") if digest else None
        mgr_bc = get_default_ocr_manager()
        cached_bc = mgr_bc.cache_get(bc_cache_key) if bc_cache_key else None
        if isinstance(cached_bc, dict):
            pairs = list(zip(cached_bc["texts"], cached_bc["formats"]))
        else:
            failures: list[str] = []
            pairs = [pair for _, raw in named_images
                     for pair in decode_barcodes_from_image_bytes(raw, failures=failures)]
            if bc_cache_key and not failures:
                mgr_bc.cache_put(bc_cache_key, {"texts": [v for v, _ in pairs], "formats": [f for _, f in pairs],
                                               "single_complete": len(named_images) == 1})
        barcode_texts = linear_numbers(pairs, rules)
        if barcode_texts:
            _bc_rule, bc_tn, bc_carrier = select_best_tracking_from_barcodes(barcode_texts, rules=rules)
            if bc_tn and need_tracking:
                record.tracking_no = bc_tn
                need_tracking = False
                changed = True
            if bc_carrier not in UNCONFIRMED_CARRIERS and need_carrier:
                record.carrier = bc_carrier
                need_carrier = False
                changed = True

    if not enable_ocr or not (need_product or need_region or need_tracking or need_carrier):
        if changed:
            record.review_reasons = [
                r for r in record.review_reasons
                if not ((r == "缺失运单号" and record.tracking_no) or (r == "快递待确认/未知" and record.carrier not in UNCONFIRMED_CARRIERS))
            ]
        return changed

    mgr = get_default_ocr_manager()
    sha_key = (file_sha256 or record.file_sha256 or "").strip()
    page_idx = int(record.page_index or record.page or 1)
    platform = detect_platform(" ".join(g.text for g in glyphs))
    layout = classify_label_layout(
        hints.content_width,
        hints.content_height,
        carrier=record.carrier,
        platform=platform,
        has_bottom_barcode=hints.has_bottom_barcode,
    )

    # The file hash covers embedded image bytes. Include actual crop geometry,
    # engine revision, page, native field context and parser policy as well.
    revision = mgr.cache_identity()
    policy = hashlib.sha256(repr(("roi13",layout,hints.image_boxes,revision,rules,
                                  record.tracking_no,record.three_seg_code,record.shop_platform,
                                  record.shop_name,record.recipient,record.privacy_phone,record.address,
                                  need_region,need_tracking,need_carrier)).encode()).hexdigest()
    rendered_wpf_pil: Image.Image | None = None

    def _get_wpf_render() -> Image.Image | None:
        nonlocal rendered_wpf_pil
        if rendered_wpf_pil is None and record.source_path:
            rendered_wpf_pil = _render_xps_page_for_ocr(record.source_path, page_idx, dpi=180)
        return rendered_wpf_pil

    # Step B: 上联大头笔/省市头区 ROI（严格零 PII，仅提安全省/市 + 可选缺快递/单号/三段码，原文即焚！）
    if (need_region or need_tracking or need_carrier) and hints.has_any_ocr_candidate_for_region:
        cache_key = (sha_key, page_idx, ("header" if header_only else "region")+policy) if sha_key else None
        cached_reg = mgr.cache_get(cache_key) if cache_key else None
        if isinstance(cached_reg, dict):
            if need_region and (cached_reg.get("province") or cached_reg.get("city")):
                record.province = cached_reg.get("province", "") or record.province
                record.city = cached_reg.get("city", "") or record.city
                changed = True
            if need_carrier and cached_reg.get("carrier") and cached_reg["carrier"] not in UNCONFIRMED_CARRIERS:
                record.carrier = cached_reg["carrier"]
                changed = True
            if need_tracking and cached_reg.get("tracking_no") and is_valid_tracking_no(cached_reg["tracking_no"], rules=rules):
                record.tracking_no = cached_reg["tracking_no"]
                changed = True
            if not record.three_seg_code and cached_reg.get("three_seg_code"):
                record.three_seg_code = cached_reg["three_seg_code"]
                changed = True
        else:
            full_pil, local_pils = _select_zone_rasters(fpage_part_name, named_images, hints, zone="header")
            if full_pil is None and not local_pils and (hints.header_area_has_text_paths or hints.missing_unicode_glyph_count >= 2):
                full_pil = _get_wpf_render()

            region_crops: list[Image.Image] = []
            if full_pil is not None:
                region_crops.append(_crop_normalized(full_pil, layout.header_dest_roi))
                region_crops.append(_crop_normalized(full_pil, layout.address_hint_roi))
            elif local_pils:
                region_crops.extend(local_pils)

            safe_prov, safe_city = "", ""
            found_carrier, found_tn, found_3seg = "", "", ""
            for crop_idx, crop_im in enumerate(region_crops):
                res = _run_adaptive_roi_ocr(crop_im, fast_max_side=760, retry_max_side=1200)
                if res.engine_id not in ("none", "blank-skip"):
                    ocr_used = True
                if not res.ok or not res.items:
                    continue
                # A provisional number is never taken from a weak or ambiguous OCR crop.
                if header_only:
                    strong = [item for item in res.items if item.score >= .94]
                    numbers = {identify_carrier_and_tracking(item.text, rules=rules)[1] for item in strong}
                    numbers.discard("")
                    if len(numbers) != 1:
                        continue
                    ocr_lines = _ocr_items_to_lines(strong)
                else:
                    ocr_lines = _ocr_items_to_lines(res.items)
                try:
                    if not (safe_prov and safe_city):
                        p_ext, c_ext = extract_safe_province_city_from_texts(ocr_lines)
                        if p_ext and not safe_prov:
                            safe_prov = p_ext
                        if c_ext and not safe_city:
                            safe_city = c_ext
                    if (need_tracking or need_carrier) and (not found_tn or not found_carrier):
                        r_hit, tn_hit, c_hit = identify_carrier_and_tracking("\n".join(ocr_lines), rules=rules)
                        if tn_hit and is_valid_tracking_no(tn_hit, rules=rules) and not found_tn:
                            found_tn = tn_hit
                        if c_hit not in UNCONFIRMED_CARRIERS and not found_carrier:
                            found_carrier = c_hit
                        if not found_3seg and not record.three_seg_code:
                            found_3seg = _extract_three_seg_from_ocr_lines(ocr_lines, found_tn or record.tracking_no, r_hit)
                    elif not found_3seg and not record.three_seg_code and crop_idx == 0:
                        found_3seg = _extract_three_seg_from_ocr_lines(ocr_lines, record.tracking_no, None)
                finally:
                    # 严格零 PII：内存提取完毕立即销毁原始 OCR 行列表与文本框
                    ocr_lines.clear()
                    res.items.clear()

                # 若已补齐省市且不再缺单号/快递，立即提前结束（省去第二块 ROI OCR！）
                if header_only and found_tn:
                    break
                if (safe_prov or safe_city) and not (need_tracking and not found_tn) and not (need_carrier and not found_carrier):
                    break

            if safe_city and not safe_prov:
                rp, rc = lookup_city_to_province(safe_city)
                if rp:
                    safe_prov = rp
                    safe_city = rc or safe_city

            if safe_prov and not record.province:
                record.province = safe_prov
                changed = True
            if safe_city and not record.city:
                record.city = safe_city
                changed = True
            if found_tn and need_tracking:
                record.tracking_no = found_tn
                changed = True
            if found_carrier and need_carrier:
                record.carrier = found_carrier
                changed = True
            if found_3seg and not record.three_seg_code:
                record.three_seg_code = found_3seg
                changed = True

            if cache_key and ocr_used and any((safe_prov,safe_city,found_carrier,found_tn,found_3seg)):
                # 缓存仅存安全字段，绝不存任何收件人/电话/门牌原文
                mgr.cache_put(
                    cache_key,
                    {
                        "province": safe_prov,
                        "city": safe_city,
                        "carrier": found_carrier,
                        "tracking_no": found_tn,
                        "three_seg_code": found_3seg,
                    },
                )

    # Step C: 按图像证据补全，不能把失败、空图、过滤结果当作成功缓存。
    strip = None
    if can_product_ocr:
        key = (sha_key, page_idx, "product"+policy) if sha_key else None
        cached = mgr.cache_get(key) if key else None
        if cached:
            parsed_items = [ProductItem.from_dict(d) for d in cached["items"]]
            parsed_rem = cached["order_remark"]
            counts = cached.get("counts", [])
        else:
            full, local = _select_zone_rasters(fpage_part_name, named_images, hints, zone="product")
            if full is None and not local and (hints.custom_area_has_text_paths or hints.missing_unicode_glyph_count >= 2):
                full = _get_wpf_render()
            if full is not None:
                region = _product_box(full, layout)
                top = region.to_pixel_box(*full.size)[1]
                crops = [_crop_normalized(full, region)]
            else:
                crops = local
            lines = []
            failures = 0
            uncertain = False
            # WinRT provides a placeholder confidence; it may drop SKU punctuation.
            # Keep it available for region hints but never use it for product writes.
            fallback = False
            for crop in crops:
                # Keep thin strokes at native scale on common 800–1000px labels.
                side = 1024 if full is not None else 820
                res = _run_adaptive_roi_ocr(crop, fast_max_side=side, retry_max_side=1280)
                if res.engine_id=="windows_ocr":
                    fallback=True
                    break
                failures += int(not res.ok)
                if res.ok and res.items and len(crops)==1 and full is None:
                    res,_=confirm_size_strip(crop,res)
                if res.ok and res.items:
                    if full is None and len(crops) == 1 and len(named_images) == 1:
                        strip = crop, res
                    boxes = res.items
                    if full is not None:
                        boxes = [b for b in boxes if top+b.y < .875*full.height]
                        # Only clear merchandise signals can cross the nominal boundary.
                        from .label_rows import upper_signal
                        cutoff = layout.custom_product_roi.y0*full.height-top
                        above = [b for b in boxes if b.y+b.height/2 < cutoff]
                        upper = [line for line in _ocr_items_to_lines(above) if upper_signal(line)]
                        lines.extend(upper)
                        uncertain |= bool(upper) and any(b.score < .84 for b in above)
                        boxes = [b for b in boxes if b.y+b.height/2 >= cutoff]
                    lines.extend(_ocr_items_to_lines(boxes))
                    uncertain |= any(i.score < .84 for i in boxes)
                    if len(crops)==1 and full is None and sha_key and not record.items:
                        from .goods_review import remember_caption
                        remember_caption(record,crop,res,sha_key,page_idx,policy)
            if not fallback and full is None and not lines and not record.items:
                for box in _upper_strips(hints):
                    raster = _find_matching_image_pil(fpage_part_name, named_images, box.image_source)
                    if raster is None:
                        continue
                    result = _run_adaptive_roi_ocr(raster)
                    if result.engine_id=="windows_ocr":
                        fallback=True
                        break
                    failures += int(not result.ok)
                    if result.ok:
                        if len(named_images) == 1:
                            strip = raster, result
                        for line in _ocr_items_to_lines(result.items):
                            parts, _ = parse_product_items([line],tracking_no=record.tracking_no)
                            if any(i.name and (i.quantity or i.sku) for i in parts):
                                lines.append(line)
            # 上移商品区只接受带有明确商品信号的行。绝不回填收寄原文。
            if not fallback and not lines and full is not None and not failures:
                upper = _crop_normalized(full, NormalizedBox(0., .40, 1., .63))
                extra = _run_adaptive_roi_ocr(upper)
                failures += int(not extra.ok)
                fallback=extra.engine_id=="windows_ocr"
                if extra.ok and not fallback:
                    lines.extend(line for line in _ocr_items_to_lines(extra.items) if has_product_evidence(line))
            from .size_lines import block
            from .mdparse import clean_detail_lines, has_detail_notice, DETAIL_NOTICE
            separate = has_detail_notice(lines)
            if separate:
                lines = clean_detail_lines(lines, confirmed=True)
            sized = block(lines,(record.recipient,record.address,record.privacy_phone,record.tracking_no))
            precise=bool(len(crops)==1 and res.items and len(res.items)==1 and res.items[0].score>=.98
                         and lines==[res.items[0].text] and full is None)
            from .product_evidence import count_marker
            if (full is not None and len(named_images)==len(hints.image_boxes)==1
                    and hints.full_page_image_sources and not glyphs and not separate
                    and not fallback and not failures and len(lines)==1 and count_marker(lines[0])
                    and len(res.items)==1 and res.items[0].text.strip()==lines[0]):
                # Convert the OCR box back to page coordinates. No upper-strip fallback,
                # clipped line, footer, ambiguous multi-box output or low-confidence count.
                b=res.items[0]
                precise=(.98<=b.score<=1 and 0<b.y<b.y+b.height<crop.height
                         and .54*full.height<=top+b.y<top+b.y+b.height<=.84*full.height)
            parsed_items, parsed_rem = product_lines(lines, record,exact=precise)
            if (precise and not parsed_items and not parsed_rem and not sized and not separate
                    and not fallback and not uncertain and not failures and strip
                    and lines[0].startswith(("内装", "物品"))):
                from .xps_profile import contents_row
                content = contents_row(strip, hints, glyphs, record)
                if content is not None:
                    parsed_items = [content]
            if sized and (sized.reason or len(crops)!=1 or not res.items or any(i.score<.95 for i in res.items)):
                parsed_items=[]
                record.product_issue=sized.reason or "跨行证据不足，需核对原件"
                uncertain=True
            if uncertain and not (sized and sized.reason):
                record.product_issue = "图片文字置信度低，请核对原件"
            if fallback:
                parsed_items, parsed_rem = [], ""
            if failures:
                # A partial/failed page must not replace prior evidence.
                parsed_items, parsed_rem = [], ""
            from .product_evidence import totals
            counts = totals(lines)
            if (local_summary is not None and not parsed_items and not parsed_rem and not sized
                    and not separate and not failures and not fallback and not uncertain
                    and full is not None and len(named_images)==len(hints.image_boxes)==1
                    and hints.full_page_image_sources and not glyphs and not record.product_issue
                    and res.items and any(re.search("合计|总计|共计",b.text) for b in res.items)):
                # Only this decode can consume the actual unfiltered crop and its bounds.
                local_summary.append((region.to_pixel_box(*full.size), res))
            if key and parsed_items and not failures and not uncertain:
                mgr.cache_put(key, {"items": [i.to_dict() for i in parsed_items],
                                    "order_remark": parsed_rem, "counts": counts})
            if fallback:
                record.product_issue = "仅有 Windows OCR，商品未回填，请检查随包引擎"
            elif failures:
                record.product_issue = "商品识别失败，可重试"
            elif separate and not uncertain and not parsed_items and not record.items:
                record.product_issue = DETAIL_NOTICE
                record.product_source = "局部识别"
            elif counts and not parsed_items and not record.items and not record.product_issue:
                record.product_issue = "商品明细与合计待核"
                record.product_source = "局部识别"
            elif not parsed_items and not record.items and not (sized and record.product_issue):
                record.product_issue = ("疑似漏读，商品行未读全" if any(has_product_evidence(s) for s in lines)
                                        else "证据不足，图片未见可核实商品")
                record.product_source = "局部识别"
        # The item can be a bitmap even when the summary is native XPS text.
        # Always compare the current text layer, including on an OCR cache hit.
        if parsed_items and glyphs:
            from .label_rows import printed_totals, summary_issue
            marks = printed_totals(glyphs)
            if marks and summary_issue(marks, parsed_items):
                record.product_issue = "商品明细与合计待核"
                parsed_items = []
        # Verify all common rows before filling any gaps. Keep the original set
        # intact if a later crop disagrees, even when earlier rows looked safe.
        existing = {(i.name, i.specification): i for i in record.items}
        from .product_evidence import count_marker,eq,in_list
        if len(parsed_items)==1 and count_marker(parsed_items[0].text):
            incoming=parsed_items[0]
            if ((record.items and (len(record.items)!=1 or (incoming.name,incoming.specification) not in existing))
                    or (record.sku and incoming.sku and not in_list(incoming.sku,record.sku))
                    or (record.product_info and not record.items)):
                record.product_issue="计件商品归属冲突，保留原值"
                parsed_items=[]
        from .label_rows import ambiguous
        if parsed_items and (len(existing)!=len(record.items)
                or ambiguous(parsed_items, counts)
                or (record.items and len({(i.name,i.specification) for i in parsed_items})!=len(parsed_items))
                or any((prior:=existing.get((it.name,it.specification))) and
                       ((prior.quantity and it.quantity and prior.quantity!=it.quantity)
                        or (prior.unit and it.unit and prior.unit!=it.unit)
                        or (prior.sku and it.sku and not eq("sku",prior.sku,it.sku))) for it in parsed_items)):
            record.product_issue="商品数量、单位或编码冲突，已保留原值"
            parsed_items=[]
        more = []
        for item in parsed_items:
            known = existing.get((item.name, item.specification))
            if known:
                if (known.quantity is None and item.quantity and not record.product_issue
                        and (not known.sku or not item.sku or eq("sku",known.sku,item.sku))):
                    known.quantity, known.unit, known.text = item.quantity, item.unit, item.text
                    record.product_info = "; ".join(i.text or i.name for i in record.items)
                    record.product_source = "文字与局部识别"
                    ocr_used = changed = True
                elif (known.quantity and item.quantity and known.quantity != item.quantity) or (known.sku and item.sku and not eq("sku",known.sku,item.sku)):
                    record.product_issue = "商品数量或编码冲突"
            else:
                more.append(item)
        if more:
            record.product_source = "文字与局部识别" if record.items else "局部识别"
            record.items.extend(more)
            record.product_info = "; ".join(i.text or i.name for i in record.items)
            record.sku = ",".join(dict.fromkeys(i.sku for i in record.items if i.sku)) or record.sku
            ocr_used = changed = True
        from .mdparse import DETAIL_NOTICE
        if parsed_items and record.product_issue in ("待补识别", DETAIL_NOTICE):
            record.product_issue=""
        if parsed_rem and not record.order_remark:
            record.order_remark = parsed_rem
            changed = True

    if strip and changed:
        from .page_evidence import remember_strip
        remember_strip(record, *strip, revision)
    if changed:
        if ocr_used and record.parse_method == "xps-text":
            record.parse_method = "xps-text+ocr"
        elif ocr_used and record.parse_method != "xps-text+ocr":
            record.parse_method = "xps-ocr"
        record.review_reasons = [
            r for r in record.review_reasons
            if not (
                (r == "缺失运单号" and record.tracking_no)
                or (r == "快递待确认/未知" and record.carrier not in UNCONFIRMED_CARRIERS)
            )
        ]

    return changed


# ---------------------------------------------------------------------------
# 整页无文字层图片 XPS 兜底解析（兼容现有调用契约 + 高速 ROI OCR + 零 PII）
# ---------------------------------------------------------------------------
def fallback_parse_image_xps_page(
    xps_bytes: bytes,
    fpage_part_name: str,
    fpage_xml: bytes,
    *,
    source_file: str,
    page_num: int,
    source_path: str = "",
    source_job: str = "",
    file_sha256: str = "",
    enable_ocr: bool = False,
    rules: Sequence[CarrierRule] | None = None,
    resources: ImageResources | None = None,
) -> WaybillRecord | None:
    """无文字层 XPS 页的图片兜底解析：条码严格校验 + 局部 ROI 高速离线 OCR（零 PII）+ .wdp/.hdp 优雅降级。"""
    named_images = extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml, resources)
    if not named_images:
        return None

    barcode_texts: list[str] = []
    barcode_formats: list[str] = []
    decode_failures: list[str] = []
    decoded_pils = 0

    bc_cache_key = (file_sha256, int(page_num or 1), "barcode_full") if file_sha256 else None
    mgr_fb = get_default_ocr_manager()
    cached_bc_full = mgr_fb.cache_get(bc_cache_key) if bc_cache_key else None
    # A successful scan with no codes is distinct from a failed decode.
    barcode_failures: list[str] = []

    for part_name, raw_img in named_images:
        ext = posixpath.splitext(part_name)[1].lower()
        pil, err = getattr(named_images, "open", _open_image_safe)(raw_img)
        if pil is None:
            if ext in (".wdp", ".hdp"):
                decode_failures.append(f"图片格式({ext})当前环境暂不支持解码")
            else:
                decode_failures.append(f"图片解码失败({posixpath.basename(part_name)}: {err})")
            continue
        decoded_pils += 1
        if cached_bc_full is None:
            for txt, fmt in decode_barcodes_from_image_bytes(raw_img, decoded=pil, failures=barcode_failures):
                barcode_texts.append(txt)
                barcode_formats.append(fmt)

    if isinstance(cached_bc_full, dict):
        barcode_texts = list(cached_bc_full.get("texts") or [])
        barcode_formats = list(cached_bc_full.get("formats") or [])
    elif bc_cache_key and decoded_pils and not decode_failures and not barcode_failures:
        mgr_fb.cache_put(bc_cache_key, {"texts": list(barcode_texts), "formats": list(barcode_formats),
                                       "single_complete": len(named_images) == 1})

    from .label_decision import linear_numbers
    eligible = linear_numbers(zip(barcode_texts, barcode_formats), rules)
    _bc_rule, bc_tracking, bc_carrier = select_best_tracking_from_barcodes(eligible, rules=rules)
    barcode_rejected = bool(barcode_texts) and not bc_tracking

    rec = WaybillRecord(
        source_file=source_file,
        page=page_num,
        page_index=page_num,
        carrier=bc_carrier if bc_tracking else "待确认",
        tracking_no=bc_tracking,
        source_path=source_path,
        source_job=source_job or source_file,
        file_sha256=file_sha256,
        parse_method="xps-barcode",
    )

    ocr_enriched = False
    if enable_ocr and decoded_pils:
        ocr_enriched = enrich_xps_page_with_roi_ocr(
            xps_bytes,
            fpage_part_name,
            fpage_xml,
            rec,
            glyphs=(),
            image_parts=named_images,
            file_sha256=file_sha256,
            enable_ocr=True,
            rules=rules,
        )

    if not barcode_texts and not decode_failures and not ocr_enriched and not rec.tracking_no and not rec.items and not (rec.province or rec.city):
        return None

    notes: list[str] = []
    if ocr_enriched:
        rec.parse_method = "xps-ocr"
        if bc_tracking:
            notes.append("图片页(条码+OCR)")
        else:
            notes.append("图片页(OCR)")
    elif barcode_texts:
        fmt_summary = "/".join(dict.fromkeys(barcode_formats))
        notes.append(f"图片页条码识别({fmt_summary})")
        if barcode_rejected:
            notes.append("条码未匹配合法运单规则")

    if decode_failures:
        notes.extend(dict.fromkeys(decode_failures))

    if notes:
        rec.remark = " · ".join(notes)
    if barcode_rejected and not rec.tracking_no:
        rec.add_review_reason("条码未匹配合法运单规则")
    for fail_msg in dict.fromkeys(decode_failures):
        rec.add_review_reason(fail_msg)

    apply_safety_review_policy(rec)
    return rec
