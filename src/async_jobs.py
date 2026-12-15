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

import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from .batch_printer import execute_batch_print
from .excel_export import export_screen_order_xlsx
from .history_db import HistoryDB, check_record_duplicate_detail, compute_file_sha256
from .image_xps import enrich_xps_page_with_roi_ocr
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

        self._lock = threading.RLock()
        self._active_runnables: dict[str, _ManagedRunnable] = {}
        self._tokens: dict[str, CancellationToken] = {}
        self._preview_generation: int = 0
        self._stale_preview_dropped: int = 0
        self._preview_worker = preview_worker
        self._owns_preview_worker = False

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
        self._pool.start(runnable)
        return job_id

    def _release_runnable(self, job_id: str, runnable: _ManagedRunnable) -> None:
        with self._lock:
            if self._active_runnables.get(job_id) is runnable:
                self._active_runnables.pop(job_id, None)
            self._tokens.pop(job_id, None)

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

    def wait_for_done(self, timeout_ms: int = 10000) -> bool:
        return bool(self._pool.waitForDone(int(timeout_ms)))

    def shutdown(self, *, wait_ms: int = 5000, shutdown_preview: bool = False, shutdown_ocr: bool = True) -> None:
        self.cancel_all()
        self._pool.waitForDone(int(wait_ms))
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
            files = collect_input_files(path_snapshot)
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
                self.job_progress.emit(job_id, idx, total, msg)
                if on_progress is not None:
                    try:
                        on_progress(idx, total, msg)
                    except Exception:
                        pass

                try:
                    fhash = compute_file_sha256(fpath)
                except OSError as exc:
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

                recs = parse_file(
                    fpath,
                    source_job=source_job,
                    enable_ocr=enable_ocr,
                    defer_ocr=defer_ocr,
                )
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

            # 批量查重（单次批量 SQL 查询，避免 N+1）
            hist_cache = (
                history_db.query_tracking_summaries_bulk([r.tracking_no for r in parsed_records])
                if history_db is not None
                else {}
            )
            running_table: list[WaybillRecord] = list(existing_snapshot)
            base_order = max((r.orig_order for r in running_table), default=0)

            for offset, rec in enumerate(parsed_records, start=1):
                ensure_record_page_id(rec)
                rec.orig_order = base_order + offset
                rec.seq = len(running_table) + 1
                is_dup, occ_n, dup_info, dup_kind = check_record_duplicate_detail(
                    rec.tracking_no,
                    existing_table_records=running_table,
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
                running_table.append(rec)

            # 单次 WAL 事务持久化 source_files + waybill_history + pages + capture 操作日志
            if history_db is not None and (files_to_register or parsed_records):
                with history_db.batch_transaction():
                    for fhash, fname, fpath_s, stype in files_to_register:
                        history_db.register_source_file(
                            fhash, fname, fpath_s, received_at=now_str, source_type=stype
                        )
                    if parsed_records:
                        history_db.record_received_batch(parsed_records, received_at=now_str)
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

            ocr_pending = [r for r in parsed_records if getattr(r, "_needs_ocr_backfill", False)]
            return {
                "cancelled": False,
                "records": parsed_records,
                "ocr_pending_records": ocr_pending,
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
        existing_snapshot = list(existing_records)

        def _work() -> WaybillRecord:
            return reprocess_page(
                record,
                history_db=history_db,
                existing_records=existing_snapshot,
                enable_ocr=enable_ocr,
                rules=rules,
                preserve_selection=preserve_selection,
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
    def submit_ocr_backfill(
        self,
        records: Sequence[WaybillRecord],
        *,
        history_db: HistoryDB | None = None,
        existing_records: Sequence[WaybillRecord] = (),
        rules=None,
        on_page_ready: Callable[[str, WaybillRecord], None] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
        job_id = self._next_job_id("ocrbf")
        token = CancellationToken()
        targets = list(records)
        existing_snapshot = list(existing_records)

        def _work() -> dict[str, Any]:
            total = len(targets)
            updated_count = 0
            skipped_count = 0
            file_cache: dict[str, tuple[bytes, dict[int, tuple[str, bytes]]]] = {}

            for idx, rec in enumerate(targets, start=1):
                if token.is_cancelled:
                    break
                pid = ensure_record_page_id(rec)
                src_p = (rec.source_path or "").strip()
                p_idx = int(rec.page_index or 0)
                if not src_p or p_idx <= 0 or (rec.source_format or "XPS").upper() != "XPS":
                    skipped_count += 1
                    continue

                if src_p not in file_cache:
                    try:
                        raw_bytes = read_file_shared(src_p)
                        pages = load_xps_pages_with_parts(raw_bytes)
                        file_cache[src_p] = (raw_bytes, {pn: (part, xb) for pn, part, xb in pages})
                    except Exception:
                        file_cache[src_p] = (b"", {})

                xps_bytes, page_map = file_cache[src_p]
                page_entry = page_map.get(p_idx)
                if not xps_bytes or page_entry is None:
                    skipped_count += 1
                    continue

                part_name, xml_bytes = page_entry
                try:
                    glyphs, pw, ph = extract_page_glyphs_and_size(xml_bytes)
                    changed = enrich_xps_page_with_roi_ocr(
                        xps_bytes,
                        part_name,
                        xml_bytes,
                        rec,
                        glyphs=glyphs,
                        page_width=pw,
                        page_height=ph,
                        file_sha256=rec.file_sha256 or rec.source_hash,
                        enable_ocr=True,
                        rules=rules,
                    )
                except Exception:
                    changed = False

                if hasattr(rec, "_needs_ocr_backfill"):
                    try:
                        delattr(rec, "_needs_ocr_backfill")
                    except Exception:
                        pass

                if changed:
                    # 严格保留用户勾选状态与排序位，重算重复与安全策略并写回 SQLite
                    others = [r for r in existing_snapshot if ensure_record_page_id(r) != pid]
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
                            existing_row = history_db.get_page(pid)
                            sort_ord = (
                                float(existing_row["sort_order"])
                                if existing_row is not None
                                else float(rec.seq or rec.orig_order or 0)
                            )
                            is_act = bool(existing_row["is_active"]) if existing_row is not None else True
                            history_db.upsert_page(rec, sort_order=sort_ord, is_active=is_act)
                        except Exception:
                            pass

                    updated_count += 1
                    self.ocr_backfill_page_ready.emit(job_id, pid, rec)
                    if on_page_ready is not None:
                        try:
                            on_page_ready(pid, rec)
                        except Exception:
                            pass
                else:
                    skipped_count += 1

                self.job_progress.emit(job_id, idx, total, f"OCR 补识别 ({idx}/{total})")

            return {
                "cancelled": token.is_cancelled,
                "total": total,
                "updated": updated_count,
                "skipped": skipped_count,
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
        verify_spooler: bool = True,
        verify_timeout_sec: float = 4.0,
        verify_fn: Callable[..., Any] | None = None,
        completed_task_ids: Sequence[int] | None = None,
        print_fn: Callable[..., dict[str, Any]] | None = None,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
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
    def submit_printer_task(
        self,
        action: str,
        *,
        task_fn: Callable[..., Any] | None = None,
        kwargs: Mapping[str, Any] | None = None,
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> str:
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
