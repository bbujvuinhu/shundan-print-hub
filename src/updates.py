"""Static stable channel. All remote data is untrusted until verified with the embedded key."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import sys
import time
from urllib.parse import urljoin, urlsplit

from Cryptodome.Signature import eddsa

from . import __version__, runtime, vault
from .update_pin import PUBLIC, DEFAULT_SOURCE, REPOSITORY_ID

# Only the original signed v0.3.8 manifest may be superseded on a manual launch.
_PREVIOUS_038_MANIFEST = "17e647f00b130b02601a32488ee2cd0ebb08ac37370dbe4cd3bc420d1657b453"
MAX_MANIFEST = 16384
MAX_EXE = 512 << 20
IDLE_TIMEOUT = 7
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){1,2}")


class Failure(Exception):
    """Safe, localized message for the operator."""


class Cancelled(Failure):
    pass


def canonical(doc):
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf8")


def parts(version):
    if type(version) is not str or not VERSION.fullmatch(version):
        raise Failure("版本号无效，请核对发布清单。")
    return (tuple(map(int, version.split("."))) + (0,))[:3]


@dataclass(frozen=True)
class Release:
    raw: bytes
    doc: dict

    @property
    def version(self):
        return self.doc["version"]

    @property
    def size(self):
        return self.doc["size"]

    @property
    def name(self):
        return self.doc["file"]


def _unique(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError()
    return d


def verify(raw, key=PUBLIC):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_MANIFEST:
        raise Failure("更新清单为空或过大。")
    try:
        env = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
        if type(env) is not dict or env.keys() != {"release", "signature"}:
            raise ValueError()
        doc = env["release"]
        signature = base64.b64decode(env["signature"], validate=True)
        eddsa.new(eddsa.import_public_key(key), "rfc8032").verify(canonical(doc), signature)
        if type(doc) is not dict or doc.keys() != {"product", "platform", "version", "file", "sha256", "size", "notes"}:
            raise ValueError()
        parts(doc["version"])
        if (doc["product"] != "shundan" or doc["platform"] != "windows-x64"
                or doc["file"] != f"shundan-{doc['version']}-x64.exe"
                or type(doc["size"]) is not int or not 0 < doc["size"] <= MAX_EXE
                or not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"])
                or type(doc["notes"]) is not str or not 0 < len(doc["notes"]) <= 800
                or any(c in "<>" or (c != "\n" and not c.isprintable()) for c in doc["notes"])):
            raise ValueError()
        return Release(raw, doc)
    except (ValueError, KeyError, TypeError, RecursionError, IndexError, AttributeError):
        raise Failure("发布签名或清单内容无效，已拒绝本次更新。") from None


def source(value):
    if value != DEFAULT_SOURCE:
        raise Failure("仅支持从本项目的 GitHub Releases 正式版更新。")
    return DEFAULT_SOURCE


def _cancelled(cancel):
    if cancel and cancel.is_set():
        raise Cancelled("已取消，下载进度已保留，可继续下载。")


_RELEASE_ROOT = DEFAULT_SOURCE.removesuffix("latest/download/")
_FILE = re.compile(r"shundan-(" + VERSION.pattern + r")-x64\.exe")
_CDN = re.compile(rf"/github-production-release-asset/{REPOSITORY_ID}/[0-9a-fA-F-]+")


def _asset_url(base, name):
    source(base)
    if name == "stable.json":
        return base + name
    match = _FILE.fullmatch(name)
    if not match:
        raise Failure("更新文件名无效。")
    # Pin the verified version even if a newer release appears mid-download.
    return f"{_RELEASE_ROOT}download/v{match[1]}/{name}"


def _github_redirect(current, location):
    """Only allow the repository's release tag route, then its own asset CDN."""
    error = Failure("更新跳转地址不属于本仓库，已停止下载。")
    if (not location or len(location) > 8192 or not location.isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in location)
            or any(c in location for c in ("\\", "#"))):
        raise error
    try:
        new = urljoin(current, location)
        dest = urlsplit(new)
    except ValueError:
        raise error from None
    if current == DEFAULT_SOURCE + "stable.json":
        if re.fullmatch(re.escape(_RELEASE_ROOT) + r"download/v" + VERSION.pattern + r"/stable\.json", new):
            return new
        raise error
    if (current.startswith(_RELEASE_ROOT + "download/v") and dest.scheme == "https"
            and dest.netloc == "release-assets.githubusercontent.com"
            and _CDN.fullmatch(dest.path) and dest.query):
        return new
    raise error


