"""A receipt is a sealed file. Page counts refer to committed pages, not TCP callbacks."""
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QAbstractListModel, QModelIndex, Qt, QTimer
from PySide6.QtWidgets import QListView, QScrollArea

from .. import runtime
from ..carriers import is_valid_tracking_no


@dataclass
class Progress:
    """One receipt source. Old pages already in the queue are never new receipts."""
    title: str
    previous: bool = False
    files: int = 0
    pages: int = 0
    numbered: int = 0
    goods_only: int = 0
    pending: int = 0
    failed: int = 0

    def summary(self):
        if self.previous:
            parts = [f"{self.title} {self.pages} 页"]
            if self.goods_only:
                parts.append(f"仅补商品 {self.goods_only}")
            if self.numbered:
                parts.append(f"补出单号 {self.numbered}")
        else:
            parts = [f"{self.title} {self.files} 份", f"入队 {self.pages} 页", f"已出单号 {self.numbered}"]
        if self.pending:
            parts.append(f"待识别 {self.pending}")
        if self.failed:
            parts.append(f"失败 {self.failed}")
        return " · ".join(parts)


@dataclass(frozen=True)
class ReusedPath:
    """A different original committed through a previously used legacy inbox name."""
    path: Path
    first_page: str

    @property
    def name(self):
        return self.path.name + "|" + self.first_page


