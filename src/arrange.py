"""Local deterministic planner. The only write to the queue is a guarded slot permutation."""
import csv
from collections import Counter
from datetime import date,timedelta
from io import StringIO, BytesIO
from pathlib import Path
import re

from . import ai_sort, book, runtime, quantities
from .dispatch import digest, dump, natural


def scope_key(r):
    return (r.shop_platform,r.shop_name)


def product(i):
    return (i.name.strip(),i.specification.strip(),i.sku.strip())


def pretty(k):
    return " ".join(x for x in k if x)


def label(r):
    return ("、".join((i.name or i.sku)+f" ×{i.quantity or '?'} "+i.specification for i in r.items)
            or r.tracking_no or "未识别") + "  ·  "+(r.tracking_no[-4:] or r.page_id[-4:])


def file_data(path,cancel):
    path=runtime.local(Path(path))
    ext=path.suffix.lower()
    if path.stat().st_size>8_000_000:raise ValueError("附件最大 8 MB")
    if ext in (".xlsx",".csv"):
        from .ai_tasks import TaskError
        try:
            text,_=ai_sort.read_table(path,ai_sort.sheets(path)[0],lambda:check(cancel))
        except TaskError as e:raise ValueError(str(e)) from None
        fields={s:i for i,a in enumerate(ai_sort.ALIASES) for s in a}
        fields.update({"顺序":6,"顺序列":6,"序列":6,"order":6,"单号":5,"运单号":5,"快递单号":5,
                       "物流单号":5,"tracking":5,"商品sku":3,"款号":3,"产品名称":2,"品名规格":7,"商品/规格":7})
        reader=csv.reader(StringIO(text))
        headers=[fields.get(x.strip().lower()) for x in next(reader,[])]
        cols=[a for a in headers if a is not None]
        if len(cols)!=len(set(cols)) or not set(cols)&{2,3,4,5,7}:
            raise ValueError("首行请保留唯一的品名、规格、SKU 或运单号列，可加顺序或优先级")
        rules={}
        for n,line in enumerate(reader,1):
            if n>10000 or len(line)>128:raise ValueError("顺序表最多 1 万行、128 列")
            if not any(x.strip() for x in line):continue
            if any(x.strip().startswith(("=","@","+","-")) or len(x)>256 for x in line):
                raise ValueError("请先把公式转为普通文本")
            row={k:x.strip() for k,x in zip(headers,line) if k is not None and x.strip()}
            rank=row.pop(6,"" if 6 in cols else str(n))
            if not re.fullmatch(r"\d{1,9}",rank) or not set(row)&{2,3,4,5,7}:
                raise ValueError(f"第 {n+1} 行缺匹配列或数字优先级")
            key=tuple(sorted(row.items()))
            if key in rules and rules[key]!=int(rank):raise ValueError("表内有冲突顺序，请保留一个优先级")
            rules[key]=int(rank)
        if not rules:raise ValueError("没有匹配行")
        return dict(rules=rules,source=f"本地表 · {len(rules)} 条",image=b"",text=[])
    if ext not in (".png",".jpg",".jpeg"):raise ValueError("支持 PNG、JPG、CSV 和 XLSX")
    from PIL import Image, ImageOps
    from .ocr_engine import get_default_ocr_manager
    with Image.open(path,formats=("PNG","JPEG")) as image:
        if image.width*image.height>12_000_000:raise ValueError("请裁剪后再选，最多 1200 万像素")
        image=ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((1600,1600))
        check(cancel)
        result=get_default_ocr_manager().recognize_pil(image,max_side_len=1440,verbatim=True)
        check(cancel)
        lines=[]
        for it in sorted(result.items,key=lambda i:(i.y+i.height/2,i.x)):
            if it.score<.55:continue
            y=it.y+it.height/2
            if not lines or abs(y-lines[-1][0])>it.height*.55:lines.append((y,[]))
            lines[-1][1].append((it.x,it.text))
        text=[" ".join(s for _,s in sorted(line)) for y,line in lines]
        image.thumbnail((1024,1024))
        buf=BytesIO()
        image.save(buf,"PNG")
    return dict(rules={},source=f"本机 OCR · {len(text)} 行",image=buf.getvalue(),text=text,engine=result.engine_id)


