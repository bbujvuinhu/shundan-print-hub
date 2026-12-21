"""Independent multi-batch picking ledger. No printer, receiver or main queue writes."""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
from . import vault
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from . import ai_queue, ai_sort, runtime
from .ai_snapshot import clean
from .ai_tasks import TaskError
from .dispatch import natural, positive, suggest

DEMO = "合成演练"
COPY = "自选副本"
EXAMPLE = "把选中的两批合在一起，同款放一起，按优先表排序，再生成 Word 报告"
PRIORITY = {"B20": 1, "G30": 2, "W10": 3, "T40": 4}
HEADER = "批次,平台,店铺,订单号,运单号,商品名,货号,规格,本包装入件数,状态"
SAMPLE = HEADER + """
早班,云集市,栖川店,101,SD90004101,围巾,W10,湖蓝,2,待打印
早班,云集市,栖川店,102,SD90004102,帆布袋,B20,米白,1,待打印
早班,云集市,栖川店,103,SD90004103,手套,G30,藏青,2,待打印
早班,云集市,栖川店,104,SD90004104,,,,1,待打印
早班,云集市,栖川店,105,SD90004105,围巾,W10,湖蓝,2,已锁定
早班,云集市,栖川店,106,SD90004106,收纳袋,T40,大号,1,已打印
晚班,云集市,海风店,101,SD90004201,帆布袋,B20,米白,4,待打印
晚班,云集市,栖川店,202,SD90004202,收纳袋,T40,大号,1,待打印
晚班,云集市,栖川店,203,SD90004203,帆布袋,B20,米白,3,待打印
晚班,云集市,栖川店,204,SD90004204,帆布袋,B20,黑色,2,待打印
晚班,云集市,栖川店,205,SD90004205,杯垫,P50,圆形,1,待打印
晚班,云集市,栖川店,205,SD90004205,杯垫,P50,圆形,1,待打印
晚班,云集市,栖川店,206,SD90004206,束口袋,T60,小号,1,待打印
晚班,云集市,栖川店,207,SD90004207,束口袋,T60,小号,1,待打印
"""


@dataclass(frozen=True)
class Item:
    uid: str
    wave: str
    platform: str
    shop: str
    order: str
    tracking: str
    product: str
    sku: str
    spec: str
    qty: str
    location: str
    status: str
    origin: str
    reason: str = ""

    @property
    def key(self):
        return self.platform, self.shop, self.sku, self.product, self.spec

    @property
    def tail(self):
        return self.tracking[-4:] or "缺单号"

    @property
    def label(self):
        return " ".join(filter(None, (clean(self.product), clean(self.spec))))

    @property
    def memory_key(self):
        return json.dumps(self.key, ensure_ascii=False)


def check_file(path, formats):
    path = runtime.local(path)
    if path.suffix.lower() not in formats or not path.is_file() or path.stat().st_size > 8_000_000:
        raise TaskError("请选择 D 盘普通文件副本，单个不超过 8 MB。")
    for folder in path.parents:
        if (folder / runtime.MARK).exists() or (folder / "data/history.sqlite").exists() or (
            folder / "history.sqlite").exists() or (folder / "拣货.sqlite").exists():
            raise TaskError("请在各版本数据目录之外选择副本，不能读取业务库。")
    return path


def cells(text):
    grid = csv.reader(StringIO(text.lstrip("\ufeff")), strict=True)
    headers = [v.strip() for v in next(grid, ())]
    if not headers or len(set(headers)) != len(headers) or len(headers) > 128:
        raise TaskError("表头为空、重复或超过 128 列，请先检查。")
    for n, row in enumerate(grid, 2):
        if not any(v.strip() for v in row):
            continue
        if n > 5001 or len(row) != len(headers) or any(
                len(v) > 256 or v.lstrip().startswith(("=", "@", "+", "-"))
                or re.search(r"[\x00-\x1f]", v) for v in row):
            raise TaskError(f"第 {n} 行格式不正确，请用纯数据，最多 5000 行。")
        yield n, dict(zip(headers, (v.strip() for v in row)))


