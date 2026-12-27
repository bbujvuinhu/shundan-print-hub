"""Editable WordprocessingML with read-back of every paragraph and table cell."""
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from . import runtime

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("w", W)
ET.register_namespace("r", R)
NS = {"w": W}


def tag(key):
    return f"{{{W}}}{key}"


def node(parent, key, **attrs):
    return ET.SubElement(parent, tag(key), {tag(k):str(v) for k,v in attrs.items()})


def paragraph(parent, text, size=22, color="253D52", bold=False, keep=False, align="left", gap=84):
    p = node(parent,"p")
    props = node(p,"pPr")
    if keep:
        node(props,"keepNext")
    node(props,"keepLines")
    node(props,"spacing",before=gap if keep else 0,after=gap,line=286,lineRule="auto")
    node(props,"jc",val=align)
    run = node(p,"r")
    rp = node(run,"rPr")
    node(rp,"rFonts",ascii="Calibri",hAnsi="Calibri",eastAsia="微软雅黑")
    if bold:
        node(rp,"b")
    node(rp,"color",val=color)
    node(rp,"sz",val=size)
    node(run,"t").text = str(text)
    return p


def table(body, values, widths, check):
    tab = node(body,"tbl")
    props = node(tab,"tblPr")
    node(props,"tblW",w=sum(widths),type="dxa")
    node(props,"tblLayout",type="fixed")
    margins = node(props,"tblCellMar")
    for side in ("top","left","bottom","right"):
        node(margins, side, w=72 if side in ("top","bottom") else 110,type="dxa")
    grid = node(tab,"tblGrid")
    for width in widths:
        node(grid,"gridCol",w=width)
    for i, row in enumerate(values):
        check()
        tr = node(tab,"tr")
        trp = node(tr,"trPr")
        node(trp,"cantSplit")
        if not i:
            node(trp,"tblHeader")
        for j, value in enumerate(row):
            cell = node(tr,"tc")
            cp = node(cell,"tcPr")
            node(cp,"tcW",w=widths[j],type="dxa")
            node(cp,"shd",val="clear",fill="224470" if not i else ("EAF1FA" if i%2 else "F6F9FD"))
            node(cp,"vAlign",val="center")
            paragraph(cell,value,20,"FFFFFF" if not i else "1A3754",not i,not i,
                      "right" if row and values[0][j] in ("单数","包数","件数","组数") else "left",0)


def sections(s):
    return {
        "overview": ("门店收单",("平台","店铺","单数","包数","件数"),s.shops,(2100,3000,1400,1400,1600)),
        "issues": ("异常与待核",("平台","店铺","待核原因","组数"),s.issues,(2100,2400,3700,1300)),
        "stock": ("待备商品",("商品","货号","规格","店铺","件数"),s.goods,(2450,2000,2050,1600,1400)),
        "sent": ("已发登记",("平台订单数","包数","数量"),((*s.sent[:2],s.shipped_quantity),) if s.sent[1] else (),(3500,3000,3000)),
    }


def blocks(s, steps):
    if hasattr(s, "tables"):
        yield "顺单   /   商品报告      " + ("正式库 · 仅本机记录" if runtime.formal() else s.origin + " · 仅供试用" if getattr(s,"origin","") else "模拟报告 · 仅供演练"), (20,"A54D12",True,True)
        yield f"{s.title}　{s.date:%Y 年 %m 月 %d 日}", (34,"163658",True,True)
        yield s.scope, (19,"50647C")
        yield s.headline, (23,"234DB3",True)
        for title, headers, rows, widths in s.tables:
            if rows:
                yield title, (23,"193C66",True,True)
                yield (headers, *rows), widths
        for note in s.notes:
            yield note, (19,"48627A")
        return
    title = {"issues":"异常核对单","stock":"商品备货清单","sent":"发货登记日报"}.get(steps[0],"仓库收单日报")
    yield ("顺单   /   正式库" if runtime.formal() else "顺单   /   商品报告      模拟报告 · 仅供演练"), (20,"A54D12",True,True)
    yield f"{title}　{s.date:%Y 年 %m 月 %d 日}", (36,"163658",True,True)
    yield s.scope, (20,"50647C")
    yield s.overview, (25,"234DB3",True)
    yield (f"涉及拆包 {s.split} 单，合包 {s.merged} 包。{s.shipping}。"
           + (f"另有 {s.unknown} 条时间缺证，无法归日。" if s.unknown else "")
           + (f"有 {s.warnings} 组登记证据异常。" if s.warnings else "")), ()
    wanted = list(dict.fromkeys((*steps,"overview","issues")))
    for key in wanted:
        if key not in sections(s) or key=="sent":
            continue
        name, heads, rows, widths = sections(s)[key]
        yield name, (24,"193C66",True,True)
        if rows:
            yield (heads, *(tuple(map(str,row)) for row in rows)), widths
        else:
            yield {"overview":"暂无可核实的门店收单。","issues":"本日未发现可归类的待核组。",
                   "stock":"没有可核实的待备商品。"}[key], ()
    yield "交接建议", (24,"193C66",True,True)
    yield s.advice, ()
    yield ("统计口径　按电脑本地日期和本库首次收单计，非平台下单量。平台、店铺和订单号共同去重。"
           "仅面单不计订单，件数按核实的装入行统计。已发只计当日生效登记，打印不计发货。"
           "备货按未发的可核装入行汇总，不代表库存。未估算销售额。"), (19,"48627A")


