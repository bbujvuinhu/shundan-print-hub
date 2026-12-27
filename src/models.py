"""核心数据模型：不可变 page_id、三态打印批次/尝试模型与安全审单策略。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

# Compatibility for stored v0.3.x reasons. A merchandise discrepancy, even
# one containing “冲突”, is not evidence that a tracking number has two owners.
DETAIL_CONFLICT = "详单运单号、来源或条码有冲突，未合并"
NUMBER_CONFLICT = "运单号识别结果不一致，请对照原件核对主单号"
DETAIL_CHECK = "详单关联冲突，请对照原件核对主单号"

OWNERSHIP_ISSUES = frozenset({
    "同运单跨店铺或平台冲突", "同订单包裹号对应多个运单，归属冲突",
    "同号多包，面单与包裹数量冲突", "同号多包，无法唯一分配到面单",
    "同号包裹或归属冲突，需核对", "包裹号与面单冲突", "共同来源与订单冲突，请核对平台和店铺",
    "店铺、平台或承运商与面单冲突", DETAIL_CONFLICT,
    "尚未唯一关联面单", "多件面单缺少对应子件及分摊依据", "面单已在其他批次",
    "拆单缺少按包装入数量", "合包缺少各订单按包装入数量",
    "同号多件，请在发货工作台按包核对", "同号归属冲突", "同号多页，归属不明",
    "同一包裹有多个拟发批次", "该包裹已入批，新增明细需单独核对", "重复或同号归属不明",
    "商品详单 · 等待同号主面单或核对归属",
})


def ownership_issue(detail):
    return any(reason.strip() in OWNERSHIP_ISSUES for reason in detail.split("；"))

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------
BATCH_STATE_PENDING = "pending"
BATCH_STATE_SUBMITTED = "submitted"
BATCH_STATE_PRINTED = "printed"
BATCH_STATE_CONFIRMED = "confirmed"
BATCH_STATE_FAILED = "failed"
BATCH_STATE_UNKNOWN = "unknown"
BATCH_STATE_REVERTED = "reverted"

VALID_BATCH_STATES = {
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_PRINTED,
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_UNKNOWN,
    BATCH_STATE_REVERTED,
}

DUPLICATE_KIND_NONE = "none"
DUPLICATE_KIND_SESSION = "session"
DUPLICATE_KIND_HISTORY = "history"

SOURCE_STATUS_ACTIVE = "active"
SOURCE_STATUS_CLEARED = "cleared"
SOURCE_STATUS_PRINTED = "printed"

UNCONFIRMED_CARRIERS = {"", "待确认", "未知", "RAW 未解析"}


def make_page_id(file_sha256: str, page_index_0based: int) -> str:
    """根据原件 SHA-256 和 0-based 页号生成跨重启完全稳定的不可变 page_id。

    格式：pg_{file_sha256[:16]}_{page_index:04d}
    """
    digest = (file_sha256 or "").strip().lower()
    if len(digest) < 16:
        digest = hashlib.sha256(digest.encode("utf-8")).hexdigest()
    idx = max(0, int(page_index_0based))
    return f"pg_{digest[:16]}_{idx:04d}"


def original_caption(pid: str, page_index: int | None = None) -> str:
    """Short human-readable reference only. Never use as a lookup key."""
    prefix,_,suffix=str(pid or "").rpartition("_")
    page=page_index or (int(suffix)+1 if suffix.isdigit() else 1)
    return f"原件 · {prefix.removeprefix('pg_')[:8]}-{page}"


def ensure_record_page_id(rec: "WaybillRecord") -> str:
    """确保记录拥有稳定的 page_id；有 file_sha256 时严格遵循不可变公式，否则按元数据派生。"""
    if rec.page_id:
        return rec.page_id
    sha = (rec.file_sha256 or rec.source_hash or "").strip().lower()
    idx0 = max(0, int(rec.page_index or 1) - 1)
    if sha:
        rec.file_sha256 = sha
        rec.source_hash = sha
        rec.page_id = make_page_id(sha, idx0)
        return rec.page_id
    seed = f"{rec.source_path}|{rec.source_file}|{rec.page_index}|{rec.tracking_no}|{rec.orig_order}"
    fallback_sha = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    rec.page_id = make_page_id(fallback_sha, idx0)
    return rec.page_id


@dataclass
class ProductItem:
    """单款商品明细结构化记录（保留前导零 SKU、规格、数量单位与清理后原文）。"""

    name: str = ""
    sku: str = ""
    specification: str = ""
    quantity: int | float | None = None
    unit: str = ""
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sku": self.sku,
            "specification": self.specification,
            "quantity": self.quantity,
            "unit": self.unit,
            "text": self.text,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | "ProductItem") -> "ProductItem":
        if isinstance(data, cls):
            return cls(
                name=str(data.name or ""),
                sku=str(data.sku or ""),
                specification=str(data.specification or ""),
                quantity=data.quantity,
                unit=str(data.unit or ""),
                text=str(data.text or ""),
            )
        raw_qty = data.get("quantity", None)
        qty: int | float | None = None
        if raw_qty is not None and raw_qty != "":
            if isinstance(raw_qty, bool):
                qty = None
            elif isinstance(raw_qty, int):
                qty = raw_qty
            elif isinstance(raw_qty, float):
                qty = int(raw_qty) if raw_qty.is_integer() else raw_qty
            else:
                s = str(raw_qty).strip()
                if s:
                    try:
                        fval = float(s)
                        qty = int(fval) if fval.is_integer() else fval
                    except ValueError:
                        qty = None
        return cls(
            name=str(data.get("name", "") or ""),
            sku=str(data.get("sku", "") or ""),
            specification=str(data.get("specification", "") or ""),
            quantity=qty,
            unit=str(data.get("unit", "") or ""),
            text=str(data.get("text", "") or ""),
        )


@dataclass
class WaybillRecord:
    """单张面单解析结果与状态记录，保留不可变 page_id 与原件/RAW 载荷。"""

    seq: int = 0
    source_file: str = ""
    page: int | str = ""
    carrier: str = ""
    tracking_no: str = ""
    three_seg_code: str = ""
    province: str = ""
    city: str = ""
    transit_hub: str = ""
    privacy_phone: str = ""
    recipient: str = ""
    address: str = ""
    product_info: str = ""
    print_time: str = ""
    remark: str = ""
    # 页身份 & 应用状态字段
    source_path: str = ""
    source_job: str = ""
    page_index: int = 0  # 1-based 页号（XPS 页号或 RAW 标签序号，与 PageSpec 兼容）
    orig_order: int = 0
    selected: bool = True
    print_status: str = "待打印"
    # 二期扩展字段
    source_format: str = "XPS"  # "XPS" | "RAW"
    raw_lang: str = ""  # "TSPL" | "ZPL" | "EPL" | "CPCL" | "ESC-POS" | "RAW"
    raw_payload: bytes = b""
    raw_init_header: bytes = b""  # TSPL 等共享全局初始化头（SIZE/GAP/DIRECTION...）
    sku: str = ""
    erp_product: str = ""
    erp_qty: str = ""
    erp_remark: str = ""
    received_at: str = ""
    source_hash: str = ""
    history_row_id: int = 0
    is_duplicate: bool = False
    duplicate_count: int = 1
    duplicate_info: str = ""
    parse_method: str = "xps-text"  # "xps-text" | "xps-barcode" | "xps-ocr" | "raw"
    # 旗舰版 Milestone 1 不可变身份与三态审单字段
    page_id: str = ""
    file_sha256: str = ""
    review_reasons: list[str] = field(default_factory=list)
    needs_review: bool = False
    duplicate_kind: str = DUPLICATE_KIND_NONE  # "none" | "session" | "history"
    batch_state: str = BATCH_STATE_PENDING  # "pending" | "submitted" | "confirmed" | "failed" | "unknown"
    last_batch_id: str = ""
    last_attempt_id: str = ""
    is_archived_reloaded: bool = False
    # 旗舰版 Milestone 2 一单多款与订单备注字段（保持 product_info / remark 向后兼容）
    items: list[ProductItem] = field(default_factory=list)
    order_remark: str = ""
    manual_verified: bool = False
    product_issue: str = ""
    product_source: str = ""
    shop_platform: str = ""
    shop_name: str = ""
    parcel_ref: str = ""
    label_location: str = ""
    label_wave: str = ""
    detail: dict = field(default_factory=dict)  # role evidence and linked immutable page ids

    quantity_issue: str = ""  # Read-only projection of outstanding legacy checks.

    @property
    def detail_warning(self) -> str:
        # Stored pages can still carry the optimistic "wait for detail" message.
        if NUMBER_CONFLICT in self.review_reasons:
            return NUMBER_CONFLICT
        return DETAIL_CHECK if DETAIL_CONFLICT in self.review_reasons else ""

    @property
    def goods_review(self) -> str:
        # 人工核正原文受保护。与当前装箱表的冲突独立投影，不写入原始商品或快照。
        if self.quantity_issue:
            return self.quantity_issue
        if getattr(self, "_dispatch_issue", ""):
            return self._dispatch_issue
        if self.detail_warning and "等待详单" in self.product_issue:
            return self.detail_warning
        if self.product_issue:
            return self.product_issue
        if not self.items:
            return "人工留空" if self.manual_verified else "未发现商品，需核原件或关联订单"
        if any(not i.name.strip() for i in self.items):
            return "缺少可核实的品名"
        if any(type(i.quantity) is not int or i.quantity <= 0 for i in self.items):
            return "件数缺失或不是正整数"
        return ""

    @property
    def goods_reason(self) -> str:
        detail = self.goods_review
        if not detail:
            return ""
        if detail == DETAIL_CHECK:
            return "详单待核"
        if ownership_issue(detail):
            return "关联冲突"
        if "冲突" in detail or "商品明细不一致" in detail:
            return "商品冲突"
        if "人工留空" in detail:
            return "证据不足"
        if ("未印商品" in detail or (not self.items and "商品区空白" in self.product_source)):
            return "未印商品"
        if ("件数" in detail or "缺数量" in detail or
                any(i.name and (type(i.quantity) is not int or i.quantity <= 0) for i in self.items)):
            return "件数缺失"
        if any(t in detail for t in ("漏读","识别失败","置信度低","待补识别","没读清")):
            return "疑似漏读"
        return "证据不足"

    @property
    def goods_action(self) -> str:
        if self.quantity_issue:return "核对旧单"
        return {"详单待核":"核对运单", "关联冲突":"核对归属", "商品冲突":"核对商品", "件数缺失":"核对件数", "疑似漏读":"局部重读",
                "未印商品":"补装箱表", "证据不足":"补装箱表"}.get(self.goods_reason, "")

    @property
    def goods_origin(self) -> str:
        return self.product_source or ("人工核正" if self.manual_verified else
            (self.raw_lang or "原始指令") if self.source_format == "RAW" else
            "面单文字" if self.parse_method == "xps-text" else "原页图片")

    # 子母件（一票多件，如 1/2、2/2）防误拦标识
    piece_index: int = 0
    piece_total: int = 0
    is_multi_piece: bool = False

    def __post_init__(self) -> None:
        if self.file_sha256 and not self.source_hash:
            self.source_hash = self.file_sha256
        elif self.source_hash and not self.file_sha256:
            self.file_sha256 = self.source_hash
        if not self.page_id and self.file_sha256 and int(self.page_index or 0) > 0:
            self.page_id = make_page_id(self.file_sha256, int(self.page_index) - 1)
        if self.is_duplicate and self.duplicate_kind == DUPLICATE_KIND_NONE:
            self.duplicate_kind = DUPLICATE_KIND_SESSION
        if self.items:
            normalized: list[ProductItem] = []
            for item in self.items:
                if isinstance(item, ProductItem):
                    normalized.append(item)
                elif isinstance(item, Mapping):
                    normalized.append(ProductItem.from_dict(item))
            self.items = normalized

        if self.piece_total >= 2 and 1 <= self.piece_index <= self.piece_total:
            self.is_multi_piece = True

    @property
    def piece_label(self) -> str:
        if self.piece_total >= 2 and 1 <= self.piece_index <= self.piece_total:
            return f"{self.piece_index}/{self.piece_total}"
        return ""

    @property
    def page_index_0based(self) -> int:
        return max(0, int(self.page_index or 1) - 1)

    @property
    def is_printable(self) -> bool:
        return (
            int(self.page_index or 0) > 0
            and (
                ((self.source_format or "XPS").upper() == "RAW" and bool(self.raw_payload))
                or bool(self.source_path)
            )
        )

    def add_review_reason(self, reason: str) -> None:
        r = (reason or "").strip()
        if r and r not in self.review_reasons:
            self.review_reasons.append(r)
        if self.review_reasons:
            self.needs_review = True

    def to_row(self) -> list[int | str]:
        return [
            self.seq,
            self.source_file,
            self.page,
            self.carrier,
            self.tracking_no,
            self.three_seg_code,
            self.province,
            self.city,
            self.transit_hub,
            self.privacy_phone,
            self.recipient,
            self.address,
            self.product_info,
            self.print_time,
            self.remark,
        ]


def apply_safety_review_policy(
    rec: WaybillRecord,
    *,
    preserve_manual_selection: bool = False,
) -> WaybillRecord:
    """统一安全默认勾选与待核拦截策略。

    命中以下任一条件时强制 needs_review=True 且默认 selected=False：
    1. 重复真实运单号（duplicate_kind != 'none' 或 is_duplicate=True）
    2. 缺失运单号（not tracking_no）
    3. 快递或单号冲突标记为「待确认 / 未知」
    4. 未能解析出单号的 RAW / 不支持格式页
    5. 上次打印处于 unknown（中断未知态）的页
    6. 解析阶段已附带其他 review_reasons（如条码未匹配合法运单规则）
    """
    reasons: list[str] = [r for r in rec.review_reasons if (r or "").strip()]

    def _add(msg: str) -> None:
        if msg not in reasons:
            reasons.append(msg)

    if rec.is_duplicate or rec.duplicate_kind != DUPLICATE_KIND_NONE:
        _add(rec.duplicate_info or "重复运单号")

    tn = (rec.tracking_no or "").strip()
    carrier = (rec.carrier or "").strip()
    fmt = (rec.source_format or "XPS").upper()

    if not tn:
        _add("缺失运单号")

    if carrier in ("", "待确认", "未知"):
        _add("快递待确认/未知")

    if carrier == "RAW 未解析" or (fmt == "RAW" and not tn):
        _add("RAW未解析或无法提取单号")

    if rec.batch_state == BATCH_STATE_UNKNOWN:
        _add("上次打印中断状态未知")

    if int(rec.page_index or 0) <= 0:
        _add("无有效可打印页")

    rec.review_reasons = reasons
    rec.needs_review = bool(reasons)
    if not preserve_manual_selection:
        rec.selected = (not rec.needs_review) and int(rec.page_index or 0) > 0
    return rec


def apply_safety_review_policy_batch(
    records: Iterable[WaybillRecord],
    *,
    preserve_manual_selection: bool = False,
) -> None:
    for rec in records:
        apply_safety_review_policy(rec, preserve_manual_selection=preserve_manual_selection)
