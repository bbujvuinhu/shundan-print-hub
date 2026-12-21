"""XPS 聚合并按新顺序重写模块。

支持跨多个来源作业（含 MXDC 分片 XPS 与 OpenXPS），按指定页序合成一个全新的标准 MS XPS 文档：
- 重建 FixedDocumentSequence.fdseq / Documents/1/FixedDocument.fdoc / Pages/{i}.fpage
- 复制每页依赖的字体 (.odttf/.ttf)、图片 (.jpg/.png/.tif/.wdp)、资源字典 (.dict) 及 PrintTicket
- 按来源作业路径隔离资源目录，彻底解决跨作业同名资源冲突，同时严格保留 .odttf 的 GUID 文件名（满足 XPS 字体反混淆规范）
- 保留每页原始纸张尺寸（FixedPage Width/Height 及 PageContent Width/Height）
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .mdparse import PIECE_ENTRY_RE, _order_fpages_by_fdoc, read_file_shared
from .print_settings import PrinterPrintSettings, mm_to_dips, mm_to_microns

MSXPS_NS = "http://schemas.microsoft.com/xps/2005/06"
OPENXPS_NS = "http://schemas.openxps.org/oxps/v1.0"
RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

REL_FIXED_REP = f"{MSXPS_NS}/fixedrepresentation"
REL_REQUIRED_RES = f"{MSXPS_NS}/required-resource"
REL_PRINTTICKET = f"{MSXPS_NS}/printticket"

_OXPS_REPLACEMENTS = (
    (OPENXPS_NS + "/documentstructure", MSXPS_NS + "/documentstructure"),
    (OPENXPS_NS + "/printticket", MSXPS_NS + "/printticket"),
    (OPENXPS_NS + "/required-resource", MSXPS_NS + "/required-resource"),
    (OPENXPS_NS + "/thumbnail", MSXPS_NS + "/thumbnail"),
    (OPENXPS_NS + "/storyfragments", MSXPS_NS + "/storyfragments"),
    (OPENXPS_NS, MSXPS_NS),
)

# 匹配 XPS XML 中引用外部部件的属性
_URI_ATTR_RE = re.compile(
    r'\b(FontUri|ImageSource|Source|ColorContext)\s*=\s*"([^"]+)"'
)
_FIXEDPAGE_DIM_RE = re.compile(
    r"<(?:\w+:)?FixedPage\b([^>]+)>", re.IGNORECASE | re.DOTALL
)
_WIDTH_RE = re.compile(r'\bWidth\s*=\s*"([^"]+)"')
_HEIGHT_RE = re.compile(r'\bHeight\s*=\s*"([^"]+)"')

CONTENT_TYPE_BY_EXT: dict[str, str] = {
    ".rels": "application/vnd.openxmlformats-package.relationships+xml",
    ".fdseq": "application/vnd.ms-package.xps-fixeddocumentsequence+xml",
    ".fdoc": "application/vnd.ms-package.xps-fixeddocument+xml",
    ".fpage": "application/vnd.ms-package.xps-fixedpage+xml",
    ".dict": "application/vnd.ms-package.xps-resourcedictionary+xml",
    ".odttf": "application/vnd.ms-package.obfuscated-opentype",
    ".ttf": "application/vnd.ms-opentype",
    ".otf": "application/vnd.ms-opentype",
    ".ttc": "application/vnd.ms-opentype",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".wdp": "image/vnd.ms-photo",
    ".hdp": "image/vnd.ms-photo",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".icc": "application/vnd.ms-color.iccprofile",
    ".icm": "application/vnd.ms-color.iccprofile",
    ".xml": "application/vnd.ms-printing.printticket+xml",
}


@dataclass(frozen=True)
class PageSpec:
    """指定要写入目标 XPS 的一个来源页（1-based 页号）。"""

    source_path: str | Path
    page_index: int  # 1-based
    layout: dict | None = None
    expected_sha: str = ""


class _SourceXpsArchive:
    """读取并缓存单个源 XPS 文件的逻辑部件（自动拼接分片）。"""

    def __init__(self, path: Path):
        self.path = path
        data = read_file_shared(path)
        self._original = data
        bio = io.BytesIO(data)
        if not zipfile.is_zipfile(bio):
            raise ValueError(f"不是有效的 XPS/ZIP 文件: {path}")
        bio.seek(0)
        self.parts: dict[str, bytes] = {}
        self.lower_map: dict[str, str] = {}
        self.content_types: dict[str, str] = {}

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

            for part_name, entries in pieces.items():
                entries.sort(key=lambda item: item[0])
                norm = posixpath.normpath(part_name.lstrip("/"))
                raw = b"".join(zf.read(en) for _, en in entries)
                self.parts[norm] = raw
                self.lower_map[norm.lower()] = norm

            fpage_parts = [k for k in self.parts if k.lower().endswith(".fpage")]
            if not fpage_parts:
                raise ValueError(f"XPS 中未找到任何页面: {path}")
            # 用与 mdparse 完全一致的页序
            self.ordered_fpages = [
                resolved
                for p in _order_fpages_by_fdoc(
                    zf,
                    pieces,
                    [k for k in pieces if k.lower().endswith(".fpage")],
                )
                if (resolved := self.resolve_key(p)) is not None
            ]

        self._parse_content_types()

    @property
    def sha(self):
        import hashlib
        if not hasattr(self,"_sha"):
            self._sha = hashlib.sha256(self._original).hexdigest()
        return self._sha

    def resolve_key(self, raw_path: str) -> str | None:
        cleaned = posixpath.normpath(raw_path.lstrip("/"))
        return self.lower_map.get(cleaned.lower())

    def get_bytes(self, raw_path: str) -> bytes | None:
        key = self.resolve_key(raw_path)
        return self.parts.get(key) if key else None

    def _parse_content_types(self) -> None:
        ct_bytes = self.get_bytes("[Content_Types].xml")
        if not ct_bytes:
            return
        try:
            root = ET.fromstring(ct_bytes)
        except ET.ParseError:
            return
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "Override":
                pn = elem.attrib.get("PartName", "").lstrip("/")
                ct = elem.attrib.get("ContentType", "")
                if pn and ct:
                    self.content_types[posixpath.normpath(pn).lower()] = ct

    def get_content_type(self, part_key: str) -> str:
        ct = self.content_types.get(part_key.lower())
        if ct:
            return ct
        ext = posixpath.splitext(part_key)[1].lower()
        return CONTENT_TYPE_BY_EXT.get(ext, "application/octet-stream")

    def get_rels_for_part(self, part_key: str) -> list[tuple[str, str]]:
        """返回指定部件的 .rels 中 (normalized_target, normalized_rel_type) 列表。"""
        d = posixpath.dirname(part_key)
        base = posixpath.basename(part_key)
        rels_path = posixpath.join(d, "_rels", f"{base}.rels") if d else f"_rels/{base}.rels"
        rels_bytes = self.get_bytes(rels_path)
        if not rels_bytes:
            return []
        try:
            root = ET.fromstring(rels_bytes)
        except ET.ParseError:
            return []
        results: list[tuple[str, str]] = []
        for elem in root.iter():
            if elem.tag.rsplit("}", 1)[-1] != "Relationship":
                continue
            target = elem.attrib.get("Target", "").strip()
            rtype = elem.attrib.get("Type", "").strip()
            if not target:
                continue
            resolved = _resolve_uri(part_key, target)
            for old, new in _OXPS_REPLACEMENTS:
                rtype = rtype.replace(old, new)
            results.append((resolved, rtype))
        return results

    def get_page_part(self, page_index_1based: int) -> str:
        idx = page_index_1based - 1
        if idx < 0 or idx >= len(self.ordered_fpages):
            raise IndexError(
                f"页号 {page_index_1based} 超出范围 (1..{len(self.ordered_fpages)}): {self.path.name}"
            )
        return self.ordered_fpages[idx]


def _resolve_uri(base_part: str, uri: str) -> str:
    """将绝对或相对 XPS URI 解析为规范化的包内路径（无前导斜杠）。"""
    clean = uri.split("#", 1)[0].strip()
    if clean.startswith("/"):
        return posixpath.normpath(clean.lstrip("/"))
    base_dir = posixpath.dirname(base_part)
    return posixpath.normpath(posixpath.join(base_dir, clean))


def _normalize_oxps_text(text: str) -> str:
    for old, new in _OXPS_REPLACEMENTS:
        if old in text:
            text = text.replace(old, new)
    return text


def _extract_page_dimensions(fpage_text: str) -> tuple[str | None, str | None]:
    m = _FIXEDPAGE_DIM_RE.search(fpage_text)
    if not m:
        return None, None
    attrs = m.group(1)
    wm = _WIDTH_RE.search(attrs)
    hm = _HEIGHT_RE.search(attrs)
    return (wm.group(1) if wm else None), (hm.group(1) if hm else None)


def _xml_escape(val: str) -> str:
    return (
        val.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _build_rels_xml(entries: Sequence[tuple[str, str]]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<Relationships xmlns="{RELS_NS}">',
    ]
    for idx, (target, rtype) in enumerate(entries):
        t = target if target.startswith("/") else "/" + target
        lines.append(
            f'  <Relationship Target="{_xml_escape(t)}" Id="R{idx}" Type="{_xml_escape(rtype)}" />'
        )
    lines.append("</Relationships>")
    return "\n".join(lines).encode("utf-8")


def _build_content_types_xml(part_types: dict[str, str]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<Types xmlns="{CT_NS}">',
    ]
    for part_path in sorted(part_types.keys()):
        pn = part_path if part_path.startswith("/") else "/" + part_path
        ct = part_types[part_path]
        lines.append(
            f'  <Override PartName="{_xml_escape(pn)}" ContentType="{_xml_escape(ct)}" />'
        )
    lines.append("</Types>")
    return "\n".join(lines).encode("utf-8")


def build_print_ticket_xml(settings: PrinterPrintSettings) -> bytes:
    """根据打印设置生成标准 MS PrintSchema PrintTicket XML（PageMediaSize / Orientation / Copies）。"""
    psf_ns = "http://schemas.microsoft.com/windows/2003/08/printing/printschemaframework"
    psk_ns = "http://schemas.microsoft.com/windows/2003/08/printing/printschemakeywords"
    xsi_ns = "http://www.w3.org/2001/XMLSchema-instance"
    xsd_ns = "http://www.w3.org/2001/XMLSchema"

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<psf:PrintTicket version="1" xmlns:psf="{psf_ns}" xmlns:psk="{psk_ns}" '
        f'xmlns:xsi="{xsi_ns}" xmlns:xsd="{xsd_ns}">',
    ]

    eff = settings.effective_paper_mm()
    if eff is not None:
        w_mm, h_mm = eff
        w_um = mm_to_microns(w_mm)
        h_um = mm_to_microns(h_mm)
        lines.extend([
            '  <psf:Feature name="psk:PageMediaSize">',
            '    <psf:Option name="psk:CustomMediaSize">',
            '      <psf:ScoredProperty name="psk:MediaSizeWidth">',
            f'        <psf:Value xsi:type="xsd:integer">{w_um}</psf:Value>',
            '      </psf:ScoredProperty>',
            '      <psf:ScoredProperty name="psk:MediaSizeHeight">',
            f'        <psf:Value xsi:type="xsd:integer">{h_um}</psf:Value>',
            '      </psf:ScoredProperty>',
            '    </psf:Option>',
            '  </psf:Feature>',
        ])

    ori_opt = "psk:Landscape" if settings.orientation == "landscape" else "psk:Portrait"
    lines.extend([
        '  <psf:Feature name="psk:PageOrientation">',
        f'    <psf:Option name="{ori_opt}" />',
        '  </psf:Feature>',
    ])

    copies = max(1, int(settings.copies or 1))
    lines.extend([
        '  <psf:ParameterInit name="psk:JobCopiesAllDocuments">',
        f'    <psf:Value xsi:type="xsd:integer">{copies}</psf:Value>',
        '  </psf:ParameterInit>',
        '</psf:PrintTicket>',
    ])
    return "\n".join(lines).encode("utf-8")


def _apply_page_layout_transform(
    fpage_text: str,
    orig_w: str | None,
    orig_h: str | None,
    settings: PrinterPrintSettings,
) -> tuple[str, str | None, str | None]:
    """根据打印设置对单页 FixedPage 应用纸张尺寸、方向、缩放和 X/Y 偏移。"""
    eff_mm = settings.effective_paper_mm()
    has_offset = abs(settings.offset_x_mm) > 0.01 or abs(settings.offset_y_mm) > 0.01
    is_landscape = settings.orientation == "landscape"
    is_fit = settings.scale_mode == "fit"

    if eff_mm is None and not has_offset and not is_landscape and not is_fit:
        return fpage_text, orig_w, orig_h

    try:
        ow = float(orig_w) if orig_w else 287.24
        oh = float(orig_h) if orig_h else 491.34
    except ValueError:
        ow, oh = 287.24, 491.34

    if eff_mm is not None:
        tw = mm_to_dips(eff_mm[0])
        th = mm_to_dips(eff_mm[1])
    else:
        tw, th = ow, oh

    if is_landscape and th > tw:
        tw, th = th, tw

    tx = mm_to_dips(settings.offset_x_mm)
    ty = mm_to_dips(settings.offset_y_mm)

    if is_fit and ow > 0 and oh > 0:
        sx = tw / ow
        sy = th / oh
        scale = min(sx, sy)
        # 适应纸张时居中并叠加用户偏移
        tx += (tw - ow * scale) / 2.0
        ty += (th - oh * scale) / 2.0
    else:
        scale = 1.0

    new_w_str = f"{tw:.2f}"
    new_h_str = f"{th:.2f}"

    m_open = _FIXEDPAGE_DIM_RE.search(fpage_text)
    if not m_open:
        return fpage_text, new_w_str, new_h_str

    # 替换 FixedPage 开标签的 Width / Height
    open_tag = m_open.group(0)
    if _WIDTH_RE.search(open_tag):
        open_tag = _WIDTH_RE.sub(f'Width="{new_w_str}"', open_tag, count=1)
    else:
        open_tag = open_tag[:-1] + f' Width="{new_w_str}">'
    if _HEIGHT_RE.search(open_tag):
        open_tag = _HEIGHT_RE.sub(f'Height="{new_h_str}"', open_tag, count=1)
    else:
        open_tag = open_tag[:-1] + f' Height="{new_h_str}">'

    need_matrix = abs(scale - 1.0) > 1e-4 or abs(tx) > 1e-3 or abs(ty) > 1e-3
    if not need_matrix:
        updated = fpage_text[: m_open.start()] + open_tag + fpage_text[m_open.end() :]
        return updated, new_w_str, new_h_str

    close_idx = fpage_text.rfind("</FixedPage>")
    if close_idx < 0:
        updated = fpage_text[: m_open.start()] + open_tag + fpage_text[m_open.end() :]
        return updated, new_w_str, new_h_str

    body = fpage_text[m_open.end() : close_idx]
    # 保持 <FixedPage.Resources> 在 FixedPage 直接子级，其余内容包在 RenderTransform Canvas 内
    res_m = re.search(r"<FixedPage\.Resources>.*?</FixedPage\.Resources>", body, re.DOTALL)
    matrix_str = f"{scale:.5f},0,0,{scale:.5f},{tx:.2f},{ty:.2f}"
    if res_m:
        res_block = res_m.group(0)
        other_body = body[: res_m.start()] + body[res_m.end() :]
        wrapped = f'{res_block}\n  <Canvas RenderTransform="{matrix_str}">\n{other_body}\n  </Canvas>\n'
    else:
        wrapped = f'\n  <Canvas RenderTransform="{matrix_str}">\n{body}\n  </Canvas>\n'

    updated = fpage_text[: m_open.start()] + open_tag + wrapped + fpage_text[close_idx:]
    return updated, new_w_str, new_h_str


def build_reordered_xps_bytes(
    pages: Sequence[PageSpec],
    *,
    print_settings: PrinterPrintSettings | None = None,
    apply_geometry: bool = True,
) -> bytes:
    """将指定来源页按顺序合并为一个全新的标准 MS XPS 字节流。

    单一职责契约：
    - XPS 原生通道：传 print_settings=cfg, apply_geometry=True，写入 Job_PT.xml 与页面几何变换；
    - GDI 兼容/回退通道：传 apply_geometry=False（或 print_settings=None），仅做无损页面合并保序，
      绝不提前烘焙偏移、缩放与多份复制，避免与 GDI 通道双重叠加。
    """
    if not pages:
        raise ValueError("没有可写入的页面")

    effective_settings = print_settings if apply_geometry else None

    archive_cache: dict[Path, _SourceXpsArchive] = {}
    source_id_map: dict[Path, str] = {}

    def get_archive(raw_path: str | Path) -> tuple[_SourceXpsArchive, str]:
        p = Path(raw_path).resolve()
        if p not in archive_cache:
            archive_cache[p] = _SourceXpsArchive(p)
            source_id_map[p] = f"s{len(source_id_map) + 1:03d}"
        return archive_cache[p], source_id_map[p]

    # 输出包内容：part_path (无前导 /) -> bytes
    out_parts: dict[str, bytes] = {}
    out_content_types: dict[str, str] = {}

    # 映射：(src_id, orig_part_key_lower) -> new_part_path (无前导 /)
    resource_remap: dict[tuple[str, str], str] = {}
    used_target_paths: set[str] = set()

    def allocate_resource_path(src_id: str, orig_key: str) -> str:
        """为来源资源分配隔离的目标路径。对 .odttf 严格保留原始 GUID 文件名。"""
        cache_key = (src_id, orig_key.lower())
        if cache_key in resource_remap:
            return resource_remap[cache_key]

        ext = posixpath.splitext(orig_key)[1].lower()
        base = posixpath.basename(orig_key)

        if ext in (".odttf", ".ttf", ".otf", ".ttc"):
            candidate = f"Documents/1/Resources/Fonts/{src_id}/{base}"
            if candidate.lower() in used_target_paths:
                h = hashlib.md5(orig_key.encode("utf-8")).hexdigest()[:8]
                candidate = f"Documents/1/Resources/Fonts/{src_id}/{h}/{base}"
        elif ext in (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".wdp", ".hdp", ".bmp", ".gif"):
            candidate = f"Documents/1/Resources/Images/{src_id}/{base}"
            if candidate.lower() in used_target_paths:
                h = hashlib.md5(orig_key.encode("utf-8")).hexdigest()[:8]
                candidate = f"Documents/1/Resources/Images/{src_id}/{h}_{base}"
        elif ext == ".dict":
            candidate = f"Resources/{src_id}/{base}"
            if candidate.lower() in used_target_paths:
                h = hashlib.md5(orig_key.encode("utf-8")).hexdigest()[:8]
                candidate = f"Resources/{src_id}/{h}_{base}"
        elif ext == ".xml" or "printticket" in orig_key.lower() or "metadata" in orig_key.lower():
            candidate = f"Metadata/{src_id}/{base}"
            if candidate.lower() in used_target_paths:
                h = hashlib.md5(orig_key.encode("utf-8")).hexdigest()[:8]
                candidate = f"Metadata/{src_id}/{h}_{base}"
        else:
            candidate = f"Documents/1/Resources/Other/{src_id}/{base}"
            if candidate.lower() in used_target_paths:
                h = hashlib.md5(orig_key.encode("utf-8")).hexdigest()[:8]
                candidate = f"Documents/1/Resources/Other/{src_id}/{h}_{base}"

        resource_remap[cache_key] = candidate
        used_target_paths.add(candidate.lower())
        return candidate

    def copy_resource(
        arch: _SourceXpsArchive,
        src_id: str,
        orig_raw_path: str,
    ) -> str | None:
        """复制单个资源及其递归依赖（如 .dict 内部引用的图片/字体），返回新路径。"""
        orig_key = arch.resolve_key(orig_raw_path)
        if not orig_key:
            return None
        cache_key = (src_id, orig_key.lower())
        already_copied = cache_key in resource_remap
        new_path = allocate_resource_path(src_id, orig_key)
        if already_copied and new_path in out_parts:
            return new_path

        raw_bytes = arch.parts[orig_key]
        ct = arch.get_content_type(orig_key)
        ext = posixpath.splitext(orig_key)[1].lower()

        if ext == ".dict":
            # 资源字典是 XML：规范命名空间并递归重写其内部 URI 引用
            text = _normalize_oxps_text(raw_bytes.decode("utf-8"))
            nested_rels: list[tuple[str, str]] = []

            def _replace_dict_uri(m: re.Match[str]) -> str:
                attr, val = m.group(1), m.group(2)
                resolved = _resolve_uri(orig_key, val)
                mapped = copy_resource(arch, src_id, resolved)
                if mapped:
                    nested_rels.append((mapped, REL_REQUIRED_RES))
                    return f'{attr}="/{mapped}"'
                return m.group(0)

            text = _URI_ATTR_RE.sub(_replace_dict_uri, text)
            for rel_target, rel_type in arch.get_rels_for_part(orig_key):
                mapped = copy_resource(arch, src_id, rel_target)
                if mapped:
                    nested_rels.append((mapped, rel_type))

            out_parts[new_path] = text.encode("utf-8")
            out_content_types[new_path] = CONTENT_TYPE_BY_EXT[".dict"]

            if nested_rels:
                dedup = list(dict.fromkeys(nested_rels))
                d_dir = posixpath.dirname(new_path)
                d_base = posixpath.basename(new_path)
                rels_part = f"{d_dir}/_rels/{d_base}.rels"
                out_parts[rels_part] = _build_rels_xml(dedup)
                out_content_types[rels_part] = CONTENT_TYPE_BY_EXT[".rels"]
        else:
            out_parts[new_path] = raw_bytes
            out_content_types[new_path] = ct

        return new_path

    # 若指定了打印设置且允许写入几何/PrintTicket（XPS 原生通道），生成作业级 PrintTicket
    job_pt_path = ""
    if effective_settings is not None:
        job_pt_path = "Metadata/Job_PT.xml"
        out_parts[job_pt_path] = build_print_ticket_xml(effective_settings)
        out_content_types[job_pt_path] = CONTENT_TYPE_BY_EXT[".xml"]

    # 逐页处理
    page_content_entries: list[tuple[str, str | None, str | None]] = []

    for out_idx, spec in enumerate(pages, start=1):
        arch, src_id = get_archive(spec.source_path)
        if spec.expected_sha:
            import hashlib
            if not hasattr(arch, "_stamp"):
                arch._stamp = hashlib.sha256(arch._original).hexdigest()
            if arch._stamp != spec.expected_sha:
                raise ValueError("预览后原件被替换，拒绝渲染")
        orig_fpage_key = arch.get_page_part(spec.page_index)
        orig_fpage_bytes = arch.parts[orig_fpage_key]
        fpage_text = _normalize_oxps_text(orig_fpage_bytes.decode("utf-8"))

        width, height = _extract_page_dimensions(fpage_text)
        page_rels: list[tuple[str, str]] = []

        if spec.layout:
            from .ad_footer import rewrite
            resource = f"Documents/1/Edited/p{out_idx}.png"
            fpage_text, png = rewrite(spec, arch, fpage_text, resource)
            out_parts[resource] = png
            out_content_types[resource] = "image/png"
            page_rels.append((resource, REL_REQUIRED_RES))

        # 1. 先处理源 .fpage.rels 中声明的所有关系
        for rel_target, rel_type in (() if spec.layout else arch.get_rels_for_part(orig_fpage_key)):
            if "discard" in rel_target.lower() or "discard" in rel_type.lower():
                continue
            # ECMA-388 §11.1：每个 FixedPage 最多只能有一个 PrintTicket 关系，且不得与作业级 PrintTicket 冲突或重复
            if effective_settings is not None and rel_type == REL_PRINTTICKET:
                continue
            mapped = copy_resource(arch, src_id, rel_target)
            if mapped:
                page_rels.append((mapped, rel_type))

        # 2. 重写 .fpage XML 中所有 URI 引用
        def _replace_page_uri(m: re.Match[str]) -> str:
            attr, val = m.group(1), m.group(2)
            parts_split = val.split("#", 1)
            uri_part = parts_split[0]
            frag = f"#{parts_split[1]}" if len(parts_split) > 1 else ""
            resolved = _resolve_uri(orig_fpage_key, uri_part)
            mapped = copy_resource(arch, src_id, resolved)
            if mapped:
                page_rels.append((mapped, REL_REQUIRED_RES))
                return f'{attr}="/{mapped}{frag}"'
            return m.group(0)

        new_fpage_text = _URI_ATTR_RE.sub(_replace_page_uri, fpage_text)

        if effective_settings is not None:
            new_fpage_text, width, height = _apply_page_layout_transform(
                new_fpage_text, width, height, effective_settings
            )
            if job_pt_path:
                # ECMA-388 §11.1.1：PrintTicket 部件不可在 FixedDocument 与多张 FixedPage 间共享同一 URI
                page_pt_path = f"Metadata/Page_{out_idx}_PT.xml"
                out_parts[page_pt_path] = out_parts[job_pt_path]
                out_content_types[page_pt_path] = CONTENT_TYPE_BY_EXT[".xml"]
                page_rels.append((page_pt_path, REL_PRINTTICKET))

        out_fpage_path = f"Documents/1/Pages/{out_idx}.fpage"
        out_parts[out_fpage_path] = new_fpage_text.encode("utf-8")
        out_content_types[out_fpage_path] = CONTENT_TYPE_BY_EXT[".fpage"]

        seen_targets: set[str] = set()
        seen_print_ticket = False
        dedup_rels: list[tuple[str, str]] = []
        for tgt, rtype in page_rels:
            if rtype == REL_PRINTTICKET:
                if seen_print_ticket:
                    continue
                seen_print_ticket = True
            key = tgt.lower()
            if key not in seen_targets:
                seen_targets.add(key)
                dedup_rels.append((tgt, rtype))

        if dedup_rels:
            out_rels_path = f"Documents/1/Pages/_rels/{out_idx}.fpage.rels"
            out_parts[out_rels_path] = _build_rels_xml(dedup_rels)
            out_content_types[out_rels_path] = CONTENT_TYPE_BY_EXT[".rels"]

        page_content_entries.append((out_fpage_path, width, height))

    # 3. FixedDocument.fdoc
    fdoc_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<FixedDocument xmlns="{MSXPS_NS}">',
    ]
    for fpage_path, w, h in page_content_entries:
        dim_attrs = ""
        if w:
            dim_attrs += f' Width="{_xml_escape(w)}"'
        if h:
            dim_attrs += f' Height="{_xml_escape(h)}"'
        fdoc_lines.append(f'  <PageContent Source="/{fpage_path}"{dim_attrs} />')
    fdoc_lines.append("</FixedDocument>")
    out_parts["Documents/1/FixedDocument.fdoc"] = "\n".join(fdoc_lines).encode("utf-8")
    out_content_types["Documents/1/FixedDocument.fdoc"] = CONTENT_TYPE_BY_EXT[".fdoc"]

    if job_pt_path:
        out_parts["Documents/1/_rels/FixedDocument.fdoc.rels"] = _build_rels_xml(
            [(job_pt_path, REL_PRINTTICKET)]
        )
        out_content_types["Documents/1/_rels/FixedDocument.fdoc.rels"] = CONTENT_TYPE_BY_EXT[".rels"]

    # 4. FixedDocumentSequence.fdseq
    fdseq_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        "</FixedDocumentSequence>"
    )
    out_parts["FixedDocumentSequence.fdseq"] = fdseq_xml.encode("utf-8")
    out_content_types["FixedDocumentSequence.fdseq"] = CONTENT_TYPE_BY_EXT[".fdseq"]

    if job_pt_path:
        out_parts["_rels/FixedDocumentSequence.fdseq.rels"] = _build_rels_xml(
            [(job_pt_path, REL_PRINTTICKET)]
        )
        out_content_types["_rels/FixedDocumentSequence.fdseq.rels"] = CONTENT_TYPE_BY_EXT[".rels"]

    # 5. _rels/.rels
    out_parts["_rels/.rels"] = _build_rels_xml(
        [("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]
    )
    out_content_types["_rels/.rels"] = CONTENT_TYPE_BY_EXT[".rels"]

    # 6. [Content_Types].xml
    out_parts["[Content_Types].xml"] = _build_content_types_xml(out_content_types)

    out_bio = io.BytesIO()
    with zipfile.ZipFile(out_bio, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        priority = ["[Content_Types].xml", "_rels/.rels", "FixedDocumentSequence.fdseq", "Documents/1/FixedDocument.fdoc"]
        written: set[str] = set()
        for p in priority:
            if p in out_parts:
                zout.writestr(p, out_parts[p])
                written.add(p)
        for p in sorted(out_parts.keys()):
            if p not in written:
                zout.writestr(p, out_parts[p])
    return out_bio.getvalue()


def build_reordered_xps_file(
    pages: Sequence[PageSpec],
    output_path: str | Path,
    *,
    print_settings: PrinterPrintSettings | None = None,
    apply_geometry: bool = True,
) -> Path:
    """将指定来源页按顺序合并并保存到 output_path。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    data = build_reordered_xps_bytes(pages, print_settings=print_settings, apply_geometry=apply_geometry)
    out.write_bytes(data)
    return out


