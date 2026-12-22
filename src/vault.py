"""One Windows user, one pinned local store. No plaintext fallback."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import uuid

from . import runtime

NAME = "xps专用目录"
KEY = "用户保护.dat"
DB = "data/history.sqlite"
HEADER = b"SD18GCM\x01"
MIN_FREE = 512 << 20
kernel = ct.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
active = None
_lock = None


class Blob(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("data", ct.c_void_p)]


def protect(data, unlock=False):
    src = Blob(len(data), ct.cast(ct.c_char_p(data), ct.c_void_p))
    out = Blob()
    api = ct.WinDLL("crypt32", use_last_error=True)
    fn = api.CryptUnprotectData if unlock else api.CryptProtectData
    if not fn(ct.byref(src), None, None, None, None, 1, ct.byref(out)):
        raise ValueError("Windows 用户保护验证失败，请使用原电脑、原 Windows 账户和完整备份。")
    try:
        return ct.string_at(out.data, out.size)
    finally:
        kernel.LocalFree(ct.c_void_p(out.data))


class SecurityAttributes(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("desc", ct.c_void_p), ("inherit", wt.BOOL)]


def sid():
    adv = ct.WinDLL("advapi32", use_last_error=True)
    token = wt.HANDLE()
    if not adv.OpenProcessToken(wt.HANDLE(-1), 8, ct.byref(token)):
        raise ct.WinError(ct.get_last_error())
    try:
        buf = ct.create_string_buffer(512)
        size = wt.DWORD()
        if not adv.GetTokenInformation(token, 1, buf, len(buf), ct.byref(size)):
            raise ct.WinError(ct.get_last_error())
        value = wt.LPWSTR()
        if not adv.ConvertSidToStringSidW(ct.c_void_p.from_buffer(buf), ct.byref(value)):
            raise ct.WinError(ct.get_last_error())
        try:
            return value.value
        finally:
            kernel.LocalFree(value)
    finally:
        kernel.CloseHandle(token)


def create_private(folder):
    """Protected, inheritable ACL from creation. Never change an existing directory."""
    adv = ct.WinDLL("advapi32", use_last_error=True)
    flags = wt.DWORD()
    if not kernel.GetVolumeInformationW(Path(folder).anchor,None,0,None,None,ct.byref(flags),None,0) or not flags.value & 8:
        raise PermissionError("数据盘不支持持久的 Windows 访问权限")
    desc = ct.c_void_p()
    acl = f"D:P(A;OICI;FA;;;{sid()})(A;OICI;FA;;;SY)"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, ct.byref(desc), None):
        raise ct.WinError(ct.get_last_error())
    try:
        attr = SecurityAttributes(ct.sizeof(SecurityAttributes), desc, False)
        if not kernel.CreateDirectoryW(str(runtime.local(folder)), ct.byref(attr)):
            raise ct.WinError(ct.get_last_error())
    finally:
        kernel.LocalFree(desc)


def atomic(path, data, replace=False):
    path = runtime.local(path)
    tmp = path.with_name(uuid.uuid4().hex + ".new")
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if replace:
        tmp.replace(path)
    else:
        tmp.rename(path)  # Windows refuses an existing target


def profile():
    home = Path(os.environ["LOCALAPPDATA"])
    return runtime.local(home / "ShunDan-Print-Hub")


def exclusive():
    global _lock
    folder = profile()
    folder.parent.mkdir(parents=True, exist_ok=True)
    if not folder.exists():
        try:
            create_private(folder)
        except FileExistsError:
            pass
    if any(folder.iterdir()) and not any((folder / name).is_file() for name in ("session.lock", "location.dat", "initialized")):
        raise PermissionError("用户定位目录已被其他内容占用，未写入。")
    import msvcrt
    handle = runtime.local(folder / "session.lock").open("a+b")
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        raise PermissionError("本账户已有顺单正在运行或启动，请从任务栏或托盘打开。") from None
    _lock = handle


def candidates():
    if getattr(sys, "_shundan_guard", False):
        yield runtime.local(Path(os.environ["JUHE_BASE_DIR"])) / NAME
        return
    system = Path(os.environ["SystemRoot"]).drive.upper()
    bases = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = Path(letter + ":\\")
        if drive.drive.upper() == system or kernel.GetDriveTypeW(str(drive)) != 3:
            continue
        try:
            free = shutil.disk_usage(drive).free
        except OSError:
            continue
        if free >= MIN_FREE:
            bases.append((free, drive))
    for _, drive in sorted(bases, reverse=True):
        yield drive / NAME
    yield profile() / NAME


def alloc(extra=0):
    for base in candidates():
        try:
            runtime.local(base.parent).mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(base.parent).free < MIN_FREE + extra:
                continue
            if base.exists():
                base = base.parent / ("顺单-" + uuid.uuid4().hex[:10]) / NAME
            if not base.parent.exists():
                create_private(base.parent)
            create_private(base)
            atomic(base / "请勿误删.txt", (
                "顺单正式数据和原件。请勿移动、改名、删除！\n"
                "请在程序内使用「目录保护」核查或恢复。退出后完整备份本目录和用户定位文件。\n"
                "密钥绑定本机当前 Windows 账户，重装或换电脑前先导出。").encode("utf-8-sig"))
            return base
        except (OSError, ValueError):
            continue
    raise OSError("没有可用的本地固定磁盘。请检查目录权限、NTFS 支持及剩余空间（至少 512 MB）。")


def encode(data, key, aad):
    from Cryptodome.Cipher import AES
    cipher = AES.new(key, AES.MODE_GCM, nonce=secrets.token_bytes(12))
    cipher.update(HEADER + aad)
    body, tag = cipher.encrypt_and_digest(data)
    return HEADER + cipher.nonce + tag + body


def decode(data, key, aad):
    from Cryptodome.Cipher import AES
    if not data.startswith(HEADER) or len(data) < 36:
        raise ValueError("加密文件格式异常，已拒绝读取")
    cipher = AES.new(key, AES.MODE_GCM, nonce=data[8:20])
    cipher.update(HEADER + aad)
    try:
        return cipher.decrypt_and_verify(data[36:], data[20:36])
    except ValueError:
        raise ValueError("文件认证失败，可能已损坏或被替换，已停止读取") from None


class Store:
    def __init__(self, root, identity, keys):
        self.root = runtime.local(root)
        self.identity = identity
        self.dbkey, self.filekey = keys[:32], keys[32:]
        self.fileid = self.root.stat().st_ino
        self.device = self.root.stat().st_dev
        self.envelope = (root / KEY).read_bytes()
        self.dbid = None

    @classmethod
    def create(cls, extra=0):
        root = alloc(extra)
        identity, keys = uuid.uuid4().hex, secrets.token_bytes(64)
        atomic(root / KEY, protect(identity.encode() + keys))
        for name in ("data", "inbox", "inbox/originals", "inbox/在途", "恢复区", "config", "logs", "tmp"):
            (root / name).mkdir()
        atomic(root / runtime.MARK, runtime.marker(root, "formal").encode())
        return cls(root, identity, keys)

    def check(self, need=0):
        st = runtime.local(self.root).stat()
        if ((st.st_dev, st.st_ino) != (self.device, self.fileid)
                or runtime.local(self.root / KEY).read_bytes() != self.envelope
                or self.dbid is not None and runtime.local(self.root / DB).stat().st_ino != self.dbid):
            raise ValueError("原磁盘、数据库或保护文件已变动。已停止操作，请恢复原位置。")
        if shutil.disk_usage(self.root).free < need:
            raise OSError("存储盘空间不足，请释放空间并核对未收作业。")

    def seal(self, dest, data):
        self.check(len(data) + (8 << 20))
        if not dest.is_relative_to(self.root):
            raise ValueError("不能将原件写到库外")
        atomic(dest, encode(data, self.filekey, dest.name.encode()))

    def read(self, path):
        self.check()
        return decode(runtime.local(path).read_bytes(), self.filekey, path.name.encode())

    def archive(self, data, suffix):
        h = hashlib.sha256(data).hexdigest()
        if suffix.lower() not in (".xps", ".oxps", ".spl", ".raw", ".prn", ".tspl", ".zpl", ".bin"):
            suffix = ".raw"
        dest = self.root / "inbox/originals" / (h + suffix.lower())
        try:
            if not dest.exists():
                self.seal(dest, data)
        except FileExistsError:
            pass
        if self.read(dest) != data:
            raise ValueError("加密归档原件不匹配，已停止")
        return dest, h

    def connect(self, path, readonly=False, **kw):
        from sqlcipher3 import dbapi2 as sql
        self.check()
        path = runtime.local(path)
        if not path.is_relative_to(self.root):
            raise ValueError("数据库超出本库范围")
        target = path.as_uri() + "?mode=ro" if readonly else str(path)
        conn = sql.connect(target, uri=readonly, **kw)
        try:
            conn.execute('PRAGMA key = "x\'' + self.dbkey.hex() + '\'"')
            if not conn.execute("pragma cipher_version").fetchone():
                raise RuntimeError("缺少 SQLCipher 组件")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return conn
        except Exception:
            conn.close()
            raise ValueError("数据库解密失败，已停止。请恢复原库和用户保护文件。") from None

    def verify(self, init=False):
        if not init and not runtime.local(self.root / DB).is_file():
            raise ValueError("原数据库丢失，禁止创建空库")
        with closing(self.connect(self.root / DB)) as c:
            if init:
                c.execute("CREATE TABLE vault_identity(id PRIMARY KEY)")
                c.execute("INSERT INTO vault_identity VALUES(?)", (self.identity,))
                c.commit()
            if c.execute("SELECT id FROM vault_identity").fetchone() != (self.identity,):
                raise ValueError("数据库与保护标识不符")
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("数据库完整性检查失败")
        self.dbid = (self.root / DB).stat().st_ino

    def pin(self):
        self.check()
        path = profile() / "location.dat"
        doc = [str(self.root), self.identity, self.device, self.fileid]
        atomic(path, protect(json.dumps(doc).encode()), replace=path.exists())

    @classmethod
    def load(cls, path):
        location, identity, device, fileid = json.loads(protect(runtime.local(path).read_bytes(), True))
        root = runtime.local(location)
        if root.name != NAME or not root.is_dir() or (root.stat().st_dev, root.stat().st_ino) != (device, fileid):
            raise ValueError(f"原存储盘或目录丢失、已变更。请恢复原位置后重开：\n{root}")
        payload = protect(runtime.local(root / KEY).read_bytes(), True)
        if len(payload) != 96 or payload[:32] != identity.encode():
            raise ValueError("用户保护标识不匹配")
        store = cls(root, identity, payload[32:])
        store.verify()
        return store


def start(*, locked=False):
    global active
    if not locked:
        exclusive()
    elif _lock is None or _lock.closed:
        raise PermissionError("尚未取得本账户会话锁")
    path = profile() / "location.dat"
    if path.exists():
        active = Store.load(path)
        runtime.check_owned(active.root, "formal")
    else:
        if any((profile()/name).exists() for name in ("initialized", "updates", "previous.dat")):
            raise ValueError("原定位文件丢失，请恢复用户目录中的 location.dat")
        active = Store.create()
        active.verify(init=True)
        active.pin()
    if not (profile() / "initialized").exists():
        atomic(profile() / "initialized", b"public-02")
    return active.root


PROTECTED_IMPORT = "顺单加密原件未导入。请在原机勾选面单，用「更多 → 导出当前已选排序 XPS」导出后再导入。"


class ProtectedOriginal(ValueError):
    """An opaque archive cannot be treated as a printer job."""


def check_import(data):
    if data.startswith(HEADER):
        raise ProtectedOriginal(PROTECTED_IMPORT)


def check_import_file(path):
    # Manual selection is not a trusted vault read, even inside our own inbox.
    with Path(path).open("rb") as stream:
        check_import(stream.read(len(HEADER)))


def managed(path):
    return active is not None and any(Path(path).is_relative_to(active.root / sub)
                                      for sub in ("inbox", "恢复区", "logs/non_xps", "tmp/受保护"))


def read(path):
    path = Path(path)
    if managed(path):
        return active.read(path)
    return path.read_bytes()


def connect(path, **kwargs):
    if active:
        return active.connect(Path(path), **kwargs)
    return sqlite3.connect(path, **kwargs)


def reader(path, timeout=1):
    if active:
        return active.connect(Path(path), readonly=True, timeout=timeout)
    return sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=timeout)


def row_type(conn):
    if isinstance(conn, sqlite3.Connection):
        return sqlite3.Row
    from sqlcipher3 import dbapi2 as sql
    return sql.Row
