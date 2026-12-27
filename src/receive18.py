"""先持久化认证分块，再通知工作台。只有完整 XPS 才成为可回放原件。"""
from io import BytesIO
from zipfile import ZipFile
import os
import re
import socket
import struct
from time import monotonic
from uuid import uuid4

from . import runtime, vault
from .receipt_order import for_store

PATTERN = re.compile(r"tcp_(?:\d{8}_\d{6}_\d+|q[0-9]{20}_[0-9a-f]{32})\.part")
BLOCK = struct.Struct("<I")


def unpack(path):
    store = vault.active
    raw = bytearray()
    with runtime.local(path).open("rb") as f:
        while length := f.read(4):
            n, = BLOCK.unpack(length)
            if not 36 < n <= 65572:
                raise ValueError("中断的收件分块")
            aad = f"{path.name}/{len(raw)}".encode()
            raw.extend(vault.decode(f.read(n), store.filekey, aad))
    return bytes(raw)


def finish(path):
    from .printer_manager import _is_complete_xps_bytes
    store = vault.active
    data = unpack(path)
    if not _is_complete_xps_bytes(data):
        raise ValueError("非完整 XPS，已加密隔离待核。请对照上游清单，只补确认缺失的作业")
    # ZipFile 可忽略前置字节，仅解释尾部 ZIP。不能把串接的多份 XPS 误报成最后一份。
    with ZipFile(BytesIO(data)) as archive:
        if min(item.header_offset for item in archive.infolist()) != 0:
            raise ValueError("作业前有额外数据，可能连发多个 XPS。已加密隔离，请核对同一连接内的作业。")
    dest = store.root / "inbox" / (path.stem + ".xps")
    if not dest.exists():
        store.seal(dest, data)
    if store.read(dest) != data:
        raise ValueError("收件核对失败")
    # 只回收本次已核对且已有持久原件的分块缓存，不删除原件。
    runtime.local(path).unlink()
    return dest


def recover():
    for_store(vault.active)
    errors = []
    for p in runtime.local(vault.active.root / "inbox/在途").iterdir():
        if PATTERN.fullmatch(p.name):
            try:
                finish(p)
            except Exception as exc:
                errors.append(f"{p.name} · {exc}")
    return errors


def receive(receiver, conn, number=None):
    store = vault.active
    order = for_store(store)
    if number is None:
        number = order.reserve()
    dest, state, interrupted = None, "unconfirmed", ""
    total = 0
    start = monotonic()
    try:
        name = f"tcp_q{number:020d}_{uuid4().hex}.part"
        path = runtime.local(store.root / "inbox/在途" / name)
        conn.settimeout(receiver._client_timeout_sec)
        store.check(32 << 20)
        with path.open("xb") as f:
            while True:
                try:
                    data = conn.recv(65536)
                except (ConnectionResetError, socket.timeout) as exc:
                    interrupted = "reset" if isinstance(exc, ConnectionResetError) else "timeout"
                    break
                if not data:
                    break
                if total + len(data) > receiver._max_payload_bytes:
                    raise ValueError("作业超过接收限制，请分批发送")
                body = vault.encode(data, store.filekey, f"{name}/{total}".encode())
                f.write(BLOCK.pack(len(body)) + body)
                f.flush()
                os.fsync(f.fileno())
                total += len(data)
        if not total:
            runtime.local(path).unlink()
            state = "empty"
            return
        dest = finish(path)
        state = "saved"
    except Exception as exc:
        interrupted = interrupted or type(exc).__name__
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        except OSError:
            pass
        if receiver._on_status_error:
            receiver._on_status_error(f"收件 {number} 未确认入库，请核对系统队列和目录保护。{exc}")
    finally:
        receiver._logger.info("tcp_receipt seq=%d bytes=%d state=%s end=%s elapsed_ms=%d",
                              number, total, state, interrupted or "eof", round((monotonic()-start)*1000))
        order.finish(number, receiver, dest, state, interrupted)
