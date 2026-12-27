"""A frozen projection of the authorised queue, joined to existing print receipts.

The manifest deliberately has no shipping status, recipient, filename, or raw order number.
The only authorities for a print outcome are print_attempts and print_batches.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import re
import uuid

from . import runtime, queue_metrics, quantities
from .dispatch import _workbook, _save_book, digest, dump, positive


def safe(value):
    text = re.sub(r"[\x00-\x1f]", " ", str(value or "")).strip()
    if re.search(r"地址|收件|联系电话|寄件|电话|手机|街道|门牌|路\d+号|\d{11,}", text):
        return ""
    return text[:512]


def shop(line):
    return next((i[1] for i in line.items if i[1]), line.merchant)


def describe(line):
    return "、".join(f"{name} {spec} × {str(qty)+quantities.unit_at(line,i) if qty else '待核'}"
                    for i,(_,_,name,_,spec,_,qty) in enumerate(line.items)) or "缺明细"


def page(line, seq, reason=""):
    # Match projection keys exactly. No normalisation across shops, SKUs or specs.
    goods = []
    for j, (platform, store, name, sku, spec, _, qty) in enumerate(line.items):
        values = [platform, store, name, sku, spec]
        fields = [safe(v) for v in values]
        if not reason and (not name or not positive(qty) or any(str(a or "") != b for a,b in zip(values,fields))):
            reason = "商品或数量依据不足"
        if name and not reason:
            units = getattr(line, "item_units", ())
            unit = safe(units[j]) if j < len(units) else ""
            goods.append(dict(platform=fields[0], shop=fields[1], name=fields[2], sku=fields[3],
                              spec=fields[4], qty=int(qty), row=j+1, unit=unit or "件"))
    if not reason and (not goods or sum(x["qty"] for x in goods) != line.quantity):
        reason = "缺少可核商品行"
    if not reason and line.split and not line.orders:
        reason = "分拆缺少逐包装入依据"
    if not reason and len(goods)>1 and not line.orders:
        keys = [(g["sku"],g["name"],g["spec"]) for g in goods]
        if len(set(keys))!=len(keys) and getattr(line, "checked_total", None) != line.quantity:
            reason = "同页重复商品行，需核对装入件数"
    return dict(seq=seq, pid=line.pid, version=line.version[0], file=line.version[3],
                page=line.version[4], tail=line.tail, wave=safe(line.batch), source=safe(line.source),
                shop=safe(shop(line)), goods=goods if not reason else [], reason=reason,
                lock=line.version[6] or "", ref=digest(line.tracking or line.pid)[:12])


def plan(records, settings):
    pages = [page(r._preview_line,n) for n,r in enumerate(records,1)]
    if not pages or len({p["pid"] for p in pages}) != len(pages):
        raise ValueError("没有可提交的独立页")
    first = records[0]
    excluded = getattr(first, "_excluded", [])
    return dict(format=1, copies=settings.copies, paper=settings.summary_text(),
                bills=queue_metrics.numbers([r._preview_line for r in records]),
                pages=pages, other=excluded, hidden=getattr(first, "_outside", 0))


def approved_page(p, seq, *, trial_copy=False):
    """The manifest and successful first-print evidence must use the same reviewed goods."""
    reason = p.line.issue
    if p.parent or p.risk[1] or trial_copy:
        reason = "补打不新增备货"
    elif p.version[1] == "failed":
        # Discard only the previous attempt's status, retaining any actual goods issue.
        reason = p.line.retry_issue
    return page(p.line, seq, reason)


def freeze(con, run, records, settings, trial=False, *, approval=None):
    if trial == runtime.formal():
        raise PermissionError("打印清单与会话不一致")
    con.execute("""CREATE TABLE IF NOT EXISTS print_manifest(
        run TEXT PRIMARY KEY, trial INTEGER NOT NULL, created TEXT NOT NULL,
        facts TEXT NOT NULL, checksum TEXT NOT NULL)""")
    if approval:
        pages=[]
        for seq,p in enumerate(approval.pages,1):
            if p.line:
                pages.append(approved_page(p,seq,trial_copy=trial and getattr(records[seq-1],"_trial","")))
            else:
                pages.append(dict(seq=seq,pid=p.pid,version=p.version[0],file=p.identity[0],
                    page=p.identity[1],tail=p.identity[4][-4:],wave="",source="",shop="",
                    goods=[],reason="补打不新增备货",lock="",ref=digest(p.pid)[:12]))
        facts=dict(format=1,copies=settings.copies,paper=settings.summary_text(),pages=pages,
            bills=len({r.tracking_no or r.page_id for r in records}),other=json.loads(approval.excluded),
            hidden=approval.hidden)
    else:
        facts=plan(records,settings)
    if trial:
        for r,p in zip(records,facts["pages"]):
            p.update(tracking=r.tracking_no, platform=r.shop_platform, carrier=r.carrier, parcel=r.parcel_ref,
                     shop=r.shop_name or p["shop"], piece=r.piece_index,total=r.piece_total)
    created=datetime.now().isoformat(timespec="seconds")
    con.execute("INSERT INTO print_manifest VALUES(?,?,?,?,?)",
                (run,int(trial),created,dump(facts),digest([run,trial,created,facts])))


def simulate(db, records, settings):
    from .live_queue import check_snapshot, validate_output
    if runtime.formal():
        raise PermissionError("正式窗口不可模拟")
    run="sim_"+uuid.uuid4().hex[:12]
    validate_output(db,records)
    with db.batch_transaction() as con:
        check_snapshot(con,records,db)
        freeze(con,run,records,settings,True)
    return run


def recent(db):
    with db.batch_transaction() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='print_manifest'").fetchone():
            return []
        return [(key,stamp.replace("T"," ")) for key,stamp in c.execute(
            "SELECT run,created FROM print_manifest WHERE trial=? ORDER BY rowid DESC LIMIT 30",
            (int(not runtime.formal()),))]


def _reason(attempt, batch):
    state = attempt["status"]
    if state=="reverted":
        return "本批已撤回"
    if state=="confirmed":
        return ""
    if state=="failed":
        return "前段异常，未提交" if "本段未提交" in attempt["error_message"] else "提交失败或已核未出纸"
    if state=="submitted":
        if batch["verify_status"] in ("verified","verified_by_submit"):
            return ""
        if batch["status"] in ("partial_failed","unknown") and batch["verify_status"]=="render_failed":
            return ""  # explicit success in an earlier segment, no claim of physical output
    return "结果未明，请查打印记录"


def _groups(pages):
    groups={}
    for p in pages:
        for item in p["goods"]:
            key=tuple(item[k] for k in ("platform","shop","sku","name","spec"))+(item.get("unit") or "件",)
            # A lone name, an unscoped shop or unknown SKU/spec is only a page-local fact.
            if not key[0] or not key[1] or not (key[2] or key[4]):
                key+=(p["pid"],item["row"])
            group=groups.setdefault(key,dict(item,units=0,positions=[],local=len(key)>6))
            group["units"]+=item["qty"]
            if not group["positions"] or group["positions"][-1]!=p["seq"]:
                group["positions"].append(p["seq"])
    return sorted(groups.values(),key=lambda g:-g["units"])


def summarize(facts, batch=None):
    trial = batch is None
    attempts = {} if trial else {a["page_id"]:a for a in batch["attempts"]}
    if not trial and ([p["pid"] for p in facts["pages"]] != batch["locked_page_ids"] or
                      len(attempts)!=len(facts["pages"])):
        raise ValueError("回执页序不完整，暂停核算")
    counted, rejected = [], []
    states=Counter()
    for p in facts["pages"]:
        if trial:
            status, reject="模拟",""
        else:
            a=attempts.get(p["pid"])
            if not a or a["seq_in_batch"]!=p["seq"]:
                raise ValueError("回执页与清单不符")
            reject=_reason(a,batch)
            status=reject or ("人工确认" if a["status"]=="confirmed" else "已提交")
        states[status]+=1
        reason=reject or ("补打不新增备货" if not trial and a["reprint_flag"] else p["reason"])
        if reason:
            rejected.append(dict(p,reason=reason,status=status))
            continue
        counted.append(dict(p,status=status))
    groups=_groups(counted)
    if trial:
        title="模拟完成"
    elif states["已提交"]+states["人工确认"]==len(facts["pages"]):
        title="人工已确认" if not states["已提交"] else "已提交"
    elif states["已提交"]+states["人工确认"]:
        title="部分提交"
    elif any("未明" in s for s in states):
        title="结果未明"
    elif batch["status"]=="reverted":
        title="已撤回"
    else:
        title="未提交成功"
    excluded=rejected+facts["other"]
    return dict(trial=trial,title=title,paper=facts["paper"],copies=facts["copies"],bills=facts["bills"],
                pages=counted,groups=groups,excluded=excluded,
                planned=len(facts["pages"]),hidden=facts["hidden"],states=dict(states),
                sheets=(states["模拟"]+states["已提交"]+states["人工确认"])*facts["copies"],
                units=sum(g["units"] for g in groups))


def load(db,run):
    with db.batch_transaction() as c:
        trial=not runtime.formal()
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='print_manifest'").fetchone():
            raise ValueError("旧批次缺少商品快照，无法回算")
        row=c.execute("SELECT created,facts,checksum FROM print_manifest WHERE run=? AND trial=?",
                      (run,int(trial))).fetchone()
        if not row:
            raise ValueError("该批没有可核实的商品快照，无法回算")
        stamp,body,checksum=row
        facts=json.loads(body)
        if digest([run,trial,stamp,facts])!=checksum or facts["format"]!=1:
            raise ValueError("清单校验未通过")
        batch=None if trial else db.get_print_batch(run)
        if not trial and not batch:
            raise ValueError("缺少对应批次")
        return dict(summarize(facts,batch),run=run,time=stamp.replace("T"," "))


def current(db, frozen):
    """Apply only addenda to the matching first receipt. load() stays immutable."""
    if frozen["trial"]:
        return frozen
    from . import book
    corrected = {(r["pid"],r["seq"],r["file"],r["page"]):r for r in book.snapshot(db)
                 if r["run"]==frozen["run"] and not r["issue"] and not r["batch"]
                 and (r["changes"] or r.get("retry_missing") or r.get("quantity_issue"))}
    if not corrected:
        return frozen
    pages, excluded, changes = [], [], []
    for p in frozen["pages"] + frozen["excluded"]:
        r = corrected.get((p["pid"],p.get("seq"),p.get("file"),p["page"]))
        if (not r or p.get("status") not in ("已提交","人工确认")
                or p["reason"]=="补打不新增备货" or p.get("lock")):
            (excluded if p["reason"] else pages).append(p)
            continue
        goods = [dict(g, row=i, platform=g.get("platform",r["platform"]), shop=g.get("shop",r["shop"]),
                      sku=g.get("sku",""), spec=g.get("spec","")) for i,g in enumerate(r["goods"],1)]
        changes.extend((p["seq"],*change) for change in r["changes"])
        if goods:
            pages.append(dict(p, goods=goods, reason=""))
        else:
            excluded.append(dict(p, goods=[], reason=r.get("quantity_issue") or "重试凭据缺件数，请核原件补录"))
    pages.sort(key=lambda p:p["seq"])
    groups = _groups(pages)
    return dict(frozen, pages=pages, excluded=excluded, groups=groups,
                units=sum(g["units"] for g in groups), changes=changes, original_units=frozen["units"],
                original_amounts=quantities.grouped(frozen))


def shipment(db,report):
    """Live registration evidence is separate from the frozen submission."""
    if report["trial"]:
        return "演练不登记发货"
    from .shipped import _effective, _lines, NON_SHIPPING
    count=0
    try:
        with db.batch_transaction() as c:
            groups={}
            for p in report["pages"]:
                if p["lock"]:
                    groups.setdefault(p["lock"],set()).add(p["pid"])
            for key,pids in groups.items():
                name,created,status=c.execute("SELECT name,created,status FROM dispatch_batch WHERE id=?",(key,)).fetchone()
                events=[tuple(e) for e in c.execute("SELECT id,parcel,kind,at FROM dispatch_event WHERE batch=? ORDER BY rowid",(key,))
                        if e[2] not in NON_SHIPPING]
                if not events and status in ("待发","已打印"):
                    continue
                stamp=_effective(events,status,created,datetime.now())
                if stamp:
                    _lines(c,key,name,stamp)
                    linked={r[0] for r in c.execute("SELECT page_id FROM dispatch_lock WHERE batch=?",(key,))}
                    if not pids<=linked:
                        raise ValueError("锁批页变化")
                    count+=len(pids)
        return f"按原锁批查到已发登记 {count} 包" if count else "未查到原锁批已发登记"
    except Exception:
        return "发货登记待核，请查发货簿"


def export(db,report,path):
    frozen=load(db,report["run"])
    effective=current(db,frozen)
    if report!=frozen and report!=effective:
        raise ValueError("回执已变，请重新打开清单")
    report=effective
    target=runtime.local(path)
    if target.suffix.lower()!=".xlsx" or target.exists():
        raise ValueError("请使用新的 .xlsx 文件名")
    book,sheet,add=_workbook()
    head=["平台","店铺","商品编码","商品名","规格"]
    amounts=quantities.grouped(report)
    label="件数" if quantities.standard(amounts) else "数量"
    summary=sheet("备货汇总",[*head,label,"包数","出纸序号","口径","单位"])
    details=sheet("逐页明细",["出纸序号","行","原批","尾号","原页","来源",*head,label,"回执","单位"])
    missed=sheet("未计入",["出纸序号","店铺","原批","尾号","原页","原因"])
    notes=sheet("口径",["项目","记录"])
    notes.column_dimensions["B"].width=64
    missed.column_dimensions["F"].width=38
    for g in report["groups"]:
        add(summary,[g["platform"],g["shop"],g["sku"],g["name"],g["spec"],g["units"],len(g["positions"]),
                     "、".join(map(str,g["positions"])),"仅本行" if g["local"] else report["title"],g.get("unit") or "件"])
    for p in report["pages"]:
        for x in p["goods"]:
            add(details,[p["seq"],x["row"],p["wave"],p["tail"],p["page"],p["source"],
                         x["platform"],x["shop"],x["sku"],x["name"],x["spec"],x["qty"],p["status"],x.get("unit") or "件"])
    for p in report["excluded"]:
        add(missed,[p["seq"] or "未选入",p["shop"],p["wave"],p["tail"],p["page"],p["reason"]])
    for label,value in [("批次",report["run"]),("时间",report["time"]),("结果",report["title"]),
                        ("分店统计项数",len(report["groups"])),(quantities.column(amounts,"备货件数","备货"),report["units"]),("提交或模拟张数",report["sheets"]),
                        ("设置",report["paper"]),("范围外页",report["hidden"]),("发货",shipment(db,report)),
                        ("说明","序号按单份授权顺序。多份和补打不增加备货，提交不能证明实物出纸。")]:
        add(notes,[label,value])
    if len(amounts)>1:
        add(notes,["分单位数量",quantities.text(amounts)])
        add(notes,["数量说明","合计仅保留原数值，不同单位不换算。"])
    if "original_units" in report:
        original_amounts=report["original_amounts"]
        add(notes,[quantities.column(original_amounts,"印时件数","印时"),frozen["units"]])
        if len(original_amounts)>1:
            add(notes,["印时分单位数量",quantities.text(original_amounts)])
        add(notes,["印后口径","汇总及逐页明细使用发货簿当前明细，印时记录另列，勿重复相加"])
        original=sheet("印时明细",["出纸序号","商品编码","商品名","规格","件数" if quantities.standard(original_amounts) else "数量","单位","未计原因"])
        for p in frozen["pages"]+frozen["excluded"]:
            for g in p.get("goods") or [{}]:
                add(original,[p["seq"],g.get("sku",""),g.get("name",""),g.get("spec",""),g.get("qty"),
                              g.get("unit") or ("件" if g else ""),p["reason"]])
    if report.get("changes"):
        from .book import detail
        journal=sheet("印后更正",["出纸序号","商品名","规格","数量","更正时间","操作","货号","单位","更正前"])
        for seq,method,stamp,before,after in report["changes"]:
            for g in after:
                add(journal,[seq,g["name"],g.get("spec",""),g["qty"],stamp,method,g.get("sku",""),
                             g.get("unit") or "件",detail(before)])
    from .desk_queue import live_notes
    amendments=live_notes(db,report) if report["trial"] else {}
    if amendments:
        journal=sheet("印后更正",["出纸序号","商品名","规格","件数","更正时间","口径"])
        for item in sorted(amendments.values(),key=lambda x:x["seq"]):
            add(journal,[item["seq"],item["name"],item["spec"],item["qty"],item["stamp"],"独立记录，不累加到印时件数"])
    _save_book(book,target)