def packing(text, digest, defaults=()):
    mapping = None
    for n, row in cells(text):
        if mapping is None:
            mapping = suggest(list(row))
            if not {"tracking", "qty", "product"} <= mapping.keys():
                raise TaskError("装箱表需要运单号、商品名、件数列。可照随包样例填写。")
            if len([h for h in row if h in ("状态", "打印状态", "批次状态", "处理状态", "发货状态")]) > 1:
                raise TaskError("状态列不唯一，请把保护状态合并为一列。")
        data = {k: row.get(mapping.get(k), "") or dict(defaults).get(k, "") for k in
                ("wave", "platform", "shop", "order", "tracking", "product", "sku", "spec", "qty", "location")}
        data["location"]=""
        status = next((row[h] for h in ("状态", "打印状态", "批次状态", "处理状态", "发货状态") if h in row), "缺状态列")
        if any(row.get(k, "") not in ("", "否", "0", "false") for k in ("锁定", "已锁定", "已打印", "重复", "已发货")):
            status = "锁定或已处理标记"
        yield Item(f"{digest}:{n}", status=status, origin=f"表行 {n} · {digest[:6]}", **data)


def import_copy(path, base, defaults):
    """Parse a read-only snapshot. Store whitelisted fields only, never a path to the input."""
    path = check_file(path, {".xlsx", ".csv", ".xps", ".oxps", ".raw", ".prn", ".tspl"})
    data = path.read_bytes()
    digest = sha256(data).hexdigest()
    suffix = path.suffix.lower()
    temp_root = runtime.local(base)
    if vault.active:
        temp_root = runtime.local(vault.active.root/"tmp/受保护")
        temp_root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=temp_root) as temp:
        copy = Path(temp) / ("input" + suffix)
        if vault.active:
            vault.active.seal(copy,data)
        else:
            copy.write_bytes(data)
        if suffix in (".xlsx", ".csv"):
            sheets = ai_sort.sheets(copy)
            if len(sheets) != 1:
                raise TaskError("请将要试用的工作表单独另存一份。")
            text, _ = ai_sort.read_table(copy, sheets[0], lambda: None)
            return list(packing(text, digest, defaults))
        if suffix in (".xps", ".oxps"):
            from io import BytesIO
            with ZipFile(BytesIO(data)) as archive:
                if sum(f.file_size for f in archive.infolist()) > 48_000_000:
                    raise TaskError("展开后的面单超过 48 MB。")
        from .mdparse import parse_file
        result = []
        for n, r in enumerate(parse_file(copy, enable_ocr=False, defer_ocr=True), 1):
            item = r.items[0] if len(r.items) == 1 else None
            why = ("一包多款，请人工核对" if len(r.items) > 1 else
                   "原件待核" if r.needs_review or r.is_duplicate or r.goods_review or r.is_multi_piece else "")
            result.append(Item(f"{digest}:{n}", r.label_wave or defaults.get("wave", ""),
                               r.shop_platform or defaults.get("platform", ""), r.shop_name or defaults.get("shop", ""),
                               "", r.tracking_no, item.name if item else "", item.sku if item else "",
                               item.specification if item else "", str(item.quantity or "") if item else "",
                               "", "待打印", f"面单 {n} · {digest[:6]}", why))
        return result


def priority(path):
    path = check_file(path, {".xlsx", ".csv"})
    sheets = ai_sort.sheets(path)
    if len(sheets) != 1:
        raise TaskError("优先表只接受一个工作表。")
    text, digest = ai_sort.read_table(path, sheets[0], lambda: None)
    entries = {}
    for n, row in cells(text):
        if set(row) != {"货号", "优先级"} or not row["货号"] or not re.fullmatch(r"[0-9]{1,8}", row["优先级"]):
            raise TaskError(f"请用货号、优先级两列，检查第 {n} 行。")
        value = int(row["优先级"])
        if entries.setdefault(row["货号"], value) != value:
            raise TaskError("同一货号优先级冲突，请核对后重新选择。")
    if not entries:
        raise TaskError("优先表为空。")
    return entries, digest


def tally(ok, issues):
    held={r.tracking.upper() or r.uid for r,why in issues if why.startswith("受保护")}
    todo={r.tracking.upper() or r.uid for r,_ in issues}-held
    return f"{len(ok)+len(held)+len(todo)} 单号 / {len(ok)+len(issues)} 行　可核 {len(ok)} 包　待处理 {len(todo)}　保护 {len(held)}"


