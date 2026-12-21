"""Recognition cohorts follow page IDs, never the current sort, row index or search."""
import json
import re
from collections import Counter
from datetime import datetime
from uuid import uuid4

from .ai_snapshot import clean


def state(r,issue=""):
    problem=issue or r.goods_review or ("单号待核" if not r.tracking_no or r.needs_review else "")
    if not problem:
        return "已读"
    if re.search("冲突|重复|多页|不一致|归属",problem):
        return "冲突"
    if re.search("低置信|看不清|模糊|没读清|件数|数量|待补",problem):
        return "低置信"
    if re.search("空白|未印|无字|留空",problem+r.goods_origin):
        return "无字"
    return "无法识别" if not r.items or not r.tracking_no else "待核"


def snapshot(r,issue=""):
    return dict(status=state(r,issue),field=clean(issue or r.goods_review or ("运单号" if r.needs_review else "")),
                goods=clean("、".join(f"{i.name} {i.specification} × {i.quantity or '？'}" for i in r.items)),
                tail=r.tracking_no[-4:],wave=clean(r.label_wave or "未分批"),
                source=clean(r.product_source or r.parse_method))


def groups(rows,before):
    by={}
    levels={"已读":0,"待核":1,"低置信":2,"冲突":3,"无字":4,"无法识别":5}
    for pid,(key,a,b) in rows.items():
        value=(a if before else b)["status"]
        if levels[value]>=levels.get(by.get(key),-1):
            by[key]=value
    return by


def totals(rows):
    start=groups(rows,True)
    end=groups(rows,False)
    n=Counter(end.values())
    misses=n["无字"]+n["无法识别"]
    problem=len(end)-n["已读"]
    fixed={k for k,v in end.items() if v=="已读" and start[k]!="已读"}
    cloud={k for k,a,b in rows.values() if k in fixed and "DeepSeek" in b["source"]}
    simulated={k for k,a,b in rows.values() if k in fixed and "模拟补读" in b["source"]}
    return dict(total=len(end),ok=n["已读"],suspect=problem-misses,missing=misses,
                review=problem,before=len(start)-Counter(start.values())["已读"],
                resolved=len(fixed),cloud=len(cloud),simulated=len(simulated),conflict=n["冲突"],blank=n["无字"])


class Rounds:
    def __init__(self,db):
        self.db=db
        self.active=""
        self.pending={}
        self.dismissed=set()
        self.fresh=set()
        self.scopes=set()
        with db.batch_transaction() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS read_round(
                     cohort TEXT,pid TEXT,parcel TEXT,first TEXT,latest TEXT,PRIMARY KEY(cohort,pid))""")
            c.execute("CREATE INDEX IF NOT EXISTS read_pid ON read_round(pid)")
            row=c.execute("SELECT cohort FROM read_round ORDER BY rowid DESC LIMIT 1").fetchone()
            if row:
                self.active=row[0]

    def start(self,records,job,cohort=""):
        from hashlib import sha256
        self.active=cid=cohort or datetime.now().strftime("%m-%d %H:%M:%S")+" · "+uuid4().hex[:5]
        self.fresh.add(cid)
        self.scopes.add(cid)
        if job:
            self.pending[job]=cid
        with self.db.batch_transaction() as c:
            c.executemany("INSERT OR IGNORE INTO read_round VALUES(?,?,?,NULL,NULL)",
                [(cid,r.page_id,sha256((r.tracking_no.upper() or r.page_id).encode()).hexdigest()) for r in records])
        return cid

    def update(self,records,lines):
        # No pending cohort can be committed. Avoid opening a write
        # transaction and rescanning all its rows on every partial OCR update.
        pending=set(self.pending.values())
        scopes=tuple((self.scopes|{self.active})-pending-{""})
        if not scopes:
            return
        current={r.page_id:r for r in records}
        issues={r.pid:r.issue for r in lines if r.version[1]=="pending" and not r.locked}
        with self.db.batch_transaction() as c:
            changes=[]
            for cid,pid,old,latest in c.execute("SELECT cohort,pid,first,latest FROM read_round WHERE cohort IN ("+
                    ",".join("?" for _ in scopes)+")",scopes):
                if pid not in current:
                    continue
                rec=current[pid]
                if rec.batch_state!="pending" and old:
                    continue
                new=json.dumps(snapshot(rec,issues.get(pid,"")),ensure_ascii=False)
                if new!=latest:
                    changes.append((new,new,cid,pid))
            self.scopes=set(self.pending.values())
            c.executemany("UPDATE read_round SET first=coalesce(first,?),latest=? WHERE cohort=? AND pid=?",changes)

    def list(self):
        with self.db.batch_transaction() as c:
            return [r[0] for r in c.execute("SELECT cohort FROM read_round GROUP BY cohort ORDER BY max(rowid) DESC")]

    def rows(self,cid=None):
        with self.db.batch_transaction() as c:
            return {pid:(key,json.loads(a),json.loads(b)) for pid,key,a,b in c.execute(
                "SELECT pid,parcel,first,latest FROM read_round WHERE cohort=? AND first IS NOT NULL ORDER BY rowid",
                (cid or self.active,))}
