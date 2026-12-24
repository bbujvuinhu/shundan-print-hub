"""A receipt is a sealed file. Page counts refer to committed pages, not TCP callbacks."""
from collections import OrderedDict
from hashlib import sha256
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import QListView

from .. import runtime
from ..carriers import is_valid_tracking_no


class Batch:
    def __init__(self, host):
        self.host = host
        self.reset()
        self.isolated = len(getattr(runtime, "interrupted", []))

    def reset(self):
        self.files = OrderedDict()
        self.rows = {}
        self.start = self.end = self.last = 0
        self.skips = self.errors = 0
        self.peak = 0
        self.plan = None

    def push(self, event):
        now = monotonic()
        if self.end and now-self.last > 4 and not event.retry:
            self.reset()
        if not self.start:
            self.start = now
        self.last, self.end = now, 0
        self.files.setdefault(event.path, None)

    def finish(self, group, result):
        retry = {ev.path for ev in result.get("retry", ())}
        skipped = {Path(p) for p in result.get("skipped_files", ())}
        for event in group:
            path = event.path
            if path in retry:
                continue
            pages = result.get("receipt_pages", {}).get(path, ())
            if path in skipped:
                self.files[path] = "已收录，未重复入队"
                self.skips += 1
            elif not pages or result.get("cancelled"):
                self.files[path] = "原件已保留，请核对"
                self.errors += 1
            else:
                self.files[path] = pages
                self.rows.update(dict.fromkeys(pages))
        self.end = 0

    def resume(self, records):
        for r in records:
            if r.product_issue == "待补识别" and not r.manual_verified:
                self.start = self.last = monotonic()
                self.files.setdefault(Path(r.source_path), []).append(r.page_id)
                self.rows[r.page_id] = None

    def retire(self,ids):
        # Keep other files and in-flight arrivals. Never retain completed IDs in the live queue.
        for pid in ids:
            self.rows.pop(pid,None)
        for path,value in list(self.files.items()):
            if isinstance(value,(list,tuple)) and ids.intersection(value):
                remaining=[pid for pid in value if pid not in ids]
                if remaining:self.files[path]=remaining
                else:del self.files[path]
        if not self.files:self.reset()

    def measure(self, include_lines=False):
        jobs = self.host.async_jobs
        active = jobs.pending_recognition()
        pool = jobs.scanner
        if active and pool.actual:
            self.plan = pool.actual
            self.peak = max(self.peak, sum(bool(worker and worker.pid) for worker in [l.worker for l in list(pool.lanes)]))
        now = monotonic()
        waiting = sum(p is None for p in self.files.values())
        pending = numbers = review = failed = 0
        engine_errors = ready = missing_code = 0
        lines = []
        linked = set()
        for rec in self.host.records:
            if rec.detail.get("pages"):
                linked.update(p for p in rec.detail["pages"] if isinstance(p,str))
        for path, value in self.files.items():
            label = sha256(path.name.encode()).hexdigest()[:8].upper() if include_lines else ""
            if not value or isinstance(value,str):
                if include_lines:
                    lines.append(f"收件 {label}     {value or '已接收，正在读取文字和条码'}")
                continue
            for page, pid in enumerate(value,1):
                rec = self.host.table_model.get_record(pid)
                if not rec:
                    state = "已合单" if pid in linked else "已转出或待同步"
                else:
                    code = rec.tracking_no if is_valid_tracking_no(rec.tracking_no) else ""
                    numbers += bool(code)
                    if pid in active and rec.product_issue == "待补识别":
                        pending += 1
                        state = f"{code}     正在读商品" if code else "已接收，等待单号"
                    elif rec.product_issue == "待补识别":
                        pending += 1
                        state = f"{code}     已暂停或待重试"
                    else:
                        review += bool(rec.goods_review)
                        missing_code += int(not code)
                        ready += int(bool(rec.items) and not rec.goods_review)
                        engine_errors += int(any(x in rec.product_issue for x in
                                                ("识别失败","仅有 Windows OCR","引擎异常")))
                        failed += int(not code or any(x in rec.product_issue for x in ("识别失败", "没读清", "无法完整读取")))
                        state = f"{code or '未读出单号'}     " + ("待核对" if rec.goods_review or not code else "识别完成")
                if include_lines:
                    lines.append(f"收件 {label}  ·  第 {page} 页     {state}")
        # A failed write leaves the previous page pending. Count the failure only while
        # that page still exists and has not subsequently been corrected or retried.
        failed += sum(1 for pid in self.rows.keys() & jobs.failed_pages
                      if (page := self.host.table_model.get_record(pid)) and page.product_issue == "待补识别")
        if self.start and not waiting and not active and not self.end and not self.host.intake.busy:
            self.end = now
        elapsed = round((self.end or now)-self.start, 1) if self.start else 0
        mode = (self.plan.reason + f" · 上限 {self.plan.workers}×{self.plan.threads}") if self.plan else ("等待识别" if pending or waiting else "文字 / 条码")
        return dict(received=len(self.files), queued=len(self.rows), reading_files=waiting,
                    tracking=numbers, pending=pending, failed=failed+self.errors, review=review,
                    goods_ready=ready, goods_review=review, engine_errors=engine_errors, missing_tracking=missing_code,
                    skipped=self.skips, isolated=self.isolated, elapsed_s=elapsed,
                    mode=mode, workers_peak=self.peak, threads_per_worker=self.plan.threads if self.plan else 0), lines


