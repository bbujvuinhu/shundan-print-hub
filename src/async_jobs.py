"""全异步后台任务调度层（基于 PySide6 QThreadPool + QRunnable + Signal）。

统一承接所有耗时 I/O 与渲染操作，彻底杜绝阻塞主 UI 线程：
- submit_import: 批量文件解析与单事务 WAL 入库（带进度回调）
- submit_reprocess: 单页补识别（按 page_id 原地回报）
- submit_print: 后台锁定顺序提交批次（绝不冻主线程）
- submit_export_xlsx: 后台按屏幕顺序导出严格文本 .xlsx
- submit_preview: 后台拉取常驻 WPF 预览 PNG（带单调 generation 丢弃过时响应）
- submit_printer_task: 后台枚举打印机与虚拟打印机设备状态检查/安装/收割
"""

from __future__ import annotations

from . import runtime

import hashlib
import threading
import time
import uuid
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from .batch_printer import execute_batch_print
from .excel_export import export_screen_order_xlsx
from .history_db import HistoryDB, check_record_duplicate_detail, compute_file_sha256
from .image_xps import enrich_xps_page_with_roi_ocr, ImageResources
from .mdparse import (
    collect_input_files,
    extract_page_glyphs_and_size,
    load_xps_pages_with_parts,
    parse_file,
    read_file_shared,
)
from .models import WaybillRecord, apply_safety_review_policy, ensure_record_page_id
from .ocr_engine import shutdown_default_ocr_manager
from .preview_worker import (
    PersistentWpfPreviewWorker,
    PreviewRenderResult,
    get_default_preview_worker,
)
from .print_settings import PrinterPrintSettings
from .reprocess import reprocess_page


class CancellationToken:
    """轻量线程安全取消令牌。"""

    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancel(self) -> None:
        self._ev.set()

    @property
    def is_cancelled(self) -> bool:
        return self._ev.is_set()


