"""Immutable, privacy-filtered evidence for both the desktop and Word."""
from dataclasses import dataclass
from datetime import datetime

from .ai_snapshot import clean
from . import runtime, quantities
from .shipped import _time
from .ai_tasks import TaskError


def table(title, heads, rows, widths):
    if len(heads)!=len(widths) or sum(widths)>9546:
        raise ValueError("列宽无效")
    return (title, tuple(heads),
            tuple(tuple("" if v is None else str(v) for v in row) for row in rows),
            tuple(widths))


def text_tables(tables):
    return "\n\n".join("\n".join((title, "\t".join(heads), *("\t".join(row) for row in rows)))
                       for title, heads, rows, _ in tables if rows)


@dataclass(frozen=True)
class QueueReport:
    title: str
    at: datetime
    label: str
    headline: str
    tables: tuple
    notes: tuple
    demo: bool = False
    origin: str = ""

    @property
    def date(self):
        return self.at.date()

    @property
    def scope(self):
        if runtime.formal():
            return f"正式库　{self.label}　截至 {self.at:%Y-%m-%d %H:%M:%S}"
        return f"本机试用库 · {self.origin or '模拟数据'}　{self.label}　截至 {self.at:%Y-%m-%d %H:%M:%S}"

    @property
    def text(self):
        return "\n".join((self.headline, self.scope, text_tables(self.tables), *self.notes))


@dataclass(frozen=True)
class Scope:
    at: datetime
    label: str
    lines: tuple
    slots: tuple
    excluded: tuple


def select(lines, arg, day, at, group, picked=None, *, sorting=False):
    """Keep a full batch slot map even when only today's pages may be moved."""
    merged=group=="*"
    if merged:
        group=None
    use_orders="订单" in arg
    first={}
    all_dates={}
    for row in lines:
        dates=[]
        if row.orders and use_orders:
            for platform,shop,number,received,_ in row.orders:
                key=(platform,shop,number)
                try:
                    stamp=_time(received)
                    if stamp>at:
                        raise ValueError()
                    first[key]=min(first.get(key,stamp.date()),stamp.date())
                except ValueError:
                    first[key]=datetime.min.date()
                dates.append(key)
        all_dates[row.pid]=dates
    eligible_groups={r.group for r in lines if not r.issue and not r.locked
                     and (picked is None or r.pid in picked)}
    if sorting and not merged and not group and len(eligible_groups)>1:
        raise TaskError("涉及多个批次，请在队列选择一批后重试。")
    if sorting and not merged and not group and eligible_groups:
        group=next(iter(eligible_groups))
    visible=[r for r in lines if not r.issue and not r.locked and (not group or r.group==group)]
    slots=tuple((r.pid,i) for i,r in enumerate(visible,1))
    label=next((r.batch for r in lines if r.group==group), "在台面单")
    label=clean(label or "未分批")
    if picked is not None:
        label+=" · "+("当前页" if "当前页" in arg else "选中范围")
    if day:
        label+=f" · {day} "+("本库收单" if use_orders else "接收面单")
    included=[]
    excluded=[]
    for row in lines:
        if picked is not None and row.pid not in picked:
            continue
        if group and row.group!=group and not (row.issue and row.batch=="未分批"):
            if row.locked and sorting:
                excluded.append((row.tail,"锁批保护，未调整"))
            continue
        if day:
            keys=all_dates[row.pid]
            if keys:
                dates={first[k] for k in keys}
            else:
                try:
                    stamp=_time(row.received)
                    dates={stamp.date()} if stamp<=at else set()
                except ValueError:
                    dates=set()
            if dates!={day}:
                why=("时间缺证" if not dates or datetime.min.date() in dates else
                     "合包跨收单日" if len(dates)>1 else "其他收单日")
                excluded.append((row.tail,why))
                continue
        included.append(row)
    if not included:
        raise TaskError("所选范围没有符合条件的在台面单。请核对日期、批次或勾选范围。")
    return Scope(at,label,tuple(included),slots,tuple(excluded))


def protected(scope):
    rows=[(r.tail, "锁批保护" if r.locked else "原页商品区空白，请补装箱表" if "商品区空白" in r.source
           else clean(r.issue)) for r in scope.lines if r.locked or r.issue]
    rows.extend(scope.excluded)
    return table("待核与排除项",("面单尾号","原因"),rows,(1900,7600))


def sort_report(scope,rule,proposal,after):
    lines={r.pid:r for r in scope.lines}
    matched=dict(proposal.reasons)
    seq=[]
    if tuple(pid for pid,_ in after)!=proposal.after:
        raise TaskError("顺序回读不符，未生成报告。")
    for pid,pos in after:
        r=lines[pid]
        seq.append((pos,r.tail,clean(r.batch),clean(r.title),quantities.text(quantities.selection([r])) if r.quantity else "",matched[pid]))
    groups=[table("主队列实际顺序",("序号","尾号","原批","商品与规格","数量","排序依据"),
                  seq,(830,960,1350,3320,920,2120)),protected(scope)]
    has_order=sum(bool(lines[k].orders) for k in proposal.after)
    note=f"依据　{rule.title}。同序稳定，未匹配置后。未调整其他日期、待核及锁定面单。"
    if rule.cluster:
        note+=" 同一顺位按平台、店铺、货号或品名与规格聚合同款，组内保留原序。"
    notes=(note, f"共 {len(after)} 张参与，关联订单明细 {has_order} 张，仅面单 {len(after)-has_order} 张。"
           "序号为本批未筛选队列位置，范围外的位置跳过。",
           "订单按本库可见的首次收单时间归日，仅面单按接收时间。数量来自面单或关联明细，不代表成交、装入或已发。")
    return QueueReport("面单调序报告",scope.at,scope.label,proposal.summary,tuple(groups),notes)


def daily_tables(result):
    from .ai_word import sections
    s=result.snapshot
    grids=sections(s)
    tables=[]
    for k in dict.fromkeys((*result.plan.steps,"overview","issues")):
        if k in grids and grids[k][2]:
            tables.append(table(*grids[k]))
    return tuple(tables)
