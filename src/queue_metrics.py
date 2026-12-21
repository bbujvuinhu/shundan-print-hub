"""首页按实体页排序，待核按唯一运单计数，表格未关联行只给入口。"""
from collections import Counter
import re


def reason(issue):
    for title, pattern in [
        ("结果未明","提交中|未明|未知出纸"), ("提交失败","打印失败"), ("缺原件","原件缺失|更换"),
        ("状态保护","表格保护|已打印|已锁定"), ("归属冲突","冲突|重复|分摊|同号|多页|不一致"),
        ("单号","单号|运单号"), ("缺件数","件数|数量"), ("缺商品","商品|明细|品名")]:
        if re.search(pattern,issue):
            return title
    return "其他"


def numbers(rows):
    return len({row.tracking.strip().upper() or row.pid for row in rows})


def summarize(lines,records,desk):
    issues=[r for r in lines if r.issue]
    counted=set()
    causes=Counter()
    for r in issues:
        key=r.tracking.upper() or r.pid
        if key not in counted:
            counted.add(key)
            causes[reason(r.issue)]+=1
    tracks={r.tracking_no.upper() for r in records}
    missing=set()
    with desk.db.batch_transaction() as db:
        import json
        for ident,raw in db.execute("SELECT id,coalesce(nullif(revised,''),raw) FROM dispatch_input WHERE disabled=0"):
            code=json.loads(raw).get("tracking","").upper()
            if not code or code not in tracks:
                missing.add(code or ident)
        printed=db.execute("""SELECT count(*) FROM (SELECT page_id FROM completed_tasks
            UNION SELECT p.page_id FROM pages p LEFT JOIN print_batches b ON p.last_batch_id=b.batch_id
            WHERE p.batch_state='confirmed' OR (p.batch_state='submitted' AND b.verify_status IN ('verified','verified_by_submit')))""").fetchone()[0]
    return causes,printed,len(missing)
