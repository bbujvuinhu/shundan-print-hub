"""按本地收单日期读取一个 WAL 快照。保留匿名、不可变的聚合结果。"""
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import re
import sqlite3
from . import vault

from . import runtime, shipped, quantities
from .dispatch import ShippingDesk, order_key, positive
from .history_db import HistoryDB


def clean(value):
    s = " ".join(str(value or "").split())
    if re.search(r"\d{7}|电话|地址|姓名|收件|寄件|街道|联系人|指令|执行|https?:|[<>{}]", s):
        return "已隐去"
    return s[:42]


@dataclass(frozen=True)
class Snapshot:
    date: date
    at: datetime
    demo: bool
    empty: bool
    orders: int
    parcels: int
    pieces: int
    split: int
    merged: int
    labels: int
    unknown: int
    shops: tuple
    issues: tuple
    goods: tuple
    sent: tuple
    warnings: int
    sent_amounts: tuple = ()

    @property
    def scope(self):
        src = "演练库 · 合成数据" if self.demo else "正式库 · 本机数据" if runtime.formal() else "本机试用库 · 模拟数据"
        return f"{src}　{self.date} 收单　截至 {self.at:%Y-%m-%d %H:%M:%S}"

    @property
    def review(self):
        return sum(x[-1] for x in self.issues)

    @property
    def overview(self):
        if self.empty:
            return "空库 · 尚无收单或登记记录"
        if not self.parcels and not self.review:
            return "所选日期无可确认收单" if self.unknown else "本日收单 0 单，0 包"
        return (f"可确认 {self.orders} 单　核实 {self.parcels} 包 / {self.pieces} 件　"
                f"待核 {self.review} 组（仅面单 {self.labels} 包）")

    @property
    def shipped_quantity(self):
        return quantities.text(dict(self.sent_amounts), f"{self.sent[2]} 件" if self.sent[2] else "待核")

    @property
    def shipping(self):
        o, p, _ = self.sent
        if self.warnings and not p:
            return "登记依据不全，无法核实已发量"
        return ("仅能核实部分，" if self.warnings else "") + (
            f"已发登记 {quantities.order_count(o)} / {p} 包 / {self.shipped_quantity}" if p else "当日无生效已发登记")

    @property
    def advice(self):
        if self.empty:
            return "请导入模拟面单和装箱表，或选择「演练日报」体验非空报告。"
        if self.review or self.unknown:
            return "先在发货工作台核对缺项，再补齐逐包装入数量。待核组未计入已核件数。"
        return "按货号、规格复核装箱数量。发货前请再核对本次快照后到达的面单。"


class _View:
    def __init__(self, conn):
        self.conn = conn

    def batch_transaction(self):
        return nullcontext(self.conn)


def _reason(message):
    for token, label in (("重复","疑似重复"),("冲突","信息冲突"),("同号","同号多包"),
                         ("拆单","拆包缺证"),("合包","合包缺证"),("面单","面单待核"),
                         ("件数","件数缺证"),("品名","商品缺证")):
        if token in message:
            return label
    return "装入依据待核"