class Batch:
    def __init__(self, host):
        self.host = host
        self.restored = len(host.records)
        self.startup = {r.page_id for r in host.records}
        self.unparsed = set()
        self.reset()
        self.isolated = len(getattr(runtime, "interrupted", []))

    def reset(self):
        self.files = OrderedDict()
        self.rows = {}
        self.restoring = set()
        self.previous = set()
        self.had_number = set()
        self.start = self.end = self.last = 0
        self.skips = self.errors = 0
        self.peak = 0
        self.plan = None

    def push(self, event):
        now = monotonic()
        # A duplicate callback is not the start of another batch. Its parse
        # result may be "skipped" even though this path has committed pages.
        if isinstance(self.files.get(event.path), (list, tuple)):
            return
        self.begin(event, now)
        self.unparsed.discard(event.path)
        self.files[event.path] = None
        if event.channel == "启动补收":
            self.restoring.add(event.path)

    def begin(self, event, now):
        if self.end and now-self.last > 4 and not event.retry:
            self.reset()
        if not self.start:
            self.start = now
        self.last, self.end = now, 0

    def finish(self, group, result):
        retry = {ev.path for ev in result.get("retry", ())}
        skipped = {Path(p) for p in result.get("skipped_files", ())}
        for event in group:
            path = event.path
            if path in retry:
                continue
            pages = result.get("receipt_pages", {}).get(path, ())
            if isinstance(self.files.get(path), (list, tuple)):
                # Legacy senders can reuse the same filename. Only a committed
                # set of new page IDs proves that another file was received.
                if not pages or result.get("cancelled"):
                    if path in skipped:
                        self.unparsed.discard(path)
                        self.skips += 1
                    else:
                        self.unparsed.add(path)
                        self.errors += 1
                    continue
                # Page IDs include the source hash. A late repeat must not
                # restore previously retired siblings from a multipage receipt.
                if any(pid in self.rows for pid in pages):
                    self.skips += int(path in skipped)
                    continue
                self.begin(event, monotonic())
                self.unparsed.discard(path)
                if path in self.files:
                    path = ReusedPath(path, pages[0])
                if event.channel == "启动补收":
                    self.restoring.add(path)
            # A single group can contain the original event and its duplicate.
            if path in skipped and not pages:
                self.files[path] = "已收录，未重复入队"
                self.skips += 1
            elif not pages or result.get("cancelled"):
                self.files[path] = "原件已保留，请核对"
                self.unparsed.add(path)
                self.errors += 1
            else:
                self.files[path] = pages
                self.rows.update(dict.fromkeys(pages))
        self.end = 0

    def resume(self, records):
        for r in records:
            if r.product_issue == "待补识别" and not r.manual_verified and r.page_id not in self.rows:
                if is_valid_tracking_no(r.tracking_no):
                    self.had_number.add(r.page_id)
                self.start = self.last = monotonic()
                self.previous.add(Path(r.source_path))
                self.files.setdefault(Path(r.source_path), []).append(r.page_id)
                self.rows[r.page_id] = None

    def retire(self,ids):
        # Keep other files and in-flight arrivals. Never retain completed IDs in the live queue.
        self.startup.difference_update(ids)
        self.had_number.difference_update(ids)
        for pid in ids:
            self.rows.pop(pid,None)
        for path,value in list(self.files.items()):
            if isinstance(value,(list,tuple)) and ids.intersection(value):
                remaining=[pid for pid in value if pid not in ids]
                if remaining:self.files[path]=remaining
                else:
                    del self.files[path]
                    self.previous.discard(path)
                    self.restoring.discard(path)
        if not self.files:self.reset()

    def measure(self, include_lines=False):
        # Keep the diagnostic contract, including its all-source totals.
        info, lines, _ = self.snapshot(include_lines)
        return info, lines

    def snapshot(self, include_lines=False, *, gateway=None):
        jobs = self.host.async_jobs
        active = jobs.pending_recognition()
        pool = jobs.scanner
        if active and pool.actual:
            self.plan = pool.actual
            self.peak = max(self.peak, sum(bool(worker and worker.pid) for worker in [l.worker for l in list(pool.lanes)]))
        now = monotonic()
        if gateway is None:
            order = getattr(self.host.intake, "order", None)
            gateway = order.snapshot() if order else {}
        held = gateway.get("waiting", 0)
        waiting = sum(p is None for p in self.files.values()) + held
        recovered = fresh = 0
        live = Progress("新收", files=held)
        replay = Progress("补收")
        resumed = Progress("旧页续识", previous=True)
        groups = live, replay, resumed
        review = details_due = 0
        seen = set()
        engine_errors = ready = missing_code = 0
        lines = []
        linked = set()
        for rec in self.host.records:
            if rec.detail.get("pages"):
                linked.update(p for p in rec.detail["pages"] if isinstance(p,str))
        for path, value in self.files.items():
            group = resumed if path in self.previous else replay if path in self.restoring else live
            if group is not resumed:
                group.files += 1
            label = sha256(path.name.encode()).hexdigest()[:8].upper() if include_lines else ""
            if not value or isinstance(value,str):
                if include_lines:
                    lines.append(f"{group.title} {label}     {value or '已接收，正在读取文字和条码'}")
                continue
            if path in self.restoring:
                recovered += len(value)
            elif path not in self.previous:
                fresh += len(value)
            for page, pid in enumerate(value,1):
                if pid in seen:
                    continue
                seen.add(pid)
                group.pages += 1
                rec = self.host.table_model.get_record(pid)
                if not rec:
                    state = "已合单" if pid in linked else "已转出或待同步"
                else:
                    code = rec.tracking_no if is_valid_tracking_no(rec.tracking_no) else ""
                    if code and pid in self.had_number:
                        group.goods_only += 1
                    elif code:
                        group.numbered += 1
                    if rec.product_issue == "待补识别":
                        group.pending += 1
                        group.failed += int(pid in jobs.failed_pages)
                        if pid in active:
                            state = f"{code}     正在读商品" if code else "已接收，等待单号"
                        else:
                            state = f"{code}     已暂停或待重试"
                    else:
                        needs_review = bool(rec.goods_review)
                        review += needs_review
                        waiting_detail = bool(needs_review and "等待详单" in rec.product_issue and
                                              not getattr(rec, "detail_warning", ""))
                        details_due += int(waiting_detail)
                        missing_code += int(not code)
                        ready += int(bool(rec.items) and not needs_review)
                        engine_errors += int(any(x in rec.product_issue for x in
                                                ("识别失败","仅有 Windows OCR","引擎异常")))
                        group.failed += int(not code or any(x in rec.product_issue for x in ("识别失败", "没读清", "无法完整读取")))
                        if include_lines:
                            state = f"{code or '未读出单号'}     " + ("单号未齐" if not code else "等待详单" if waiting_detail else "商品未齐" if needs_review else "识别完成")
                if include_lines:
                    ordinal = getattr(rec, "page_index", None) or page
                    origin = "旧页仅补商品" if pid in self.had_number else group.title
                    lines.append(f"{origin} {label}  ·  第 {ordinal} 页     {state}")
        numbers = sum(g.numbered + g.goods_only for g in groups)
        pending = sum(g.pending for g in groups)
        failed = sum(g.failed for g in groups)
        if self.start and not waiting and not active and not self.end and not self.host.intake.busy:
            self.end = now
        elapsed = round((self.end or now)-self.start, 1) if self.start else 0
        mode = (self.plan.reason + f" · 上限 {self.plan.workers}×{self.plan.threads}") if self.plan else ("等待识别" if pending or waiting else "文字 / 条码")
        return dict(received=len(self.files.keys() - self.previous) + held,
                    queued=recovered + fresh, reading_files=len(self.host.intake.active),
                    restored=self.restored, replayed=recovered, new_pages=fresh,
                    saved_pending=waiting + len(self.unparsed), import_errors=len(self.unparsed),
                    gateway=gateway,
                    tracking=numbers, pending=pending, failed=failed+self.errors, review=review,
                    goods_ready=ready, goods_review=review, waiting_detail=details_due, engine_errors=engine_errors, missing_tracking=missing_code,
                    skipped=self.skips, isolated=self.isolated, elapsed_s=elapsed,
                    mode=mode, workers_peak=self.peak, threads_per_worker=self.plan.threads if self.plan else 0), lines, groups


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


class ReceiptArea(QScrollArea):
    """Keep three sources readable. Long warning lists scroll rather than displace the desk."""

    def __init__(self, label):
        super().__init__()
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWidgetResizable(True)
        self.setWidget(label)
        self.setStyleSheet("QScrollArea {background: transparent; border: 0;}")
        label.setAutoFillBackground(False)

    def fit(self):
        label = self.widget()
        label.setMinimumHeight(0)  # A shorter batch must not inherit the previous wrapped height.
        # Reserve space for a scrollbar only when the content overflows.
        cap = label.fontMetrics().lineSpacing() * 4
        width = max(1, self.width())
        height = label.heightForWidth(width)
        if height > cap:
            width = max(1, width - self.verticalScrollBar().sizeHint().width())
            height = label.heightForWidth(width)
        label.setMinimumHeight(height)
        self.setMinimumHeight(min(height, 30))
        self.setMaximumHeight(min(cap, height))

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(self.widget().minimumHeight())
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != self.width():
            self.fit()