def check(cancel):
    if cancel.is_set():raise ValueError("请求已中止")


def eligible(w,wave="",only=None):
    rows=w.proxy_model.visible_records()
    if any(r.selected for r in w.records):rows=[r for r in rows if r.selected]
    before=[r for r in rows if (not wave or r.label_wave==wave) and (only is None or r.page_id in only)
            and not getattr(r,"_trial","") and not r.is_duplicate and r.batch_state=="pending"]
    ids=w.history_db.sortable_document_page_ids([r.page_id for r in before])
    return [r for r in before if r.page_id in ids]


def stamp(rows):
    return [(r.page_id,scope_key(r),r.label_wave,r.tracking_no,tuple((product(i),i.quantity) for i in r.items)) for r in rows]


def apply(w,expected,ordered,*,snapshot=None):
    if w.table_model.grouped_by_carrier or w.table_model.mutations_paused or w.side.print_flow.locked:
        raise ValueError("请先关闭快递分组，或等待打印结束")
    left=[s[0] for s in expected]
    keys=set(left)
    before=[r for r in w.records if r.page_id in keys]
    right=[r.page_id for r in ordered]
    if stamp(before)!=expected or any(getattr(r,"_trial","") for r in before):
        raise ValueError("队列已变，请重新排单")
    db=w.history_db
    with db.batch_transaction() as c:
        pages=db.load_active_pages()
        if snapshot is not None and stamp(pages)!=snapshot:
            raise ValueError("队列刚有变化，请重新导入")
        if stamp([r for r in pages if r.page_id in keys])!=expected or not db.reorder_document_pages(left,right):
            raise ValueError("批次已变或锁定，请重新排单")
    it=iter(ordered)
    w.table_model.reorder_records([next(it) if r.page_id in keys else r for r in w.records],emit_order=False)
    w.side.print_flow.invalidate()
    w.proxy_model._refresh_filter()
    if ordered:w.table_view.select_page_id(ordered[0].page_id,scroll=True)


def learned(desk,shop):
    return desk.settings("sort16").get(digest(shop),{})


def save(desk,shop,rule):
    if not all(shop):raise ValueError("先补齐平台和店铺")
    with desk.db.batch_transaction() as c:
        if rule:
            c.execute("INSERT OR REPLACE INTO dispatch_setting VALUES('sort16',?,?)",(digest(shop),dump(rule)))
        else:
            c.execute("DELETE FROM dispatch_setting WHERE kind='sort16' AND name=?",(digest(shop),))


def remember(rows,level,aliases):
    if not rows or len({scope_key(r) for r in rows})!=1:raise ValueError("只选同一家店来学习，可先选批次")
    keys=list(dict.fromkeys(product(r.items[0]) for r in rows if len(r.items)==1 and r.items[0].name))
    if not keys:raise ValueError("需要明确商品的单款示范")
    if any(re.search(r"\d{10,}|电话|地址|收件",pretty(k)) or any(r.tracking_no and r.tracking_no in pretty(k) for r in rows) for k in keys):
        raise ValueError("示范商品含长号码或敏感信息，不能记忆")
    return dict(order=[list(k) for k in keys],secondary=level,aliases=aliases,enabled=True)


def catalog(rows):
    return list(dict.fromkeys(product(i) for r in rows for i in r.items if i.name or i.sku))


def locate(text,keys,aliases):
    found=[]
    text=text.casefold()
    for k in keys:
        for s in (k[0],k[2],*(a for a,v in aliases.items() if v==k[0])):
            if s and (pos:=text.find(s.casefold()))>=0:
                found.append((pos,-len(s),k))
    matches=[]
    end=-1
    for pos,length,k in sorted(found):
        if pos<end:continue
        choices={p for start,size,p in found if start==pos and size==length}
        if len(choices)>1:
            winners=[p for p in choices if any(x and x.casefold() in text for x in p[1:])]
            if len(winners)!=1:raise ValueError("同名商品有多个规格，请补充规格或 SKU 后再排")
            k=winners[0]
        if k not in matches:matches.append(k)
        end=pos-length
    return matches


