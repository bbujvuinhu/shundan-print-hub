"""Bounded local label recipes. Samples contain geometry and hashed evidence only."""
from __future__ import annotations
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
import re
from statistics import median
import threading
from time import perf_counter

from . import runtime
from .dispatch import dump,digest
from .models import ProductItem
from .page_evidence import AD,PRIVATE,Sheet,Word,merchant
from .recognition_cloud import CloudError

TRAIN=12
HOLD=8
FIELDS={"top","bottom","preprocess","order","rules"}
FORMAT="shundan.roi/1"
TYPES=("none","blank","error","weak","conflict","ad")
REGEX={
  1:r"(?:商品名称|品名|商品)[:：]([一-龥]{2,16})(?:[(（]([一-龥A-Za-z]{1,8})[)）])?[x×*]([1-9]\d{0,2})件?",
  2:r"(?:品目|内装|货品)[:：]([一-龥]{2,16})(?:[(（]([一-龥A-Za-z]{1,8})[)）])?(?:计|共)([1-9]\d{0,2})件",
  3:r"(?:商品名称|商品明细|商品|品名)[:：]([一-龥]{2,16})(?:[(（]([一-龥A-Za-z]{1,8})[)）])?【([1-9]\d{0,2})件】"
}


def token(item):
    if item is None:
        return ""
    return digest([item.name,item.specification,item.quantity])


def parse(word,preprocess):
    s=word.text
    if word.role!="商品/数量" or AD.search(s) or PRIVATE.search(s) or word.score<.92:
        return None
    if preprocess=="compact":
        s="".join(s.split())
    for rid,pattern in REGEX.items():
        m=re.fullmatch(pattern,s)
        if m:
            return rid,ProductItem(name=m[1],specification=m[2] or "",quantity=int(m[3]),unit="件",text=word.text)


def features(sheet):
    # Benchmark and execution must decline the same ambiguous evidence. Never
    # borrow an adjacent quantity, an advert or a second unresolved item.
    if sheet.note or len(sheet.goods())!=1:
        return []
    target=sheet.goods()[0]
    if any(w is not target and (w.role=="商品/数量" or
           (w.role in ("广告","未分类","页脚") and
            w.box[1]<target.box[3]+28 and w.box[3]>target.box[1]-28)) for w in sheet.words):
        return []
    result=[]
    for w in sheet.words:
        for mode in ("literal","compact"):
            match=parse(w,mode)
            if match:
                result.append([mode,match[0],*w.box,token(match[1])])
    return result


def proof(sheet,rec,batch,truth,*,blank=False,synthetic=False,variant="",failure="none"):
    if not sheet.merchant or merchant(rec)!=sheet.merchant:
        raise ValueError("需核实本页平台和店铺")
    if not batch or not rec.tracking_no or not sheet.anchors or len(sheet.anchors)<2:
        raise ValueError("缺少稳定版式锚点、批次或运单")
    if not blank and (not truth or not truth.quantity or not truth.name):
        raise ValueError("缺少人工核实的完整字段")
    if failure not in TYPES:
        raise ValueError("失败类型无效")
    # Repeated rasters and same print text after whitespace/header changes share one family.
    goods=sheet.goods()
    family=sheet.duplicate or digest(["".join(w.text.split()) for w in goods] or
             [(w.role,round(w.box[1]/12),round(w.box[0]/12)) for w in sheet.words])
    return dict(layout=sheet.shape,merchant=sheet.merchant,size=[sheet.width,sheet.height],anchors=[list(a) for a in sheet.anchors],
        group=digest(batch),uid=digest(rec.tracking_no.upper()),family=family,
        variant=digest(variant or [(w.role,round(w.box[1]/6),round(w.box[0]/6)) for w in sheet.words]),
        local=token(rec.items[0]) if len(rec.items)==1 and not rec.goods_review else "",
        truth=token(truth) if not blank else "",fail=failure,synthetic=synthetic,
        options=features(sheet),elapsed=sheet.elapsed)


