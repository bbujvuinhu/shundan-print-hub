"""Explicit offline upgrade to a fresh, encrypted volume. Never open the old DB for writing."""
from contextlib import closing, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from . import runtime, upgrade, vault


def discover():
    if getattr(sys, "_shundan_guard", False):
        return []
    candidates = []
    app = Path(os.environ.get("SHUNDAN_ORIGIN", sys.executable)).parent
    for parent in (app, app.parent, Path(sys.executable).parent.parent):
        try:
            parent = runtime.local(parent)
            # The v0.1 portable build kept data next to the executable or in
            # a user-selected directory. Other locations must be selected explicitly.
            roots = [parent, parent / "顺单聚合打印台"]
            for p in roots:
                if runtime.local(p / vault.DB).is_file() and p not in candidates:
                    candidates.append(p)
        except (OSError, ValueError):
            continue
    return candidates


@contextmanager
def offline(path):
    k = vault.kernel
    k.CreateFileW.restype = wt.HANDLE
    h = k.CreateFileW(str(runtime.local(path)), 0x80000000, 1, None, 3, 0, None)
    if h in (None, ct.c_void_p(-1).value):
        raise PermissionError("来源库正在使用或无法独占读保护，请先从托盘退出旧版。")
    try:
        for suffix in ("-wal","-journal"):
            f = runtime.local(path.with_name(path.name+suffix))
            if f.exists() and f.stat().st_size:
                raise ValueError("旧库存在未合并日志。请用原版本完成恢复并正常退出后再迁移。")
        yield
    finally:
        k.CloseHandle(wt.HANDLE(h))


def verify_owner():
    status = runtime.inspect_owner()
    if status.unknown or status.others or any(pid != os.getpid() for pid,_ in status.listeners):
        raise PermissionError(status.detail + "\n请核查原程序。未切换数据。")


def archived_only(conn, digest):
    """Old retention can remove a whole file after every page is confirmed."""
    if not conn.execute("SELECT 1 FROM pages WHERE file_hash=?", (digest,)).fetchone():
        return False
    unsafe = conn.execute("""
        SELECT 1 FROM pages p WHERE p.file_hash=? AND (
            p.is_active<>0 OR p.batch_state<>'confirmed' OR EXISTS (
                SELECT 1 FROM print_attempts a LEFT JOIN print_batches b ON a.batch_id=b.batch_id
                WHERE a.page_id=p.page_id AND (a.status IN ('submitting','unknown') OR
                (a.status='submitted' AND COALESCE(b.verify_status,'') NOT IN
                    ('verified','verified_by_submit','archived','manual')))))
        LIMIT 1""", (digest,)).fetchone()
    return not unsafe


