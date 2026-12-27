"""RAW 打印机指令流识别、切分与字段解析模块（TSPL / ZPL / EPL / CPCL / ESC-POS / 未知 RAW 兜底）。

Milestone 1 加固：
- TSPL 自动识别并保存首个标签前的全局初始化头（SIZE/GAP/DIRECTION/DENSITY/SPEED/REFERENCE/CODEPAGE 等），
  重排导出/打印时若首张标签缺少 SIZE/GAP 定义则自动注入全局初始化头；
- 解析含二进制 BITMAP 数据块的 TSPL 指令时，精确跳过 BITMAP 二进制负载并逐行嗅探 UTF-8/GB18030 安全解码，
  彻底消除整块回退 latin1 导致的中文乱码；
- 条码回填严格经 carriers.select_best_tracking_from_barcodes 校验，杜绝 URL/分拣短码误入运单号。
"""

from __future__ import annotations

import hashlib
import re
from typing import NamedTuple, Sequence

from .carriers import select_best_tracking_from_barcodes
from .label_decision import canonical, decide, matrix_checks, linear_numbers
from .mdparse import GlyphItem, _group_visual_lines, parse_page
from .models import NUMBER_CONFLICT, WaybillRecord, apply_safety_review_policy, make_page_id

# 语言检测正则
_TSPL_RE = re.compile(rb"(?mi)^(?:SIZE|GAP|CLS|DIRECTION|TEXT|BARCODE|QRCODE|BITMAP|PRINT)\b")
_TSPL_STRONG_RE = re.compile(rb"(?mi)^(?:SIZE\s+\d|CLS\s*$|BARCODE\s+\d|TEXT\s+\d|PRINT\s+\d)")
_ZPL_RE = re.compile(rb"\^XA.*?\^XZ", re.DOTALL)
_CPCL_RE = re.compile(rb"(?m)^!\s+\d+\s+\d+\s+\d+\s+\d+")
_EPL_RE = re.compile(rb"(?m)(?:^N\r?\n.*^[AB]\d+,\d+.*^P\d+)", re.DOTALL | re.MULTILINE)

# TSPL 二进制 BITMAP 指令头与全局初始化指令
_TSPL_BITMAP_HDR_RE = re.compile(
    rb"[ \t]*BITMAP\s+\d+\s*,\s*\d+\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*\d+\s*,",
    re.IGNORECASE,
)
_TSPL_PRINT_LINE_RE = re.compile(rb"^[ \t]*PRINT\b", re.IGNORECASE)
_TSPL_INIT_CMD_RE = re.compile(
    rb"^[ \t]*(?:SIZE|GAP|BLINE|OFFSET|DIRECTION|DENSITY|SPEED|REFERENCE|CODEPAGE|SET|SHIFT|COUNTRY)\b",
    re.IGNORECASE,
)
_TSPL_SIZE_OR_GAP_RE = re.compile(rb"(?mi)^[ \t]*(?:SIZE|GAP)\b")
_TSPL_BODY_START_RE = re.compile(
    rb"^[ \t]*(?:CLS|TEXT|BARCODE|QRCODE|BITMAP|BOX|BAR|DMATRIX|PRINT|REVERSE|ERASE|CIRCLE|DIAGONAL)\b",
    re.IGNORECASE,
)


def detect_raw_language(data: bytes) -> str:
    """检测 RAW 打印指令语言：TSPL / ZPL / CPCL / EPL / ESC-POS / RAW。"""
    from .vault import check_import
    check_import(data)
    if not data:
        return "RAW"
    if b"^XA" in data and b"^XZ" in data:
        return "ZPL"
    if _CPCL_RE.search(data) and re.search(rb"(?mi)^PRINT\b", data):
        return "CPCL"
    if _TSPL_STRONG_RE.search(data) and re.search(rb"(?mi)^PRINT\b", data):
        return "TSPL"
    if _EPL_RE.search(data):
        return "EPL"
    if data.startswith(b"\x1b@") or (b"\x1b" in data[:64] and (b"\x1d" in data or b"\x1b" in data)):
        return "ESC-POS"
    if len(_TSPL_RE.findall(data)) >= 2:
        return "TSPL"
    return "RAW"