def xml(root):
    return ET.tostring(root,encoding="utf-8",xml_declaration=True)


def write(file, s, steps, check):
    doc = ET.Element(tag("document"))
    body = node(doc,"body")
    for content, options in blocks(s, steps):
        check()
        if isinstance(content,str):
            paragraph(body, content,*options)
        else:
            table(body,content,options,check)
    sec = node(body,"sectPr")
    ET.SubElement(sec,tag("footerReference"),{tag("type"):"default",f"{{{R}}}id":"rId1"})
    node(sec,"pgSz",w=11906,h=16838)
    node(sec,"pgMar",top=980,right=1180,bottom=1150,left=1180,header=520,footer=520,gutter=0)
    foot = ET.Element(tag("ftr"))
    p = paragraph(foot, "顺单   /   本地记录     ·     ",18,"536882",align="right")
    node(p,"fldSimple",instr="PAGE")
    def rel(kind,target):
        return (f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{R}/{kind}" '
                f'Target="{target}"/></Relationships>')
    with ZipFile(file,"x",ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",'''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>
</Types>''')
        z.writestr("_rels/.rels",rel("officeDocument","word/document.xml"))
        z.writestr("word/_rels/document.xml.rels",rel("footer","footer1.xml"))
        z.writestr("word/document.xml",xml(doc))
        z.writestr("word/footer1.xml",xml(foot))


def verify(file, s, steps):
    with ZipFile(file) as z:
        if z.testzip():
            raise ValueError("报告校验失败")
        for name in z.namelist():
            ET.fromstring(z.read(name))
        body = ET.fromstring(z.read("word/document.xml")).find("w:body",NS)
    def text(p):
        return "".join(t.text or "" for t in p.iter(tag("t")))
    actual = []
    for item in body:
        if item.tag == tag("p"):
            actual.append(text(item))
        elif item.tag == tag("tbl"):
            actual.append(tuple(tuple(text(cell) for cell in row.findall("w:tc",NS))
                                for row in item.findall("w:tr",NS)))
    if actual != [x for x,_ in blocks(s, steps)]:
        raise ValueError("正文或表格与快照不符")


def publish(root: Path, snapshot, steps, check, progress):
    folder = runtime.local(root / "AI报告" / ("正式" if runtime.formal() else "演练" if snapshot.demo else "试用"))
    folder.mkdir(parents=True,exist_ok=True)
    name = f"顺单-{getattr(snapshot,'origin','') or ('正式' if runtime.formal() else '模拟')}-{snapshot.date}-{snapshot.at:%H%M%S}-{uuid4().hex[:10]}"
    temp = folder / (name+".part")
    out = folder / (name+".docx")
    if temp.exists():
        raise FileExistsError()
    try:
        progress("生成 Word 正文与表格")
        write(temp,snapshot,steps,check)
        progress("回读核对报告")
        verify(temp,snapshot,steps)
        check()
        runtime.local(folder)
        if out.exists():
            raise FileExistsError()
        temp.rename(out)  # Windows same-volume rename fails if the target already exists.
        return out
    finally:
        temp.unlink(missing_ok=True)
