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
    _looks_like_short_code,
    parse_product_items,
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
_IMAGE_SRC_RE = re.compile(r'\bImageSource\s*=\s*"([^"]+)"', re.IGNORECASE)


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


def extract_page_images_with_names(
    xps_bytes: bytes, fpage_part_name: str, fpage_xml: bytes
) -> list[tuple[str, bytes]]:
    """从 XPS 包中解出指定页面引用的 [(part_path, image_bytes), ...]（兼容分片 XPS、资源字典与 .wdp/.hdp）。"""
    bio = io.BytesIO(xps_bytes)
    if not zipfile.is_zipfile(bio):
        return []
    bio.seek(0)
    with zipfile.ZipFile(bio, "r") as zf:
        pieces: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            m = PIECE_ENTRY_RE.match(name)
            if m:
                pieces[m.group(1)].append((int(m.group(2)), name))
            else:
                pieces[name].append((0, name))

        lower_map = {posixpath.normpath(k.lstrip("/")).lower(): k for k in pieces}

        def read_part(norm_path: str) -> bytes | None:
            actual = lower_map.get(norm_path.lower())
            if not actual:
                return None
            entries = sorted(pieces[actual], key=lambda item: item[0])
            return b"".join(zf.read(en) for _, en in entries)

        fpage_text = fpage_xml.decode("utf-8", errors="ignore")
        candidate_paths: list[str] = []
        for m in _IMAGE_SRC_RE.finditer(fpage_text):
            resolved = _resolve_xps_uri(fpage_part_name, m.group(1))
            if posixpath.splitext(resolved)[1].lower() in _IMAGE_EXTS:
                candidate_paths.append(resolved)

        # 也检查该页 .rels 中的图片资源
        d = posixpath.dirname(fpage_part_name)
        base = posixpath.basename(fpage_part_name)
        rels_path = posixpath.join(d, "_rels", f"{base}.rels") if d else f"_rels/{base}.rels"
        rels_bytes = read_part(posixpath.normpath(rels_path.lstrip("/")))
        if rels_bytes:
            rels_text = rels_bytes.decode("utf-8", errors="ignore")
            for tm in re.finditer(r'\bTarget\s*=\s*"([^"]+)"', rels_text):
                resolved = _resolve_xps_uri(fpage_part_name, tm.group(1))
                ext = posixpath.splitext(resolved)[1].lower()
                if ext in _IMAGE_EXTS:
                    candidate_paths.append(resolved)
                elif ext == ".dict":
                    dict_bytes = read_part(resolved)
                    if dict_bytes:
                        for dm in _IMAGE_SRC_RE.finditer(dict_bytes.decode("utf-8", errors="ignore")):
                            d_res = _resolve_xps_uri(resolved, dm.group(1))
                            if posixpath.splitext(d_res)[1].lower() in _IMAGE_EXTS:
                                candidate_paths.append(d_res)

        images: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        for cp in candidate_paths:
            key = cp.lower()
            if key in seen:
                continue
            seen.add(key)
            raw = read_part(cp)
            if raw:
                images.append((cp, raw))
        return images


def extract_page_images(xps_bytes: bytes, fpage_part_name: str, fpage_xml: bytes) -> list[bytes]:
    """向后兼容：返回指定页面引用的图片字节列表。"""
    return [raw for _, raw in extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml)]


def _open_image_safe(img_bytes: bytes) -> tuple[Image.Image | None, str]:
    try:
        pil = Image.open(io.BytesIO(img_bytes))
        pil.load()
        if pil.mode not in ("L", "RGB", "RGBA"):
            pil = pil.convert("RGB")
        return pil, ""
    except Exception as exc:
        return None, str(exc)


def decode_barcodes_from_image_bytes(img_bytes: bytes) -> list[tuple[str, str]]:
    """使用 zxing-cpp 从图片字节中识别全部角度/尺度的一维码与二维码，返回 [(text, format_name), ...]。"""
    try:
        import zxingcpp
    except ImportError:
        return []

    pil, _err = _open_image_safe(img_bytes)
    if pil is None:
        return []

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    variants = [pil]
    if pil.width < 500 or pil.height < 500:
        variants.append(pil.resize((pil.width * 2, pil.height * 2), Image.Resampling.NEAREST))
    variants.append(pil.rotate(90, expand=True))
    variants.append(pil.rotate(270, expand=True))

    for var in variants:
        try:
            results = zxingcpp.read_barcodes(var)
        except Exception:
            continue
        for r in results:
            txt = (r.text or "").strip()
            if txt and txt not in seen:
                seen.add(txt)
                found.append((txt, str(r.format)))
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


