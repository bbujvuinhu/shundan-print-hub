"""The assistant's fixed local operations and its two bounded worker lanes."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
import sqlite3
import threading
import time
from typing import Callable, Sequence

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from .document_cloud import ApprovedEvidence, BailianReader, DocumentCloudError, DocumentSettings, EvidenceReader, ReadBudget
from .document_source import LocalBook, LocalDocumentError, LocalRead, Original, load_bytes
from .history_db import DocumentPageVersion, HistoryDB


@dataclass(frozen=True)
class DocumentResult:
    key: str
    original: Original | None
    local: LocalRead
    state: str
    source_label: str
    checked: str = ""
    reading: str = ""
    method: str = ""
    note: str = ""
    page: DocumentPageVersion | None = None
    version_applied: str = ""
    admitted_read: bool = False
    conversation_id: str = ""

    @property
    def read(self) -> bool:
        return bool(self.reading) if self.page or self.method == "云端" else bool(self.local.text.strip() or self.reading)


def classify_tracking(local: LocalRead, checked: str) -> str:
    if local.conflict or local.tracking and checked and local.tracking != checked:
        return "conflict"
    if not local.tracking:
        return "empty"
    if checked:
        return "match"
    return "read" if local.strong else "review"


class _Worker(QRunnable):
    def __init__(self, work: Callable[[], None]) -> None:
        super().__init__()
        self.work = work

    def run(self) -> None:
        self.work()


@dataclass
class _Run:
    name: str
    settings: DocumentSettings
    total: int
    owner: str = ""
    stop: threading.Event = field(default_factory=threading.Event)
    counts: Counter = field(default_factory=Counter)
    last_report: float = field(default_factory=time.monotonic)
    outcomes: list[DocumentResult] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.budget = ReadBudget(self.settings, self.stop)


class DocumentAssistant(QObject):
    result_batch = Signal(object)
    preview_ready = Signal(object, object, str)  # DocumentResult, PIL image or None, error
    progress = Signal(str, int, int, str)
    finished = Signal(str, object)

    def __init__(self, db: HistoryDB, parent: QObject | None = None, *, reader: EvidenceReader | None = None) -> None:
        super().__init__(parent)
        self.db = db
        self.reader = reader or BailianReader()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._lock = threading.Lock()
        self._active: dict[str, _Run] = {}
        self._claimed: set[tuple[str, str]] = set()

    @property
    def busy(self) -> bool:
        with self._lock:
            return bool(self._active)

    def _launch(self, lane: str, run: _Run, work: Callable[[_Run], None]) -> bool:
        with self._lock:
            if lane in self._active:
                return False
            if not self._active:
                self._claimed.clear()
            self._active[lane] = run

        def execute() -> None:
            try:
                work(run)
            except DocumentCloudError:
                if not run.stop.is_set():
                    run.counts["timed_out"] += 1
            except Exception:
                run.counts["errors"] += 1
            finally:
                self._flush(run)
                with self._lock:
                    self._active.pop(lane, None)
                result = {**run.counts, "total": run.total, "calls": run.budget.attempts, "cancelled": run.stop.is_set()}
                if run.owner:
                    result["conversation"] = run.owner
                self.finished.emit(run.name, result)

        self._pool.start(_Worker(execute), 1 if lane == "quick" else 0)
        return True

    def _flush(self, run: _Run) -> None:
        if run.outcomes:
            self.result_batch.emit(tuple(run.outcomes))
            run.outcomes.clear()
        self.progress.emit(run.name, run.counts["done"], run.total, run.owner)
        run.last_report = time.monotonic()

    def _record(self, run: _Run, result: DocumentResult) -> None:
        run.counts["done"] += 1
        run.counts["read" if result.read else "empty"] += 1
        run.counts["conflicts"] += result.state == "conflict"
        run.counts["review"] += result.state in {"empty", "conflict", "review", "stale", "error"}
        run.counts["stale"] += result.state == "stale"
        run.counts["errors"] += result.state == "error"
        run.counts["written"] += bool(result.version_applied)
        run.outcomes.append(replace(result, conversation_id=run.owner) if run.owner else result)
        if len(run.outcomes) >= 24 or time.monotonic() - run.last_report >= .07:
            self._flush(run)

    def _yield_to_quick_scan(self, context: _Run) -> None:
        while True:
            with self._lock:
                quick = self._active.get("quick")
                if quick is None or quick.name != "单张快补":
                    return
            context.stop.wait(min(.04, context.budget.seconds()))

    def scan(self, pages: Sequence[DocumentPageVersion], settings: DocumentSettings, *,
             quick: bool = False, owner: str = "") -> bool:
        targets = tuple(dict.fromkeys(pages))
        if not targets or quick and len(targets) != 1:
            return False
        run = _Run("单张快补" if quick else "识别未打印面单", settings, len(targets), owner)

        def scan_pages(context: _Run) -> None:
            book = None
            try:
                for page in targets:
                    context.budget.seconds()
                    if not quick:
                        self._yield_to_quick_scan(context)
                    key = (page.page_id, page.field_version)
                    with self._lock:
                        duplicate = key in self._claimed
                        self._claimed.add(key)
                    if duplicate:
                        context.counts["deduped"] += 1
                        context.counts["done"] += 1
                        continue
                    path = Path(page.source_path)
                    result_key = "page:" + page.page_id
                    original = Original(path, page.file_hash, page.page_index)
                    label = f"{path.name} · 第 {page.page_index} 页"
                    result = DocumentResult(result_key, original, LocalRead(), "review", label,
                                            checked=page.tracking_no, page=page)
                    try:
                        if not self.db.document_page_matches(page):
                            self._record(context, replace(result, state="stale", note="字段或打印状态已变化"))
                            continue
                        if book is None or book.path != path:
                            if book is not None:
                                book.close()
                                book = None
                            book = LocalBook(path)
                        if book.digest != page.file_hash:
                            self._record(context, replace(result, state="stale", note="原件已变更"))
                            continue
                        local = book.read(page.page_index, tracking_only=True)
                        context.budget.seconds()
                        state = classify_tracking(local, page.tracking_no)
                        result = replace(result, local=local, state=state, reading=local.tracking,
                                         method=local.method, note=local.issue)
                        # The original may have changed while OCR was running. Read it
                        # again before accepting any result for the queued identity.
                        observed = sha256(load_bytes(path)).hexdigest()
                        if observed != page.file_hash:
                            result = replace(result, state="stale", note="原件已变更")
                        elif local.strong or local.conflict:
                            action, version = self.db.apply_document_tracking(
                                page, observed, local.tracking if local.strong else "", conflict=state == "conflict",
                                cancelled=lambda: context.stop.is_set() or time.monotonic() >= context.budget.deadline,
                            )
                            if action == "stale":
                                result = replace(result, state="stale", note="字段或打印状态已变化")
                            elif action == "manual" and not page.tracking_no and local.tracking:
                                result = replace(result, state="review", note="保留人工核定的空值")
                            elif version:
                                accepted = local.tracking if state == "read" else page.tracking_no
                                updated_page = replace(page, field_version=version, tracking_no=accepted)
                                result = replace(result, checked=accepted, page=updated_page, version_applied=version)
                        elif not self.db.document_page_matches(page):
                            result = replace(result, state="stale", note="字段或打印状态已变化")
                        self._record(context, result)
                    except LocalDocumentError as error:
                        self._record(context, replace(result, state="empty", note=str(error)))
                    except InterruptedError:
                        break
                    except DocumentCloudError:
                        raise
                    except (OSError, sqlite3.Error, ValueError, RuntimeError, IndexError, SyntaxError):
                        self._record(context, replace(result, state="error", note="该页处理失败，未写入"))
            finally:
                if book is not None:
                    book.close()

        return self._launch("quick" if quick else "batch", run, scan_pages)

    def import_files(self, paths: Sequence[Path], settings: DocumentSettings, *, owner: str = "") -> bool:
        originals = tuple(dict.fromkeys(Path(path) for path in paths))
        if not originals:
            return False
        run = _Run("导入文档", settings, 0, owner)

        def read_files(context: _Run) -> None:
            seen = set()
            for path in originals:
                context.budget.seconds()
                try:
                    with LocalBook(path) as book:
                        if book.digest in seen:
                            context.counts["deduped"] += 1
                            continue
                        seen.add(book.digest)
                        context.total += book.count
                        for index in range(1, book.count + 1):
                            context.budget.seconds()
                            self._yield_to_quick_scan(context)
                            original = book.original(index)
                            label = f"{path.name} · 第 {index} 页"
                            key = f"file:{book.digest}:{index}"
                            try:
                                local = book.read(index)
                                state = "conflict" if local.conflict else (
                                    "review" if local.method == "本地 OCR" and local.text else
                                    "read" if local.text.strip() or local.tracking else "empty"
                                )
                                self._record(context, DocumentResult(key, original, local, state, label,
                                                                    reading=local.tracking, method=local.method,
                                                                    note=local.issue))
                            except (ValueError, OSError, RuntimeError, IndexError, SyntaxError):
                                self._record(context, DocumentResult(key, original, LocalRead(), "error", label,
                                                                    note="原件的该页无法读取"))
                except LocalDocumentError as error:
                    context.total += 1
                    key = "error:" + sha256(str(path).encode("utf-8", errors="replace")).hexdigest()
                    self._record(context, DocumentResult(key, None, LocalRead(), "error", path.name, note=str(error)))

        return self._launch("batch", run, read_files)

    @staticmethod
    def _original_matches(original: Original) -> bool:
        return sha256(load_bytes(original.path)).hexdigest() == original.digest

    def preview(self, result: DocumentResult, settings: DocumentSettings) -> bool:
        if result.original is None:
            return False
        run = _Run("本地预览", settings, 1, result.conversation_id)

        def render(context: _Run) -> None:
            original = result.original
            try:
                with LocalBook(original.path) as book:
                    if book.digest != original.digest:
                        raise LocalDocumentError("原件已变更，请重新识别")
                    image = book.preview(original.index)
                context.budget.seconds()
                self.preview_ready.emit(result, image, "" if image is not None else "该页没有可审查的图像预览")
            except DocumentCloudError:
                if not context.stop.is_set():
                    self.preview_ready.emit(result, None, "预览超时")
            except (LocalDocumentError, OSError, ValueError, RuntimeError):
                self.preview_ready.emit(result, None, "原件已变更或无法生成预览")

        return self._launch("quick", run, render)

    def read_approved(self, requests: Sequence[tuple[DocumentResult, ApprovedEvidence]],
                      settings: DocumentSettings, *, quick: bool = False, owner: str = "") -> bool:
        unique = {result.key: (result, evidence) for result, evidence in requests if result.original is not None}
        if not unique or quick and len(unique) != 1:
            return False
        run = _Run("读取已审查区域", settings, len(unique), owner)

        def read_regions(context: _Run) -> None:
            readings: dict[tuple[str, bytes | str], str] = {}
            for result, evidence in unique.values():
                context.budget.seconds()
                result = replace(result, version_applied="", admitted_read=False)
                try:
                    if not self._original_matches(result.original) or (
                            result.page and not self.db.document_page_matches(result.page)):
                        self._record(context, replace(result, state="stale", note="原件、字段或打印状态已变化"))
                        continue
                    key = evidence.kind, evidence.payload
                    if key not in readings:
                        readings[key] = self.reader.read(evidence, settings, context.budget)
                    else:
                        context.counts["deduped"] += 1
                    value = readings[key]
                    context.budget.seconds()
                    observed_hash = sha256(load_bytes(result.original.path)).hexdigest()
                    if observed_hash != result.original.digest or (
                            result.page and not self.db.document_page_matches(result.page)):
                        self._record(context, replace(result, state="stale", note="结果已过期，未写入"))
                        continue
                    conflict = result.local.conflict or bool(value and (
                        result.checked and result.checked != value or result.local.tracking and result.local.tracking != value
                    ))
                    state = "conflict" if conflict else "empty" if not value else "match" if result.checked else "review"
                    note = "单号证据不一致" if conflict else "" if state == "match" else "请核对原件"
                    updated = replace(result, reading=value, state=state, method="云端", note=note,
                                      version_applied="", admitted_read=True)
                    if result.page and (conflict or value and value == result.local.tracking):
                        action, version = self.db.apply_document_tracking(
                            result.page, observed_hash, value, conflict=conflict,
                            cancelled=lambda: context.stop.is_set() or time.monotonic() >= context.budget.deadline,
                        )
                        if action == "stale":
                            updated = replace(updated, state="stale", note="结果已过期，未写入", admitted_read=False)
                        elif version:
                            accepted = value if not conflict else result.checked
                            updated = replace(updated, state="read" if not conflict else state, checked=accepted,
                                              page=replace(result.page, field_version=version, tracking_no=accepted),
                                              version_applied=version, note=note if conflict else "两份独立读数相符")
                    self._record(context, updated)
                except DocumentCloudError as error:
                    context.budget.seconds()
                    self._record(context, replace(result, state="review", note=str(error), version_applied=""))
                except InterruptedError:
                    break
                except (LocalDocumentError, OSError, sqlite3.Error, ValueError, RuntimeError):
                    self._record(context, replace(result, state="stale", note="证据已无法验证", version_applied=""))

        return self._launch("quick" if quick else "batch", run, read_regions)

    def cancel(self, owner: str | None = None) -> None:
        with self._lock:
            for run in self._active.values():
                if owner is None or run.owner == owner:
                    run.stop.set()

    def wait(self, timeout_ms: int = 2000) -> bool:
        return self._pool.waitForDone(timeout_ms)
