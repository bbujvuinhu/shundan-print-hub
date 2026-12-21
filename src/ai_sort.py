"""Read data cells only. Sort complete queue rows, never individual shipment lines."""
import csv
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import re
from zipfile import ZipFile

from .ai_tasks import TaskError
from .dispatch import natural

HEADERS = ("平台","店铺","商品","货号","规格")
ALIASES = (("平台","来源平台","platform"), ("店铺","店铺名称","店名","shop"),
           ("商品","商品名","品名","商品名称","product"),("货号","商品编码","商家编码","sku","商家sku"),
           ("规格","商品规格","销售属性","spec"),(),
           ("优先级","优先顺序","顺位","排序","序号","priority"))


def source(path):
    if path.suffix.lower() not in (".csv",".xlsx") or path.stat().st_size > 8_000_000:
        raise TaskError("请选择小于 8 MB 的 CSV 或 XLSX 文件。")
    from .vault import read
    return read(path)


def workbook(data):
    from openpyxl import load_workbook
    with ZipFile(BytesIO(data)) as z:
        if sum(f.file_size for f in z.infolist())>48_000_000 or any(
                "vbaproject" in f.lower() or "externallinks" in f.lower() for f in z.namelist()):
            raise TaskError("表格过大或含外部链接、宏，请另存纯数据。")
    return load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)


def sheets(path):
    if path.suffix.lower()==".csv":
        return [""]
    book = workbook(source(path))
    try:
        return book.sheetnames
    finally:
        book.close()


def read_table(path, sheet, check):
    data = source(path)
    if path.suffix.lower()==".csv":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            text = data.decode("gb18030")
    else:
        book = workbook(data)
        out = StringIO()
        writer = csv.writer(out)
        try:
            ws = book[sheet]
            if (ws.max_row or 0)>10001 or (ws.max_column or 0)>128:
                raise TaskError("排序表最多 10000 行、128 列。")
            for row in ws.rows:
                check()
                fields = []
                for cell in row:
                    if cell.data_type in ("f","e"):
                        raise TaskError("发现公式或错误值，请转换为纯文本后再选。")
                    v = cell.value
                    if isinstance(v,int) and re.fullmatch("0{2,32}",cell.number_format or ""):
                        v = str(v).zfill(len(cell.number_format))
                    fields.append("" if v is None else str(v))
                writer.writerow(fields)
        finally:
            book.close()
        text = out.getvalue()
    return text, sha256(data).hexdigest()


@dataclass(frozen=True)
class Rule:
    rows: tuple
    fields: tuple
    descending: bool
    title: str
    csv: str
    cluster: bool = False


def compile_rule(text, arg):
    aliases = {a:i for i,options in enumerate(ALIASES) for a in options}
    grid = csv.reader(StringIO(text.lstrip("\ufeff")))
    headers = [aliases.get(h.strip().casefold()) for h in next(grid,[])]
    cols = [h for h in headers if h is not None]
    if len(set(cols))!=len(cols) or not set(cols).intersection((1,2,3,4)):
        raise TaskError("表头重复或缺少匹配列。需要店铺、货号、商品或规格。")
    sort_fields = tuple(dict.fromkeys(HEADERS.index(h) for h in re.findall(
        "平台|店铺|商品|货号|规格",arg.replace("sku","货号"))))
    desc = "降序" in arg or "从大到小" in arg
    if desc and ("升序" in arg or "从小到大" in arg):
        raise TaskError("请使用一个排序方向，或在表中设置优先级。")
    ordered = "表中顺序" in arg or "表格顺序" in arg or "按行序" in arg
    cluster = "同款" in arg
    priority = 6 in cols and not ordered and (not sort_fields or "优先级" in arg)
    if "优先级" in arg and 6 not in cols:
        raise TaskError("未找到优先级列。")
    fields = () if ordered or priority else sort_fields
    label = "优先级" if priority else " → ".join(HEADERS[i] for i in fields) or "表中顺序"
    rules = {}
    for n,row in enumerate(grid,1):
        if n>10000 or len(row)>128:
            raise TaskError("排序表最多 10000 行、128 列。")
        if not any(x.strip() for x in row):
            continue
        if any(v.lstrip().startswith(("=","+","-","@")) or len(v)>256 or "\n" in v for v in row):
            raise TaskError(f"第 {n+1} 行含公式样式或超长字段，请只保留普通文本。")
        data = {h:v.strip() for h,v in zip(headers,row) if h is not None and v.strip()}
        key = tuple(sorted((i,v) for i,v in data.items() if i!=6))
        if not key:
            raise TaskError(f"第 {n+1} 行没有匹配值。")
        if priority and not re.fullmatch(r"\d{1,8}",data.get(6,"")):
            raise TaskError(f"请补齐第 {n+1} 行的整数优先级。")
        value = int(data[6]) if priority else n
        if key in rules and priority and rules[key]!=value:
            raise TaskError(f"第 {n+1} 行重复且优先级冲突，未调整队列。")
        rules.setdefault(key,value)
    if not rules:
        raise TaskError("表格没有可用条件。")
    # Retain only the allowlisted columns, never an entire imported attachment.
    buf = StringIO()
    writer = csv.writer(buf,lineterminator="\n")
    writer.writerow([*HEADERS]+(["优先级"] if priority else []))
    for key,value in rules.items():
        writer.writerow([dict(key).get(i,"") for i in range(5)]+([value] if priority else []))
    title=label+(" 降序" if desc else " 升序")+(" · 同款聚合" if cluster else "")
    return Rule(tuple(rules.items()),fields,desc,title,buf.getvalue(),cluster)


