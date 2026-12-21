-- 来自独立仓库 v0.1 (92653a7) 的建表语句，保留原许可证。
CREATE TABLE IF NOT EXISTS source_files (
    file_hash TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'xps',
    status TEXT NOT NULL DEFAULT 'active',
    received_at TEXT NOT NULL,
    last_loaded_at TEXT NOT NULL DEFAULT ''
);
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
