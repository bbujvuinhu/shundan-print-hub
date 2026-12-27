"""Only the bounded OCR pipes see pixels. The owner thread orders work and writes results."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice
import ctypes as c
import os
import threading
import time

from .ocr_choice import cores, MiB

MAX_PROCESSES = 5
CONTEXT = threading.local()


def available():
    if os.name == "nt":
        info = (c.c_ulonglong * 8)()
        info[0] = c.sizeof(info)
        if c.windll.kernel32.GlobalMemoryStatusEx(c.byref(info)):
            return min(info[2], info[4]) // MiB
    return 0


def system_time():
    idle, kernel, user = (c.c_ulonglong() for _ in range(3))
    if os.name == "nt" and c.windll.kernel32.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
        return idle.value, kernel.value + user.value
    return 0, 0


def _on_external_power(kernel):
    """Keep the general Windows schedule on battery or if power status is unknown."""
    if not hasattr(kernel, "GetSystemPowerStatus"):
        return False
    # SYSTEM_POWER_STATUS begins with four BYTEs, followed by two DWORDs.
    status = c.create_string_buffer(12)
    return bool(kernel.GetSystemPowerStatus(status) and status.raw[0] == 1 and status.raw[3] == 0)


def cpu_masks():
    """Choose shared worker CPUs. The desktop process keeps its own affinity."""
    if os.name != "nt":
        return []
    k = c.windll.kernel32
    mask, system = c.c_size_t(), c.c_size_t()
    if not k.GetProcessAffinityMask(c.c_void_p(-1), c.byref(mask), c.byref(system)):
        return []
    allowed = [i for i in range(64) if mask.value & (1 << i)]
    if len(allowed) <= 2:
        return []
    topology = {}
    complete = False
    if hasattr(k, "GetSystemCpuSetInformation"):
        size = c.c_ulong()
        query = k.GetSystemCpuSetInformation
        query(None, 0, c.byref(size), None, 0)
        raw = c.create_string_buffer(size.value)
        if query(raw, size.value, c.byref(size), None, 0):
            pos = 0
            complete = hasattr(k, "GetActiveProcessorGroupCount") and k.GetActiveProcessorGroupCount() == 1
            while pos + 20 <= size.value:
                chunk = int.from_bytes(raw[pos:pos+4], "little")
                if chunk < 20:
                    break
                if not any(raw[pos+4:pos+8]) and not any(raw[pos+12:pos+14]):
                    index, core, _, _, rank, flags = raw[pos+14:pos+20]
                    if index in allowed:
                        topology.setdefault((rank, core), []).append(index)
                        # Allocated or real-time sets make narrowing unsafe. Parking
                        # is transient and must not restart the recognition workers.
                        if flags & 0x0a:
                            complete = False
                else:
                    complete = False
                pos += chunk
            seen = sorted(i for group in topology.values() for i in group)
            complete = complete and pos == size.value and seen == allowed
    if len(topology) >= 3:
        rank = max(r for r, _ in topology)
        groups = [topology[key] for key in sorted(topology) if key[0] == rank]
        if len(groups) >= 3:
            # Reserve one complete fast core for the desktop. A hybrid CPU can
            # otherwise schedule every busy ONNX thread on the slower tier.
            workers = len(groups) - 1
            candidates = [i for i in allowed if i not in groups[0]]
            fast = [i for group in groups[1:] for i in group]
            if (complete and len(topology) > len(groups)
                    and len(fast) >= 2 * min(workers, MAX_PROCESSES) and _on_external_power(k)):
                candidates = fast
            return [sum(1 << i for i in candidates)] * workers
    return [sum(1 << i for i in allowed[1:])] * (len(allowed)-1)


@dataclass(frozen=True)
class Plan:
    workers: int
    threads: int
    reason: str

    @property
    def label(self):
        return f"{self.workers} 进程 × {self.threads} 线程"


def choose_plan(fast, cpus, memory, pressure=False, failed=False, receiving=False):
    if failed or memory < 1400 or cpus <= 2:
        return Plan(1, 1, "引擎降级" if failed else "内存保护" if memory < 1400 else "低核心保护")
    reserved = max(1, cpus // (5 if fast else 3))
    threads = 2 if cpus >= 8 else 1
    count = max(1, min(min(MAX_PROCESSES, max(2, cpus//5)) if fast else (2 if cpus>=12 else 1), (cpus-reserved)//threads, (memory-900)//500))
    reason = "高效" if fast else "均衡"
    if pressure or receiving:
        count = min(count, 2 if fast and cpus >= 8 else 1)
        reason = "接单优先" if receiving else "负载保护"
    if count == 1 and memory < 1900:
        return Plan(1, 1, "内存保护")
    return Plan(count, threads, reason)


class Lane:
    def __init__(self, pool, index, threads, mask):
        self.pool, self.index, self.threads, self.mask = pool, index, threads, mask
        self.worker = None

    def close(self):
        if self.worker:
            self.worker.shutdown()
            self.worker = None

    def open(self, exe):
        from .ocr_engine import PersistentRapidOcrPackWorker
        if self.worker is None or self.worker.worker_exe != exe:
            self.close()
            self.worker = PersistentRapidOcrPackWorker(exe, request_timeout_sec=15)
            self.worker.lane = self
        return self.worker

    def call(self, fn, item):
        CONTEXT.lane = self
        try:
            return fn(item)
        finally:
            CONTEXT.lane = None


class Pool:
    """Single producer, bounded waves. Results are consumed in input order, including failures."""
    def __init__(self):
        self.fast = False
        self.lanes = []
        self.failed_until = 0
        self.last_input = 0
        self.buffered = False
        self.actual = None
        self.started = set()
        self.peak = 0
        self._executor = ThreadPoolExecutor(max_workers=MAX_PROCESSES, thread_name_prefix="OCR")
        self._sample = system_time()
        self._sample_at = time.monotonic()
        self._pressure = False
        self._revision = None

    def fault(self):
        self.failed_until = time.monotonic() + 30

    def plan(self):
        now = time.monotonic()
        if now - self._sample_at > .65:
            idle, total = system_time()
            old_idle, old_total = self._sample
            self._pressure = total > old_total and (idle-old_idle)/(total-old_total) < .10
            self._sample, self._sample_at = (idle, total), now
        return choose_plan(self.fast, cores(), available(), self._pressure, now < self.failed_until,
                           now-self.last_input < .22 or self.buffered)

    def configure(self, plan, revision=None):
        masks = cpu_masks()
        width = min(plan.workers, len(masks) or plan.workers)
        if width != plan.workers:
            plan = Plan(width, plan.threads, "核心保护")
        if self._revision != revision:
            self.trim(0)
            self._revision = revision
        # Do not restart an idle process on each brief change in load.
        # Under memory pressure reclaim immediately. An idle engine also exits by itself.
        if plan.reason not in ("接单优先", "负载保护") or available() < 900 + 500*len(self.lanes):
            self.trim(width)
        for i in range(width):
            mask = masks[i] if masks else 0
            if i < len(self.lanes) and (self.lanes[i].threads, self.lanes[i].mask) != (plan.threads, mask):
                self.trim(i)
            if i >= len(self.lanes):
                self.lanes.append(Lane(self, i, plan.threads, mask))
        self.actual = plan
        return plan

    def trim(self, count):
        while len(self.lanes) > count:
            self.lanes.pop().close()

    def ordered(self, fn, items, stop, *, fixed=None, before=None):
        from .ocr_engine import get_default_ocr_manager
        it = iter(items)
        while not stop():
            if before:
                before()
            if stop():
                break
            first = list(islice(it, 1))
            if not first:
                break
            plan = self.configure(fixed or self.plan(), get_default_ocr_manager().cache_identity())
            batch = first + list(islice(it, plan.workers - 1))
            futures = []
            try:
                for lane, item in zip(self.lanes, batch):
                    if stop():
                        break
                    futures.append(self._executor.submit(lane.call, fn, item))
                for future in futures:
                    value = future.result()
                    if not stop():
                        yield value
            finally:
                # A failed/cancelled wave must be drained before a pipe is reassigned.
                for future in futures:
                    if not future.cancel():
                        future.exception()
                self.peak = max(self.peak, sum(bool(l.worker and l.worker.pid) for l in self.lanes))

    def close(self):
        self._executor.shutdown(wait=True, cancel_futures=True)
        self.trim(0)
