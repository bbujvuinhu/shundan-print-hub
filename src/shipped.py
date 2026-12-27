"""仅查当前库整批「已发」登记和冻结的包裹明细。打印归档不提供发货依据。"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3
from . import vault

from . import runtime, quantities
from .dispatch import assignment, item_key, order_key, positive

# 当前登记入口只产生整批「已发」。旧库若有明确的整批撤销，须与最终状态一致。
REVERSED = {"撤销发货", "撤销已发", "发货冲正", "冲正", "撤销", "已撤销", "已冲正"}
NON_SHIPPING = {"补打", "已打印", "核验打印", "打印结果未知", "预检", "已导出", "未提交"}


@dataclass(frozen=True)
class Line:
    batch: str
    at: str
    parcel: str
    tracking: str
    platform: str
    shop: str
    order: str
    sku: str
    product: str
    spec: str
    units: int
    line: str
    unit: str = "件"
    # Read-only trace of an empty parcel. A real product may also lack a quantity.
    placeholder: bool = False


@dataclass(frozen=True)
class Day:
    date: str
    scope: str
    lines: tuple[Line,...]
    warnings: tuple[str,...]
    trial: bool

    @property
    def orders(self):
        return len({(r.platform,r.shop,r.order) for r in self.lines if r.order})

    @property
    def packages(self):
        return len({r.parcel for r in self.lines})

    @property
    def batches(self):
        return len({r.batch for r in self.lines})

    @property
    def units(self):
        return sum(r.units for r in self.lines)

    @property
    def goods(self):
        items=Counter()
        for r in self.lines:
            if not r.placeholder:
                items[r.sku,r.product,r.spec]+=r.units
        return items

    @property
    def goods_by_unit(self):
        items=Counter()
        for r in self.lines:
            if not r.placeholder:
                items[r.sku,r.product,r.spec,r.unit]+=r.units
        return items

    @property
    def kind_count(self):
        return len(self.goods_by_unit)

    @property
    def has_placeholders(self):
        return any(r.placeholder for r in self.lines)

    @property
    def headline(self):
        if not self.lines:
            if self.warnings:
                return "发货依据不完整，今日发货量无法核实"
            if self.trial:
                return "本试用库暂无已发记录，未查询正式库"
            return "本库今日暂无已发登记，无法核实仓库实际发货量"
        prefix="总量无法核实，已核实部分　" if self.warnings else "本库登记已发　"
        amounts=quantities.totals((r.unit,r.units) for r in self.lines)
        return prefix+f"{quantities.order_count(self.orders)}　{self.packages} 包　{self.kind_count} 款　{quantities.text(amounts)}"


def _time(value):
    if not isinstance(value,str) or len(value)<19:
        raise ValueError("登记时间缺失")
    try:
        stamp=datetime.fromisoformat(value)
        return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp
    except (ValueError,OverflowError,OSError):
        raise ValueError("登记时间无效") from None


def _effective(events, status, created, now):
    if not events:
        if status=="已发":
            raise ValueError("缺少已发登记")
        raise ValueError("批次状态无法识别")
    active=None
    last=_time(created)
    for ident,parcel,kind,at in events:
        if not ident or parcel or kind not in REVERSED|{"已发"}:
            raise ValueError("缺少整批依据或存在不支持的变更")
        stamp=_time(at)
        if stamp<last or stamp>now:
            raise ValueError("事件时间倒置或晚于当前时间")
        last=stamp
        if kind=="已发":
            # 重复记录沿用首次生效时间，跨日重放也不能成为今天的新登记。
            active=active or stamp
        elif active is None:
            raise ValueError("缺少冲正前的发货记录")
        else:
            active=None
    expected={"已发"} if active else {"待发","已打印","已撤销","已冲正","已取消"}
    if status not in expected:
        raise ValueError("当前状态与事件不一致")
    return active


def _lines(con,bid,name,stamp):
    parts=json.loads(con.execute("SELECT parcels FROM dispatch_batch WHERE id=?",(bid,)).fetchone()[0])
    locks=con.execute("SELECT seq,parcel,page_id FROM dispatch_lock WHERE batch=? ORDER BY seq",(bid,)).fetchall()
    if not name or not isinstance(parts,list) or not parts or len(locks)!=len(parts):
        raise ValueError("包裹明细或锁定记录缺失")
    result=[]
    seen=set()
    for n,(p,lock) in enumerate(zip(parts,locks),1):
        if (not p["page_id"] or p["page_id"] in seen or p["issue"] or p.get("orphan") or not p["items"]
                or tuple(lock)!=(n,p["key"],p["page_id"])):
            raise ValueError("包裹证据与锁定顺序不符")
        seen.add(p["page_id"])
        tokens=set()
        shops=set()
        for r in p["items"]:
            if (not all(isinstance(r[k],str) and r[k].strip()
                        for k in ("platform","shop","order","carrier","tracking","sku","product"))
                    or not isinstance(r["spec"],str) or not positive(r["qty"])
                    or r.get("duplicate") or assignment(r)!=p["key"]):
                raise ValueError("明细缺失、重复或件数无依据")
            token=(*order_key(r),r.get("line") or item_key(r))
            shops.add((r["platform"],r["shop"]))
            if token in tokens or len(shops)!=1:
                raise ValueError("明细重复或跨店归属不明")
            tokens.add(token)
            result.append((Line(name,stamp.isoformat(),p["key"],r["tracking"],*order_key(r),r["sku"],
                                r["product"],r["spec"],int(r["qty"]),r.get("line","")),r.get("packing")=="1"))
    return result


def _ambiguous_packing(groups):
    packages=defaultdict(set)
    orders=defaultdict(set)
    for rows in groups.values():
        for r,_ in rows:
            key=r.platform,r.shop,r.order
            packages[key].add(r.parcel)
            orders[r.parcel].add(key)
    for name,rows in groups.items():
        if any(not packed and (len(packages[r.platform,r.shop,r.order])>1 or len(orders[r.parcel])>1)
               for r,packed in rows):
            yield name


def _snapshot(con, now, *, day=None):
    history=defaultdict(list)
    for bid,ident,parcel,kind,at in con.execute(
            "SELECT batch,id,parcel,kind,at FROM dispatch_event ORDER BY rowid"):
        if kind not in NON_SHIPPING:
            history[bid].append((ident,parcel,kind,at))
    warnings=[]
    groups={}
    for bid,name,created,status in con.execute("SELECT id,name,created,status FROM dispatch_batch ORDER BY rowid"):
        events=history.pop(bid,None)
        if not events and status in ("待发","已打印"):
            continue
        try:
            stamp=_effective(events,status,created,now)
            if stamp and stamp.date()==(day or now.date()):
                groups[name]=_lines(con,bid,name,stamp)
        except (KeyError,TypeError,AttributeError,IndexError,json.JSONDecodeError):
            warnings.append(f"{name}　冻结明细不完整")
        except ValueError as e:
            warnings.append(f"{name}　{e}")
    if history:
        warnings.append(f"{len(history)} 组登记缺少对应批次")
    disputed=set(_ambiguous_packing(groups))
    lines=[]
    for name,rows in groups.items():
        if name in disputed:
            warnings.append(f"{name}　拆包或合包缺少逐包装入依据")
        else:
            lines.extend(r for r,_ in rows)
    from .book import additions
    extra,alerts=additions(con,now,day or now.date())
    return tuple(lines+extra),tuple(warnings+alerts)


def read_today(db, now=None):
    """使用同一只读快照核对状态、登记、明细和锁。没有其他库或外部查询的回退路径。"""
    now=now or datetime.now()
    trial=not runtime.formal()
    scope="本试用库 · 模拟记录，非真实发货" if trial else "本机正式库 · 仅本地登记"
    try:
        path=db.db_path.resolve(strict=True)
        if runtime.root() and path!=(runtime.root()/"data"/"history.sqlite").resolve():
            raise ValueError("会话目录不一致")
        with closing(vault.reader(path)) as con:
            con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN")
            lines,warnings=_snapshot(con,now)
    except (OSError,sqlite3.Error,ValueError):
        lines,warnings=(),("无法读取当前库的完整登记，请检查本地批次记录。",)
    return Day(now.date().isoformat(),scope,lines,warnings,trial)