def basic_issue(r):
    if r.status in ("","缺状态列"):
        return "打印状态未知，请补状态列"
    if r.status not in ("待打印", "未打印", "待拣", "pending"):
        return "受保护 · " + (clean(r.status) or "状态未知")
    if r.reason:
        return r.reason
    if not r.tracking or not re.fullmatch("[a-zA-Z0-9-]{6,50}", r.tracking):
        return "缺少可靠运单号"
    if re.fullmatch(r"[0-9.]+[Ee][+-]?[0-9]+", r.sku):
        return "货号格式待核"
    if not r.product:
        return "缺商品，请核对原页"
    if not all((r.platform, r.shop, r.product, r.spec, r.wave)):
        return "缺批次、平台、店铺或规格"
    if not positive(r.qty):
        return "件数不明"
    if any(clean(x) == "已隐去" or len(x) > 42 for x in (r.shop, r.platform, r.spec, r.wave, r.product)):
        return "字段过长或疑含收件资料"
    return ""


@dataclass(frozen=True)
class Plan:
    revision: int
    waves: tuple
    before: tuple
    after: tuple
    issues: tuple
    reasons: tuple
    at: datetime
    use_table: bool

    @property
    def changes(self):
        return sum(a.uid != b.uid for a, b in zip(self.before, self.after))