def _run_adaptive_roi_ocr(
    roi_img: Image.Image,
    *,
    fast_max_side: int = 800,
    retry_max_side: int = 1280,
) -> OcrRunResult:
    """局部 ROI 自适应分辨率高速识别：先高速轻量推理，仅当结果为空或低置信度时升采样重试一次。"""
    mgr = get_default_ocr_manager()
    if is_roi_blank_fast(roi_img):
        mgr.record_blank_skip()
        return OcrRunResult(ok=True, items=[], width=roi_img.width, height=roi_img.height, engine_id="blank-skip")

    res = mgr.recognize_pil(roi_img, use_cls=False, max_side_len=fast_max_side)
    if not res.ok:
        return res

    # 自适应重试：非空白 ROI 若首次识别为空或平均置信度极低，局部升采样 + 对比度增强再试一次
    if not res.items or res.avg_score < 0.55:
        enlarged = roi_img.convert("RGB")
        if max(enlarged.width, enlarged.height) < retry_max_side:
            scale = min(1.6, float(retry_max_side) / float(max(1, max(enlarged.width, enlarged.height))))
            if scale > 1.15:
                enlarged = enlarged.resize(
                    (max(1, int(enlarged.width * scale)), max(1, int(enlarged.height * scale))),
                    Image.Resampling.BICUBIC,
                )
        enlarged = ImageOps.autocontrast(enlarged, cutoff=1)
        res2 = mgr.recognize_pil(enlarged, use_cls=False, max_side_len=retry_max_side)
        if res2.ok and (len(res2.items) > len(res.items) or res2.avg_score > res.avg_score):
            return res2
    return res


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
            pil, _ = _open_image_safe(raw_bytes)
            return pil
    return None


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
        if box.aspect >= 3.2 and box.h <= 64.0:
            continue
        if zone == "product" and (box.y - cy0) / ch >= 0.84 and box.aspect >= 2.4:
            continue
        by0, by1 = box.y, box.y + box.h
        if by1 > zone_y0 and by0 < zone_y1 and box.h >= 34.0 and box.w >= cw * 0.25:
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
            max_width=900,
            trim_margins=True,
            use_cache=True,
        )
        if res.ok and res.png_bytes:
            pil, _ = _open_image_safe(res.png_bytes)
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

    # Layer 1 零开销快通道：矢量信息完整时直接 False
    if not (need_tracking or need_carrier or need_product or need_region):
        return False

    try:
        hints = analyze_xps_visual_hints(
            fpage_xml, glyphs=glyphs, page_width=page_width, page_height=page_height
        )
    except Exception:
        return False

    if need_product and hints.has_any_ocr_candidate_for_product:
        return True
    if need_region and hints.has_any_ocr_candidate_for_region:
        return True
    if (need_tracking or need_carrier) and (hints.image_boxes or hints.has_any_ocr_candidate_for_region):
        return True
    return False


