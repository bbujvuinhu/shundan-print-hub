"""Reversible removal of verified, redundant receipts only. No traversal or unlink."""
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import shutil

from . import runtime, vault
from .incoming import NAME


def lock_directory():
    k = vault.kernel
    k.CreateFileW.restype = wt.HANDLE
    handle = k.CreateFileW(str(vault.active.root), 0x80000000, 3, None, 3, 0x02000000, None)
    if handle == ct.c_void_p(-1).value:
        raise PermissionError("无法保护数据目录，请关闭正在移动该目录的程序")
    vault.active.directory_handle = handle


def receipts(c, restore=False, purge=False):
    root = vault.active.root
    folder = runtime.local(root / ("恢复区" if restore else "inbox"))
    for name, payload in c.execute("SELECT name,payload FROM dispatch_setting WHERE kind='arrival'"):
        if not NAME.fullmatch(name):
            continue
        p = runtime.local(folder / name)
        if not p.is_file():
            continue
        fingerprint = json.loads(payload)
        if len(fingerprint) != 4 or p.stat().st_size != fingerprint[0]:
            continue
        h = fingerprint[3]
        if not restore or purge:
            ref = c.execute("SELECT file_path FROM source_files WHERE file_hash=?",(h,)).fetchone()
            if not ref or not vault.managed(ref[0]) or Path(ref[0]) == p:
                continue
            used = c.execute("""SELECT 1 FROM pages p WHERE source_path=? OR
                (file_hash=? AND (is_active=1 OR batch_state NOT IN ('confirmed','submitted','printed')
                OR EXISTS(SELECT 1 FROM dispatch_lock d WHERE d.page_id=p.page_id)
                OR EXISTS(SELECT 1 FROM print_attempts a JOIN print_batches b ON a.batch_id=b.batch_id
                    WHERE a.page_id=p.page_id AND (a.status IN ('submitting','unknown')
                    OR (a.status='submitted' AND b.verify_status NOT IN ('verified','verified_by_submit'))))))
                UNION SELECT 1 FROM completed_tasks WHERE source_path=?
                UNION SELECT 1 FROM source_files WHERE file_path=? LIMIT 1""", (str(p), h, str(p), str(p))).fetchone()
            if purge and (runtime.local(root/"inbox"/name).exists() or
                          not Path(ref[0]).is_relative_to(root/"inbox")):
                continue
            if used or hashlib.sha256(vault.read(ref[0])).hexdigest() != h:
                continue
        if hashlib.sha256(vault.read(p)).hexdigest() == h:
            yield name, p.stat().st_size, h, p.stat().st_ino, hashlib.sha256(p.read_bytes()).digest()


def move_one(src, dst, digest, inode, signature):
    """Validate and rename through the same exclusive Win32 file handle."""
    import msvcrt
    k = vault.kernel
    k.CreateFileW.restype = wt.HANDLE
    h = k.CreateFileW(str(runtime.local(src)), 0x80010000, 0, None, 3, 0x00200000, None)
    if h == ct.c_void_p(-1).value:
        raise PermissionError("副本被占用，未移动")
    with os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb") as stream:
        st = os.fstat(stream.fileno())
        if st.st_nlink != 1 or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("拒绝操作链接")
        data = stream.read()
        if st.st_ino != inode or hashlib.sha256(data).digest() != signature:
            raise ValueError("副本已替换，请重新核对")
        raw = vault.decode(data, vault.active.filekey, src.name.encode())
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("预览后内容已变")
        if dst is None:
            disposition = wt.BOOL(True)
            if not k.SetFileInformationByHandle(wt.HANDLE(h),4,ct.byref(disposition),ct.sizeof(disposition)):
                raise ct.WinError(ct.get_last_error())
            return
        name = str(runtime.local(dst))
        class Rename(ct.Structure):
            _fields_ = [("replace",wt.DWORD),("parent",wt.HANDLE),("size",wt.DWORD),
                        ("path",wt.WCHAR * (len(name.encode("utf-16-le")) // 2 + 1))]
        info = Rename(0, None, len(name.encode("utf-16-le")), name)
        if not k.SetFileInformationByHandle(wt.HANDLE(h), 3, ct.byref(info), ct.sizeof(info)):
            raise ct.WinError(ct.get_last_error())


def preview(db, restore=False, purge=False):
    vault.active.check()
    with db.batch_transaction(read_only=True) as c:
        return list(receipts(c, restore, purge))


def move(db, expected, restore=False, purge=False):
    if purge and not restore:
        raise ValueError("仅限恢复区")
    root = vault.active.root
    vault.active.check()
    src, dst = (root/"inbox", root/"恢复区")
    if restore:
        src, dst = dst, src
    done = []
    with db.batch_transaction() as c:
        if not expected or list(receipts(c, restore, purge)) != expected:
            raise ValueError("文件或关联历史已变化，请重新检查")
        for name, size, digest, inode, signature in expected:
            if purge:
                from .continuity import offline
                original = Path(c.execute("SELECT file_path FROM source_files WHERE file_hash=?",(digest,)).fetchone()[0])
                with offline(original):
                    if hashlib.sha256(vault.read(original)).hexdigest() != digest:
                        raise ValueError("另一份原件已变化")
                    move_one(src/name, None, digest, inode, signature)
            else:
                move_one(src/name, dst/name, digest, inode, signature)
            done.append(name)
    return done


def health(db):
    store = vault.active
    store.check()
    root = store.root
    runtime.local(root, tree=True)
    with db.batch_transaction(read_only=True) as c:
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("数据库完整性异常")
        refs = {tuple(row) for row in c.execute("""SELECT file_hash,file_path FROM source_files
            UNION SELECT file_hash,source_path FROM pages
            UNION SELECT file_hash,source_path FROM completed_tasks""")}
        missing = set()
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='migrated_missing'").fetchone():
            from .continuity import archived_only
            missing = {h for h, in c.execute("SELECT file_hash FROM migrated_missing") if (h, "") in refs}
            if not all(archived_only(c, h) for h in missing):
                raise ValueError("缺少待处理原件，请核对备份")
        for h,path in refs:
            if not path and h in missing:
                continue
            if not vault.managed(path) or hashlib.sha256(vault.read(path)).hexdigest() != h:
                raise ValueError("原件指纹或路径不符，请核对备份")
        todo = c.execute("SELECT count(*) FROM pages WHERE is_active=1").fetchone()[0]
    interrupted = list(runtime.local(root/"inbox/在途").glob("*.part"))
    space = shutil.disk_usage(root).free / (1 << 30)
    return (f"数据库校验通过 · 在台 {todo} 页 · 已核对 {len(refs)-len(missing)} 份原件\n"
            + (f"迁移时缺少 {len(missing)} 份已完成原件，保留历史，不能补打。\n" if missing else "")
            + f"剩余 {space:.1f} GB · 在途或中断 {len(interrupted)} 份" +
            ("，请核对系统作业并重开补收" if interrupted else ""))
