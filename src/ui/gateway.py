"""Monitor one window's local listener. Only the GUI thread manages retries."""
from __future__ import annotations

from dataclasses import replace
import threading
import time

from PySide6.QtCore import QObject, QTimer, Qt, Signal

from .. import runtime
from ..printer_manager import VirtualPrinterStatus


class GatewayMonitor(QObject):
    _checked = Signal(str, object)
    INTERVAL = 5
    MAX_AGE = 15

    def __init__(self, window, receive, check_devices):
        super().__init__(window)
        self._checked.connect(self.finished, Qt.ConnectionType.QueuedConnection)
        self.sequence = 0
        self.outstanding = set()
        self.window = window
        self.receiver = window._tcp_receiver
        self.enabled = bool(receive and runtime.formal() and self.receiver)
        self.check_devices = check_devices
        self.closed = False
        self.starting = False
        self.retry_at = None
        self.delay = 1
        self.next_check = 0.0
        self.heartbeat = ""
        self.checked_generation = None
        self.last_check = None
        self.request = None
        self.install = ""
        self.timer = QTimer(window)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.tick)

    def start(self):
        if self.enabled:
            self.timer.start()
            self._connect()
        elif runtime.formal():
            self.show("listener_error", "此窗口未启用接收，未请求管理员授权。")

    def close(self):
        self.closed = True
        self.timer.stop()
        self.request = None

    def reconnect(self):
        if self.closed or not self.enabled:
            return
        self.last_check = None
        self.delay = 1
        self.retry_at = 0.0
        self._connect()

    def _connect(self):
        # No stop/restart on a live socket. A failed accept thread may have
        # left perfectly healthy transfers running in their own threads.
        if self.closed or not self.enabled or not runtime.formal() or self.receiver.is_listening:
            return
        if self.receiver.has_active_transfer:
            return
        self.starting = True
        try:
            ok, reason = self.window._start_tcp_receiver()
        finally:
            self.starting = False
        if not ok:
            self.disconnected(reason)
            return
        recovered = self.retry_at is not None
        self.retry_at = self.last_check = None
        self.next_check = 0.0
        if recovered:
            self.show("checking", "已重新监听，正在验证本机收单…")
            if self.check_devices:
                self.refresh()

    def disconnected(self, reason):
        self.last_check = None
        self.retry_at = time.monotonic() + self.delay
        self.delay = min(self.delay * 2, 30)
        self.show("listener_error", reason)

    def show(self, state, detail):
        previous = self.window._last_virtual_status
        if previous is None:
            settings = self.window.gateway_settings
            previous = VirtualPrinterStatus(False, False, False, "", None, detail,
                                            tcp_host=settings.tcp_host, tcp_port=settings.tcp_port)
        self.window._apply_virtual_status(replace(
            previous, state=state, detail=detail, listener_alive=False,
            listener_error=detail if state == "listener_error" else ""))

    @property
    def current(self):
        return (self.enabled and not self.closed and self.receiver.channel_verified
                and self.checked_generation == self.receiver.listen_generation
                and self.last_check is not None and time.monotonic() - self.last_check < self.MAX_AGE)

    def tick(self):
        if self.closed or not self.enabled or not runtime.formal():
            return
        now = time.monotonic()
        if not self.receiver.is_listening:
            if self.retry_at is None:
                self.disconnected(self.receiver.listen_error or "接收服务已停止")
            elif now >= self.retry_at:
                self._connect()
            return
        status = self.window._last_virtual_status
        if status and (status.state == "tcp_ready" or status.can_configure) and not self.current:
            self.show("checking", "心跳已过期，正在重新检测接收端口和打印队列…")
            self.next_check = 0.0
        if self.check_devices and (now >= self.next_check or self.request):
            self.refresh()

    def refresh(self):
        if self.closed or self.install or not runtime.formal():
            return ""
        if not self.enabled:
            self.show("listener_error", "此窗口未启用接收，未请求管理员授权。")
            return ""
        if not self.receiver.is_listening:
            if self.retry_at is None:
                self.disconnected(self.receiver.listen_error or "接收服务已停止")
            return ""
        started = time.monotonic()
        generation = self.receiver.listen_generation
        if self.request:
            job, original, when = self.request
            if generation == original and started - when < self.MAX_AGE:
                return job
            self.request = None
            self.show("checking", "上一轮心跳未及时返回，正在重新验证。")

        # Windows queue queries may block indefinitely. Allow just one spare
        # read and never consume the workers needed to receive, OCR or print.
        if len(self.outstanding) >= 2:
            self.next_check = started + 1
            return ""
        self.sequence += 1
        job = f"heartbeat_{self.sequence}"
        self.outstanding.add(job)
        self.request = (job, generation, started)
        self.next_check = started + self.INTERVAL
        try:
            threading.Thread(target=self._query, args=(job,), name="GatewayHeartbeat", daemon=True).start()
        except (RuntimeError, OSError):
            self.finished(job, None)
            return ""
        return job

    def _query(self, job):
        try:
            status = self.window._resolve_virtual_status()
        except Exception:
            status = None
        if not self.closed:
            try:
                self._checked.emit(job, status)
            except RuntimeError:
                pass  # Window closed during a driver call.

    def finished(self, job, status):
        self.outstanding.discard(job)
        if self.closed or not self.request or self.request[0] != job:
            return
        _, generation, started = self.request
        self.request = None
        if not self.receiver.is_listening:
            if self.retry_at is None:
                self.disconnected(self.receiver.listen_error or "接收服务已停止")
            return
        if generation != self.receiver.listen_generation or time.monotonic() - started >= self.MAX_AGE:
            self.next_check = 0.0
            return
        if not isinstance(status, VirtualPrinterStatus):
            self.show("checking", "暂时无法确认打印队列，稍后自动复查。")
            return
        self.last_check = started
        self.checked_generation = generation
        if self.receiver.channel_verified:
            self.delay = 1
            # Use the time of the check, not a fresh time when an old result is painted.
            checked = time.time() - (time.monotonic() - started)
            self.heartbeat = time.strftime("心跳 %H:%M:%S", time.localtime(checked))
        self.window._apply_virtual_status(status)

    def review(self, status):
        """Never paint a successful result from a missing or replaced listener."""
        if not self.enabled or status.state in ("listener_error", "checking"):
            return status
        r = self.receiver
        if not r.is_listening:
            reason = r.listen_error or "本机接收服务已停止"
            return replace(status, state="listener_error", listener_alive=False,
                           listener_error=reason, detail=reason)
        if not self.current:
            return replace(status, state="checking", listener_alive=False,
                           detail="等待本机接收心跳，稍后自动复查。")
        if status.state == "tcp_ready" and (
                not status.is_tcp_ready or (r.tcp_host, r.bound_port) != (status.tcp_host, status.tcp_port)):
            return replace(status, state="listener_error", listener_alive=False,
                           detail="队列与当前接收端口不一致，请检查设备设置。")
        return status
