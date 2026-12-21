"""面单底部广告。只依据可见独立营销语和经过核验的码，拒绝位置猜测。"""
from __future__ import annotations

from base64 import b64encode,b64decode
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import io
import math
import os
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree as ET

from PIL import Image,ImageDraw,ImageFont,ImageChops
import zxingcpp

from .dispatch import digest
from .xps_rewriter import PageSpec,build_reordered_xps_file,MSXPS_NS,_SourceXpsArchive

DPI=203
SCALE=DPI/96
VERSION=1
SALES=re.compile(r"扫码(?:立即|免费|进店|关注|下单)?(?:领|抢|享|赢)|优惠券|领券(?:立减|中心|有礼|下单|购物)|限时(?:优惠|特惠|抢购)|新客专享|关注店铺(?:领|享)|进店领|新人专享|扫码抽奖|扫码有礼|满\d+减\d+")
BUSINESS=re.compile(r"商品|品名|数量|件数|订单|包裹|备注|收件|寄件|签收|签字|签名|退货|取件|路由|派送|承运|快递|联系电话|电话|地址|运单|门牌|支付|货款|回单|寄方|收方|发件|收货|发货|自提|物流|售后|仓库|规格|货号|条码|面单|揽收|验货|客户|派件|分拣|重量|[×*]\d|\d{6,}|[a-z]{2}\d{4}|sku",re.I)
OFFER_URL=re.compile(r"^https://[a-z0-9.-]+/(?:promo(?:tion)?|coupon|voucher|sale|discount)(?:[/?#_-]|$)",re.I)
FONT=Path(os.environ.get("SystemRoot",r"C:\Windows"))/"Fonts/msyh.ttc"


def marketing(text):
    s=re.sub(r"\s+","",text)
    return bool(SALES.search(s) and not BUSINESS.search(s) and len(s)<=52)


def encode(img):
    buf=io.BytesIO()
    img.save(buf,format="PNG",compress_level=3)
    return buf.getvalue()


def dimensions(width,height):
    if not 100<=width<=950 or not 160<=height<=1500:
        raise ValueError("纸型超出自动识别范围，保留原页")
    return math.ceil(width*SCALE),math.ceil(height*SCALE)


@dataclass
class Finding:
    size: tuple
    box: tuple
    core: tuple
    template: str
    reason: str
    nodes: tuple=()
    image: Image.Image | None=None


def rectangle(box, size, pad):
    a,b,c,d=box
    return (max(0,a-pad),max(0,b-pad),min(size[0],c+pad),min(size[1],d+pad))


def union(boxes):
    return tuple(f(b[i] for b in boxes) for i,f in enumerate((min,min,max,max)))


def inside(inner,outer):
    return all(inner[i]>=outer[i] for i in (0,1)) and all(inner[i]<=outer[i] for i in (2,3))


def intersects(a,b):
    return min(a[2],b[2])>max(a[0],b[0]) and min(a[3],b[3])>max(a[1],b[1])


def standard(root, size):
    """原生简单文字页。仅允许可证明位于候选上方的矩形装饰，不触碰其他路径。"""
    w,h=size
    nodes=[]
    others=[]
    shapes=[]
    signature=[]
    for idx,e in enumerate(root):
        tag=e.tag.rsplit("}",1)[-1]
        if len(e) or any(x in e.attrib for x in ("RenderTransform","OpacityMask","Clip","Opacity","NavigateUri")):
            return None
        if tag=="Path":
            m=re.fullmatch(r"\s*M\s*([\d.]+)[, ]+([\d.]+)\s+h\s*([\d.]+)\s+v\s*([\d.]+)\s+h\s*-[\d.]+\s*z\s*",e.get("Data",""),re.I)
            if not m or e.get("Stroke"):
                return None
            x,y,a,b=map(float,m.groups())
            shapes.append((y+b)*SCALE)
            signature.append(("path",e.get("Data")))
        elif tag=="Glyphs":
            if any(k in e.attrib for k in ("Indices","IsSideways","BidiLevel","StyleSimulations")):
                return None
            x,y,fs=(float(e.get(k,"0"))*SCALE for k in ("OriginX","OriginY","FontRenderingEmSize"))
            text=e.get("UnicodeString","").strip()
            signature.append((tag,x,y,fs))
            if not text or not 5<fs<100:
                return None
            box=(int(x-0.15*fs),int(y-1.22*fs),math.ceil(x+fs*(len(text)*1.06+.25)),math.ceil(y+.42*fs))
            if (marketing(text) and box[1]>.72*h and box[3]<h and box[0]>=0 and box[2]<=w
                    and re.fullmatch(r"#[0-9a-fA-F]{6}",e.get("Fill","#000000")) and
                    e.get("Fill","").upper()!="#FFFFFF"):
                nodes.append((idx,box,text))
            else:
                others.append(box)
        else:
            return None
    if not nodes:
        raise ValueError("底部没有独立的营销语，保留原页")
    core=union([n[1] for n in nodes])
    if max([0,*shapes,*[b[3] for b in others]])>core[1]-22:
        raise ValueError("下方有业务内容或间距不足，保留原页")
    if core[3]-core[1]>.20*h:
        raise ValueError("广告范围过大，保留原页")
    key=digest([VERSION,root.get("Width"),root.get("Height"),signature,nodes])
    return Finding(size,rectangle(core,size,8),core,key,"文字层 · "+" / ".join(n[2] for n in nodes),tuple(n[0] for n in nodes))