@contextmanager
def _response(base, name, offset=0):
    base = source(base)
    url = _asset_url(base, name)
    tagged = None
    headers = {"User-Agent": "ShunDan-Print-Hub", "Accept-Encoding": "identity",
               "Connection": "close", "Cache-Control": "no-cache"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    try:
        for hop in range(3):
            u = urlsplit(url)
            connection = http.client.HTTPSConnection(u.hostname, u.port, timeout=IDLE_TIMEOUT)
            try:
                target = u.path + ("?" + u.query if u.query else "")
                connection.request("GET", target, headers=headers)
                with connection.getresponse() as response:
                    if 300 <= response.status < 400:
                        if hop == 2 or response.status not in (301, 302, 303, 307, 308):
                            raise Failure("更新地址发生意外跳转，已停止下载。")
                        url = _github_redirect(url, response.getheader("Location", ""))
                        if name == "stable.json" and hop == 0:
                            tagged = url
                        continue
                    if response.status not in ((200, 206) if offset else (200,)):
                        raise Failure(f"更新服务器返回 HTTP {response.status}，请检查地址或稍后重试。")
                    if response.getheader("Content-Encoding", "identity").lower() != "identity":
                        raise Failure("更新文件经过额外压缩，请核对服务器设置。")
                    response.release_tag_url = tagged
                    yield response
                    return
            finally:
                connection.close()
    except ssl.SSLCertVerificationError:
        raise Failure("更新服务器证书无效，请检查地址、系统时间或联系发布方。") from None
    except TimeoutError:
        raise Failure("更新请求超时，请检查网络后重试。") from None
    except (OSError, http.client.HTTPException):
        raise Failure("连接中断，请检查网络、更新地址和磁盘空间后重试。") from None


def _read(response, maximum, cancel, seconds):
    deadline = time.monotonic() + seconds
    if response.length is not None and response.length > maximum:
        raise Failure("更新文件超出大小限制，已停止。")
    remaining = maximum
    while True:
        _cancelled(cancel)
        if time.monotonic() > deadline:
            raise Failure("更新请求超时，请稍后重试。")
        block = response.read1(min(128 << 10, remaining + 1))
        _cancelled(cancel)
        if not block:
            if response.length:
                raise Failure("连接中断，文件不完整，请重试。")
            return
        remaining -= len(block)
        if remaining < 0:
            raise Failure("更新文件超出大小限制，已停止。")
        yield block


@contextmanager
def _read_locked(path):
    """Deny writes and renames until CreateProcess has opened the verified file."""
    import msvcrt
    k = vault.kernel
    k.CreateFileW.restype = wt.HANDLE
    h = k.CreateFileW(str(runtime.local(path)), 0x80000000, 1, None, 3, 0x00200000, None)
    if h in (None, ct.c_void_p(-1).value):
        raise Failure("安装包不存在或正在被改动，请重新下载。")
    with os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb") as stream:
        st = os.fstat(stream.fileno())
        if st.st_nlink != 1 or getattr(st, "st_file_attributes", 0) & 0x400:
            raise Failure("安装包路径异常，已停止。")
        yield stream


def _matches(stream, release, cancel):
    if os.fstat(stream.fileno()).st_size != release.size:
        return False
    sha = hashlib.sha256()
    while chunk := stream.read(1 << 20):
        _cancelled(cancel)
        sha.update(chunk)
    return sha.hexdigest() == release.doc["sha256"]


class Client:
    """Immutable artifacts plus an atomic, account-bound selection record."""
    def __init__(self, folder=None, key=PUBLIC):
        self.folder = runtime.local(folder or vault.profile() / "updates")
        self.key = key
        self.state_path = self.folder / "selection.dat"

    @contextmanager
    def exclusive(self):
        import msvcrt
        if not self.folder.exists():
            try:
                vault.create_private(self.folder)
            except FileExistsError:
                pass
        with runtime.local(self.folder / "update.lock").open("a+b") as f:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise Failure("另一个更新任务正在进行，请稍后再试。") from None
            yield

    def state(self):
        if not runtime.local(self.state_path).exists():
            return {}
        try:
            if self.state_path.stat().st_size > (128 << 10):
                raise ValueError()
            return json.loads(vault.protect(self.state_path.read_bytes(), True))
        except (ValueError, OSError):
            raise Failure("本机更新记录无法验证，请恢复本账户的更新目录。") from None

    def _commit(self, state):
        vault.atomic(self.state_path, vault.protect(canonical(state)), replace=True)

    def address(self):
        return DEFAULT_SOURCE

    def cached(self):
        state = self.state()
        seen = self._known(state, "seen")
        if (not state.get("source") and seen and parts(seen.version) > parts(__version__)
                and runtime.local(self.folder/seen.name).is_file()):
            return seen
        return None

    def _known(self, state, name):
        return verify(state[name].encode(), self.key) if state.get(name) else None

    def _manual_gateway_revision(self, known, release, cancel):
        # The outer launcher supplies its own path. Verify the entire running
        # package against the new signature. Never download/activate an equal
        # version or change the user's selected/rollback executables here.
        origin = os.environ.get("SHUNDAN_ORIGIN")
        if not (origin and self.key == PUBLIC and __version__ == known.version == release.version == "0.3.8"
                and hashlib.sha256(known.raw).hexdigest() == _PREVIOUS_038_MANIFEST
                and known.doc["sha256"] != release.doc["sha256"]):
            return False
        try:
            with _read_locked(Path(origin)) as stream:
                return _matches(stream, release, cancel)
        except Cancelled:
            raise
        except (Failure, OSError, ValueError):
            return False

    def _allowed(self, release, state, *, current_ok=False, cancel=None):
        release = verify(release.raw, self.key)
        known = self._known(state, "seen")
        here = parts(__version__)
        version = parts(release.version)
        if (version < here or (version == here and not current_ok)
                or known and version < parts(known.version)):
            raise Failure("服务器版本低于已知版本，已拒绝降级。请核对更新源。")
        if known and version == parts(known.version) and known.doc != release.doc:
            if not current_ok or not self._manual_gateway_revision(known, release, cancel):
                raise Failure("同一版本的内容已变化，已拒绝替换。")
        return release

    def check(self, base=DEFAULT_SOURCE, cancel=None):
        base = source(base)
        _cancelled(cancel)
        with self.exclusive():
            with _response(base, "stable.json") as response:
                raw = b"".join(_read(response, MAX_MANIFEST, cancel, 20))
                tagged = response.release_tag_url
            state = self.state()
            release = self._allowed(verify(raw, self.key), state, current_ok=True, cancel=cancel)
            if tagged and tagged != f"{_RELEASE_ROOT}download/v{release.version}/stable.json":
                raise Failure("GitHub 正式版标签与签名清单版本不一致，请稍后重试。")
            _cancelled(cancel)
            # Old launchers read this field. An empty value selects GitHub there, too.
            state.update(source="", seen=raw.decode())
            self._commit(state)
            return release

    def download(self, release, cancel=None, progress=lambda n, size: None):
        with self.exclusive():
            state = self.state()
            release = self._allowed(release, state)
            if state.get("source") or state.get("seen") != release.raw.decode():
                raise Failure("请重新检查更新。")
            path = runtime.local(self.folder / release.name)
            if path.exists():
                with _read_locked(path) as stream:
                    if _matches(stream, release, cancel):
                        progress(release.size, release.size)
                        return path
            partial = runtime.local(self.folder / (release.name + ".part"))
            offset = partial.stat().st_size if partial.exists() else 0
            if offset >= release.size:
                if offset == release.size:
                    with _read_locked(partial) as stream:
                        valid = _matches(stream, release, cancel)
                    if valid:
                        partial.replace(path)
                        progress(release.size, release.size)
                        return path
                partial.unlink()
                offset = 0
            if shutil.disk_usage(self.folder).free < release.size - offset + (512 << 20):
                raise Failure("用户目录空间不足，请释放空间后继续下载。")
            with _response(DEFAULT_SOURCE, release.name, offset) as response:
                if response.status == 206:
                    expected = f"bytes {offset}-{release.size-1}/{release.size}"
                    if response.getheader("Content-Range") != expected:
                        raise Failure("服务器续传位置不符，请稍后重试。")
                else:
                    offset = 0
                if response.length is not None and response.length != release.size - offset:
                    raise Failure("安装包长度与签名清单不符，已拒绝下载。")
                with partial.open("ab" if offset else "wb") as writer:
                    progress(offset, release.size)
                    for chunk in _read(response, release.size-offset, cancel, 3600):
                        writer.write(chunk)
                        offset += len(chunk)
                        progress(offset, release.size)
                    writer.flush()
                    os.fsync(writer.fileno())
            if offset != release.size:
                raise Failure("连接中断，已保留进度，可继续下载。")
            with _read_locked(partial) as stream:
                valid = _matches(stream, release, cancel)
            if not valid:
                partial.unlink()
                raise Failure("安装包校验失败，已丢弃损坏的下载，请重试。")
            _cancelled(cancel)
            partial.replace(path)
            return path

    @contextmanager
    def locked_package(self, release):
        release = verify(release.raw, self.key)
        path = runtime.local(self.folder / release.name)
        with _read_locked(path) as stream:
            if not _matches(stream, release, None):
                raise Failure("安装包校验失败，文件可能已被替换，未切换版本。")
            yield path

    def activate(self, release, busy=lambda:False):
        with self.exclusive():
            state = self.state()
            release = self._allowed(release, state)
            if state.get("source") or state.get("seen") != release.raw.decode():
                raise Failure("请重新检查更新。")
            with self.locked_package(release):
                if busy():
                    raise Failure("工作台正忙，请等收单、打印和后台任务完成后再切换。")
                if not state.get("pending"):
                    state.update(cancel_prior=state.get("prior"), cancel_previous=state.get("previous"))
                    state.update(previous=state.get("active"), prior=__version__)
                state.update(active=release.raw.decode(), floor=release.version, pending=True)
                self._commit(state)

    def next_release(self):
        state = self.state()
        active = self._known(state, "active")
        if active and parts(active.version) > parts(__version__):
            return active
        if parts(state.get("floor", __version__)) > parts(__version__):
            raise Failure("本机已运行较新版本，请打开相应新版 EXE，或先在新版中确认回退。")
        return None


    def started(self):
        """Commit a successful start only after the main window and store exist."""
        with self.exclusive():
            state = self.state()
            floor = state.get("floor")
            if floor and parts(floor) > parts(__version__):
                raise Failure("版本选择刚发生变化，请重新启动。")
            if floor == __version__ and not state.get("pending"):
                return
            if floor and parts(floor) < parts(__version__):
                state.update(previous=state.get("active"), prior=floor, active=None)
            state.pop("cancel_prior", None)
            state.pop("cancel_previous", None)
            state.update(floor=__version__, pending=False, attempted=False)
            self._commit(state)

    def previous(self):
        return self.state().get("prior")

    def rollback(self):
        """Only the local confirmation path can select an older release."""
        with self.exclusive():
            state = self.state()
            prior = state.get("prior")
            if not prior:
                raise Failure("没有可恢复的版本。")
            old = self._known(state, "previous")
            if old and old.version != prior:
                raise Failure("之前的版本记录不匹配，未回退。")
            state.update(active=state.get("previous"), previous=state.pop("cancel_previous", None),
                         floor=prior, prior=state.pop("cancel_prior", None), pending=False, attempted=False)
            self._commit(state)

    def attempt(self):
        with self.exclusive():
            state = self.state()
            if state.get("pending"):
                state["attempted"] = True
                self._commit(state)


def forward(client, isolated):
    """Redirect old shortcuts before opening the DB or starting the receiver."""
    import subprocess
    release = client.next_release()
    if not release:
        return None
    if not isolated and client.state().get("attempted") and client.previous():
        answer = ct.windll.user32.MessageBoxW(None,
            "上次新版启动未完成。是否取消本次更新，恢复此前的启动版本？\n选择“否”将重新验证并启动新版。",
            "顺单 · 更新恢复", 0x134)
        if answer == 6:
            client.rollback()
            return forward(client, isolated)
    try:
        with client.locked_package(release) as path:
            env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            if isolated:
                env["LOCALAPPDATA"] = env["JUHE_BASE_DIR"]
            client.attempt()
            # Let the updated program acquire the same session lock.
            # No listener, DB or user work has been opened by this process.
            vault._lock.close()
            if getattr(sys, "frozen", False):
                vault.kernel.SetDllDirectoryW(None)
            proc = subprocess.Popen([str(path)], cwd=str(path.parent), env=env,
                                    creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
            return proc.wait() if isolated else 0
    except (Failure, OSError, ValueError):
        if not isolated and client.previous() and not vault._lock.closed:
            answer = ct.windll.user32.MessageBoxW(None,
                "新版程序缺失或校验失败，已停止启动。是否取消更新并恢复此前的启动版本？",
                "顺单 · 校验未通过", 0x134)
            if answer == 6:
                client.rollback()
                return forward(client, isolated)
        raise