def migrate(source):
    from sqlcipher3 import dbapi2 as sql
    verify_owner()
    source = runtime.local(source)
    runtime.distinct(source, vault.active.root)
    mode = runtime.local(source / runtime.MARK)
    if mode.exists() and " formal" not in mode.read_text("utf8").splitlines()[0]:
        raise ValueError("不接收试用或演练库，请选择旧版正式数据目录")
    path = source / vault.DB
    with offline(path):
        before = upgrade.revision(source)
        store = vault.Store.create(6 * path.stat().st_size)
        with closing(sql.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as src:
            src.execute("pragma temp_store=MEMORY")
            src.execute("pragma trusted_schema=OFF")
            _, cols = upgrade.schema(src)
            if "desk_trial" in cols and src.execute("select 1 from desk_trial limit 1").fetchone():
                raise ValueError("来源含演练任务，不能用于正式运行")
            counts = {t:src.execute(f'select count(*) from "{t}"').fetchone()[0] for t in cols}
            src.execute('ATTACH DATABASE ? AS safe KEY "x\''+store.dbkey.hex()+'\'"', (str(store.root / vault.DB),))
            src.execute("select sqlcipher_export('safe')").fetchall()
            src.execute("DETACH DATABASE safe")
        store.verify(init=True)
        with closing(store.connect(store.root/vault.DB)) as c, c:
            for table, count in counts.items():
                if c.execute(f'select count(*) from "{table}"').fetchone()[0] != count:
                    raise ValueError(f"副本行数不符 {table}")
            c.execute("PRAGMA user_version=601")
            refs = list(c.execute("""SELECT file_hash,source_path FROM pages
                        UNION SELECT file_hash,source_path FROM completed_tasks
                        UNION SELECT file_hash,file_path FROM source_files"""))
            copied = {}
            missing = {}
            for h, name in refs:
                if h in copied:
                    continue
                if not re.fullmatch("[0-9a-f]{64}", h):
                    raise ValueError("原件摘要异常，未切换")
                p = runtime.local(name)
                if p.suffix.lower() not in (".xps",".oxps",".spl",".raw",".prn",".tspl",".bin",".zpl"):
                    raise ValueError("来源包含不支持的原件格式")
                if not p.exists():
                    missing[h] = p.name
                    continue
                if not p.is_file():
                    raise ValueError("来源不是普通文件，未切换")
                data = p.read_bytes()
                if hashlib.sha256(data).hexdigest() != h:
                    raise ValueError(f"原件已变更 {p.name}，未切换")
                dest, _ = store.archive(data, p.suffix)
                copied[h] = str(dest)
            retired = missing.keys() - copied.keys()
            if retired:
                for digest in retired:
                    if not archived_only(c, digest):
                        raise ValueError(f"找不到原件 {missing[digest]}，未切换。请恢复原件后重试。")
                c.execute("CREATE TABLE migrated_missing(file_hash TEXT PRIMARY KEY)")
                c.executemany("INSERT INTO migrated_missing VALUES (?)", [(h,) for h in retired])
                counts["missing_originals"] = len(retired)
            # Path rewrites fire the original revision trigger. Restore versions only after
            # verifying identical content, preserving the identity of previous human edits.
            # Public v0.1 has no field_version column. HistoryDB will create
            # revisions only in the encrypted copy on its first open.
            versions = (list(c.execute("SELECT field_version,page_id FROM pages"))
                        if "field_version" in cols["pages"] else [])
            for table, col in (("pages","source_path"),("source_files","file_path"),("completed_tasks","source_path")):
                c.executemany(f"UPDATE {table} SET {col}=? WHERE file_hash=?",[(n,h) for h,n in copied.items()])
                c.executemany(f"UPDATE {table} SET {col}='' WHERE file_hash=?", [(h,) for h in retired])
            if versions:
                c.executemany("UPDATE pages SET field_version=? WHERE page_id=?", versions)
            if c.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("复制后关联检查失败")
            # Pending callbacks only. Never scan arbitrary paths or start a listener here.
            from .incoming import NAME
            inbox = runtime.local(source / "inbox")
            if inbox.is_dir():
                for f in inbox.iterdir():
                    if NAME.fullmatch(f.name):
                        data = runtime.local(f).read_bytes()
                        if hashlib.sha256(data).hexdigest() not in copied:
                            store.seal(store.root / "inbox" / f.name, data)
        for rel in ("config/print_settings.json","config/sort_presets.json","carriers.json"):
            f = runtime.local(source / rel)
            if f.is_file():
                data = f.read_bytes()
                json.loads(data.decode("utf-8-sig"))
                vault.atomic(store.root / rel, data)
        for f in runtime.local(source/"rules").glob("*.json"):
            data = runtime.local(f).read_bytes()
            json.loads(data.decode("utf-8-sig"))
            (store.root / "rules").mkdir(exist_ok=True)
            vault.atomic(store.root / "rules" / f.name, data)
        store.verify()
        if upgrade.revision(source) != before:
            raise ValueError("复制期间来源库变化，未切换")
        verify_owner()
        return store, counts, len(copied)


def switch(store):
    verify_owner()
    store.verify()
    home = vault.profile()
    vault.atomic(home / "previous.dat", runtime.local(home / "location.dat").read_bytes(), replace=True)
    store.pin()