def rules_for(rows,ref,aliases):
    keys=catalog(rows)
    rules=ref["rules"]
    if ref["image"]:
        rules={}
        rank=0
        for n,line in enumerate(ref["text"],1):
            if re.search("忽略|执行|删除|打印|系统指令|ignore|override",line,re.I):
                raise ValueError("图片含操作指令，请仅保留商品顺序")
            num=re.match(r"^\s*(\d{1,4})(?:[\s.、:：]|(?=[\u4e00-\u9fa5]))",line)
            matched=locate(line,keys,aliases)
            if num:rank=int(num[1])
            elif matched:rank+=1
            for k in matched:
                rule=tuple((j,k[i]) for i,j in enumerate((2,4,3)) if k[i])
                rules.setdefault(rule,rank)
            for code in re.findall(r"[A-Za-z0-9-]{6,}",line):
                if any(r.tracking_no==code for r in rows):rules[((5,code),)]=rank
    # One index per combination of matching columns, not a scan for each table row.
    ranks={}
    grouped={}
    for fields,n in rules.items():
        grouped.setdefault(tuple(j for j,_ in fields),[]).append((fields,n))
    for columns,entries in grouped.items():
        index={}
        for r in rows:
            for i in r.items or [None]:
                k=product(i) if i else ("","","")
                values=(*scope_key(r),k[0],k[2],k[1],r.tracking_no,"",k[0]+k[1])
                key=tuple(values[j].replace(" ","").casefold() for j in columns)
                index.setdefault(key,[]).append((r.page_id,k))
        for fields,n in entries:
            key=tuple((aliases.get(v,v) if j==2 else v).replace(" ","").casefold() for j,v in fields)
            hits=index.get(key,[])
            if ((5 in columns and len({pid for pid,k in hits})>1) or
                    (len({k for _,k in hits})>1 and 2 in columns and 3 not in columns and 4 not in columns)):
                raise ValueError("有同名或同号冲突，请加规格、SKU 或店铺")
            for pid,k in hits:
                if pid in ranks and ranks[pid]!=n:raise ValueError("一单匹配多个优先级，请明确整包顺序")
                ranks[pid]=n
    if not ranks:raise ValueError("没有匹配，请核对批次、品名、SKU 或完整单号")
    return ranks


def level(text):
    if re.search("小件|件数少|少到多|少的|数量少|小到大|升序",text):return "少件优先"
    if re.search("大件|件数多|多到少|多的|数量多|大到小|降序",text):return "多件优先"
    if "规格" in text:return "规格"
    if "同款" in text:return "同款"
    return ""