def validate(pkg):
    fixed={"kind","layout","size","anchors","version","origin","trial","fallback","pipeline","digest"}
    if type(pkg)!=dict or set(pkg)!=fixed or pkg["kind"]!=FORMAT or pkg["fallback"]!="local-review":
        raise ValueError("格式或兜底策略错误")
    if pkg["digest"]!=digest({k:v for k,v in pkg.items() if k!="digest"}):
        raise ValueError("适配包摘要不符")
    if not (type(pkg["version"])==int and 1<=pkg["version"]<=9999 and
            type(pkg["trial"])==bool and pkg["origin"] in ("本地","DeepSeek max") and
            re.fullmatch(r"[0-9a-f]{20}",pkg["layout"]) and type(pkg["size"])==list and
            len(pkg["size"])==2 and all(type(n)==int and 0<n<20000 for n in pkg["size"])):
        raise ValueError("版本、来源或尺寸错误")
    if not isinstance(pkg["anchors"],list) or not 2<=len(pkg["anchors"])<=60 or any(
        type(a)!=list or len(a)!=2 or a[0] not in ("寄件","收件","批次","条码","运单")
        or type(a[1])!=int or not 0<=a[1]<=10 for a in pkg["anchors"]):
        raise ValueError("锚点无效")
    p=pkg["pipeline"]
    if (type(p)!=dict or set(p)!=FIELDS or p["order"] not in ("xy","yx")
        or p["preprocess"] not in ("literal","compact")
        or type(p["top"])!=int or type(p["bottom"])!=int
        or not (350<=p["top"]<p["bottom"]<=950 and 12<=p["bottom"]-p["top"]<=240)
        or not isinstance(p["rules"],list) or not 1<=len(p["rules"])<=3
        or any(type(n)!=int or n not in REGEX for n in p["rules"])):
        raise ValueError("包中含越界区域或不支持的操作")
    return pkg


def run(features,recipe):
    hits=[row for row in features if row[0]==recipe["preprocess"] and row[1] in recipe["rules"]]
    if any(a[3]<recipe["top"] or a[5]>recipe["bottom"] for a in hits):
        return ""
    hits.sort(key=lambda a:(a[3],a[2]) if recipe["order"]=="yx" else (a[2],a[3]))
    return hits[0][-1] if len(hits)==1 else ""


def split(samples):
    seen=set()
    all_rows=[]
    for r in samples:
        if r["uid"] in seen or r["family"] in seen:
            continue
        seen.update((r["uid"],r["family"]))
        all_rows.append(r)
    # The first training pages are fixed before the test is scored. Later pages from
    # either their cohort or the same layout variation cannot inflate the holdout.
    train=all_rows[:TRAIN]
    used={s["group"] for s in train}
    seen_variants={s["variant"] for s in train}
    test=[s for s in all_rows[TRAIN:] if s["group"] not in used and s["variant"] not in seen_variants]
    return train,test


def design(samples,version,api=None):
    train,test=split(samples)
    if not train or not train[0].get("merchant") or any(
            s.get("merchant")!=train[0]["merchant"] or s.get("layout")!=train[0]["layout"] for s in samples):
        raise ValueError("样本未能证明同店同版式，旧记录保留但不混用")
    if len(train)<TRAIN or len({s["group"] for s in train})<3 or len({s["variant"] for s in train})<3:
        raise ValueError("需 12 个去重训练样本、至少 3 批及 3 种排版变化")
    rows=[a for s in train for a in s["options"] if a[0]=="compact" and a[-1]==s["truth"]]
    if len(rows)<10 or len({a[-1] for a in rows})<6:
        raise ValueError("少于 10 条有位置的真值或 6 种字段组合")
    top=min(a[3] for a in rows)
    bottom=max(a[5] for a in rows)
    if bottom-top>160 or max(a[2] for a in rows)-min(a[2] for a in rows)>100:
        raise ValueError("版式位置不稳定")
    keys=sorted(set(a[1] for a in rows))
    p=dict(top=top-24,bottom=bottom+24,rules=keys,order="yx",preprocess="compact")
    if api:
        summary=dict(n=len(train),top=top,bottom=bottom,rules=keys,anchors=[n for _,n in train[0]["anchors"]],
                     errors=[sum(s["fail"]==t for s in train) for t in TYPES])
        p=api.design(summary,cancel=threading.Event(),generation=api.generation)
        if not isinstance(p,dict) or not set(p.get("rules",[]))<=set(keys):
            raise ValueError("模型建议未通过白名单")
    row=train[0]
    payload=dict(kind=FORMAT,layout=row["layout"],size=row["size"],anchors=row["anchors"],version=version,
                 origin="DeepSeek max" if api else "本地",trial=row["synthetic"],fallback="local-review",pipeline=p)
    return validate(dict(payload,digest=digest(payload)))


