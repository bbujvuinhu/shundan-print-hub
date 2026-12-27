"""Read displayed evidence, optionally inspect a local product crop. No mutation or cloud."""
from collections import Counter
from dataclasses import dataclass
from types import SimpleNamespace

from .ai_snapshot import clean
from . import quantities
from .ai_queue import table, text_tables, QueueReport, protected
from .dispatch import positive
from .goods_review import local_caption, match_line


@dataclass(frozen=True)
class Notes:
    headline: str
    text: str
    sources: tuple
    tables: tuple


def reason(text):
    if "未印商品" in text or "下方无明细" in text:
        return "原页未印商品，请补装箱表"
    return clean(text)


def describe(lines, records, check, progress):
    summary = Counter()
    rows, sources = [], []
    pending = 0
    for index, line in enumerate(lines):
        check()
        if index%20==0:
            progress(f"核对商品 {index+1} / {len(lines)}")
        r = records[line.pid]
        items = line.items
        evidence = clean(line.source)
        candidate=False
        if not items and not r.manual_verified and not line.locked and r.source_format=="XPS" and line.alone:
            try:
                check()
                page = SimpleNamespace(source_path=r.source_path,file_hash=r.file_sha256,page_index=r.page_index)
                found = match_line(local_caption(page,r)[1])
                if found:
                    items = ((r.shop_platform,r.shop_name,found["name"],"",found["spec"] or "",
                              "",found["qty"] if positive(found["qty"]) else ""),)
                    evidence = "局部 OCR 候选"
                    candidate=True
            except (ValueError, RuntimeError, OSError, KeyError, IndexError):
                pass
        if line.issue:
            pending += 1
        ref = f"尾号 {line.tail} · 第 {r.page_index} 页"
        sources.append((line.pid,ref))
        for i,(platform,shop,name,sku,spec,location,qty) in enumerate(items or [("","","","","","","")]):
            unit=quantities.unit_at(line,i)
            fields = tuple(map(clean,(name,spec,sku,shop)))
            n = int(qty) if positive(qty) else ""
            status = "待核" if line.issue else "已锁批" if line.locked else "可核"
            rows.append((line.tail,r.page_index,*fields,f"{n} {unit}" if n and not candidate else n,evidence,status))
            if not candidate and not line.issue and name and n and not r.is_duplicate:
                summary[(clean(platform),clean(shop),*fields[:3],unit)] += n
    check()
    amounts=quantities.totals((key[-1],n) for key,n in summary.items())
    head = f"{len(lines)} 张面单　可核 {len(summary)} 款 / {quantities.text(amounts,'—')}　待核 {pending} 张"
    tables=(table("同款汇总",("平台","店铺","品名","规格","货号","数量"),
                  ((*key[:-1],f"{n} {key[-1]}") for key,n in sorted(summary.items())),(1420,1600,2340,1600,1570,970)),
            table("逐页依据",("尾号","页","品名","规格","货号","店铺","数量","来源","状态"),
                  rows,(920,550,1500,1110,950,940,720,1240,1570)))
    return Notes(head,text_tables(tables),tuple(sources),tables)


def report(scope,notes):
    return QueueReport("面单商品整理报告",scope.at,scope.label,notes.headline,
                       (*notes.tables,protected(scope)),
                       ("按平台、店铺、品名、规格、货号和单位汇总。未见字段留空，待核与局部识别候选不参加汇总。",
                        "页号指原面单文件中的页码。数量来自面单或关联明细，不代表已确认订单、实装、成交或已发。"))