@lru_cache(maxsize=48)
def read_band(raw):
    from .ocr_engine import get_default_ocr_manager
    band=Image.open(io.BytesIO(raw)).convert("RGB")
    run=get_default_ocr_manager().recognize_pil(band,allow_winrt_fallback=False,verbatim=True)
    if not run.ok:
        raise ValueError("本地 OCR 未取得可靠结果，保留原页")
    spans=[]
    for i in run.items:
        spans.append((i.text,i.score,(int(i.x),int(i.y),math.ceil(i.x+i.width),math.ceil(i.y+i.height))))
    codes=[]
    for c in zxingcpp.read_barcodes(band,try_rotate=True):
        pts=[c.position.top_left,c.position.top_right,c.position.bottom_left,c.position.bottom_right]
        box=(min(p.x for p in pts),min(p.y for p in pts),max(p.x for p in pts)+1,max(p.y for p in pts)+1)
        offer=(c.format==zxingcpp.BarcodeFormat.QRCode and OFFER_URL.search(c.text) and
               not re.search(r"track|route|order|ship|pickup|waybill|express",c.text,re.I))
        codes.append((bool(offer),box))
    return spans,codes


def bitmap(img, scope):
    """在底部裁片上读营销语。二维码需同时有营销链接、临近文案和独立静区。"""
    w,h=img.size
    top=int(h*.66)
    band=img.crop((0,top,w,h)).convert("RGB")
    spans,codes=read_band(encode(band))
    ads=[b for t,s,b in spans if s>=.84 and marketing(t) and b[1]+top>=h*.72]
    if not ads:
        raise ValueError("图片底部没有高可信营销文案，保留原页")
    core=union(ads)
    promo=[]
    for ok,b in codes:
        if ok and b[1]+top>h*.71 and intersects(rectangle(core,band.size,int(w*.44)),b):
            promo.append(b)
    if promo:
        core=union([core,*promo])
    if any(not ok and intersects(rectangle(core,band.size,int(w*.44)),b) for ok,b in codes):
        raise ValueError("同一广告栏有业务码或未知码，保留原页")
    if core[3]-core[1]>.22*h:
        raise ValueError("广告范围过大，保留原页")
    safe=rectangle(core,band.size,14)
    if any(intersects(safe,rectangle(b,band.size,54)) for ok,b in codes if b not in promo):
        raise ValueError("业务码或静区相邻，保留原页")
    for t,s,b in spans:
        if b not in ads and intersects(b,safe) and not any(inside(b,q) for q in promo):
            raise ValueError("营销语旁有其他明细，保留原页")
    # 确认框内所有非白墨迹均被文案或已核营销码解释，额外码、细字或分隔线无法通过。
    gray=band.convert("L")
    ink=gray.point(lambda x: 255 if x<215 else 0)
    draw=ImageDraw.Draw(ink)
    for b in [*ads,*promo]:
        draw.rectangle(rectangle(b,band.size,4),fill=0)
    if ink.crop(rectangle(safe,band.size,7)).getbbox():
        raise ValueError("选区有未识别墨迹或相邻内容，保留原页")
    core=rectangle(core,band.size,4)
    def absolute(b):
        return (b[0],b[1]+top,b[2],b[3]+top)
    key=digest([VERSION,scope,img.size,core,sha256(band.crop(safe).tobytes()).hexdigest()])
    return Finding(img.size,absolute(safe),absolute(core),key,
                   "图片 · 本地 OCR 确认营销语"+("及营销二维码" if promo else ""),image=img)