def build_calibration_xps_bytes(
    settings: PrinterPrintSettings | None = None,
    printer_name: str = "",
    *,
    apply_geometry: bool = True,
) -> bytes:
    """生成 1 页测试打印校准页 XPS（边框 + 中心十字 + 10mm 刻度 + 尺寸/偏移标注）。

    apply_geometry=False（GDI 通道）时绝不烘焙偏移，保证偏移严格只在 gdi_print.py 应用一次。
    """
    from PIL import Image, ImageDraw, ImageFont

    cfg = settings or PrinterPrintSettings()
    w_mm, h_mm = cfg.calibration_paper_mm()
    if cfg.orientation == "landscape" and h_mm > w_mm:
        w_mm, h_mm = h_mm, w_mm

    w_dip = mm_to_dips(w_mm)
    h_dip = mm_to_dips(h_mm)
    tx_dip = mm_to_dips(cfg.offset_x_mm) if apply_geometry else 0.0
    ty_dip = mm_to_dips(cfg.offset_y_mm) if apply_geometry else 0.0

    # 渲染 203 DPI 的文字标注图，叠加精确矢量边框与十字线
    dpi = 203
    px_w = max(200, int(round(w_mm * dpi / 25.4)))
    px_h = max(200, int(round(h_mm * dpi / 25.4)))
    im = Image.new("RGB", (px_w, px_h), (255, 255, 255))
    draw = ImageDraw.Draw(im)

    font_lg = None
    font_sm = None
    for fpath in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(fpath).is_file():
            try:
                font_lg = ImageFont.truetype(fpath, max(16, px_w // 22))
                font_sm = ImageFont.truetype(fpath, max(12, px_w // 30))
                break
            except Exception:
                continue
    if font_lg is None:
        font_lg = ImageFont.load_default()
        font_sm = font_lg

    margin = max(8, int(round(2.0 * dpi / 25.4)))
    draw.rectangle([margin, margin, px_w - margin - 1, px_h - margin - 1], outline=(0, 0, 0), width=3)
    cx, cy = px_w // 2, px_h // 2
    draw.line([(margin, cy), (px_w - margin, cy)], fill=(0, 0, 0), width=2)
    draw.line([(cx, margin), (cx, px_h - margin)], fill=(0, 0, 0), width=2)
    draw.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], outline=(0, 0, 0), width=2)

    # 每 10mm 画一个边缘刻度
    step_px = 10.0 * dpi / 25.4
    x_pos = margin + step_px
    mm_mark = 10
    while x_pos < px_w - margin - 10:
        ix = int(round(x_pos))
        draw.line([(ix, margin), (ix, margin + 12)], fill=(0, 0, 0), width=2)
        draw.line([(ix, px_h - margin - 12), (ix, px_h - margin)], fill=(0, 0, 0), width=2)
        x_pos += step_px
        mm_mark += 10
    y_pos = margin + step_px
    while y_pos < px_h - margin - 10:
        iy = int(round(y_pos))
        draw.line([(margin, iy), (margin + 12, iy)], fill=(0, 0, 0), width=2)
        draw.line([(px_w - margin - 12, iy), (px_w - margin, iy)], fill=(0, 0, 0), width=2)
        y_pos += step_px

    lines = [
        "顺单聚合打印台 · 校准测试页",
        f"纸张: {w_mm:g} x {h_mm:g} mm ({'横向' if cfg.orientation == 'landscape' else '纵向'})",
        f"偏移: X={cfg.offset_x_mm:+g}mm  Y={cfg.offset_y_mm:+g}mm",
        f"缩放: {'适应纸张' if cfg.scale_mode == 'fit' else '原尺寸'}  通道: {'GDI' if cfg.compat_gdi else 'XPS'}",
    ]
    if printer_name:
        lines.append(f"打印机: {printer_name}")

    ty_text = margin + 28
    for idx, line in enumerate(lines):
        fnt = font_lg if idx == 0 else font_sm
        draw.text((margin + 22, ty_text), line, fill=(0, 0, 0), font=fnt)
        ty_text += int((px_w // 20) + 12)

    png_buf = io.BytesIO()
    im.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    img_part = "Documents/1/Resources/Images/calibration.png"
    w_str = f"{w_dip:.2f}"
    h_str = f"{h_dip:.2f}"
    path_block = (
        f'    <Path Data="M 0,0 L {w_str},0 {w_str},{h_str} 0,{h_str} Z">\n'
        f'      <Path.Fill>\n'
        f'        <ImageBrush ImageSource="/{img_part}" Viewbox="0,0,{px_w},{px_h}" ViewboxUnits="Absolute" '
        f'Viewport="0,0,{w_str},{h_str}" ViewportUnits="Absolute" />\n'
        f'      </Path.Fill>\n'
        f'    </Path>\n'
    )
    if apply_geometry:
        fpage_xml = (
            f'<FixedPage Width="{w_str}" Height="{h_str}" xmlns="{MSXPS_NS}" xml:lang="zh-CN">\n'
            f'  <Canvas RenderTransform="1,0,0,1,{tx_dip:.2f},{ty_dip:.2f}">\n'
            f'{path_block}'
            f'  </Canvas>\n'
            f'</FixedPage>'
        ).encode("utf-8")
    else:
        fpage_xml = (
            f'<FixedPage Width="{w_str}" Height="{h_str}" xmlns="{MSXPS_NS}" xml:lang="zh-CN">\n'
            f'{path_block}'
            f'</FixedPage>'
        ).encode("utf-8")

    fdoc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocument xmlns="{MSXPS_NS}">\n'
        f'  <PageContent Source="/Documents/1/Pages/1.fpage" Width="{w_str}" Height="{h_str}" />\n'
        '</FixedDocument>'
    ).encode("utf-8")

    fdseq_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        '</FixedDocumentSequence>'
    ).encode("utf-8")

    page_rels: list[tuple[str, str]] = [(img_part, REL_REQUIRED_RES)]
    out_parts: dict[str, bytes] = {
        "_rels/.rels": _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]),
        "FixedDocumentSequence.fdseq": fdseq_xml,
        "Documents/1/FixedDocument.fdoc": fdoc_xml,
        "Documents/1/Pages/1.fpage": fpage_xml,
        img_part: png_bytes,
    }
    ct_map = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
        "Documents/1/Pages/1.fpage": CONTENT_TYPE_BY_EXT[".fpage"],
        "Documents/1/Pages/_rels/1.fpage.rels": CONTENT_TYPE_BY_EXT[".rels"],
        img_part: CONTENT_TYPE_BY_EXT[".png"],
    }

    if apply_geometry:
        pt_part = "Metadata/Job_PT.xml"
        pt_bytes = build_print_ticket_xml(cfg)
        page_rels.append((pt_part, REL_PRINTTICKET))
        out_parts["_rels/FixedDocumentSequence.fdseq.rels"] = _build_rels_xml([(pt_part, REL_PRINTTICKET)])
        out_parts["Documents/1/_rels/FixedDocument.fdoc.rels"] = _build_rels_xml([(pt_part, REL_PRINTTICKET)])
        out_parts[pt_part] = pt_bytes
        ct_map["_rels/FixedDocumentSequence.fdseq.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
        ct_map["Documents/1/_rels/FixedDocument.fdoc.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
        ct_map[pt_part] = CONTENT_TYPE_BY_EXT[".xml"]

    out_parts["Documents/1/Pages/_rels/1.fpage.rels"] = _build_rels_xml(page_rels)
    out_parts["[Content_Types].xml"] = _build_content_types_xml(ct_map)

    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in out_parts.items():
            zf.writestr(k, v)
    return bio.getvalue()
