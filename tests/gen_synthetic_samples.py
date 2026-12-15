"""合成二期验收样本生成器：图片版 XPS（Code128 条码）、TSPL 3 张、ZPL 2 张、示例 ERP CSV。"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from PIL import Image, ImageDraw
import zxingcpp

from src.xps_rewriter import CONTENT_TYPE_BY_EXT, MSXPS_NS, REL_FIXED_REP, REL_REQUIRED_RES, _build_content_types_xml, _build_rels_xml


def generate_image_only_barcode_xps(
    output_path: Path,
    tracking_no: str = "SF1234567890123",
    width_dip: str = "287.24",
    height_dip: str = "491.34",
) -> Path:
    """生成 1 页无文字层、纯图片（含 Code128 条码）的标准 MS XPS 面单样本。"""
    bc = zxingcpp.create_barcode(tracking_no, zxingcpp.BarcodeFormat.Code128)
    zimg = bc.to_image(scale=3)
    bc_pil = Image.frombytes("L", (zimg.shape[1], zimg.shape[0]), memoryview(zimg).tobytes()).convert("RGB")

    canvas_w = max(600, bc_pil.width + 80)
    canvas_h = 980
    canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([16, 16, canvas_w - 17, canvas_h - 17], outline=(0, 0, 0), width=3)
    draw.line([(16, 260), (canvas_w - 17, 260)], fill=(0, 0, 0), width=2)
    bx = (canvas_w - bc_pil.width) // 2
    canvas.paste(bc_pil, (bx, 60))

    png_buf = io.BytesIO()
    canvas.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    img_part = "Documents/1/Resources/Images/page1.png"
    fpage = (
        f'<FixedPage Width="{width_dip}" Height="{height_dip}" xmlns="{MSXPS_NS}" xml:lang="und">\n'
        f'  <Path Data="M 0,0 L {width_dip},0 {width_dip},{height_dip} 0,{height_dip} Z">\n'
        f'    <Path.Fill>\n'
        f'      <ImageBrush ImageSource="/{img_part}" Viewbox="0,0,{canvas_w},{canvas_h}" '
        f'ViewboxUnits="Absolute" Viewport="0,0,{width_dip},{height_dip}" ViewportUnits="Absolute" />\n'
        f'    </Path.Fill>\n'
        f'  </Path>\n'
        f'</FixedPage>'
    ).encode("utf-8")

    fdoc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocument xmlns="{MSXPS_NS}">\n'
        f'  <PageContent Source="/Documents/1/Pages/1.fpage" Width="{width_dip}" Height="{height_dip}" />\n'
        '</FixedDocument>'
    ).encode("utf-8")

    fdseq = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        '</FixedDocumentSequence>'
    ).encode("utf-8")

    parts = {
        "_rels/.rels": _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)]),
        "FixedDocumentSequence.fdseq": fdseq,
        "Documents/1/FixedDocument.fdoc": fdoc,
        "Documents/1/Pages/1.fpage": fpage,
        "Documents/1/Pages/_rels/1.fpage.rels": _build_rels_xml([(img_part, REL_REQUIRED_RES)]),
        img_part: png_bytes,
    }
    ct = {
        "_rels/.rels": CONTENT_TYPE_BY_EXT[".rels"],
        "FixedDocumentSequence.fdseq": CONTENT_TYPE_BY_EXT[".fdseq"],
        "Documents/1/FixedDocument.fdoc": CONTENT_TYPE_BY_EXT[".fdoc"],
        "Documents/1/Pages/1.fpage": CONTENT_TYPE_BY_EXT[".fpage"],
        "Documents/1/Pages/_rels/1.fpage.rels": CONTENT_TYPE_BY_EXT[".rels"],
        img_part: CONTENT_TYPE_BY_EXT[".png"],
    }
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return output_path


def generate_tspl_3_labels(output_path: Path) -> Path:
    """生成含 3 张热敏面单的合成 TSPL 文件（顺丰、极兔、中通）。"""
    payload = (
        'SIZE 76 mm,130 mm\r\n'
        'GAP 2 mm,0 mm\r\n'
        'CLS\r\n'
        'TEXT 20,20,"TSS24.BF2",0,1,1,"顺丰速运 95338"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"SF1002003004005"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"755-A02-01"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 张三 13800138001"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"广东省深圳市南山区科技园1号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 纯棉T恤 黑色 L"\r\n'
        'PRINT 1,1\r\n'
        'SIZE 76 mm,130 mm\r\n'
        'GAP 2 mm,0 mm\r\n'
        'CLS\r\n'
        'TEXT 20,20,"TSS24.BF2",0,1,1,"极兔速递 956025"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"JT5201314000001"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"210-B15-08"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 李四 13900139002"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"浙江省杭州市西湖区文三路88号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 运动鞋 白色 42"\r\n'
        'PRINT 1,1\r\n'
        'SIZE 76 mm,130 mm\r\n'
        'GAP 2 mm,0 mm\r\n'
        'CLS\r\n'
        'TEXT 20,20,"TSS24.BF2",0,1,1,"中通快递 www.zto.com 95311"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"78123456789012"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"100-C09-03"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 王五 13700137003"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"北京市海淀区中关村大街10号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 帆布包 黑色 M"\r\n'
        'PRINT 1,1\r\n'
    ).encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return output_path


def generate_zpl_2_labels(output_path: Path) -> Path:
    """生成含 2 张面单的合成 ZPL 文件（圆通、京东）。"""
    payload = (
        '^XA\r\n'
        '^FO20,20^A0N,28,28^FD圆通速递 95554^FS\r\n'
        '^FO40,60^BCN,80,Y,N,N^FDYT9876543210123^FS\r\n'
        '^FO20,170^A0N,56,56^FD510-K12-00-088^FS\r\n'
        '^FO20,260^A0N,26,26^FD收: 赵六 13600136004^FS\r\n'
        '^FO20,300^A0N,26,26^FD上海市浦东新区张江路99号^FS\r\n'
        '^FO20,420^A0N,24,24^FD商品: 蓝牙耳机 SKU:BT-01^FS\r\n'
        '^XZ\r\n'
        '^XA\r\n'
        '^FO20,20^A0N,28,28^FD京东物流 950616^FS\r\n'
        '^FO40,60^BCN,80,Y,N,N^FDJDVA12345678901^FS\r\n'
        '^FO20,170^A0N,56,56^FD020-JD05-12^FS\r\n'
        '^FO20,260^A0N,26,26^FD收: 孙七 13500135005^FS\r\n'
        '^FO20,300^A0N,26,26^FD江苏省苏州市工业园区星湖街66号^FS\r\n'
        '^FO20,420^A0N,24,24^FD商品: 机械键盘 SKU:KB-02^FS\r\n'
        '^XZ\r\n'
    ).encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return output_path


def ensure_synthetic_samples(samples_dir: Path) -> dict[str, Path]:
    return {
        "image_xps": generate_image_only_barcode_xps(samples_dir / "synth-image-barcode.xps"),
        "tspl": generate_tspl_3_labels(samples_dir / "synth-tspl-3.raw"),
        "zpl": generate_zpl_2_labels(samples_dir / "synth-zpl-2.raw"),
    }


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    paths = ensure_synthetic_samples(root / "samples")
    for k, p in paths.items():
        print(f"Generated {k}: {p} ({p.stat().st_size} bytes)")
