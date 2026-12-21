"""Shared synthetic text XPS builder for the isolated test suite."""
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape
from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    _build_content_types_xml,
    _build_rels_xml,
)


def _make_text_xps(output_path: Path, pages_lines: list[list[tuple[float, float, float, str]]]) -> Path:
    """生成标准 MS XPS 多页文本面单（所有内容均为脱敏合成测试数据）。"""
    width_dip = "287.24"
    height_dip = "491.34"
    parts: dict[str, bytes] = {}
    ct: dict[str, str] = {}
    fdoc_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<FixedDocument xmlns="{MSXPS_NS}">',
    ]

    for idx, lines in enumerate(pages_lines, start=1):
        glyphs = []
        for x, y, fs, text in lines:
            glyphs.append(
                f'  <Glyphs FontUri="/Documents/1/Resources/Fonts/sim.odttf" '
                f'FontRenderingEmSize="{fs}" OriginX="{x}" OriginY="{y}" '
                f'UnicodeString="{xml_escape(text)}" />'
            )
        fpage = (
            f'<FixedPage Width="{width_dip}" Height="{height_dip}" xmlns="{MSXPS_NS}" xml:lang="zh-CN">\n'
            + "\n".join(glyphs)
            + "\n</FixedPage>"
        ).encode("utf-8")
        p_key = f"Documents/1/Pages/{idx}.fpage"
        parts[p_key] = fpage
        ct[p_key] = CONTENT_TYPE_BY_EXT[".fpage"]
        fdoc_lines.append(f'  <PageContent Source="/{p_key}" Width="{width_dip}" Height="{height_dip}" />')

    fdoc_lines.append("</FixedDocument>")
    parts["Documents/1/FixedDocument.fdoc"] = "\n".join(fdoc_lines).encode("utf-8")
    ct["Documents/1/FixedDocument.fdoc"] = CONTENT_TYPE_BY_EXT[".fdoc"]

    fdseq = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        "</FixedDocumentSequence>"
    ).encode("utf-8")
    parts["FixedDocumentSequence.fdseq"] = fdseq
    ct["FixedDocumentSequence.fdseq"] = CONTENT_TYPE_BY_EXT[".fdseq"]
    parts["_rels/.rels"] = _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)])
    ct["_rels/.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return output_path