class _ManagedRunnable(QRunnable):
    """托管 QRunnable：统一异常捕获、取消检查与生命周期回收，避免 PySide6/Shiboken 悬空崩溃。"""

    def __init__(
        self,
        manager: "AsyncJobManager",
        job_id: str,
        kind: str,
        fn: Callable[[], Any],
        token: CancellationToken,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        extra_done_emitter: Callable[[Any], None] | None = None,
        check_stale: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self._manager = manager
        self.job_id = job_id
        self.kind = kind
        self._fn = fn
        self._token = token
        self._on_done = on_done
        self._on_error = on_error
        self._extra_done_emitter = extra_done_emitter
        self._check_stale = check_stale

    def run(self) -> None:
        try:
            if self._token.is_cancelled or (self._check_stale is not None and self._check_stale()):
                if self.kind == "preview":
                    self._manager._record_stale_preview_drop()
                return

            self._manager.job_started.emit(self.job_id, self.kind)
            result = self._fn()

            if self._token.is_cancelled or (self._check_stale is not None and self._check_stale()):
                if self.kind == "preview":
                    self._manager._record_stale_preview_drop()
                return

            if self._extra_done_emitter is not None:
                self._extra_done_emitter(result)
            self._manager.job_finished.emit(self.job_id, self.kind, result)
            if self._on_done is not None:
                try:
                    self._on_done(result)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            if not self._token.is_cancelled:
                self._manager.job_failed.emit(self.job_id, self.kind, err_msg)
                if self._on_error is not None:
                    try:
                        self._on_error(err_msg)
                    except Exception:
                        pass
        finally:
            self._manager._release_runnable(self.job_id, self)
            if self._token.is_cancelled and self.kind == "ocr_backfill":
                self._manager.ocr_backfill_finished.emit(self.job_id, {"cancelled":True})


class AsyncJobManager(QObject):
    """统一非阻塞后台任务调度器。"""

    job_started = Signal(str, str)  # (job_id, kind)
    job_progress = Signal(str, int, int, str)  # (job_id, current, total, message)
    job_finished = Signal(str, str, object)  # (job_id, kind, result)
    job_failed = Signal(str, str, str)  # (job_id, kind, error_message)

    import_finished = Signal(str, object)  # (job_id, import_summary_dict)
    reprocess_finished = Signal(str, str, object)  # (job_id, page_id, WaybillRecord)
    ocr_backfill_page_ready = Signal(str, str, object)  # (job_id, page_id, WaybillRecord)
    ocr_backfill_finished = Signal(str, object)  # (job_id, backfill_summary_dict)
    print_finished = Signal(str, object)  # (job_id, print_result_dict)
    export_finished = Signal(str, object)  # (job_id, export_result_dict)
    preview_ready = Signal(str, int, object)  # (page_id_or_key, generation, PreviewRenderResult)
    printer_task_finished = Signal(str, str, object)  # (job_id, action, result)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_threads: int = 4,
        preview_worker: PersistentWpfPreviewWorker | None = None,
    ) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, int(max_threads)))
        # A single ordered writer drives a bounded pool of separate OCR executables.
        from .ocr_schedule import Pool
        from collections import deque
        self.scanner = Pool()
        self.headers = deque()
        self.failed_pages = set()
        self._ocr_pool = QThreadPool(self)
        self._ocr_pool.setMaxThreadCount(1)

        self._lock = threading.RLock()
        self._active_runnables: dict[str, _ManagedRunnable] = {}
        self._tokens: dict[str, CancellationToken] = {}
        self._priority_page = ""
        self._ocr_resume = threading.Event()
        self._ocr_resume.set()
        self._ocr_jobs: dict[str, set[str]] = {}
        self._preview_generation: int = 0
        self._stale_preview_dropped: int = 0
        self._preview_worker = preview_worker
        self._owns_preview_worker = False

    @property
    def busy(self) -> bool:
        with self._lock:
            return bool(self._active_runnables)

    @property
    def preview_generation(self) -> int:
        with self._lock:
            return self._preview_generation

    @property
    def stale_preview_dropped(self) -> int:
        with self._lock:
            return self._stale_preview_dropped

    def _record_stale_preview_drop(self) -> None:
        with self._lock:
            self._stale_preview_dropped += 1

    def _next_job_id(self, prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:10]}"

    def _start_runnable(
        self,
        job_id: str,
        kind: str,
        fn: Callable[[], Any],
        *,
        token: CancellationToken | None = None,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        extra_done_emitter: Callable[[Any], None] | None = None,
        check_stale: Callable[[], bool] | None = None,
    ) -> str:
        tok = token or CancellationToken()
        runnable = _ManagedRunnable(
            self,
            job_id=job_id,
            kind=kind,
            fn=fn,
            token=tok,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=extra_done_emitter,
            check_stale=check_stale,
        )
        with self._lock:
            self._active_runnables[job_id] = runnable
            self._tokens[job_id] = tok
        (self._ocr_pool if kind == "ocr_backfill" else self._pool).start(runnable)
        return job_id

    def _release_runnable(self, job_id: str, runnable: _ManagedRunnable) -> None:
        with self._lock:
            if self._active_runnables.get(job_id) is runnable:
                self._active_runnables.pop(job_id, None)
            self._tokens.pop(job_id, None)
            if self._ocr_jobs.pop(job_id, None) is not None and self.headers:
                self.headers = type(self.headers)(row for row in self.headers if row[0] != job_id)
            if not self._ocr_jobs:
                self._ocr_resume.set()

    def submit_dispatch(self, fn):
        """复用同一个受控线程池，结果由 job_finished 送回主线程。"""
        return self._start_runnable(self._next_job_id("desk"), "dispatch", fn)

    def prioritize_page(self, page_id: str) -> None:
        with self._lock:
            self._priority_page = page_id

    def pause_recognition(self, paused):
        with self._lock:
            if not self._ocr_jobs:
                self._ocr_resume.set()
                return False
            if paused:
                self._ocr_resume.clear()
            else:
                self._ocr_resume.set()
            return True

    def recognition_paused(self):
        return not self._ocr_resume.is_set()

    def cancel_recognition(self) -> None:
        self._ocr_resume.set()
        with self._lock:
            for job_id in list(self._ocr_jobs):
                self.cancel_job(job_id)

    def pending_recognition(self):
        with self._lock:
            return set().union(*self._ocr_jobs.values())

    def recognition_depth(self) -> int:
        with self._lock:
            return sum(map(len, self._ocr_jobs.values()))

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            tok = self._tokens.get(job_id)
            if tok is None:
                return False
            tok.cancel()
            return True

    def cancel_all(self) -> None:
        with self._lock:
            for tok in self._tokens.values():
                tok.cancel()
            self._preview_generation += 1
            self._ocr_resume.set()

    def wait_for_done(self, timeout_ms: int = 10000) -> bool:
        start = time.monotonic()
        if not self._ocr_pool.waitForDone(int(timeout_ms)):
            return False
        left = max(0, int(timeout_ms - (time.monotonic()-start)*1000)) if timeout_ms >= 0 else -1
        return bool(self._pool.waitForDone(left))

    def shutdown(self, *, wait_ms: int = 5000, shutdown_preview: bool = False, shutdown_ocr: bool = True) -> None:
        self.cancel_all()
        if self.wait_for_done(wait_ms):
            self.scanner.close()
        if shutdown_preview and self._preview_worker is not None:
            self._preview_worker.shutdown()
        if shutdown_ocr and shutdown_preview:
            try:
                shutdown_default_ocr_manager()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 1. 批量文件导入解析与单事务 WAL 入库
    # ------------------------------------------------------------------
    def submit_import(
        self,
        paths: Sequence[str | Path],
        *,
        history_db: HistoryDB | None = None,
        existing_records: Sequence[WaybillRecord] = (),
        active_session_hashes: set[str] | None = None,
        enable_ocr: bool = False,
        defer_ocr: bool = False,
        source_job: str = "",
        capture_channel: str = "手动导入",
        checkpoint=None,
        reconcile=None,
        arrivals=(),
        inbox=None,
        on_progress: Callable[[int, int, str], None] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        job_id = self._next_job_id("imp")
        token = CancellationToken()
        path_snapshot = [Path(p) for p in paths]
        existing_snapshot = list(existing_records)
        session_hashes_snapshot = set(active_session_hashes) if active_session_hashes is not None else set()

        def _work() -> dict[str, Any]:
            from .incoming import freeze, remember
            files = [a.path for a in arrivals] if arrivals else collect_input_files(path_snapshot)
            retry, receipts, receipt_pages = [], [], {}
            from . import vault
            protected_count = 0
            archived = 0
            kept_history = 0
            total = len(files)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            parsed_records: list[WaybillRecord] = []
            loaded_files: list[str] = []
            skipped_files: list[str] = []
            reloaded_printed_files: list[str] = []
            errors: list[str] = []
            files_to_register: list[tuple[str, str, str, str]] = []

            for idx, fpath in enumerate(files, start=1):
                if token.is_cancelled:
                    break
                msg = f"正在解析 ({idx}/{total}): {fpath.name}"
                if checkpoint is not None:
                    checkpoint(idx-1,total,msg)
                self.job_progress.emit(job_id, idx, total, msg)
                if on_progress is not None:
                    try:
                        on_progress(idx, total, msg)
                    except Exception:
                        pass

                event = arrivals[idx - 1] if arrivals else None
                try:
                    if event:
                        fpath, fhash, receipt = freeze(fpath, inbox)
                        if history_db.get_source_file_by_hash(fhash) or fhash in session_hashes_snapshot:
                            receipts.append(receipt)
                            skipped_files.append(str(event.path))
                            archived += int(history_db.check_source_file_load_status(fhash).already_printed)
                            continue
                    else:
                        vault.check_import_file(fpath)
                        if vault.active:
                            data = vault.read(fpath)
                            vault.check_import(data)
                            fpath, fhash = vault.active.archive(data, fpath.suffix)
                            del data
                        else:
                            fhash = compute_file_sha256(fpath)
                except vault.ProtectedOriginal:
                    if not protected_count:
                        errors.insert(0, vault.PROTECTED_IMPORT)
                    protected_count += 1
                    continue
                except (ValueError, OSError, RuntimeError) as exc:
                    if event and event.retry < 5:
                        # Commit only the valid prefix. Requeue the untouched tail
                        # behind the retry, ahead of arrivals seen during parsing.
                        retry.append(event.later())
                        retry.extend(arrivals[idx:])
                        break
                    errors.append(f"{fpath.name}: {exc}")
                    continue

                is_reloaded_printed = False
                if history_db is not None:
                    decision = history_db.check_source_file_load_status(
                        fhash, active_session_hashes=session_hashes_snapshot
                    )
                    if decision.action == "skip_active":
                        skipped_files.append(str(fpath))
                        continue
                    if decision.action == "reload_printed":
                        is_reloaded_printed = True
                        reloaded_printed_files.append(str(fpath))

                try:
                    recs = parse_file(
                        fpath,
                        source_job=event.job if event else source_job,
                        enable_ocr=enable_ocr,
                        defer_ocr=defer_ocr,
                    )
                    if event:
                        if not recs or any(r.file_sha256 != fhash or not r.page_id or
                              (fpath.suffix in (".xps", ".oxps") and r.source_format=="RAW") for r in recs):
                            raise ValueError("面单不完整或格式不符")
                        receipts.append(receipt)
                        receipt_pages[event.path] = [r.page_id for r in recs]
                except vault.ProtectedOriginal:
                    if not protected_count:
                        errors.insert(0, vault.PROTECTED_IMPORT)
                    protected_count += 1
                    continue
                except Exception as exc:
                    if not event:
                        raise
                    errors.append(f"{event.path.name}: {exc}")
                    continue
                for r in recs:
                    r.received_at = now_str
                    if is_reloaded_printed:
                        r.is_archived_reloaded = True
                parsed_records.extend(recs)
                loaded_files.append(str(fpath))
                session_hashes_snapshot.add(fhash)
                src_type = "raw" if recs and (recs[0].source_format or "").upper() == "RAW" else "xps"
                files_to_register.append((fhash, fpath.name, str(fpath.resolve()), src_type))

            if token.is_cancelled:
                return {
                    "cancelled": True,
                    "records": [],
                    "loaded_files": loaded_files,
                    "skipped_files": skipped_files,
                    "reloaded_printed_files": reloaded_printed_files,
                    "errors": errors,
                }

            if checkpoint is not None:
                checkpoint(total,total,"校验面单与装箱明细")
            # 自动收单、手工导入可并发解析。合入时再按页身份、队尾和最新批次做一次原子判断。
            from contextlib import nullcontext
            dispatch_changes = None
            linked = set()
            with (history_db.batch_transaction() if history_db is not None else nullcontext()) as con:
                tail = len(existing_snapshot)
                if con is not None:
                    if arrivals:
                        remember(con, receipts)
                        if errors:
                            history_db.add_operation_log("capture", item_count=len(errors), status="failed",
                                summary=f"收单失败 {len(errors)} 份，原件保留，重启补收", meta={"errors":errors[:8]})
                        if skipped_files:
                            history_db.add_operation_log("capture",item_count=0,status="skipped",
                                summary=f"已识别 {len(skipped_files)} 份重复回调或旧件，未重复入库")
                    conflicts = set()
                    for source_hash, _, path_s, _ in files_to_register:
                        if ((arrivals and history_db.get_source_file_by_hash(source_hash)) or
                                con.execute("SELECT 1 FROM pages WHERE file_hash=? AND is_active=1 LIMIT 1",
                                            (source_hash,)).fetchone()):
                            conflicts.add(source_hash)
                            skipped_files.append(path_s)
                    if conflicts:
                        parsed_records = [r for r in parsed_records if r.file_sha256 not in conflicts]
                        files_to_register = [f for f in files_to_register if f[0] not in conflicts]
                        loaded_files = [f[2] for f in files_to_register]
                    if not arrivals and parsed_records:
                        before = len(parsed_records)
                        parsed_records = history_db.importable_pages(parsed_records)
                        kept_history = before - len(parsed_records)
                        if kept_history:
                            admitted = {r.file_sha256 for r in parsed_records}
                            skipped_files.extend(f[2] for f in files_to_register if f[0] not in admitted)
                            files_to_register = [f for f in files_to_register if f[0] in admitted]
                            loaded_files = [f[2] for f in files_to_register]
                    count, last = con.execute("SELECT count(*),max(sort_order) FROM pages WHERE is_active=1").fetchone()
                    if count != len(existing_snapshot):
                        existing = history_db.load_active_pages()
                    else:
                        existing = existing_snapshot
                    tail = float(last or 0)
                else:
                    existing = existing_snapshot
                # 批量查重（单次批量 SQL 查询，避免 N+1）
                hist_cache = (
                    history_db.query_tracking_summaries_bulk([r.tracking_no for r in parsed_records])
                    if history_db is not None
                    else {}
                )
                running_table: list[WaybillRecord] = list(existing)
                from collections import defaultdict
                by_number = defaultdict(list)
                for old in running_table:
                    by_number[old.tracking_no.strip()].append(old)
                base_order = max((r.orig_order for r in running_table), default=0)

                for offset, rec in enumerate(parsed_records, start=1):
                    if checkpoint and offset%100==0:
                        checkpoint(offset,len(parsed_records),"核对重复面单")
                    ensure_record_page_id(rec)
                    if hasattr(rec,"_native_sheet"):
                        page=rec._native_sheet
                        del rec._native_sheet
                        if history_db and not rec.detail.get("role") and not rec.items and page.goods() and not rec.erp_product and not rec.manual_verified:
                            from .adaptive import Store
                            hit=Store(history_db).read(page,rec)
                            if hit:
                                product,number=hit
                                rec.items=[product]
                                rec.product_info=product.text
                                rec.product_issue=""
                                rec.product_source=f"本地适配 v{number}"
                    rec.orig_order = base_order + offset
                    rec.seq = tail + offset
                    is_dup, occ_n, dup_info, dup_kind = check_record_duplicate_detail(
                        rec.tracking_no,
                        existing_table_records=by_number[rec.tracking_no.strip()],
                        history_db=history_db,
                        history_cache=hist_cache,
                        piece_index=rec.piece_index,
                        piece_total=rec.piece_total,
                    )
                    rec.is_duplicate = bool(is_dup)
                    rec.duplicate_count = int(occ_n)
                    rec.duplicate_info = dup_info if is_dup else (dup_info if rec.is_multi_piece else "")
                    rec.duplicate_kind = dup_kind
                    apply_safety_review_policy(rec)
                    by_number[rec.tracking_no.strip()].append(rec)
                    running_table.append(rec)

                if history_db is not None and (files_to_register or parsed_records):
                    for fhash, fname, fpath_s, stype in files_to_register:
                        history_db.register_source_file(
                            fhash, fname, fpath_s, received_at=now_str, source_type=stype
                        )
                    if parsed_records:
                        history_db.record_received_batch(parsed_records, received_at=now_str)
                        from .detail_links import reconcile as link_details
                        linked = link_details(history_db,parsed_records)
                        if linked:
                            running_table=history_db.load_active_pages()
                            by_id={r.page_id:r for r in running_table}
                            parsed_records=[by_id[r.page_id] if r.page_id in linked else r for r in parsed_records
                                            if r.page_id in by_id]
                        ch = (capture_channel or "手动导入").strip()
                        dup_n = sum(1 for r in parsed_records if r.is_duplicate)
                        rev_n = sum(1 for r in parsed_records if r.needs_review)
                        extra = []
                        if dup_n:
                            extra.append(f"重复 {dup_n} 单")
                        if rev_n:
                            extra.append(f"待核 {rev_n} 单")
                        extra_txt = f"（{'，'.join(extra)}）" if extra else ""
                        history_db.add_operation_log(
                            "capture",
                            item_count=len(parsed_records),
                            status="captured",
                            summary=f"通道：{ch} · 捕捉入库 {len(parsed_records)} 单（{len(loaded_files)} 个文件）{extra_txt}",
                            meta={
                                "channel": ch,
                                "file_count": len(loaded_files),
                                "duplicate_count": dup_n,
                                "needs_review_count": rev_n,
                            },
                            created_at=now_str,
                        )
                        if reconcile is not None:
                            dispatch_changes = reconcile(running_table)

            ad_summary=""
            if not checkpoint and history_db is not None and parsed_records:
                with history_db.batch_transaction() as con:
                    enabled=con.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_setting'").fetchone() and con.execute(
                        "SELECT 1 FROM dispatch_setting WHERE kind='ad_template' LIMIT 1").fetchone()
                if enabled:
                    from .dispatch import ShippingDesk
                    from .label_output import apply_scope
                    try:
                        n,keep,why=apply_scope(ShippingDesk(history_db),parsed_records,lambda *_:None)
                        ad_summary=f"模板去广告 {n} 张，保留 {keep} 张。{why}"
                    except Exception as e:
                        ad_summary=f"未能应用模板，保留原输出。{e}"
            ocr_pending = [r for r in parsed_records if getattr(r, "_needs_ocr_backfill", False)]
            return {
                "cancelled": False,
                "records": parsed_records,
                "ocr_pending_records": ocr_pending,
                "protected_count": protected_count,
                "linked": linked,
                "dispatch_changes": dispatch_changes,
                "ad_summary": ad_summary,
                "retry": retry,
                "archived": archived,
                "kept_history": kept_history,
                "live": bool(arrivals),
                "receipt_pages": receipt_pages,
                "checkpoint": checkpoint,
                "loaded_files": loaded_files,
                "skipped_files": skipped_files,
                "reloaded_printed_files": reloaded_printed_files,
                "errors": errors,
            }

        return self._start_runnable(
            job_id,
            "import",
            _work,
            token=token,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.import_finished.emit(job_id, res),
        )

    # ------------------------------------------------------------------
    # 2. 单页补识别（按 page_id 原地回报）
    # ------------------------------------------------------------------
    def submit_reprocess(
        self,
        record: WaybillRecord,
        *,
        history_db: HistoryDB | None = None,
        existing_records: Sequence[WaybillRecord] = (),
        enable_ocr: bool = False,
        rules=None,
        preserve_selection: bool = False,
        on_done: Callable[[WaybillRecord], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        job_id = self._next_job_id("reproc")
        pid = ensure_record_page_id(record)
        private_record = deepcopy(record)
        existing_snapshot = list(existing_records)
        before = history_db.get_page(pid) if history_db is not None else None

        def _work() -> WaybillRecord:
            return reprocess_page(
                private_record,
                history_db=history_db,
                existing_records=existing_snapshot,
                enable_ocr=enable_ocr,
                rules=rules,
                preserve_selection=preserve_selection,
                expected_field_version=before["field_version"] if before else None,
            )

        return self._start_runnable(
            job_id,
            "reprocess",
            _work,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.reprocess_finished.emit(job_id, pid, res),
        )

    # ------------------------------------------------------------------
    # 2b. 后台异步局部 ROI OCR 回填流水线（零阻塞主线程，按 page_id 原地无闪烁更新）
    # ------------------------------------------------------------------
    def _read_headers(self):
        """Prioritize every admitted group, then allow at least one wave of goods."""
        with self._lock:
            groups = list(self.headers)
            self.headers.clear()

        if not groups:
            return

        def stopped():
            while not self._ocr_resume.wait(.1):
                if all(group[1].is_cancelled for group in groups):
                    return True
            return False

        def inputs():
            for job, token, db, ids, rules in groups:
                for pid in ids:
                    if token.is_cancelled or stopped():
                        break
                    v = db.pending_document_page(pid)
                    if not v or v.tracking_no:
                        continue
                    r = db.document_updated_record(pid, v.field_version)
                    if (r and not r.manual_verified and not r.detail.get("pages")
                            and r.print_status == "待打印" and r.product_issue == "待补识别"):
                        yield job, token, db, rules, v, r

        def header(item):
            job, token, db, rules, v, r = item
            if token.is_cancelled:
                return
            try:
                data = read_file_shared(v.source_path)
                if hashlib.sha256(data).hexdigest() != v.file_hash:
                    return
                part, xml = next((part, xml) for i,part,xml in load_xps_pages_with_parts(data)
                                 if i == v.page_index)
                glyphs, width, height = extract_page_glyphs_and_size(xml)
                enrich_xps_page_with_roi_ocr(data, part, xml, r, glyphs=glyphs, page_width=width,
                    page_height=height, file_sha256=v.file_hash, resources=ImageResources(data),
                    enable_ocr=True, rules=rules, header_only=True)
                if r.tracking_no:
                    return item
            except Exception:
                # Leave the page pending. The complete pass still has all fallbacks.
                return

        # A wave can span multiple one-page jobs. Keep cancellation, rules and
        # the write transaction tied to the originating page even across jobs.
        for value in self.scanner.ordered(header, inputs(), stopped):
            if not value:
                continue
            job, token, db, rules, v, r = value
            if token.is_cancelled:
                continue
            try:
                digest = compute_file_sha256(v.source_path)
                state, revision = db.apply_document_tracking(v, digest, r.tracking_no, conflict=False,
                                       cancelled=lambda:token.is_cancelled, header=r)
                if state == "committed":
                    current = db.document_updated_record(v.page_id, revision)
                    if current:
                        current._committed_field_version = revision
                        self.ocr_backfill_page_ready.emit(job, v.page_id, current)
            except (InterruptedError, OSError, ValueError):
                continue

    def submit_ocr_backfill(
        self,
        records: Sequence[WaybillRecord],
        *,
        history_db: HistoryDB | None = None,
        existing_records: Sequence[WaybillRecord] = (),
        rules=None,
        gateway=None,
        automatic=False,
        checkpoint=None,
        on_page_ready: Callable[[str, WaybillRecord], None] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        job_id = self._next_job_id("ocrbf")
        token = CancellationToken()
        # Track only identities in the queue. Copy a page when its turn arrives.
        with self._lock:
            busy = set().union(*self._ocr_jobs.values())
            pending = {ensure_record_page_id(r):r for r in records
                       if ensure_record_page_id(r) not in busy and not r.manual_verified
                       and r.print_status == "待打印" and not r.is_archived_reloaded
                       and r.batch_state == "pending"}
            self._ocr_jobs[job_id] = set(pending)
            self.failed_pages.difference_update(pending)
            if automatic and history_db:
                unknown = [p for p,r in pending.items() if not r.tracking_no and r.source_format == "XPS"]
                if unknown:
                    self.headers.append((job_id, token, history_db, unknown, rules))
        # Existing rows are only used for matching the shipment numbers.
        # Retain all peers for pages whose number will be read by OCR.
        wanted = {r.tracking_no.strip() for r in pending.values()}
        existing_snapshot = [r for r in existing_records if "" in wanted or r.tracking_no.strip() in wanted]

        def _work() -> dict[str, Any]:
            total = len(pending)
            policy = None
            suggestions = 0
            if gateway is not None and gateway.key():
                try:
                    from .goods_review import cpu_busy, route, eligible
                    from .recognition_cloud import PRICE
                    from .ocr_engine import get_default_ocr_manager
                    policy, stats = gateway.meter.status()
                    room = min(policy.pages-sum(n for k,s,n,c in stats if k=="ocr" and s!="refused"),
                               (policy.cents*10000-sum(c for k,s,n,c in stats))//PRICE["ocr"])
                    busy_cpu = cpu_busy()
                except Exception:
                    policy = None
            if automatic:
                # Start the first number without waiting for a whole document group.
                # Subsequent groups yield to incoming work, bounded even on a continuous stream.
                if not self.scanner.lanes and self.headers:
                    self._read_headers()
                deadline = time.monotonic() + .65
                while not token.is_cancelled and time.monotonic() < deadline:
                    if not self.scanner.buffered and time.monotonic()-self.scanner.last_input >= .22:
                        break
                    token._ev.wait(.04)
                self._read_headers()
            db_pages = {v.page_id:v for v in history_db.pending_document_pages(list(pending))} if history_db else {}
            if automatic and history_db:
                # Include numbers that arrived after this group was enqueued.
                existing_snapshot[:] = history_db.load_active_pages()
            by_tracking = {}
            for row in existing_snapshot:
                by_tracking.setdefault(row.tracking_no.strip(), []).append(row)
            updated_count = 0
            skipped_count = 0
            changed_source_count = 0
            write_failures = 0
            unread = 0

            # 导入按文件产出连续页。复用同一原件的邻页，避免持有整批 XPS 和页面 XML。
            def load_source(source_path: str):
                digest = ""
                try:
                    data = read_file_shared(source_path)
                    digest = hashlib.sha256(data).hexdigest()
                    pages = load_xps_pages_with_parts(data)
                except Exception:
                    return data if digest else b"", digest, {}, None
                return data, digest, {pn: (part, xml) for pn, part, xml in pages}, ImageResources(data)

            read_source = load_source if automatic else lru_cache(maxsize=1)(load_source)
            from .adaptive import Store
            from .page_evidence import inspect, inspect_loaded
            from .image_xps import extract_page_images_with_names
            store = Store(history_db) if history_db and pending else None
            def prepare(pid):
                rec = deepcopy(pending[pid])
                version = db_pages.get(pid)
                if history_db is not None:
                    if not version or not history_db.document_page_matches(version):
                        return
                    # Fetch current DB fields, not the stale import copy. Orders may
                    # have been reconciled while waiting behind another document.
                    original = rec
                    rec = history_db.document_updated_record(pid,version.field_version)
                    if rec is None or rec.detail.get("pages") or rec.manual_verified or rec.product_source.startswith("AI 阅读") or (rec.erp_product and (rec.province or checkpoint)):
                        return
                    rec.seq = original.seq
                    rec.raw_payload,rec.raw_init_header = original.raw_payload,original.raw_init_header
                    if rec.product_issue and any(t in rec.product_issue for t in ("冲突","分配","重复","归属")):
                        return
                return pid, rec, version

            def decode(item):
                if not item or token.is_cancelled:
                    return
                pid, rec, version = item
                src_p = (rec.source_path or "").strip()
                p_idx = int(rec.page_index or 0)
                raw_bitmap = rec.source_format == "RAW" and rec.raw_lang == "TSPL"
                if not src_p or p_idx <= 0 or ((rec.source_format or "XPS").upper() != "XPS" and not raw_bitmap):
                    return

                xps_bytes, digest, page_map, resources = read_source(src_p)
                expected_digest = (rec.file_sha256 or rec.source_hash or "").strip().lower()
                if digest and expected_digest and digest != expected_digest:
                    return "changed"

                page_entry = page_map.get(p_idx)
                if not raw_bitmap and (not xps_bytes or page_entry is None):
                    return

                direct = images = evidence = hit = rule_digest = handoff = None
                local_summary = []
                glyphs = []
                try:
                    had_issue = rec.product_issue
                    if raw_bitmap:
                        from .raw_parser import read_tspl_goods, split_tspl_labels
                        if not rec.raw_payload and xps_bytes:
                            rec.raw_payload = split_tspl_labels(xps_bytes)[p_idx-1]
                        changed = read_tspl_goods(rec,enable_ocr=True)
                    else:
                        part_name, xml_bytes = page_entry
                        glyphs, pw, ph = extract_page_glyphs_and_size(xml_bytes)
                        rec.product_issue = ""
                        images = extract_page_images_with_names(xps_bytes,part_name,xml_bytes,resources)
                        if store:
                            try:
                                direct = store.direct(rec,xps_bytes,digest,part_name,xml_bytes,images,glyphs,pw,ph)
                            except Exception:
                                # Any unsupported layout/decoder still takes the complete path.
                                direct = None
                        if direct:
                            evidence, hit, rule_digest = direct
                            changed = False
                        else:
                            changed = enrich_xps_page_with_roi_ocr(
                                xps_bytes, part_name, xml_bytes, rec, glyphs=glyphs,
                                page_width=pw, page_height=ph, file_sha256=digest,
                                resources=resources, image_parts=images, enable_ocr=True, rules=rules,
                                local_summary=local_summary if automatic and not policy else None)
                except Exception:
                    rec.product_issue = "补识别失败，请重试"
                    changed = False
                # The adaptive store cannot use a layout without a platform and merchant.
                # For complex vector pages defer a redundant full-map pass to explicit inspection.
                skip_map=(not raw_bitmap and images is not None and len(images)>1
                          and not (rec.shop_name and rec.shop_platform) and not policy
                          and xml_bytes.count(b"Path")>80 and not direct)
                if not skip_map and not rec.items and history_db and not rec.erp_product and not rec.manual_verified and not any(
                        mark in rec.product_issue for mark in ("冲突","重复","分配","归属","不一致")):
                    try:
                        if not direct:
                            if (automatic and not raw_bitmap and images and len(images)==1
                                    and not glyphs and rec.tracking_no and not policy):
                                from .ocr_engine import FullPageRead
                                handoff = FullPageRead(rec, token)
                            evidence = (inspect(rec) if raw_bitmap or images is None else
                                inspect_loaded(rec,xps_bytes,digest,part_name,xml_bytes,images,handoff=handoff))
                            with history_db.batch_transaction():
                                policy_now = store.active(evidence.shape)
                                if policy_now:
                                    handoff = None
                                    hit = store.read(evidence,rec,feedback=False)
                                    if hit:
                                        rule_digest = policy_now["digest"]
                        if hit:
                            product,number=hit
                            rec.items=[product]
                            rec.product_info=product.text
                            rec.product_issue=""
                            rec.product_source=f"本地适配 v{number}"
                            changed=True
                        elif evidence.goods() and any(x.score<.92 for x in evidence.goods()):
                            rec.product_issue="商品低置信，需核对原件"
                    except Exception:
                        # Local evidence is optional. Keep the original diagnosis on decoder failures.
                        handoff = None
                from .mdparse import DETAIL_NOTICE, has_detail_notice
                if not rec.items and not rec.erp_product and (
                        getattr(evidence, "separate_detail", False) or has_detail_notice(g.text for g in glyphs)):
                    rec.product_issue = DETAIL_NOTICE
                if not raw_bitmap and images is not None:
                    from .detail_sheet import read as read_detail
                    if (handoff and (not handoff.saved or rec.items or evidence.note
                            or evidence.separate_detail or evidence.uncertain_total or rec.product_issue==DETAIL_NOTICE)):
                        handoff = None
                    try:
                        full = handoff.saved[1] if handoff and local_summary else None
                        if read_detail(rec,xps_bytes,part_name,xml_bytes,resources,ocr=True,images=images,
                                       handoff=handoff,verified_digest=digest if automatic else ""):
                            changed=True
                        elif full and handoff.reused and not token.is_cancelled:
                            from .label_rows import recover_summary
                            changed = recover_summary(rec,full,local_summary[0]) or changed
                    except (ValueError,OSError,TypeError,RuntimeError):
                        rec.detail={}
                if not rec.items and not rec.product_issue:
                    rec.product_issue = "商品没读清，需核原件或补入订单"
                return pid, rec, version, changed, had_issue, evidence, rule_digest, digest, p_idx

            decoding = set()
            def inputs():
                order = iter(tuple(pending))
                for idx in range(1,total+1):
                    if stopped():
                        break
                    if checkpoint:
                        checkpoint(idx-1,total,"局部识别")
                    with self._lock:
                        pid = self._priority_page
                        if automatic or pid not in pending:
                            pid = next(p for p in order if p in pending)
                    entry = prepare(pid)
                    if entry:
                        decoding.add(pid)
                    pending.pop(pid)
                    yield pid, entry

            def stopped():
                while not token.is_cancelled and not self._ocr_resume.wait(.1):
                    pass
                return token.is_cancelled

            def process(pair):
                pid, entry = pair
                try:
                    return pid, decode(entry)
                except MemoryError:
                    self.scanner.fault()
                    return pid, None

            # Manual inspections preserve their existing priority and callback contract.
            results = (self.scanner.ordered(process, inputs(), stopped, before=self._read_headers)
                       if automatic else map(process, inputs()))
            active_pid = ""
            for idx, (pid, result) in enumerate(results, 1):
                if stopped():
                    break
                with self._lock:
                    self._ocr_jobs[job_id].discard(active_pid)
                    active_pid = pid
                self.job_progress.emit(job_id,idx,total,f"本地识别 {idx} / {total} · 识别设置可停止")
                if not result or result == "changed":
                    if result == "changed" or (db_pages.get(pid) and history_db.document_page_matches(db_pages[pid]) and pid in decoding):
                        self.failed_pages.add(pid)
                    changed_source_count += int(result == "changed")
                    skipped_count += 1
                    continue
                pid, rec, version, changed, had_issue, evidence, rule_digest, digest, p_idx = result
                src_p = rec.source_path.strip()
                expected_digest = (rec.file_sha256 or rec.source_hash or "").strip().lower()
                if rec.goods_review:
                    unread += 1
                issue_changed = rec.product_issue != had_issue

                if hasattr(rec, "_needs_ocr_backfill"):
                    try:
                        delattr(rec, "_needs_ocr_backfill")
                    except Exception:
                        pass

                if changed or issue_changed:
                    # 严格保留用户勾选状态与排序位，重算重复与安全策略并写回 SQLite
                    others = [r for r in by_tracking.get(rec.tracking_no.strip(), ()) if ensure_record_page_id(r) != pid]
                    is_dup, occ_n, dup_info, dup_kind = check_record_duplicate_detail(
                        rec.tracking_no,
                        existing_table_records=others,
                        history_db=history_db,
                        piece_index=rec.piece_index,
                        piece_total=rec.piece_total,
                    )
                    rec.is_duplicate = bool(is_dup)
                    rec.duplicate_count = int(occ_n)
                    rec.duplicate_info = dup_info if is_dup else (dup_info if rec.is_multi_piece else "")
                    rec.duplicate_kind = dup_kind if is_dup else "none"
                    apply_safety_review_policy(rec, preserve_manual_selection=True)

                    if history_db is not None:
                        try:
                            if compute_file_sha256(src_p) != expected_digest:
                                self.failed_pages.add(pid)
                                changed_source_count += 1
                                skipped_count += 1
                                continue
                            with history_db.batch_transaction():
                                if token.is_cancelled or not history_db.document_page_matches(version):
                                    skipped_count += 1
                                    continue
                                existing_row = history_db.get_page(pid)
                                if existing_row["manual_overrides_json"] not in ("{}", "", "null"):
                                    skipped_count += 1
                                    continue
                                if evidence and rule_digest:
                                    active = store.active(evidence.shape)
                                    if not active or active["digest"] != rule_digest:
                                        # An operator disabled or replaced the rule during OCR.
                                        # Never commit the superseded decision.
                                        rec.items = []
                                        rec.product_info = rec.product_source = ""
                                        rec.product_issue = "适配版本已变，需重试识别"
                                        changed = False
                                        apply_safety_review_policy(rec, preserve_manual_selection=True)
                                    else:
                                        store.feedback(evidence.shape)
                                elif (evidence and not rec.items and rec.tracking_no and not
                                      (rec.is_multi_piece or rec.is_duplicate or rec.manual_verified or rec.erp_product)):
                                    # One final miss at most, after the page and field versions
                                    # have been checked. Preserve the existing disable/fallback policy.
                                    store.read(evidence,rec)
                                if (automatic and not version.tracking_no and rec.tracking_no
                                        and rec.history_row_id <= 0):
                                    rec.history_row_id = history_db.record_received(
                                        tracking_no=rec.tracking_no, carrier=rec.carrier, source_file=rec.source_file,
                                        source_hash=digest, page_index=p_idx, page_id=pid, received_at=rec.received_at)
                                # Selection is independent from the field revision.
                                rec.selected = bool(existing_row["selected"]) and not rec.needs_review
                                history_db.upsert_page(rec, sort_order=float(existing_row["sort_order"]), is_active=True)
                                from .detail_links import reconcile as link_details
                                rec._linked=link_details(history_db,[rec])
                                rec._committed_field_version = history_db.get_page(pid)["field_version"]
                        except Exception:
                            self.failed_pages.add(pid)
                            write_failures += 1
                            skipped_count += 1
                            continue

                    if not version or version.tracking_no != rec.tracking_no:
                        by_tracking.setdefault(rec.tracking_no.strip(), []).append(rec)
                    updated_count += int(changed)
                    skipped_count += int(not changed)
                    # Offer an already isolated proof immediately in cloud-first
                    # mode or under load. Never queue an upload without consent.
                    if (policy and room>suggestions and eligible(rec)
                            and get_default_ocr_manager().evidence(digest,p_idx)
                            and route(policy,configured=bool(gateway.key()),
                                      connected=time.monotonic()>=gateway.cooldown,complete=False,
                                      depth=total-idx,busy=busy_cpu,uncertain=bool(rec.goods_review))=="preview"):
                        rec._crop_available = True
                        # Under load, prepare the cloud review before the user asks
                        # to retry locally. Neither path grants network permission.
                        rec._prefer_preview = route(policy,configured=True,connected=True,complete=False,
                                                    depth=total-idx,busy=busy_cpu,uncertain=False)=="preview"
                        suggestions += 1
                    self.ocr_backfill_page_ready.emit(job_id, pid, rec)
                    if on_page_ready is not None:
                        try:
                            on_page_ready(pid, rec)
                        except Exception:
                            pass
                else:
                    skipped_count += 1

                if idx % 8 == 0 and self._pool.activeThreadCount() > 1:
                    token._ev.wait(.025)

            return {
                "cancelled": token.is_cancelled,
                "total": total,
                "updated": updated_count,
                "skipped": skipped_count,
                "source_changed": changed_source_count,
                "write_failed": write_failures,
                "unread": unread,
                "candidates": suggestions,
            }

        return self._start_runnable(
            job_id,
            "ocr_backfill",
            _work,
            token=token,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.ocr_backfill_finished.emit(job_id, res),
        )

    # ------------------------------------------------------------------
    # 3. 后台锁定顺序提交打印批次
    # ------------------------------------------------------------------
    def submit_print(
        self,
        records: Sequence[WaybillRecord],
        printer_name: str,
        *,
        print_settings: PrinterPrintSettings | None = None,
        log_path: Path | None = None,
        history_db: HistoryDB | None = None,
        is_reprint: bool = False,
        idempotency_key: str | None = None,
        reprint_of_batch_id: str = "",
        approval=None,
        verify_spooler: bool = True,
        verify_timeout_sec: float = 4.0,
        verify_fn: Callable[..., Any] | None = None,
        completed_task_ids: Sequence[int] | None = None,
        print_fn: Callable[..., dict[str, Any]] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        runtime.require_formal()
        job_id = self._next_job_id("prt")
        # 立即锁定屏幕顺序快照，防止后台执行期间界面排序/筛选改动污染批次顺序
        locked_records = list(records)
        executor = print_fn or execute_batch_print
        ct_ids = list(completed_task_ids) if completed_task_ids else []

        def _work() -> dict[str, Any]:
            if print_fn is not None:
                res = executor(
                    locked_records,
                    printer_name,
                    print_settings=print_settings,
                    log_path=log_path,
                    history_db=history_db,
                    is_reprint=is_reprint,
                    idempotency_key=idempotency_key,
                )
            else:
                res = executor(
                    locked_records,
                    printer_name,
                    print_settings=print_settings,
                    log_path=log_path,
                    history_db=history_db,
                    is_reprint=is_reprint,
                    idempotency_key=idempotency_key,
                    reprint_of_batch_id=reprint_of_batch_id,
                    approval=approval,
                    verify_spooler=verify_spooler,
                    verify_timeout_sec=verify_timeout_sec,
                    verify_fn=verify_fn,
                )
            if isinstance(res, dict):
                res.setdefault("printer_name", printer_name)
                res.setdefault("page_count", len(locked_records))
                res.setdefault("page_ids", [ensure_record_page_id(r) for r in locked_records])
                res["locked_records"] = locked_records
                if ct_ids:
                    res["completed_task_ids"] = ct_ids
            return res

        return self._start_runnable(
            job_id,
            "print",
            _work,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.print_finished.emit(job_id, res),
        )

    # ------------------------------------------------------------------
    # 4. 后台按当前筛选与屏幕顺序导出 .xlsx
    # ------------------------------------------------------------------
    def submit_export_xlsx(
        self,
        records: Sequence[WaybillRecord],
        output_path: str | Path,
        *,
        include_review: bool = True,
        redact_pii: bool = True,
        filters_summary: str | Mapping[str, Any] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        job_id = self._next_job_id("xlsx")
        locked_records = list(records)
        out_path = Path(output_path)

        def _work() -> dict[str, Any]:
            return export_screen_order_xlsx(
                locked_records,
                out_path,
                include_review=include_review,
                redact_pii=redact_pii,
                filters_summary=filters_summary,
            )

        return self._start_runnable(
            job_id,
            "export_xlsx",
            _work,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.export_finished.emit(job_id, res),
        )

    # ------------------------------------------------------------------
    # 5. 后台常驻 WPF 预览拉取（单调 generation 令牌丢弃过时响应）
    # ------------------------------------------------------------------
    def submit_preview(
        self,
        xps_path: str | Path,
        page_index_1based: int = 1,
        *,
        page_id: str = "",
        dpi: int = 150,
        max_width: int = 720,
        max_dim: int = 0,
        worker: PersistentWpfPreviewWorker | None = None,
        render_fn: Callable[..., PreviewRenderResult] | None = None,
        on_done: Callable[[PreviewRenderResult], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> tuple[str, int]:
        job_id = self._next_job_id("prv")
        src_path = Path(xps_path)
        key = (page_id or "").strip() or f"{src_path}#p{int(page_index_1based)}"

        with self._lock:
            self._preview_generation += 1
            gen = self._preview_generation

        def _is_stale() -> bool:
            with self._lock:
                return gen < self._preview_generation

        def _work() -> PreviewRenderResult:
            if render_fn is not None:
                res = render_fn(
                    src_path,
                    int(page_index_1based),
                    page_id=page_id,
                    dpi=int(dpi),
                    max_width=int(max_width),
                )
            else:
                active_worker = worker or self._preview_worker or get_default_preview_worker()
                res = active_worker.render_file_page(
                    src_path,
                    int(page_index_1based),
                    page_id=page_id,
                    dpi=int(dpi),
                    max_width=int(max_width),
                    max_dim=int(max_dim),
                )
            if isinstance(res, PreviewRenderResult):
                res.generation = gen
            return res

        self._start_runnable(
            job_id,
            "preview",
            _work,
            on_done=on_done,
            on_error=on_error,
            check_stale=_is_stale,
            extra_done_emitter=lambda res: self.preview_ready.emit(key, gen, res),
        )
        return job_id, gen

    # ------------------------------------------------------------------
    # 6. 后台打印机枚举与设备状态检查/安装任务
    # ------------------------------------------------------------------
    def submit_thermal_task(self, fn: Callable[..., Any], **kwargs: Any) -> str:
        return self._start_runnable(self._next_job_id("label"), "thermal", lambda: fn(**kwargs))

    def submit_printer_task(
        self,
        action: str,
        *,
        task_fn: Callable[..., Any] | None = None,
        kwargs: Mapping[str, Any] | None = None,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        if action not in ("export_ledger", "probe_ocr"):
            runtime.require_formal()
        job_id = self._next_job_id("dev")
        act = (action or "").strip().lower()
        call_kwargs = dict(kwargs or {})

        def _work() -> Any:
            if task_fn is not None:
                return task_fn(**call_kwargs)
            if act == "list_printers":
                from .xps_print import list_printers

                return list_printers(**call_kwargs)
            if act == "virtual_status":
                from .printer_manager import get_virtual_printer_status

                return get_virtual_printer_status(**call_kwargs)
            if act == "install_virtual":
                from .printer_manager import install_or_repair_virtual_printer

                return install_or_repair_virtual_printer(**call_kwargs)
            if act == "uninstall_virtual":
                from .printer_manager import uninstall_virtual_printer

                return uninstall_virtual_printer(**call_kwargs)
            if act == "harvest_jobs":
                from .printer_manager import harvest_completed_jobs

                return harvest_completed_jobs(**call_kwargs)
            raise ValueError(f"不支持的打印机后台任务: {action}")

        return self._start_runnable(
            job_id,
            "printer_task",
            _work,
            on_done=on_done,
            on_error=on_error,
            extra_done_emitter=lambda res: self.printer_task_finished.emit(job_id, act, res),
        )
