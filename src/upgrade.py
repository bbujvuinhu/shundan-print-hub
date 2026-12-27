"""只在新目录做 SQLite 快照、升级和恢复。原始文件不交给 SQLite 打开。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import uuid

from . import runtime
from .dispatch import ShippingDesk
from .history_db import HistoryDB

DB = "data/history.sqlite"
WORK = "升级副本"
SAVE = "原版快照"
READY = "对账完成.json"
CLOSED = "已生成回退副本.json"
BASE = {"source_files", "pages", "waybill_history", "print_batches", "print_attempts",
        "operation_logs", "completed_tasks"}
EXT = {"dispatch_lock", "completed_reprint"}
DESK = {"dispatch_input", "dispatch_history", "dispatch_setting", "dispatch_batch",
        "dispatch_evidence", "dispatch_event"}
STATES = {"pending": "待打印", "submitting": "结果未知", "unknown": "结果未知",
          "submitted": "已打印", "printed": "已打印", "confirmed": "已打印", "failed": "打印失败",
          "reverted": "已撤回"}
FILES = ("config/settings.json", "config/sort_presets.json", "config/print_settings.json", "carriers.json")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save_json(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


def read_json(path):
    return json.loads(path.read_text("utf-8-sig"))


def inputs(root):
    """仅列出支持迁移的文件，绝不递归打开用户原件、队列、导出、密钥或脚本。"""
    db = runtime.local(root / DB)
    if not db.is_file() or db.stat().st_size < 100:
        raise ValueError("请选择含 data\\history.sqlite 的旧数据根目录")
    if (root / (DB + "-journal")).exists():
        raise ValueError("存在未决回滚日志，请用原程序核对后正常退出")
    paths = [db, root / (DB + "-wal"), *(root / n for n in FILES)]
    rules = runtime.local(root / "rules")
    paths.extend(rules.glob("*.json"))
    return {p.relative_to(root).as_posix(): p for p in paths if runtime.local(p).is_file()}


def signatures(files):
    return {name: sha(path) for name, path in files.items()}


def revision(root):
    return signatures(inputs(root))


def space(folder, files):
    # 旧文件暂存、原版快照、工作副本、WAL 和索引重建余量。
    required = 6 * sum(p.stat().st_size for p in files.values()) + 32 * 1024 * 1024
    if shutil.disk_usage(folder).free < required:
        raise OSError(f"磁盘不足，至少预留 {required // 1048576 + 1} MB")


def copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as f, dst.open("xb") as out:
        shutil.copyfileobj(f, out, 1024 * 1024)


def verify_wal(path):
    """SQLite 会忽略校验失败后的帧，预演必须显式报告，不能把丢单当作成功。"""
    if not path.exists() or not path.stat().st_size:
        return
    with path.open("rb") as stream:
        header = stream.read(32)
        size = int.from_bytes(header[8:12], "big")
        if (len(header) != 32 or header[:4] not in (b"7\x7f\x06\x82", b"7\x7f\x06\x83")
                or int.from_bytes(header[4:8], "big") != 3007000
                or size not in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)):
            raise ValueError("WAL 文件头损坏，请用原程序核对")
        order = ">II" if header[3] & 1 else "<II"
        a = b = 0

        def verify(block, wanted):
            nonlocal a,b
            for x,y in struct.iter_unpack(order, block):
                a = (a + x + b) & 0xffffffff
                b = (b + y + a) & 0xffffffff
            if struct.pack(">II", a,b) != wanted:
                raise ValueError("WAL 校验失败，请先在原程序核对并正常退出")

        verify(header[:24],header[24:])
        while frame := stream.read(size + 24):
            if len(frame) != size + 24 or frame[8:16] != header[16:24]:
                raise ValueError("WAL 帧不完整或含旧周期残帧，请先正常退出原程序")
            verify(frame[:8]+frame[24:], frame[16:24])


def snapshot(root, dest):
    """双端校验源文件。SQLite 在临时副本上读已提交的 WAL 帧并执行在线备份。"""
    files = inputs(root)
    start = signatures(files)
    dest.mkdir()
    (dest / "data").mkdir()
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        temp = Path(temp)
        for name, path in files.items():
            out = (temp if name.startswith("data/") else dest) / name
            copy_file(path, out)
            if sha(out) != start[name]:
                raise ValueError(f"文件在复制期间发生变化：{name}")
        if start != revision(root):
            raise ValueError("来源变化，快照无效")
        verify_wal(temp / (DB+"-wal"))
        with (closing(sqlite3.connect((temp / DB).as_uri()+"?mode=ro", uri=True)) as raw,
              closing(sqlite3.connect(dest / DB)) as backup):
            raw.execute("PRAGMA trusted_schema=OFF")
            raw.execute("PRAGMA query_only=ON")
            raw.backup(backup)
            backup.execute("PRAGMA journal_mode=DELETE")
    if start != revision(root):
        raise ValueError("快照期间来源变化，已停止")
    return start


# 允许的旧版和本版数据库列。早期 pages 没有 field_version，拒绝未知扩展。
COLUMNS = {'completed_reprint': 'batch task',
 'completed_tasks': 'id page_id batch_id completed_at printer_name carrier tracking_no three_seg_code '
                    'province city product_summary items_json order_remark print_count source_file '
                    'source_path file_hash source_format raw_lang page_index orig_sort_order '
                    'safe_snapshot_json search_blob',
 'dispatch_batch': 'id name created rule parcels status',
 'dispatch_event': 'id batch parcel kind at',
 'dispatch_evidence': 'page_id original ids last_items',
 'dispatch_history': 'id kind target before_json after_json at',
 'dispatch_input': 'id digest raw revised disabled',
 'dispatch_lock': 'parcel batch page_id seq',
 'dispatch_setting': 'kind name payload',
 'operation_logs': 'id created_at event_type item_count batch_id printer_name status summary meta_json',
 'pages': 'page_id file_hash source_file source_path source_job source_format raw_lang page_index '
          'parsed_snapshot_json manual_overrides_json items_json order_remark sort_order selected '
          'is_active batch_state last_batch_id last_attempt_id updated_at field_version',
 'print_attempts': 'attempt_id batch_id page_id seq_in_batch status spool_job_id reprint_flag '
                   'error_message created_at updated_at',
 'print_batches': 'batch_id idempotency_key printer_name channel locked_page_ids_json total_pages '
                  'status is_reprint created_at updated_at error_message verify_status verify_detail '
                  'spool_job_ids_json reprint_of_batch_id pre_print_snapshot_json',
 'source_files': 'file_hash file_name file_path source_type status received_at last_loaded_at',
 'waybill_history': 'id tracking_no carrier source_file source_hash page_index page_id received_at '
                    'printed_at printer_name print_count'}


OPTIONAL = {
    "detail_link":"child owner position", "detail_scan":"pid digest",
    "book_stamp":"run at", "book_detail":"id aid payload checksum",
    "book_scan":"aid run pid hash page version state automatic",
    "book_scan_control":"id paused",
    "book_event":"id trial parcel kind at",
    "goods_note":"id run pid seq name spec qty stamp",
    "queue_removed":"pid op version pos", "desk_trial":"pid run first_run",
    "run_source":"run seq pid wave origin channel credited",
    "print_manifest":"run trial created facts checksum",
    "print_evidence":"attempt request kind parent previous facts checksum history_id ledger_id channel payload code",
    "quantity_check":"pid aid old_rows state reason prior",
    "quantity_migration":"version added",
    "reader_change":"op pid revision previous evidence",
    "read_round":"cohort pid parcel first latest",
    "read_edit":"pid version old scope field value layout",
    "read_preference":"k v", "examples":"layout uid family pid evidence",
    "recipes":"layout v body report enabled miss", "design_job":"layout stamp",
}


def schema(conn):
    if conn.execute("pragma integrity_check").fetchall()[0][0] != "ok" or conn.execute(
            "pragma foreign_key_check").fetchone():
        raise ValueError("数据库完整性检查失败")
    version = conn.execute("pragma user_version").fetchone()[0]
    tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table' "
                                        "and name not like 'sqlite_%'")}
    if not BASE <= tables or tables - (BASE | EXT | DESK | OPTIONAL.keys()) or version not in (0, 601):
        raise ValueError("无法识别数据库版本或缺少基础表，禁止迁移")
    cols = {name: [row[1] for row in conn.execute(f'pragma table_info("{name}")')] for name in tables}
    if any(not field.isidentifier() for fields in cols.values() for field in fields):
        raise ValueError("发现异常字段")
    modern = "field_version" in cols["pages"]
    if ((not modern and (tables != BASE or version)) or
            (modern and tables - OPTIONAL.keys() not in (BASE | EXT, BASE | EXT | DESK))):
        raise ValueError("版本结构残缺，不能通过建空表掩盖差异")
    for table, names in cols.items():
        allowed = (OPTIONAL.get(table) or COLUMNS.get(table)).split()
        if table=="run_source" and "credited" not in names:
            allowed.remove("credited")
        if table == "pages" and not modern:
            allowed.remove("field_version")
        if set(names) != set(allowed):
            raise ValueError(f"表 {table} 字段不完整或属于其他版本")
    triggers = {r[0] for r in conn.execute("select name from sqlite_master where type='trigger'")}
    expected = {"pages_field_version_insert", "pages_field_version_update"} if modern else set()
    if "detail_link" in tables: expected.add("detail_purge")
    if triggers != expected or conn.execute("select 1 from sqlite_master where type='view'").fetchone():
        raise ValueError("数据库含未知触发器或缺少字段保护")
    return ("0.6.1" if version == 601 else "0.6" if modern else "0.1"), cols


def summary(db):
    """同一次只读事务核验原字段内容和页关联。摘要只记录计数、页 ID、状态和哈希。"""
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro&immutable=1", uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute("pragma trusted_schema=OFF")
        c.execute("begin")
        version, cols = schema(c)
        info = {name: 0 for name in (*STATES.values(), "人工留空页", "人工有值页", "分单规则",
                                     "批次关联", "分单批次", "装箱行", "发货事件", "待核打印批次")}
        def count(table, where="1"):
            return c.execute(f"select count(*) from {table} where {where}").fetchone()[0]

        info.update(历史单=count("waybill_history"), 历史打印次数=c.execute(
                    "select coalesce(sum(print_count),0) from waybill_history").fetchone()[0],
                    已完成=count("completed_tasks"), 在台页=count("pages","is_active=1"),
                    打印批次=count("print_batches"), 打印尝试=count("print_attempts"),
                    待核打印批次=count("print_batches","status in ('submitting','unknown')"))
        pages = {}
        dependencies = set()
        for r in c.execute("select * from pages"):
            fields = json.loads(r["parsed_snapshot_json"])
            ov = json.loads(r["manual_overrides_json"])
            items = json.loads(r["items_json"])
            if not isinstance(fields,dict) or not isinstance(ov,dict) or not isinstance(items,list):
                raise ValueError("商品或人工字段损坏")
            kind = STATES.get(r["batch_state"])
            if not kind:
                raise ValueError("无法识别的打印状态")
            flag = str(ov.get("print_status",fields.get("print_status","待打印")))
            if kind == "待打印" and flag and flag != "待打印":
                kind = "已打印" if flag in ("已打印", "已确认出纸") else "结果未知"
            pages[r["page_id"]] = kind
            info[kind] += 1
            manual = {k:v for k,v in ov.items() if k not in {"manual_verified","review_reasons","needs_review",
                      "duplicate_count","is_duplicate","duplicate_kind","duplicate_info","selected"}}
            if not manual and fields.get("manual_verified"):
                manual = {"items":fields.get("items")}
            info["人工留空页"] += int(any(v in ("",None,[]) for v in manual.values()))
            info["人工有值页"] += int(any(v not in ("",None,[]) for v in manual.values()))
            if r["source_path"]:
                dependencies.add(r["source_path"])
        for table, column in (("source_files","file_path"),("completed_tasks","source_path")):
            dependencies.update(r[0] for r in c.execute(f"select {column} from {table}") if r[0])
        info["页状态"] = pages
        info["原件路径"] = sorted(dependencies)
        for r in c.execute("select * from print_batches"):
            ids = json.loads(r["locked_page_ids_json"])
            actual = [a[0] for a in c.execute(
                "select page_id from print_attempts where batch_id=? order by seq_in_batch", (r["batch_id"],))]
            if len(ids) != r["total_pages"] or ids != actual:
                raise ValueError(f"打印批次页序或记录数异常：{r['batch_id']}")
        if count("print_attempts a left join print_batches b using(batch_id)", "b.batch_id is null"):
            raise ValueError("发现无批次打印尝试")
        if "dispatch_batch" in cols:
            info.update(分单规则=count("dispatch_setting","kind='rule'"), 批次关联=count("dispatch_lock"),
                        分单批次=count("dispatch_batch"), 装箱行=count("dispatch_input"), 发货事件=count("dispatch_event"))
            expected = set()
            for row in c.execute("select * from dispatch_batch"):
                for seq, p in enumerate(json.loads(row["parcels"]),1):
                    if p["page_id"] not in pages:
                        raise ValueError("已确认批次无法关联原页")
                    expected.add((p["key"],row["id"],p["page_id"],seq))
            if expected != set(map(tuple,c.execute("select parcel,batch,page_id,seq from dispatch_lock"))):
                raise ValueError("分单锁定与批次快照不一致")
            if count("dispatch_event e left join dispatch_batch b on e.batch=b.id", "b.id is null"):
                raise ValueError("发货记录未关联批次")
        elif "dispatch_lock" in cols and count("dispatch_lock"):
            raise ValueError("分单锁定记录缺少批次表")
        hashes = {}
        for name, fields in cols.items():
            # v0.1 新增的随机字段版本单独校验，不纳入跨结构比较。
            columns = ",".join(f'"{f}"' for f in fields if f != "field_version")
            h = hashlib.sha256()
            for row in c.execute(f'select {columns} from "{name}" order by rowid'):
                h.update((repr(tuple(row))+"\n").encode())
            hashes[name] = h.hexdigest()
        if "field_version" in cols["pages"] and count("pages","length(field_version)=0"):
            raise ValueError("页版本缺失")
        if "field_version" in cols["pages"]:
            info["页版本摘要"] = hashlib.sha256(repr([tuple(r) for r in c.execute(
                "select page_id,field_version from pages order by page_id")]).encode()).hexdigest()
        info["表摘要"] = hashes
        info["结构版本"] = version
        info["版本字段"] = c.execute("pragma user_version").fetchone()[0]
        return info


def preview_quantities(path,before):
    """Predict only the ordered append on the isolated copy, before opening HistoryDB."""
    from . import quantities,quantity_audit
    tables=before["表摘要"]
    if "dispatch_lock" not in tables:
        return None,""
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)) as c:
        c.row_factory=sqlite3.Row
        c.execute("pragma trusted_schema=OFF")
        plan=quantity_audit.migration_plan(c)
        if not plan or not plan.rows:
            return None,""
        note=f"新增旧单待核 {len(plan.rows)} 项。"
        if plan.quantities:
            note+=f"归档商品暂从已核数量中移出 {quantities.text(plan.quantities)}，包裹和发货时间不变。"
        if "quantity_check" not in tables:
            return None,note
        # A full list of original rows followed only by the predicted new rows.
        # Do not ignore any change, deletion or reordering of prior decisions.
        fields=[v[1] for v in c.execute("pragma table_info(quantity_check)")]
        idx=[quantity_audit.CHECK_FIELDS.index(k) for k in fields]
        h=hashlib.sha256()
        for row in c.execute("select * from quantity_check order by rowid"):
            h.update((repr(tuple(row))+"\n").encode())
        if h.hexdigest()!=tables["quantity_check"]:
            raise ValueError("数量核对记录已变化，请重新预演")
        for row in plan.rows:
            h.update((repr(tuple(row[i] for i in idx))+"\n").encode())
        return h.hexdigest(),note


def compare(before, after, *, expected_quantity=None):
    changes = []
    pages1, pages2 = before["页状态"], after["页状态"]
    for page in sorted(set(pages1) | set(pages2)):
        if pages1.get(page) != pages2.get(page):
            changes.append(f"{page}　{pages1.get(page,'新增单')} → {pages2.get(page,'缺失')}")
    for name in before:
        if name not in {"表摘要","结构版本","版本字段","页状态","原件路径"} and before[name] != after[name]:
            changes.append(f"{name}　{before[name]} → {after[name]}")
    if before["原件路径"] != after["原件路径"]:
        changes.append("原件路径清单变化")
    for name, digest in before["表摘要"].items():
        if name=="quantity_check" and expected_quantity is not None:
            digest=expected_quantity
        if after["表摘要"].get(name) != digest:
            changes.append(f"表 {name} 的记录或排序已变化")
    for name in ("print_manifest","run_source","print_evidence","book_event","book_stamp","book_detail","book_scan","book_scan_control"):
        if (name not in before["表摘要"] and name in after["表摘要"]
                and after["表摘要"][name]!=hashlib.sha256(b"").hexdigest()):
            changes.append(f"新增打印证据 {name}，禁止回退")
    return changes


def copy_snapshot(saved, out, *, upgrade=False):
    out.mkdir()
    for name, path in inputs(saved).items():
        if upgrade and name == "config/settings.json":
            payload = read_json(path)
            keep = {"default_sort_rule","export_rules","table_columns"}
            (out / "config").mkdir(exist_ok=True)
            save_json(out / name, {k:v for k,v in payload.items() if k in keep})
        else:
            copy_file(path, out / name)


def destination(src, target):
    src, target = runtime.local(src), runtime.local(target)
    runtime.distinct(src, target)
    if runtime.root():
        runtime.distinct(target, runtime.root())
    if target.exists():
        raise FileExistsError("目标已存在，禁止合并或重复导入。请指定新目录。")
    if not target.parent.is_dir():
        raise ValueError("请先选择已有的上级目录")
    for folder in target.parents:
        if (folder / DB).exists() or (folder / runtime.MARK).exists() or (folder / READY).exists():
            raise ValueError("输出目录不能嵌套在已有数据目录中")
    space(target.parent, inputs(src))
    return src, target


def rehearse(source, bundle):
    source, bundle = destination(source, bundle)
    saved, work = bundle / SAVE, bundle / WORK
    bundle.mkdir()
    rev = snapshot(source, saved)
    before = summary(saved / DB)
    saved_revision = revision(saved)
    copy_snapshot(saved, work, upgrade=True)
    # 首次启动会释放缺失的本版默认模板，预演时一并生成以免将它们误判为新增业务。
    from .paths import ensure_default_external_files
    ensure_default_external_files(work)
    expected_quantity,quantity_note=preview_quantities(work / DB,before)
    with HistoryDB(work / DB) as db:
        ShippingDesk(db)
        with db.batch_transaction() as c:
            c.execute("pragma user_version=601")
    after = summary(work / DB)
    issues = compare(before, after, expected_quantity=expected_quantity)
    if after["结构版本"] != "0.6.1" or revision(saved) != saved_revision:
        issues.append("快照或目标版本异常")
    if revision(source) != rev:
        issues.append("来源变化，需重新备份")
    rules = [k for k in rev if k.startswith("rules/")]
    for key in rules:
        read_json(work / key)
    missing = ["不复制历史面单、日志、队列、脚本、云端凭据和用量。原件按原路径引用，切换前核对清单。"]
    if quantity_note:
        missing.insert(0,quantity_note)
    if before["结构版本"] == "0.1":
        missing.append("v0.1 无分单批次、明细和字段版本。副本新增空表与页版本，不补造商品。")
    if not rules:
        missing.append("来源未提供 JSON 排序规则。")
    missing.extend("未提供 "+n for n in FILES if n not in rev)
    if not before["原件路径"] and before["页状态"]:
        missing.append("页面无可用原件路径，不能自动恢复预览或补打。")
    tag = source / runtime.MARK
    trial = ((tag.is_file() and " trial" in runtime.local(tag).read_text("utf-8"))
             or (source / "仅供演练.txt").is_file() or source.name == runtime.TRIAL)
    result = dict(source=str(source), bundle=str(bundle), version=before["结构版本"],
                  before=before, after=after, differences=issues, source_revision=rev,
                  saved=saved_revision, work=revision(work), rules=rules, notes=missing,
                  trial=trial)
    if issues:
        save_json(bundle / "预演失败.json",result)
        raise ValueError("；".join(issues))
    save_json(bundle / READY,result)
    return result


def load_bundle(bundle):
    bundle = runtime.local(bundle, tree=True)
    if not (bundle / READY).is_file():
        raise ValueError("预演不完整，禁止接管或回退。请在新目录重新预演。")
    info = read_json(bundle / READY)
    if info["bundle"] != str(bundle) or info["differences"] or (bundle / CLOSED).exists():
        raise ValueError("预演目录已移动、有差异或已完成回退")
    saved = bundle / SAVE
    try:
        valid = revision(saved) == info["saved"] and summary(saved / DB) == info["before"]
    except (sqlite3.Error, ValueError, OSError):
        valid = False
    if not valid:
        raise ValueError("原版快照损坏或被修改，禁止恢复。请重新制作快照。")
    return info


def reconcile(bundle, *, record=True):
    info = load_bundle(bundle)
    source = runtime.local(info["source"])
    work = bundle / WORK
    runtime.distinct(source,bundle)
    issues = []
    if revision(source) != info["source_revision"]:
        issues.append("来源变化，请暂停切换并重新预演")
    # 关闭前也可只读对账，不能忽略副本最新 WAL。
    with tempfile.TemporaryDirectory(dir=bundle) as t:
        mirror = Path(t) / "复核"
        current = snapshot(work, mirror)
        after = summary(mirror / DB)
    issues.extend(compare(info["after"],after))
    if after["结构版本"] != "0.6.1":
        issues.append("副本版本异常")
    for name in sorted(set(info["work"]) | set(current)):
        if name not in (DB, DB+"-wal") and info["work"].get(name) != current.get(name):
            issues.append(f"规则或配置变化　{name}")
    report = dict(info, differences=issues, after=after, checked=current)
    if record:
        save_json(bundle / ("差异清单-"+uuid.uuid4().hex[:10]+".json"), report)
    return report


def rollback(bundle, restore):
    from .single_instance import SingleInstanceGuard
    bundle = runtime.local(bundle, tree=True)
    with SingleInstanceGuard(bundle / WORK) as guard:
        if not guard.is_acquired:
            raise ValueError("升级副本仍在使用，请退出正式窗口后重试")
        return _rollback_locked(bundle, restore)


def _rollback_locked(bundle, restore):
    info = reconcile(bundle)
    saved, restore = destination(bundle / SAVE, restore)
    runtime.distinct(bundle, runtime.local(info["source"]), restore)
    if info["differences"]:
        raise ValueError("差异未消解，不能回退。请查看差异清单。\n" + "\n".join(info["differences"][:12]))
    work = bundle / WORK
    if (work / (DB+"-shm")).exists() or (work / (DB+"-wal")).exists():
        raise ValueError("升级副本可能仍在使用。请正常关闭正式窗口后重试")
    with tempfile.TemporaryDirectory(dir=restore.parent) as t:
        staging = Path(t) / "恢复中"
        copy_snapshot(saved, staging)
        if (revision(staging) != info["saved"] or summary(staging / DB) != info["before"]
                or revision(work) != info["checked"] or revision(Path(info["source"])) != info["source_revision"]):
            raise ValueError("恢复期间来源或副本变化，禁止切换")
        staging.rename(restore)
    save_json(bundle / CLOSED, {"恢复目录":str(restore), "完成时间":str(datetime.now())})
    return restore


def check_activation(candidate, *, activate=False):
    if candidate.name != WORK:
        raise ValueError("正式入口只接受本版专属正式目录或对账通过的升级副本")
    bundle = candidate.parent
    info = load_bundle(bundle)
    if info["trial"] or (runtime.local(info["source"]) / "仅供演练.txt").is_file():
        raise PermissionError("试用数据只能演练，不能转为正式库")
    if revision(runtime.local(info["source"])) != info["source_revision"]:
        raise PermissionError("旧库已变化，请重新预演并核对新增单")
    if (candidate / runtime.MARK).exists():
        runtime.check_owned(candidate,"formal")
        return
    report = reconcile(bundle, record=False)
    if report["differences"] or revision(candidate) != info["work"]:
        raise PermissionError("副本变化或对账异常，禁止切换")
    if activate:
        with (candidate / runtime.MARK).open("x",encoding="utf-8") as file:
            file.write(runtime.marker(candidate, "formal"))
