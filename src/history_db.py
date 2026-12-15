"""本地 SQLite WAL 持久化内核（data/history.sqlite）：
- 长连接 WAL + RLock + 批量事务（500 单仅 1 次事务）
- source_files（active/cleared/printed 生命周期，解决清空后同哈希锁死）
- pages（不可变 page_id、解析快照、人工核正覆盖、排序权重与队列恢复）
- print_batches / print_attempts（幂等提交保护、崩溃中断转 unknown、人工对账）
- waybill_history（严格仅记录经校验的真实运单号，绝不写入分拣码或空单号）
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Sequence

from .carriers import is_valid_tracking_no
from .models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_PENDING,
    BATCH_STATE_REVERTED,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_HISTORY,
    DUPLICATE_KIND_NONE,
    DUPLICATE_KIND_SESSION,
    SOURCE_STATUS_ACTIVE,
    SOURCE_STATUS_CLEARED,
    SOURCE_STATUS_PRINTED,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
    ensure_record_page_id,
)
from .privacy import redact_free_text

# 严禁写入操作日志或已完成台账 meta/snapshot 的 PII 键名集合
_FORBIDDEN_PII_KEYS = frozenset({"recipient", "privacy_phone", "phone", "mobile", "address", "full_address"})

OP_LOG_CATEGORY_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "capture": ("capture",),
    "print": ("print_submit", "print_verify", "print_reconcile", "print_archive", "print_reprint"),
    "error_revert": ("print_error", "print_revert"),
    "export": ("export_data", "export_rule"),
    "cleanup": ("cleanup", "maintenance"),
}


def _sanitize_meta_dict(meta: dict[str, Any] | None) -> dict[str, Any]:
    """防御性剥离可能混入的 PII 字段并脱敏字符串值，确保操作日志 100% 零 PII。"""
    if not isinstance(meta, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in meta.items():
        ks = str(k or "").strip()
        if not ks or ks.lower() in _FORBIDDEN_PII_KEYS:
            continue
        if isinstance(v, str):
            clean[ks] = redact_free_text(v)
        elif isinstance(v, dict):
            clean[ks] = _sanitize_meta_dict(v)
        elif isinstance(v, list):
            clean[ks] = [
                redact_free_text(x) if isinstance(x, str) else (_sanitize_meta_dict(x) if isinstance(x, dict) else x)
                for x in v
            ]
        else:
            clean[ks] = v
    return clean


def _format_completed_product_summary(rec: WaybillRecord) -> tuple[str, list[dict[str, Any]]]:
    """生成已完成任务零 PII 商品摘要与结构化 items 列表。"""
    safe_items: list[dict[str, Any]] = []
    for it in rec.items or []:
        d = it.to_dict()
        d["name"] = redact_free_text(str(d.get("name") or ""))
        d["specification"] = redact_free_text(str(d.get("specification") or ""))
        d["text"] = redact_free_text(str(d.get("text") or ""))
        safe_items.append(d)

    if safe_items:
        parts: list[str] = []
        for idx, item in enumerate(safe_items):
            seg: list[str] = []
            nm = str(item.get("name") or item.get("text") or "").strip()
            spec = str(item.get("specification") or "").strip()
            sku = str(item.get("sku") or "").strip()
            qty = item.get("quantity")
            unit = str(item.get("unit") or "").strip()
            if nm:
                seg.append(nm)
            if spec and spec not in nm:
                seg.append(spec)
            if sku and sku not in nm:
                seg.append(f"[{sku}]")
            if qty is not None and qty != "":
                seg.append(f"×{qty}{unit}")
            line = " ".join(seg).strip()
            if line:
                parts.append(line)
            if idx >= 4 and len(safe_items) > 5:
                parts.append(f"等共{len(safe_items)}款")
                break
        summary = "；".join(parts)
        if summary:
            return redact_free_text(summary), safe_items

    raw_prod = redact_free_text(rec.product_info or "").strip()
    if raw_prod:
        return raw_prod, safe_items
    if rec.sku:
        return f"[{rec.sku}]", safe_items
    return "", safe_items


def _build_completed_search_blob(row_dict: dict[str, Any], safe_items: list[dict[str, Any]]) -> str:
    parts: list[str] = [
        str(row_dict.get("tracking_no") or ""),
        str(row_dict.get("carrier") or ""),
        str(row_dict.get("three_seg_code") or ""),
        str(row_dict.get("province") or ""),
        str(row_dict.get("city") or ""),
        str(row_dict.get("product_summary") or ""),
        str(row_dict.get("order_remark") or ""),
        str(row_dict.get("batch_id") or ""),
        str(row_dict.get("printer_name") or ""),
        str(row_dict.get("source_file") or ""),
    ]
    for it in safe_items:
        for k in ("name", "sku", "specification", "text"):
            v = str(it.get(k) or "").strip()
            if v:
                parts.append(v)
    return redact_free_text(" ".join(p for p in parts if p)).lower()


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class IdempotencyConflictError(RuntimeError):
    """相同 idempotency_key 的非失败打印批次已存在，拒绝重复提交。"""

    def __init__(self, idempotency_key: str, existing_batch: dict[str, Any]):
        self.idempotency_key = idempotency_key
        self.existing_batch = existing_batch
        super().__init__(
            f"重复打印批次提交被拦截：idempotency_key={idempotency_key} "
            f"(existing batch_id={existing_batch.get('batch_id')}, status={existing_batch.get('status')})"
        )


@dataclass
class TrackingHistorySummary:
    tracking_no: str
    seen_count: int
    print_count: int
    first_received_at: str
    first_printed_at: str
    last_printed_at: str
    last_printer: str


@dataclass
class SourceFileLoadDecision:
    """原件哈希检查结果，区分：新文件 / 当前会话活跃重复 / 已清空可重载 / 曾已打印需提示。"""

    file_hash: str
    action: str  # "load_new" | "skip_active" | "reload_cleared" | "reload_printed"
    already_printed: bool
    previous_status: str = ""
    existing_record: dict[str, Any] | None = None


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class HistoryDB:
    """SQLite WAL 长连接本地状态与历史内核。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,  # 显式事务控制，便于可重入 batch_transaction()
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                try:
                    if self._tx_depth > 0:
                        self._conn.execute("ROLLBACK;")
                        self._tx_depth = 0
                except Exception:
                    pass
                try:
                    self._conn.close()
                finally:
                    self._closed = True

    def __enter__(self) -> "HistoryDB":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @contextmanager
    def batch_transaction(self) -> Iterator[sqlite3.Connection]:
        """可重入批量事务上下文：嵌套调用复用同一外层事务，仅在最外层提交/回滚。"""
        with self._lock:
            is_outer = self._tx_depth == 0
            if is_outer:
                self._conn.execute("BEGIN IMMEDIATE;")
            self._tx_depth += 1
            try:
                yield self._conn
            except Exception:
                self._tx_depth -= 1
                if is_outer:
                    try:
                        self._conn.execute("ROLLBACK;")
                    except Exception:
                        pass
                raise
            else:
                self._tx_depth -= 1
                if is_outer:
                    self._conn.execute("COMMIT;")

    def _table_columns(self, table_name: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r["name"]) for r in rows}

    def _init_schema(self) -> None:
        with self.batch_transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS source_files (
                    file_hash TEXT PRIMARY KEY,
                    file_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'xps',
                    status TEXT NOT NULL DEFAULT 'active',
                    received_at TEXT NOT NULL,
                    last_loaded_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # 兼容旧库迁移
            sf_cols = self._table_columns("source_files")
            if "source_type" not in sf_cols:
                conn.execute("ALTER TABLE source_files ADD COLUMN source_type TEXT NOT NULL DEFAULT 'xps';")
            if "status" not in sf_cols:
                conn.execute("ALTER TABLE source_files ADD COLUMN status TEXT NOT NULL DEFAULT 'active';")
            if "last_loaded_at" not in sf_cols:
                conn.execute("ALTER TABLE source_files ADD COLUMN last_loaded_at TEXT NOT NULL DEFAULT '';")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pages (
                    page_id TEXT PRIMARY KEY,
                    file_hash TEXT NOT NULL DEFAULT '',
                    source_file TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    source_job TEXT NOT NULL DEFAULT '',
                    source_format TEXT NOT NULL DEFAULT 'XPS',
                    raw_lang TEXT NOT NULL DEFAULT '',
                    page_index INTEGER NOT NULL DEFAULT 0,
                    parsed_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    manual_overrides_json TEXT NOT NULL DEFAULT '{}',
                    items_json TEXT NOT NULL DEFAULT '[]',
                    order_remark TEXT NOT NULL DEFAULT '',
                    sort_order REAL NOT NULL DEFAULT 0,
                    selected INTEGER NOT NULL DEFAULT 1,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    batch_state TEXT NOT NULL DEFAULT 'pending',
                    last_batch_id TEXT NOT NULL DEFAULT '',
                    last_attempt_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            pg_cols = self._table_columns("pages")
            if "items_json" not in pg_cols:
                conn.execute("ALTER TABLE pages ADD COLUMN items_json TEXT NOT NULL DEFAULT '[]';")
            if "order_remark" not in pg_cols:
                conn.execute("ALTER TABLE pages ADD COLUMN order_remark TEXT NOT NULL DEFAULT '';")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pages_file_hash ON pages(file_hash);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pages_active_order ON pages(is_active, sort_order);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pages_batch_state ON pages(batch_state);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS print_batches (
                    batch_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    printer_name TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'xps',
                    locked_page_ids_json TEXT NOT NULL DEFAULT '[]',
                    total_pages INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'submitting',
                    is_reprint INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_message TEXT NOT NULL DEFAULT '',
                    verify_status TEXT NOT NULL DEFAULT '',
                    verify_detail TEXT NOT NULL DEFAULT '',
                    spool_job_ids_json TEXT NOT NULL DEFAULT '[]',
                    reprint_of_batch_id TEXT NOT NULL DEFAULT '',
                    pre_print_snapshot_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            pb_cols = self._table_columns("print_batches")
            if "verify_status" not in pb_cols:
                conn.execute("ALTER TABLE print_batches ADD COLUMN verify_status TEXT NOT NULL DEFAULT '';")
            if "verify_detail" not in pb_cols:
                conn.execute("ALTER TABLE print_batches ADD COLUMN verify_detail TEXT NOT NULL DEFAULT '';")
            if "spool_job_ids_json" not in pb_cols:
                conn.execute("ALTER TABLE print_batches ADD COLUMN spool_job_ids_json TEXT NOT NULL DEFAULT '[]';")
            if "reprint_of_batch_id" not in pb_cols:
                conn.execute("ALTER TABLE print_batches ADD COLUMN reprint_of_batch_id TEXT NOT NULL DEFAULT '';")
            if "pre_print_snapshot_json" not in pb_cols:
                conn.execute("ALTER TABLE print_batches ADD COLUMN pre_print_snapshot_json TEXT NOT NULL DEFAULT '{}';")
            # 非失败状态的 idempotency_key 严格唯一，防止重复提交；失败批次允许以同 key 重试
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_print_batches_idem_non_failed
                    ON print_batches(idempotency_key)
                    WHERE status <> 'failed';
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_print_batches_status ON print_batches(status);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS print_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    page_id TEXT NOT NULL,
                    seq_in_batch INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'submitting',
                    spool_job_id TEXT NOT NULL DEFAULT '',
                    reprint_flag INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_print_attempts_batch_seq ON print_attempts(batch_id, seq_in_batch);"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_print_attempts_page ON print_attempts(page_id);")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS waybill_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_no TEXT NOT NULL,
                    carrier TEXT DEFAULT '',
                    source_file TEXT DEFAULT '',
                    source_hash TEXT DEFAULT '',
                    page_index INTEGER DEFAULT 0,
                    page_id TEXT DEFAULT '',
                    received_at TEXT NOT NULL,
                    printed_at TEXT DEFAULT '',
                    printer_name TEXT DEFAULT '',
                    print_count INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            wh_cols = self._table_columns("waybill_history")
            if "page_id" not in wh_cols:
                conn.execute("ALTER TABLE waybill_history ADD COLUMN page_id TEXT DEFAULT '';")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_waybill_tracking ON waybill_history(tracking_no);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_waybill_source_hash ON waybill_history(source_hash);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_waybill_page_id ON waybill_history(page_id);")

            # 任务三：结构化零 PII 操作日志（含捕捉收单、打印与批次对账、回退、清理维护；铁律不记录任何排序操作）
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operation_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT DEFAULT '',
                    printer_name TEXT DEFAULT '',
                    status TEXT DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_operation_logs_created ON operation_logs(created_at DESC, id DESC);"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_event_type ON operation_logs(event_type);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_operation_logs_batch_id ON operation_logs(batch_id);")

            # 任务四：打印台账「已完成任务」面单持久化表（严格零 PII，支持模糊搜索、右键重打、按天清理与无损回退）
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS completed_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    page_id TEXT NOT NULL UNIQUE,
                    batch_id TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL,
                    printer_name TEXT NOT NULL DEFAULT '',
                    carrier TEXT NOT NULL DEFAULT '',
                    tracking_no TEXT NOT NULL DEFAULT '',
                    three_seg_code TEXT NOT NULL DEFAULT '',
                    province TEXT NOT NULL DEFAULT '',
                    city TEXT NOT NULL DEFAULT '',
                    product_summary TEXT NOT NULL DEFAULT '',
                    items_json TEXT NOT NULL DEFAULT '[]',
                    order_remark TEXT NOT NULL DEFAULT '',
                    print_count INTEGER NOT NULL DEFAULT 1,
                    source_file TEXT NOT NULL DEFAULT '',
                    source_path TEXT NOT NULL DEFAULT '',
                    file_hash TEXT NOT NULL DEFAULT '',
                    source_format TEXT NOT NULL DEFAULT 'XPS',
                    raw_lang TEXT NOT NULL DEFAULT '',
                    page_index INTEGER NOT NULL DEFAULT 0,
                    orig_sort_order REAL NOT NULL DEFAULT 0,
                    safe_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    search_blob TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_completed_tasks_completed ON completed_tasks(completed_at DESC, id DESC);"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_completed_tasks_batch_id ON completed_tasks(batch_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_completed_tasks_tracking ON completed_tasks(tracking_no);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_completed_tasks_carrier ON completed_tasks(carrier);")

    # ------------------------------------------------------------------
    # 原件哈希查重与 active/cleared/printed 生命周期
    # ------------------------------------------------------------------
    def get_source_file_by_hash(self, file_hash: str) -> dict[str, Any] | None:
        if not file_hash:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT file_hash, file_name, file_path, source_type, status, received_at, last_loaded_at
                FROM source_files
                WHERE file_hash = ?
                """,
                (file_hash,),
            ).fetchone()
            return dict(row) if row else None

    def check_source_file_load_status(
        self,
        file_hash: str,
        *,
        active_session_hashes: set[str] | None = None,
    ) -> SourceFileLoadDecision:
        """判定某原件哈希是否允许载入：
        - 新文件 -> load_new
        - 仅在当前活跃会话已载入（status='active' 且未清空） -> skip_active
        - 已清空未打印（status='cleared'） -> reload_cleared（允许再次导入，绝不锁死）
        - 历史已打印（status='printed'） -> reload_printed（允许载入并显式提示 already_printed，绝不静默丢弃）
        """
        if not file_hash:
            return SourceFileLoadDecision(file_hash="", action="load_new", already_printed=False)
        existing = self.get_source_file_by_hash(file_hash)
        in_session = active_session_hashes is not None and file_hash in active_session_hashes
        if existing is None:
            if in_session:
                return SourceFileLoadDecision(
                    file_hash=file_hash,
                    action="skip_active",
                    already_printed=False,
                    previous_status=SOURCE_STATUS_ACTIVE,
                )
            return SourceFileLoadDecision(file_hash=file_hash, action="load_new", already_printed=False)

        status = str(existing.get("status") or SOURCE_STATUS_ACTIVE)
        if status == SOURCE_STATUS_PRINTED:
            if in_session:
                return SourceFileLoadDecision(
                    file_hash=file_hash,
                    action="skip_active",
                    already_printed=True,
                    previous_status=status,
                    existing_record=existing,
                )
            return SourceFileLoadDecision(
                file_hash=file_hash,
                action="reload_printed",
                already_printed=True,
                previous_status=status,
                existing_record=existing,
            )
        if status == SOURCE_STATUS_CLEARED:
            return SourceFileLoadDecision(
                file_hash=file_hash,
                action="reload_cleared",
                already_printed=False,
                previous_status=status,
                existing_record=existing,
            )
        # status == 'active'
        if active_session_hashes is None or in_session:
            return SourceFileLoadDecision(
                file_hash=file_hash,
                action="skip_active",
                already_printed=False,
                previous_status=status,
                existing_record=existing,
            )
        # 跨进程重启后若调用方传入空 active_session_hashes，允许恢复/重新载入
        return SourceFileLoadDecision(
            file_hash=file_hash,
            action="reload_cleared",
            already_printed=False,
            previous_status=status,
            existing_record=existing,
        )

    def register_source_file(
        self,
        file_hash: str,
        file_name: str,
        file_path: str,
        received_at: str | None = None,
        *,
        source_type: str = "xps",
        status: str = SOURCE_STATUS_ACTIVE,
    ) -> None:
        if not file_hash:
            return
        ts = received_at or _now_str()
        with self.batch_transaction() as conn:
            conn.execute(
                """
                INSERT INTO source_files (file_hash, file_name, file_path, source_type, status, received_at, last_loaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_hash) DO UPDATE SET
                    file_name = excluded.file_name,
                    file_path = excluded.file_path,
                    source_type = excluded.source_type,
                    status = CASE
                        WHEN source_files.status = 'printed' AND excluded.status = 'active' THEN 'printed'
                        ELSE excluded.status
                    END,
                    last_loaded_at = excluded.last_loaded_at
                """,
                (file_hash, file_name, file_path, source_type or "xps", status, ts, ts),
            )

    def mark_unprinted_source_files_cleared(self, file_hashes: Sequence[str] | None = None) -> int:
        """清空工作台时，仅将未打印的 active 原件标为 cleared，允许重新导入；已 printed 的保持 printed。"""
        with self.batch_transaction() as conn:
            if file_hashes is None:
                cur = conn.execute(
                    "UPDATE source_files SET status = ? WHERE status = ?",
                    (SOURCE_STATUS_CLEARED, SOURCE_STATUS_ACTIVE),
                )
            else:
                hashes = [h for h in file_hashes if h]
                if not hashes:
                    return 0
                placeholders = ",".join("?" for _ in hashes)
                cur = conn.execute(
                    f"UPDATE source_files SET status = ? WHERE status = ? AND file_hash IN ({placeholders})",
                    [SOURCE_STATUS_CLEARED, SOURCE_STATUS_ACTIVE, *hashes],
                )
            return int(cur.rowcount or 0)

    def mark_source_files_printed(self, file_hashes: Sequence[str]) -> int:
        hashes = list(dict.fromkeys(h for h in file_hashes if h))
        if not hashes:
            return 0
        placeholders = ",".join("?" for _ in hashes)
        with self.batch_transaction() as conn:
            cur = conn.execute(
                f"UPDATE source_files SET status = ? WHERE file_hash IN ({placeholders})",
                [SOURCE_STATUS_PRINTED, *hashes],
            )
            return int(cur.rowcount or 0)

    def list_source_files(self, *, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM source_files WHERE status = ? ORDER BY last_loaded_at DESC, received_at DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM source_files ORDER BY last_loaded_at DESC, received_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # pages 持久化与重启队列恢复
    # ------------------------------------------------------------------
    @staticmethod
    def _record_to_snapshot(rec: WaybillRecord) -> dict[str, Any]:
        return {
            "carrier": rec.carrier,
            "tracking_no": rec.tracking_no,
            "three_seg_code": rec.three_seg_code,
            "province": rec.province,
            "city": rec.city,
            "transit_hub": rec.transit_hub,
            "privacy_phone": rec.privacy_phone,
            "recipient": rec.recipient,
            "address": rec.address,
            "product_info": rec.product_info,
            "print_time": rec.print_time,
            "remark": rec.remark,
            "sku": rec.sku,
            "erp_product": rec.erp_product,
            "erp_qty": rec.erp_qty,
            "erp_remark": rec.erp_remark,
            "received_at": rec.received_at,
            "orig_order": rec.orig_order,
            "print_status": rec.print_status,
            "is_duplicate": rec.is_duplicate,
            "duplicate_count": rec.duplicate_count,
            "duplicate_info": rec.duplicate_info,
            "duplicate_kind": rec.duplicate_kind,
            "parse_method": rec.parse_method,
            "review_reasons": list(rec.review_reasons),
            "needs_review": bool(rec.needs_review),
            "is_archived_reloaded": bool(rec.is_archived_reloaded),
            "history_row_id": int(rec.history_row_id or 0),
            "items": [it.to_dict() for it in (rec.items or [])],
            "order_remark": rec.order_remark or "",
            "manual_verified": bool(rec.manual_verified),
            "piece_index": int(rec.piece_index or 0),
            "piece_total": int(rec.piece_total or 0),
            "is_multi_piece": bool(rec.is_multi_piece),
        }

    def upsert_page(
        self,
        rec: WaybillRecord,
        *,
        sort_order: float | None = None,
        is_active: bool = True,
        manual_overrides: dict[str, Any] | None = None,
    ) -> str:
        page_id = ensure_record_page_id(rec)
        now = _now_str()
        snap_json = json.dumps(self._record_to_snapshot(rec), ensure_ascii=False)
        items_json = json.dumps([it.to_dict() for it in (rec.items or [])], ensure_ascii=False)
        order_remark = str(rec.order_remark or "")
        order_val = float(sort_order if sort_order is not None else (rec.seq or rec.orig_order or 0))
        with self.batch_transaction() as conn:
            if manual_overrides is not None:
                ov_json = json.dumps(manual_overrides, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO pages (
                        page_id, file_hash, source_file, source_path, source_job,
                        source_format, raw_lang, page_index,
                        parsed_snapshot_json, manual_overrides_json,
                        items_json, order_remark,
                        sort_order, selected, is_active, batch_state,
                        last_batch_id, last_attempt_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(page_id) DO UPDATE SET
                        file_hash = excluded.file_hash,
                        source_file = excluded.source_file,
                        source_path = excluded.source_path,
                        source_job = excluded.source_job,
                        source_format = excluded.source_format,
                        raw_lang = excluded.raw_lang,
                        page_index = excluded.page_index,
                        parsed_snapshot_json = excluded.parsed_snapshot_json,
                        manual_overrides_json = excluded.manual_overrides_json,
                        items_json = excluded.items_json,
                        order_remark = excluded.order_remark,
                        sort_order = excluded.sort_order,
                        selected = excluded.selected,
                        is_active = excluded.is_active,
                        batch_state = excluded.batch_state,
                        last_batch_id = excluded.last_batch_id,
                        last_attempt_id = excluded.last_attempt_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        page_id,
                        rec.file_sha256 or rec.source_hash,
                        rec.source_file,
                        rec.source_path,
                        rec.source_job,
                        rec.source_format,
                        rec.raw_lang,
                        int(rec.page_index or 0),
                        snap_json,
                        ov_json,
                        items_json,
                        order_remark,
                        order_val,
                        1 if rec.selected else 0,
                        1 if is_active else 0,
                        rec.batch_state or BATCH_STATE_PENDING,
                        rec.last_batch_id or "",
                        rec.last_attempt_id or "",
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO pages (
                        page_id, file_hash, source_file, source_path, source_job,
                        source_format, raw_lang, page_index,
                        parsed_snapshot_json, manual_overrides_json,
                        items_json, order_remark,
                        sort_order, selected, is_active, batch_state,
                        last_batch_id, last_attempt_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(page_id) DO UPDATE SET
                        file_hash = excluded.file_hash,
                        source_file = excluded.source_file,
                        source_path = excluded.source_path,
                        source_job = excluded.source_job,
                        source_format = excluded.source_format,
                        raw_lang = excluded.raw_lang,
                        page_index = excluded.page_index,
                        parsed_snapshot_json = excluded.parsed_snapshot_json,
                        items_json = excluded.items_json,
                        order_remark = excluded.order_remark,
                        sort_order = excluded.sort_order,
                        selected = excluded.selected,
                        is_active = excluded.is_active,
                        batch_state = excluded.batch_state,
                        last_batch_id = excluded.last_batch_id,
                        last_attempt_id = excluded.last_attempt_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        page_id,
                        rec.file_sha256 or rec.source_hash,
                        rec.source_file,
                        rec.source_path,
                        rec.source_job,
                        rec.source_format,
                        rec.raw_lang,
                        int(rec.page_index or 0),
                        snap_json,
                        items_json,
                        order_remark,
                        order_val,
                        1 if rec.selected else 0,
                        1 if is_active else 0,
                        rec.batch_state or BATCH_STATE_PENDING,
                        rec.last_batch_id or "",
                        rec.last_attempt_id or "",
                        now,
                    ),
                )
        return page_id

    def upsert_pages_batch(self, records: Sequence[WaybillRecord], *, is_active: bool = True) -> int:
        """在单次 WAL 事务内批量持久化多页状态与排序顺序。"""
        with self.batch_transaction():
            for idx, rec in enumerate(records, start=1):
                self.upsert_page(rec, sort_order=float(idx), is_active=is_active)
        return len(records)

    def update_page_sort_orders(self, ordered_page_ids: Sequence[str]) -> None:
        now = _now_str()
        with self.batch_transaction() as conn:
            conn.executemany(
                "UPDATE pages SET sort_order = ?, updated_at = ? WHERE page_id = ?",
                [(float(idx), now, pid) for idx, pid in enumerate(ordered_page_ids, start=1)],
            )

    def update_page_manual_overrides(self, page_id: str, overrides: dict[str, Any]) -> None:
        now = _now_str()
        with self.batch_transaction() as conn:
            row = conn.execute(
                "SELECT manual_overrides_json FROM pages WHERE page_id = ?",
                (page_id,),
            ).fetchone()
            merged: dict[str, Any] = {}
            if row and row["manual_overrides_json"]:
                try:
                    merged = json.loads(row["manual_overrides_json"])
                except ValueError:
                    merged = {}
            merged.update(overrides)
            conn.execute(
                "UPDATE pages SET manual_overrides_json = ?, updated_at = ? WHERE page_id = ?",
                (json.dumps(merged, ensure_ascii=False), now, page_id),
            )

    def clear_active_pages(self) -> int:
        """清空工作台队列时将活跃页标为 is_active=0（保留打印状态与历史）。"""
        now = _now_str()
        with self.batch_transaction() as conn:
            cur = conn.execute(
                "UPDATE pages SET is_active = 0, updated_at = ? WHERE is_active = 1",
                (now,),
            )
            return int(cur.rowcount or 0)

    def get_page(self, page_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM pages WHERE page_id = ?", (page_id,)).fetchone()
            return dict(row) if row else None

    def load_active_pages(self) -> list[WaybillRecord]:
        """重启后按 sort_order 恢复未完成工作台队列及人工核正覆盖值。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pages WHERE is_active = 1 ORDER BY sort_order ASC, page_index ASC"
            ).fetchall()
        records: list[WaybillRecord] = []
        for idx, row in enumerate(rows, start=1):
            snap = {}
            overrides = {}
            try:
                snap = json.loads(row["parsed_snapshot_json"] or "{}")
            except ValueError:
                snap = {}
            try:
                overrides = json.loads(row["manual_overrides_json"] or "{}")
            except ValueError:
                overrides = {}
            merged = {**snap, **overrides}
            # 优先读取人工覆盖或快照中的 items，其次回读 pages.items_json 列
            raw_items = merged.get("items")
            if raw_items is None:
                try:
                    raw_items = json.loads(row["items_json"] or "[]")
                except (ValueError, KeyError):
                    raw_items = []
            items_list: list[ProductItem] = []
            if isinstance(raw_items, list):
                for it in raw_items:
                    if isinstance(it, (ProductItem, dict)):
                        items_list.append(ProductItem.from_dict(it))

            order_remark_val = merged.get("order_remark")
            if order_remark_val is None:
                try:
                    order_remark_val = row["order_remark"] or ""
                except KeyError:
                    order_remark_val = ""

            rec = WaybillRecord(
                seq=idx,
                source_file=str(row["source_file"] or ""),
                page=int(row["page_index"] or 0) or "",
                page_index=int(row["page_index"] or 0),
                source_path=str(row["source_path"] or ""),
                source_job=str(row["source_job"] or ""),
                source_format=str(row["source_format"] or "XPS"),
                raw_lang=str(row["raw_lang"] or ""),
                file_sha256=str(row["file_hash"] or ""),
                source_hash=str(row["file_hash"] or ""),
                page_id=str(row["page_id"]),
                selected=bool(row["selected"]),
                batch_state=str(row["batch_state"] or BATCH_STATE_PENDING),
                last_batch_id=str(row["last_batch_id"] or ""),
                last_attempt_id=str(row["last_attempt_id"] or ""),
                carrier=str(merged.get("carrier", "")),
                tracking_no=str(merged.get("tracking_no", "")),
                three_seg_code=str(merged.get("three_seg_code", "")),
                province=str(merged.get("province", "")),
                city=str(merged.get("city", "")),
                transit_hub=str(merged.get("transit_hub", "")),
                privacy_phone=str(merged.get("privacy_phone", "")),
                recipient=str(merged.get("recipient", "")),
                address=str(merged.get("address", "")),
                product_info=str(merged.get("product_info", "")),
                print_time=str(merged.get("print_time", "")),
                remark=str(merged.get("remark", "")),
                sku=str(merged.get("sku", "")),
                erp_product=str(merged.get("erp_product", "")),
                erp_qty=str(merged.get("erp_qty", "")),
                erp_remark=str(merged.get("erp_remark", "")),
                received_at=str(merged.get("received_at", "")),
                orig_order=int(merged.get("orig_order", idx) or idx),
                print_status=str(merged.get("print_status", "待打印")),
                is_duplicate=bool(merged.get("is_duplicate", False)),
                duplicate_count=int(merged.get("duplicate_count", 1) or 1),
                duplicate_info=str(merged.get("duplicate_info", "")),
                duplicate_kind=str(merged.get("duplicate_kind", DUPLICATE_KIND_NONE)),
                parse_method=str(merged.get("parse_method", "xps-text")),
                review_reasons=list(merged.get("review_reasons", []) or []),
                needs_review=bool(merged.get("needs_review", False)),
                is_archived_reloaded=bool(merged.get("is_archived_reloaded", False)),
                history_row_id=int(merged.get("history_row_id", 0) or 0),
                items=items_list,
                order_remark=str(order_remark_val or ""),
                manual_verified=bool(merged.get("manual_verified", False)),
                piece_index=int(merged.get("piece_index", 0) or 0),
                piece_total=int(merged.get("piece_total", 0) or 0),
                is_multi_piece=bool(merged.get("is_multi_piece", False)),
            )
            if rec.batch_state == BATCH_STATE_UNKNOWN:
                apply_safety_review_policy(rec, preserve_manual_selection=False)
                rec.print_status = "中断未知（需人工核对）"
            records.append(rec)
        return records

    # ------------------------------------------------------------------
    # 打印批次三态持久化、幂等保护与崩溃中断恢复
    # ------------------------------------------------------------------
    def begin_print_batch(
        self,
        idempotency_key: str,
        locked_page_ids: Sequence[str],
        printer_name: str,
        *,
        channel: str = "xps",
        is_reprint: bool = False,
        batch_id: str | None = None,
        reprint_of_batch_id: str = "",
    ) -> dict[str, Any]:
        """创建打印批次并写入 submitting 状态；若同 idempotency_key 非失败批次已存在则拒绝。"""
        idem = (idempotency_key or "").strip()
        if not idem:
            raise ValueError("idempotency_key 不能为空")
        page_ids = [str(pid).strip() for pid in locked_page_ids if str(pid).strip()]
        if not page_ids:
            raise ValueError("locked_page_ids 不能为空")

        now = _now_str()
        bid = batch_id or f"bat_{uuid.uuid4().hex[:12]}"

        with self.batch_transaction() as conn:
            existing = conn.execute(
                """
                SELECT * FROM print_batches
                WHERE idempotency_key = ? AND status <> 'failed'
                LIMIT 1
                """,
                (idem,),
            ).fetchone()
            if existing is not None:
                raise IdempotencyConflictError(idem, dict(existing))

            # 捕获打印前各页状态快照，供「这次打印不算」无损回退恢复原状态/顺序/查重标记
            pre_snapshot: dict[str, dict[str, Any]] = {}
            for seq_idx, pid in enumerate(page_ids, start=1):
                p_row = conn.execute(
                    "SELECT batch_state, selected, sort_order, is_active, file_hash, parsed_snapshot_json FROM pages WHERE page_id = ?",
                    (pid,),
                ).fetchone()
                if p_row is not None:
                    try:
                        psnap = json.loads(p_row["parsed_snapshot_json"] or "{}")
                    except ValueError:
                        psnap = {}
                    fhash = str(p_row["file_hash"] or "")
                    sf_status = ""
                    if fhash:
                        sf_row = conn.execute(
                            "SELECT status FROM source_files WHERE file_hash = ?",
                            (fhash,),
                        ).fetchone()
                        if sf_row is not None:
                            sf_status = str(sf_row["status"] or "")
                    pre_snapshot[pid] = {
                        "seq_in_batch": seq_idx,
                        "batch_state": str(p_row["batch_state"] or BATCH_STATE_PENDING),
                        "print_status": str(psnap.get("print_status") or "待打印"),
                        "selected": int(p_row["selected"] if p_row["selected"] is not None else 1),
                        "sort_order": float(p_row["sort_order"] or seq_idx),
                        "is_active": int(p_row["is_active"] if p_row["is_active"] is not None else 1),
                        "file_hash": fhash,
                        "source_status": sf_status,
                        "tracking_no": str(psnap.get("tracking_no") or ""),
                        "history_row_id": int(psnap.get("history_row_id") or 0),
                    }
                else:
                    pre_snapshot[pid] = {
                        "seq_in_batch": seq_idx,
                        "batch_state": BATCH_STATE_PENDING,
                        "print_status": "待打印",
                        "selected": 1,
                        "sort_order": float(seq_idx),
                        "is_active": 1,
                        "file_hash": "",
                        "source_status": "",
                        "tracking_no": "",
                        "history_row_id": 0,
                    }

            conn.execute(
                """
                INSERT INTO print_batches (
                    batch_id, idempotency_key, printer_name, channel,
                    locked_page_ids_json, total_pages, status, is_reprint,
                    created_at, updated_at, error_message,
                    verify_status, verify_detail, spool_job_ids_json,
                    reprint_of_batch_id, pre_print_snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'submitting', ?, ?, ?, '', '', '', '[]', ?, ?)
                """,
                (
                    bid,
                    idem,
                    printer_name,
                    (channel or "xps").lower(),
                    json.dumps(page_ids, ensure_ascii=False),
                    len(page_ids),
                    1 if is_reprint else 0,
                    now,
                    now,
                    str(reprint_of_batch_id or ""),
                    json.dumps(pre_snapshot, ensure_ascii=False),
                ),
            )

            attempts: list[dict[str, Any]] = []
            for seq_idx, pid in enumerate(page_ids, start=1):
                aid = f"att_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO print_attempts (
                        attempt_id, batch_id, page_id, seq_in_batch,
                        status, spool_job_id, reprint_flag, error_message,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'submitting', '', ?, '', ?, ?)
                    """,
                    (aid, bid, pid, seq_idx, 1 if is_reprint else 0, now, now),
                )
                conn.execute(
                    """
                    UPDATE pages
                    SET last_batch_id = ?, last_attempt_id = ?, updated_at = ?
                    WHERE page_id = ?
                    """,
                    (bid, aid, now, pid),
                )
                attempts.append(
                    {
                        "attempt_id": aid,
                        "batch_id": bid,
                        "page_id": pid,
                        "seq_in_batch": seq_idx,
                        "status": "submitting",
                    }
                )

        return {
            "batch_id": bid,
            "idempotency_key": idem,
            "printer_name": printer_name,
            "channel": (channel or "xps").lower(),
            "locked_page_ids": page_ids,
            "total_pages": len(page_ids),
            "status": "submitting",
            "is_reprint": bool(is_reprint),
            "reprint_of_batch_id": str(reprint_of_batch_id or ""),
            "attempts": attempts,
            "created_at": now,
        }

    def update_batch_attempts(
        self,
        batch_id: str,
        attempt_updates: Sequence[dict[str, Any]],
        *,
        batch_status: str | None = None,
        error_message: str = "",
    ) -> dict[str, Any]:
        """更新批次下各页尝试状态及批次汇总状态。"""
        now = _now_str()
        with self.batch_transaction() as conn:
            for item in attempt_updates:
                aid = str(item.get("attempt_id") or "")
                pid = str(item.get("page_id") or "")
                st = str(item.get("status") or BATCH_STATE_SUBMITTED)
                spool_job_id = str(item.get("spool_job_id") or "")
                err = str(item.get("error_message") or "")
                if aid:
                    conn.execute(
                        """
                        UPDATE print_attempts
                        SET status = ?, spool_job_id = ?, error_message = ?, updated_at = ?
                        WHERE attempt_id = ?
                        """,
                        (st, spool_job_id, err, now, aid),
                    )
                elif pid:
                    conn.execute(
                        """
                        UPDATE print_attempts
                        SET status = ?, spool_job_id = ?, error_message = ?, updated_at = ?
                        WHERE batch_id = ? AND page_id = ?
                        """,
                        (st, spool_job_id, err, now, batch_id, pid),
                    )
                if pid:
                    conn.execute(
                        """
                        UPDATE pages
                        SET batch_state = ?, last_batch_id = ?, updated_at = ?
                        WHERE page_id = ?
                        """,
                        (st, batch_id, now, pid),
                    )

            rows = conn.execute(
                "SELECT status FROM print_attempts WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            statuses = [str(r["status"]) for r in rows]
            if batch_status is None:
                if not statuses:
                    computed = BATCH_STATE_FAILED
                elif all(s == BATCH_STATE_CONFIRMED for s in statuses):
                    computed = BATCH_STATE_CONFIRMED
                elif all(s in (BATCH_STATE_SUBMITTED, BATCH_STATE_CONFIRMED) for s in statuses):
                    computed = BATCH_STATE_SUBMITTED
                elif all(s == BATCH_STATE_FAILED for s in statuses):
                    computed = BATCH_STATE_FAILED
                elif any(s == BATCH_STATE_UNKNOWN for s in statuses):
                    computed = BATCH_STATE_UNKNOWN
                else:
                    computed = "partial_failed"
            else:
                computed = batch_status

            conn.execute(
                """
                UPDATE print_batches
                SET status = ?, error_message = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (computed, error_message or "", now, batch_id),
            )
            batch_row = conn.execute(
                "SELECT * FROM print_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            return dict(batch_row) if batch_row else {"batch_id": batch_id, "status": computed}

    def get_print_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM print_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["locked_page_ids"] = json.loads(d.get("locked_page_ids_json") or "[]")
            except ValueError:
                d["locked_page_ids"] = []
            try:
                d["spool_job_ids"] = json.loads(d.get("spool_job_ids_json") or "[]")
            except ValueError:
                d["spool_job_ids"] = []
            att_rows = self._conn.execute(
                "SELECT * FROM print_attempts WHERE batch_id = ? ORDER BY seq_in_batch ASC",
                (batch_id,),
            ).fetchall()
            d["attempts"] = [dict(a) for a in att_rows]
            return d

    def list_print_batches(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM print_batches ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                d = dict(row)
                try:
                    d["locked_page_ids"] = json.loads(d.get("locked_page_ids_json") or "[]")
                except ValueError:
                    d["locked_page_ids"] = []
                try:
                    d["spool_job_ids"] = json.loads(d.get("spool_job_ids_json") or "[]")
                except ValueError:
                    d["spool_job_ids"] = []
                out.append(d)
            return out

    def list_print_attempts(self, batch_id: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        with self._lock:
            if batch_id:
                rows = self._conn.execute(
                    "SELECT * FROM print_attempts WHERE batch_id = ? ORDER BY seq_in_batch ASC LIMIT ?",
                    (batch_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM print_attempts ORDER BY created_at DESC, seq_in_batch ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def recover_interrupted_batches(self) -> list[dict[str, Any]]:
        """启动恢复：扫描所有停留在 submitting 的批次/尝试/页面，统一转为 unknown 并取消默认勾选。

        绝不自动重打，返回所有待人工核对的批次列表。
        """
        now = _now_str()
        recovered_ids: list[str] = []
        with self.batch_transaction() as conn:
            submitting_batches = conn.execute(
                "SELECT batch_id FROM print_batches WHERE status = 'submitting' ORDER BY created_at ASC"
            ).fetchall()
            for b_row in submitting_batches:
                bid = str(b_row["batch_id"])
                recovered_ids.append(bid)
                conn.execute(
                    """
                    UPDATE print_batches
                    SET status = 'unknown',
                        error_message = CASE WHEN error_message = '' THEN '进程异常中断，出纸结果未知，需人工核对' ELSE error_message END,
                        updated_at = ?
                    WHERE batch_id = ?
                    """,
                    (now, bid),
                )
                att_rows = conn.execute(
                    "SELECT attempt_id, page_id FROM print_attempts WHERE batch_id = ? AND status = 'submitting'",
                    (bid,),
                ).fetchall()
                conn.execute(
                    """
                    UPDATE print_attempts
                    SET status = 'unknown',
                        error_message = CASE WHEN error_message = '' THEN '进程中断状态未知' ELSE error_message END,
                        updated_at = ?
                    WHERE batch_id = ? AND status = 'submitting'
                    """,
                    (now, bid),
                )
                for a_row in att_rows:
                    pid = str(a_row["page_id"])
                    p_row = conn.execute(
                        "SELECT parsed_snapshot_json FROM pages WHERE page_id = ?",
                        (pid,),
                    ).fetchone()
                    if p_row is not None:
                        try:
                            snap = json.loads(p_row["parsed_snapshot_json"] or "{}")
                        except ValueError:
                            snap = {}
                        reasons = list(snap.get("review_reasons") or [])
                        if "上次打印中断状态未知" not in reasons:
                            reasons.append("上次打印中断状态未知")
                        snap["review_reasons"] = reasons
                        snap["needs_review"] = True
                        snap["print_status"] = "中断未知（需人工核对）"
                        conn.execute(
                            """
                            UPDATE pages
                            SET batch_state = 'unknown',
                                selected = 0,
                                last_batch_id = ?,
                                last_attempt_id = ?,
                                parsed_snapshot_json = ?,
                                updated_at = ?
                            WHERE page_id = ?
                            """,
                            (bid, str(a_row["attempt_id"]), json.dumps(snap, ensure_ascii=False), now, pid),
                        )

        return [b for bid in recovered_ids if (b := self.get_print_batch(bid)) is not None]

    def reconcile_batch(
        self,
        batch_id: str,
        resolution: str,
        *,
        attempt_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """按 batch_id（或指定 attempt_ids）人工核对中断未知批次。

        resolution:
        - "confirmed": 人工确认已出纸 -> 置 attempts/pages 为 confirmed，补记 waybill_history print_count + 1
        - "not_printed": 人工确认未出纸 -> 置 attempts 为 failed，pages 恢复为 pending（selected=0，由操作员手动重勾），绝不自动重打
        """
        res_norm = (resolution or "").strip().lower()
        if res_norm not in ("confirmed", "not_printed"):
            raise ValueError(f"不支持的对账结论: {resolution}（仅支持 confirmed / not_printed）")

        batch = self.get_print_batch(batch_id)
        if batch is None:
            raise KeyError(f"未找到打印批次: {batch_id}")

        target_att_set = set(attempt_ids) if attempt_ids is not None else None
        now = _now_str()
        printer_name = str(batch.get("printer_name") or "")
        reconciled_pages: list[str] = []
        confirmed_file_hashes: list[str] = []

        with self.batch_transaction() as conn:
            for att in batch["attempts"]:
                aid = str(att["attempt_id"])
                pid = str(att["page_id"])
                if target_att_set is not None and aid not in target_att_set:
                    continue

                reconciled_pages.append(pid)
                p_row = conn.execute("SELECT * FROM pages WHERE page_id = ?", (pid,)).fetchone()
                snap: dict[str, Any] = {}
                if p_row is not None:
                    try:
                        snap = json.loads(p_row["parsed_snapshot_json"] or "{}")
                    except ValueError:
                        snap = {}
                reasons = [r for r in (snap.get("review_reasons") or []) if r != "上次打印中断状态未知"]

                if res_norm == "confirmed":
                    prev_att_status = str(att.get("status") or "").strip().lower()
                    conn.execute(
                        "UPDATE print_attempts SET status = 'confirmed', error_message = '', updated_at = ? WHERE attempt_id = ?",
                        (now, aid),
                    )
                    snap["review_reasons"] = reasons
                    snap["needs_review"] = bool(reasons)
                    snap["print_status"] = "已确认出纸"
                    if p_row is not None:
                        conn.execute(
                            """
                            UPDATE pages
                            SET batch_state = 'confirmed',
                                selected = 0,
                                parsed_snapshot_json = ?,
                                updated_at = ?
                            WHERE page_id = ?
                            """,
                            (json.dumps(snap, ensure_ascii=False), now, pid),
                        )
                        fhash = str(p_row["file_hash"] or "")
                        if fhash:
                            confirmed_file_hashes.append(fhash)
                        # 仅当此前尝试尚未计入提交次数（如崩溃中断 unknown/submitting/failed）时补记 print_count，
                        # 防止正常 submitted -> confirmed 对账造成 print_count 双重累加
                        if prev_att_status not in (BATCH_STATE_SUBMITTED, BATCH_STATE_CONFIRMED):
                            tn = str(snap.get("tracking_no") or "").strip()
                            if is_valid_tracking_no(tn):
                                self._increment_history_print_count_in_tx(
                                    conn,
                                    tracking_no=tn,
                                    carrier=str(snap.get("carrier") or ""),
                                    source_file=str(p_row["source_file"] or ""),
                                    source_hash=fhash,
                                    page_index=int(p_row["page_index"] or 0),
                                    page_id=pid,
                                    history_row_id=int(snap.get("history_row_id") or 0),
                                    received_at=str(snap.get("received_at") or now),
                                    printed_at=now,
                                    printer_name=printer_name,
                                )
                else:
                    # not_printed: 允许人工重新勾选重打，但保持 selected=0 绝不自动重打
                    conn.execute(
                        """
                        UPDATE print_attempts
                        SET status = 'failed', error_message = '人工核对确认未出纸', updated_at = ?
                        WHERE attempt_id = ?
                        """,
                        (now, aid),
                    )
                    snap["review_reasons"] = reasons
                    snap["needs_review"] = bool(reasons)
                    snap["print_status"] = "待打印（已核对未出纸）"
                    if p_row is not None:
                        conn.execute(
                            """
                            UPDATE pages
                            SET batch_state = 'pending',
                                selected = 0,
                                parsed_snapshot_json = ?,
                                updated_at = ?
                            WHERE page_id = ?
                            """,
                            (json.dumps(snap, ensure_ascii=False), now, pid),
                        )

            if confirmed_file_hashes:
                self.mark_source_files_printed(confirmed_file_hashes)

            # 重新汇总批次状态
            att_statuses = [
                str(r["status"])
                for r in conn.execute(
                    "SELECT status FROM print_attempts WHERE batch_id = ?",
                    (batch_id,),
                ).fetchall()
            ]
            if all(s == BATCH_STATE_CONFIRMED for s in att_statuses):
                new_batch_status = BATCH_STATE_CONFIRMED
            elif all(s == BATCH_STATE_FAILED for s in att_statuses):
                new_batch_status = BATCH_STATE_FAILED
            elif any(s == BATCH_STATE_UNKNOWN for s in att_statuses):
                new_batch_status = BATCH_STATE_UNKNOWN
            else:
                new_batch_status = "partial_failed"

            conn.execute(
                "UPDATE print_batches SET status = ?, updated_at = ? WHERE batch_id = ?",
                (new_batch_status, now, batch_id),
            )
            self.add_operation_log(
                "print_reconcile",
                item_count=len(reconciled_pages),
                batch_id=batch_id,
                printer_name=printer_name,
                status=new_batch_status,
                summary=(
                    f"批次人工对账：已确认出纸（{len(reconciled_pages)} 单 · 打印机：{printer_name}）"
                    if res_norm == "confirmed"
                    else f"批次人工对账：确认未出纸，已恢复待打队列（{len(reconciled_pages)} 单 · 打印机：{printer_name}）"
                ),
                meta={"resolution": res_norm, "reconciled_count": len(reconciled_pages)},
                created_at=now,
            )

        updated = self.get_print_batch(batch_id) or {}
        updated["resolution"] = res_norm
        updated["reconciled_page_ids"] = reconciled_pages
        return updated

    # ------------------------------------------------------------------
    # 运单号历史查询与写入（严格仅用经校验的真实 tracking_no）
    # ------------------------------------------------------------------
    def _increment_history_print_count_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        tracking_no: str,
        carrier: str,
        source_file: str,
        source_hash: str,
        page_index: int,
        page_id: str,
        history_row_id: int,
        received_at: str,
        printed_at: str,
        printer_name: str,
    ) -> None:
        tn = (tracking_no or "").strip()
        if not is_valid_tracking_no(tn):
            return
        if history_row_id > 0:
            cur = conn.execute(
                """
                UPDATE waybill_history
                SET printed_at = ?, printer_name = ?, print_count = print_count + 1
                WHERE id = ? AND tracking_no = ?
                """,
                (printed_at, printer_name, history_row_id, tn),
            )
            if cur.rowcount and cur.rowcount > 0:
                return
        if page_id:
            row = conn.execute(
                "SELECT id FROM waybill_history WHERE page_id = ? AND tracking_no = ? ORDER BY id DESC LIMIT 1",
                (page_id, tn),
            ).fetchone()
            if row is not None:
                conn.execute(
                    """
                    UPDATE waybill_history
                    SET printed_at = ?, printer_name = ?, print_count = print_count + 1
                    WHERE id = ?
                    """,
                    (printed_at, printer_name, int(row["id"])),
                )
                return
        conn.execute(
            """
            INSERT INTO waybill_history
                (tracking_no, carrier, source_file, source_hash, page_index, page_id, received_at, printed_at, printer_name, print_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (tn, carrier, source_file, source_hash, int(page_index or 0), page_id, received_at, printed_at, printer_name),
        )

    def query_tracking_summary(self, tracking_no: str) -> TrackingHistorySummary | None:
        tn = (tracking_no or "").strip()
        if not tn or not is_valid_tracking_no(tn):
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS seen_count,
                    COALESCE(SUM(print_count), 0) AS total_prints,
                    MIN(received_at) AS first_received_at,
                    MIN(CASE WHEN printed_at <> '' THEN printed_at END) AS first_printed_at,
                    MAX(CASE WHEN printed_at <> '' THEN printed_at END) AS last_printed_at
                FROM waybill_history
                WHERE tracking_no = ?
                """,
                (tn,),
            ).fetchone()
            if not row or int(row["seen_count"] or 0) == 0:
                return None

            last_printer_row = self._conn.execute(
                """
                SELECT printer_name FROM waybill_history
                WHERE tracking_no = ? AND printer_name <> ''
                ORDER BY printed_at DESC, id DESC LIMIT 1
                """,
                (tn,),
            ).fetchone()

            return TrackingHistorySummary(
                tracking_no=tn,
                seen_count=int(row["seen_count"] or 0),
                print_count=int(row["total_prints"] or 0),
                first_received_at=str(row["first_received_at"] or ""),
                first_printed_at=str(row["first_printed_at"] or ""),
                last_printed_at=str(row["last_printed_at"] or ""),
                last_printer=str(last_printer_row["printer_name"]) if last_printer_row else "",
            )

    def query_tracking_summaries_bulk(self, tracking_nos: Sequence[str]) -> dict[str, TrackingHistorySummary]:
        """批量查询多个合法运单号的历史摘要，避免导入 500 单时 N+1 次查库。"""
        valid_tns = list(dict.fromkeys(tn.strip() for tn in tracking_nos if tn and is_valid_tracking_no(tn.strip())))
        if not valid_tns:
            return {}
        result: dict[str, TrackingHistorySummary] = {}
        with self._lock:
            # 分块查询避免超过 SQLite SQLITE_MAX_VARIABLE_NUMBER
            for start in range(0, len(valid_tns), 400):
                chunk = valid_tns[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT
                        tracking_no,
                        COUNT(*) AS seen_count,
                        COALESCE(SUM(print_count), 0) AS total_prints,
                        MIN(received_at) AS first_received_at,
                        MIN(CASE WHEN printed_at <> '' THEN printed_at END) AS first_printed_at,
                        MAX(CASE WHEN printed_at <> '' THEN printed_at END) AS last_printed_at
                    FROM waybill_history
                    WHERE tracking_no IN ({placeholders})
                    GROUP BY tracking_no
                    """,
                    chunk,
                ).fetchall()
                printer_rows = self._conn.execute(
                    f"""
                    SELECT tracking_no, printer_name
                    FROM waybill_history
                    WHERE tracking_no IN ({placeholders}) AND printer_name <> ''
                    ORDER BY printed_at DESC, id DESC
                    """,
                    chunk,
                ).fetchall()
                last_printer_map: dict[str, str] = {}
                for pr in printer_rows:
                    tn_k = str(pr["tracking_no"])
                    if tn_k not in last_printer_map:
                        last_printer_map[tn_k] = str(pr["printer_name"])

                for row in rows:
                    tn_k = str(row["tracking_no"])
                    result[tn_k] = TrackingHistorySummary(
                        tracking_no=tn_k,
                        seen_count=int(row["seen_count"] or 0),
                        print_count=int(row["total_prints"] or 0),
                        first_received_at=str(row["first_received_at"] or ""),
                        first_printed_at=str(row["first_printed_at"] or ""),
                        last_printed_at=str(row["last_printed_at"] or ""),
                        last_printer=last_printer_map.get(tn_k, ""),
                    )
        return result

    def record_received(
        self,
        *,
        tracking_no: str,
        carrier: str = "",
        source_file: str = "",
        source_hash: str = "",
        page_index: int = 0,
        page_id: str = "",
        received_at: str | None = None,
    ) -> int:
        """记录收单历史。严格拒绝空单号、分拣码、URL 等非法运单号。"""
        tn = (tracking_no or "").strip()
        if not is_valid_tracking_no(tn):
            return 0
        ts = received_at or _now_str()
        with self.batch_transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO waybill_history
                    (tracking_no, carrier, source_file, source_hash, page_index, page_id, received_at, printed_at, printer_name, print_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 0)
                """,
                (
                    tn,
                    carrier or "",
                    source_file or "",
                    source_hash or "",
                    int(page_index or 0),
                    page_id or "",
                    ts,
                ),
            )
            return int(cur.lastrowid or 0)

    def record_received_batch(self, records: Sequence[WaybillRecord], *, received_at: str | None = None) -> int:
        """单事务批量写入收单历史与 pages 快照（500 单仅 1 次 SQLite 事务）。"""
        ts = received_at or _now_str()
        inserted = 0
        with self.batch_transaction():
            for idx, rec in enumerate(records, start=1):
                pid = ensure_record_page_id(rec)
                if not rec.received_at:
                    rec.received_at = ts
                tn = (rec.tracking_no or "").strip()
                if is_valid_tracking_no(tn):
                    rec.history_row_id = self.record_received(
                        tracking_no=tn,
                        carrier=rec.carrier,
                        source_file=rec.source_file,
                        source_hash=rec.file_sha256 or rec.source_hash,
                        page_index=rec.page_index,
                        page_id=pid,
                        received_at=rec.received_at,
                    )
                    inserted += 1
                self.upsert_page(rec, sort_order=float(rec.seq or rec.orig_order or idx), is_active=True)
        return inserted

    def record_printed_batch(
        self,
        records: Sequence[Any],
        printer_name: str,
        printed_at: str | None = None,
    ) -> None:
        """记录批次打印：优先按 history_row_id / page_id 更新，严格仅写入合法运单号，并标记原件为 printed。"""
        ts = printed_at or _now_str()
        file_hashes: list[str] = []
        with self.batch_transaction() as conn:
            for rec in records:
                tn = (getattr(rec, "tracking_no", "") or "").strip()
                fhash = (getattr(rec, "file_sha256", "") or getattr(rec, "source_hash", "") or "").strip()
                if fhash:
                    file_hashes.append(fhash)
                if not is_valid_tracking_no(tn):
                    continue
                self._increment_history_print_count_in_tx(
                    conn,
                    tracking_no=tn,
                    carrier=getattr(rec, "carrier", "") or "",
                    source_file=getattr(rec, "source_file", "") or "",
                    source_hash=fhash,
                    page_index=int(getattr(rec, "page_index", 0) or 0),
                    page_id=getattr(rec, "page_id", "") or "",
                    history_row_id=int(getattr(rec, "history_row_id", 0) or 0),
                    received_at=getattr(rec, "received_at", "") or ts,
                    printed_at=ts,
                    printer_name=printer_name,
                )
            if file_hashes:
                self.mark_source_files_printed(file_hashes)

    def list_recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM waybill_history ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def cleanup_confirmed_originals(
        self,
        inbox_dir: str | Path,
        retention_days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """安全清理 N 天前「全部关联页均已 confirmed 出纸」的 inbox 原件文件。

        安全铁律：
        1. 仅限 inbox_dir 目录内的文件，绝不触碰外部目录或任意非原件文件；
        2. 只要该文件存在任何未确认页（pending / submitted / failed / unknown）或待核页，绝不删除；
        3. 同时校验数据库最新确认时间与文件 mtime 均早于 cutoff，避免误删近期重载文件；
        4. 删除后保留 history.sqlite 历史台账与统计记录，仅将关联页置为 is_active=0。
        """
        days = max(1, int(retention_days))
        inbox_root = Path(inbox_dir).resolve()
        ref_now = now or datetime.now()
        cutoff_dt = ref_now - timedelta(days=days)
        cutoff_str = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
        cutoff_ts = cutoff_dt.timestamp()

        candidates: list[dict[str, Any]] = []
        skipped_unconfirmed = 0

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    sf.file_hash,
                    sf.file_name,
                    sf.file_path,
                    COUNT(p.page_id) AS total_pages,
                    SUM(CASE WHEN p.batch_state = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_pages,
                    MAX(p.updated_at) AS last_updated_at
                FROM source_files sf
                LEFT JOIN pages p ON p.file_hash = sf.file_hash
                GROUP BY sf.file_hash, sf.file_name, sf.file_path
                """
            ).fetchall()

        for r in rows:
            total_p = int(r["total_pages"] or 0)
            conf_p = int(r["confirmed_pages"] or 0)
            last_upd = str(r["last_updated_at"] or "")
            raw_path = str(r["file_path"] or "").strip()
            if total_p <= 0 or conf_p != total_p:
                skipped_unconfirmed += 1
                continue
            if not last_upd or last_upd >= cutoff_str:
                continue
            if not raw_path:
                continue
            try:
                fpath = Path(raw_path).resolve()
                fpath.relative_to(inbox_root)
            except (OSError, ValueError):
                continue
            if not fpath.is_file():
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            if st.st_mtime >= cutoff_ts:
                continue
            candidates.append(
                {
                    "file_hash": str(r["file_hash"]),
                    "file_name": fpath.name,
                    "file_path": str(fpath),
                    "size_bytes": int(st.st_size),
                    "total_pages": total_p,
                    "last_updated_at": last_upd,
                }
            )

        deleted_files: list[str] = []
        freed_bytes = 0
        errors: list[str] = []
        deleted_hashes: list[str] = []

        if not dry_run and candidates:
            for item in candidates:
                fp = Path(item["file_path"])
                try:
                    fp.unlink()
                    deleted_files.append(item["file_name"])
                    freed_bytes += item["size_bytes"]
                    deleted_hashes.append(item["file_hash"])
                except OSError as exc:
                    errors.append(f"{item['file_name']}: {exc}")

            if deleted_hashes:
                placeholders = ",".join("?" for _ in deleted_hashes)
                now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
                with self.batch_transaction() as conn:
                    conn.execute(
                        f"UPDATE pages SET is_active = 0, updated_at = ? WHERE file_hash IN ({placeholders})",
                        [now_str, *deleted_hashes],
                    )
        else:
            freed_bytes = sum(c["size_bytes"] for c in candidates)

        return {
            "dry_run": bool(dry_run),
            "retention_days": days,
            "cutoff": cutoff_str,
            "candidate_count": len(candidates),
            "deleted_count": len(deleted_files),
            "freed_bytes": freed_bytes,
            "deleted_files": deleted_files,
            "candidates": candidates,
            "skipped_unconfirmed": skipped_unconfirmed,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # 任务三：零 PII 结构化操作日志（铁律：绝不记录排序/拖拽/分组/勾选日志）
    # ------------------------------------------------------------------
    def add_operation_log(
        self,
        event_type: str,
        *,
        item_count: int = 0,
        batch_id: str = "",
        printer_name: str = "",
        status: str = "",
        summary: str = "",
        meta: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> int:
        """写入一条结构化操作日志（精确到秒，严格零 PII）。"""
        ts = (created_at or _now_str()).strip()
        et = (event_type or "maintenance").strip().lower()
        clean_summary = redact_free_text(str(summary or "")).strip()
        clean_meta = _sanitize_meta_dict(meta)
        with self.batch_transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO operation_logs (
                    created_at, event_type, item_count, batch_id,
                    printer_name, status, summary, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    et,
                    max(0, int(item_count or 0)),
                    str(batch_id or "").strip(),
                    str(printer_name or "").strip(),
                    str(status or "").strip(),
                    clean_summary,
                    json.dumps(clean_meta, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid or 0)

    def count_operation_logs(self, *, event_type: str | None = None) -> int:
        with self._lock:
            if event_type:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM operation_logs WHERE event_type = ?",
                    (event_type.strip().lower(),),
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM operation_logs").fetchone()
            return int(row["cnt"] or 0) if row else 0

    def list_operation_logs(
        self,
        *,
        category: str = "all",
        keyword: str = "",
        limit: int = 400,
    ) -> list[dict[str, Any]]:
        """查询操作日志并关联批次实时对账状态（支持分类筛选与关键词搜索）。"""
        cat = (category or "all").strip().lower()
        where_clauses: list[str] = []
        params: list[Any] = []
        if cat != "all" and cat in OP_LOG_CATEGORY_EVENT_TYPES:
            etypes = OP_LOG_CATEGORY_EVENT_TYPES[cat]
            placeholders = ",".join("?" for _ in etypes)
            where_clauses.append(f"ol.event_type IN ({placeholders})")
            params.extend(etypes)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        sql = f"""
            SELECT
                ol.id,
                ol.created_at,
                ol.event_type,
                ol.item_count,
                ol.batch_id,
                ol.printer_name,
                ol.status,
                ol.summary,
                ol.meta_json,
                pb.status AS batch_status,
                pb.verify_status AS batch_verify_status,
                pb.verify_detail AS batch_verify_detail,
                pb.channel AS batch_channel,
                pb.total_pages AS batch_total_pages,
                pb.spool_job_ids_json AS batch_spool_job_ids_json,
                pb.error_message AS batch_error_message,
                pb.reprint_of_batch_id AS batch_reprint_of_batch_id
            FROM operation_logs ol
            LEFT JOIN print_batches pb ON ol.batch_id <> '' AND pb.batch_id = ol.batch_id
            {where_sql}
            ORDER BY ol.created_at DESC, ol.id DESC
            LIMIT ?
        """
        params.append(max(1, int(limit or 400)))

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        tokens = [t for t in (keyword or "").strip().lower().split() if t]
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta_json") or "{}")
            except ValueError:
                d["meta"] = {}
            try:
                d["batch_spool_job_ids"] = json.loads(d.get("batch_spool_job_ids_json") or "[]")
            except ValueError:
                d["batch_spool_job_ids"] = []
            if tokens:
                blob = " ".join(
                    [
                        str(d.get("created_at") or ""),
                        str(d.get("event_type") or ""),
                        str(d.get("batch_id") or ""),
                        str(d.get("printer_name") or ""),
                        str(d.get("status") or ""),
                        str(d.get("batch_status") or ""),
                        str(d.get("batch_verify_status") or ""),
                        str(d.get("batch_verify_detail") or ""),
                        str(d.get("summary") or ""),
                    ]
                ).lower()
                if not all(tok in blob for tok in tokens):
                    continue
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # 任务三/四：批次核验状态更新、最近批次查询与无损原序读取
    # ------------------------------------------------------------------
    def update_batch_verification(
        self,
        batch_id: str,
        *,
        verify_status: str,
        verify_detail: str = "",
        spool_job_ids: Sequence[int] | None = None,
        log_event: bool = True,
    ) -> dict[str, Any] | None:
        """更新批次的渲染/Spooler 核验状态与作业号，并可选写入操作日志。"""
        bid = (batch_id or "").strip()
        if not bid:
            return None
        now = _now_str()
        vstat = (verify_status or "").strip().lower()
        vdetail = redact_free_text(str(verify_detail or "")).strip()

        with self.batch_transaction() as conn:
            row = conn.execute("SELECT * FROM print_batches WHERE batch_id = ?", (bid,)).fetchone()
            if row is None:
                return None
            jids_json = (
                json.dumps([int(x) for x in spool_job_ids if int(x) > 0], ensure_ascii=False)
                if spool_job_ids is not None
                else str(row["spool_job_ids_json"] or "[]")
            )
            conn.execute(
                """
                UPDATE print_batches
                SET verify_status = ?, verify_detail = ?, spool_job_ids_json = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (vstat, vdetail, jids_json, now, bid),
            )
            if log_event:
                is_err = vstat in ("verify_failed", "printer_fault", "spooler_error", "job_cancelled", "render_failed", "failed")
                et = "print_error" if is_err else "print_verify"
                pname = str(row["printer_name"] or "")
                pages = int(row["total_pages"] or 0)
                channel = str(row["channel"] or "").upper()
                try:
                    jids_list = json.loads(jids_json)
                except ValueError:
                    jids_list = []
                jid_txt = f" · JobId={','.join(str(x) for x in jids_list)}" if jids_list else ""
                summary = f"打印机：{pname} [{channel}]{jid_txt} · {vdetail or ('核验完成' if not is_err else '打印异常')}"
                self.add_operation_log(
                    et,
                    item_count=pages,
                    batch_id=bid,
                    printer_name=pname,
                    status=vstat or str(row["status"] or ""),
                    summary=summary,
                    meta={"channel": channel, "spool_job_ids": jids_list, "verify_status": vstat},
                    created_at=now,
                )
        return self.get_print_batch(bid)

    def get_latest_printable_batch(self, *, exclude_reverted: bool = True) -> dict[str, Any] | None:
        """获取最近一次已打印/已核验批次（供主工作台工具栏「最近批次错打处理」直达入口）。"""
        with self._lock:
            if exclude_reverted:
                row = self._conn.execute(
                    """
                    SELECT batch_id FROM print_batches
                    WHERE status NOT IN ('reverted')
                    ORDER BY created_at DESC LIMIT 1
                    """
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT batch_id FROM print_batches ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
        if row is None:
            return None
        return self.get_print_batch(str(row["batch_id"]))

    def _row_to_waybill_record(self, row: sqlite3.Row, seq: int = 1) -> WaybillRecord:
        snap: dict[str, Any] = {}
        overrides: dict[str, Any] = {}
        try:
            snap = json.loads(row["parsed_snapshot_json"] or "{}")
        except ValueError:
            snap = {}
        try:
            overrides = json.loads(row["manual_overrides_json"] or "{}")
        except ValueError:
            overrides = {}
        merged = {**snap, **overrides}
        raw_items = merged.get("items")
        if raw_items is None:
            try:
                raw_items = json.loads(row["items_json"] or "[]")
            except (ValueError, KeyError):
                raw_items = []
        items_list: list[ProductItem] = []
        if isinstance(raw_items, list):
            for it in raw_items:
                if isinstance(it, (ProductItem, dict)):
                    items_list.append(ProductItem.from_dict(it))
        order_remark_val = merged.get("order_remark")
        if order_remark_val is None:
            try:
                order_remark_val = row["order_remark"] or ""
            except KeyError:
                order_remark_val = ""
        return WaybillRecord(
            seq=seq,
            source_file=str(row["source_file"] or ""),
            page=int(row["page_index"] or 0) or "",
            page_index=int(row["page_index"] or 0),
            source_path=str(row["source_path"] or ""),
            source_job=str(row["source_job"] or ""),
            source_format=str(row["source_format"] or "XPS"),
            raw_lang=str(row["raw_lang"] or ""),
            file_sha256=str(row["file_hash"] or ""),
            source_hash=str(row["file_hash"] or ""),
            page_id=str(row["page_id"]),
            selected=bool(row["selected"]),
            batch_state=str(row["batch_state"] or BATCH_STATE_PENDING),
            last_batch_id=str(row["last_batch_id"] or ""),
            last_attempt_id=str(row["last_attempt_id"] or ""),
            carrier=str(merged.get("carrier", "")),
            tracking_no=str(merged.get("tracking_no", "")),
            three_seg_code=str(merged.get("three_seg_code", "")),
            province=str(merged.get("province", "")),
            city=str(merged.get("city", "")),
            transit_hub=str(merged.get("transit_hub", "")),
            privacy_phone=str(merged.get("privacy_phone", "")),
            recipient=str(merged.get("recipient", "")),
            address=str(merged.get("address", "")),
            product_info=str(merged.get("product_info", "")),
            print_time=str(merged.get("print_time", "")),
            remark=str(merged.get("remark", "")),
            sku=str(merged.get("sku", "")),
            erp_product=str(merged.get("erp_product", "")),
            erp_qty=str(merged.get("erp_qty", "")),
            erp_remark=str(merged.get("erp_remark", "")),
            received_at=str(merged.get("received_at", "")),
            orig_order=int(merged.get("orig_order", seq) or seq),
            print_status=str(merged.get("print_status", "待打印")),
            is_duplicate=bool(merged.get("is_duplicate", False)),
            duplicate_count=int(merged.get("duplicate_count", 1) or 1),
            duplicate_info=str(merged.get("duplicate_info", "")),
            duplicate_kind=str(merged.get("duplicate_kind", DUPLICATE_KIND_NONE)),
            parse_method=str(merged.get("parse_method", "xps-text")),
            review_reasons=list(merged.get("review_reasons", []) or []),
            needs_review=bool(merged.get("needs_review", False)),
            is_archived_reloaded=bool(merged.get("is_archived_reloaded", False)),
            history_row_id=int(merged.get("history_row_id", 0) or 0),
            items=items_list,
            order_remark=str(order_remark_val or ""),
            manual_verified=bool(merged.get("manual_verified", False)),
            piece_index=int(merged.get("piece_index", 0) or 0),
            piece_total=int(merged.get("piece_total", 0) or 0),
            is_multi_piece=bool(merged.get("is_multi_piece", False)),
        )

    def get_batch_records(self, batch_id: str) -> list[WaybillRecord]:
        """按批次原始 locked_page_ids 顺序恢复完整 WaybillRecord 列表（支持已归档到 completed_tasks 的页）。"""
        batch = self.get_print_batch(batch_id)
        if batch is None:
            return []
        locked_ids = [str(x) for x in (batch.get("locked_page_ids") or []) if x]
        if not locked_ids:
            return []

        records: list[WaybillRecord] = []
        with self._lock:
            for seq, pid in enumerate(locked_ids, start=1):
                p_row = self._conn.execute("SELECT * FROM pages WHERE page_id = ?", (pid,)).fetchone()
                if p_row is not None:
                    records.append(self._row_to_waybill_record(p_row, seq=seq))
                    continue
                ct_row = self._conn.execute("SELECT * FROM completed_tasks WHERE page_id = ?", (pid,)).fetchone()
                if ct_row is not None:
                    records.append(self.completed_task_to_waybill_record(dict(ct_row), seq=seq))
        return records

    # ------------------------------------------------------------------
    # 任务四：打印台账「已完成任务」（completed_tasks）持久化、搜索、重打与按天清理
    # ------------------------------------------------------------------
    def archive_pages_to_completed(
        self,
        records: Sequence[WaybillRecord],
        *,
        batch_id: str = "",
        printer_name: str = "",
        completed_at: str | None = None,
        log_event: bool = True,
    ) -> list[dict[str, Any]]:
        """将已打印面单归档至「完成任务」（completed_tasks），从待打工作台移出并写入操作日志。"""
        recs = list(records)
        if not recs:
            return []
        ts = (completed_at or _now_str()).strip()
        bid = str(batch_id or "").strip()
        pname = str(printer_name or "").strip()
        archived_rows: list[dict[str, Any]] = []

        with self.batch_transaction() as conn:
            for idx, rec in enumerate(recs, start=1):
                pid = ensure_record_page_id(rec)
                eff_bid = bid or str(rec.last_batch_id or "")
                eff_printer = pname
                if not eff_printer and eff_bid:
                    brow = conn.execute(
                        "SELECT printer_name FROM print_batches WHERE batch_id = ?", (eff_bid,)
                    ).fetchone()
                    if brow is not None:
                        eff_printer = str(brow["printer_name"] or "")

                # 读取打印次数与原始 sort_order
                orig_sort = float(rec.seq or rec.orig_order or idx)
                p_row = conn.execute("SELECT sort_order FROM pages WHERE page_id = ?", (pid,)).fetchone()
                if p_row is not None and p_row["sort_order"] is not None:
                    orig_sort = float(p_row["sort_order"])

                print_cnt = 1
                tn = (rec.tracking_no or "").strip()
                if tn and is_valid_tracking_no(tn):
                    hrow = conn.execute(
                        "SELECT COALESCE(SUM(print_count), 0) AS total_p FROM waybill_history WHERE page_id = ? OR (tracking_no = ? AND source_hash = ?)",
                        (pid, tn, rec.file_sha256 or rec.source_hash or ""),
                    ).fetchone()
                    if hrow is not None and int(hrow["total_p"] or 0) > 0:
                        print_cnt = int(hrow["total_p"])
                existing_ct = conn.execute(
                    "SELECT print_count FROM completed_tasks WHERE page_id = ?", (pid,)
                ).fetchone()
                if existing_ct is not None:
                    print_cnt = max(print_cnt, int(existing_ct["print_count"] or 1))

                prod_summary, safe_items = _format_completed_product_summary(rec)
                safe_remark = redact_free_text(rec.order_remark or "").strip()
                # 严格零 PII 快照（绝不保存收件人、电话、详址）
                safe_snap = self._record_to_snapshot(rec)
                safe_snap["recipient"] = ""
                safe_snap["privacy_phone"] = ""
                safe_snap["address"] = ""
                safe_snap["product_info"] = prod_summary
                safe_snap["items"] = safe_items
                safe_snap["order_remark"] = safe_remark
                safe_snap["print_status"] = "已打印"

                row_payload = {
                    "page_id": pid,
                    "batch_id": eff_bid,
                    "completed_at": ts,
                    "printer_name": eff_printer,
                    "carrier": str(rec.carrier or "").strip(),
                    "tracking_no": tn,
                    "three_seg_code": str(rec.three_seg_code or "").strip(),
                    "province": str(rec.province or "").strip(),
                    "city": str(rec.city or "").strip(),
                    "product_summary": prod_summary,
                    "items_json": json.dumps(safe_items, ensure_ascii=False),
                    "order_remark": safe_remark,
                    "print_count": print_cnt,
                    "source_file": str(rec.source_file or ""),
                    "source_path": str(rec.source_path or ""),
                    "file_hash": str(rec.file_sha256 or rec.source_hash or ""),
                    "source_format": str(rec.source_format or "XPS"),
                    "raw_lang": str(rec.raw_lang or ""),
                    "page_index": int(rec.page_index or 0),
                    "orig_sort_order": orig_sort,
                    "safe_snapshot_json": json.dumps(safe_snap, ensure_ascii=False),
                }
                search_blob = _build_completed_search_blob(row_payload, safe_items)

                conn.execute(
                    """
                    INSERT INTO completed_tasks (
                        page_id, batch_id, completed_at, printer_name,
                        carrier, tracking_no, three_seg_code, province, city,
                        product_summary, items_json, order_remark, print_count,
                        source_file, source_path, file_hash, source_format, raw_lang,
                        page_index, orig_sort_order, safe_snapshot_json, search_blob
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(page_id) DO UPDATE SET
                        batch_id = excluded.batch_id,
                        completed_at = excluded.completed_at,
                        printer_name = excluded.printer_name,
                        carrier = excluded.carrier,
                        tracking_no = excluded.tracking_no,
                        three_seg_code = excluded.three_seg_code,
                        province = excluded.province,
                        city = excluded.city,
                        product_summary = excluded.product_summary,
                        items_json = excluded.items_json,
                        order_remark = excluded.order_remark,
                        print_count = excluded.print_count,
                        source_file = excluded.source_file,
                        source_path = excluded.source_path,
                        file_hash = excluded.file_hash,
                        source_format = excluded.source_format,
                        raw_lang = excluded.raw_lang,
                        page_index = excluded.page_index,
                        orig_sort_order = excluded.orig_sort_order,
                        safe_snapshot_json = excluded.safe_snapshot_json,
                        search_blob = excluded.search_blob
                    """,
                    (
                        row_payload["page_id"],
                        row_payload["batch_id"],
                        row_payload["completed_at"],
                        row_payload["printer_name"],
                        row_payload["carrier"],
                        row_payload["tracking_no"],
                        row_payload["three_seg_code"],
                        row_payload["province"],
                        row_payload["city"],
                        row_payload["product_summary"],
                        row_payload["items_json"],
                        row_payload["order_remark"],
                        row_payload["print_count"],
                        row_payload["source_file"],
                        row_payload["source_path"],
                        row_payload["file_hash"],
                        row_payload["source_format"],
                        row_payload["raw_lang"],
                        row_payload["page_index"],
                        row_payload["orig_sort_order"],
                        row_payload["safe_snapshot_json"],
                        search_blob,
                    ),
                )

                # 将 pages 中对应页移出待打工作台（is_active=0，保留已确认态）
                rec.batch_state = BATCH_STATE_CONFIRMED
                rec.print_status = "已打印"
                rec.selected = False
                self.upsert_page(rec, sort_order=orig_sort, is_active=False)

                saved = conn.execute("SELECT * FROM completed_tasks WHERE page_id = ?", (pid,)).fetchone()
                if saved is not None:
                    archived_rows.append(dict(saved))

            if bid:
                conn.execute(
                    """
                    UPDATE print_batches
                    SET status = CASE WHEN status = 'submitted' THEN 'confirmed' ELSE status END,
                        verify_status = 'archived',
                        updated_at = ?
                    WHERE batch_id = ?
                    """,
                    (ts, bid),
                )
                conn.execute(
                    """
                    UPDATE print_attempts
                    SET status = CASE WHEN status = 'submitted' THEN 'confirmed' ELSE status END,
                        updated_at = ?
                    WHERE batch_id = ?
                    """,
                    (ts, bid),
                )

            if log_event:
                self.add_operation_log(
                    "print_archive",
                    item_count=len(archived_rows),
                    batch_id=bid,
                    printer_name=pname,
                    status="archived",
                    summary=f"已将 {len(archived_rows)} 张面单归档移入「完成任务（打印台账）」"
                    + (f"（打印机：{pname}）" if pname else ""),
                    meta={"archived_page_ids": [r["page_id"] for r in archived_rows[:20]]},
                    created_at=ts,
                )

        return archived_rows

    def count_completed_tasks(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM completed_tasks").fetchone()
            return int(row["cnt"] or 0) if row else 0

    def list_completed_carriers(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT carrier FROM completed_tasks WHERE carrier <> '' ORDER BY carrier ASC"
            ).fetchall()
            return [str(r["carrier"]) for r in rows]

    def list_shipping_books(
        self,
        *,
        time_filter: str = "all",
        limit: int = 500,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """按发货日期时间节点（completed_at + batch_id）聚合返回「发货簿」列表（按时间倒序）。"""
        where_clauses: list[str] = []
        params: list[Any] = []
        tf = (time_filter or "all").strip().lower()
        ref_now = now or datetime.now()
        if tf == "today":
            where_clauses.append("completed_at >= ?")
            params.append(ref_now.strftime("%Y-%m-%d") + " 00:00:00")
        elif tf in ("7d", "7days"):
            where_clauses.append("completed_at >= ?")
            params.append((ref_now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"))
        elif tf in ("30d", "30days"):
            where_clauses.append("completed_at >= ?")
            params.append((ref_now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"))

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        sql = f"""
            SELECT * FROM completed_tasks
            {where_sql}
            ORDER BY completed_at DESC, orig_sort_order ASC, id ASC
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        books_map: dict[tuple[str, str], dict[str, Any]] = {}
        books_order: list[tuple[str, str]] = []
        for r in rows:
            d = dict(r)
            cat = str(d.get("completed_at") or "")
            bid = str(d.get("batch_id") or "")
            key = (cat, bid)
            if key not in books_map:
                if len(books_order) >= max(1, int(limit or 500)):
                    continue
                books_order.append(key)
                books_map[key] = {
                    "book_key": f"{cat}|{bid}",
                    "completed_at": cat,
                    "batch_id": bid,
                    "printer_name": str(d.get("printer_name") or ""),
                    "item_count": 0,
                    "printable_count": 0,
                    "carrier_counts": {},
                    "task_ids": [],
                }
            b = books_map[key]
            b["item_count"] += 1
            b["task_ids"].append(int(d.get("id") or 0))
            src_p = str(d.get("source_path") or "").strip()
            if src_p and Path(src_p).is_file():
                b["printable_count"] += 1
            car = str(d.get("carrier") or "待确认").strip() or "待确认"
            b["carrier_counts"][car] = int(b["carrier_counts"].get(car, 0)) + 1

        out: list[dict[str, Any]] = []
        for key in books_order:
            b = books_map[key]
            cc = b.pop("carrier_counts")
            sorted_cc = sorted(cc.items(), key=lambda kv: (-kv[1], kv[0]))
            b["carrier_summary"] = " · ".join(f"{k} {v}单" for k, v in sorted_cc)
            out.append(b)
        return out

    def get_shipping_book_tasks(
        self,
        batch_id: str,
        completed_at: str = "",
    ) -> list[dict[str, Any]]:
        """严格获取指定单个发货簿节点下的全部已完成面单（按原打印顺序排列，绝不跨批次）。"""
        bid = str(batch_id or "").strip()
        cat = str(completed_at or "").strip()
        with self._lock:
            if cat:
                rows = self._conn.execute(
                    """
                    SELECT * FROM completed_tasks
                    WHERE batch_id = ? AND completed_at = ?
                    ORDER BY orig_sort_order ASC, id ASC
                    """,
                    (bid, cat),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM completed_tasks
                    WHERE batch_id = ?
                    ORDER BY orig_sort_order ASC, id ASC
                    """,
                    (bid,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["items"] = json.loads(d.get("items_json") or "[]")
            except ValueError:
                d["items"] = []
            src_p = str(d.get("source_path") or "").strip()
            d["original_exists"] = bool(src_p and Path(src_p).is_file())
            out.append(d)
        return out

    def get_tasks_for_shipping_books(
        self,
        book_keys: Sequence[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """将 1 个或多个勾选的发货簿时间节点（(completed_at, batch_id)）合并为一个有序面单列表用于合并导出。"""
        merged: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        # 按时间先后（或传入顺序）合并，同一发货簿内严格保持原打印顺序
        ordered_keys = sorted(
            [(str(c or "").strip(), str(b or "").strip()) for c, b in book_keys],
            key=lambda x: (x[0], x[1]),
        )
        for cat, bid in ordered_keys:
            for task in self.get_shipping_book_tasks(bid, cat):
                tid = int(task.get("id") or 0)
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    merged.append(task)
        return merged

    def list_completed_tasks(
        self,
        *,
        keyword: str = "",
        carrier: str = "",
        time_filter: str = "all",
        limit: int = 1000,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """查询打印台账中的已完成面单（支持多关键词 AND 模糊搜索、快递筛选、时间筛选）。"""
        where_clauses: list[str] = []
        params: list[Any] = []

        car = (carrier or "").strip()
        if car and car != "全部快递":
            where_clauses.append("carrier = ?")
            params.append(car)

        tf = (time_filter or "all").strip().lower()
        ref_now = now or datetime.now()
        if tf == "today":
            today_prefix = ref_now.strftime("%Y-%m-%d") + " 00:00:00"
            where_clauses.append("completed_at >= ?")
            params.append(today_prefix)
        elif tf in ("7d", "7days"):
            cutoff = (ref_now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            where_clauses.append("completed_at >= ?")
            params.append(cutoff)
        elif tf in ("30d", "30days"):
            cutoff = (ref_now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            where_clauses.append("completed_at >= ?")
            params.append(cutoff)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        sql = f"""
            SELECT * FROM completed_tasks
            {where_sql}
            ORDER BY completed_at DESC, id DESC
            LIMIT ?
        """
        params.append(max(1, int(limit or 1000)))

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        tokens = [t for t in (keyword or "").strip().lower().split() if t]
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if tokens:
                blob = str(d.get("search_blob") or "").lower()
                if not blob:
                    blob = " ".join(
                        [
                            str(d.get("tracking_no") or ""),
                            str(d.get("carrier") or ""),
                            str(d.get("three_seg_code") or ""),
                            str(d.get("province") or ""),
                            str(d.get("city") or ""),
                            str(d.get("product_summary") or ""),
                            str(d.get("items_json") or ""),
                            str(d.get("order_remark") or ""),
                            str(d.get("batch_id") or ""),
                            str(d.get("printer_name") or ""),
                        ]
                    ).lower()
                if not all(tok in blob for tok in tokens):
                    continue
            try:
                d["items"] = json.loads(d.get("items_json") or "[]")
            except ValueError:
                d["items"] = []
            src_p = str(d.get("source_path") or "").strip()
            d["original_exists"] = bool(src_p and Path(src_p).is_file())
            out.append(d)
        return out

    def get_completed_tasks_by_ids(self, task_ids: Sequence[int]) -> list[dict[str, Any]]:
        clean_ids = [int(i) for i in task_ids if int(i) > 0]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM completed_tasks WHERE id IN ({placeholders})",
                clean_ids,
            ).fetchall()
        by_id = {int(r["id"]): dict(r) for r in rows}
        ordered: list[dict[str, Any]] = []
        for tid in clean_ids:
            if tid in by_id:
                d = by_id[tid]
                try:
                    d["items"] = json.loads(d.get("items_json") or "[]")
                except ValueError:
                    d["items"] = []
                src_p = str(d.get("source_path") or "").strip()
                d["original_exists"] = bool(src_p and Path(src_p).is_file())
                ordered.append(d)
        return ordered

    def completed_task_to_waybill_record(self, task_row: dict[str, Any], *, seq: int = 1) -> WaybillRecord:
        """将 completed_tasks 归档行还原为可重打或可移回工作台的 WaybillRecord。"""
        snap: dict[str, Any] = {}
        try:
            snap = json.loads(str(task_row.get("safe_snapshot_json") or "{}"))
        except ValueError:
            snap = {}
        raw_items = task_row.get("items")
        if raw_items is None:
            try:
                raw_items = json.loads(str(task_row.get("items_json") or "[]"))
            except ValueError:
                raw_items = []
        items_list = [ProductItem.from_dict(it) for it in (raw_items or []) if isinstance(it, (dict, ProductItem))]

        rec = WaybillRecord(
            seq=seq,
            page_id=str(task_row.get("page_id") or ""),
            source_file=str(task_row.get("source_file") or ""),
            source_path=str(task_row.get("source_path") or ""),
            source_job=str(snap.get("source_job") or ""),
            source_format=str(task_row.get("source_format") or "XPS"),
            raw_lang=str(task_row.get("raw_lang") or ""),
            file_sha256=str(task_row.get("file_hash") or ""),
            source_hash=str(task_row.get("file_hash") or ""),
            page=int(task_row.get("page_index") or 0) or "",
            page_index=int(task_row.get("page_index") or 0),
            carrier=str(task_row.get("carrier") or ""),
            tracking_no=str(task_row.get("tracking_no") or ""),
            three_seg_code=str(task_row.get("three_seg_code") or ""),
            province=str(task_row.get("province") or ""),
            city=str(task_row.get("city") or ""),
            product_info=str(task_row.get("product_summary") or snap.get("product_info") or ""),
            items=items_list,
            order_remark=str(task_row.get("order_remark") or ""),
            remark=str(snap.get("remark") or ""),
            sku=str(snap.get("sku") or (items_list[0].sku if items_list else "")),
            received_at=str(snap.get("received_at") or task_row.get("completed_at") or ""),
            orig_order=int(snap.get("orig_order") or seq),
            selected=True,
            batch_state=BATCH_STATE_PENDING,
            print_status="待打印",
            last_batch_id=str(task_row.get("batch_id") or ""),
            piece_index=int(snap.get("piece_index") or 0),
            piece_total=int(snap.get("piece_total") or 0),
            is_multi_piece=bool(snap.get("is_multi_piece", False)),
        )
        # 若为 RAW 格式且原件仍存在，尝试重读原始标签载荷以支持原件重打
        if (rec.source_format or "").upper() == "RAW" and rec.source_path and Path(rec.source_path).is_file():
            try:
                from .mdparse import parse_file

                reparsed = parse_file(Path(rec.source_path), enable_ocr=False)
                for cand in reparsed:
                    if int(cand.page_index or 0) == int(rec.page_index or 0):
                        rec.raw_payload = cand.raw_payload
                        rec.raw_init_header = cand.raw_init_header
                        break
            except Exception:
                pass
        return rec

    def restore_completed_tasks_to_workbench(self, task_ids: Sequence[int]) -> list[WaybillRecord]:
        """将选中的已完成面单移回待打工作台（is_active=1，删除 completed_tasks 行）。"""
        tasks = self.get_completed_tasks_by_ids(task_ids)
        if not tasks:
            return []
        restored: list[WaybillRecord] = []
        now = _now_str()
        with self.batch_transaction() as conn:
            for idx, task in enumerate(tasks, start=1):
                pid = str(task.get("page_id") or "")
                p_row = conn.execute("SELECT * FROM pages WHERE page_id = ?", (pid,)).fetchone()
                if p_row is not None:
                    rec = self._row_to_waybill_record(p_row, seq=idx)
                    rec.batch_state = BATCH_STATE_PENDING
                    rec.print_status = "待打印"
                    rec.selected = True
                else:
                    rec = self.completed_task_to_waybill_record(task, seq=idx)
                orig_sort = float(task.get("orig_sort_order") or idx)
                self.upsert_page(rec, sort_order=orig_sort, is_active=True)
                conn.execute("DELETE FROM completed_tasks WHERE id = ?", (int(task["id"]),))
                restored.append(rec)

            self.add_operation_log(
                "maintenance",
                item_count=len(restored),
                status="restored",
                summary=f"已从打印台账移回 {len(restored)} 张面单至待打工作台",
                created_at=now,
            )
        return restored

    def increment_completed_task_print_count(
        self,
        task_ids: Sequence[int],
        *,
        printer_name: str = "",
        batch_id: str = "",
    ) -> int:
        """打印台账右键重打成功后，累加已完成面单的打印次数并刷新最近打印机与批次号。"""
        clean_ids = [int(i) for i in task_ids if int(i) > 0]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        now = _now_str()
        with self.batch_transaction() as conn:
            cur = conn.execute(
                f"""
                UPDATE completed_tasks
                SET print_count = print_count + 1,
                    printer_name = CASE WHEN ? <> '' THEN ? ELSE printer_name END,
                    batch_id = CASE WHEN ? <> '' THEN ? ELSE batch_id END,
                    completed_at = ?
                WHERE id IN ({placeholders})
                """,
                [printer_name, printer_name, batch_id, batch_id, now, *clean_ids],
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # 任务四：「这次打印不算」错打批次完整无损回退
    # ------------------------------------------------------------------
    def revert_print_batch(
        self,
        batch_id: str,
        *,
        cancelled_spool_jobs: Sequence[int] = (),
    ) -> dict[str, Any]:
        """「这次打印不算」：无损回退该批次全部面单至打印前状态、拉回工作台、回滚 print_count 与查重标记。"""
        bid = (batch_id or "").strip()
        batch = self.get_print_batch(bid)
        if batch is None:
            raise KeyError(f"未找到打印批次: {bid}")

        if str(batch.get("status") or "") == BATCH_STATE_REVERTED:
            return {
                "batch_id": bid,
                "already_reverted": True,
                "reverted_count": 0,
                "restored_from_completed_count": 0,
                "restored_records": [],
                "cancelled_spool_jobs": list(cancelled_spool_jobs),
            }

        now = _now_str()
        locked_ids = [str(x) for x in (batch.get("locked_page_ids") or []) if x]
        printer_name = str(batch.get("printer_name") or "")
        try:
            pre_snapshot: dict[str, Any] = json.loads(str(batch.get("pre_print_snapshot_json") or "{}"))
        except ValueError:
            pre_snapshot = {}

        restored_records: list[WaybillRecord] = []
        restored_from_completed = 0
        touched_file_hashes: dict[str, str] = {}

        with self.batch_transaction() as conn:
            for seq_idx, pid in enumerate(locked_ids, start=1):
                snap_before = pre_snapshot.get(pid) if isinstance(pre_snapshot, dict) else None
                if not isinstance(snap_before, dict):
                    snap_before = {}

                prev_batch_state = str(snap_before.get("batch_state") or BATCH_STATE_PENDING)
                if prev_batch_state in (BATCH_STATE_SUBMITTED, BATCH_STATE_CONFIRMED, "submitting", "printed"):
                    prev_batch_state = BATCH_STATE_PENDING
                prev_print_status = str(snap_before.get("print_status") or "待打印")
                if prev_print_status in ("已提交", "已打印", "已确认出纸", "已提交(补打)", "已打印(补打)"):
                    prev_print_status = "待打印"
                prev_selected = int(snap_before.get("selected", 1))
                prev_sort_order = float(snap_before.get("sort_order", seq_idx))

                # 1. 若该页已归档到 completed_tasks，自动拉回待打工作台并从 completed_tasks 删除
                ct_row = conn.execute("SELECT * FROM completed_tasks WHERE page_id = ?", (pid,)).fetchone()
                if ct_row is not None:
                    restored_from_completed += 1
                    conn.execute("DELETE FROM completed_tasks WHERE page_id = ?", (pid,))

                # 2. 恢复 pages 行（is_active=1、打印前状态、打印前顺序、打印前勾选态）
                p_row = conn.execute("SELECT * FROM pages WHERE page_id = ?", (pid,)).fetchone()
                tracking_no = str(snap_before.get("tracking_no") or "").strip()
                history_row_id = int(snap_before.get("history_row_id") or 0)
                fhash = str(snap_before.get("file_hash") or "").strip()

                if p_row is not None:
                    rec = self._row_to_waybill_record(p_row, seq=seq_idx)
                    tracking_no = tracking_no or (rec.tracking_no or "").strip()
                    history_row_id = history_row_id or int(rec.history_row_id or 0)
                    fhash = fhash or str(rec.file_sha256 or rec.source_hash or "")
                    rec.batch_state = prev_batch_state
                    rec.print_status = prev_print_status
                    rec.selected = bool(prev_selected)
                    rec.last_batch_id = ""
                    rec.last_attempt_id = ""
                    self.upsert_page(rec, sort_order=prev_sort_order, is_active=True)
                    restored_records.append(rec)
                elif ct_row is not None:
                    rec = self.completed_task_to_waybill_record(dict(ct_row), seq=seq_idx)
                    tracking_no = tracking_no or (rec.tracking_no or "").strip()
                    fhash = fhash or str(rec.file_sha256 or rec.source_hash or "")
                    rec.batch_state = prev_batch_state
                    rec.print_status = prev_print_status
                    rec.selected = bool(prev_selected)
                    rec.last_batch_id = ""
                    rec.last_attempt_id = ""
                    self.upsert_page(rec, sort_order=prev_sort_order, is_active=True)
                    restored_records.append(rec)

                if fhash:
                    touched_file_hashes[fhash] = str(snap_before.get("source_status") or SOURCE_STATUS_ACTIVE)

                # 3. 回滚 waybill_history 本次打印累加的 print_count（最低 0），若归 0 撤销已打印标记以防查重误拦
                if tracking_no and is_valid_tracking_no(tracking_no):
                    target_wh = None
                    if history_row_id > 0:
                        target_wh = conn.execute(
                            "SELECT id, print_count FROM waybill_history WHERE id = ? AND tracking_no = ?",
                            (history_row_id, tracking_no),
                        ).fetchone()
                    if target_wh is None:
                        target_wh = conn.execute(
                            """
                            SELECT id, print_count FROM waybill_history
                            WHERE page_id = ? AND tracking_no = ? AND print_count > 0
                            ORDER BY id DESC LIMIT 1
                            """,
                            (pid, tracking_no),
                        ).fetchone()
                    if target_wh is None:
                        target_wh = conn.execute(
                            """
                            SELECT id, print_count FROM waybill_history
                            WHERE tracking_no = ? AND print_count > 0
                            ORDER BY id DESC LIMIT 1
                            """,
                            (tracking_no,),
                        ).fetchone()
                    if target_wh is not None:
                        new_cnt = max(0, int(target_wh["print_count"] or 0) - 1)
                        if new_cnt == 0:
                            conn.execute(
                                """
                                UPDATE waybill_history
                                SET print_count = 0, printed_at = '', printer_name = ''
                                WHERE id = ?
                                """,
                                (int(target_wh["id"]),),
                            )
                        else:
                            conn.execute(
                                "UPDATE waybill_history SET print_count = ? WHERE id = ?",
                                (new_cnt, int(target_wh["id"])),
                            )

            # 4. 恢复原件 source_files 状态（若无其他未回退已打印页引用该原件，则从 printed 恢复回 active）
            for fhash, prev_sf_st in touched_file_hashes.items():
                still_printed = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM pages
                    WHERE file_hash = ? AND batch_state IN ('submitted', 'confirmed', 'printed')
                    """,
                    (fhash,),
                ).fetchone()
                still_ct = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM completed_tasks WHERE file_hash = ?",
                    (fhash,),
                ).fetchone()
                if (still_printed["cnt"] if still_printed else 0) == 0 and (still_ct["cnt"] if still_ct else 0) == 0:
                    target_sf = prev_sf_st if prev_sf_st in (SOURCE_STATUS_ACTIVE, SOURCE_STATUS_CLEARED) else SOURCE_STATUS_ACTIVE
                    conn.execute(
                        "UPDATE source_files SET status = ? WHERE file_hash = ?",
                        (target_sf, fhash),
                    )

            # 5. 标记批次与逐页尝试为 reverted
            conn.execute(
                """
                UPDATE print_batches
                SET status = ?, verify_status = 'reverted',
                    verify_detail = '已回退：这次打印不算',
                    error_message = '已回退：这次打印不算',
                    updated_at = ?
                WHERE batch_id = ?
                """,
                (BATCH_STATE_REVERTED, now, bid),
            )
            conn.execute(
                """
                UPDATE print_attempts
                SET status = ?, error_message = '已回退：这次打印不算', updated_at = ?
                WHERE batch_id = ?
                """,
                (BATCH_STATE_REVERTED, now, bid),
            )

            # 6. 写入操作日志
            cancel_note = (
                f"；已取消队列残留作业 {','.join(f'#{j}' for j in cancelled_spool_jobs)}"
                if cancelled_spool_jobs
                else ""
            )
            archive_note = (
                f"（含从完成任务迁回 {restored_from_completed} 张）"
                if restored_from_completed > 0
                else ""
            )
            self.add_operation_log(
                "print_revert",
                item_count=len(restored_records),
                batch_id=bid,
                printer_name=printer_name,
                status=BATCH_STATE_REVERTED,
                summary=f"错打回退（这次打印不算）：已无损还原 {len(restored_records)} 张面单至打印前状态并撤销查重标记{archive_note}{cancel_note}",
                meta={
                    "reverted_count": len(restored_records),
                    "restored_from_completed": restored_from_completed,
                    "cancelled_spool_jobs": list(cancelled_spool_jobs),
                },
                created_at=now,
            )

        return {
            "batch_id": bid,
            "already_reverted": False,
            "reverted_count": len(restored_records),
            "restored_from_completed_count": restored_from_completed,
            "restored_records": restored_records,
            "cancelled_spool_jobs": list(cancelled_spool_jobs),
        }

    # ------------------------------------------------------------------
    # 任务四：按保留天数清理超期「已完成任务（打印台账）」面单信息与不再引用的原件
    # ------------------------------------------------------------------
    def cleanup_completed_tasks_and_originals(
        self,
        inbox_dir: str | Path,
        retention_days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """按保留天数清理超期已完成任务（completed_tasks）与不再被活跃工作台引用的归档原件。

        绝对安全铁律：
        1. 严禁删除待打工作台（pages.is_active=1）中的任何活跃/未完成/待核面单及其原件；
        2. 严禁删除未超期的已完成任务及其原件；
        3. 原件删除严格限定在 inbox_dir 目录内，且仅当该原件哈希无任何活跃页、无未超期已完成任务、无未确认页引用时才删除；
        4. 正式执行清理后在 operation_logs 写入结构化清理记录。
        """
        days = max(1, int(retention_days))
        inbox_root = Path(inbox_dir).resolve()
        ref_now = now or datetime.now()
        cutoff_dt = ref_now - timedelta(days=days)
        cutoff_str = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
        now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            expired_rows = self._conn.execute(
                "SELECT * FROM completed_tasks WHERE completed_at < ? ORDER BY completed_at ASC",
                (cutoff_str,),
            ).fetchall()
            expired_tasks = [dict(r) for r in expired_rows]
            expired_ids = [int(r["id"]) for r in expired_tasks]
            expired_hashes = {str(r.get("file_hash") or "").strip() for r in expired_tasks if r.get("file_hash")}

            # 查询仍受保护的 file_hash（活跃工作台页 / 未超期已完成任务 / 非 confirmed 状态的非活跃页）
            protected_hashes: set[str] = set()
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash FROM pages WHERE is_active = 1 AND file_hash <> ''"
            ).fetchall():
                protected_hashes.add(str(row["file_hash"]))
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash FROM completed_tasks WHERE completed_at >= ? AND file_hash <> ''",
                (cutoff_str,),
            ).fetchall():
                protected_hashes.add(str(row["file_hash"]))
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash FROM pages WHERE batch_state NOT IN ('confirmed') AND file_hash <> ''"
            ).fetchall():
                protected_hashes.add(str(row["file_hash"]))

            # 筛选可安全清理的原件文件
            file_candidates: list[dict[str, Any]] = []
            seen_paths: set[str] = set()
            for r in expired_tasks:
                fh = str(r.get("file_hash") or "").strip()
                raw_p = str(r.get("source_path") or "").strip()
                if not raw_p or (fh and fh in protected_hashes):
                    continue
                try:
                    fp = Path(raw_p).resolve()
                    fp.relative_to(inbox_root)
                except (OSError, ValueError):
                    continue
                fp_str = str(fp)
                if fp_str in seen_paths or not fp.is_file():
                    continue
                seen_paths.add(fp_str)
                try:
                    sz = int(fp.stat().st_size)
                except OSError:
                    continue
                file_candidates.append(
                    {
                        "file_hash": fh,
                        "file_name": fp.name,
                        "file_path": fp_str,
                        "size_bytes": sz,
                    }
                )

        # 兼容旧逻辑：也统计已确认出纸但未入 completed_tasks 的过期原件
        legacy_preview = self.cleanup_confirmed_originals(inbox_root, days, dry_run=True, now=ref_now)
        for lc in legacy_preview.get("candidates") or []:
            lp = str(lc.get("file_path") or "")
            lh = str(lc.get("file_hash") or "")
            if lp and lp not in seen_paths and (not lh or lh not in protected_hashes):
                seen_paths.add(lp)
                file_candidates.append(
                    {
                        "file_hash": lh,
                        "file_name": str(lc.get("file_name") or Path(lp).name),
                        "file_path": lp,
                        "size_bytes": int(lc.get("size_bytes") or 0),
                    }
                )

        deleted_task_count = 0
        deleted_files: list[str] = []
        freed_bytes = 0
        errors: list[str] = []

        if not dry_run:
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                with self.batch_transaction() as conn:
                    cur = conn.execute(
                        f"DELETE FROM completed_tasks WHERE id IN ({placeholders})",
                        expired_ids,
                    )
                    deleted_task_count = int(cur.rowcount or 0)

            deleted_hashes: list[str] = []
            for item in file_candidates:
                fp = Path(item["file_path"])
                try:
                    fp.unlink()
                    deleted_files.append(item["file_name"])
                    freed_bytes += int(item["size_bytes"] or 0)
                    if item["file_hash"]:
                        deleted_hashes.append(item["file_hash"])
                except OSError as exc:
                    errors.append(f"{item['file_name']}: {exc}")

            if deleted_hashes:
                ph = ",".join("?" for _ in deleted_hashes)
                with self.batch_transaction() as conn:
                    conn.execute(
                        f"UPDATE pages SET is_active = 0, updated_at = ? WHERE file_hash IN ({ph}) AND is_active = 0",
                        [now_str, *deleted_hashes],
                    )

            if deleted_task_count > 0 or deleted_files:
                freed_mb = freed_bytes / (1024 * 1024)
                self.add_operation_log(
                    "cleanup",
                    item_count=deleted_task_count,
                    status="cleaned",
                    summary=f"按保留 {days} 天规则清理：删除 {deleted_task_count} 条超期已完成面单记录与 {len(deleted_files)} 个关联原件（释放 {freed_mb:.2f} MB）",
                    meta={
                        "retention_days": days,
                        "deleted_task_count": deleted_task_count,
                        "deleted_file_count": len(deleted_files),
                        "freed_bytes": freed_bytes,
                    },
                    created_at=now_str,
                )
        else:
            freed_bytes = sum(int(c.get("size_bytes") or 0) for c in file_candidates)

        return {
            "dry_run": bool(dry_run),
            "retention_days": days,
            "cutoff": cutoff_str,
            "expired_task_count": len(expired_tasks),
            "deleted_task_count": deleted_task_count,
            "candidate_file_count": len(file_candidates),
            "deleted_file_count": len(deleted_files),
            "deleted_count": len(deleted_files),  # 向后兼容旧字段名
            "freed_bytes": freed_bytes,
            "deleted_files": deleted_files,
            "errors": errors,
        }

    def cleanup_all_history_records(
        self,
        inbox_dir: str | Path,
        *,
        log_path: str | Path | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """彻底清理当前时间之前的所有历史记录，并严格保护待打工作台中的活跃面单及其原件。

        清理范围（全部历史记录）：
        - completed_tasks（全部已完成任务/打印台账记录）；
        - print_batches / print_attempts（全部历史打印批次与明细）；
        - operation_logs（全部历史操作日志）；
        - waybill_history（全部历史查重/已打运单记录）；
        - pages 中 is_active = 0 的历史归档页记录；
        - source_files 中不再被任何活跃工作台页引用的历史原件记录，以及 inbox_dir 内对应不再被引用的原件文件；
        - 若提供 log_path（如 logs/print_log.csv），同步清空历史打印 CSV 记录（保留规范表头）。

        绝对安全铁律：
        - 绝不删除 pages.is_active = 1 的待打工作台活跃面单，也绝不删除任何活跃页仍在引用的 inbox 原件文件。
        """
        inbox_root = Path(inbox_dir).resolve()
        ref_now = now or datetime.now()
        now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            completed_cnt = int(self._conn.execute("SELECT COUNT(*) FROM completed_tasks").fetchone()[0] or 0)
            batch_cnt = int(self._conn.execute("SELECT COUNT(*) FROM print_batches").fetchone()[0] or 0)
            attempt_cnt = int(self._conn.execute("SELECT COUNT(*) FROM print_attempts").fetchone()[0] or 0)
            oplog_cnt = int(self._conn.execute("SELECT COUNT(*) FROM operation_logs").fetchone()[0] or 0)
            history_cnt = int(self._conn.execute("SELECT COUNT(*) FROM waybill_history").fetchone()[0] or 0)
            inactive_page_cnt = int(
                self._conn.execute("SELECT COUNT(*) FROM pages WHERE is_active = 0").fetchone()[0] or 0
            )

            # 严密保护：所有活跃工作台页引用的 file_hash 与 source_path 绝对不可删除
            protected_hashes: set[str] = set()
            protected_paths: set[str] = set()
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash, source_path FROM pages WHERE is_active = 1"
            ).fetchall():
                fh = str(row["file_hash"] or "").strip()
                sp = str(row["source_path"] or "").strip()
                if fh:
                    protected_hashes.add(fh)
                if sp:
                    try:
                        protected_paths.add(str(Path(sp).resolve()).lower())
                    except OSError:
                        protected_paths.add(sp.lower())

            # 收集不再被活跃工作台引用的归档原件文件（限定 inbox_root 内部）
            candidate_sources: list[tuple[str, str]] = []
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash, source_path FROM completed_tasks WHERE source_path <> ''"
            ).fetchall():
                candidate_sources.append((str(row["file_hash"] or "").strip(), str(row["source_path"] or "").strip()))
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash, source_path FROM pages WHERE is_active = 0 AND source_path <> ''"
            ).fetchall():
                candidate_sources.append((str(row["file_hash"] or "").strip(), str(row["source_path"] or "").strip()))
            for row in self._conn.execute(
                "SELECT DISTINCT file_hash, file_path FROM source_files WHERE file_path <> ''"
            ).fetchall():
                candidate_sources.append((str(row["file_hash"] or "").strip(), str(row["file_path"] or "").strip()))

            file_candidates: list[dict[str, Any]] = []
            seen_paths: set[str] = set()
            for fh, raw_p in candidate_sources:
                if not raw_p or (fh and fh in protected_hashes):
                    continue
                try:
                    fp = Path(raw_p).resolve()
                    fp.relative_to(inbox_root)
                except (OSError, ValueError):
                    continue
                fp_low = str(fp).lower()
                if fp_low in protected_paths or fp_low in seen_paths or not fp.is_file():
                    continue
                seen_paths.add(fp_low)
                try:
                    sz = int(fp.stat().st_size)
                except OSError:
                    continue
                file_candidates.append(
                    {
                        "file_hash": fh,
                        "file_name": fp.name,
                        "file_path": str(fp),
                        "size_bytes": sz,
                    }
                )

        has_print_log = False
        if log_path is not None:
            lp = Path(log_path)
            if lp.is_file():
                try:
                    lines = lp.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                    has_print_log = len(lines) > 1
                except OSError:
                    has_print_log = False

        total_record_count = (
            completed_cnt + batch_cnt + oplog_cnt + history_cnt + inactive_page_cnt + (1 if has_print_log else 0)
        )
        deleted_files: list[str] = []
        freed_bytes = 0
        errors: list[str] = []
        print_log_cleared = False

        if dry_run:
            freed_bytes = sum(int(c.get("size_bytes") or 0) for c in file_candidates)
            return {
                "dry_run": True,
                "completed_task_count": completed_cnt,
                "batch_count": batch_cnt,
                "attempt_count": attempt_cnt,
                "operation_log_count": oplog_cnt,
                "history_count": history_cnt,
                "inactive_page_count": inactive_page_cnt,
                "has_print_log": has_print_log,
                "total_record_count": total_record_count,
                "candidate_file_count": len(file_candidates),
                "deleted_file_count": 0,
                "freed_bytes": freed_bytes,
                "deleted_files": [],
                "errors": [],
            }

        # 正式执行：先删除不再被引用的归档原件文件
        for item in file_candidates:
            fp = Path(item["file_path"])
            try:
                fp.unlink()
                deleted_files.append(item["file_name"])
                freed_bytes += int(item["size_bytes"] or 0)
            except OSError as exc:
                errors.append(f"{item['file_name']}: {exc}")

        # 事务清空全部历史表（严格保留 pages.is_active = 1 及对应 source_files）
        with self.batch_transaction() as conn:
            conn.execute("DELETE FROM completed_tasks")
            conn.execute("DELETE FROM print_attempts")
            conn.execute("DELETE FROM print_batches")
            conn.execute("DELETE FROM operation_logs")
            conn.execute("DELETE FROM waybill_history")
            conn.execute("DELETE FROM pages WHERE is_active = 0")
            if protected_hashes:
                ph = ",".join("?" for _ in protected_hashes)
                conn.execute(f"DELETE FROM source_files WHERE file_hash NOT IN ({ph})", list(protected_hashes))
            else:
                conn.execute("DELETE FROM source_files")
            # 清除活跃页中指向已清空历史批次的旧关联 ID（不改动活跃面单本身内容与状态）
            conn.execute("UPDATE pages SET last_batch_id = '', last_attempt_id = '' WHERE is_active = 1")

        # 同步清空 logs/print_log.csv（保留 UTF-8 BOM 表头）
        if log_path is not None:
            lp = Path(log_path)
            if lp.is_file():
                try:
                    lines = lp.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                    header = lines[0] if lines else "时间,打印机,运单号,顺序,状态,备注"
                    lp.write_text(header + "\n", encoding="utf-8-sig")
                    print_log_cleared = True
                except OSError as exc:
                    errors.append(f"{lp.name}: {exc}")

        # 写入 1 条简洁的新起点清理审计记录
        freed_mb = freed_bytes / (1024 * 1024)
        self.add_operation_log(
            "cleanup",
            item_count=completed_cnt + batch_cnt + history_cnt,
            status="cleaned",
            summary=(
                f"已确认清理全部历史记录：已完成任务 {completed_cnt} 条、历史批次 {batch_cnt} 条、"
                f"操作日志 {oplog_cnt} 条、查重历史 {history_cnt} 条、归档原件 {len(deleted_files)} 个"
                f"（释放 {freed_mb:.2f} MB）"
            ),
            meta={
                "mode": "all_history",
                "deleted_completed_tasks": completed_cnt,
                "deleted_batches": batch_cnt,
                "deleted_attempts": attempt_cnt,
                "deleted_operation_logs": oplog_cnt,
                "deleted_waybill_history": history_cnt,
                "deleted_inactive_pages": inactive_page_cnt,
                "deleted_file_count": len(deleted_files),
                "freed_bytes": freed_bytes,
                "print_log_cleared": print_log_cleared,
            },
            created_at=now_str,
        )

        return {
            "dry_run": False,
            "completed_task_count": completed_cnt,
            "batch_count": batch_cnt,
            "attempt_count": attempt_cnt,
            "operation_log_count": oplog_cnt,
            "history_count": history_cnt,
            "inactive_page_count": inactive_page_cnt,
            "has_print_log": has_print_log,
            "print_log_cleared": print_log_cleared,
            "total_record_count": total_record_count,
            "candidate_file_count": len(file_candidates),
            "deleted_file_count": len(deleted_files),
            "freed_bytes": freed_bytes,
            "deleted_files": deleted_files,
            "errors": errors,
        }


def check_record_duplicate_detail(
    tracking_no: str,
    *,
    existing_table_records: Sequence[Any],
    history_db: HistoryDB | None,
    history_cache: dict[str, TrackingHistorySummary] | None = None,
    piece_index: int = 0,
    piece_total: int = 0,
) -> tuple[bool, int, str, str]:
    """检测一条新入队运单是否重复，并返回 (is_duplicate, occurrence_n, status_text, duplicate_kind)。

    子母件防误拦规则：
    - 若同运单号具备有效件数标识（如 1/2、2/2）且当前队列中已存在的同单号均为不同件号，
      且历史库中尚未打印过，则识别为合法「子母件」放行，不被误拦为重复；
    - 若出现相同件号（例如两张 1/2）或历史库已打印过，则仍严格按重复单拦截。

    duplicate_kind:
    - "none": 无重复（含合法子母件不同件号）
    - "session": 当前活跃队列中已存在同运单号（或子母件同件号重复）
    - "history": 历史库中已打印过（print_count > 0）
    """
    tn = (tracking_no or "").strip()
    if not tn or not is_valid_tracking_no(tn):
        return False, 1, "", DUPLICATE_KIND_NONE

    table_matches = [
        r for r in existing_table_records if (getattr(r, "tracking_no", "") or "").strip() == tn
    ]
    if history_cache is not None:
        hist = history_cache.get(tn)
    elif history_db is not None:
        hist = history_db.query_tracking_summary(tn)
    else:
        hist = None

    in_table = len(table_matches) > 0
    printed_before = hist is not None and hist.print_count > 0

    # 子母件防误拦检查：仅当未曾历史打印且本次与队列中已存在的同单号拥有互异有效件号（如 1/2 vs 2/2）
    has_valid_piece = int(piece_total or 0) >= 2 and 1 <= int(piece_index or 0) <= int(piece_total or 0)
    if in_table and not printed_before and has_valid_piece:
        existing_pieces = [
            (int(getattr(r, "piece_index", 0) or 0), int(getattr(r, "piece_total", 0) or 0))
            for r in table_matches
        ]
        all_distinct_valid_pieces = all(
            tot >= 2 and 1 <= idx <= tot and idx != int(piece_index)
            for idx, tot in existing_pieces
        )
        if all_distinct_valid_pieces:
            return False, 1, f"子母件 {piece_index}/{piece_total}", DUPLICATE_KIND_NONE

    if not in_table and not printed_before:
        return False, 1, "", DUPLICATE_KIND_NONE

    dup_kind = DUPLICATE_KIND_HISTORY if printed_before else DUPLICATE_KIND_SESSION

    prior_table = len(table_matches)
    prior_hist_prints = hist.print_count if hist else 0
    prior_hist_seen = hist.seen_count if hist else 0
    occ_n = max(
        prior_table + 1,
        prior_hist_prints + 1,
        prior_hist_seen + 1 if in_table else prior_hist_prints + 1,
    )

    first_parts: list[str] = []
    first_recv = ""
    if hist and hist.first_received_at:
        first_recv = hist.first_received_at
    elif table_matches:
        first_recv = getattr(table_matches[0], "received_at", "") or getattr(table_matches[0], "print_time", "")

    first_print = hist.first_printed_at if (hist and hist.first_printed_at) else ""

    if first_recv:
        first_parts.append(f"收单 {first_recv}")
    if first_print:
        first_parts.append(f"打印 {first_print}")

    time_desc = " / ".join(first_parts) if first_parts else "未知时间"
    status_text = f"重复（第 {occ_n} 次，首次 {time_desc}）"
    return True, occ_n, status_text, dup_kind


def check_record_duplicate(
    tracking_no: str,
    *,
    existing_table_records: Sequence[Any],
    history_db: HistoryDB | None,
) -> tuple[bool, int, str]:
    """向后兼容包装：返回 (is_duplicate, occurrence_n, status_text)。"""
    is_dup, occ_n, status_text, _ = check_record_duplicate_detail(
        tracking_no,
        existing_table_records=existing_table_records,
        history_db=history_db,
    )
    return is_dup, occ_n, status_text