class ReceiptLines(QAbstractListModel):
    def __init__(self, view):
        super().__init__(view)
        self.rows = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self,index,role):
        if index.isValid() and role == Qt.ItemDataRole.DisplayRole:
            return self.rows[index.row()]

    def show_rows(self, rows):
        size = len(self.rows)
        if len(rows) < size:
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()
            return
        if len(rows)>size:
            self.beginInsertRows(QModelIndex(), size, len(rows)-1)
            self.rows.extend(rows[size:])
            self.endInsertRows()
        if size and rows[:size] != self.rows[:size]:
            self.rows[:size] = rows[:size]
            self.dataChanged.emit(self.index(0), self.index(size-1))


def attach(home, *, primary=False):
    from PySide6.QtWidgets import QWidget, QHBoxLayout, QLabel, QPushButton, QSizePolicy
    host = home if primary else home.host
    row = QWidget()
    line = QHBoxLayout(row)
    line.setContentsMargins(0, 0, 0, 0)
    home.receipt = QLabel()
    home.receipt.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
    home.receipt.setWordWrap(True)
    home.receipt.setStyleSheet("color:#075f56;font-size:14px;font-weight:600;")
    line.addWidget(home.receipt,1)
    show = QPushButton("收件明细")
    show.setCheckable(True)
    line.addWidget(show)
    view = home.receipt_list = QListView()
    model = ReceiptLines(view)
    view.setModel(model)
    view.setUniformItemSizes(True)
    view.setStyleSheet("QListView{border:1px solid #cddedb;background:#f2faf8;color:#184a47;}"
                       "QListView::item{padding:5px 12px;}")
    view.setMaximumHeight(86)
    row.hide()
    view.hide()
    root = host.queue_layout if primary else home.root
    root.insertWidget(1,row)
    root.insertWidget(2,view)
    timer = home.receipt_timer = QTimer(home)
    timer.setInterval(120)

    def refresh():
        batch = host.intake.batch
        if getattr(home,'retired',False) or not (batch.files or batch.isolated):
            timer.stop()
            row.hide()
            view.hide()
            home.receipt.clear()
            model.show_rows([])
            return
        visible = show.isChecked() or (not primary and bool(batch.files and not batch.end))
        info, lines = batch.measure(visible)
        text = ("已接收 {received} 份   解析中 {reading_files} 份   入队 {queued} 页   "
                "已出单号 {tracking}   待识别 {pending}   失败 {failed}   "
                "{elapsed_s:.1f} 秒   {mode}").format(**info)
        if info["workers_peak"]:
            text += f" · 峰值 {info['workers_peak']} 进程"
        if batch.isolated:
            text = f"隔离待核 {batch.isolated} 份   " + text
        if primary and info["reading_files"]:
            first = next((p for p, v in batch.files.items() if v is None), None)
            if first:
                text += "   收件 "+sha256(first.name.encode()).hexdigest()[:8].upper()
        if info["skipped"]:
            text += f"   重复跳过 {info['skipped']} 份"
        if info["review"]:
            text += f"   待核 {info['review']} 页"
        if info["engine_errors"]:
            text += f"   本地识别异常 {info['engine_errors']} 页，请到识别设置做本机自测"
        home.receipt.setText(text)
        home.receipt.setToolTip(text+f"\n重复跳过 {batch.skips} 份，商品待核 {info['review']} 页。"
                                "收件编号只用于区分原件，不是运单号。")
        row.show()
        model.show_rows(lines)
        view.setVisible(visible and bool(lines) and (show.isChecked() or not batch.end))
        if not primary:
            view.setMaximumHeight(86 if home.queue.lines or home.ai_open else 228)
        show.setText("收起明细" if show.isChecked() else "收件明细")
        show.setVisible(primary or bool(batch.end))
        if batch.end or not batch.files:
            timer.stop()

    def schedule():
        if not timer.isActive():
            refresh()
            if not getattr(home,'retired',False) and host.intake.batch.files:
                timer.start()
    timer.timeout.connect(refresh)
    host.intake.changed.connect(schedule)
    host.table_model.records_changed.connect(schedule)
    show.toggled.connect(refresh)
    schedule()