def benchmark(pkg,samples,previous=None):
    validate(pkg)
    train,test=split(samples)
    if (len(train)<TRAIN or len(test)<HOLD or len({s["group"] for s in test})<2
        or {s["group"] for s in train}&{s["group"] for s in test}
        or len({s["variant"] for s in test})<3 or {s["variant"] for s in train}&{s["variant"] for s in test}
        or sum(not s["truth"] for s in test)<2 or sum(bool(s["truth"]) for s in test)<5
        or not any(s["fail"] in ("weak","conflict","ad") for s in test)
        or any(s["layout"]!=pkg["layout"] or s["synthetic"]!=pkg["trial"] or s["size"]!=pkg["size"] or
               s["anchors"]!=pkg["anchors"] for s in samples)):
        raise ValueError("留出不足或与学习集同批同版变体。需独立 2 批 8 页、3 种变化、2 空白、5 有字及干扰项")
    def score(recipe):
        wrong=miss=correct=blank_wrong=held=filled=0
        decisions=[]
        start=perf_counter()
        for s in test:
            value=s["local"]
            if recipe and not value:
                value=run(s["options"],recipe["pipeline"])
            wrong+=bool(value and value!=s["truth"])
            blank_wrong+=bool(value and not s["truth"])
            miss+=bool(not value and s["truth"])
            correct+=int(value==s["truth"])
            filled+=int(bool(value) and value==s["truth"])
            held+=not value
            decisions.append(value==s["truth"])
        return dict(wrong=wrong,missing=miss,blank_wrong=blank_wrong,correct=correct,filled=filled,
                    review=held,ms=round((perf_counter()-start)*1000/len(test),5),remote=0),decisions
    old,old_hits=score(previous)
    new,new_hits=score(pkg)
    passed=(not new["wrong"] and not new["blank_wrong"] and new["correct"]/len(test)>=.95
            and new["missing"]<old["missing"] and new["ms"]<=max(2,old["ms"]*1.2)
            and new["remote"]<=old["remote"] and all(b or not a for a,b in zip(old_hits,new_hits)))
    return dict(n=len(test),positive=sum(bool(s["truth"]) for s in test),train=len(train),
                baseline=old,candidate=new,passed=passed,merchant=train[0]["merchant"],
                training_batches=len({s["group"] for s in train}),holdout_batches=len({s["group"] for s in test}))


