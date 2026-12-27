"""现有收单回调的文件交接。后台固化原件，不启动监听或目录监视。"""
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from uuid import uuid4
from zipfile import ZipFile, BadZipFile

from . import runtime
from .mdparse import read_file_shared

# 旧接收器生成的文件名。只回放本库收件箱，绝不扫描外部目录。
LEGACY = r"(?:tcp_|spl_)?(\d{8}_\d{6})_(\d{3,})"
TICKET = r"(?:tcp|spl)_q([0-9]{20})_[0-9a-f]{32}"
NAME = re.compile(rf"(?:{LEGACY}|{TICKET})\.(?:xps|oxps|raw|spl)", re.I)
_ORDERED = re.compile(TICKET, re.I)


def sequence(path):
    """The sequence is authenticated with the original filename, including in transit."""
    match = _ORDERED.fullmatch(path.stem)
    return int(match[1]) if match else 0


def _replay_key(event):
    # 0.3.7 and older wrote no common clock-independent receipt number.
    # Compare available time/ordinal across channels, never tracking numbers.
    path = event.path
    seq = sequence(path)
    if seq:
        return (1, seq, path.name)
    match = NAME.fullmatch(path.name)
    tail = match[2]
    if path.name.lower().startswith("tcp_") and len(tail) > 6:
        # Legacy encrypted TCP used six microsecond digits followed by a
        # variable-length random integer. Do not interpret that as a counter.
        return (0, match[1], int(tail[:6]), path.name)
    return (0, match[1], int(tail), path.name)


@dataclass(frozen=True)
class Arrival:
    path: Path
    job: str
    channel: str
    retry: int = 0

    def later(self):
        return replace(self, retry=self.retry + 1)


def stamp(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def replay(folder, desk, *, through=None):
    seen = desk.settings("arrival")
    pending = []
    for path in folder.iterdir():
        if NAME.fullmatch(path.name):
            if through is not None and sequence(path) > through:
                continue
            try:
                path = runtime.local(path)
                if seen.get(path.name, [])[:3] != stamp(path):
                    pending.append(Arrival(path, path.stem, "启动补收"))
            except OSError:
                pending.append(Arrival(path, path.stem, "启动补收"))
    return sorted(pending, key=_replay_key)


def freeze(path, folder):
    """同名替换后，已核对的页仍引用原来那份内容。半写的 ZIP 不能降级成 RAW。"""
    path = runtime.local(path)
    if path.parent != folder or path.suffix.lower() not in {".xps", ".oxps", ".spl", ".raw"}:
        raise ValueError("收件箱或面单格式不匹配")
    before = stamp(path)
    data = read_file_shared(path)
    from . import vault
    if not data or (not vault.managed(path) and len(data) != before[0]) or stamp(path) != before:
        raise ValueError("原件还在写入")
    if path.suffix.lower() in {".xps", ".oxps"} or data.startswith(b"PK"):
        try:
            with ZipFile(BytesIO(data)) as archive:
                if not any(".fpage" in name.lower() for name in archive.namelist()) or archive.testzip():
                    raise ValueError("缺少完整页面")
        except BadZipFile as exc:
            raise ValueError("面单尚未写完或已损坏") from exc
    digest = sha256(data).hexdigest()
    if vault.managed(path):
        return path, digest, (path.name, json.dumps([*before, digest]))
    store = runtime.local(folder / "originals")
    store.mkdir(exist_ok=True)
    dest = runtime.local(store / (digest + path.suffix.lower()))
    if not dest.exists():
        tmp = store / (uuid4().hex + ".part")
        try:
            tmp.write_bytes(data)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    elif sha256(dest.read_bytes()).hexdigest() != digest:
        raise ValueError("本地归档原件不匹配，请核对")
    return dest, digest, (path.name, json.dumps([*before, digest]))


def remember(con, receipts):
    con.executemany("INSERT OR REPLACE INTO dispatch_setting(kind,name,payload) VALUES('arrival',?,?)", receipts)


def annotate(record, glyphs):
    """仅采纳整行且唯一的明确字段，不从地址推断店铺或货位。"""
    fields = {"shop_platform": "平台", "shop_name": "店铺", "parcel_ref": "包裹号",
              "label_location": "(?:货位|库位|仓位)", "label_wave": "(?:批次|波次)"}
    for key, title in fields.items():
        values = {m[1] for g in glyphs if (m := re.fullmatch(
            title + r"\s*[:：]\s*([\w.一-龥-]{1,32})", g.text.strip()))}
        if len(values) == 1:
            setattr(record, key, values.pop())
        elif len(values) > 1 and key!="label_location":
            record.add_review_reason("面单来源、批次冲突")


def extra_sample(folder, template):
    """只改合成 XPS 上的号码，仍走收单解析器。编号不重复，不改历史记录。"""
    from zipfile import ZIP_DEFLATED
    if runtime.formal():
        raise PermissionError("正式库不可演练")
    index = 1
    while (folder / f"追加-{index}.xps").exists():
        index += 1
    dest = runtime.local(folder / f"追加-{index}.xps")
    with ZipFile(template) as src, ZipFile(dest,"x",ZIP_DEFLATED) as out:
        for name in src.namelist():
            data=src.read(name)
            if name.lower().endswith(".fpage"):
                data=data.replace(b"YT0000000003078",f"YT{3078+index:013d}".encode())
            out.writestr(name,data)
    return dest


def read_raw(records):
    """RAW 载荷不进 SQLite。重启时在后台核对哈希、页序再取回原始指令。"""
    from .mdparse import parse_file
    sources={}
    result=[]
    for r in records:
        if r.source_path not in sources:
            try:
                path=runtime.local(Path(r.source_path))
                sources[r.source_path]={x.page_id:x for x in parse_file(path, enable_ocr=False)}
            except (OSError,ValueError):
                sources[r.source_path]={}
        match=sources[r.source_path].get(r.page_id)
        if match and match.file_sha256==r.file_sha256:
            result.append((r.page_id,match.raw_payload,match.raw_init_header))
        else:
            result.append((r.page_id,b"",b""))
    return result
