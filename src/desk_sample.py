"""One-click trial. Entirely synthetic local originals. Never used as production input."""
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from PIL import Image, ImageDraw, ImageFont

from . import runtime
from .paths import get_resource_path
from .models import WaybillRecord, ProductItem, make_page_id
from .history_db import check_record_duplicate_detail


def label(number, code, wave, store, product, spec, qty, city):
    # Generate a complete raster label as a FixedPage, including the platform mask.
    buf = BytesIO()
    im = Image.new("RGB", (760, 1300), "white")
    d = ImageDraw.Draw(im)
    def text(x, y, s, size, bold=False):
        font = ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts"/
            ("msyhbd.ttc" if bold else "msyh.ttc")), size)
        d.text((x, y), s, fill="black", font=font)
    d.rectangle((16, 16, 744, 1284), outline="black", width=4)
    for y in (110,245,510,765,895,1144):
        d.line((16,y,744,y),fill="black",width=3)
    text(40,32,"圆通速递",44,True)
    text(390,42,f"合成演练    {number:02d} / 09",33)
    text(52,120,f"800 - 0{(number-1)%5+1} - A",82,True)
    # Decorative bars for training only, no machine-readable payload.
    x=65
    for i in range(80):
        width=2+(i*11+number)%7
        d.rectangle((x,275,x+width,407),fill="black")
        x+=width+3
    text(145,415,code,44,True)
    text(39,540,"收",52,True)
    text(135,540,"样例甲     "+("000-0000-0000" if number%2==0 else "000-****-0000"),40,True)
    text(135,613,city+"   演练专用区",38)
    text(135,680,f"虚构街道   样品站 {number:02d} 室",38,True)
    text(42,800,"寄",42,True)
    text(130,791,store+" · 模拟仓  "+wave,35)
    text(130,841,"云集市平台    仅限演练",28)
    text(45,930,"商品明细",32)
    text(45,1002,f"{product}   {spec}     × {qty} 件",48,True)
    text(175,1170,"合成样例   请勿发货",43,True)
    im.save(buf,format="PNG")
    part=b'<FixedPage Width="287.24409449" Height="491.33858268" xml:lang="zh-CN" xmlns="http://schemas.microsoft.com/xps/2005/06"><Path Data="M 0,0 L 287.244,0 L 287.244,491.338 L 0,491.338 Z"><Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/goods.png" Viewport="0,0,287.244,491.338" ViewportUnits="Absolute" Viewbox="0,0,760,1300" ViewboxUnits="Absolute"/></Path.Fill></Path></FixedPage>'
    out=BytesIO()
    with ZipFile(get_resource_path("assets/drill/4.xps")) as template, ZipFile(out,"w",ZIP_DEFLATED) as z:
        for name in template.namelist():
            z.writestr(name,part if name.endswith(".fpage") else buf.getvalue() if name.endswith("goods.png")
                       else template.read(name))
    return out.getvalue()


def seed(w):
    if runtime.formal() or w.records or w.intake.busy:
        raise ValueError("仅限空白试用队列")
    items=[("YT0000088018101","帆布袋","浅蓝",2,"杭州"),("YT0000088028101","马克杯","白色",1,"宁波"),
           ("YT0000088038103","浴巾","米色",3,"湖州"),("YT0000088048104","帆布袋","浅蓝",2,"绍兴"),
           ("YT0000000003076","茶杯","白",2,"")]
    db=w.history_db
    folder=w.dirs["inbox"]/("training-"+uuid4().hex[:8])
    folder.mkdir(parents=True)
    records=[]
    with db.batch_transaction():
        db.record_received(tracking_no=items[0][0],source_file="历史演练",page_index=1)
        for i in range(9):
            j=i%5
            code,name,spec,qty,city=items[j]
            wave,store=("午班","青禾店") if j in (1,2) else ("早班","栖川店")
            data=(Path(get_resource_path("assets/drill/4.xps")).read_bytes() if j==4 else
                  label(i+1,code,wave,store,name,spec,qty,"浙江省 "+city))
            path=folder/f"演练-{i+1:02d}.xps"
            path.write_bytes(data)
            h=sha256(data).hexdigest()
            dup,n,hint,kind=check_record_duplicate_detail(code,existing_table_records=records,history_db=db)
            goods=[] if j==4 else [ProductItem(name=name,specification=spec,quantity=qty,text=f"{name} {spec} ×{qty}")]
            r=WaybillRecord(seq=i+1,orig_order=i+1,source_file=path.name,source_path=str(path),
                page=1,page_index=1,source_hash=h,file_sha256=h,page_id=make_page_id(h,0),
                carrier="圆通",tracking_no=code,three_seg_code=f"800-0{j+1}-A" if city else "",
                province="浙江" if city else "",city=city,selected=False,items=goods,
                received_at=datetime.now().isoformat(timespec="seconds"),source_job="合成演练",
                product_info=goods[0].text if goods else "",product_issue="" if goods else "商品待补",
                shop_name=store,shop_platform="云集市",label_wave=wave,parcel_ref=code,
                is_duplicate=dup,duplicate_count=n,duplicate_info=hint,duplicate_kind=kind,
                needs_review=dup,review_reasons=["同号复收"] if dup else [])
            db.record_received_batch([r])
            records.append(r)
    w._active_session_hashes.update(r.file_sha256 for r in records)
    w.table_model.set_records(records)
    w.lbl_status_left.setText("合成演练 · 9 张已到，重复 4 张，商品缺 1 张")
