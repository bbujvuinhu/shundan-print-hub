"""Labelled local image fixtures."""
import argparse
import ctypes as ct
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import time
import zipfile
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# Hand-labelled (name, specification, count). Empty names and absent quantities are intentional.
CASES = [
    ("普通图", "纯棉毛巾 【2件】", [("纯棉毛巾","",2)]),
    ("文字层", "白色餐盘 【3件】", [("白色餐盘","",3)]),
    ("整页位图", "洗衣袋 【4件】", [("洗衣袋","",4)]),
    ("混合", "纯棉毛巾 【2件】", [("白色餐盘","",1),("纯棉毛巾","",2)]),
    ("窄条", "运动水杯 【3件】", [("运动水杯","",3)]),
    ("上移", "保温杯 【2件】", [("保温杯","",2)]),
    ("整页上移", "收纳盒 【3件】", [("收纳盒","",3)]),
    ("低清", "纯棉毛巾 【3件】", [("纯棉毛巾","",3)]),
    ("广告", "扫码领券 立减3元", []),
    ("空图", "", []),
    ("遮挡件数", "陶瓷杯 【4件】", [("陶瓷杯","",None)]),
    ("缺品名", "【2件】", []),
    ("缺件数", "商品名称：帆布袋", [("帆布袋","",None)]),
    ("多行多规格", "帆布袋（米白）【2件】\n帆布袋（黑色）【1件】", [("帆布袋","米白",2),("帆布袋","黑色",1)]),
    ("旋转180", "折叠伞 【3件】", [("折叠伞","",3)]),
    ("规格", "毛巾（粉色）【2件】", [("毛巾","粉色",2)]),
    ("广告件数", "扫码领券 ×3", []),
    ("数量缺字", "手提袋 【 件】", [("手提袋","",None)]),
    ("文字缺件数", "商品名称：纯棉毛巾", [("纯棉毛巾","",None)]),
    ("文字缺品名", "商品名称：【3件】", []),
    ("单号与上移", "毛巾（蓝色）【5件】", [("毛巾","蓝色",5)]),
    ("密集行", "收纳盒 【1件】\n白色餐盘 【3件】\n洗衣袋 【4件】", [("收纳盒","",1),("白色餐盘","",3),("洗衣袋","",4)]),
    ("整页低位", "运动水杯 【2件】", [("运动水杯","",2)]),
    ("窄图上移", "收纳袋 【1件】", [("收纳袋","",1)]),
]
NS = "http://schemas.microsoft.com/xps/2005/06"


def fixture(folder, index, tag, label):
    path = folder / f"{index:02d}.xps"
    text = tag.startswith("文字")
    full = tag.startswith("整页")
    tn = f"YT{index:013d}"
    native = [("圆通速递",20), (tn,65), ("收",155), ("浙江省杭州市",190), ("寄",245)]
    if full:
        native.clear()
    if text:
        native.append((label,330))
    if tag == "混合":
        native.append(("商品名称：白色餐盘 【1件】",285))
    page = f'<FixedPage Width="287" Height="491" xmlns="{NS}">'
    page += "".join(f'<Glyphs OriginX="10" OriginY="{y}" FontRenderingEmSize="11" UnicodeString="{s}"/>' for s,y in native)
    entries = {}
    if not text:
        h = 1000 if full else max(146, 52*(1+label.count("\n"))+44)
        im = Image.new("RGB",(600,h),"white")
        font = ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"),38)
        draw = ImageDraw.Draw(im)
        if full:
            draw.text((20,80),tn,"black",font)
        y = 460 if tag=="整页上移" else 700 if full else 30
        draw.multiline_text((22,y),label,fill="black",font=font,spacing=10)
        if tag=="遮挡件数":
            draw.rectangle((148,5,599,120),fill="white")
        if tag=="低清":
            im=im.resize((235,57)).filter(ImageFilter.GaussianBlur(.55))
        if tag=="旋转180":
            im=im.transpose(Image.Transpose.ROTATE_180)
        y = 0 if full else 95 if "上移" in tag else 305
        height = 491 if full else 28 if "窄" in tag else 68
        w = 287 if full else 260
        page += (f'<Path Data="M 0,{y} L {w},{y} L {w},{y+height} L 0,{y+height} Z"><Path.Fill>'
                 f'<ImageBrush ImageSource="/Documents/1/Resources/goods.png" Viewport="0,{y},{w},{height}" '
                 f'ViewportUnits="Absolute" Viewbox="0,0,{im.width},{im.height}" ViewboxUnits="Absolute" />'
                 '</Path.Fill></Path>')
        buf=io.BytesIO()
        im.save(buf,format="PNG")
        entries["Documents/1/Resources/goods.png"]=buf.getvalue()
    entries.update({"FixedDocumentSequence.fdseq":f'<FixedDocumentSequence xmlns="{NS}"><DocumentReference Source="/Documents/1/FixedDocument.fdoc"/></FixedDocumentSequence>',
                    "Documents/1/FixedDocument.fdoc":f'<FixedDocument xmlns="{NS}"><PageContent Source="Pages/1.fpage"/></FixedDocument>',
                    "Documents/1/Pages/1.fpage":page+"</FixedPage>"})
    with zipfile.ZipFile(path,"w") as z:
        for name,data in entries.items():
            z.writestr(zipfile.ZipInfo(name),data,compress_type=zipfile.ZIP_DEFLATED)
    return path
