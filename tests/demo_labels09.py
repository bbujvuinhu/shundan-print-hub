"""仅供 隔离测试 使用。合成 XPS 含码、店铺货号与不同版式。"""
import sys
assert getattr(sys,"_shundan_guard",False)
from pathlib import Path
import uuid
from zipfile import ZipFile,ZIP_DEFLATED
def subset(text, guid):
    # Both documents use the same obfuscated, openly licensed sample font.
    with ZipFile(Path(__file__).resolve().parents[1] / "assets/drill/4.xps") as template:
        return template.read(next(n for n in template.namelist() if n.endswith(f"/{guid}.odttf")))
from PIL import Image,ImageDraw,ImageFont
import zxingcpp
from src.ad_footer import FONT,encode,SCALE,dimensions
from src.xps_rewriter import PageSpec,build_reordered_xps_file,MSXPS_NS

CASES=["文字广告","无广告","角落图片","业务码","底部商品","营销二维码","混杂备注","位置偏上","文字广告","偏移广告","相邻业务码","旋转","未知码","图片广告"]
POSITIVES={1,3,6,9,10,14}


def code(payload,qr=True):
    fmt=zxingcpp.BarcodeFormat.QRCode if qr else zxingcpp.BarcodeFormat.Code128
    b=zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(payload,fmt),scale=4 if qr else 2)
    return Image.frombytes("L",tuple(reversed(b.shape)),bytes(b))


def generate(folder, cases=CASES, paper=(76,130),name="广告混合"):
    folder.mkdir(exist_ok=True,parents=True)
    temp=folder/(name+"-raw.zip")
    dest=folder/(name+".xps")
    guid=uuid.UUID("90315cd7-24a3-4e0a-a757-c44425d2e538")
    font=f"Documents/1/Resources/{guid}.odttf"
    texts=[]
    def glyph(t,y,x=20,fs=14):
        texts.append(t)
        return (f'<Glyphs OriginX="{x}" OriginY="{y}" FontRenderingEmSize="{fs}" FontUri="/{font}" '
                f'Fill="#121212" UnicodeString="{t}"/>')
    width,height=[round(n*96/25.4,5) for n in paper]
    w,h=dimensions(width,height)
    with ZipFile(temp,"w",ZIP_DEFLATED) as z:
        for i,mode in enumerate(cases,1):
            tracking=f"YT{5000+i:013d}"
            xml=f'<FixedPage Width="{width}" Height="{height}" xml:lang="zh-CN" xmlns="{MSXPS_NS}">'
            if mode in ("文字广告","无广告","底部商品","偏移广告"):
                xml+=glyph("圆通速递",52)+glyph(tracking,96)+glyph("模拟面单  请勿发货",154)
                xml+=glyph("商品名称：帆布袋(白) ×2",height*.52)
                if mode!="无广告":
                    xml+=glyph("商品名称：优惠券套装" if mode=="底部商品" else "扫码领券  新客专享",
                               height*(.83 if mode=="偏移广告" else .92),24,17)
            else:
                im=Image.new("RGB",(w,h),"white")
                draw=ImageDraw.Draw(im)
                fnt=ImageFont.truetype(str(FONT),32)
                for t,y in [("圆通速递    模拟面单",70),(tracking,248),("商品名称：帆布袋(白) ×2",int(.52*h))]:
                    draw.text((35,y),t,"black",fnt)
                im.paste(code(tracking,False),(36,140))
                im.paste(code("ROUTE-TEST-01"),(w-198,346))
                y=int((.59 if mode=="位置偏上" else .87)*h)
                if mode in ("业务码","营销二维码","相邻业务码","未知码"):
                    link={"营销二维码":"https://example.invalid/coupon/test","未知码":"https://example.invalid/abc"}.get(mode,"ROUTE-TEST-02")
                    im.paste(code(link),(w-183,y-58))
                if mode!="业务码":
                    t="扫码领券  新客专享"
                    draw.text((w-321 if mode=="角落图片" else 110 if mode in ("相邻业务码","未知码") else 38,y),t,"black",fnt)
                if mode=="混杂备注":
                    draw.text((38,y+38),"备注  加急配送","black",fnt)
                part=f"Documents/1/Resources/p{i}.png"
                z.writestr(part,encode(im))
                transform=f' RenderTransform="-1,0,0,-1,{width},{height}"' if mode=="旋转" else ""
                xml+=(f'<Path Data="M 0,0 h {width} v {height} h -{width} z"{transform}><Path.Fill>'
                      f'<ImageBrush ImageSource="/{part}" Viewbox="0,0,{w},{h}" ViewboxUnits="Absolute" '
                      f'Viewport="0,0,{w/SCALE},{h/SCALE}" ViewportUnits="Absolute"/></Path.Fill></Path>')
            z.writestr(f"Documents/1/Pages/{i}.fpage",xml+"</FixedPage>")
        z.writestr(font,subset("".join(texts),guid))
    build_reordered_xps_file([PageSpec(temp,i) for i in range(1,len(cases)+1)],dest,apply_geometry=False)
    temp.unlink()
    return dest
