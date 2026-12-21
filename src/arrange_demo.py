"""Local practice data. Reachable only from the existing trial workbench."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import os

from . import runtime,desk_sample
from .models import WaybillRecord,ProductItem,make_page_id


def examples(path):
    from PIL import Image,ImageDraw,ImageFont
    from openpyxl import Workbook
    path.mkdir(parents=True,exist_ok=True)
    records=[("商品名称","规格","SKU","优先级"),("茶杯","白釉","TC",3),("帆布袋","浅蓝","BD",2),("浴巾","米色","YJ",1)]
    (path/"顺序.csv").write_text("".join(",".join(map(str,row))+"\n" for row in records),"utf-8-sig")
    b=Workbook()
    for r in records:b.active.append(r)
    for c in "ABCD":b.active.column_dimensions[c].width=20
    b.save(path/"顺序.xlsx")
    b.close()
    im=Image.new("RGB",(720,454),"white")
    d=ImageDraw.Draw(im)
    font=ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts"/"msyh.ttc"),49)
    for i,text in enumerate(("商品优先顺序","1    帆布袋","2    茶杯","3    浴巾")):
        d.text((55,22+109*i),text,font=font,fill="#192B43")
        d.line((36,107+109*i,680,107+109*i),fill="#C1D4E9",width=2)
    for ext in ("jpg","png"):im.save(path/("排单参考."+ext),quality=96)


def batch(w):
    if runtime.formal() or w.intake.busy or w.side.print_flow.locked: raise ValueError("仅限空闲试用台")
    number=1+len({r.label_wave for r in w.records if r.label_wave.startswith("练习")})
    wave=f"练习 {number}"
    token=uuid4().hex[:8]
    folder=w.dirs["inbox"]/("sort-"+token)
    folder.mkdir(parents=True)
    models=[("帆布袋","浅蓝","BD",2),("茶杯","白釉","TC",3),("浴巾","米色","YJ",2),
            ("茶杯","白釉","TC",1),("马克杯","白色","MK",1)]
    if number>1:models=[models[i] for i in (2,4,0,1,3)]+[("收纳盒","灰色","SN",1)]
    records=[]
    for i,(name,spec,sku,n) in enumerate(models):
        code=f"YT{int(token,16)%1000000:06d}{i:02d}{8101 if i<2 else 8101+i}"
        seq=len(w.records)+i+1
        data=desk_sample.label(i+1,code,wave,"晴川店",name,spec,n,"浙江省 杭州")
        path=folder/f"练习-{i+1}.xps"
        path.write_bytes(data)
        h=sha256(data).hexdigest()
        item=ProductItem(name=name,specification=spec,sku=sku,quantity=n,text=f"{name} {spec} ×{n}")
        records.append(WaybillRecord(seq=seq,orig_order=seq,source_file=path.name,source_path=str(path),
            page=1,page_index=1,source_hash=h,file_sha256=h,page_id=make_page_id(h,0),
            carrier="圆通",tracking_no=code,three_seg_code=f"800-0{i+1}-A",province="浙江",city="杭州",
            selected=False,items=[item],received_at=datetime.now().isoformat(timespec="seconds"),
            source_job=wave,product_info=item.text,shop_name="晴川店",shop_platform="云集市",label_wave=wave,parcel_ref=code))
    w.history_db.record_received_batch(records)
    w._active_session_hashes.update(r.file_sha256 for r in records)
    w.table_model.append_records(records)
    return wave