def _aggregate(con, day, at, demo, check):
    desk = ShippingDesk(_View(con), initialize=False)
    pages = []
    for i, row in enumerate(con.execute("SELECT * FROM pages ORDER BY rowid")):
        if i % 128 == 0:
            check()
        json.loads(row["parsed_snapshot_json"])
        pages.append(HistoryDB._row_to_waybill_record(row))
    # Use the desk's original matching, corrections, memory and split/merge protections.
    parts = desk.pending(pages)
    frozen = set()
    for bid, name, raw in con.execute("SELECT id,name,parcels FROM dispatch_batch"):
        saved = json.loads(raw)
        try:
            shipped._lines(con, bid, name, at)
        except (ValueError, KeyError, TypeError, IndexError):
            for p in saved:
                p["issue"] = "锁批依据冲突"
        frozen.update(p["key"] for p in saved)
        parts.extend(saved)
    sent, warnings = shipped._snapshot(con, at, day=day)
    check()
    dispatched = {r[0] for r in con.execute(
        "SELECT l.parcel FROM dispatch_lock l JOIN dispatch_batch b ON b.id=l.batch WHERE b.status!='待发' AND b.status!='已打印'")}
    groups, tracks = defaultdict(list), set()
    order_parcels = defaultdict(set)
    dates = {}
    unknown = 0
    for p in parts:
        groups[p["key"]].append(p)
        for r in p["items"]:
            tracks.add(r["tracking"])
            order_parcels[order_key(r)].add(p["key"])
            try:
                stamp = shipped._time(r.get("_received"))
                if stamp > at:
                    raise ValueError()
                dates[p["key"]] = min(dates.get(p["key"], stamp.date()), stamp.date())
            except ValueError:
                unknown += 1
                p["issue"] = "收单时间缺证"
    first = {order:min((dates.get(k, date.min) for k in keys)) for order, keys in order_parcels.items()}
    counts, packages, problems, goods = defaultdict(set), Counter(), Counter(), Counter()
    pieces, merges, split = Counter(), 0, set()
    for i, (key, matches) in enumerate(groups.items()):
        if i % 128 == 0:
            check()
        if dates.get(key) != day:
            continue
        p = matches[0]
        rows = p["items"]
        shops = {(clean(r["platform"]), clean(r["shop"])) for r in rows}
        shop = next(iter(shops)) if len(shops) == 1 else ("", "归属待核")
        issue = p["issue"] if len(matches) == 1 else "重复包裹"
        if not all(r.get("packing") == "1" and positive(r["qty"]) for r in rows):
            issue = issue or "件数缺证"
        if issue:
            problems[shop, _reason(issue)] += 1
            continue
        orders = {order_key(r) for r in rows}
        counts[shop].update(o for o in orders if first[o] == day)
        split.update(o for o in orders if len(order_parcels[o]) > 1)
        merges += int(len(orders) > 1)
        packages[shop] += 1
        for r in rows:
            n = int(r["qty"])
            pieces[shop] += n
            if key not in frozen or key not in dispatched:
                goods[tuple(clean(r.get(k)) for k in ("product","sku","spec","shop"))] += n

    # A waybill has no implied order identity or item quantity. Replayed pages count once.
    only = {}
    for p in pages:
        track = p.tracking_no.upper()
        if track and track in tracks:
            continue
        try:
            received = shipped._time(p.received_at)
            if received > at:
                raise ValueError()
        except ValueError:
            unknown += 1
            continue
        if not track:
            if received.date() == day:
                problems[(("", "未识别"), "面单缺运单号")] += 1
            continue
        key = (track, p.parcel_ref or (p.piece_index if p.is_multi_piece else ""))
        only[key] = min(only.get(key, received.date()), received.date())
    labels = sum(x == day for x in only.values())
    if labels:
        problems[(("", "未关联"), "仅面单，缺装箱表")] += labels
    shops = tuple((*s, len(counts[s]), packages[s], pieces[s]) for s in sorted(packages))
    issues = tuple((*s, reason, n) for (s, reason), n in sorted(problems.items()))
    prep = tuple((*k, n) for k,n in sorted(goods.items()))
    return Snapshot(day, at, demo, not (pages or parts or sent or warnings),
                    sum(map(len,counts.values())), sum(packages.values()), sum(pieces.values()),
                    len(split), merges, labels, unknown, shops, issues, prep,
                    (len({(r.platform,r.shop,r.order) for r in sent if r.order}), len({r.parcel for r in sent}),
                     sum(r.units for r in sent)), len(warnings),
                    tuple(quantities.totals((r.unit,r.units) for r in sent).items()))


def read(path: Path, day, now, demo, check, progress):
    path = runtime.local(path)
    if runtime.formal() and (not runtime.root() or demo):
        raise PermissionError("正式模式仅允许本次会话库")
    if runtime.root():
        expected = runtime.root() / "data/history.sqlite"
        if demo:
            if path.parent.parent != runtime.root() / "tmp" or not path.parent.name.startswith("ai-demo-"):
                raise PermissionError("演练目录无效")
        elif path != expected:
            raise PermissionError("试用库与会话不符")
    with closing(vault.reader(path)) as con:
        con.row_factory = vault.row_type(con)
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        con.execute("SELECT 1 FROM pages LIMIT 1").fetchone()
        at = now or datetime.now()
        progress("已锁定只读快照")
        check()
        return _aggregate(con, day, at, demo, check)
