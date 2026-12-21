"""Fixed synthetic exercise. The seven-segment quantity is a drawing, not a text glyph."""
import hashlib
import json
import os
import re
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo
from src import isolated_guard, runtime

assert isolated_guard.active() and not runtime.formal()
folder = Path(os.environ["V08ROOT"])/"review1"
folder.mkdir()
figures = [
    ("手套","藏青",2),("帆布袋","米白",1),("收纳袋","大号",2),("围巾","湖蓝",3)
]
marks = [(0,0,8,2),(6,1,2,6),(6,7,2,6),(0,12,8,2),(0,7,2,6),(0,1,2,6),(0,6,8,2)]
codes = ["012345","12","01643","01623","5612","05623","056234","012","0123456","012356"]
def counter(q):
    data = "M 211,294 l 8,8 m -8,0 l 8,-8"
    cross = '<Path Stroke="#173853" StrokeThickness="1.6" Data="'+data+'"/>'
    digits = []
    for i in codes[q]:
        x,y,w,h = marks[int(i)]
        digits.append(f"M {228+x},{292+y} h {w} v {h} h -{w} z")
    return cross+'<Path Fill="#173853" Data="'+" ".join(digits)+'"/>'

truth = {}
after = {}
files = []
for batch, counts in enumerate(([4,3,None,0],[2,7,5,0])):
    name = f"synthetic-pick-{batch}.xps"
    dest = folder/name
    rows = []
    with ZipFile("assets/drill/7.xps") as src, ZipFile(dest,'w',ZIP_DEFLATED) as out:
        for part in src.namelist():
            data = src.read(part)
            if part.endswith(".fpage"):
                k = int(Path(part).stem)-1
                q = counts[k]
                title, spec, expected = figures[k]
                tn = f"YT{9000000+batch*10000+6101+k:013d}"
                xml = re.sub(r"YT[0-9]{13}",tn,data.decode())
                if batch:
                    xml = xml.replace("早班","晚班").replace("栖川店","云集店")
                if q is None:
                    xml = re.sub('<Glyphs [^>]*UnicodeString="商品名称[^"]*"/>',"",xml)
                elif q:
                    xml = re.sub(r' ×\d+"','"',xml).replace('</FixedPage>',counter(q)+'</FixedPage>')
                    after[tn] = q
                rows.append(dict(tn=tn, kind="未列商品" if q is None else "图形件数" if q else "对照",
                                 items=[] if q is None else [[title,spec,None if q else expected]]))
                data = xml.encode()
            out.writestr(ZipInfo(part),data,compress_type=ZIP_DEFLATED)
    key = hashlib.sha256(dest.read_bytes()).hexdigest()
    truth[key] = rows
    files.append([name,key,len(rows)])
bitmap = Path("assets/drill/4.xps").read_bytes()
key = hashlib.sha256(bitmap).hexdigest()
(folder/"synthetic-cup.xps").write_bytes(bitmap)
files.append(["synthetic-cup.xps",key,1])
truth[key] = [dict(tn="YT0000000003076",kind="图块适配对照",items=[["茶杯","白",2]])]
for name,data in (("speed.sample",dict(waves=[dict(group="review",files=files)])),
                  ("truth.json",truth),("manual.json",after)):
    (folder/name).write_text(json.dumps(data,ensure_ascii=False,indent=2),"utf8")