class Store:
    def __init__(self,db):
        self.db=db
        with db.batch_transaction() as c:
            for sql in ("CREATE TABLE IF NOT EXISTS examples(layout,uid,family,pid,evidence,UNIQUE(layout,uid),UNIQUE(layout,family))",
                        "CREATE TABLE IF NOT EXISTS recipes(layout,v,body,report,enabled DEFAULT 0,miss DEFAULT 0,PRIMARY KEY(layout,v))",
                        "CREATE TABLE IF NOT EXISTS design_job(layout,stamp,PRIMARY KEY(layout,stamp))"):
                c.execute(sql)

    def add(self,row,pid):
        if not row.get("merchant") or row["synthetic"]==runtime.formal():
            raise ValueError("样本归属或试用范围不符")
        with self.db.batch_transaction() as c:
            if c.execute("SELECT 1 FROM examples WHERE layout=? AND pid=?",(row["layout"],digest(pid))).fetchone():
                return False
            return bool(c.execute("INSERT OR IGNORE INTO examples VALUES(?,?,?,?,?)",
                         (row["layout"],row["uid"],row["family"],digest(pid),dump(row))).rowcount)

    def samples(self,key):
        with self.db.batch_transaction() as c:
            return [json.loads(a[0]) for a in c.execute("SELECT evidence FROM examples WHERE layout=? ORDER BY rowid",(key,))]

    def history(self,key):
        with self.db.batch_transaction() as c:
            return [(validate(json.loads(a)),json.loads(b),flag) for a,b,flag in c.execute(
                "SELECT body,report,enabled FROM recipes WHERE layout=? ORDER BY v DESC",(key,))]

    def active(self,key):
        return next((pkg for pkg,report,enabled in self.history(key) if enabled==1 and report["passed"]
                     and report.get("merchant") and pkg["layout"]==key and pkg["trial"]!=runtime.formal()),None)

    def create(self,key,api=None):
        samples=self.samples(key)
        versions=self.history(key)
        number=max((p["version"] for p,_,_ in versions),default=0)+1
        # Verify adequacy and stability before reserving a single optional model call.
        offline=design(samples,number)
        benchmark(offline,samples)
        stamp=digest([bool(api),samples[:TRAIN]])
        with self.db.batch_transaction() as c:
            if not c.execute("INSERT OR IGNORE INTO design_job VALUES(?,?)",(key,stamp)).rowcount:
                raise ValueError("同组证据已生成或已请求，未重复调用")
        pkg=design(samples,number,api) if api else offline
        return self.install(pkg)

    def install(self,pkg):
        validate(pkg)
        key=pkg["layout"]
        if pkg["trial"]==runtime.formal():
            raise ValueError("适配包必须匹配正式或试用范围")
        samples=self.samples(key)
        original=samples
        if not samples and pkg["trial"]:
            samples=demo_samples()
            if pkg!=design(samples,pkg["version"]):
                raise ValueError("不匹配随包合成验证集")
        training=design(samples,pkg["version"])
        if not set(pkg["pipeline"]["rules"])<=set(training["pipeline"]["rules"]):
            raise ValueError("超出训练依据")
        report=benchmark(pkg,samples,self.active(key))
        with self.db.batch_transaction() as c:
            previous=c.execute("SELECT max(v) FROM recipes WHERE layout=?",(key,)).fetchone()[0]
            if previous and pkg["version"]<=previous:
                raise ValueError("版本冲突，请从历史回退")
            if self.samples(key)!=original:
                raise ValueError("验证期间样本变化")
            c.execute("INSERT INTO recipes(layout,v,body,report) VALUES(?,?,?,?)",(key,pkg["version"],dump(pkg),dump(report)))
        return pkg,report

    def choose(self,key,version=None):
        with self.db.batch_transaction() as c:
            if version:
                found=next((p for p,r,f in self.history(key) if p["version"]==version and p["layout"]==key and r["passed"] and r.get("merchant") and f!=-1),None)
                if not found or found["trial"]==runtime.formal():
                    raise ValueError("版本未通过验证或已因漂移停用")
            c.execute("UPDATE recipes SET enabled=0 WHERE layout=? AND enabled=1",(key,))
            if version:
                c.execute("UPDATE recipes SET enabled=1,miss=0 WHERE layout=? AND v=?",(key,version))

    def clear(self,key):
        with self.db.batch_transaction() as c:
            for name in ("examples","recipes","design_job"):
                c.execute("DELETE FROM "+name+" WHERE layout=?",(key,))

    def feedback(self,key,*,failed=False,critical=False):
        with self.db.batch_transaction() as c:
            c.execute("UPDATE recipes SET miss=CASE WHEN ? THEN miss+1 ELSE 0 END WHERE layout=? AND enabled=1",(failed,key))
            if c.execute("UPDATE recipes SET enabled=-1 WHERE layout=? AND enabled=1 AND (miss>=3 OR ?)",(key,critical)).rowcount:
                older=next((p for p,r,f in self.history(key) if f==0 and r["passed"]),None)
                if older:
                    self.choose(key,older["version"])

    def direct(self, rec, data, digest, part, xml, images, glyphs, width, height):
        """Use the verified product strip only when it is the sole unresolved field."""
        from .page_evidence import native, inspect_loaded
        from .waybill_layout import analyze_xps_visual_hints
        from .image_xps import product_lines
        from .models import UNCONFIRMED_CARRIERS

        if (not rec.tracking_no or rec.carrier in UNCONFIRMED_CARRIERS or rec.items
                or rec.manual_verified or rec.erp_product or rec.is_duplicate or rec.is_multi_piece
                or len(images)!=1 or not glyphs or not width or not height
                or any(x in xml for x in (b"Transform", b"Opacity", b"Clip="))):
            return
        base = native(rec,glyphs,width,height)
        if base.goods():
            return
        policy = self.active(base.shape)
        if not policy:
            return
        hints = analyze_xps_visual_hints(xml,glyphs=glyphs,page_width=width,page_height=height)
        if (len(hints.image_boxes)!=1 or hints.full_page_image_sources or not hints.custom_area_has_raster
                or hints.missing_unicode_glyph_count or hints.custom_area_has_text_paths
                or hints.header_area_has_text_paths or hints.has_any_ocr_candidate_for_region):
            return
        box = hints.image_boxes[0]
        bounds = policy["pipeline"]
        if (box.y*1000 < bounds["top"]*height or
                (box.y+box.h)*1000 > (bounds["bottom"]+12)*height):
            return
        # Reuse exactly the same visible glyph map, barcode pass and full
        # resolution strip as manual inspection. No resampling or OCR of a
        # neighbouring page. A failed attempt is not a separate feedback event.
        sheet = inspect_loaded(rec,data,digest,part,xml,images)
        raster = [w for w in sheet.words if w.source!="原文"]
        if (sheet.shape!=base.shape or len(raster)!=1 or not sheet.crop or sheet.note
                or raster[0].score<.97 or raster[0].role!="商品/数量"):
            return
        hit = self.read(sheet,rec,feedback=False)
        if not hit:
            return
        # Preserve any generic interpretation (including competing quantities).
        generic, remark = product_lines([raster[0].text],rec)
        if generic or remark:
            return
        return sheet, hit, policy["digest"]

    def read(self,sheet,rec,*,feedback=True):
        if (not sheet.merchant or merchant(rec)!=sheet.merchant or rec.manual_verified or rec.erp_product
                or rec.items or not rec.tracking_no or rec.is_duplicate or rec.is_multi_piece):
            return
        p=self.active(sheet.shape)
        if not p or [sheet.width,sheet.height]!=p["size"] or [list(a) for a in sheet.anchors]!=p["anchors"]:
            return
        if p["trial"] and (runtime.formal() or not any("合成样例" in w.text for w in sheet.words)):
            return
        value=run(features(sheet),p["pipeline"])
        if not value or len(sheet.goods())!=1 or sheet.note:
            if feedback:
                self.feedback(sheet.shape,failed=True)
            return
        hit=parse(sheet.goods()[0],p["pipeline"]["preprocess"])
        if hit and token(hit[1])==value:
            if feedback:
                self.feedback(sheet.shape)
            return hit[1],p["version"]