def _iter_tspl_chunks(data: bytes):
    """按指令逐块遍历 TSPL 字节流，返回 (start, end, is_bitmap, raw_slice)。

    当遇到 BITMAP x,y,width_bytes,height,mode,<binary> 时，精确跳过 width_bytes * height 字节二进制块，
    防止二进制位图里的换行符或随机字节干扰 PRINT 切分与文本编码嗅探。
    """
    n = len(data)
    pos = 0
    while pos < n:
        # 检查当前位置是否为 BITMAP 指令
        m_bmp = _TSPL_BITMAP_HDR_RE.match(data, pos)
        if m_bmp:
            width_bytes = int(m_bmp.group(1))
            height = int(m_bmp.group(2))
            payload_len = max(0, width_bytes * height)
            end = min(n, m_bmp.end() + payload_len)
            # 消费紧随二进制数据后的行尾换行符
            if end < n and data[end : end + 2] == b"\r\n":
                end += 2
            elif end < n and data[end : end + 1] in (b"\n", b"\r"):
                end += 1
            yield pos, end, True, data[pos:end]
            pos = end
            continue

        nl = data.find(b"\n", pos)
        if nl == -1:
            end = n
        else:
            end = nl + 1
        yield pos, end, False, data[pos:end]
        pos = end


def _decode_text_line_safe(line_bytes: bytes) -> str:
    """安全解码单行 RAW 文本指令：优先 UTF-8，其次 GB18030，最后 UTF-8 replace，绝不回退 latin1 乱码。"""
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return line_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return line_bytes.decode("utf-8", errors="replace")


def _decode_raw_text(chunk: bytes, *, lang: str = "") -> str:
    """解码 RAW 文本指令；TSPL 模式自动跳过二进制 BITMAP 数据块并按 UTF-8/GB18030 安全解码。"""
    if not chunk:
        return ""
    if lang == "TSPL" or b"BITMAP" in chunk or b"bitmap" in chunk:
        text_lines_bytes = [
            raw for _s, _e, is_bmp, raw in _iter_tspl_chunks(chunk) if not is_bmp
        ]
        joined = b"".join(text_lines_bytes)
        for enc in ("utf-8", "gb18030", "gbk"):
            try:
                return joined.decode(enc)
            except UnicodeDecodeError:
                continue
        return "".join(_decode_text_line_safe(lb) for lb in text_lines_bytes)

    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return chunk.decode(enc)
        except UnicodeDecodeError:
            continue
    # 逐行安全解码，避免单个非法字节污染整段中文
    lines = chunk.splitlines(keepends=True)
    return "".join(_decode_text_line_safe(lb) for lb in lines)


def extract_tspl_global_init_header(first_segment: bytes) -> bytes:
    """提取 TSPL 首个标签之前的全局初始化头（SIZE/GAP/DIRECTION/DENSITY/SPEED/REFERENCE/CODEPAGE 等）。"""
    header_lines: list[bytes] = []
    for _s, _e, is_bmp, raw in _iter_tspl_chunks(first_segment):
        if is_bmp:
            break
        stripped = raw.strip()
        if not stripped:
            continue
        if _TSPL_BODY_START_RE.match(raw):
            break
        if _TSPL_INIT_CMD_RE.match(raw):
            header_lines.append(raw)
    return b"".join(header_lines)


def segment_has_tspl_size_or_gap(payload: bytes) -> bool:
    """判断单个 TSPL 标签片段是否已自带 SIZE 或 GAP 初始化定义。"""
    for _s, _e, is_bmp, raw in _iter_tspl_chunks(payload):
        if is_bmp:
            continue
        if _TSPL_SIZE_OR_GAP_RE.match(raw):
            return True
    return False


def split_tspl_labels(data: bytes) -> list[bytes]:
    """按 TSPL 的 PRINT 指令切分为单张标签字节片段（跳过 BITMAP 二进制负载），原序拼接逐字节一致。"""
    segments: list[bytes] = []
    seg_start = 0
    found_print = False

    for _start, end, is_bmp, raw in _iter_tspl_chunks(data):
        if not is_bmp and _TSPL_PRINT_LINE_RE.match(raw):
            found_print = True
            seg = data[seg_start:end]
            if seg:
                segments.append(seg)
            seg_start = end

    if not found_print:
        return [data] if data.strip() else []

    if seg_start < len(data):
        tail = data[seg_start:]
        if segments and not tail.strip():
            segments[-1] = segments[-1] + tail
        elif tail.strip():
            segments.append(tail)
    return segments