def render(spec):
    from .preview_worker import get_default_preview_worker
    from .xps_rewriter import build_reordered_xps_bytes
    from contextlib import nullcontext
    with nullcontext():
        path=build_reordered_xps_bytes([spec],apply_geometry=False)
        result=get_default_preview_worker().render_standard_xps(path,dpi=DPI,max_width=0,full_page=True,
                                        trim_margins=False,use_cache=False,timeout_sec=16)
        if not result.ok:
            raise ValueError("原页渲染失败，请检查原件，未更改输出")
        return Image.open(io.BytesIO(result.png_bytes)).convert("RGB")


class Reader:
    """一次任务只持有一份原件。版式绑定整份文件摘要、页码和本页 XML。"""
    def __init__(self):
        self.book=None

    def direct(self,root,size):
        """可证明一像素对一像素的全页图，直接读取原始像素。"""
        if len(root)!=1 or len(root[0])!=1 or len(root[0][0])!=1:
            return None
        path=root[0]
        brush=path[0][0]
        if not brush.tag.endswith("ImageBrush") or not path.tag.endswith("Path") or set(path.attrib)!={"Data"}:
            return None
        if set(brush.attrib)!={"ImageSource","Viewbox","Viewport","ViewportUnits","ViewboxUnits"}:
            return None
        if brush.get("ViewportUnits")!="Absolute" or brush.get("ViewboxUnits")!="Absolute":
            return None
        if brush.get("Viewbox")!=f"0,0,{size[0]},{size[1]}":
            return None
        w,h=root.get("Width"),root.get("Height")
        if path.get("Data")!=f"M 0,0 h {w} v {h} h -{w} z":
            return None
        if brush.get("Viewport")!=f"0,0,{size[0]/SCALE},{size[1]/SCALE}":
            return None
        part=brush.get("ImageSource").lstrip("/")
        if part not in self.book.parts:
            return None
        im=Image.open(io.BytesIO(self.book.parts[part]))
        if im.mode=="RGB" and im.size==size:
            return im
        return None

    def find(self,rec):
        if (rec.source_format or "XPS").upper()!="XPS":
            raise ValueError("RAW 等透传指令不支持去广告，仍按原样输出")
        path=Path(rec.source_path)
        if not self.book or self.book.path!=path:
            self.book=_SourceXpsArchive(path)
        if not rec.file_sha256 or self.book.sha!=rec.file_sha256:
            raise ValueError("面单原件已变化，请重新导入")
        raw=self.book.parts[self.book.get_page_part(rec.page_index)]
        root=ET.fromstring(raw)
        w,h=map(float,(root.get("Width"),root.get("Height")))
        size=dimensions(w,h)
        if w>=h or any("RenderTransform" in e.attrib and
                       not re.fullmatch(r"1[, ]+0[, ]+0[, ]+1[, ]+0[, ]+0",e.get("RenderTransform")) for e in root.iter()):
            raise ValueError("旋转或复杂变换未能安全分区，保留原页")
        finding=standard(root,size)
        if finding:
            return finding
        if not any(e.tag.endswith("ImageBrush") or marketing(e.get("UnicodeString","")) for e in root.iter()):
            raise ValueError("未检测到可分离的广告元素，保留原页")
        im=self.direct(root,size)
        if im is None:
            im=render(PageSpec(str(path),rec.page_index))
            # WPF 在非整数像素纸边产生一次抗锯齿。白色纸边回到未合成的白色，避免二次变暗。
            for edge in ((im.width-1,0,im.width,im.height),(0,im.height-1,im.width,im.height)):
                if min(c[0] for c in im.crop(edge).getextrema())>=248:
                    im.paste("white",edge)
        if im.size!=size:
            raise ValueError("纸型与页面尺寸不一致，保留原页")
        layout=[(e.tag, e.get("OriginX"),e.get("OriginY"),e.get("Viewport"),e.get("Data","")[:200])
                for e in root.iter()]
        return bitmap(im,[w,h,layout])