def attach(home, *, primary=False):
    from PySide6.QtWidgets import QWidget, QHBoxLayout, QLabel, QPushButton, QSizePolicy
    host = home if primary else home.host
    row = QWidget()
    line = QHBoxLayout(row)
    line.setContentsMargins(0, 0, 0, 0)
    home.receipt = QLabel()
    home.receipt.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
    home.receipt.setAlignment(Qt.AlignLeft | Qt.AlignTop)
    home.receipt.setWordWrap(True)
    home.receipt.setStyleSheet("color:#075f56;font-size:14px;font-weight:600;")
    area = ReceiptArea(home.receipt)
    area.setMinimumWidth(0)
    line.addWidget(area,1)
    show = QPushButton("收件明细")
    show.setCheckable(True)
    line.addWidget(show)
    view = home.receipt_list = QListView()
    model = ReceiptLines(view)
    view.setModel(model)
    view.setUniformItemSizes(True)
    view.setStyleSheet("QListView{border:1px solid #cddedb;background:#f2faf8;color:#184a47;}"
                       "QListView::item{padding:5px 12px;}")
    view.setMinimumHeight(30)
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
        feed = host.intake
        stats = feed.order.snapshot() if feed.order else {}
        stock = sum(r.page_id in batch.startup for r in host.records) if batch.startup else 0
        if getattr(home,'retired',False) or not (batch.files or batch.isolated or stock or batch.unparsed
                or feed.scan or feed.paused or stats.get("waiting") or stats.get("unconfirmed")):
            timer.stop()
            row.hide()
            view.hide()
            home.receipt.clear()
            model.show_rows([])
            return
        visible = show.isChecked() or (not primary and bool(batch.files and not batch.end))
        info, lines, groups = batch.snapshot(visible, gateway=stats)
        parts = [g.summary() for g in groups if g.files or g.pages]
        if feed.scan:
            parts.insert(0, "正在核对旧件")
        if not batch.files and stock:
            parts.append(f"工作台原有 {stock} 页")
        if info["saved_pending"]:
            saved = "已保存未入队 {saved_pending} 份".format(**info)
            if info["import_errors"]:
                saved += "（含解析待核 {import_errors} 份）".format(**info)
            parts.append(saved)
        text = "\n".join(parts)
        performance = "{elapsed_s:.1f} 秒 · {mode}".format(**info)
        if info["workers_peak"]:
            performance += f" · 峰值 {info['workers_peak']} 进程"
        if visible:
            lines.insert(0, f"{performance} · 解析中 {info['reading_files']} 份")
            if stock:
                lines.insert(0, f"工作台原有 {stock} 页 · 其中本批续识 {groups[-1].pages} 页")
        if batch.isolated:
            text = f"隔离待核 {batch.isolated} 份（保留在途原件，不代表缺单，核对后只补缺件）\n" + text
        elif stats.get("unconfirmed"):
            text = f"本次未确认 {stats['unconfirmed']} 份，先核对清单\n" + text
        if feed.paused or stats.get("paused"):
            text = "入队暂停，核对存储后重开补收，勿整批重发\n" + text
        reading = "解析中 {reading_files} 份".format(**info)
        if primary and info["reading_files"]:
            first = next((p for p, v in batch.files.items() if v is None), None)
            if first:
                reading += " · 收件 "+sha256(first.name.encode()).hexdigest()[:8].upper()
        alerts = []
        if info["skipped"]:
            alerts.append(f"重复跳过 {info['skipped']} 次")
        if info["waiting_detail"]:
            alerts.append(f"等详单 {info['waiting_detail']} 页")
        if info["review"] > info["waiting_detail"]:
            alerts.append(f"商品未齐 {info['review']-info['waiting_detail']} 页")
        if info["engine_errors"]:
            alerts.append(f"本地识别异常 {info['engine_errors']} 页，请到识别设置做本机自测")
        if alerts:
            text += "\n" + " · ".join(alerts)
        if home.receipt.text() != text:
            home.receipt.setText(text)
            area.fit()
        detail = ""
        if stats:
            detail = ("\n本次 TCP 连接 {accepted} · 已保存 {saved} · 接收中 {in_flight} · 空连接 {empty}"
                      "\n连接重置 {reset} · 超时 {timeout} · 未确认 {unconfirmed} · 已保存最大序号 {last_saved}"
                      "\n连接重置和超时按连接计，完整原件仍会保存。").format(**stats)
        home.receipt.setToolTip(text+f"\n{performance}\n{reading}，重复跳过 {batch.skips} 次，商品未齐 {info['review']} 页（含等详单）。"
                                "收件编号只用于区分原件，不是运单号。" + detail)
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