def concat_raw_records(records: Sequence[WaybillRecord]) -> bytes:
    """按给定顺序拼接 RAW 记录字节流；若重排后首张 TSPL 标签缺少 SIZE/GAP，自动注入保留的全局初始化头。"""
    chunks: list[bytes] = []
    active_tspl_header: bytes = b""
    from .vault import check_import

    for rec in records:
        payload = rec.raw_payload
        if not payload:
            continue
        check_import(payload)
        if (rec.raw_lang or "").upper() == "TSPL":
            has_setup = segment_has_tspl_size_or_gap(payload)
            if has_setup:
                seg_hdr = extract_tspl_global_init_header(payload)
                if seg_hdr:
                    active_tspl_header = seg_hdr
                elif rec.raw_init_header:
                    active_tspl_header = rec.raw_init_header
            else:
                init_hdr = rec.raw_init_header
                if init_hdr and (not chunks or init_hdr != active_tspl_header):
                    chunks.append(init_hdr)
                    active_tspl_header = init_hdr
        chunks.append(payload)

    return b"".join(chunks)


def split_zpl_labels(data: bytes) -> list[bytes]:
    """按 ZPL 的 ^XA ... ^XZ 切分为单张标签字节片段，拼接回原序逐字节一致。"""
    matches = list(re.finditer(rb"\^XA.*?\^XZ(?:[ \t]*\r?\n)?", data, re.DOTALL))
    if not matches:
        return [data] if data.strip() else []
    segments: list[bytes] = []
    cursor = 0
    for idx, m in enumerate(matches):
        seg_start = cursor if idx == 0 or cursor == m.start() else cursor
        seg = data[seg_start : m.end()]
        segments.append(seg)
        cursor = m.end()
    if cursor < len(data):
        tail = data[cursor:]
        if segments and not tail.strip():
            segments[-1] = segments[-1] + tail
        elif tail.strip():
            segments.append(tail)
    return segments


def split_cpcl_labels(data: bytes) -> list[bytes]:
    matches = list(re.finditer(rb"(?mi)^[ \t]*PRINT[^\r\n]*(?:\r?\n|$)", data))
    if not matches:
        return [data] if data.strip() else []
    segments: list[bytes] = []
    start = 0
    for m in matches:
        segments.append(data[start : m.end()])
        start = m.end()
    if start < len(data) and segments:
        segments[-1] += data[start:]
    return segments


def split_epl_labels(data: bytes) -> list[bytes]:
    matches = list(re.finditer(rb"(?m)^P\d+(?:,\d+)?[ \t]*(?:\r?\n|$)", data))
    if not matches:
        return [data] if data.strip() else []
    segments: list[bytes] = []
    start = 0
    for m in matches:
        segments.append(data[start : m.end()])
        start = m.end()
    if start < len(data) and segments:
        segments[-1] += data[start:]
    return segments


def split_raw_labels(data: bytes, lang: str) -> list[bytes]:
    if lang == "TSPL":
        return split_tspl_labels(data)
    if lang == "ZPL":
        return split_zpl_labels(data)
    if lang == "CPCL":
        return split_cpcl_labels(data)
    if lang == "EPL":
        return split_epl_labels(data)
    return [data] if data else []


class PrinterFields(NamedTuple):
    glyphs: list[GlyphItem]
    codes: list[str]
    secondary: list[tuple[str, str]]

    def choice(self, current):
        lines = [" ".join(g.text for _, g in row)
                 for _, row in _group_visual_lines(list(enumerate(self.glyphs)))]
        symbols = linear_numbers((value, "raw") for value in self.codes)
        result = decide(lines, symbols, runs=(g.text for g in self.glyphs),
                        matrix=matrix_checks(self.secondary), current=current)
        return result, symbols