class Ledger:
    """One revision per isolated source. Late arrivals invalidate pending proposals."""
    def __init__(self, base, mode):
        if runtime.formal() or mode not in (DEMO, COPY):
            raise TaskError("仅限独立试用。")
        self.base, self.mode = runtime.local(base), mode
        self.file = runtime.local(self.base / "拣货.sqlite")
        self.db = vault.connect(self.file, timeout=2)
        self.db.execute("CREATE TABLE IF NOT EXISTS picking(source TEXT PRIMARY KEY, rev INTEGER, state TEXT)")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO picking VALUES(?,0,'{}')", (mode,))
        self.reload()
        if self.rev == 0 and mode == DEMO:
            self.reset_demo()

    def reload(self):
        self.rev, data = self.db.execute("SELECT rev,state FROM picking WHERE source=?", (self.mode,)).fetchone()
        self.state = json.loads(data)
        self.items = tuple(Item(**row) for row in self.state.get("rows", []))

    def save(self, **changes):
        with self.db:
            cur = self.db.execute("UPDATE picking SET rev=rev+1,state=? WHERE source=? AND rev=?",
                                  (json.dumps(dict(self.state, **changes), ensure_ascii=False), self.mode, self.rev))
            if cur.rowcount != 1:
                raise TaskError("队列已变化，请重新打开核对。")
        self.reload()

    def reset_demo(self):
        if self.mode != DEMO:
            raise TaskError("自选副本不能随演练重置。")
        self.save(rows=[asdict(r) for r in packing(SAMPLE, "demo11")],
                  memory={}, undo=None, priority=PRIORITY, table="演练优先级", confirmed=False)

    def add(self, rows):
        if self.mode != COPY:
            raise TaskError("请先切换到自选副本。")
        ids = {x.uid for x in self.items}
        new = []
        for r in rows:
            if r.uid not in ids:
                ids.add(r.uid)
                new.append(asdict(r))
        if len(ids) > 5000:
            raise TaskError("试用队列支持 5000 行以内。")
        if new:
            self.save(rows=self.state.get("rows", []) + new)
        return len(new)

    @property
    def waves(self):
        return tuple(dict.fromkeys(r.wave or "未分批" for r in self.items))

    def check(self):
        numbers = Counter(r.tracking.upper() for r in self.items if r.tracking)
        names = defaultdict(set)
        for r in self.items:
            if not basic_issue(r):
                names[r.platform, r.shop, r.sku, r.spec].add(r.product)
        for r in self.items:
            issue = basic_issue(r)
            if not issue:
                if numbers[r.tracking.upper()] > 1:
                    issue = "重复运单或多行包裹，整包隔离"
                elif r.sku and len(names[r.platform, r.shop, r.sku, r.spec]) > 1:
                    issue = "同货号规格品名冲突"
            yield r, issue, "本单明细"

    def plan(self, waves, use_table=True):
        waves = tuple(dict.fromkeys(waves))
        if not waves or not set(waves) <= set(self.waves):
            raise TaskError("请勾选本次参与的批次。")
        ranks = self.state.get("priority") if use_table else {}
        if use_table and not ranks:
            raise TaskError("请先选择货号优先表，或改用同款聚合。")
        first, reasons, ready, issues = {}, {}, [], []
        for r, why, source in self.check():
            if (r.wave or "未分批") not in waves:
                continue
            if why:
                issues.append((r, why))
                continue
            first.setdefault(r.key, len(ready))
            ready.append(r)
            rank = ranks.get(r.sku)
            reasons[r.uid] = (f"优先 {rank}" if rank is not None else "表外置后" if ranks else "同款聚合") + " · " + source
        def order(r):
            return (ranks.get(r.sku, 10**9), first[r.key])
        return Plan(self.rev, waves, tuple(ready), tuple(sorted(ready, key=order)),
                    tuple(issues), tuple(reasons.items()), datetime.now(), use_table)

    def _reorder(self, old, new, undo):
        lookup = {r.uid: r for r in self.items}
        chosen = set(old)
        if [k for k in lookup if k in chosen] != old or sorted(old) != sorted(new) or len(old) != len(chosen):
            raise TaskError("队列顺序有变，未移动。")
        it = iter(new)
        rows = [asdict(lookup[next(it)] if k in chosen else v) for k, v in lookup.items()]
        self.save(rows=rows, undo=undo)
        if [r.uid for r in self.items if r.uid in chosen] != new:
            raise TaskError("持久顺序核对失败，请重新打开。")

    def commit(self, plan):
        if plan.revision != self.rev or not plan.before:
            raise TaskError("数据、记忆或优先表已变，需重新预览。")
        if plan.changes:
            before = [r.uid for r in plan.before]
            after = [r.uid for r in plan.after]
            self._reorder(before, after, dict(before=before, after=after))
        else:
            self.save()
        if self.plan(plan.waves, plan.use_table).before != plan.after:
            raise TaskError("队列核对失败，请检查当前顺序。")

    def undo(self):
        token = self.state.get("undo")
        if not token or not set(token["after"]) <= {r.uid for r, why, _ in self.check() if not why}:
            raise TaskError("没有可撤销的安全调序，或参与面单已转入保护。")
        self._reorder(token["after"], token["before"], None)

    def report(self, plan, applied):
        rows = plan.after
        reasons = dict(plan.reasons)
        state = "已确认队列" if applied else "合并预览 · 未调序"
        details = [(i, clean(r.wave), clean(r.shop), r.tail, clean(r.sku), r.label, r.qty, reasons[r.uid])
                   for i, r in enumerate(rows, 1)]
        total = Counter()
        for r in rows:
            total[r.key] += int(r.qty)
        tables = (
            ai_queue.table(state, ("序号", "原批", "店铺", "尾号", "货号", "商品与规格", "件数", "排序依据"),
                           details, (710, 960, 1050, 910, 980, 2030, 710, 2150)),
            ai_queue.table("同款汇总", ("平台", "店铺", "货号", "商品", "规格", "件数"),
                           [(*map(clean, key), count) for key, count in total.items()],
                           (1550, 1700, 1400, 2250, 1600, 1000)),
            ai_queue.table("隔离明细", ("原批", "尾号", "来源", "待核原因"),
                           [(clean(r.wave), r.tail, r.origin, why) for r, why in plan.issues],
                           (1400, 1100, 2850, 4150)))
        summary = f"{len(plan.waves)} 批　{len(rows)} 包　{len(total)} 款　{sum(total.values())} 件　{tally(rows, plan.issues)}"
        notes = ("只计本次范围内的可核行。每包一行，序号仅限本次范围。原批次和隔离行保留。",
                 "按货号优先级、同店同规格聚合，组内保留原序。表外商品置后。" if plan.use_table else
                 "按首次出现顺序，同店同款同规格聚合，组内保留原序。",
                 "本地试用清单，不代表实际打印、发货或库存。")
        return ai_queue.QueueReport("合并拣货单", plan.at, "、".join(map(clean, plan.waves)),
                                    summary, tables, notes, self.mode == DEMO, self.mode)