def patch(size,text,points,align):
    img=Image.new("RGB",size,"white")
    if not text:
        return img
    if len(text)>320 or not 6<=points<=30 or align not in ("左对齐","居中","右对齐"):
        raise ValueError("请缩短文字或调整字号")
    try:
        font=ImageFont.truetype(str(FONT),round(points*DPI/72))
    except OSError:
        raise ValueError("缺少微软雅黑字体，无法排入替换文字") from None
    if any(bytes(font.getmask(c))==bytes(font.getmask("\uffff")) for c in set(text) if not c.isspace()):
        raise ValueError("字体不支持部分字符，请改用常用中文")
    draw=ImageDraw.Draw(img)
    args=dict(font=font,spacing=3,align={"左对齐":"left","居中":"center","右对齐":"right"}[align])
    a,b,c,d=draw.multiline_textbbox((0,0),text,**args)
    gap=size[0]-c+a
    if gap<6 or size[1]-d+b<6:
        raise ValueError("文字放不下，请缩小字号、换行或缩短文字")
    x={"左对齐":3,"居中":gap//2,"右对齐":gap-3}[align]
    draw.multiline_text((x-a,(size[1]-d+b)//2-b),text,fill="black",**args)
    return img


def compose(finding,text="",points=9,align="居中",box=None):
    box=tuple(box or finding.box)
    if not inside(box,finding.box) or not inside(finding.core,box):
        raise ValueError("选区只能调整安全白边，须完整包含广告")
    a,b,c,d=box
    tile=patch((c-a,d-b),text.strip(),points,align)
    if finding.image is not None:
        img=finding.image.copy()
        img.paste(tile,(a,b))
    else:
        img=tile
    return dict(v=VERSION,box=list(box),nodes=list(finding.nodes),template=finding.template,
                text=text.strip(),points=points,align=align,png=b64encode(encode(img)).decode("ascii"))


def bind(rec, result):
    data=dict(result,sha=rec.file_sha256,page=rec.page_index)
    return dict(data,stamp=digest(data))


def rewrite(spec,arch,source,resource):
    """重建可分发内容。矢量页删去原营销字形，图像页仅封装已净化的新像素。"""
    plan=spec.layout
    if (plan["v"]!=VERSION or plan["sha"]!=arch.sha or plan["page"]!=spec.page_index
            or digest({k:v for k,v in plan.items() if k!="stamp"})!=plan["stamp"]):
        raise ValueError("面单或版式版本变化，停止输出")
    root=ET.fromstring(source)
    width,height=root.get("Width"),root.get("Height")
    png=b64decode(plan["png"],validate=True)
    iw,ih=Image.open(io.BytesIO(png)).size
    if plan["nodes"]:
        for idx in sorted(plan["nodes"],reverse=True):
            e=root[idx]
            if not e.tag.endswith("Glyphs") or not marketing(e.get("UnicodeString","")):
                raise ValueError("营销字形已变化，未输出")
            root.remove(e)
        ET.register_namespace("",MSXPS_NS)
        base=ET.tostring(root,encoding="unicode").rsplit("</FixedPage>",1)[0]
        x,y=[v/SCALE for v in plan["box"][:2]]
    else:
        base=f'<FixedPage Width="{width}" Height="{height}" xml:lang="zh-CN" xmlns="{MSXPS_NS}">'
        x=y=0
    a,b=iw/SCALE,ih/SCALE
    path=(f"M 0,0 h {width} v {height} h -{width} z" if not plan["nodes"] else
          f"M {x},{y} h {a} v {b} h -{a} z")
    brush=(f'<Path Data="{path}"><Path.Fill>'
           f'<ImageBrush ImageSource="/{resource}" Viewbox="0,0,{iw},{ih}" ViewboxUnits="Absolute" '
           f'Viewport="{x},{y},{a},{b}" ViewportUnits="Absolute" TileMode="None"/></Path.Fill></Path>')
    return base+brush+"</FixedPage>",png
