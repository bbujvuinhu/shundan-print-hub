"""零卡顿 Qt6 Model/View 面单工作台表格、快递分组代理模型、高颜值自绘委托与拖拽视图。

核心契约：
- 严禁 setCellWidget 堆砌控件，千单 60 FPS；
- 不可变 page_id 索引；后台新单追加用 beginInsertRows/endInsertRows、单页补识别用 dataChanged 原地刷新，
  model_reset_count 严格保持 0；
- 内置 Pause Guard：拖拽排序、搜索输入、弹窗确认期间暂存后台到达的新单与补识别，解除暂停后平滑合入；
- 严格隐私红线：主表不暴露收件人姓名、手机号与详细门牌地址，仅展示省/市及经脱敏投影的业务字段。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from PySide6.QtCore import (
    QAbstractTableModel,
    QMimeData,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFontMetrics,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from ..config import (
    DEFAULT_COLUMN_ORDER,
    DEFAULT_COLUMN_WIDTHS,
    FIXED_LEFT_COLUMN,
    MIN_COLUMN_WIDTH,
    MIN_SELECT_COLUMN_WIDTH,
    REQUIRED_VISIBLE_COLUMNS,
    TableColumnConfig,
    normalize_table_column_config,
)
from ..models import (
    original_caption,
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_PENDING,
    BATCH_STATE_PRINTED,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    WaybillRecord,
    ensure_record_page_id,
)
from ..privacy import redact_free_text
from .theme import (
    COLORS,
    get_carrier_color,
    get_mono_font,
    get_status_style,
    get_ui_font,
)

# ---------------------------------------------------------------------------
# 列定义与自定义 Role
# ---------------------------------------------------------------------------
COL_SELECT = 0
COL_CARRIER = 1
COL_TRACKING = 2
COL_THREE_SEG = 3
COL_REGION = 4
COL_PRODUCTS = 5
COL_REMARK = 6
COL_STATUS = 7
COL_SOURCE = 8
COL_AI = 9

TABLE_COLUMNS: list[str] = [
    "选/序",
    "快递",
    "运单号 · 看原件",
    "三段码",
    "省 / 市",
    "发货商品明细",
    "备注",
    "状态",
    "来源",
    "AI 状态",
]

ROLE_ROW_KIND = int(Qt.ItemDataRole.UserRole) + 1
ROLE_PAGE_ID = int(Qt.ItemDataRole.UserRole) + 2
ROLE_RECORD = int(Qt.ItemDataRole.UserRole) + 3
ROLE_STATUS_KEY = int(Qt.ItemDataRole.UserRole) + 4
ROLE_STATUS_TEXT = int(Qt.ItemDataRole.UserRole) + 5
ROLE_CARRIER = int(Qt.ItemDataRole.UserRole) + 6
ROLE_GROUP_INFO = int(Qt.ItemDataRole.UserRole) + 7
ROLE_ITEM_EXTRA_COUNT = int(Qt.ItemDataRole.UserRole) + 8
ROLE_HAS_TRACKING = int(Qt.ItemDataRole.UserRole) + 9
ROLE_ROW_CHECKED = int(Qt.ItemDataRole.UserRole) + 10
ROLE_SCREEN_SEQ = int(Qt.ItemDataRole.UserRole) + 11
ROLE_AI = ROLE_SCREEN_SEQ + 1

_MIME_DRAG_PAGE_ID = "application/x-shundan-waybill-page-id"


@dataclass
class DisplayRow:
    """表格展示行描述符：支持快递分组头行与普通面单行。"""

    kind: str  # "group" | "record"
    carrier: str = ""
    page_id: str = ""
    count: int = 0
    review_count: int = 0
    dup_count: int = 0


def resolve_record_status(rec: WaybillRecord) -> tuple[str, str]:
    """正在提交及待核实优先展示，再按页展示补打和其他状态。"""
    if getattr(rec,"_trial",""):
        return "submitted","已模拟"
    if rec.batch_state == "submitting":
        return "unknown","正在提交"
    if rec.batch_state == BATCH_STATE_UNKNOWN:
        return "unknown","回执待核"
    if not rec.tracking_no and rec.batch_state in (BATCH_STATE_SUBMITTED,BATCH_STATE_CONFIRMED):
        return "submitted","无号已提交"
    if rec.batch_state in ("submitted","confirmed") and "补打" in rec.print_status:
        return "submitted", "已提交(补打)"
    if rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE:
        cnt = max(2, int(rec.duplicate_count or 2))
        return "duplicate", f"重复 ×{cnt}"
    if rec.needs_review:
        if not (rec.tracking_no or "").strip():
            return "needs_review", "已接收" if rec.product_issue=="待补识别" else "缺运单号"
        if rec.carrier in ("待确认", "未知", ""):
            return "needs_review", "缺快递"
        return "needs_review", "待核"
    if rec.batch_state == BATCH_STATE_FAILED:
        return "failed", "失败"
    if rec.batch_state == BATCH_STATE_CONFIRMED:
        return "confirmed", "已确认"
    if rec.batch_state in (BATCH_STATE_SUBMITTED, BATCH_STATE_PRINTED):
        return "submitted", "已提交"
    if rec.is_multi_piece and rec.piece_label:
        return "multi_piece", f"子母件 {rec.piece_label}"
    return "pending", "待打印"


def is_record_safe_printable(rec: WaybillRecord) -> bool:
    """判定该面单是否属于可直接安全放行的可打项（排除重复/待核/未知/失败/不可打）。"""
    if not rec.is_printable:
        return False
    if rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE:
        return False
    if rec.needs_review:
        return False
    if (rec.batch_state != BATCH_STATE_PENDING or getattr(rec, "_trial", "")
            or rec.is_archived_reloaded or not rec.tracking_no or rec.detail.get("role")=="sheet"):
        return False
    return True


def _format_region(rec: WaybillRecord) -> str:
    prov = (rec.province or "").strip()
    city = (rec.city or "").strip()
    if prov and city:
        if prov == city:
            return prov
        # 去掉常见冗余省/市尾缀让窄屏更清爽
        p_short = prov.removesuffix("省").removesuffix("市")
        c_short = city.removesuffix("市")
        return f"{p_short} · {c_short}"
    return prov or city or "—"


def _format_product_cell(rec: WaybillRecord) -> tuple[str, int, str]:
    """返回 (首款摘要, 额外款数, tooltip全款明细)，全量做防手机号脱敏。"""
    if rec.quantity_issue:
        return "旧单数量待核",0,rec.quantity_issue+"。右键「人工核正字段」核对整单。"
    items = rec.items or []
    if items:
        first = items[0]
        parts: list[str] = []
        name = redact_free_text(first.name or first.text or "")
        spec = redact_free_text(first.specification or "")
        if name:
            parts.append(name)
        if spec and spec not in name:
            parts.append(spec)
        if first.quantity is not None:
            unit = first.unit or "件"
            parts.append(f"×{first.quantity}{unit}")
        summary = " ".join(parts).strip() or redact_free_text(rec.product_info or "") or "—"

        extra_cnt = max(0, len(items) - 1)
        tip_lines: list[str] = []
        for idx, it in enumerate(items, start=1):
            it_name = redact_free_text(it.name or it.text or "")
            it_spec = redact_free_text(it.specification or "")
            it_sku = f" [{it.sku}]" if it.sku else ""
            it_qty = f" ×{it.quantity}{it.unit or ''}" if it.quantity is not None else ""
            line = f"#{idx} {it_name}{it_sku}"
            if it_spec and it_spec not in it_name:
                line += f" ({it_spec})"
            line += it_qty
            tip_lines.append(line.strip())
        return summary, extra_cnt, "\n".join(tip_lines)

    if rec.detail_warning:
        from ..models import DETAIL_CONFLICT
        title = "详单关联冲突" if DETAIL_CONFLICT in rec.review_reasons else "运单号待核"
        return title, 0, rec.detail_warning
    if "等待详单" in rec.product_issue:
        return "等待详单", 0, rec.product_issue
    if rec.detail.get("role")=="sheet":
        return "详单待核", 0, rec.product_issue
    raw_prod = redact_free_text(rec.product_info or "").strip()
    if raw_prod:
        return raw_prod, 0, raw_prod
    if rec.sku:
        return f"[{rec.sku}]", 0, f"[{rec.sku}]"
    return "—", 0, ""


def _format_source_cell(rec: WaybillRecord) -> str:
    if rec.detail.get("pages"):
        return f"主单 ＋ {len(rec.detail['pages'])} 页详单"
    if rec.detail.get("role")=="sheet":
        return "商品详单 · 待核"
    src = (rec.source_job or rec.source_file or "").strip()
    if src.lower().endswith((".xps", ".oxps", ".raw", ".spl", ".prn")):
        src = src.rsplit(".", 1)[0]
    if len(src) > 12:
        src = src[:11] + "…"
    page_num = int(rec.page_index or 0)
    page_tag = f"P{page_num}" if page_num > 0 else ""
    if src and page_tag:
        return f"{src} · {page_tag}"
    return src or page_tag or "—"


def _carrier_key(rec: WaybillRecord) -> str:
    return (rec.carrier or "").strip() or "待确认"


def _build_search_blob(rec: WaybillRecord) -> str:
    """预计算单页小写检索索引串，仅在导入/原地更新时维护，避免过滤阶段反复遍历拼接。"""
    parts: list[str] = [
        rec.carrier or "",
        rec.tracking_no or "",
        rec.three_seg_code or "",
        rec.province or "",
        rec.city or "",
        rec.product_info or "",
        rec.sku or "",
        rec.order_remark or "",
        rec.erp_remark or "",
        rec.source_job or "",
        rec.source_file or "",
    ]
    if rec.is_multi_piece and rec.piece_label:
        parts.append("子母件")
        parts.append(rec.piece_label)
    if rec.review_reasons:
        parts.extend(rec.review_reasons)
    if rec.items:
        for it in rec.items:
            if it.name:
                parts.append(it.name)
            if it.sku:
                parts.append(it.sku)
            if it.specification:
                parts.append(it.specification)
            if it.text:
                parts.append(it.text)
    return " ".join(p for p in parts if p).lower()


class StatusPillDelegate(QStyledItemDelegate):
    """通用圆角语义状态胶囊委托（供打印台账、批次确认弹窗与主表复用统一商业级视觉）。"""

    def __init__(self, parent=None, *, status_role: int = int(Qt.ItemDataRole.UserRole)):
        super().__init__(parent)
        self._status_role = status_role
        self._pill_font = get_ui_font(11, bold=True)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if is_selected:
            painter.fillRect(rect, QColor(COLORS["selection_bg"]))
        elif index.row() % 2 == 1:
            painter.fillRect(rect, QColor(COLORS["surface_alt"]))
        else:
            painter.fillRect(rect, QColor(COLORS["surface"]))

        painter.setPen(QPen(QColor(COLORS["hairline"]), 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        status_key = str(index.data(self._status_role) or "pending")
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        st = get_status_style(status_key)
        if not text:
            text = st.label

        painter.setFont(self._pill_font)
        fm = QFontMetrics(self._pill_font)
        w = min(max(36, rect.width() - 10), fm.horizontalAdvance(text) + 16)
        h = 22
        x = rect.left() + (rect.width() - w) / 2.0
        y = rect.top() + (rect.height() - h) / 2.0
        r = QRectF(x, y, w, h)

        path = QPainterPath()
        path.addRoundedRect(r, 11.0, 11.0)
        painter.fillPath(path, QColor(st.bg))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(st.border), 1))
        painter.drawPath(path)

        painter.setPen(QColor(st.fg))
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, int(max(12, w - 6)))
        painter.drawText(r, Qt.AlignmentFlag.AlignCenter, elided)
        painter.restore()


# ---------------------------------------------------------------------------
# 1. WaybillTableModel
# ---------------------------------------------------------------------------
class WaybillTableModel(QAbstractTableModel):
    """零卡顿面单数据模型：不可变 page_id 索引 + 原地增量刷新 + 快递分组 + Pause Guard。"""

    records_changed = Signal()
    selection_state_changed = Signal()
    order_changed = Signal(list)  # ordered page_ids
    pending_flushed = Signal(int, int)  # (appended_count, updated_count)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records: list[WaybillRecord] = []
        self._id_to_index: dict[str, int] = {}
        self._search_blobs: dict[str, str] = {}
        self._display_rows: list[DisplayRow] = []
        self._page_to_display_row: dict[str, int] = {}
        self._grouped_by_carrier: bool = False

        # 统计 reset 次数供测试与压测断言（增量追加与原地刷新严格保持不变）
        self._model_reset_count: int = 0
        self.reading = {}  # Ephemeral marks. Never part of a print or export record.

        # Pause Guard 暂存缓冲
        self._mutations_paused: bool = False
        self._pending_appends: list[WaybillRecord] = []
        self._pending_append_ids: set[str] = set()
        self._pending_updates: dict[str, WaybillRecord] = {}

    # ------------------------------------------------------------------
    # 属性与查询
    # ------------------------------------------------------------------
    @property
    def model_reset_count(self) -> int:
        return self._model_reset_count

    @property
    def grouped_by_carrier(self) -> bool:
        return self._grouped_by_carrier

    @property
    def mutations_paused(self) -> bool:
        return self._mutations_paused

    @property
    def pending_mutation_count(self) -> int:
        return len(self._pending_appends) + len(self._pending_updates)

    @property
    def records(self) -> list[WaybillRecord]:
        return self._records

    def record_count(self) -> int:
        return len(self._records)

    def get_record(self, page_id: str) -> WaybillRecord | None:
        idx = self._id_to_index.get(page_id)
        if idx is None or not (0 <= idx < len(self._records)):
            return None
        return self._records[idx]

    def get_search_blob(self, page_id: str) -> str:
        blob = self._search_blobs.get(page_id)
        if blob is not None:
            return blob
        rec = self.get_record(page_id)
        if rec is None:
            return ""
        blob = _build_search_blob(rec)
        self._search_blobs[page_id] = blob
        return blob

    def display_row_at(self, row: int) -> DisplayRow | None:
        if 0 <= row < len(self._display_rows):
            return self._display_rows[row]
        return None

    def display_row_for_page_id(self, page_id: str) -> int:
        return self._page_to_display_row.get(page_id, -1)

    def ordered_page_ids(self) -> list[str]:
        return [ensure_record_page_id(r) for r in self._records]

    # ------------------------------------------------------------------
    # 内部索引与分组行构建
    # ------------------------------------------------------------------
    def _rebuild_record_index(self) -> None:
        self._id_to_index.clear()
        self._search_blobs.clear()
        for idx, rec in enumerate(self._records):
            pid = ensure_record_page_id(rec)
            rec.seq = idx + 1
            self._id_to_index[pid] = idx
            self._search_blobs[pid] = _build_search_blob(rec)

    def _build_display_rows(self) -> list[DisplayRow]:
        if not self._grouped_by_carrier:
            return [
                DisplayRow(kind="record", carrier=_carrier_key(rec), page_id=ensure_record_page_id(rec))
                for rec in self._records
            ]

        # 按首次出现顺序归组快递，保持各组内部记录原相对顺序
        carrier_order: list[str] = []
        grouped: dict[str, list[WaybillRecord]] = {}
        for rec in self._records:
            ck = _carrier_key(rec)
            if ck not in grouped:
                carrier_order.append(ck)
                grouped[ck] = []
            grouped[ck].append(rec)

        rows: list[DisplayRow] = []
        for ck in carrier_order:
            group_recs = grouped[ck]
            rev_cnt = sum(1 for r in group_recs if r.needs_review)
            dup_cnt = sum(1 for r in group_recs if r.is_duplicate or r.duplicate_kind != DUPLICATE_KIND_NONE)
            rows.append(
                DisplayRow(
                    kind="group",
                    carrier=ck,
                    page_id="",
                    count=len(group_recs),
                    review_count=rev_cnt,
                    dup_count=dup_cnt,
                )
            )
            for rec in group_recs:
                rows.append(
                    DisplayRow(
                        kind="record",
                        carrier=ck,
                        page_id=ensure_record_page_id(rec),
                    )
                )
        return rows

    def _rebuild_display_index(self) -> None:
        self._page_to_display_row.clear()
        for idx, dr in enumerate(self._display_rows):
            if dr.kind == "record" and dr.page_id:
                self._page_to_display_row[dr.page_id] = idx

    def _replace_display_rows_no_reset(self, new_rows: list[DisplayRow]) -> None:
        """以规范的 beginRemoveRows / beginInsertRows 替换展示行，零触发 beginResetModel。"""
        old_n = len(self._display_rows)
        if old_n > 0:
            self.beginRemoveRows(QModelIndex(), 0, old_n - 1)
            self._display_rows.clear()
            self._page_to_display_row.clear()
            self.endRemoveRows()
        if new_rows:
            self.beginInsertRows(QModelIndex(), 0, len(new_rows) - 1)
            self._display_rows = new_rows
            self._rebuild_display_index()
            self.endInsertRows()

    def _recompute_group_header(self, carrier: str) -> None:
        """在分组模式下原地刷新指定快递分组头的统计数字并发射 dataChanged。"""
        if not self._grouped_by_carrier:
            return
        header_idx = -1
        cnt = 0
        rev_cnt = 0
        dup_cnt = 0
        for idx, dr in enumerate(self._display_rows):
            if dr.kind == "group" and dr.carrier == carrier:
                header_idx = idx
            elif dr.kind == "record" and dr.carrier == carrier:
                rec = self.get_record(dr.page_id)
                if rec is not None:
                    cnt += 1
                    if rec.needs_review:
                        rev_cnt += 1
                    if rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE:
                        dup_cnt += 1
        if header_idx >= 0:
            hdr = self._display_rows[header_idx]
            hdr.count = cnt
            hdr.review_count = rev_cnt
            hdr.dup_count = dup_cnt
            self.dataChanged.emit(
                self.index(header_idx, 0),
                self.index(header_idx, len(TABLE_COLUMNS) - 1),
            )

    # ------------------------------------------------------------------
    # Pause Guard 控制
    # ------------------------------------------------------------------
    def set_mutations_paused(self, paused: bool) -> None:
        target = bool(paused)
        if target == self._mutations_paused:
            return
        self._mutations_paused = target
        if not target:
            self.flush_pending_mutations()

    def flush_pending_mutations(self) -> tuple[int, int]:
        """将 Pause Guard 期间暂存的新单追加与补识别更新平滑合入模型（零 reset）。"""
        if self._mutations_paused:
            return 0, 0
        appends = list(self._pending_appends)
        updates = list(self._pending_updates.values())
        self._pending_appends.clear()
        self._pending_append_ids.clear()
        self._pending_updates.clear()

        appended_cnt = 0
        updated_cnt = 0
        if appends:
            appended_cnt = self.append_records(appends, _bypass_pause=True)
        for rec in updates:
            check = getattr(self, "accept_update", None)
            if check and not check(rec):
                continue
            if self.update_record_in_place(rec, _bypass_pause=True):
                updated_cnt += 1

        if appended_cnt or updated_cnt:
            self.pending_flushed.emit(appended_cnt, updated_cnt)
        return appended_cnt, updated_cnt

    # ------------------------------------------------------------------
    # 公开数据写入接口
    # ------------------------------------------------------------------
    def set_records(self, records: Iterable[WaybillRecord]) -> None:
        """全量载入或清空记录（使用增量 remove/insert，避免重置计数器噪声）。"""
        self._pending_appends.clear()
        self._pending_append_ids.clear()
        self._pending_updates.clear()
        self._records = list(records)
        self._rebuild_record_index()
        new_rows = self._build_display_rows()
        self._replace_display_rows_no_reset(new_rows)
        self.records_changed.emit()

    def clear(self) -> None:
        self.set_records([])

    def append_records(
        self,
        records: Sequence[WaybillRecord],
        *,
        _bypass_pause: bool = False,
    ) -> int:
        """增量追加新单（beginInsertRows/endInsertRows，model_reset_count 严格不变）。"""
        if not records:
            return 0
        if self._mutations_paused and not _bypass_pause:
            queued = 0
            for rec in records:
                pid = ensure_record_page_id(rec)
                if pid in self._id_to_index:
                    self._pending_updates[pid] = rec
                elif pid not in self._pending_append_ids:
                    self._pending_appends.append(rec)
                    self._pending_append_ids.add(pid)
                    queued += 1
            return queued

        to_insert: list[WaybillRecord] = []
        for rec in records:
            pid = ensure_record_page_id(rec)
            if pid in self._id_to_index:
                self.update_record_in_place(rec, _bypass_pause=True)
            else:
                to_insert.append(rec)

        if not to_insert:
            return 0

        if not self._grouped_by_carrier:
            start_row = len(self._display_rows)
            end_row = start_row + len(to_insert) - 1
            self.beginInsertRows(QModelIndex(), start_row, end_row)
            for rec in to_insert:
                pid = ensure_record_page_id(rec)
                rec.seq = len(self._records) + 1
                self._id_to_index[pid] = len(self._records)
                self._search_blobs[pid] = _build_search_blob(rec)
                self._records.append(rec)
                dr_idx = len(self._display_rows)
                self._display_rows.append(DisplayRow(kind="record", carrier=_carrier_key(rec), page_id=pid))
                self._page_to_display_row[pid] = dr_idx
            self.endInsertRows()
        else:
            # 分组模式同样逐组精细插入，绝不 reset
            touched_carriers: set[str] = set()
            for rec in to_insert:
                pid = ensure_record_page_id(rec)
                ck = _carrier_key(rec)
                rec.seq = len(self._records) + 1
                self._id_to_index[pid] = len(self._records)
                self._search_blobs[pid] = _build_search_blob(rec)
                self._records.append(rec)

                # 找到该快递组最后一个行位
                last_in_group = -1
                for i, dr in enumerate(self._display_rows):
                    if dr.carrier == ck:
                        last_in_group = i

                if last_in_group >= 0:
                    insert_pos = last_in_group + 1
                    self.beginInsertRows(QModelIndex(), insert_pos, insert_pos)
                    self._display_rows.insert(insert_pos, DisplayRow(kind="record", carrier=ck, page_id=pid))
                    self._rebuild_display_index()
                    self.endInsertRows()
                    touched_carriers.add(ck)
                else:
                    insert_pos = len(self._display_rows)
                    self.beginInsertRows(QModelIndex(), insert_pos, insert_pos + 1)
                    rev = 1 if rec.needs_review else 0
                    dup = 1 if (rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE) else 0
                    self._display_rows.append(
                        DisplayRow(kind="group", carrier=ck, page_id="", count=1, review_count=rev, dup_count=dup)
                    )
                    self._display_rows.append(DisplayRow(kind="record", carrier=ck, page_id=pid))
                    self._rebuild_display_index()
                    self.endInsertRows()

            for ck in touched_carriers:
                self._recompute_group_header(ck)

        self.records_changed.emit()
        return len(to_insert)

    def apply_reading(self, records):
        # One notification per chunk. Checked state and row ordering stay with the live view.
        rows=[]
        for rec in records:
            i=self._id_to_index[rec.page_id]
            rec.seq=i+1
            rec.selected=self._records[i].selected
            self._records[i]=rec
            self._search_blobs[rec.page_id]=_build_search_blob(rec)
            rows.append(self._page_to_display_row[rec.page_id])
        if rows:
            self.dataChanged.emit(self.index(min(rows),0),self.index(max(rows),len(TABLE_COLUMNS)-1))
            self.records_changed.emit()

    def update_record_in_place(
        self,
        record: WaybillRecord,
        *,
        _bypass_pause: bool = False,
    ) -> bool:
        """按 page_id 原地刷新单行数据并精准发射 dataChanged（model_reset_count 严格不变）。"""
        pid = ensure_record_page_id(record)
        if _bypass_pause:
            self._pending_updates.pop(pid, None)
        if self._mutations_paused and not _bypass_pause:
            self._pending_updates[pid] = record
            return True

        rec_idx = self._id_to_index.get(pid)
        if rec_idx is None:
            return False

        old_rec = self._records[rec_idx]
        # Reading or correcting a field cannot grant permission to print another page.
        if record is not old_rec:
            record.selected = bool(old_rec.selected and not record.needs_review
                                   and record.batch_state == BATCH_STATE_PENDING
                                   and (record.file_sha256,record.page_index)==(old_rec.file_sha256,old_rec.page_index))
        old_carrier = _carrier_key(old_rec)
        record.seq = rec_idx + 1
        self._records[rec_idx] = record
        self._search_blobs[pid] = _build_search_blob(record)
        new_carrier = _carrier_key(record)

        drow_idx = self._page_to_display_row.get(pid, -1)
        if drow_idx < 0:
            return False

        # 若在分组模式下快递公司发生变化（例如补识别把「待确认」纠正为「顺丰」），平滑迁移行
        if self._grouped_by_carrier and old_carrier != new_carrier:
            self._replace_display_rows_no_reset(self._build_display_rows())
        else:
            self._display_rows[drow_idx].carrier = new_carrier
            top_left = self.index(drow_idx, 0)
            bottom_right = self.index(drow_idx, len(TABLE_COLUMNS) - 1)
            self.dataChanged.emit(top_left, bottom_right)
            if self._grouped_by_carrier:
                self._recompute_group_header(new_carrier)

        if not getattr(self, "coalescing", False):
            self.records_changed.emit()
        return True

    def set_grouped_by_carrier(self, enabled: bool) -> None:
        target = bool(enabled)
        if target == self._grouped_by_carrier:
            return
        self._grouped_by_carrier = target
        self._replace_display_rows_no_reset(self._build_display_rows())
        self.records_changed.emit()

    def set_record_selected(self, page_id: str, checked: bool) -> bool:
        rec = self.get_record(page_id)
        if rec is None:
            return False
        new_val = bool(checked)
        if rec.selected == new_val:
            return False
        rec.selected = new_val
        drow = self._page_to_display_row.get(page_id, -1)
        if drow >= 0:
            idx = self.index(drow, COL_SELECT)
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.CheckStateRole, ROLE_ROW_CHECKED, Qt.ItemDataRole.DisplayRole])
        self.selection_state_changed.emit()
        return True

    def toggle_record_selected(self, page_id: str) -> bool:
        rec = self.get_record(page_id)
        if rec is None:
            return False
        return self.set_record_selected(page_id, not rec.selected)

    def set_page_ids_selected(self, page_ids: Sequence[str], checked: bool) -> int:
        changed = 0
        dirty=[]
        target = bool(checked)
        for pid in page_ids:
            rec = self.get_record(pid)
            if rec is None or rec.selected == target:
                continue
            rec.selected = target
            drow = self._page_to_display_row.get(pid, -1)
            if drow >= 0:
                dirty.append(drow)
            changed += 1
        if dirty:
            self.dataChanged.emit(self.index(min(dirty),COL_SELECT),self.index(max(dirty),COL_SELECT),
                                  [Qt.ItemDataRole.CheckStateRole, ROLE_ROW_CHECKED])
        if changed:
            self.selection_state_changed.emit()
        return changed

    def remove_page(self, page_id: str) -> WaybillRecord | None:
        rec_idx = self._id_to_index.get(page_id)
        if rec_idx is None:
            return None
        removed = self._records.pop(rec_idx)
        self._rebuild_record_index()
        self._replace_display_rows_no_reset(self._build_display_rows())
        self.records_changed.emit()
        self.order_changed.emit(self.ordered_page_ids())
        return removed

    def remove_pages(self, page_ids: Sequence[str], *, emit_order: bool = True) -> list[WaybillRecord]:
        """批量移出指定 page_id 集合（用于批次归档至完成任务，零 reset）。"""
        id_set = {str(pid) for pid in page_ids if pid}
        if not id_set:
            return []
        self._pending_appends = [r for r in self._pending_appends if r.page_id not in id_set]
        self._pending_append_ids.difference_update(id_set)
        for pid in id_set:
            self._pending_updates.pop(pid, None)
        kept: list[WaybillRecord] = []
        removed: list[WaybillRecord] = []
        for rec in self._records:
            pid = ensure_record_page_id(rec)
            if pid in id_set:
                removed.append(rec)
            else:
                kept.append(rec)
        if not removed:
            return []
        self._records = kept
        self._rebuild_record_index()
        self._replace_display_rows_no_reset(self._build_display_rows())
        self.records_changed.emit()
        if emit_order:
            self.order_changed.emit(self.ordered_page_ids())
        return removed

    def reorder_records(self, new_records: Sequence[WaybillRecord], *, emit_order: bool = True) -> None:
        """替换内部记录顺序并同步展示行（保留勾选与 page_id）。"""
        self._records = list(new_records)
        self._rebuild_record_index()
        self._replace_display_rows_no_reset(self._build_display_rows())
        self.records_changed.emit()
        if emit_order:
            self.order_changed.emit(self.ordered_page_ids())

    def move_page_within_visible(
        self,
        page_id: str,
        delta: int,
        visible_page_ids: Sequence[str],
    ) -> bool:
        """在当前可见列表内将 page_id 移动 delta 个可见槽位（绝不落入隐藏行缝隙）。"""
        if delta == 0 or page_id not in visible_page_ids:
            return False
        vis = list(visible_page_ids)
        cur_v = vis.index(page_id)
        dst_v = cur_v + delta
        if not (0 <= dst_v < len(vis)):
            return False

        src_rec = self.get_record(page_id)
        dst_rec = self.get_record(vis[dst_v])
        if src_rec is None or dst_rec is None:
            return False

        # 分组模式下若跨不同快递边界，自动转为自由排序模式以保证屏幕顺序严格落位
        if self._grouped_by_carrier and _carrier_key(src_rec) != _carrier_key(dst_rec):
            self._grouped_by_carrier = False

        step = 1 if delta > 0 else -1
        idx = cur_v
        while idx != dst_v:
            pid_a = vis[idx]
            pid_b = vis[idx + step]
            pos_a = self._id_to_index.get(pid_a, -1)
            pos_b = self._id_to_index.get(pid_b, -1)
            if pos_a < 0 or pos_b < 0:
                return False
            self._records[pos_a], self._records[pos_b] = self._records[pos_b], self._records[pos_a]
            self._id_to_index[pid_a] = pos_b
            self._id_to_index[pid_b] = pos_a
            vis[idx], vis[idx + step] = vis[idx + step], vis[idx]
            idx += step

        self._rebuild_record_index()
        self._replace_display_rows_no_reset(self._build_display_rows())
        self.records_changed.emit()
        self.order_changed.emit(self.ordered_page_ids())
        return True

    def reorder_visible_drag(
        self,
        src_page_id: str,
        dst_page_id: str,
        visible_page_ids: Sequence[str],
    ) -> bool:
        """拖拽重排：把可见行 src_page_id 精准放到可见行 dst_page_id 的位置。"""
        if not src_page_id or not dst_page_id or src_page_id == dst_page_id:
            return False
        vis = list(visible_page_ids)
        if src_page_id not in vis or dst_page_id not in vis:
            return False
        delta = vis.index(dst_page_id) - vis.index(src_page_id)
        return self.move_page_within_visible(src_page_id, delta, vis)

    # ------------------------------------------------------------------
    # QAbstractTableModel 接口实现
    # ------------------------------------------------------------------
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._display_rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(TABLE_COLUMNS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole and 0 <= section < len(TABLE_COLUMNS):
                return TABLE_COLUMNS[section]
            if role == Qt.ItemDataRole.TextAlignmentRole:
                if section in (COL_SELECT, COL_STATUS, COL_AI):
                    return int(Qt.AlignmentFlag.AlignCenter)
                return int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        dr = self.display_row_at(index.row())
        if dr is None:
            return Qt.ItemFlag.NoItemFlags
        if dr.kind == "group":
            return Qt.ItemFlag.ItemIsEnabled
        base = (
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsDragEnabled
            | Qt.ItemFlag.ItemIsDropEnabled
        )
        if index.column() == COL_SELECT:
            base |= Qt.ItemFlag.ItemIsUserCheckable
        return base

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        dr = self.display_row_at(row)
        if dr is None:
            return None

        if role == ROLE_ROW_KIND:
            return dr.kind
        if role == ROLE_CARRIER:
            return dr.carrier

        if dr.kind == "group":
            if role == ROLE_GROUP_INFO:
                return (dr.carrier, dr.count, dr.review_count, dr.dup_count)
            if role == Qt.ItemDataRole.DisplayRole and col == 0:
                return f"{dr.carrier}（{dr.count} 单）"
            return None

        rec = self.get_record(dr.page_id)
        if rec is None:
            return None

        if col == COL_AI:
            mark = self.reading.get(dr.page_id)
            if mark and mark[0]() is not rec:
                mark = None
            if role == ROLE_AI:
                return mark[1:] if mark else None
            if role in (Qt.DisplayRole, Qt.ToolTipRole):
                return " · ".join(filter(None,mark[1:3])) if mark else "—"
        if role == ROLE_PAGE_ID:
            return dr.page_id
        if role == ROLE_RECORD:
            return rec
        if role == ROLE_ROW_CHECKED:
            return bool(rec.selected)
        if role == ROLE_HAS_TRACKING:
            return bool((rec.tracking_no or "").strip())

        status_key, status_text = resolve_record_status(rec)
        if status_key == "needs_review" and rec.detail_warning and rec.tracking_no:
            status_text = "单号冲突"
        if status_key == "pending" and rec.goods_review:
            status_key = "needs_review"
            status_text = {"详单待核":"详单冲突","关联冲突":"归属冲突","商品冲突":"商品冲突"}.get(rec.goods_reason,"商品待补")
            if "等待详单" in rec.product_issue and not rec.detail_warning:
                status_text = "等待详单"
            elif rec.product_issue == "待补识别":
                status_text = "识别中"
        if role == ROLE_STATUS_KEY:
            return status_key
        if role == ROLE_STATUS_TEXT:
            return status_text

        if role == Qt.ItemDataRole.CheckStateRole and col == COL_SELECT:
            return Qt.CheckState.Checked if rec.selected else Qt.CheckState.Unchecked

        if role == ROLE_ITEM_EXTRA_COUNT and col == COL_PRODUCTS:
            _, extra_cnt, _ = _format_product_cell(rec)
            return extra_cnt

        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_SELECT:
                return str(rec.seq)
            if col == COL_CARRIER:
                return _carrier_key(rec)
            if col == COL_TRACKING:
                return (rec.tracking_no or "").strip()
            if col == COL_THREE_SEG:
                return (rec.three_seg_code or "").strip() or "—"
            if col == COL_REGION:
                return _format_region(rec)
            if col == COL_PRODUCTS:
                summary, _, _ = _format_product_cell(rec)
                return summary
            if col == COL_REMARK:
                return redact_free_text(rec.order_remark or "").strip()
            if col == COL_STATUS:
                return status_text
            if col == COL_SOURCE:
                return _format_source_cell(rec)

        if role == Qt.ItemDataRole.ToolTipRole:
            if col == COL_PRODUCTS:
                _, _, tip = _format_product_cell(rec)
                return "\n".join(filter(None, (tip, rec.goods_origin, rec.goods_review))) or None
            if col == COL_STATUS and rec.goods_review:
                return "\n".join([*(redact_free_text(r) for r in rec.review_reasons), rec.goods_review])
            if col == COL_TRACKING:
                tn = (rec.tracking_no or "").strip()
                return f"点单号看原件：{tn}（右侧图标复制）" if tn else "没有读出单号，点此查看原件"
            if col == COL_STATUS and rec.review_reasons:
                return "；".join(redact_free_text(r) for r in rec.review_reasons)
            if col == COL_REMARK and rec.order_remark:
                return redact_free_text(rec.order_remark)
            if col == COL_SOURCE:
                return f"来源文件：{rec.source_file} · 第 {rec.page_index} 页 · {rec.page_id}"

        return None

    def setData(self, index: QModelIndex, value: Any, role: int = int(Qt.ItemDataRole.EditRole)) -> bool:
        if not index.isValid() or index.column() != COL_SELECT:
            return False
        if role != Qt.ItemDataRole.CheckStateRole:
            return False
        dr = self.display_row_at(index.row())
        if dr is None or dr.kind != "record":
            return False
        checked = value == Qt.CheckState.Checked or value == Qt.CheckState.Checked.value or bool(value)
        return self.set_record_selected(dr.page_id, checked)


# ---------------------------------------------------------------------------
# 2. WaybillFilterProxyModel
# ---------------------------------------------------------------------------
class WaybillFilterProxyModel(QSortFilterProxyModel):
    """多词 AND 搜索 + 状态快筛 + 分组自动隐藏空组头 + 筛选态安全打印/调序代理模型。"""

    filter_rebuilt = Signal()
    filter_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._search_query: str = ""
        self._search_tokens: list[str] = []
        self._status_filter: str = "all"  # all | printable | review | duplicate | submitted | unknown
        self._seq_cache: dict[int, int] = {}
        self._seq_cache_dirty: bool = True
        self.rowsInserted.connect(self._mark_seq_dirty)
        self.rowsRemoved.connect(self._mark_seq_dirty)
        self.modelReset.connect(self._mark_seq_dirty)
        self.layoutChanged.connect(self._mark_seq_dirty)

    def _mark_seq_dirty(self, *args) -> None:
        self._seq_cache_dirty = True

    def _ensure_seq_cache(self) -> None:
        if not self._seq_cache_dirty:
            return
        self._seq_cache.clear()
        model = self._waybill_model()
        if model is not None:
            seq = 0
            for r in range(self.rowCount()):
                s_row = self.mapToSource(self.index(r, 0)).row()
                dr = model.display_row_at(s_row)
                if dr is not None and dr.kind == "record":
                    seq += 1
                    self._seq_cache[r] = seq
        self._seq_cache_dirty = False

    @property
    def search_query(self) -> str:
        return self._search_query

    @property
    def status_filter(self) -> str:
        return self._status_filter

    def _refresh_filter(self) -> None:
        self._seq_cache_dirty = True
        self.rebuilding=True
        try:
            if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
                self.beginFilterChange()
                self.endFilterChange()
            else:
                self.invalidateFilter()
        finally:
            self.rebuilding=False
        self.filter_rebuilt.emit()

    def set_search_query(self, query: str) -> None:
        norm = (query or "").strip()
        if norm == self._search_query:
            return
        self._search_query = norm
        self._search_tokens = [tok for tok in norm.lower().split() if tok]
        self._refresh_filter()
        self.filter_changed.emit()

    def set_status_filter(self, status_key: str) -> None:
        key = (status_key or "all").strip().lower()
        if key not in ("all", "work", "printable", "review", "goods", "duplicate", "submitted", "unknown", "failed"):
            key = "all"
        if key == self._status_filter:
            return
        self._status_filter = key
        self._refresh_filter()
        self.filter_changed.emit()

    def reset_filters(self) -> None:
        changed = bool(self._search_query or self._status_filter != "all")
        self._search_query = ""
        self._search_tokens = []
        self._status_filter = "all"
        if changed:
            self._refresh_filter()
            self.filter_changed.emit()

    def _waybill_model(self) -> WaybillTableModel | None:
        src = self.sourceModel()
        return src if isinstance(src, WaybillTableModel) else None

    def _record_matches_status(self, rec: WaybillRecord) -> bool:
        st = self._status_filter
        if st == "all":
            return True
        if getattr(rec,"_trial","") and st in ("printable","submitted"):
            return st=="submitted"
        if st == "work":
            return (not rec.tracking_no or rec.batch_state not in (BATCH_STATE_SUBMITTED, BATCH_STATE_PRINTED,
                                           BATCH_STATE_CONFIRMED)) and not getattr(rec, "_trial", "")
        if st == "printable":
            return is_record_safe_printable(rec) and rec.batch_state == BATCH_STATE_PENDING
        if st == "goods":
            return bool(rec.goods_review)
        if st == "review":
            return bool(rec.needs_review and rec.batch_state=="pending" and not getattr(rec,"_trial",""))
        if st == "duplicate":
            return bool(rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE)
        if st == "submitted":
            return rec.batch_state in (BATCH_STATE_SUBMITTED, BATCH_STATE_PRINTED, BATCH_STATE_CONFIRMED)
        if st == "unknown":
            return rec.batch_state == BATCH_STATE_UNKNOWN
        if st == "failed":
            return rec.batch_state == BATCH_STATE_FAILED
        return True

    def _is_unfiltered(self) -> bool:
        return (not self._search_tokens) and (self._status_filter == "all")

    def _record_matches_tokens(self, model: WaybillTableModel, page_id: str) -> bool:
        if not self._search_tokens:
            return True
        blob = model.get_search_blob(page_id)
        for tok in self._search_tokens:
            if tok not in blob:
                return False
        return True

    def _record_accepted(self, model: WaybillTableModel, page_id: str, rec: WaybillRecord) -> bool:
        return self._record_matches_status(rec) and self._record_matches_tokens(model, page_id)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        # 极速 O(1) 短路：无搜索词且状态为「全部」时直接放行所有行
        if not self._search_tokens and self._status_filter == "all":
            return True
        model = self._waybill_model()
        if model is None:
            return True
        dr = model.display_row_at(source_row)
        if dr is None:
            return False
        if dr.kind == "record":
            rec = model.get_record(dr.page_id)
            return rec is not None and self._record_accepted(model, dr.page_id, rec)

        # 分组头行：仅当该快递组内至少有 1 条可见记录时显示
        carrier = dr.carrier
        for i in range(source_row + 1, model.rowCount()):
            next_dr = model.display_row_at(i)
            if next_dr is None or next_dr.kind == "group":
                break
            if next_dr.carrier == carrier:
                rec = model.get_record(next_dr.page_id)
                if rec is not None and self._record_accepted(model, next_dr.page_id, rec):
                    return True
        return False

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> Any:
        # 展示屏序：按当前筛选可见顺序编号 1..N，分组头动态汇总可见计数
        if index.isValid():
            model = self._waybill_model()
            if model is not None:
                if role == ROLE_SCREEN_SEQ:
                    if not model.grouped_by_carrier:
                        return index.row() + 1
                    src_idx = self.mapToSource(index)
                    dr = model.display_row_at(src_idx.row())
                    if dr is not None and dr.kind == "record":
                        self._ensure_seq_cache()
                        return self._seq_cache.get(index.row(), 0)
                    return 0
                if role == ROLE_GROUP_INFO:
                    src_idx = self.mapToSource(index)
                    dr = model.display_row_at(src_idx.row())
                    if dr is not None and dr.kind == "group":
                        if self._is_unfiltered():
                            return (dr.carrier, dr.count, dr.review_count, dr.dup_count)
                        vis_cnt = 0
                        rev_cnt = 0
                        dup_cnt = 0
                        for r in range(index.row() + 1, self.rowCount()):
                            s_i = self.mapToSource(self.index(r, 0))
                            r_dr = model.display_row_at(s_i.row())
                            if r_dr is None or r_dr.kind == "group":
                                break
                            rec = model.get_record(r_dr.page_id)
                            if rec is not None:
                                vis_cnt += 1
                                if rec.needs_review:
                                    rev_cnt += 1
                                if rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE:
                                    dup_cnt += 1
                        return (dr.carrier, vis_cnt, rev_cnt, dup_cnt)
        return super().data(index, role)

    # ------------------------------------------------------------------
    # 筛选态精确查询与操作接口
    # ------------------------------------------------------------------
    def visible_records(self) -> list[WaybillRecord]:
        model = self._waybill_model()
        if model is None:
            return []
        if self._is_unfiltered() and not model.grouped_by_carrier:
            return list(model.records)
        out: list[WaybillRecord] = []
        for r in range(self.rowCount()):
            src_row = self.mapToSource(self.index(r, 0)).row()
            dr = model.display_row_at(src_row)
            if dr is not None and dr.kind == "record":
                rec = model.get_record(dr.page_id)
                if rec is not None:
                    out.append(rec)
        return out

    def visible_page_ids(self) -> list[str]:
        return [ensure_record_page_id(r) for r in self.visible_records()]

    def selection(self, visible=None):
        """Checked rows in screen order, including blocked rows. Count every hidden check."""
        model = self._waybill_model()
        if model is None:
            return [], 0
        checked = [r for r in (self.visible_records() if visible is None else visible) if r.selected]
        return checked, sum(bool(r.selected) for r in model.records) - len(checked)

    def visible_selected_records(self) -> tuple[list[WaybillRecord], int]:
        """返回 (当前可见已勾选可打记录列表[按屏序], 被筛选隐藏但已勾选的记录数)。"""
        rows, hidden = self.selection()
        return [r for r in rows if r.is_printable], hidden

    def visible_safe_page_ids(self) -> list[str]:
        """返回当前可见且安全可打（非重复、非待核、非未知/失败）的 page_id 列表。"""
        return [
            ensure_record_page_id(r)
            for r in self.visible_records()
            if is_record_safe_printable(r)
        ]

    def proxy_row_for_page_id(self, page_id: str) -> int:
        model = self._waybill_model()
        if model is None:
            return -1
        src_row = model.display_row_for_page_id(page_id)
        if src_row < 0:
            return -1
        p_idx = self.mapFromSource(model.index(src_row, 0))
        return p_idx.row() if p_idx.isValid() else -1

    def page_id_at_proxy_row(self, proxy_row: int) -> str:
        if not (0 <= proxy_row < self.rowCount()):
            return ""
        val = self.data(self.index(proxy_row, 0), ROLE_PAGE_ID)
        return str(val or "")

    def move_visible_page(self, page_id: str, delta: int) -> bool:
        model = self._waybill_model()
        if model is None:
            return False
        return model.move_page_within_visible(page_id, delta, self.visible_page_ids())

    def reorder_visible_drag(self, src_page_id: str, dst_page_id: str) -> bool:
        model = self._waybill_model()
        if model is None:
            return False
        return model.reorder_visible_drag(src_page_id, dst_page_id, self.visible_page_ids())

    def filters_summary_dict(self) -> dict[str, str]:
        summary: dict[str, str] = {}
        if self._search_query:
            summary["关键词"] = self._search_query
        if self._status_filter != "all":
            labels = {
                "work": "待处理",
                "printable": "可打",
                "review": "打印待核",
                "goods": "商品未齐",
                "duplicate": "重复",
                "submitted": "已打印",
                "unknown": "中断未知",
            }
            summary["状态筛选"] = labels.get(self._status_filter, self._status_filter)
        model = self._waybill_model()
        if model is not None and model.grouped_by_carrier:
            summary["视图模式"] = "按快递分组"
        return summary


# ---------------------------------------------------------------------------
# 3. WaybillItemDelegate — 原生零卡顿自绘委托
# ---------------------------------------------------------------------------
class WaybillItemDelegate(QStyledItemDelegate):
    """自绘状态胶囊、快递品牌色点、多款 +N款 徽标、运单号复制微按钮与分组头横栏。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ui_font = get_ui_font(12)
        self._ui_bold = get_ui_font(12, bold=True)
        self._pill_font = get_ui_font(11, bold=True)
        self._mono_font = get_mono_font(12)
        self._mono_small = get_mono_font(11)
        self._hover_copy_row: int = -1

    def set_hover_copy_row(self, row: int) -> None:
        self._hover_copy_row = row

    @staticmethod
    def checkbox_rect(cell_rect: QRect) -> QRect:
        size = 15
        x = cell_rect.left() + 10
        y = cell_rect.top() + (cell_rect.height() - size) // 2
        return QRect(x, y, size, size)

    @staticmethod
    def copy_button_rect(cell_rect: QRect) -> QRect:
        btn_w = 24
        btn_h = 22
        x = cell_rect.right() - btn_w - 6
        y = cell_rect.top() + (cell_rect.height() - btn_h) // 2
        return QRect(x, y, btn_w, btn_h)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        kind = index.data(ROLE_ROW_KIND)
        if kind == "group":
            return QSize(option.rect.width(), 32)
        return QSize(option.rect.width(), 38)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        kind = index.data(ROLE_ROW_KIND)
        if kind == "group":
            self._paint_group_cell(painter, option, index)
            painter.restore()
            return

        rect = option.rect
        col = index.column()
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        status_key = str(index.data(ROLE_STATUS_KEY) or "pending")

        # 行底色：选中蓝 > 重复/未知极淡红底 > 交替浅灰 > 纯白
        if is_selected:
            bg = QColor(COLORS["selection_bg"])
        elif is_hover:
            bg = QColor(COLORS["hover_bg"])
        elif status_key in ("duplicate", "unknown"):
            bg = QColor("#FFF8F8")
        elif status_key == "needs_review":
            bg = QColor("#FFFDF5")
        elif index.row() % 2 == 1:
            bg = QColor(COLORS["surface_alt"])
        else:
            bg = QColor(COLORS["surface"])

        painter.fillRect(rect, bg)

        # 选中行左侧 3px 聚焦蓝条（仅首列绘制）
        if is_selected and col == COL_SELECT:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(COLORS["selection_accent"]))

        # 底部水平细发丝线（无丑陋竖网格线）
        painter.setPen(QPen(QColor(COLORS["hairline"]), 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        if col == COL_SELECT:
            self._paint_select_cell(painter, rect, index)
        elif col == COL_CARRIER:
            self._paint_carrier_cell(painter, rect, index)
        elif col == COL_TRACKING:
            self._paint_tracking_cell(painter, rect, index, is_hover=is_hover)
        elif col == COL_THREE_SEG:
            self._paint_mono_text(painter, rect, str(index.data(Qt.ItemDataRole.DisplayRole) or "—"), COLORS["ink_primary"])
        elif col == COL_REGION:
            self._paint_text(painter, rect, str(index.data(Qt.ItemDataRole.DisplayRole) or "—"), COLORS["ink_secondary"])
        elif col == COL_PRODUCTS:
            self._paint_products_cell(painter, rect, index)
        elif col == COL_REMARK:
            remark_txt = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
            color = COLORS["amber"] if remark_txt else COLORS["ink_muted"]
            self._paint_text(painter, rect, remark_txt or "—", color)
        elif col == COL_AI:
            self._paint_reading(painter,rect,index.data(ROLE_AI))
        elif col == COL_STATUS:
            self._paint_status_pill(painter, rect, status_key, str(index.data(ROLE_STATUS_TEXT) or "待打印"))
        elif col == COL_SOURCE:
            self._paint_mono_text(painter, rect, str(index.data(Qt.ItemDataRole.DisplayRole) or "—"), COLORS["ink_muted"], small=True)

        painter.restore()

    def _paint_group_cell(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        rect = option.rect
        painter.fillRect(rect, QColor(COLORS["surface_subtle"]))
        painter.setPen(QPen(QColor(COLORS["border"]), 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())
        painter.drawLine(rect.left(), rect.top(), rect.right(), rect.top())

        if index.column() != 0:
            return

        info = index.data(ROLE_GROUP_INFO) or ("待确认", 0, 0, 0)
        carrier, count, rev_cnt, dup_cnt = info
        dot_color = get_carrier_color(str(carrier))

        # 快递品牌色严格仅用于左侧 3px 竖条与 8px 色点
        painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), dot_color)

        x = rect.left() + 14
        cy = rect.center().y()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(dot_color))
        painter.drawEllipse(QPoint(x + 4, cy), 4, 4)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        x += 16

        painter.setFont(self._ui_bold)
        painter.setPen(QColor(COLORS["ink_primary"]))
        fm = QFontMetrics(self._ui_bold)
        title = str(carrier)
        tw = fm.horizontalAdvance(title)
        painter.drawText(QRect(x, rect.top(), tw + 8, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, title)
        x += tw + 12

        # 高对比浅底计数与语义微胶囊（绝不叠用深色画刷）
        x = self._draw_inline_pill(
            painter, x, cy, f"{count} 单", "#334155", "#E2E8F0", "#CBD5E1"
        )
        if rev_cnt > 0:
            x = self._draw_inline_pill(
                painter, x + 6, cy, f"待核 {rev_cnt}", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"]
            )
        if dup_cnt > 0:
            self._draw_inline_pill(
                painter, x + 6, cy, f"重复 {dup_cnt}", COLORS["crimson"], COLORS["crimson_bg"], COLORS["crimson_border"]
            )

    def _draw_inline_pill(
        self,
        painter: QPainter,
        left_x: int,
        center_y: int,
        text: str,
        fg: str,
        bg: str,
        border: str,
    ) -> int:
        painter.setFont(self._pill_font)
        fm = QFontMetrics(self._pill_font)
        w = fm.horizontalAdvance(text) + 14
        h = 20
        r = QRectF(left_x, center_y - h / 2.0, w, h)
        path = QPainterPath()
        path.addRoundedRect(r, 10.0, 10.0)
        painter.fillPath(path, QColor(bg))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(border), 1))
        painter.drawPath(path)
        painter.setPen(QColor(fg))
        painter.drawText(r, Qt.AlignmentFlag.AlignCenter, text)
        return int(left_x + w)

    def _paint_select_cell(self, painter: QPainter, rect: QRect, index: QModelIndex) -> None:
        checked = bool(index.data(ROLE_ROW_CHECKED))
        cb = self.checkbox_rect(rect)

        path = QPainterPath()
        path.addRoundedRect(QRectF(cb), 3.5, 3.5)
        if checked:
            painter.fillPath(path, QColor(COLORS["primary"]))
            painter.setPen(QPen(QColor(COLORS["primary"]), 1))
            painter.drawPath(path)
            # 白色勾选对勾
            pen = QPen(QColor("#FFFFFF"), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawLine(cb.left() + 3, cb.top() + 8, cb.left() + 6, cb.top() + 11)
            painter.drawLine(cb.left() + 6, cb.top() + 11, cb.left() + 12, cb.top() + 4)
        else:
            painter.fillPath(path, QColor(COLORS["surface"]))
            painter.setPen(QPen(QColor(COLORS["border_strong"]), 1.3))
            painter.drawPath(path)

        # 屏序数字（优先取代理屏序）
        seq_val = index.data(ROLE_SCREEN_SEQ)
        seq_text = str(seq_val if seq_val is not None else index.data(Qt.ItemDataRole.DisplayRole) or "")
        seq_rect = QRect(cb.right() + 6, rect.top(), rect.right() - cb.right() - 12, rect.height())
        painter.setFont(self._mono_small)
        painter.setPen(QColor(COLORS["ink_secondary"]))
        painter.drawText(seq_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, seq_text)

    def _paint_carrier_cell(self, painter: QPainter, rect: QRect, index: QModelIndex) -> None:
        carrier = str(index.data(Qt.ItemDataRole.DisplayRole) or "待确认")
        dot_color = get_carrier_color(carrier)
        cx = rect.left() + 12
        cy = rect.center().y()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(dot_color))
        painter.drawEllipse(QPoint(cx, cy), 4, 4)

        txt_rect = QRect(cx + 9, rect.top(), max(10, rect.width() - 24), rect.height())
        painter.setFont(self._ui_bold if carrier not in ("待确认", "未知") else self._ui_font)
        painter.setPen(QColor(COLORS["ink_primary"]))
        fm = QFontMetrics(painter.font())
        elided = fm.elidedText(carrier, Qt.TextElideMode.ElideRight, txt_rect.width())
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

    def _paint_tracking_cell(
        self,
        painter: QPainter,
        rect: QRect,
        index: QModelIndex,
        *,
        is_hover: bool,
    ) -> None:
        tn = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip()
        if not tn:
            self._draw_inline_pill(
                painter,
                rect.left() + 8,
                rect.center().y(),
                original_caption(index.data(ROLE_PAGE_ID)),
                COLORS["amber"],
                COLORS["amber_bg"],
                COLORS["amber_border"],
            )
            return

        btn_rect = self.copy_button_rect(rect)
        txt_rect = QRect(rect.left() + 8, rect.top(), max(20, btn_rect.left() - rect.left() - 12), rect.height())
        painter.setFont(self._mono_font)
        painter.setPen(QColor(COLORS["primary"]))
        fm = QFontMetrics(self._mono_font)
        elided = fm.elidedText(tn, Qt.TextElideMode.ElideMiddle, txt_rect.width())
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        # 右侧清爽复制微按钮（悬停更清晰，常态极轻描边方便随时点击）
        btn_hover = is_hover or (self._hover_copy_row == index.row())
        btn_bg = QColor(COLORS["primary_soft"]) if btn_hover else QColor(COLORS["surface_alt"])
        btn_border = QColor(COLORS["primary_border"]) if btn_hover else QColor(COLORS["border"])
        icon_color = QColor(COLORS["primary"]) if btn_hover else QColor(COLORS["ink_muted"])

        path = QPainterPath()
        path.addRoundedRect(QRectF(btn_rect), 4.0, 4.0)
        painter.fillPath(path, btn_bg)
        painter.setPen(QPen(btn_border, 1))
        painter.drawPath(path)

        # 双矩形复制矢量图标
        painter.setPen(QPen(icon_color, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        ix = btn_rect.left() + 6
        iy = btn_rect.top() + 5
        painter.drawRect(QRect(ix + 3, iy, 8, 9))
        painter.fillRect(QRect(ix, iy + 3, 8, 9), btn_bg)
        painter.drawRect(QRect(ix, iy + 3, 8, 9))

    def _paint_products_cell(self, painter: QPainter, rect: QRect, index: QModelIndex) -> None:
        painter.save()
        painter.setClipRect(rect)
        summary = str(index.data(Qt.ItemDataRole.DisplayRole) or "—")
        extra_cnt = int(index.data(ROLE_ITEM_EXTRA_COUNT) or 0)

        right_pad = 8
        pill_w = 0
        pill_text = ""
        show_pill = False
        if extra_cnt > 0:
            pill_text = f"+{extra_cnt}款"
            fm_p = QFontMetrics(self._pill_font)
            pill_w = fm_p.horizontalAdvance(pill_text) + 12
            if rect.width() >= pill_w + 36:
                show_pill = True
                right_pad = pill_w + 12

        txt_rect = QRect(rect.left() + 8, rect.top(), max(16, rect.width() - 8 - right_pad), rect.height())
        painter.setFont(self._ui_font)
        painter.setPen(QColor(COLORS["ink_primary"] if summary != "—" else COLORS["ink_muted"]))
        fm = QFontMetrics(self._ui_font)
        elided = fm.elidedText(summary, Qt.TextElideMode.ElideRight, txt_rect.width())
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        if show_pill:
            pill_left = rect.right() - pill_w - 6
            self._draw_inline_pill(
                painter,
                pill_left,
                rect.center().y(),
                pill_text,
                COLORS["primary"],
                COLORS["primary_soft"],
                COLORS["primary_border"],
            )
        painter.restore()

    def _paint_reading(self,painter,rect,mark):
        if not mark:
            painter.setFont(self._ui_font)
            painter.setPen(QColor(COLORS["ink_muted"]))
            painter.drawText(rect,Qt.AlignCenter,"—")
            return
        title,hint,color=mark
        fg,bg={"blue":("#124db9","#dceaff"),"green":("#00634f","#d8f5eb"),
               "gold":("#904200","#ffefd3"),"red":("#a51c32","#ffe3e7")}[color]
        painter.setClipRect(rect)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(bg))
        badge=rect.adjusted(4,2 if hint else 7,-4,-3 if hint else -8)
        painter.drawRoundedRect(badge,5,5)
        painter.setPen(QColor(fg))
        painter.setFont(self._ui_bold if rect.width()>=58 else self._pill_font)
        painter.drawText(rect.adjusted(0,0,0,-14 if hint else 0),Qt.AlignCenter,title)
        if hint:
            painter.setFont(self._pill_font)
            painter.drawText(rect.adjusted(0,15,0,0),Qt.AlignCenter,hint)

    def _paint_status_pill(self, painter: QPainter, rect: QRect, status_key: str, text: str) -> None:
        st = get_status_style(status_key)
        painter.setFont(self._pill_font)
        fm = QFontMetrics(self._pill_font)
        w = min(rect.width() - 10, fm.horizontalAdvance(text) + 16)
        h = 22
        x = rect.left() + (rect.width() - w) / 2.0
        y = rect.top() + (rect.height() - h) / 2.0
        r = QRectF(x, y, w, h)
        path = QPainterPath()
        path.addRoundedRect(r, 11.0, 11.0)
        painter.fillPath(path, QColor(st.bg))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(st.border), 1))
        painter.drawPath(path)
        painter.setPen(QColor(st.fg))
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, int(w - 6))
        painter.drawText(r, Qt.AlignmentFlag.AlignCenter, elided)

    def _paint_text(self, painter: QPainter, rect: QRect, text: str, color: str) -> None:
        txt_rect = rect.adjusted(8, 0, -8, 0)
        painter.setFont(self._ui_font)
        painter.setPen(QColor(color))
        fm = QFontMetrics(self._ui_font)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(10, txt_rect.width()))
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

    def _paint_mono_text(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        color: str,
        *,
        small: bool = False,
    ) -> None:
        txt_rect = rect.adjusted(8, 0, -8, 0)
        font = self._mono_small if small else self._mono_font
        painter.setFont(font)
        painter.setPen(QColor(color))
        fm = QFontMetrics(font)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(10, txt_rect.width()))
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)


