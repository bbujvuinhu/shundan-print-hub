"""纯逻辑视图队列控制器（无 Qt 依赖，服务于筛选/可见行打印、筛选态调序与全量扫码定位）。

核心契约：
- 严格区分全量队列 all_records 与当前筛选可见页序 visible_page_ids；
- get_printable_selection(visible_only=True) 默认仅返回当前可见视图中已勾选且按屏幕顺序排列的页，
  并精确汇报 hidden_selected_count，绝不偷偷打印被筛选隐藏的行；
- move_selected_in_view(page_id, delta, visible_page_ids) 在筛选态下按可见相邻行精确交换位置，
  绝不把行挪进隐藏行缝隙；
- locate_all_by_barcode(code) 返回所有匹配该运单号的 page_id 列表与重复总数，支持逐条跳转。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .models import WaybillRecord, ensure_record_page_id


def record_matches_query(rec: WaybillRecord, query: str) -> bool:
    """多关键词（空格分隔 = AND）模糊匹配运单号/收件人/电话/地址/三段码/商品/SKU/快递。"""
    q = (query or "").strip().lower()
    if not q:
        return True
    tokens = [tok for tok in q.split() if tok]
    if not tokens:
        return True
    haystack = " ".join(
        [
            rec.tracking_no or "",
            rec.recipient or "",
            rec.privacy_phone or "",
            rec.address or "",
            rec.three_seg_code or "",
            rec.product_info or "",
            rec.sku or "",
            rec.erp_remark or "",
            rec.carrier or "",
            rec.province or "",
            rec.city or "",
            rec.source_job or "",
        ]
    ).lower()
    return all(tok in haystack for tok in tokens)


@dataclass
class PrintableSelectionResult:
    """打印选择集计算结果，区分可见已勾选与被隐藏已勾选。"""

    records: list[WaybillRecord] = field(default_factory=list)
    page_ids: list[str] = field(default_factory=list)
    hidden_selected_count: int = 0
    hidden_selected_page_ids: list[str] = field(default_factory=list)


@dataclass
class BarcodeLookupResult:
    """扫码枪/运单号精确查找结果：返回全部重复匹配而非仅首条。"""

    query: str
    matched_page_ids: list[str] = field(default_factory=list)
    matched_records: list[WaybillRecord] = field(default_factory=list)
    total_matches: int = 0
    visible_matches: int = 0
    hidden_matches: int = 0


class QueueController:
    """工作台面单队列纯逻辑控制器，基于不可变 page_id 索引，为 Milestone 3 Model/View 打底。"""

    def __init__(self, records: Iterable[WaybillRecord] = ()):
        self.all_records: list[WaybillRecord] = []
        self._by_page_id: dict[str, WaybillRecord] = {}
        self.search_query: str = ""
        self.only_duplicates: bool = False
        self.only_needs_review: bool = False
        self.carrier_filter: str = ""
        self.batch_state_filter: str = ""
        self._last_scan_code: str = ""
        self._last_scan_cursor: int = -1
        if records:
            self.set_records(records)

    def _rebuild_index(self) -> None:
        self._by_page_id.clear()
        for idx, rec in enumerate(self.all_records, start=1):
            rec.seq = idx
            pid = ensure_record_page_id(rec)
            self._by_page_id[pid] = rec

    def set_records(self, records: Iterable[WaybillRecord]) -> None:
        self.all_records = list(records)
        self._rebuild_index()

    def append_record(self, rec: WaybillRecord) -> str:
        pid = ensure_record_page_id(rec)
        self.all_records.append(rec)
        rec.seq = len(self.all_records)
        self._by_page_id[pid] = rec
        return pid

    def clear(self) -> None:
        self.all_records.clear()
        self._by_page_id.clear()
        self.only_duplicates = False
        self.only_needs_review = False
        self.carrier_filter = ""
        self.batch_state_filter = ""
        self._last_scan_code = ""
        self._last_scan_cursor = -1

    def get_by_page_id(self, page_id: str) -> WaybillRecord | None:
        return self._by_page_id.get(page_id)

    def index_of_page_id(self, page_id: str) -> int:
        for idx, rec in enumerate(self.all_records):
            if rec.page_id == page_id:
                return idx
        return -1

    def matches_filters(self, rec: WaybillRecord) -> bool:
        if self.only_duplicates and not rec.is_duplicate:
            return False
        if self.only_needs_review and not rec.needs_review:
            return False
        if self.carrier_filter and (rec.carrier or "").strip() != self.carrier_filter.strip():
            return False
        if self.batch_state_filter and (rec.batch_state or "").strip() != self.batch_state_filter.strip():
            return False
        if self.search_query.strip() and not record_matches_query(rec, self.search_query):
            return False
        return True

    def get_visible_records(self) -> list[WaybillRecord]:
        return [rec for rec in self.all_records if self.matches_filters(rec)]

    def get_visible_page_ids(self) -> list[str]:
        return [ensure_record_page_id(rec) for rec in self.all_records if self.matches_filters(rec)]

    def get_printable_selection(
        self,
        *,
        visible_only: bool = True,
        visible_page_ids: Sequence[str] | None = None,
    ) -> PrintableSelectionResult:
        """获取待打印记录列表。

        visible_only=True（默认）时：
        - 严格仅返回当前可见视图中已勾选且可打印的页（按屏幕顺序）；
        - 同时统计 hidden_selected_count 与 hidden_selected_page_ids，供 UI 明确提示。
        """
        vis_ids = list(visible_page_ids) if visible_page_ids is not None else self.get_visible_page_ids()
        vis_set = set(vis_ids)

        hidden_ids: list[str] = []
        for rec in self.all_records:
            pid = ensure_record_page_id(rec)
            if rec.selected and rec.is_printable and pid not in vis_set:
                hidden_ids.append(pid)

        chosen_records: list[WaybillRecord] = []
        chosen_ids: list[str] = []

        if visible_only:
            for pid in vis_ids:
                rec = self._by_page_id.get(pid)
                if rec is not None and rec.selected and rec.is_printable:
                    chosen_records.append(rec)
                    chosen_ids.append(pid)
        else:
            for rec in self.all_records:
                if rec.selected and rec.is_printable:
                    chosen_records.append(rec)
                    chosen_ids.append(ensure_record_page_id(rec))

        return PrintableSelectionResult(
            records=chosen_records,
            page_ids=chosen_ids,
            hidden_selected_count=len(hidden_ids),
            hidden_selected_page_ids=hidden_ids,
        )

    def move_selected_in_view(
        self,
        page_id: str,
        delta: int,
        visible_page_ids: Sequence[str] | None = None,
    ) -> bool:
        """在当前筛选可见视图内将 page_id 上移/下移 delta 个可见槽位（绝不落入隐藏行缝隙）。"""
        if delta == 0:
            return False
        vis_ids = list(visible_page_ids) if visible_page_ids is not None else self.get_visible_page_ids()
        if page_id not in vis_ids:
            return False
        cur_vis_idx = vis_ids.index(page_id)
        target_vis_idx = cur_vis_idx + delta
        if not (0 <= target_vis_idx < len(vis_ids)):
            return False

        # 逐步与相邻可见行交换底层位置，保证可见顺序精确移动 |delta| 格，隐藏行相对次序不受干扰
        step = 1 if delta > 0 else -1
        idx = cur_vis_idx
        while idx != target_vis_idx:
            pid_a = vis_ids[idx]
            pid_b = vis_ids[idx + step]
            pos_a = self.index_of_page_id(pid_a)
            pos_b = self.index_of_page_id(pid_b)
            if pos_a < 0 or pos_b < 0:
                return False
            self.all_records[pos_a], self.all_records[pos_b] = self.all_records[pos_b], self.all_records[pos_a]
            vis_ids[idx], vis_ids[idx + step] = vis_ids[idx + step], vis_ids[idx]
            idx += step

        self._rebuild_index()
        return True

    def reorder_visible_row(
        self,
        src_page_id: str,
        dst_page_id: str,
        visible_page_ids: Sequence[str] | None = None,
    ) -> bool:
        """拖拽重排：将可见行 src_page_id 移动到可见行 dst_page_id 的位置。"""
        vis_ids = list(visible_page_ids) if visible_page_ids is not None else self.get_visible_page_ids()
        if src_page_id not in vis_ids or dst_page_id not in vis_ids or src_page_id == dst_page_id:
            return False
        src_v = vis_ids.index(src_page_id)
        dst_v = vis_ids.index(dst_page_id)
        return self.move_selected_in_view(src_page_id, dst_v - src_v, visible_page_ids=vis_ids)

    def locate_all_by_barcode(self, code: str) -> BarcodeLookupResult:
        """精确查找所有匹配运单号的记录（含全部重复项），区分可见匹配与隐藏匹配。"""
        target = (code or "").strip()
        if not target:
            return BarcodeLookupResult(query="")
        target_upper = target.upper()
        vis_set = set(self.get_visible_page_ids())

        matched_ids: list[str] = []
        matched_recs: list[WaybillRecord] = []
        vis_cnt = 0
        hid_cnt = 0

        for rec in self.all_records:
            if (rec.tracking_no or "").strip().upper() == target_upper:
                pid = ensure_record_page_id(rec)
                matched_ids.append(pid)
                matched_recs.append(rec)
                if pid in vis_set:
                    vis_cnt += 1
                else:
                    hid_cnt += 1

        return BarcodeLookupResult(
            query=target,
            matched_page_ids=matched_ids,
            matched_records=matched_recs,
            total_matches=len(matched_ids),
            visible_matches=vis_cnt,
            hidden_matches=hid_cnt,
        )

    def next_barcode_match(self, code: str) -> tuple[BarcodeLookupResult, str | None, int]:
        """扫码定位并支持对重复单号循环跳转，返回 (result, target_page_id, 1based_match_pos)。"""
        res = self.locate_all_by_barcode(code)
        if not res.matched_page_ids:
            self._last_scan_code = ""
            self._last_scan_cursor = -1
            return res, None, 0

        norm = res.query.upper()
        if norm == self._last_scan_code:
            self._last_scan_cursor = (self._last_scan_cursor + 1) % len(res.matched_page_ids)
        else:
            self._last_scan_code = norm
            self._last_scan_cursor = 0
        return res, res.matched_page_ids[self._last_scan_cursor], self._last_scan_cursor + 1

    def set_visible_selected(self, checked: bool, *, skip_needs_review: bool = False) -> int:
        """仅修改当前可见行的勾选状态，不影响隐藏行。"""
        changed = 0
        for rec in self.get_visible_records():
            if not rec.is_printable:
                continue
            if checked and skip_needs_review and rec.needs_review:
                continue
            if rec.selected != checked:
                rec.selected = checked
                changed += 1
        return changed
