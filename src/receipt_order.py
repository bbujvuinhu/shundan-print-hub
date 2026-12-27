"""One receipt sequence for the active encrypted store, independent of wall clock."""
from contextlib import closing
from pathlib import Path
from threading import Lock

from . import runtime, vault
from .incoming import sequence

_init = Lock()


def for_store(store):
    # Production has exclusive ownership of a single store. Reuse its sequence
    # across listener restarts. A dead process leaves no slots to wait on.
    with _init:
        if not hasattr(store, "_receipt_order"):
            store._receipt_order = ReceiptOrder(store)
        return store._receipt_order


class ReceiptOrder:
    def __init__(self, store):
        # The authenticated filename survives .part -> .xps. The arrival
        # receipt also survives cleanup of redundant originals. Seek only
        # the largest recorded number, without changing the schema.
        root = store.root
        self.high = 0
        if store.dbid is not None:
            with closing(store.connect(root / vault.DB, readonly=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='dispatch_setting'").fetchone():
                    for prefix in ("tcp", "spl"):
                        row = db.execute("SELECT max(name) FROM dispatch_setting "
                                         "WHERE kind='arrival' AND name GLOB ?",
                                         (prefix + "_q*.xps",)).fetchone()
                        if row[0]:
                            self.high = max(self.high, sequence(Path(row[0])))
        for sub in ("inbox", "inbox/在途", "恢复区"):
            folder = runtime.local(root / sub)
            if folder.is_dir():
                for path in folder.iterdir():
                    self.high = max(self.high, sequence(path))
        self.head = self.high + 1
        self.lock = Lock()
        self.ready = {}
        self.notifying = False
        self.counts = dict(accepted=0, saved=0, empty=0, unconfirmed=0, paused=False,
                           waiting=0, reset=0, timeout=0, last_saved=0)

    def snapshot(self):
        with self.lock:
            counts = self.counts
            active = counts["accepted"] - counts["saved"] - counts["empty"] - counts["unconfirmed"]
            return dict(counts, in_flight=active)

    def reserve(self):
        # Called on the accept thread before worker scheduling, not at EOF.
        with self.lock:
            self.high += 1
            self.counts["accepted"] += 1
            return self.high

    def finish(self, number, receiver, dest, state, interrupted):
        # Store paths only. A later transfer may finish and release its socket
        # even when a previous connection is still writing. Empty and failed
        # slots advance the cursor without inventing an arrival.
        with self.lock:
            self.counts[state] += 1
            if interrupted in ("reset", "timeout"):
                self.counts[interrupted] += 1
            if dest is not None:
                self.counts["last_saved"] = max(number, self.counts["last_saved"])
                self.counts["waiting"] += 1
            if not self.counts["paused"]:
                self.ready[number] = (receiver, dest)
            drain = not self.notifying and self.head in self.ready
            if drain:
                self.notifying = True
        if drain:
            self._notify()
        elif dest is not None:
            signal = getattr(receiver, "on_backlog_changed", None)
            if signal:
                signal()

    def _notify(self):
        # Exactly one notifier. Neither callbacks nor disk IO hold the lock.
        while True:
            with self.lock:
                if self.head not in self.ready:
                    self.notifying = False
                    return
                receiver, dest = self.ready.pop(self.head)
                self.head += 1
                if dest is not None:
                    self.counts["waiting"] -= 1
            if dest is not None and receiver._on_job_received:
                try:
                    receiver._on_job_received(dest, "本机收单_" + dest.stem)
                except Exception:
                    # A callback failure must not turn a sealed receipt into
                    # a transport retry or allow another item to pass it.
                    with self.lock:
                        self.counts["waiting"] += 1
                        self.counts["paused"] = True
                        self.ready.clear()
                        self.notifying = False
                    receiver._logger.error("tcp_callback_failed restart_to_replay")
                    if receiver._on_status_error:
                        receiver._on_status_error("原件已保存，入队暂停。请重开核对，勿重复发送")
                    return
