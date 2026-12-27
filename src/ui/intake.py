"""聚合现有网关信号，串行提交一小组原件。解析、查重、关联、持久化都在原任务池。"""
from collections import deque
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

from .. import runtime
from ..incoming import Arrival, replay
from ..paths import get_resource_path


class Intake(QObject):
    changed = Signal()

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        from .receiving import Batch
        self.batch = Batch(host)
        self.batch.resume(host.records)
        self.folder = host.dirs["inbox"]
        self.queue = deque()
        self.queued_since = 0
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.pump)
        self.job = self.scan = self.raw = self.link = ""
        self.relink = False
        self.relink_timer = QTimer(self,singleShot=True)
        self.relink_timer.timeout.connect(self.associate)
        self.active = []
        self.waiting = 0
        self.order = None
        self.paused = False
        self.scan_failures = 0
        self.last = self.error = ""
        self.count = 0
        self.bursts = 0
        self.drilling = False
        self.advanced = QTimer(self, singleShot=True)
        self.advanced.timeout.connect(self.refresh_advanced)
        host.async_jobs.job_failed.connect(self.failed)
        host.async_jobs.job_finished.connect(self.completed)
        missing = [r for r in host.records if r.source_format=="RAW" and not r.raw_payload]
        if missing:
            from ..incoming import read_raw
            self.raw = host.async_jobs.submit_dispatch(lambda: read_raw(missing))
        if runtime.formal():
            from .. import vault
            from ..receipt_order import for_store
            self.order = for_store(vault.active) if vault.active else None
            self.cutoff = self.order.high if self.order else None
            self.start_scan()

    def start_scan(self):
        self.scan = self.host.async_jobs.submit_dispatch(
            lambda: replay(self.folder, self.host.shipping, through=self.cutoff))

    @property
    def busy(self):
        return bool(self.job or self.scan or self.waiting or self.raw or (self.queue and not self.paused))

    def refresh_advanced(self):
        w = self.host.dispatch_window
        if w and w.isVisible() and not w.flow.job:
            w.refresh()
        elif not self.host.on_home():
            self.host.refresh_goods_review()

    def push(self, event):
        now = monotonic()
        if not self.queue:
            self.queued_since = now
        self.host.async_jobs.scanner.last_input = now
        self.host.async_jobs.scanner.buffered = not self.paused
        self.batch.push(event)
        self.queue.append(event)
        if not self.job:
            idle = not self.timer.isActive()
            self.arm()
            if idle:
                self.changed.emit()

    def arm(self):
        # Receipts already appear on screen. Admit the first page immediately.
        # A slow stream would otherwise create one single-page OCR job per arrival.
        # Group by quiet time or capacity, with an absolute deadline for busy streams.
        # Keep the listener and sealing independent of the startup scan. Only
        # the import boundary waits for the old, uncommitted receipts.
        if self.scan or self.paused or self.waiting:
            return
        if self.timer.isActive() and self.timer.remainingTime() == 0:
            return
        if not self.count or len(self.queue) >= 12:
            delay = 0
        else:
            now = monotonic()
            deadline = min(self.queued_since + .52, self.host.async_jobs.scanner.last_input + .15)
            delay = max(0, round(1000*(deadline-now)))
        self.timer.start(delay)

    def pump(self):
        if self.job or self.scan or self.paused or self.waiting or not self.queue:
            return
        group = [self.queue.popleft()]
        limit = 1 if not self.count else 18
        while self.queue and len(group) < limit and self.queue[0].channel == group[0].channel:
            group.append(self.queue.popleft())
        w = self.host
        self.active = group
        self.job = w.async_jobs.submit_import(
            [], history_db=w.history_db, existing_records=w.records,
            active_session_hashes=w._active_session_hashes,
            enable_ocr=w.print_settings_store.ocr_enabled, defer_ocr=True,
            capture_channel=group[0].channel, arrivals=group, inbox=self.folder,
            reconcile=w.shipping.reconcile)

    def associate(self):
        if self.link:
            self.relink=True
            return
        self.relink=False
        desk=self.host.shipping
        def run():
            with desk.db.batch_transaction() as con:
                if con.execute("SELECT 1 FROM dispatch_input WHERE disabled=0 LIMIT 1").fetchone():
                    return desk.reconcile(desk.db.load_active_pages())
            return []
        self.link=self.host.async_jobs.submit_dispatch(run)

    def completed(self, ident, kind, result):
        if ident == self.raw:
            self.raw=""
            for pid,payload,header in result:
                r=self.host.table_model.get_record(pid)
                if r:
                    if payload:
                        r.raw_payload,r.raw_init_header=payload,header
                    else:
                        r.add_review_reason("原始指令缺失或文件已更换，请核对原件")
                    self.host.table_model.update_record_in_place(r)
        elif ident == self.link:
            self.link=""
            for r in result:
                cur=self.host.table_model.get_record(r.page_id)
                if cur and self.host.table_model.accept_update(r):
                    r.selected=cur.selected and not r.needs_review
                    r.raw_payload,r.raw_init_header=cur.raw_payload,cur.raw_init_header
                    self.host.table_model.update_record_in_place(r)
            if self.relink:
                self.relink_timer.start(80)
        elif kind=="ocr_backfill" and result.get("updated"):
            self.relink_timer.start(120)
        elif ident == self.scan:
            self.scan = ""
            # A live callback may already be in the folder listing. Keep it
            # once, in callback order, behind the snapshot of older receipts.
            live = {ev.path for ev in self.queue}
            older = [ev for ev in result if ev.path not in live]
            if older:
                now = monotonic()
                self.queued_since = now
                self.host.async_jobs.scanner.last_input = now
                self.host.async_jobs.scanner.buffered = True
                for ev in reversed(older):
                    self.batch.push(ev)
                    self.batch.files.move_to_end(ev.path, last=False)
                self.queue.extendleft(reversed(older))
            if self.queue:
                self.arm()
            self.changed.emit()
        elif ident == self.job:
            self.batch.finish(self.active, result)
            self.bursts += 1
            self.job = ""
            if result.get("cancelled"):
                self.error = "已暂停解析，原件保留在收件箱"
            elif result.get("errors"):
                self.error = "收单异常，原件已保留。"+result["errors"][0]
            if not result.get("cancelled"):
                n = len(result["records"])
                self.count += n
                if n:
                    self.host._received_job_count += len(result["loaded_files"])
                    self.last = f'{self.active[0].channel}  ·  新到 {n} 张'
                    self.advanced.start(180)
                if result["archived"]:
                    self.last = "收到已打印原件，补打请到发货簿核对"
                elif result["skipped_files"] and not n:
                    self.last = "相同原件已收录，未重复计数"
            retry = result.get("retry", [])
            if retry:
                self.queue.extendleft(reversed(retry))
                self.waiting = len(retry)
                QTimer.singleShot(150 * 2**(retry[0].retry-1), self, self.retry)
            self.active = []
            self.host.async_jobs.scanner.buffered = bool(self.queue)
            if self.queue:
                self.arm()
            self.changed.emit()

    def retry(self):
        self.waiting = 0
        self.pump()

    def failed(self, ident, kind, reason):
        if ident in (self.raw, self.link):
            if ident==self.raw:
                self.raw=""
            else:
                self.link=""
            self.error="恢复原件或关联订单失败，请核对。"+reason
            self.changed.emit()
        elif ident in (self.job, self.scan):
            if ident == self.scan:
                self.scan_failures += 1
                if self.scan_failures <= 2:
                    self.start_scan()
                    return
                self.scan = ""
            else:
                self.job = ""
                self.queue.extendleft(reversed(self.active))
                self.active = []
            # A failed scan/transaction leaves the previous tail unknown.
            # Do not let later work commit ahead of it. Sealed files survive.
            self.paused = True
            self.host.async_jobs.scanner.buffered = False
            self.error = "入队暂停，核对存储后重开补收，勿整批重发。"+reason
            self.changed.emit()

    def add_sample(self,variant=False):
        if runtime.formal() or self.busy or self.drilling:
            return
        from ..incoming import extra_sample
        try:
            dest=extra_sample(self.folder,get_resource_path("assets/drill/6.xps" if variant else "assets/drill/5.xps"))
            self.push(Arrival(dest,"合成追加","演练收单"))
        except (ValueError,OSError) as exc:
            self.error=f"演练追加失败，{exc}"
            self.changed.emit()

    def practice(self):
        if runtime.formal() or self.busy or self.drilling or self.host.records:
            return
        try:
            events=[]
            for idx in (8,9,4):
                data=get_resource_path(f"assets/drill/{idx}.xps").read_bytes()
                dest=runtime.local(self.folder / f"连续核对-{idx}.xps")
                if not dest.exists():
                    with dest.open("xb") as f:
                        f.write(data)
                if dest.read_bytes()!=data:
                    raise ValueError("合成练习文件发生变化")
                events.append(Arrival(dest,f"合成演练 核对{idx}","演练收单"))
            for event in events:
                self.push(event)
        except (ValueError,OSError) as exc:
            self.error=f"演练读取失败，{exc}"
            self.changed.emit()

    def drill(self, index=1,merged=False):
        if runtime.formal():
            return
        # 固定练习件以内容哈希去重，正式入口不会接收试用库的文件。
        try:
            key=() if not merged else (7,4,5)
            index_name=key[index-1] if key else index
            src = get_resource_path(f"assets/drill/{index_name}.xps")
            dest = runtime.local(self.folder / f"演练-{index_name}.xps")
            if not dest.exists():
                dest.write_bytes(src.read_bytes())
            elif dest.read_bytes() != src.read_bytes():
                raise ValueError("演练文件已变化，请使用新的试用目录")
            self.push(Arrival(dest, f"合成演练 {index}", "演练收单"))
            self.drilling = index < 3
            if self.drilling:
                QTimer.singleShot(900 if index == 1 else 1400, self, lambda: self.drill(index+1,merged))
        except (OSError, ValueError) as exc:
            self.drilling = False
            self.error = f"演练读取失败，{exc}"
        self.changed.emit()