# ---------------------------------------------------------------------------
# Layer 3+4 局部 ROI OCR 精准补全（零 PII，带缓存，不污染正常矢量单备注）
# ---------------------------------------------------------------------------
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

    if not (need_tracking or need_carrier or need_product or need_region):
        return False

    try:
        hints = analyze_xps_visual_hints(
            fpage_xml, glyphs=glyphs, page_width=page_width, page_height=page_height
        )
    except Exception:
        return False

    can_barcode = bool(hints.image_boxes) and (need_tracking or need_carrier)
    can_product_ocr = enable_ocr and need_product and hints.has_any_ocr_candidate_for_product
    can_region_ocr = enable_ocr and (need_region or need_tracking or need_carrier) and hints.has_any_ocr_candidate_for_region

    if not (can_barcode or can_product_ocr or can_region_ocr):
        return False

    changed = False
    named_images = extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml) if hints.image_boxes else []
    ocr_used = False

    # Step A: 若缺单号或快递未确认，优先高速条码识别（带 sha 缓存，无需启动 OCR）
    if can_barcode and named_images:
        bc_cache_key = (file_sha256 or record.file_sha256, int(record.page_index or record.page or 1), "barcode") if (file_sha256 or record.file_sha256) else None
        mgr_bc = get_default_ocr_manager()
        cached_bc = mgr_bc.cache_get(bc_cache_key) if bc_cache_key else None
        if isinstance(cached_bc, list):
            barcode_texts = list(cached_bc)
        else:
            barcode_texts = []
            for _pname, raw_img in named_images:
                for txt, _fmt in decode_barcodes_from_image_bytes(raw_img):
                    barcode_texts.append(txt)
            if bc_cache_key:
                mgr_bc.cache_put(bc_cache_key, list(barcode_texts))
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

    rendered_wpf_pil: Image.Image | None = None

    def _get_wpf_render() -> Image.Image | None:
        nonlocal rendered_wpf_pil
        if rendered_wpf_pil is None and record.source_path:
            rendered_wpf_pil = _render_xps_page_for_ocr(record.source_path, page_idx, dpi=180)
        return rendered_wpf_pil

    # Step B: 上联大头笔/省市头区 ROI（严格零 PII，仅提安全省/市 + 可选缺快递/单号/三段码，原文即焚！）
    if (need_region or need_tracking or need_carrier) and hints.has_any_ocr_candidate_for_region:
        cache_key = (sha_key, page_idx, "region") if sha_key else None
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

            if cache_key and ocr_used:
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

    # Step C: 下联/自定义商品明细区 ROI（先 <2ms 空白检测，再高速 OCR + 结构化拆款）
    if need_product and hints.has_any_ocr_candidate_for_product:
        cache_key = (sha_key, page_idx, "product") if sha_key else None
        cached_prod = mgr.cache_get(cache_key) if cache_key else None
        if isinstance(cached_prod, dict):
            c_items = [ProductItem.from_dict(d) for d in cached_prod.get("items") or []]
            if c_items:
                record.items = c_items
                record.product_info = "; ".join(it.text for it in c_items if it.text)
                skus = list(dict.fromkeys(it.sku for it in c_items if it.sku))
                if skus and not record.sku:
                    record.sku = ",".join(skus)
                changed = True
            if cached_prod.get("order_remark") and not record.order_remark:
                record.order_remark = str(cached_prod["order_remark"])
                changed = True
        else:
            full_pil, local_pils = _select_zone_rasters(fpage_part_name, named_images, hints, zone="product")
            if full_pil is None and not local_pils and (hints.custom_area_has_text_paths or hints.missing_unicode_glyph_count >= 2):
                full_pil = _get_wpf_render()

            prod_crops: list[Image.Image] = []
            if full_pil is not None:
                prod_crops.append(_crop_normalized(full_pil, layout.custom_product_roi))
            elif local_pils:
                prod_crops.extend(local_pils)

            all_prod_lines: list[str] = []
            for crop_im in prod_crops:
                res = _run_adaptive_roi_ocr(crop_im, fast_max_side=820, retry_max_side=1280)
                if res.engine_id not in ("none", "blank-skip"):
                    ocr_used = True
                if res.ok and res.items:
                    all_prod_lines.extend(_ocr_items_to_lines(res.items))

            if all_prod_lines:
                parsed_items, parsed_rem = parse_product_items(
                    all_prod_lines,
                    tracking_no=record.tracking_no,
                    three_seg_code=record.three_seg_code,
                    recipient=record.recipient,
                    address=record.address,
                    privacy_phone=record.privacy_phone,
                )
                if parsed_items:
                    record.items = parsed_items
                    record.product_info = "; ".join(it.text for it in parsed_items if it.text)
                    skus = list(dict.fromkeys(it.sku for it in parsed_items if it.sku))
                    if skus and not record.sku:
                        record.sku = ",".join(skus)
                    changed = True
                if parsed_rem and not record.order_remark:
                    record.order_remark = parsed_rem
                    changed = True
                if cache_key and ocr_used:
                    mgr.cache_put(
                        cache_key,
                        {
                            "items": [it.to_dict() for it in parsed_items],
                            "order_remark": parsed_rem,
                        },
                    )
            elif cache_key and prod_crops:
                # 空白自定义区也记入空缓存，重复加载 0ms 命中
                mgr.cache_put(cache_key, {"items": [], "order_remark": ""})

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
) -> WaybillRecord | None:
    """无文字层 XPS 页的图片兜底解析：条码严格校验 + 局部 ROI 高速离线 OCR（零 PII）+ .wdp/.hdp 优雅降级。"""
    named_images = extract_page_images_with_names(xps_bytes, fpage_part_name, fpage_xml)
    if not named_images:
        return None

    barcode_texts: list[str] = []
    barcode_formats: list[str] = []
    decode_failures: list[str] = []
    decoded_pils: list[tuple[str, Image.Image]] = []

    bc_cache_key = (file_sha256, int(page_num or 1), "barcode_full") if file_sha256 else None
    mgr_fb = get_default_ocr_manager()
    cached_bc_full = mgr_fb.cache_get(bc_cache_key) if bc_cache_key else None

    for part_name, raw_img in named_images:
        ext = posixpath.splitext(part_name)[1].lower()
        pil, err = _open_image_safe(raw_img)
        if pil is None:
            if ext in (".wdp", ".hdp"):
                decode_failures.append(f"图片格式({ext})当前环境暂不支持解码")
            else:
                decode_failures.append(f"图片解码失败({posixpath.basename(part_name)}: {err})")
            continue
        decoded_pils.append((part_name, pil))
        if cached_bc_full is None:
            for txt, fmt in decode_barcodes_from_image_bytes(raw_img):
                barcode_texts.append(txt)
                barcode_formats.append(fmt)

    if isinstance(cached_bc_full, dict):
        barcode_texts = list(cached_bc_full.get("texts") or [])
        barcode_formats = list(cached_bc_full.get("formats") or [])
    elif bc_cache_key and decoded_pils:
        mgr_fb.cache_put(bc_cache_key, {"texts": list(barcode_texts), "formats": list(barcode_formats)})

    _bc_rule, bc_tracking, bc_carrier = (
        select_best_tracking_from_barcodes(barcode_texts, rules=rules) if barcode_texts else (None, "", "待确认")
    )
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