def demo_samples():
    """Distinct synthetic label compositions; reserved variants never train the recipe."""
    from .mdparse import parse_file
    from .paths import get_resource_path
    from .page_evidence import extract
    from zipfile import ZipFile
    from copy import deepcopy
    path=get_resource_path("assets/drill/4.xps")
    rec=parse_file(path,enable_ocr=False)[0]
    with ZipFile(path) as z:
        xml=z.read(next(k for k in z.namelist() if k.endswith(".fpage")))
    base=extract(rec,xml,"",b"",raster=False)
    labels=[]
    for i in range(TRAIN+HOLD):
        r=deepcopy(rec)
        r.tracking_no=f"YT888{i:010d}"
        sheet=deepcopy(base)
        name=("茶杯","围巾","帆布袋","手套","餐盘","浴巾","雨伞","收纳袋","水壶","帽子")[i%10]
        spec=("米白","湖蓝","黑","灰","白")[i//4]
        qty=1+i%4
        truth=ProductItem(name=name,specification=spec,quantity=qty)
        y=(589,603,613,608,594)[i//4]
        x=(66,83,108,95,119)[i//4]
        sheet.add(f"扫码领券 满{i+20}减10",(x,876,800,948),1,"原文")
        if i<18:
            if i%4==0:
                text=f"商品名称：{name}({spec}) ×{qty}"
                r.items=[truth]
                r.product_issue=""
            else:
                text=f"品目：{name}（{spec}） 计 {qty} 件"
            sheet.add(text,(x,y,805,y+46),.96,"原文")
        elif i==18:
            sheet.add("品目：保温杯（红）计 3 件",(x,y,820,y+38),.64,"CPU")
        else:
            sheet.add("扫码领取 品目：手套（黑）计 9 件",(x,y,870,y+46),1,"原文")
        labels.append(proof(sheet,r,"batch-"+str(i//4),truth,blank=i>=18,synthetic=True,
                       failure="weak" if i==18 else "ad" if i==19 else "none" if r.items else "error"))
    return labels