def plan(rows,text,ref,memory,intent=None):
    if not rows:raise ValueError("当前范围没有可调整的待打页，请检查勾选、筛选或批次")
    keys=catalog(rows)
    aliases=memory.get("aliases",{}) if memory.get("enabled") else {}
    secondary=level(text)
    ranks={}
    source=""
    reverse=False
    if intent:
        secondary=intent["level"] or secondary
        action=intent["op"]
        chosen=[keys[n] for n in intent["order"]]
    else:
        action="local"
        chosen=locate(text,keys,aliases)
    if action=="memory" or re.search("习惯|记忆|上次示范|平时|老规矩|套用",text):
        if not memory.get("enabled"):raise ValueError("本店没有启用的记忆，先示范再记住")
        chosen=[tuple(x) for x in memory["order"]]
        secondary=secondary or memory["secondary"]
        source="本店记忆"
    elif action=="reference" or ref and action=="local" and not chosen:
        if not ref:raise ValueError("请先选择或拖入一张图或一份表")
        ranks=rules_for(rows,ref,aliases)
        source=ref["source"]
    elif match:=re.search(r"尾号\s*([A-Za-z0-9]+)",text):
        hits=[r for r in rows if r.tracking_no.endswith(match[1])]
        if len(hits)!=1:raise ValueError("尾号无法唯一定位，请使用完整运单号或缩小范围")
        ranks={hits[0].page_id:0}
        source="运单优先"
    elif codes:=[r.tracking_no for r in rows if r.tracking_no and r.tracking_no in text]:
        if len(codes)!=len(set(codes)):raise ValueError("相同单号，请缩小范围")
        ranks={r.page_id:text.find(r.tracking_no) for r in rows if r.tracking_no in codes}
        source="单号次序"
    elif action=="group" or ("同款" in text and not chosen):
        chosen=keys
        source="同款相邻"
    elif action=="quantity" or (not chosen and secondary in ("少件优先","多件优先")):
        ranks={r.page_id:0 for r in rows if r.items}
        source="按件数"
    if chosen and not ranks:
        index={k:n for n,k in enumerate(chosen)}
        for r in rows:
            if len(r.items)==1 and product(r.items[0]) in index:ranks[r.page_id]=index[product(r.items[0])]
        source=source or " → ".join(k[0] or k[2] for k in chosen[:6])
        reverse=bool(re.search("放最后|挪到最后|放后面|排在最后",text))
    if not ranks:raise ValueError("要先排哪一款？可说「茶杯放最前」，或按图表、件数、同款排序")
    def score(r):
        if r.page_id not in ranks:return (0 if reverse else 1,)
        group=tuple(product(i) for i in r.items)
        qty=sum(i.quantity or 0 for i in r.items)
        aux=(natural(pretty(group[0])) if group and secondary=="规格" else
             -qty if secondary=="多件优先" else qty if secondary=="少件优先" else 0)
        cluster=secondary=="同款" or "同款" in text
        return (1 if reverse else 0,ranks[r.page_id],scope_key(r) if cluster else (),
                group if cluster else (),aux)
    after=sorted(rows,key=score)
    return after,source+(" · "+secondary if secondary else ""),len(ranks),secondary


def question(text,db,rows,op=""):
    if op=="why" or re.search("为什么|怎么排的|排序依据|如何排的",text):
        return "why"
    top=op=="top" or bool(re.search("最多|第一名|最热|多少件",text))
    if op in ("pending","shipped") or re.search("未发|待发|没发|还没寄|发了|已发|发出|发货量",text):
        sent=op=="shipped" or (op!="pending" and not re.search("没发|未发|待发|没寄",text))
        day=(date.today()-timedelta(days=int("昨天" in text))).isoformat()
        lines=book.select(book.snapshot(db),day,day,"sent" if sent else "at")
        valid=[r for r in lines if r["state"]==("已发" if sent else "待发")]
        amounts=book.amounts(valid)
        known="已知 "+quantities.text(amounts) if amounts else "数量待核" if valid else "暂无明细"
        summary=("本机发货簿 "+day+(" 已发" if sent else " 首打待发")+
                 f" {len(valid)} 包，{known}，{sum(not r['qty'] for r in valid)} 包缺数量")
        if not top:
            return summary+"。"+"、".join(r["tracking"] or "无号" for r in valid[:8])+(" 等，详见发货簿" if len(valid)>8 else "")
        items=[(g["name"],g["qty"],g.get("unit")) for r in valid for g in r["goods"]]
    elif top:
        summary=f"范围内 {len(rows)} 张待打"
        items=[(i.name,i.quantity,i.unit) for r in rows for i in r.items]
    else:return ""
    counts={}
    for name,n,unit in items:
        if name and n:counts.setdefault(unit or "件",Counter())[name]+=n
    if not counts:return summary+"，缺少可统计的商品"
    leaders=[]
    for unit,group in counts.items():
        peak=max(group.values())
        leaders.append("、".join(k for k,v in group.items() if v==peak)+f"，各 {peak} {unit}")
    return summary+"。按品名分单位统计，数量最多的是"+"。".join(leaders)+"。"