@dataclass(frozen=True)
class Proposal:
    before: tuple
    after: tuple
    evidence: tuple
    hits: int
    review: int
    protected: int
    source: Path | None
    digest: str
    reasons: tuple = ()

    @property
    def changed(self):
        return sum(a!=b for a,b in zip(self.before,self.after))

    @property
    def summary(self):
        return (f"命中 {self.hits}　未匹配 {len(self.before)-self.hits}　待核 {self.review}　"
                f"保护 {self.protected}　移动 {self.changed}")


def propose(lines, rule, check=lambda:None, path=None, digest="", *, merged=False):
    eligible = [line for line in lines if not line.issue and not line.locked]
    if not merged and len({line.group for line in eligible})>1:
        raise TaskError("涉及多个批次，请先选择本次要调整的一批。")
    index = {}
    for conditions, rank in rule.rows:
        shape = tuple(i for i,_ in conditions)
        index.setdefault(shape,{})[tuple(v for _,v in conditions)] = rank
    matches, rest, reasons, first = [], [], {}, {}
    scopes = {}
    for line in eligible:
        check()
        values = set()
        for row in line.items:
            hits = []
            for shape, lookup in index.items():
                token = tuple(row[i] for i in shape)
                if token in lookup:
                    if 3 in shape and not {0,1}.issubset(shape):
                        scopes.setdefault((shape,token),set()).add(row[:2])
                    hits.append(lookup[token])
            if len(set(hits))>1:
                raise TaskError("同一面单命中多条优先级。请补齐店铺、货号或规格后重试。")
            value = None
            if hits:
                if rule.fields and all(row[i] for i in rule.fields):
                    value = tuple(tuple(natural(row[i])) for i in rule.fields)
                elif not rule.fields:
                    value = hits[0]
            values.add(value)
        if len(values)>1:
            raise TaskError("同包商品命中了不同顺位。请合并为同一优先级，整包不会被拆开。")
        rank = next(iter(values),None)
        if rank is None:
            rest.append(line.pid)
            reasons[line.pid]="未匹配"
        else:
            # Group only equivalent, complete parcel contents within each rank.
            # An unknown SKU never coalesces two unrelated anonymous products.
            key=tuple(sorted((p,s,str(sku or name),str(spec)) for p,s,name,sku,spec,*_ in line.items))
            if not rule.cluster or not key or any(not row[2] for row in key):
                key=line.pid
            first.setdefault((rank,key),len(matches))
            matches.append((rank,first[(rank,key)],line.pid))
            reasons[line.pid]=("按"+rule.title.split(" · ")[0] if rule.fields else
                               ("优先级 " if "优先级" in rule.title else "表中第 ")+str(rank)+("" if "优先级" in rule.title else " 行"))
    if any(len(s)>1 for s in scopes.values()):
        raise TaskError("同货号跨平台或店铺，当前表无法唯一归属。请加平台和店铺列。")
    matches.sort(key=lambda x:x[1])
    matches.sort(key=lambda x:x[0],reverse=rule.descending)
    return Proposal(tuple(r.pid for r in eligible),tuple([pid for _,_,pid in matches]+rest),tuple(eligible),
                    len(matches),sum(bool(r.issue and not r.locked) for r in lines),
                    sum(r.locked for r in lines),path,digest,tuple(reasons.items()))