def _extract_tspl_glyphs(text: str) -> PrinterFields:
    glyphs: list[GlyphItem] = []
    barcodes: list[str] = []
    other: list[tuple[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        # TEXT x,y,"font",rot,x-mul,y-mul,"content"
        m_txt = re.match(
            r'^TEXT\s+(\d+)\s*,\s*(\d+)\s*,\s*"[^"]*"\s*,\s*\d+\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*"(.*)"\s*$',
            s,
            re.IGNORECASE,
        )
        if m_txt:
            x, y = float(m_txt.group(1)), float(m_txt.group(2))
            ymul = max(1, int(m_txt.group(4)))
            content = m_txt.group(5).strip()
            if content:
                glyphs.append(GlyphItem(text=content, x=x, y=y, font_size=12.0 * ymul, raw_text=content))
            continue
        # BARCODE x,y,"type",height,human,rot,narrow,wide,"content"
        m_bc = re.match(r'^BARCODE\s+(\d+)\s*,\s*(\d+)\s*,\s*"([^"]+)"\s*,.*?"([^"]+)"\s*$', s, re.I)
        if m_bc:
            content = m_bc[4].strip()
            kind = m_bc[3].strip().upper()
            if content and kind in {"128", "128M", "39", "93", "25", "CODA"}:
                barcodes.append(content)
                glyphs.append(GlyphItem(text=content, x=float(m_bc[1]), y=float(m_bc[2]), font_size=12.0))
            elif content:
                other.append((content, kind))
            continue
        m = re.match(r'^(QRCODE|DMATRIX)\s+\d+\s*,\s*\d+\s*,.*?"([^"]+)"\s*$', s, re.I)
        if m:
            other.append((m[2].strip(), "QRCode" if m[1].upper()=="QRCODE" else "DataMatrix"))
    return PrinterFields(glyphs, barcodes, other)


def _extract_zpl_glyphs(text: str) -> PrinterFields:
    glyphs: list[GlyphItem] = []
    barcodes: list[str] = []
    other: list[tuple[str, str]] = []
    cur_x, cur_y, cur_fs = 0.0, 0.0, 24.0
    barcode_kind = ""
    token_re = re.compile(
        r"\^FO(\d+),(\d+)"
        r"|\^CF[A-Z0-9]?,(\d+)"
        r"|\^A[A-Z0-9@][A-Z]?,(\d+)"
        r"|\^(B[0-9A-XZ])"
        r"|\^F[DV](.*?)\^FS",
        re.DOTALL,
    )
    for m in token_re.finditer(text):
        if m.group(1) is not None:
            cur_x, cur_y = float(m.group(1)), float(m.group(2))
            barcode_kind = ""
        elif m.group(3) is not None:
            cur_fs = float(m.group(3))
        elif m.group(4) is not None:
            cur_fs = float(m.group(4))
        elif m.group(5) is not None:
            barcode_kind = m.group(5)
        elif m.group(6) is not None:
            content = m.group(6).strip()
            if content and (not barcode_kind or barcode_kind in {"B3", "BC", "BA", "B2", "BK"}):
                if barcode_kind:
                    barcodes.append(content)
                glyphs.append(GlyphItem(text=content, x=cur_x, y=cur_y, font_size=cur_fs, raw_text=content))
            elif content:
                kind = {"BQ": "QRCode", "BX": "DataMatrix", "B7": "PDF417"}.get(barcode_kind, barcode_kind)
                other.append((content, kind))
            barcode_kind = ""
    return PrinterFields(glyphs, barcodes, other)


# Only direct, ordinary parcel symbols. Retail and serial-container payloads
# must never become shipping numbers merely because their digits fit a rule.
_CPCL_LINEAR = {"128", "39", "F39", "93", "I2OF5", "CODABAR"}
_EPL_LINEAR = {"1", "1A", "1B", "1C", "3", "9", "2", "K"}


def _extract_generic_raw_glyphs(text: str, lang: str) -> PrinterFields:
    glyphs: list[GlyphItem] = []
    barcodes: list[str] = []
    other: list[tuple[str, str]] = []
    y_cursor = 20.0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if lang == "CPCL":
            m_t = re.match(r"^(?:TEXT|T)\s+\S+\s+\S+\s+(\d+)\s+(\d+)\s+(.+)$", s, re.IGNORECASE)
            if m_t:
                glyphs.append(GlyphItem(text=m_t.group(3).strip(), x=float(m_t.group(1)), y=float(m_t.group(2)), font_size=14.0))
                continue
            m_b = re.match(r"^(?:V?BARCODE|V?B)\s+(\S+)\s+\d+\s+\d+\s+\d+\s+(\d+)\s+(\d+)\s+(.+)$", s, re.I)
            if m_b:
                kind, x, y, val = m_b.groups()
                kind, val = kind.upper(), val.strip()
                if kind in _CPCL_LINEAR:
                    barcodes.append(val)
                    glyphs.append(GlyphItem(text=val, x=float(x), y=float(y), font_size=14.0))
                else:
                    other.append((val, kind))
        elif lang == "EPL":
            m_a = re.match(r'^A(\d+),(\d+),.*?"(.*)"$', s)
            if m_a:
                glyphs.append(GlyphItem(text=m_a.group(3).strip(), x=float(m_a.group(1)), y=float(m_a.group(2)), font_size=14.0))
                continue
            m_b = re.match(r'^B(\d+),(\d+),\d+,([^,]+),.*?"(.*)"$', s)
            if m_b:
                x, y, kind, val = m_b.groups()
                kind, val = kind.strip().upper(), val.strip()
                if kind in _EPL_LINEAR:
                    barcodes.append(val)
                    glyphs.append(GlyphItem(text=val, x=float(x), y=float(y), font_size=14.0))
                else:
                    other.append((val, kind))
        else:
            cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", s).strip()
            if len(cleaned) >= 2:
                glyphs.append(GlyphItem(text=cleaned, x=10.0, y=y_cursor, font_size=12.0))
                y_cursor += 18.0
    return PrinterFields(glyphs, barcodes, other)


def printer_fields(text: str, lang: str) -> PrinterFields:
    if lang == "TSPL":
        return _extract_tspl_glyphs(text)
    if lang == "ZPL":
        return _extract_zpl_glyphs(text)
    if lang in {"CPCL", "EPL", "ESC-POS"}:
        return _extract_generic_raw_glyphs(text, lang)
    return PrinterFields([], [], [])


def original_number_issue(rec: WaybillRecord) -> bool:
    """Compare a queued RAW job without assigning a number or altering bytes."""
    text = _decode_raw_text(rec.raw_payload, lang=rec.raw_lang)
    fields = printer_fields(text, rec.raw_lang)
    current = canonical(rec.tracking_no)
    choice, _ = fields.choice(current)
    if choice.conflict or choice.number and current != choice.number:
        return True
    return bool(current and not choice.number and any(canonical(v) == current for v, _ in fields.secondary))


def _parse_single_raw_label(
    payload: bytes,
    lang: str,
    *,
    source_file: str,
    label_idx: int,
    source_path: str,
    source_job: str,
    file_sha256: str = "",
    raw_init_header: bytes = b"",
    fields: PrinterFields | None = None,
) -> WaybillRecord:
    if fields is None:
        fields = printer_fields(_decode_raw_text(payload, lang=lang), lang)
    glyphs, barcodes = fields.glyphs, fields.codes
    if glyphs or barcodes:
        rec = parse_page(
            glyphs,
            source_file=source_file,
            page_num=label_idx,
            source_path=source_path,
            source_job=source_job,
        )
        choice, eligible = fields.choice(rec.tracking_no)
        printed = rec.tracking_no.upper()
        if barcodes:
            _, bc_tn, bc_carrier = select_best_tracking_from_barcodes(eligible)
            if bc_tn:
                rec.tracking_no = bc_tn
                if printed != bc_tn or rec.carrier in ("", "待确认", "未知"):
                    rec.carrier = bc_carrier
                rec.review_reasons = [
                    r for r in rec.review_reasons if r not in ("缺失运单号", "快递待确认/未知")
                ]
            elif not rec.tracking_no:
                rec.add_review_reason("条码未匹配合法运单规则")
        if choice.conflict or (printed and printed != choice.parent and eligible and printed not in eligible):
            rec.add_review_reason(NUMBER_CONFLICT)
        rec.source_format = "RAW"
        rec.raw_lang = lang
        rec.raw_payload = payload
        rec.raw_init_header = raw_init_header
        rec.parse_method = "raw"
        if file_sha256:
            rec.file_sha256 = file_sha256
            rec.source_hash = file_sha256
            rec.page_id = make_page_id(file_sha256, label_idx - 1)
        tag = f"RAW/{lang}"
        rec.remark = f"{tag}; {rec.remark}" if rec.remark else tag
        apply_safety_review_policy(rec)
        return rec

    # 不认识或无可提取文本的 RAW：整件保留为「RAW 未解析」，默认取消勾选且需人工确认
    rec = WaybillRecord(
        source_file=source_file,
        page=label_idx,
        page_index=label_idx,
        carrier="RAW 未解析",
        tracking_no="",
        source_path=source_path,
        source_job=source_job or source_file,
        source_format="RAW",
        raw_lang=lang,
        raw_payload=payload,
        raw_init_header=raw_init_header,
        parse_method="raw",
        file_sha256=file_sha256,
        source_hash=file_sha256,
        page_id=make_page_id(file_sha256, label_idx - 1) if file_sha256 else "",
        remark="RAW 未解析（支持原样转发打印）",
    )
    apply_safety_review_policy(rec)
    return rec


def parse_raw_bytes(
    data: bytes,
    *,
    source_file: str,
    source_path: str = "",
    source_job: str = "",
    file_sha256: str = "",
) -> list[WaybillRecord]:
    """识别并切分 RAW 打印机指令字节流为多条 WaybillRecord。"""
    sha = file_sha256 or (hashlib.sha256(data).hexdigest() if data else "")
    if not data:
        rec = WaybillRecord(
            source_file=source_file,
            source_path=source_path,
            source_job=source_job or source_file,
            page="",
            page_index=0,
            carrier="RAW 未解析",
            source_format="RAW",
            raw_lang="RAW",
            remark="空文件",
        )
        apply_safety_review_policy(rec)
        return [rec]

    lang = detect_raw_language(data)
    if lang == "RAW":
        rec = WaybillRecord(
            source_file=source_file,
            page=1,
            page_index=1,
            carrier="RAW 未解析",
            source_path=source_path,
            source_job=source_job or source_file,
            source_format="RAW",
            raw_lang="RAW",
            raw_payload=data,
            parse_method="raw",
            file_sha256=sha,
            source_hash=sha,
            page_id=make_page_id(sha, 0),
            remark="RAW 未解析（支持原样转发打印）",
        )
        apply_safety_review_policy(rec)
        return [rec]

    segments = split_raw_labels(data, lang)
    tspl_global_header = extract_tspl_global_init_header(segments[0]) if (lang == "TSPL" and segments) else b""

    records: list[WaybillRecord] = []
    for idx, seg in enumerate(segments, start=1):
        records.append(
            _parse_single_raw_label(
                seg,
                lang,
                source_file=source_file,
                label_idx=idx,
                source_path=source_path,
                source_job=source_job or source_file,
                file_sha256=sha,
                raw_init_header=tspl_global_header,
            )
        )
    return records

def read_tspl_goods(record: WaybillRecord, *, enable_ocr: bool, defer_ocr: bool=False) -> bool:
    """仅识别未压缩模式 0 的独立位图。只读原始指令，不参与拼版。"""
    if (record.raw_lang!="TSPL" or record.items or record.manual_verified or record.erp_product
            or not record.raw_payload):
        return False
    from PIL import Image,ImageOps
    from .image_xps import _run_adaptive_roi_ocr,_ocr_items_to_lines
    from .mdparse import parse_product_items
    lines=[]
    attempted=False
    size=0
    for _,_,image,chunk in _iter_tspl_chunks(record.raw_payload):
        if not image:
            continue
        header=_TSPL_BITMAP_HDR_RE.match(chunk)
        w,h=int(header[1]),int(header[2])
        length=w*h
        if (not (16<=w<=512 and 30<=h<=4096 and length<=len(chunk)-header.end())
                or header[0].split(b",")[-2].strip()!=b"0"):
            continue
        if not enable_ocr or defer_ocr:
            if enable_ocr:
                record._needs_ocr_backfill=True
            record.product_issue="待补识别" if enable_ocr else "位图商品需启用本地识别"
            return False
        size+=length
        if size>3000000:
            record.product_issue="位图过大，请核对原件"
            return False
        attempted=True
        img=Image.frombytes("1",(w*8,h),chunk[header.end():header.end()+length]).convert("L")
        if img.resize((1,1)).getpixel((0,0))<128:
            img=ImageOps.invert(img)
        if h>w*8:
            img=img.crop((0,int(h*.46),img.width,h))
        from .ocr_engine import get_default_ocr_manager
        revision=get_default_ocr_manager().cache_identity()
        result=_run_adaptive_roi_ocr(img.convert("RGB"))
        if not result.ok:
            record.product_issue="商品识别失败，可重试"
            return False
        for line in _ocr_items_to_lines(result.items):
            items,_=parse_product_items([line],tracking_no=record.tracking_no)
            lines.extend(i for i in items if i.name and (i.sku or i.quantity))
    if not lines:
        if attempted:
            record.product_issue="图片商品区没读清，请核对原件"
        return False
    record.items=lines
    record.product_info="；".join(i.text for i in lines)
    record.sku=",".join(dict.fromkeys(i.sku for i in lines if i.sku))
    record.product_issue=""
    if h <= w*8 and length == size:
        from .page_evidence import remember_strip
        remember_strip(record,img,result,revision)
    record.product_source="TSPL 局部识别"
    return True