def source_status(host):
    """区分当前进程监听、系统队列配置、已完成的真实入库。"""
    feed = host.intake
    if not runtime.formal():
        return ("安全试用  ·  " + ("演练收单中" if feed.drilling else "未接入正式收单"), False)
    receiver = host._tcp_receiver
    status = host._last_virtual_status
    if not receiver or not receiver.is_listening or receiver.listen_error:
        if getattr(getattr(host, "gateway", None), "retry_at", None) is not None:
            return "正式  ·  收单暂停，正在自动重连", False
        return "正式  ·  收单暂停，请检查设备", False
    monitor = getattr(host, "gateway", None)
    if not status or status.state == "checking" or (
            monitor and monitor.enabled and status.state == "tcp_ready" and not monitor.current):
        return "正式  ·  正在核对接收通道", False
    if status.state == "queue_error":
        return "正在监听 · " + status.detail.split("，")[0], False
    if not status.installed:
        return "正式  ·  虚拟打印机待配置", False
    if status.state == "legacy_nul" and host._harvester_thread and host._harvester_thread.is_alive():
        return "正式  ·  旧版队列补收中", True
    if status.state == "needs_repair":
        if status.queue_offline:
            return "正在监听 · 虚拟队列脱机", False
        if status.queue_offline is None:
            return "正在监听 · 队列状态未知", False
        return "正在监听 · 检查队列配置", False
    if (status.state != "tcp_ready" or not status.installed or not status.driver_ok
            or status.listener_alive is not True or not status.tcp_port_ok or status.listener_error
            or receiver.bound_port != status.tcp_port or receiver.tcp_host != status.tcp_host):
        return "正式  ·  通道失联，请检查设备", False
    return f"正式  ·  TCP {receiver.bound_port} 收单中", True
