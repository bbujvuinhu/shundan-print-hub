"""Local page readers used by the AI document assistant."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

from PIL import Image, ImageOps
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtPdf import QPdfDocument

from .carriers import select_best_tracking_from_barcodes
from .document_cloud import TRACKING_TOKEN, line_tracking, literal_tracking
from .image_xps import decode_barcodes_from_image_bytes, extract_page_images
from .mdparse import UnsupportedFormatError, load_xps_pages_with_parts, parse_page
from .label_decision import decide, linear_numbers, matrix_checks, visible_runs
from .models import UNCONFIRMED_CARRIERS
from .ocr_engine import get_default_ocr_manager
from .raw_parser import (
    _decode_raw_text, printer_fields,
    _parse_single_raw_label, detect_raw_language, split_raw_labels,
)
from .xps_preview import render_xps_file_page_png


WAYBILL_TYPES = {".xps", ".oxps", ".prn", ".raw", ".spl", ".zpl", ".tspl", ".epl", ".cpcl", ".escpos"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
TEXT_TYPES = {".txt", ".md", ".csv", ".tsv", ".log"}
DOCUMENT_TYPES = WAYBILL_TYPES | IMAGE_TYPES | TEXT_TYPES | {".pdf"}
MAX_BYTES = 64 * 1024 * 1024
MAX_PIXELS = 32_000_000
MAX_PAGES = 1000
PREVIEW_SIDE = 1700


class LocalDocumentError(ValueError):
    """Safe error labels for local input failures."""


@dataclass(frozen=True)
class Original:
    path: Path
    digest: str
    index: int


@dataclass(frozen=True)
class LocalRead:
    text: str = ""
    tracking: str = ""
    method: str = ""
    strong: bool = False
    conflict: bool = False
    issue: str = ""


def load_bytes(path: Path) -> bytes:
    try:
        with path.open("rb") as file:
            if path.stat().st_size > MAX_BYTES:
                raise LocalDocumentError("原件超过 64 MiB")
            from . import vault
            data = vault.read(path) if vault.managed(path) else file.read(MAX_BYTES + 1)
    except OSError:
        raise LocalDocumentError("原件缺失或无法读取") from None
    if len(data) > MAX_BYTES:
        raise LocalDocumentError("原件超过 64 MiB")
    return data


def _plain_text(data: bytes) -> str:
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeError:
        try:
            if encoding != "utf-8-sig" or data.startswith(b"\xef\xbb\xbf"):
                raise ValueError
            text = data.decode("gb18030")
        except ValueError:
            raise LocalDocumentError("文本编码无法读取") from None
    if any(ord(char) < 32 and char not in "\t\r\n\f" for char in text):
        raise LocalDocumentError("文本文件包含二进制内容")
    return text


def _trackers(lines: list[str]) -> set[str]:
    return {value for line in lines if (value := line_tracking(line))}


def _labeled_trackers(lines: list[str]) -> set[str]:
    return {value for line in lines if (value := line_tracking(line)) and line.strip() != value}


def _literal_matches(texts: list[str], selected: str) -> set[str]:
    if not selected:
        return set()
    contained = re.compile(rf"(?<![A-Za-z0-9-]){TRACKING_TOKEN}(?![A-Za-z0-9-])")
    return {match for text in texts for match in contained.findall(text)
            if match.upper() == selected.upper() and literal_tracking(match)}


def _choose_waybill(lines: list[str], native: str, carrier_confirmed: bool,
                    barcodes: list[tuple[str, str]], *, page=None, weak=()) -> LocalRead:
    text = "\n".join(lines)
    labeled = _labeled_trackers(lines)
    barcode_values = {n for n in linear_numbers(barcodes) if literal_tracking(n)}
    choice = decide(page[3] if page else lines, barcode_values, weak=weak,
                    matrix=matrix_checks(barcodes), runs=visible_runs(page), current=native)
    if choice.conflict:
        return LocalRead(text, method="原件", conflict=True, issue="原件运单号或条码待核")
    barcode_values = choice.allowed(barcode_values)
    _, selected, _ = select_best_tracking_from_barcodes(list(barcode_values)) if len(barcode_values) == 1 else (None, "", "")
    code_matches = _literal_matches(list(barcode_values), selected)
    native_matches = _literal_matches(lines, native) if carrier_confirmed else set()
    values = choice.allowed(labeled | native_matches | code_matches)
    if len(values) > 1 or len(barcode_values) > 1:
        return LocalRead(text, method="原件", conflict=True, issue="原件有多个候选运单号")
    if values:
        tracking = next(iter(values))
        origin = "文字层／条码" if tracking in code_matches and tracking in (labeled | native_matches) else (
            "条码" if tracking in code_matches else "文字层"
        )
        return LocalRead(text, tracking, origin, True)
    bare = choice.allowed(_trackers(lines))
    if len(bare) == 1:
        return LocalRead(text, next(iter(bare)), "文字层", issue="单号位置或快递待核")
    if len(bare) > 1:
        return LocalRead(text, method="文字层", conflict=True, issue="原件有多个候选运单号")
    return LocalRead(text, method="原件", issue="未找到清晰的运单号")


def _local_ocr(image: Image.Image) -> LocalRead:
    gray = image.convert("L")
    low, high = gray.getextrema()
    if high - low < 22:
        return LocalRead(method="本地 OCR", issue="空白或图像对比度不足")
    result = get_default_ocr_manager().recognize_pil(image, max_side_len=PREVIEW_SIDE, verbatim=True)
    if not result.ok:
        return LocalRead(method="本地 OCR", issue="本地 OCR 不可用")
    lines = [item.text for item in result.items if item.score >= .83 and item.text.strip()]
    readings = _labeled_trackers(lines) or _trackers(lines)
    return LocalRead("\n".join(lines), next(iter(readings)) if len(readings) == 1 else "", "本地 OCR",
                     conflict=len(readings) > 1, issue="图像读数待核" if lines else "未读到清晰文字")


class LocalBook(AbstractContextManager):
    """One immutable in-memory original, with an indexed local read entry point."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.suffix = path.suffix.lower()
        self.pdf = None
        self.device = None
        self.raster = None
        self.kind = ""
        if self.suffix not in DOCUMENT_TYPES:
            raise LocalDocumentError("不支持此文件格式")
        data = load_bytes(path)
        self.digest = sha256(data).hexdigest()
        try:
            self._open(data)
            if not 1 <= self.count <= MAX_PAGES:
                raise LocalDocumentError("原件无页或超过 1,000 页")
        except LocalDocumentError:
            self.close()
            raise
        except (ValueError, OSError, RuntimeError, BadZipFile, SyntaxError,
                UnsupportedFormatError, Image.DecompressionBombError):
            self.close()
            raise LocalDocumentError("无法解析原件或原件已损坏") from None

    def _open(self, data: bytes) -> None:
        if self.suffix == ".pdf":
            self.kind = "pdf"
            self.device = QBuffer()
            self.device.setData(QByteArray(data))
            self.device.open(QIODevice.OpenModeFlag.ReadOnly)
            self.pdf = QPdfDocument()
            self.pdf.load(self.device)
            if self.pdf.error() in (QPdfDocument.Error.IncorrectPassword, QPdfDocument.Error.UnsupportedSecurityScheme):
                raise LocalDocumentError("PDF 已加密或需要密码")
            if self.pdf.status() != QPdfDocument.Status.Ready:
                raise LocalDocumentError("PDF 损坏或无法读取")
            self.count = self.pdf.pageCount()
        elif self.suffix in IMAGE_TYPES:
            self.kind = "image"
            self.raster = Image.open(BytesIO(data), formats=["PNG", "JPEG", "BMP", "TIFF", "WEBP", "GIF"])
            self.count = self.raster.n_frames if hasattr(self.raster, "n_frames") else 1
        elif self.suffix in TEXT_TYPES:
            self.kind = "text"
            self.pages = _plain_text(data).split("\f")
            self.count = len(self.pages)
        elif data.startswith(b"PK") or self.suffix in (".xps", ".oxps"):
            self.kind = "xps"
            with ZipFile(BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > 50_000 or sum(item.file_size for item in entries) > 384 * 1024 * 1024:
                    raise LocalDocumentError("XPS 解包体积超过限制")
                if any(item.flag_bits & 1 for item in entries):
                    raise LocalDocumentError("XPS 已加密")
            self.data = data
            self.pages = load_xps_pages_with_parts(data)
            self.count = len(self.pages)
        else:
            self.kind = "raw"
            self.raw_lang = detect_raw_language(data)
            if self.raw_lang not in ("ZPL", "TSPL", "EPL", "CPCL", "ESC-POS"):
                raise LocalDocumentError("未识别到受支持的面单指令")
            self.pages = split_raw_labels(data, self.raw_lang)
            self.count = len(self.pages)

    def close(self) -> None:
        if self.pdf is not None:
            self.pdf.close()
            self.pdf = None
        if self.device is not None:
            self.device.close()
            self.device = None
        if self.raster is not None:
            self.raster.close()
            self.raster = None

    def __exit__(self, *exc: object) -> None:
        self.close()

    def original(self, index: int) -> Original:
        if not 1 <= index <= self.count:
            raise LocalDocumentError("原件中找不到该页")
        return Original(self.path, self.digest, index)

    def preview(self, index: int) -> Image.Image | None:
        self.original(index)
        if self.kind == "pdf":
            size = self.pdf.pagePointSize(index - 1)
            largest = max(size.width(), size.height())
            if largest <= 0:
                return None
            dimensions = QSize(max(1, round(PREVIEW_SIDE * size.width() / largest)),
                               max(1, round(PREVIEW_SIDE * size.height() / largest)))
            image = self.pdf.render(index - 1, dimensions, fillColor=Qt.GlobalColor.white)
            if image.isNull():
                return None
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            if not image.save(buffer, "PNG"):
                return None
            with Image.open(BytesIO(bytes(buffer.data()))) as png:
                return png.convert("RGB")
        if self.kind == "image":
            self.raster.seek(index - 1)
            if self.raster.width * self.raster.height > MAX_PIXELS:
                raise LocalDocumentError("图像分辨率过大")
            rgba = ImageOps.exif_transpose(self.raster).convert("RGBA")
            rgba.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
            out = Image.new("RGB", rgba.size, "white")
            out.paste(rgba, mask=rgba.getchannel("A"))
            return out
        if self.kind == "xps":
            png = render_xps_file_page_png(self.path, index, max_dim=PREVIEW_SIDE, dpi=180,
                                           max_width=PREVIEW_SIDE, timeout_sec=12,
                                           page_id=f"{self.digest}:{index}")
            if png and sha256(load_bytes(self.path)).hexdigest() == self.digest:
                with Image.open(BytesIO(png)) as image:
                    return image.convert("RGB")
        return None

    def read(self, index: int, *, ocr: bool = True, tracking_only: bool = False) -> LocalRead:
        self.original(index)
        if self.kind == "raw":
            payload = self.pages[index - 1]
            raw_text = _decode_raw_text(payload, lang=self.raw_lang)
            fields = printer_fields(raw_text, self.raw_lang)
            glyphs, codes = fields.glyphs, fields.codes
            parsed = _parse_single_raw_label(payload, self.raw_lang, source_file="", label_idx=index,
                                             source_path="", source_job="", file_sha256=self.digest, fields=fields)
            if parsed.detail_warning:
                return LocalRead("\n".join(g.raw_text or g.text for g in glyphs), method="原件",
                                 conflict=True, issue=parsed.detail_warning)
            return _choose_waybill([glyph.raw_text or glyph.text for glyph in glyphs], parsed.tracking_no,
                                   parsed.carrier not in UNCONFIRMED_CARRIERS, [(value, "raw") for value in codes])
        if self.kind == "xps":
            _, part, xml = self.pages[index - 1]
            from .detail_sheet import visible_page
            from .waybill_numbers import vector_evidence
            page = visible_page(xml)
            glyphs, width, height, _ = page
            lines = [glyph.raw_text or glyph.text for glyph in glyphs]
            parsed = parse_page(glyphs, source_file="", page_num=index, page_width=width,
                                page_height=height) if glyphs else None
            direct = vector_evidence(xml)
            rasters = extract_page_images(self.data, part, xml)
            codes = [code for image in rasters for code in decode_barcodes_from_image_bytes(image)]
            codes.extend((n, "Code128") for n in direct.symbols)
            read = _choose_waybill(lines, parsed.tracking_no if parsed else "",
                                   bool(parsed and parsed.carrier not in UNCONFIRMED_CARRIERS),
                                   codes, page=page, weak=direct.checks)
            if read.strong or read.conflict or not ocr:
                return read
            image = self.preview(index)
            if image is None and not glyphs:
                image = _full_page_raster(rasters, width, height)
            if image is None:
                return read
            found = _local_ocr(image)
            if found.tracking or found.conflict or not read.text:
                return found
            return read
        text = self.pages[index - 1] if self.kind == "text" else (
            self.pdf.getAllText(index - 1).text() if self.kind == "pdf" else ""
        )
        lines = text.splitlines()
        found = _labeled_trackers(lines) or _trackers(lines)
        image = None
        if self.kind in {"pdf", "image"}:
            image = self.preview(index)
            if image is not None:
                codes = decode_barcodes_from_image_bytes(b"", decoded=image)
                if codes:
                    local = _choose_waybill(lines, "", False, codes)
                    # Scanning a queue needs the number only. An explicit
                    # document read must still return its full readable text.
                    if local.conflict or len(found) > 1:
                        return LocalRead(text, method="原件", conflict=True, issue="原件有多个候选运单号")
                    if local.strong:
                        if found and local.tracking not in found:
                            return LocalRead(text, method="原件", conflict=True, issue="印字与条码不符")
                        if not text.strip() and ocr and not tracking_only:
                            extra = _local_ocr(image)
                            if extra.conflict or (extra.tracking and extra.tracking != local.tracking):
                                return LocalRead(extra.text, method="本地 OCR", conflict=True, issue="读数与条码不符")
                            text = extra.text
                        return LocalRead(text, local.tracking, local.method, True)
        if text.strip():
            return LocalRead(text, next(iter(found)) if len(found) == 1 else "", "原文",
                             conflict=len(found) > 1)
        if ocr and image is not None:
            return _local_ocr(image)
        return LocalRead(method="原文", issue="本页无可读文字")


def _full_page_raster(rasters: list[bytes], width: float, height: float) -> Image.Image | None:
    if width <= 0 or height <= 0:
        return None
    ratio = width / height
    best = None
    best_area = 0
    for raw in rasters:
        try:
            with Image.open(BytesIO(raw)) as raster:
                area = raster.width * raster.height
                if (raster.width < 220 or raster.height < 220 or area <= best_area or area > MAX_PIXELS
                        or abs(raster.width / raster.height / ratio - 1) > .25):
                    continue
                best = raster.convert("RGB")
                best.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
                best_area = area
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return best