# ---------------------------------------------------------------------------
# 4. WaybillHeaderView — 表头三态全选复选框 + 丝滑列拖拽重排 + 右键菜单
# ---------------------------------------------------------------------------
class WaybillHeaderView(QHeaderView):
    """自研高精度水平表头：
    - 第 0 列「选/序」固定在最左视觉位 0，内嵌三态全选复选框，自身不可拖动且禁止其他列越过；
    - 其余全部业务列（快递/运单号/三段码/省市/商品/备注/状态/来源）均支持超阈值丝滑自由左右拖动，
      实时绘制半透明悬浮列头与钴蓝竖向插入定位线，按可见列中线连续计算落点（彻底消除左移固定一位与回弹缺陷）；
    - 严格区分列边界 resize handle 与列头拖拽，不破坏原生列宽调整；
    - 支持右键上下文菜单隐藏/显示列与一键恢复默认。
    """

    select_all_clicked = Signal()
    column_reordered = Signal(int, int, int)  # (logical_index, old_visual, new_visual)
    column_resized_by_user = Signal(int, int)  # (logical_index, new_size)
    header_context_menu_requested = Signal(int, QPoint)  # (logical_index, global_pos)

    _RESIZE_HANDLE_MARGIN = 5

    def __init__(self, parent: QWidget | None = None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setSectionsMovable(False)  # 由本类自研拖拽接管，彻底规避 Qt6 原生拖拽 + Stretch 缺陷
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setStretchLastSection(False)
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_custom_context_menu)

        self._ui_bold_small = get_ui_font(11, bold=True)
        self._check_state: Qt.CheckState = Qt.CheckState.Unchecked
        self._hover_section: int = -1

        self._pressed_select_col: bool = False
        self._resizing_active: bool = False
        self._resize_start_widths: dict[int, int] = {}

        # 自研列头拖拽状态
        self._drag_candidate_logical: int = -1
        self._drag_press_pos: QPoint | None = None
        self._drag_active: bool = False
        self._drag_cursor_x: int = 0
        self._drag_grab_offset_x: int = 0
        self._drag_target_visual: int = -1
        self._drag_drop_line_x: int = -1

    # ------------------------------------------------------------------
    # 三态复选框状态接口
    # ------------------------------------------------------------------
    def check_state(self) -> Qt.CheckState:
        return self._check_state

    def set_check_state(self, state: Qt.CheckState) -> None:
        if state == self._check_state:
            return
        self._check_state = state
        self.viewport().update()

    @staticmethod
    def select_checkbox_rect(section_rect: QRect) -> QRect:
        """与数据行 WaybillItemDelegate.checkbox_rect 保持完全一致的左对齐与尺寸。"""
        size = 15
        x = section_rect.left() + 10
        y = section_rect.top() + (section_rect.height() - size) // 2
        return QRect(x, y, size, size)

    @property
    def is_dragging_column(self) -> bool:
        return self._drag_active

    # ------------------------------------------------------------------
    # 可见列与拖拽落点计算（支持任意隐藏列与跨多列左右拖动）
    # ------------------------------------------------------------------
    def visible_logical_columns(self) -> list[int]:
        out: list[int] = []
        for v in range(self.count()):
            logical = self.logicalIndex(v)
            if logical >= 0 and not self.isSectionHidden(logical):
                out.append(logical)
        return out

    def _is_on_resize_handle(self, pos_x: int) -> bool:
        for logical in self.visible_logical_columns():
            right_edge = self.sectionViewportPosition(logical) + self.sectionSize(logical)
            if abs(pos_x - right_edge) <= self._RESIZE_HANDLE_MARGIN:
                return True
        return False

    def _compute_drag_target(self, src_logical: int, cursor_x: int) -> tuple[int, int]:
        """根据鼠标 X 坐标与当前各可见业务列中线连续计算目标落点，返回 (target_visual, drop_line_x)。"""
        vis_cols = self.visible_logical_columns()
        movable = [c for c in vis_cols if c != FIXED_LEFT_COLUMN]
        cur_visual = self.visualIndex(src_logical)
        if src_logical == FIXED_LEFT_COLUMN or src_logical not in movable:
            return cur_visual, -1

        others = [c for c in movable if c != src_logical]
        if not others:
            return cur_visual, -1

        insert_idx = 0
        for col in others:
            mid = self.sectionViewportPosition(col) + self.sectionSize(col) * 0.5
            if cursor_x >= mid:
                insert_idx += 1
            else:
                break

        if insert_idx == 0:
            line_x = self.sectionViewportPosition(FIXED_LEFT_COLUMN) + self.sectionSize(FIXED_LEFT_COLUMN)
        else:
            prev_c = others[insert_idx - 1]
            line_x = self.sectionViewportPosition(prev_c) + self.sectionSize(prev_c)

        # 若新可见排列与原可见排列完全相同，视为原地不动（不误跨隐藏列）
        new_movable = others[:insert_idx] + [src_logical] + others[insert_idx:]
        if new_movable == movable:
            return cur_visual, int(line_x)

        # 将可见插槽精确映射回完整视觉序列（包含隐藏列）
        full_visual = [self.logicalIndex(v) for v in range(self.count())]
        if src_logical in full_visual:
            full_visual.remove(src_logical)

        if insert_idx == 0:
            fixed_pos = full_visual.index(FIXED_LEFT_COLUMN) if FIXED_LEFT_COLUMN in full_visual else -1
            new_full_pos = fixed_pos + 1
        elif insert_idx < len(others):
            anchor_col = others[insert_idx]
            new_full_pos = full_visual.index(anchor_col)
        else:
            anchor_col = others[-1]
            new_full_pos = full_visual.index(anchor_col) + 1

        full_visual.insert(new_full_pos, src_logical)
        target_visual = max(1, full_visual.index(src_logical))
        return target_visual, int(line_x)

    def _reset_drag_state(self) -> None:
        was_active = self._drag_active
        self._drag_candidate_logical = -1
        self._drag_press_pos = None
        self._drag_active = False
        self._drag_target_visual = -1
        self._drag_drop_line_x = -1
        if was_active:
            self.unsetCursor()
            self.viewport().update()

    # ------------------------------------------------------------------
    # 鼠标 / 键盘 / 右键事件
    # ------------------------------------------------------------------
    def _on_custom_context_menu(self, pos: QPoint) -> None:
        logical = self.logicalIndexAt(pos)
        self.header_context_menu_requested.emit(logical, self.viewport().mapToGlobal(pos))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        pos = event.position().toPoint()
        # 1. 列边界 resize handle 区域完全交由原生 QHeaderView 调整列宽
        if self._is_on_resize_handle(pos.x()):
            self._resizing_active = True
            self._resize_start_widths = {c: self.sectionSize(c) for c in range(self.count())}
            super().mousePressEvent(event)
            return

        logical = self.logicalIndexAt(pos)
        if logical < 0:
            super().mousePressEvent(event)
            return

        # 2. 第 0 列「选/序」固定不可拖动，仅响应点击全选/反选
        if logical == FIXED_LEFT_COLUMN:
            self._pressed_select_col = True
            event.accept()
            return

        # 3. 其余全部业务列进入拖拽候选（超过系统 startDragDistance 才激活拖拽）
        self._drag_candidate_logical = logical
        self._drag_press_pos = pos
        self._drag_active = False
        self._drag_cursor_x = pos.x()
        self._drag_target_visual = self.visualIndex(logical)
        self._drag_drop_line_x = -1
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()

        if self._resizing_active:
            super().mouseMoveEvent(event)
            return

        if self._drag_candidate_logical >= 0 and (event.buttons() & Qt.MouseButton.LeftButton):
            if not self._drag_active:
                if (
                    self._drag_press_pos is not None
                    and (pos - self._drag_press_pos).manhattanLength() >= QApplication.startDragDistance()
                ):
                    self._drag_active = True
                    sec_left = self.sectionViewportPosition(self._drag_candidate_logical)
                    self._drag_grab_offset_x = self._drag_press_pos.x() - sec_left
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._drag_active:
                self._drag_cursor_x = pos.x()
                target_v, line_x = self._compute_drag_target(self._drag_candidate_logical, pos.x())
                self._drag_target_visual = target_v
                self._drag_drop_line_x = line_x
                self.viewport().update()
            event.accept()
            return

        new_hover = self.logicalIndexAt(pos)
        if new_hover != self._hover_section:
            self._hover_section = new_hover
            self.viewport().update()

        if self._is_on_resize_handle(pos.x()):
            super().mouseMoveEvent(event)
            return

        super().mouseMoveEvent(event)
        if new_hover == FIXED_LEFT_COLUMN:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()

        if self._resizing_active:
            self._resizing_active = False
            super().mouseReleaseEvent(event)
            # 保障第 0 列宽度足以清晰容纳复选框与「选/序」文案
            if self.sectionSize(FIXED_LEFT_COLUMN) < MIN_SELECT_COLUMN_WIDTH:
                self.resizeSection(FIXED_LEFT_COLUMN, MIN_SELECT_COLUMN_WIDTH)
            for col in range(self.count()):
                if self.isSectionHidden(col):
                    continue
                cur_w = self.sectionSize(col)
                old_w = self._resize_start_widths.get(col, cur_w)
                if cur_w != old_w:
                    self.column_resized_by_user.emit(col, cur_w)
            self._resize_start_widths.clear()
            return

        if self._pressed_select_col:
            self._pressed_select_col = False
            if event.button() == Qt.MouseButton.LeftButton and self.logicalIndexAt(pos) == FIXED_LEFT_COLUMN:
                self.select_all_clicked.emit()
            event.accept()
            return

        if self._drag_candidate_logical >= 0:
            src_logical = self._drag_candidate_logical
            was_dragging = self._drag_active
            if was_dragging:
                target_visual, _ = self._compute_drag_target(src_logical, pos.x())
                old_visual = self.visualIndex(src_logical)
                self._reset_drag_state()
                if target_visual >= 1 and target_visual != old_visual:
                    self.moveSection(old_visual, target_visual)
                    self.column_reordered.emit(src_logical, old_visual, target_visual)
            else:
                self._reset_drag_state()
                if event.button() == Qt.MouseButton.LeftButton and self.logicalIndexAt(pos) == src_logical:
                    self.sectionClicked.emit(src_logical)
            event.accept()
            return

        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._drag_active:
            self._reset_drag_state()
            event.accept()
            return
        super().keyPressEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_section != -1:
            self._hover_section = -1
            self.viewport().update()
        if not self._drag_active:
            self.unsetCursor()
        super().leaveEvent(event)

    # ------------------------------------------------------------------
    # 自绘表头：第 0 列三态复选框 + 拖拽悬浮列头与钴蓝定位线
    # ------------------------------------------------------------------
    def paintSection(self, painter: QPainter, rect: QRect, logicalIndex: int) -> None:
        if logicalIndex == FIXED_LEFT_COLUMN:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            hovered = (self._hover_section == FIXED_LEFT_COLUMN) and not self._drag_active
            bg = QColor(COLORS["surface_subtle"] if hovered else COLORS["surface_alt"])
            painter.fillRect(rect, bg)
            painter.setPen(QPen(QColor(COLORS["border"]), 1))
            painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())
            painter.setPen(QPen(QColor(COLORS["hairline"]), 1))
            painter.drawLine(rect.right(), rect.top() + 5, rect.right(), rect.bottom() - 5)

            cb = self.select_checkbox_rect(rect)
            path = QPainterPath()
            path.addRoundedRect(QRectF(cb), 3.5, 3.5)

            if self._check_state == Qt.CheckState.Checked:
                painter.fillPath(path, QColor(COLORS["primary"]))
                painter.setPen(QPen(QColor(COLORS["primary"]), 1))
                painter.drawPath(path)
                pen = QPen(QColor("#FFFFFF"), 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.drawLine(cb.left() + 3, cb.top() + 8, cb.left() + 6, cb.top() + 11)
                painter.drawLine(cb.left() + 6, cb.top() + 11, cb.left() + 12, cb.top() + 4)
            elif self._check_state == Qt.CheckState.PartiallyChecked:
                painter.fillPath(path, QColor(COLORS["primary"]))
                painter.setPen(QPen(QColor(COLORS["primary"]), 1))
                painter.drawPath(path)
                pen = QPen(QColor("#FFFFFF"), 2.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                cy = cb.center().y()
                painter.drawLine(cb.left() + 4, cy, cb.right() - 4, cy)
            else:
                painter.fillPath(path, QColor(COLORS["surface"]))
                border_col = COLORS["primary"] if hovered else COLORS["border_strong"]
                painter.setPen(QPen(QColor(border_col), 1.3))
                painter.drawPath(path)

            txt_left = cb.right() + 6
            txt_rect = QRect(txt_left, rect.top(), max(12, rect.right() - txt_left - 4), rect.height())
            painter.setFont(self._ui_bold_small)
            painter.setPen(QColor(COLORS["ink_primary"] if hovered else COLORS["ink_secondary"]))
            label = TABLE_COLUMNS[FIXED_LEFT_COLUMN] if FIXED_LEFT_COLUMN < len(TABLE_COLUMNS) else "选/序"
            fm = QFontMetrics(self._ui_bold_small)
            elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, txt_rect.width())
            painter.drawText(txt_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
            painter.restore()
            return

        super().paintSection(painter, rect, logicalIndex)

        # 源列拖拽时在原位置叠加柔和半透明虚线占位提示
        if self._drag_active and logicalIndex == self._drag_candidate_logical:
            painter.save()
            painter.fillRect(rect, QColor(241, 245, 249, 175))
            pen = QPen(QColor(COLORS["primary_border"]), 1, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawRect(rect.adjusted(1, 1, -1, -2))
            painter.restore()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self._drag_active or self._drag_candidate_logical < 0:
            return

        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        vp_rect = self.viewport().rect()

        # 1. 半透明悬浮列头跟随光标移动（严格限制在固定列右侧区域内）
        col = self._drag_candidate_logical
        ghost_w = max(56, self.sectionSize(col))
        ghost_h = max(20, vp_rect.height() - 4)
        min_x = self.sectionViewportPosition(FIXED_LEFT_COLUMN) + self.sectionSize(FIXED_LEFT_COLUMN)
        max_x = max(min_x, vp_rect.width() - ghost_w)
        ghost_x = max(min_x, min(max_x, self._drag_cursor_x - self._drag_grab_offset_x))
        ghost_rect = QRectF(float(ghost_x), 2.0, float(ghost_w), float(ghost_h))

        ghost_path = QPainterPath()
        ghost_path.addRoundedRect(ghost_rect, 5.0, 5.0)
        painter.fillPath(ghost_path, QColor(255, 255, 255, 232))
        painter.setPen(QPen(QColor(COLORS["primary"]), 1.5))
        painter.drawPath(ghost_path)

        title = TABLE_COLUMNS[col] if 0 <= col < len(TABLE_COLUMNS) else str(col)
        painter.setFont(self._ui_bold_small)
        painter.setPen(QColor(COLORS["primary"]))
        fm = QFontMetrics(self._ui_bold_small)
        elided = fm.elidedText(title, Qt.TextElideMode.ElideRight, max(16, int(ghost_w) - 16))
        painter.drawText(
            ghost_rect.adjusted(8, 0, -8, 0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
        )

        # 2. 清晰钴蓝竖向插入定位线（含上下小圆点锚头）
        if self._drag_drop_line_x >= 0:
            lx = max(2, min(vp_rect.width() - 2, int(self._drag_drop_line_x)))
            painter.setPen(QPen(QColor(COLORS["primary"]), 3))
            painter.drawLine(lx, 3, lx, vp_rect.height() - 3)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(COLORS["primary"])))
            painter.drawEllipse(QPoint(lx, 4), 3, 3)
            painter.drawEllipse(QPoint(lx, vp_rect.height() - 4), 3, 3)

        painter.end()


# ---------------------------------------------------------------------------
# 5. WaybillTableView — 三态全选 + Shift两下区间选 + 表头列管理 + 拖拽调序 + 右键菜单
# ---------------------------------------------------------------------------
class WaybillTableView(QTableView):
    """高性能面单视图：三态表头全选、Shift两点区间勾选、表头右键隐藏/拖拽重排、复制单号、右键菜单。"""

    read_requested = Signal(str)
    original_requested = Signal(str)
    tracking_copied = Signal(str)
    page_selected = Signal(str)  # current page_id
    drag_reordered = Signal(str, str)  # (src_page_id, dst_page_id)
    before_selection = Signal()
    header_select_all_clicked = Signal()
    select_all_applied = Signal(bool, int)  # (checked, count)
    status_hint = Signal(str)
    column_layout_changed = Signal(object)  # TableColumnConfig

    # 上下文菜单动作信号
    read_three_requested = Signal(str)
    action_reprocess_requested = Signal(str)
    action_manual_override_requested = Signal(str)
    action_move_requested = Signal(str, str)  # (page_id, "top"|"up"|"down"|"bottom")
    action_preview_hd_requested = Signal(str)
    action_export_sample_requested = Signal(str)
    action_remove_page_requested = Signal(str)
    action_archive_page_requested = Signal(str)  # page_id -> 移动至完成任务
    action_misprint_batch_requested = Signal(str)  # batch_id -> 错打处理（回退/重打）

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("WaybillTableView")
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(False)  # 由 Delegate 精确控制交替与语义底色
        self.setShowGrid(False)
        self.setMouseTracking(True)
        self.setWordWrap(False)
        self._empty_message = ("队列为空", "导入面单，或在打单软件中选择聚合单打印助手。")
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(38)

        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)  # 自绘更清晰的 2px 蓝线
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        self._header = WaybillHeaderView(self)
        self.setHorizontalHeader(self._header)

        self._delegate = WaybillItemDelegate(self)
        self.setItemDelegate(self._delegate)

        # 行拖拽状态
        self._drag_start_pos: QPoint | None = None
        self._drag_src_page_id: str = ""
        self._drop_indicator_y: int = -1
        self._has_active_group_spans: bool = False
        self._custom_group_rows: set[int] = set()

        # 统一复选框锚点状态（支持普通点+Shift点、全程按住Shift点两下）
        self._check_anchor_page_id: str = ""
        self._check_anchor_target: bool | None = None

        # 列宽与配置同步状态
        self._remembered_widths: dict[int, int] = dict(DEFAULT_COLUMN_WIDTHS)
        self._user_resized_columns: bool = False
        self._applying_col_config: bool = False

        self.customContextMenuRequested.connect(self._on_context_menu)
        self._header.select_all_clicked.connect(self._on_header_select_all_clicked)
        self._header.column_reordered.connect(self._on_header_column_reordered)
        self._header.column_resized_by_user.connect(self._on_header_column_resized)
        self._header.header_context_menu_requested.connect(self._on_header_context_menu)

    def bind_models(self, source_model: WaybillTableModel, proxy_model: WaybillFilterProxyModel) -> None:
        self._source_model = source_model
        self._proxy_model = proxy_model
        self.setModel(proxy_model)

        hdr = self._header
        hdr.setStretchLastSection(False)
        hdr.setHighlightSections(False)
        hdr.setMinimumSectionSize(MIN_COLUMN_WIDTH)
        # 全部列统一设为 Interactive（彻底移除 Stretch 列，根治拖动与列宽异常）
        for col in range(len(TABLE_COLUMNS)):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            w = int(DEFAULT_COLUMN_WIDTHS.get(col, 80))
            self._remembered_widths[col] = w
            self.setColumnWidth(col, w)

        proxy_model.rowsInserted.connect(self._on_proxy_structure_changed)
        proxy_model.rowsRemoved.connect(self._on_proxy_rows_removed)
        proxy_model.modelReset.connect(self._on_proxy_reset_or_layout)
        proxy_model.layoutChanged.connect(self._on_proxy_reset_or_layout)
        proxy_model.filter_rebuilt.connect(self._on_proxy_filter_changed)
        source_model.records_changed.connect(self.sync_header_check_state)
        source_model.selection_state_changed.connect(self.sync_header_check_state)
        source_model.order_changed.connect(self._on_source_order_changed)

        if self.selectionModel() is not None:
            self.selectionModel().currentRowChanged.connect(self._on_current_row_changed)

        self._sync_group_spans()
        self.sync_header_check_state()
        self._fit_flex_column_width()

    # ------------------------------------------------------------------
    # 三态全选与 Shift 两点区间选择锚点管理
    # ------------------------------------------------------------------
    @property
    def check_anchor_row(self) -> int:
        """返回当前有效勾选锚点对应的 proxy 视觉行号，无有效锚点时返回 -1。"""
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None or not self._check_anchor_page_id:
            return -1
        return proxy.proxy_row_for_page_id(self._check_anchor_page_id)

    @property
    def check_anchor_target(self) -> bool | None:
        return self._check_anchor_target

    def clear_check_anchor(self) -> None:
        self._check_anchor_page_id = ""
        self._check_anchor_target = None

    def _on_proxy_structure_changed(self, *args) -> None:
        if getattr(self._proxy_model,"rebuilding",False): return
        self._sync_group_spans()
        self.sync_header_check_state()

    def _on_proxy_rows_removed(self, *args) -> None:
        if getattr(self._proxy_model,"rebuilding",False): return
        self.clear_check_anchor()
        self._sync_group_spans()
        self.sync_header_check_state()

    def _on_proxy_reset_or_layout(self, *args) -> None:
        self.clear_check_anchor()
        self._sync_group_spans()
        self.sync_header_check_state()

    def _on_proxy_filter_changed(self, *args) -> None:
        self.clear_check_anchor()
        self._sync_group_spans()
        self.sync_header_check_state()

    def _on_source_order_changed(self, *args) -> None:
        self.clear_check_anchor()
        self.sync_header_check_state()

    def header_check_state(self) -> Qt.CheckState:
        return self._header.check_state()

    def sync_header_check_state(self) -> Qt.CheckState:
        """根据当前可见/筛选后的所有订单行（跳过分组标题行）同步表头三态复选框。"""
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None:
            self._header.set_check_state(Qt.CheckState.Unchecked)
            return Qt.CheckState.Unchecked

        vis_recs = proxy.visible_records()
        total = len(vis_recs)
        if total == 0:
            state = Qt.CheckState.Unchecked
        else:
            checked_cnt = sum(1 for r in vis_recs if r.selected)
            if checked_cnt <= 0:
                state = Qt.CheckState.Unchecked
            elif checked_cnt >= total:
                state = Qt.CheckState.Checked
            else:
                state = Qt.CheckState.PartiallyChecked

        self._header.set_check_state(state)
        return state

    def toggle_select_all_visible(self) -> tuple[bool, int]:
        """表头三态点击：未选/半选 → 全选当前可见订单行；全选 → 取消勾选全部可见订单行。"""
        self.before_selection.emit()
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)
        if proxy is None or src_model is None:
            return False, 0

        vis_recs = proxy.visible_records()
        if not vis_recs:
            self.sync_header_check_state()
            self.status_hint.emit("当前可见范围内没有可勾选的面单")
            return False, 0

        all_checked = all(r.selected for r in vis_recs)
        new_state = not all_checked
        vis_ids = [ensure_record_page_id(r) for r in vis_recs]
        src_model.set_page_ids_selected(vis_ids, new_state)
        self.clear_check_anchor()
        self.sync_header_check_state()
        self.select_all_applied.emit(new_state, len(vis_ids))
        return new_state, len(vis_ids)

    def select_all_visible(self) -> int:
        """Ctrl+A 快捷全选当前全部可见订单行（跳过分组标题行）。"""
        self.before_selection.emit()
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)
        if proxy is None or src_model is None:
            return 0

        vis_recs = proxy.visible_records()
        if not vis_recs:
            return 0
        vis_ids = [ensure_record_page_id(r) for r in vis_recs]
        src_model.set_page_ids_selected(vis_ids, True)
        self.clear_check_anchor()
        self.sync_header_check_state()
        self.select_all_applied.emit(True, len(vis_ids))
        return len(vis_ids)

    def _on_header_select_all_clicked(self) -> None:
        self.toggle_select_all_visible()
        self.header_select_all_clicked.emit()

    def _screen_seq_for_proxy_row(self, proxy_row: int) -> int:
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None or not (0 <= proxy_row < proxy.rowCount()):
            return proxy_row + 1
        val = proxy.data(proxy.index(proxy_row, COL_SELECT), ROLE_SCREEN_SEQ)
        try:
            seq = int(val)
            if seq > 0:
                return seq
        except (TypeError, ValueError):
            pass
        return proxy_row + 1

    def _handle_shift_click_row(self, proxy_row: int, pid: str, idx: QModelIndex) -> None:
        """处理 Shift 点击两下快速区间勾选（兼容普通点+Shift点 与 全程按住Shift点两下）。"""
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)
        if proxy is None or src_model is None or not pid:
            return

        rec = src_model.get_record(pid)
        if rec is None:
            return

        self.setFocus()
        self.setCurrentIndex(idx)
        self.selectRow(proxy_row)
        anchor_row = self.check_anchor_row

        # 第 1 下（无有效锚点或开启新一轮两下选）：立即切换当前行勾选态并锁定为起点锚点
        if anchor_row < 0 or self._check_anchor_target is None:
            new_target = not bool(rec.selected)
            src_model.set_record_selected(pid, new_target)
            self._check_anchor_page_id = pid
            self._check_anchor_target = new_target
            seq_num = self._screen_seq_for_proxy_row(proxy_row)
            action_word = "勾选" if new_target else "取消勾选"
            self.status_hint.emit(f"已定起点第 {seq_num} 行，按住 Shift 点击终点行即可批量{action_word}区间")
            return

        # 若第 2 下再次点到同一起点行：切换该行状态并重置锚点，避免状态卡住
        if proxy_row == anchor_row:
            new_target = not bool(rec.selected)
            src_model.set_record_selected(pid, new_target)
            self.clear_check_anchor()
            seq_num = self._screen_seq_for_proxy_row(proxy_row)
            action_word = "勾选" if new_target else "取消勾选"
            self.status_hint.emit(f"已{action_word}第 {seq_num} 行")
            return

        # 第 2 下（已有有效锚点）：对当前视觉顺序闭区间 [min, max] 全部可见订单行统一设置起点目标态
        lo = min(anchor_row, proxy_row)
        hi = max(anchor_row, proxy_row)
        target_state = bool(self._check_anchor_target)
        range_pids: list[str] = []
        seq_first = 0
        seq_last = 0
        for r in range(lo, hi + 1):
            r_pid = proxy.page_id_at_proxy_row(r)
            if not r_pid:
                # 自动跳过快递分组标题行
                continue
            range_pids.append(r_pid)
            r_seq = self._screen_seq_for_proxy_row(r)
            if seq_first == 0:
                seq_first = r_seq
            seq_last = r_seq

        if range_pids:
            src_model.set_page_ids_selected(range_pids, target_state)
            action_word = "勾选" if target_state else "取消勾选"
            self.status_hint.emit(
                f"已批量{action_word}第 {seq_first}～{seq_last} 行（共 {len(range_pids)} 单）"
            )

        # 完成本轮两点区间选择，重置锚点以便下一次 Shift 点两下开启全新区间
        self.clear_check_anchor()

    # ------------------------------------------------------------------
    # 列显隐、列顺序与列宽管理（实时同步 + 持久化）
    # ------------------------------------------------------------------
    @staticmethod
    def is_column_required(logical_col: int) -> bool:
        return int(logical_col) in REQUIRED_VISIBLE_COLUMNS

    def column_order(self) -> list[int]:
        hdr = self._header
        return [hdr.logicalIndex(v) for v in range(hdr.count())]

    def hidden_columns(self) -> list[int]:
        return [
            c
            for c in range(len(TABLE_COLUMNS))
            if self.isColumnHidden(c) and c not in REQUIRED_VISIBLE_COLUMNS
        ]

    def set_column_visible(self, logical_col: int, visible: bool, *, emit_change: bool = True) -> bool:
        col = int(logical_col)
        if not (0 <= col < len(TABLE_COLUMNS)):
            return False
        if col in REQUIRED_VISIBLE_COLUMNS and not visible:
            # 必显列（选/序、快递、运单号、AI 状态）严格禁止隐藏
            return False

        currently_hidden = self.isColumnHidden(col)
        want_hidden = not bool(visible)
        if currently_hidden == want_hidden:
            return False

        if want_hidden:
            cur_w = self.columnWidth(col)
            if cur_w > 0:
                self._remembered_widths[col] = cur_w
            self.setColumnHidden(col, True)
        else:
            self.setColumnHidden(col, False)
            restore_w = self._remembered_widths.get(col, DEFAULT_COLUMN_WIDTHS.get(col, 80))
            min_w = MIN_SELECT_COLUMN_WIDTH if col == FIXED_LEFT_COLUMN else MIN_COLUMN_WIDTH
            self.setColumnWidth(col, max(min_w, int(restore_w)))

        if not self._user_resized_columns:
            self._fit_flex_column_width()
        self._sync_group_spans()
        self.viewport().update()
        if emit_change and not self._applying_col_config:
            self.column_layout_changed.emit(self.export_column_config())
        return True

    def reset_column_layout(self, *, emit_change: bool = True) -> TableColumnConfig:
        """一键恢复全部列显示、默认顺序与默认列宽。"""
        default_cfg = TableColumnConfig(
            order=list(DEFAULT_COLUMN_ORDER),
            hidden=[],
            widths=dict(DEFAULT_COLUMN_WIDTHS),
            user_resized=False,
        )
        self.apply_column_config(default_cfg)
        exported = self.export_column_config()
        if emit_change:
            self.column_layout_changed.emit(exported)
        return exported

    def apply_column_config(self, cfg: TableColumnConfig) -> None:
        """从持久化配置安全恢复列顺序、隐藏列与列宽（保证选/序在位 0 且必显列永不隐藏）。"""
        norm = normalize_table_column_config(
            order=cfg.order,
            hidden=cfg.hidden,
            widths=cfg.widths,
            user_resized=cfg.user_resized,
            total_columns=len(TABLE_COLUMNS),
        )
        self._applying_col_config = True
        try:
            hdr = self._header
            # 1. 恢复列视觉顺序（贪心放置，始终保证选/序位于视觉 0）
            for target_visual, logical_col in enumerate(norm["order"]):
                cur_visual = hdr.visualIndex(logical_col)
                if cur_visual >= 0 and cur_visual != target_visual:
                    hdr.moveSection(cur_visual, target_visual)

            # 2. 恢复列显隐与列宽
            hidden_set = set(norm["hidden"]) - REQUIRED_VISIBLE_COLUMNS
            self._user_resized_columns = bool(norm["user_resized"])
            for col in range(len(TABLE_COLUMNS)):
                w = int(norm["widths"].get(col, DEFAULT_COLUMN_WIDTHS.get(col, 80)))
                self._remembered_widths[col] = w
                is_hid = col in hidden_set
                self.setColumnHidden(col, is_hid)
                if not is_hid:
                    self.setColumnWidth(col, w)

            if not self._user_resized_columns:
                self._fit_flex_column_width()
            self._sync_group_spans()
            self.viewport().update()
        finally:
            self._applying_col_config = False

    def export_column_config(self) -> TableColumnConfig:
        """导出当前列顺序、隐藏列与列宽（保留隐藏列的记忆宽度）。"""
        widths: dict[int, int] = {}
        for col in range(len(TABLE_COLUMNS)):
            if not self.isColumnHidden(col) and self.columnWidth(col) > 0:
                w = int(self.columnWidth(col))
                self._remembered_widths[col] = w
                widths[col] = w
            else:
                widths[col] = int(self._remembered_widths.get(col, DEFAULT_COLUMN_WIDTHS.get(col, 80)))
        return TableColumnConfig(
            order=self.column_order(),
            hidden=self.hidden_columns(),
            widths=widths,
            user_resized=self._user_resized_columns,
        )

    def _fit_flex_column_width(self) -> None:
        """在未手动锁定列宽时，智能将视口富余空间分配给「发货商品明细」（或最右可见业务列），兼顾 1024×640 与宽屏。"""
        vp_w = self.viewport().width()
        if vp_w <= 120:
            return
        vis_cols = self._header.visible_logical_columns()
        if not vis_cols:
            return

        if COL_PRODUCTS in vis_cols:
            flex_col = COL_PRODUCTS
        else:
            movable_vis = [c for c in vis_cols if c != FIXED_LEFT_COLUMN]
            if not movable_vis:
                return
            flex_col = movable_vis[-1]

        other_sum = sum(self.columnWidth(c) for c in vis_cols if c != flex_col)
        min_flex = (94 if len(vis_cols)<=6 else 132) if flex_col == COL_PRODUCTS else int(DEFAULT_COLUMN_WIDTHS.get(flex_col, 80))
        if flex_col == COL_PRODUCTS and COL_TRACKING in vis_cols:
            old = self.columnWidth(COL_TRACKING)
            gain = min(181 - old, vp_w - other_sum - min_flex - 2)
            # Undo only automatic growth when a splitter or vertical scrollbar
            # takes space back. A user-resized column never comes through here.
            if hasattr(self, "expanded_widths") and gain < 0:
                gain = min(0, max(gain, 150 - old))
            elif gain < 0:
                gain = 0
            if gain and old >= 145:
                self.setColumnWidth(COL_TRACKING, old + gain)
                other_sum += gain
        target_w = max(min_flex, vp_w - other_sum - 2)
        if abs(self.columnWidth(flex_col) - target_w) >= 2:
            self.setColumnWidth(flex_col, target_w)
            self._remembered_widths[flex_col] = target_w

    def _on_header_column_reordered(self, _logical: int, _old_visual: int, _new_visual: int) -> None:
        self._sync_group_spans()
        self.viewport().update()
        if not self._applying_col_config:
            self.column_layout_changed.emit(self.export_column_config())

    def _on_header_column_resized(self, logical_col: int, new_size: int) -> None:
        if new_size > 0:
            self._remembered_widths[logical_col] = int(new_size)
        self._user_resized_columns = True
        if hasattr(self,"expanded_widths"):
            self.expanded_widths[logical_col]=new_size
        self._sync_group_spans()
        self.viewport().update()
        if not self._applying_col_config:
            self.column_layout_changed.emit(self.export_column_config())

    def build_header_context_menu(self, logical_col: int) -> QMenu:
        """构建表头右键菜单（独立方法便于真窗口显示与自动化 GUI 断言）。"""
        menu = QMenu(self)

        if 0 <= logical_col < len(TABLE_COLUMNS):
            col_name = TABLE_COLUMNS[logical_col]
            if logical_col in REQUIRED_VISIBLE_COLUMNS:
                act_req = QAction(f"「{col_name}」为必显列，不可隐藏", menu)
                act_req.setEnabled(False)
                menu.addAction(act_req)
            else:
                act_hide = QAction(f"隐藏「{col_name}」列", menu)
                act_hide.triggered.connect(lambda _=False, c=logical_col: self.set_column_visible(c, False))
                menu.addAction(act_hide)
            menu.addSeparator()

        for col_idx, col_name in enumerate(TABLE_COLUMNS):
            is_req = col_idx in REQUIRED_VISIBLE_COLUMNS
            label = f"{col_name}（必显）" if is_req else col_name
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(True if is_req else (not self.isColumnHidden(col_idx)))
            if is_req:
                act.setEnabled(False)
            else:
                act.toggled.connect(lambda checked, c=col_idx: self.set_column_visible(c, checked))
            menu.addAction(act)

        menu.addSeparator()
        act_reset = QAction("恢复默认列显示与顺序", menu)
        act_reset.triggered.connect(lambda _=False: self.reset_column_layout())
        menu.addAction(act_reset)
        return menu

    def _on_header_context_menu(self, logical_col: int, global_pos: QPoint) -> None:
        menu = self.build_header_context_menu(logical_col)
        menu.exec(global_pos)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._user_resized_columns and not self._applying_col_config:
            self._fit_flex_column_width()

    def _sync_group_spans(self, *args) -> None:
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)
        if proxy is None or src_model is None:
            return

        # 非分组模式极速 O(1) 返回：由 verticalHeader defaultSectionSize=38 自动统一行高，绝不对千行逐行 setRowHeight
        if not src_model.grouped_by_carrier:
            if self._has_active_group_spans or self._custom_group_rows:
                self.clearSpans()
                for r in self._custom_group_rows:
                    if r < proxy.rowCount():
                        self.setRowHeight(r, 38)
                self._custom_group_rows.clear()
                self._has_active_group_spans = False
            return

        # 分组模式：仅对少量分组头行设置跨列与 32px 行高，其余普通行继续走 defaultSectionSize=38
        self.clearSpans()
        old_custom = self._custom_group_rows
        new_custom: set[int] = set()
        col_cnt = proxy.columnCount()
        row_cnt = proxy.rowCount()
        for r in range(row_cnt):
            s_row = proxy.mapToSource(proxy.index(r, 0)).row()
            dr = src_model.display_row_at(s_row)
            if dr is not None and dr.kind == "group":
                self.setSpan(r, 0, 1, col_cnt)
                self.setRowHeight(r, 32)
                new_custom.add(r)
        for r in old_custom - new_custom:
            if r < row_cnt:
                self.setRowHeight(r, 38)
        self._custom_group_rows = new_custom
        self._has_active_group_spans = bool(new_custom)

    def current_page_id(self) -> str:
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None:
            return ""
        idx = self.currentIndex()
        if not idx.isValid():
            return ""
        return proxy.page_id_at_proxy_row(idx.row())

    def select_page_id(self, page_id: str, *, scroll: bool = True) -> bool:
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None or not page_id:
            return False
        prow = proxy.proxy_row_for_page_id(page_id)
        if prow < 0:
            return False
        idx = proxy.index(prow, 0)
        self.setCurrentIndex(idx)
        self.selectRow(prow)
        if scroll:
            self.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def _on_current_row_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        proxy = getattr(self, "_proxy_model", None)
        if proxy is None or not current.isValid():
            self.page_selected.emit("")
            return
        pid = proxy.page_id_at_proxy_row(current.row())
        self.page_selected.emit(pid)

    # ------------------------------------------------------------------
    # 键盘与鼠标交互：Ctrl+A 全选、复选框点击、Shift 两下区间选、复制微按钮、整行拖拽
    # ------------------------------------------------------------------
    def keyPressEvent(self, event: QKeyEvent) -> None:
        self.before_selection.emit()
        if event.modifiers()==Qt.AltModifier and event.key() in (Qt.Key_Up,Qt.Key_Down) and self.current_page_id():
            self.action_move_requested.emit(self.current_page_id(),"up" if event.key()==Qt.Key_Up else "down")
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Enter,Qt.Key.Key_Space) and self.current_page_id():
            pid=self.current_page_id()
            if event.key()==Qt.Key.Key_Space:
                self.clear_check_anchor()
                self._source_model.set_record_selected(pid,not self._source_model.get_record(pid).selected)
            else:
                self.original_requested.emit(pid)
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all_visible()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)

        # Do not apply a click to a replacement row while a search is being committed.
        if idx.isValid() and proxy is not None:
            old_pid = proxy.page_id_at_proxy_row(idx.row())
            self.before_selection.emit()
            idx = self.indexAt(pos)
            if not idx.isValid() or old_pid != proxy.page_id_at_proxy_row(idx.row()):
                event.accept()
                return
        # Right-click acts on the page under the pointer, independent of the current row.
        if event.button() == Qt.MouseButton.RightButton:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and idx.isValid() and proxy is not None and src_model is not None:
            kind = proxy.data(idx, ROLE_ROW_KIND)
            if kind == "group":
                return

            pid = proxy.page_id_at_proxy_row(idx.row())
            rect = self.visualRect(idx)
            shift_held = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

            # 1. 点击运单号列右侧复制微按钮 -> 无论是否按 Shift 均优先写入剪贴板并发射信号
            if idx.column() == COL_TRACKING:
                tn = str(proxy.data(idx, Qt.ItemDataRole.DisplayRole) or "").strip()
                if tn and WaybillItemDelegate.copy_button_rect(rect).adjusted(-3, -3, 3, 3).contains(pos):
                    cb = QApplication.clipboard()
                    if cb is not None:
                        cb.setText(tn)
                    self.tracking_copied.emit(tn)
                    return

            # 2. 按住 Shift 点击整行任意非按钮区域（含复选框）-> 两下快速区间勾选/取消勾选
            if shift_held and pid:
                self._drag_start_pos = None
                self._drag_src_page_id = ""
                self._handle_shift_click_row(idx.row(), pid, idx)
                event.accept()
                return

            # 3. 普通单击勾选列复选框 -> 切换该行勾选态并记录统一锚点
            if idx.column() == COL_SELECT and WaybillItemDelegate.checkbox_rect(rect).adjusted(-4, -4, 4, 4).contains(pos):
                if pid:
                    rec = src_model.get_record(pid)
                    new_checked = (not bool(rec.selected)) if rec is not None else True
                    src_model.set_record_selected(pid, new_checked)
                    self._check_anchor_page_id = pid
                    self._check_anchor_target = new_checked
                    self.setFocus()
                    self.setCurrentIndex(idx)
                    self.selectRow(idx.row())
                return

            if idx.column()==COL_TRACKING and pid:
                self.setFocus()
                self.setCurrentIndex(idx)
                self.original_requested.emit(pid)
                event.accept()
                return

            # 4. 普通单击非复选框区域 -> 仅高亮/预览并准备整行拖拽，绝不改勾选态也不污染复选框锚点
            self._drag_start_pos = pos
            self._drag_src_page_id = pid

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        hover_copy = -1
        if idx.isValid() and idx.column() == COL_TRACKING:
            rect = self.visualRect(idx)
            if WaybillItemDelegate.copy_button_rect(rect).contains(pos):
                hover_copy = idx.row()
        if hover_copy != self._delegate._hover_copy_row:
            self._delegate.set_hover_copy_row(hover_copy)
            self.viewport().update()

        if (
            (event.buttons() & Qt.MouseButton.LeftButton)
            and self._drag_start_pos is not None
            and self._drag_src_page_id
            and (pos - self._drag_start_pos).manhattanLength() >= QApplication.startDragDistance()
        ):
            self._begin_row_drag(self._drag_src_page_id)
            self._drag_start_pos = None
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_start_pos = None
        self._drag_src_page_id = ""
        super().mouseReleaseEvent(event)

    def _begin_row_drag(self, page_id: str) -> None:
        src_model = getattr(self, "_source_model", None)
        if src_model is not None:
            src_model.set_mutations_paused(True)
        try:
            mime = QMimeData()
            mime.setData(_MIME_DRAG_PAGE_ID, page_id.encode("utf-8"))
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self._drop_indicator_y = -1
            self.viewport().update()
            if src_model is not None:
                src_model.set_mutations_paused(False)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasFormat(_MIME_DRAG_PAGE_ID):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if not event.mimeData().hasFormat(_MIME_DRAG_PAGE_ID):
            event.ignore()
            return
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        if idx.isValid():
            rect = self.visualRect(idx)
            self._drop_indicator_y = rect.top() if pos.y() < rect.center().y() else rect.bottom()
        else:
            proxy = getattr(self, "_proxy_model", None)
            if proxy is not None and proxy.rowCount() > 0:
                last_rect = self.visualRect(proxy.index(proxy.rowCount() - 1, 0))
                self._drop_indicator_y = last_rect.bottom()
            else:
                self._drop_indicator_y = -1
        self.viewport().update()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drop_indicator_y = -1
        self.viewport().update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drop_indicator_y = -1
        self.viewport().update()

        if not event.mimeData().hasFormat(_MIME_DRAG_PAGE_ID):
            event.ignore()
            return

        proxy = getattr(self, "_proxy_model", None)
        if proxy is None:
            event.ignore()
            return

        src_pid = bytes(event.mimeData().data(_MIME_DRAG_PAGE_ID)).decode("utf-8", errors="ignore").strip()
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        dst_pid = ""
        if idx.isValid():
            dst_pid = proxy.page_id_at_proxy_row(idx.row())
            if not dst_pid:
                # 拖放到分组头上时，落入该组首条可见记录
                for r in range(idx.row() + 1, proxy.rowCount()):
                    cand = proxy.page_id_at_proxy_row(r)
                    if cand:
                        dst_pid = cand
                        break
        else:
            vis = proxy.visible_page_ids()
            if vis:
                dst_pid = vis[-1]

        if src_pid and dst_pid and src_pid != dst_pid:
            if proxy.reorder_visible_drag(src_pid, dst_pid):
                self.select_page_id(src_pid, scroll=False)
                self.drag_reordered.emit(src_pid, dst_pid)
        event.acceptProposedAction()

    def set_empty_message(self, message: tuple[str, str]) -> None:
        if self._empty_message != message:
            self._empty_message = message
            self.viewport().update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.model() is not None and self.model().rowCount() == 0:
            painter = QPainter(self.viewport())
            rect = self.viewport().rect()
            title, detail = self._empty_message
            painter.setPen(QColor(COLORS["ink_primary"]))
            painter.setFont(get_ui_font(17, bold=True))
            top = max(12, rect.height() // 2 - 34)
            painter.drawText(QRect(9, top, rect.width() - 18, 27), Qt.AlignmentFlag.AlignCenter, title)
            painter.setFont(get_ui_font(12))
            painter.setPen(QColor(COLORS["ink_secondary"]))
            painter.drawText(QRect(9, top + 27, rect.width() - 18, 25), Qt.AlignmentFlag.AlignCenter, detail)
            painter.end()
        if self._drop_indicator_y >= 0:
            painter = QPainter(self.viewport())
            painter.setPen(QPen(QColor(COLORS["primary"]), 2))
            painter.drawLine(0, self._drop_indicator_y, self.viewport().width(), self._drop_indicator_y)
            painter.end()

    # ------------------------------------------------------------------
    # 右键上下文菜单
    # ------------------------------------------------------------------
    def _on_context_menu(self, pos: QPoint) -> None:
        proxy = getattr(self, "_proxy_model", None)
        src_model = getattr(self, "_source_model", None)
        if proxy is None or src_model is None:
            return
        idx = self.indexAt(pos)
        if not idx.isValid():
            return
        pid = proxy.page_id_at_proxy_row(idx.row())
        if not pid:
            return
        rec = src_model.get_record(pid)
        if rec is None:
            return

        menu = QMenu(self)

        seq = idx.data(ROLE_SCREEN_SEQ) or idx.row()+1
        target = f"第 {seq} 行"+(f" · {rec.tracking_no[-4:]}" if rec.tracking_no else "")
        menu.addAction("AI 读写\t"+target,lambda:self.read_requested.emit(pid))
        menu.addAction("AI 读写 · 本单三行（商品、运单号、地址）",lambda:self.read_three_requested.emit(pid))
        act_copy = QAction("复制运单号", menu)
        tn = (rec.tracking_no or "").strip()
        act_copy.setEnabled(bool(tn))
        act_copy.triggered.connect(lambda: self._copy_tracking(tn))
        menu.addAction(act_copy)

        if rec.batch_state in (BATCH_STATE_SUBMITTED, BATCH_STATE_PRINTED, BATCH_STATE_CONFIRMED):
            menu.addSeparator()
            act_archive = QAction("移动至「完成任务」（打印台账）", menu)
            act_archive.triggered.connect(lambda: self.action_archive_page_requested.emit(pid))
            menu.addAction(act_archive)

            if rec.last_batch_id:
                bid = rec.last_batch_id
                act_misprint = QAction(f"本批次错打处理（回退 / 重打）…", menu)
                act_misprint.triggered.connect(lambda _=False, b=bid: self.action_misprint_batch_requested.emit(b))
                menu.addAction(act_misprint)

        menu.addSeparator()

        act_reproc = QAction("单页重新识别", menu)
        act_reproc.triggered.connect(lambda: self.action_reprocess_requested.emit(pid))
        menu.addAction(act_reproc)

        act_override = QAction("人工核正字段…", menu)
        act_override.triggered.connect(lambda: self.action_manual_override_requested.emit(pid))
        menu.addAction(act_override)

        menu.addSeparator()

        order_menu=menu.addMenu("调整顺序")
        act_top = QAction("置顶到可见首位", menu)
        act_top.triggered.connect(lambda: self.action_move_requested.emit(pid, "top"))
        order_menu.addAction(act_top)

        act_up = QAction("上移一位", menu)
        act_up.triggered.connect(lambda: self.action_move_requested.emit(pid, "up"))
        order_menu.addAction(act_up)

        act_down = QAction("下移一位", menu)
        act_down.triggered.connect(lambda: self.action_move_requested.emit(pid, "down"))
        order_menu.addAction(act_down)

        act_bottom = QAction("置底到可见末位", menu)
        act_bottom.triggered.connect(lambda: self.action_move_requested.emit(pid, "bottom"))
        order_menu.addAction(act_bottom)

        menu.addSeparator()

        act_hd = QAction("查看原单高清图（含收件信息）", menu)
        act_hd.triggered.connect(lambda: self.action_preview_hd_requested.emit(pid))
        menu.addAction(act_hd)

        act_sample = QAction("导出疑难样本包…", menu)
        act_sample.triggered.connect(lambda: self.action_export_sample_requested.emit(pid))
        menu.addAction(act_sample)

        menu.addSeparator()

        act_remove = QAction("从当前队列移除该页", menu)
        act_remove.triggered.connect(lambda: self.action_remove_page_requested.emit(pid))
        menu.addAction(act_remove)

        menu.exec(self.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _copy_tracking(self, tracking_no: str) -> None:
        if not tracking_no:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(tracking_no)
        self.tracking_copied.emit(tracking_no)
