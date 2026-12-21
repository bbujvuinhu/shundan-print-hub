"""Generate artificial labels with known local text, ambiguity and placement."""
from pathlib import Path
from io import BytesIO
import os
from zipfile import ZipFile, ZIP_DEFLATED

from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont

from src import isolated_guard


def generate(folder):
    assert isolated_guard.active()
    samples = folder / "samples"
    bitmaps = folder / "bitmap1"
    samples.mkdir(exist_ok=True)
    bitmaps.mkdir(exist_ok=True)
    font_path = Path(os.environ["SystemRoot"]) / "Fonts/msyh.ttc"
    ns = "http://schemas.microsoft.com/xps/2005/06"
    for n, top, product in [(7, 293, ""), (8, 284, "品目：茶杯（白）计件"),
                            (9, 349, "品目：纸杯（白）计9件"), (111, 305, "陶瓷杯")]:
        code = f"YT000912700000{n}" if n < 10 else "YT0000000000111"
        image = Image.new("RGB", (672, 120) if n != 111 else (600, 146), "white")
        face = ImageFont.truetype(str(font_path), 38)
        ImageDraw.Draw(image).text((22, 30), product, "black", face)
        blob = BytesIO()
        image.save(blob, "PNG")
        labels = [(64, "圆通速递"), (109, code), (141, "合成样例"), (187, "批次：独立"),
                  (206, "平台：云集市"), (233, "店铺：雪松店"), (255, "寄"), (430, "扫码抽奖 满10减5")]
        doc = f'<FixedPage Width="287" Height="491" xmlns="{ns}">'
        for row, text in labels:
            doc += f'<Glyphs OriginX="21" OriginY="{row}" FontRenderingEmSize="13" UnicodeString="{text}"/>'
        height = 46 if n != 111 else 68
        bottom = top + height
        doc += (f'<Path Data="M 10,{top} L 273,{top} L 273,{bottom} L 10,{bottom} Z"><Path.Fill>'
                f'<ImageBrush ImageSource="/block.png" Viewport="10,{top},263,{height}" ViewportUnits="Absolute" '
                f'Viewbox="0,0,{image.width},{image.height}" ViewboxUnits="Absolute"/></Path.Fill></Path></FixedPage>')
        filename = "synthetic-111.xps" if n == 111 else f"synthetic-hold{n}.xps"
        with ZipFile(bitmaps / filename, "w", ZIP_DEFLATED) as z:
            z.writestr("seq.fdseq", f'<FixedDocumentSequence xmlns="{ns}"><DocumentReference Source="/d.fdoc"/></FixedDocumentSequence>')
            z.writestr("d.fdoc", f'<FixedDocument xmlns="{ns}"><PageContent Source="label.fpage"/></FixedDocument>')
            z.writestr("label.fpage", doc)
            z.writestr("block.png", blob.getvalue())
    (samples / "空白商品区.xps").write_bytes((bitmaps / "synthetic-hold7.xps").read_bytes())
    workbook = Workbook()
    workbook.active.append(["运单号", "店铺", "商品名称", "规格", "SKU", "数量", "备注"])
    workbook.active.append(["YT0009127000007", "雪松店", "雨伞", "黑", "00001", 4, "仅作复验"])
    workbook.save(samples / "空白页补单.xlsx")
    workbook.close()
    img = Image.new("RGB", (950, 324), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(font_path), 48)
    for i, line in enumerate(["运单号：YT0000000003076", "店铺：栖川店", "商品名称：茶杯（白）计6件"]):
        draw.text((34, 24 + i*94), line, font=font, fill="black")
    img.save(samples / "数量有误.png")
