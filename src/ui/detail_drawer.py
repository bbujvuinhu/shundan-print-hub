"""可折叠右侧安全核验抽屉（WaybillDetailDrawer）。

核心安全与交互契约：
- 与同屏原件共用可调分栏，支持一键折叠/展开；
- 页头卡：快递色点徽标 + 状态胶囊 + 大号等宽运单号（附复制按钮）+ 不可变 page_id 与来源页标；
- 风险/待核动作条（仅存在 needs_review / 重复 / unknown 时显现）：列出全部 review_reasons + 「重新识别本页」「人工核正」直达按钮；
- 一单多款完整发货商品区：按原序逐款编号卡片 (#1, #2...) + 独立订单备注高亮框；
- 默认隐私脱敏卡：严格调用 privacy.project_safe_record(record, reveal_pii=False)，默认绝不露出明文姓名/手机号/街道门牌；
- 原单核验预览区：默认折叠/遮罩，不自动渲染原单全图；用户显式点击并通过隐私确认提示后才请求常驻 WPF 异步渲染，支持双击放大查看。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from .verification import build_tools
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..models import (
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    WaybillRecord,
    ensure_record_page_id,
)
from ..privacy import project_safe_record, redact_free_text
from .table_model import resolve_record_status
from .theme import COLORS, get_carrier_color, get_status_style


def break_long_words(text):
    import re
    return re.sub(r"([A-Za-z0-9_.-]{20})(?=[A-Za-z0-9_.-])", r"\1" + chr(0x200b), text)


def _clear_layout(layout: QVBoxLayout | QHBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                _clear_layout(sub)


class WaybillDetailDrawer(QFrame):
    """右侧安全核验抽屉。"""

    collapse_requested = Signal()
    tracking_copied = Signal(str)
    reprocess_requested = Signal(str)  # page_id
    goods_requested = Signal(str)
    manual_override_requested = Signal(str)  # page_id
    preview_requested = Signal(str)  # page_id

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("DetailDrawer")
        self.setMinimumWidth(306)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

        self._record: WaybillRecord | None = None
        self._current_page_id: str = ""
        self._preview_unlocked_page_id: str = ""
        self._current_png_bytes: bytes = b""
        self._privacy_redacted: bool = True
        self.display_width = 800
        self.source_stamp = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 抽屉顶栏
        top_bar = QFrame()
        top_bar.setObjectName("DrawerTopBar")
        top_bar.setStyleSheet(
            f"QFrame#DrawerTopBar {{ background: {COLORS['surface_alt']}; border-bottom: 1px solid {COLORS['border']};"
            "border-top-left-radius: 8px; border-top-right-radius: 8px; }"
        )
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(12, 8, 8, 8)
        top_lay.setSpacing(6)

        lbl_title = QLabel("安全核验抽屉")
        lbl_title.setProperty("role", "section-title")
        lbl_title.setStyleSheet("border: none; background: transparent;")
        top_lay.addWidget(lbl_title)
        top_lay.addStretch(1)

        self.original = QPushButton("看原单")
        self.original.setEnabled(False)
        self.original.setFixedHeight(26)
        self.original.clicked.connect(self._on_view_hd_clicked)
        top_lay.addWidget(self.original)
        self.btn_collapse = QPushButton("收起")
        self.btn_collapse.setProperty("variant", "subtle")
        self.btn_collapse.setFixedHeight(24)
        self.btn_collapse.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_collapse.clicked.connect(self.collapse_requested.emit)
        top_lay.addWidget(self.btn_collapse)
        root.addWidget(top_bar)

        # 空态提示
        self.empty_box = QWidget()
        empty_lay = QVBoxLayout(self.empty_box)
        empty_lay.setContentsMargins(20, 48, 20, 20)
        empty_lay.setSpacing(8)
        lbl_empty_title = QLabel("未选中面单")
        lbl_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_title.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 13px; font-weight: 600;")
        lbl_empty_sub = QLabel("点击左侧任意面单行查看多款商品明细、\n脱敏收件信息及原单核验预览。")
        lbl_empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_sub.setWordWrap(True)
        lbl_empty_sub.setStyleSheet(f"color: {COLORS['ink_muted']}; font-size: 11px;")
        empty_lay.addWidget(lbl_empty_title)
        empty_lay.addWidget(lbl_empty_sub)
        empty_lay.addStretch(1)
        root.addWidget(self.empty_box, stretch=1)

        # 可滚动详情内容区
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.hide()

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        self._content_lay = QVBoxLayout(content)
        self._content_lay.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._content_lay.setContentsMargins(10, 10, 10, 10)
        self._content_lay.setSpacing(8)

        self._build_header_card()
        self._build_risk_banner()
        self._build_products_card()
        self._build_privacy_card()
        self._build_preview_card()
        self._content_lay.addStretch(1)

        self.scroll.setWidget(content)
        root.addWidget(self.scroll, stretch=1)
        self.preview = QWidget()
        tools = QVBoxLayout(self.preview)
        tools.setContentsMargins(8, 0, 8, 8)
        tools.setSpacing(5)
        build_tools(self,tools)
        self.view.sharper.connect(self._refine)
        self.preview_status = QLabel()
        self.preview_status.setTextFormat(Qt.PlainText)
        self.preview_status.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        tools.addWidget(self.preview_status)
        self.btn_hide_preview = QPushButton("重新遮罩 · 返回详情")
        self.btn_hide_preview.setFixedHeight(27)
        self.btn_hide_preview.clicked.connect(self._remask_preview)
        tools.addWidget(self.btn_hide_preview)
        self.preview.hide()
        root.addWidget(self.preview,1)

    # ------------------------------------------------------------------
    # 子卡片构建
    # ------------------------------------------------------------------
    def _build_header_card(self) -> None:
        card = QFrame()
        card.setObjectName("DrawerHeaderCard")
        card.setProperty("card", "true")
        card.setStyleSheet(
            f"QFrame#DrawerHeaderCard {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['border']}; border-radius: 8px; }}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self.lbl_carrier_dot = QLabel("●")
        self.lbl_carrier_dot.setFixedWidth(12)
        self.lbl_carrier_dot.setStyleSheet("background: transparent; border: none;")
        self.lbl_carrier = QLabel("—")
        self.lbl_carrier.setStyleSheet(
            f"font-size: 13px; font-weight: 700; color: {COLORS['ink_primary']}; background: transparent; border: none;"
        )
        self.lbl_status_pill = QLabel("待打印")
        self.lbl_status_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)

        row1.addWidget(self.lbl_carrier_dot)
        row1.addWidget(self.lbl_carrier)
        row1.addStretch(1)
        row1.addWidget(self.lbl_status_pill)
        lay.addLayout(row1)

        # 大号等宽运单号 + 复制按钮
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.lbl_tracking = QLabel("缺单号")
        self.lbl_tracking.setWordWrap(True)
        self.lbl_tracking.setProperty("mono", "true")
        self.lbl_tracking.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_tracking.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 14px; font-weight: 700;"
            f"color: {COLORS['ink_primary']}; background: transparent; border: none;"
        )
        self.btn_copy_tracking = QPushButton("复制")
        self.btn_copy_tracking.setFixedHeight(24)
        self.btn_copy_tracking.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_tracking.clicked.connect(self._on_copy_clicked)
        row2.addWidget(self.lbl_tracking, stretch=1)
        row2.addWidget(self.btn_copy_tracking)
        lay.addLayout(row2)

        # 三段码 + 不可变 page_id 与来源页标
        self.lbl_three_seg = QLabel("三段码：—")
        self.lbl_three_seg.setWordWrap(True)
        self.lbl_three_seg.setProperty("mono", "true")
        self.lbl_three_seg.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px;"
            f"color: {COLORS['ink_secondary']}; background: transparent; border: none;"
        )
        lay.addWidget(self.lbl_three_seg)

        self.lbl_meta = QLabel("page_id: —")
        self.lbl_meta.setProperty("mono", "true")
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 10px;"
            f"color: {COLORS['ink_muted']}; background: transparent; border: none;"
        )
        lay.addWidget(self.lbl_meta)

        self._content_lay.addWidget(card)

    def _build_risk_banner(self) -> None:
        self.risk_card = QFrame()
        self.risk_card.setStyleSheet(
            f"QFrame {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 8px; }}"
        )
        lay = QVBoxLayout(self.risk_card)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)

        self.lbl_risk_title = QLabel("待核 / 风险提示")
        self.lbl_risk_title.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {COLORS['amber']}; background: transparent; border: none;"
        )
        lay.addWidget(self.lbl_risk_title)

        self.lbl_risk_reasons = QLabel("")
        self.lbl_risk_reasons.setWordWrap(True)
        self.lbl_risk_reasons.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_primary']}; background: transparent; border: none;"
        )
        lay.addWidget(self.lbl_risk_reasons)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_reprocess = QPushButton("重新识别本页")
        self.btn_reprocess.setFixedHeight(26)
        self.btn_reprocess.clicked.connect(self._on_reprocess_clicked)

        self.btn_override = QPushButton("人工核正")
        self.btn_override.setProperty("variant", "primary")
        self.btn_override.setFixedHeight(26)
        self.btn_override.clicked.connect(self._on_override_clicked)

        btn_row.addWidget(self.btn_reprocess)
        btn_row.addWidget(self.btn_override)
        lay.addLayout(btn_row)

        self.risk_card.hide()
        self._content_lay.addWidget(self.risk_card)

    def _build_products_card(self) -> None:
        card = QFrame()
        card.setProperty("card", "true")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        lbl_t = QLabel("发货商品明细")
        lbl_t.setProperty("role", "section-title")
        lbl_t.setStyleSheet("border: none; background: transparent;")
        self.lbl_items_badge = QLabel("0 款")
        self.lbl_items_badge.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 600;"
            f"color: {COLORS['primary']}; background: {COLORS['primary_soft']};"
            f"border: 1px solid {COLORS['primary_border']}; border-radius: 9px; padding: 1px 7px;"
        )
        hdr.addWidget(lbl_t)
        hdr.addStretch(1)
        hdr.addWidget(self.lbl_items_badge)
        lay.addLayout(hdr)

        self._items_container = QVBoxLayout()
        self._items_container.setContentsMargins(0, 0, 0, 0)
        self._items_container.setSpacing(5)
        lay.addLayout(self._items_container)

        # 独立订单备注高亮框
        self.remark_box = QFrame()
        self.remark_box.setObjectName("DrawerRemarkBox")
        self.remark_box.setStyleSheet(
            f"QFrame#DrawerRemarkBox {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 6px; }}"
        )
        rem_lay = QVBoxLayout(self.remark_box)
        rem_lay.setContentsMargins(8, 5, 8, 5)
        rem_lay.setSpacing(2)
        lbl_rem_t = QLabel("订单备注")
        lbl_rem_t.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {COLORS['amber']}; border: none; background: transparent;"
        )
        self.lbl_order_remark = QLabel("")
        self.lbl_order_remark.setWordWrap(True)
        self.lbl_order_remark.setStyleSheet(
            f"font-size: 12px; color: {COLORS['ink_primary']}; border: none; background: transparent;"
        )
        lbl_rem_t.setMinimumHeight(16)
        self.lbl_order_remark.setMinimumHeight(18)
        self.lbl_order_remark.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        rem_lay.addWidget(lbl_rem_t)
        rem_lay.addWidget(self.lbl_order_remark)
        self.remark_box.hide()
        lay.addWidget(self.remark_box)

        # 快捷核正入口（非待核单也可随时人工微调）
        quick_row = QHBoxLayout()
        quick_row.setSpacing(6)
        self.btn_quick_reproc = QPushButton("重识别")
        self.btn_quick_reproc.setProperty("variant", "subtle")
        self.btn_quick_reproc.setFixedHeight(24)
        self.btn_quick_reproc.clicked.connect(self._on_reprocess_clicked)

        self.btn_quick_override = QPushButton("人工核正")
        self.btn_quick_override.setProperty("variant", "subtle")
        self.btn_quick_override.setFixedHeight(24)
        self.btn_quick_override.clicked.connect(self._on_override_clicked)

        quick_row.addStretch(1)
        quick_row.addWidget(self.btn_quick_reproc)
        quick_row.addWidget(self.btn_quick_override)
        lay.addLayout(quick_row)

        self._content_lay.addWidget(card)

    def _build_privacy_card(self) -> None:
        card = QFrame()
        card.setProperty("card", "true")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        lbl_t = QLabel("收件信息")
        lbl_t.setProperty("role", "section-title")
        lbl_t.setStyleSheet("border: none; background: transparent;")
        self.lbl_privacy_badge = QLabel("隐私保护中")
        self.lbl_privacy_badge.setStyleSheet(
            f"font-size: 10px; font-weight: 600; color: {COLORS['emerald']};"
            f"background: {COLORS['emerald_bg']}; border: 1px solid {COLORS['emerald_border']};"
            "border-radius: 9px; padding: 1px 7px;"
        )
        hdr.addWidget(lbl_t)
        hdr.addStretch(1)
        hdr.addWidget(self.lbl_privacy_badge)
        lay.addLayout(hdr)

        self.lbl_recipient = QLabel("收件人：—")
        self.lbl_recipient.setStyleSheet(f"color: {COLORS['ink_primary']}; border: none; background: transparent;")
        self.lbl_phone = QLabel("电　话：—")
        self.lbl_phone.setProperty("mono", "true")
        self.lbl_phone.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )
        self.lbl_address = QLabel("省　市：—")
        self.lbl_address.setWordWrap(True)
        self.lbl_address.setStyleSheet(f"color: {COLORS['ink_secondary']}; border: none; background: transparent;")

        lay.addWidget(self.lbl_recipient)
        lay.addWidget(self.lbl_phone)
        lay.addWidget(self.lbl_address)

        self._content_lay.addWidget(card)

    def _build_preview_card(self) -> None:
        card = QFrame()
        card.setProperty("card", "true")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        lbl_t = QLabel("原单核验预览")
        lbl_t.setProperty("role", "section-title")
        lbl_t.setStyleSheet("border: none; background: transparent;")
        self.lbl_preview_hint = QLabel("默认遮罩")
        self.lbl_preview_hint.setProperty("role", "muted")
        self.lbl_preview_hint.setStyleSheet(f"color: {COLORS['ink_muted']}; font-size: 11px; border: none;")
        hdr.addWidget(lbl_t)
        hdr.addStretch(1)
        hdr.addWidget(self.lbl_preview_hint)
        lay.addLayout(hdr)

        # 默认遮罩提示区（绝不默认暴露原单全图）
        self.preview_mask_box = QFrame()
        self.preview_mask_box.setObjectName("PreviewMaskBox")
        self.preview_mask_box.setStyleSheet(
            f"QFrame#PreviewMaskBox {{ background: {COLORS['surface_alt']}; border: 1px dashed {COLORS['border_strong']}; border-radius: 6px; }}"
        )
        mask_lay = QVBoxLayout(self.preview_mask_box)
        mask_lay.setContentsMargins(10, 10, 10, 10)
        mask_lay.setSpacing(7)
        lbl_mask_desc = QLabel("为防止收件隐私信息外泄，原单高清图默认处于遮罩状态。")
        lbl_mask_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_mask_desc.setWordWrap(True)
        lbl_mask_desc.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 11px; border: none; background: transparent;")
        self.btn_view_hd = QPushButton("查看原单高清图（含收件信息）")
        self.btn_view_hd.setFixedHeight(28)
        self.btn_view_hd.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_hd.clicked.connect(self._on_view_hd_clicked)
        mask_lay.addWidget(lbl_mask_desc)
        mask_lay.addWidget(self.btn_view_hd)
        lay.addWidget(self.preview_mask_box)

        # 解锁后的预览显示区
        self.preview_image_label = QLabel()
        self.preview_image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image_label.setMinimumHeight(180)
        self.preview_image_label.setStyleSheet(
            f"background: {COLORS['surface_alt']}; border: 1px solid {COLORS['border']}; border-radius: 6px; padding: 6px;"
            f"color: {COLORS['ink_secondary']}; font-size: 11px;"
        )
        self.preview_image_label.setWordWrap(True)
        self.preview_image_label.hide()
        lay.addWidget(self.preview_image_label)

        self.btn_ad=QPushButton("去广告与替换文字")
        self.btn_ad.setMinimumHeight(28)
        lay.addWidget(self.btn_ad)
        self.hide_raw = QPushButton("重新遮罩指令摘要")
        self.hide_raw.clicked.connect(self._remask_preview)
        self.hide_raw.hide()
        lay.addWidget(self.hide_raw)

        self._content_lay.addWidget(card)

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------
    def set_privacy_redacted(self, enabled: bool) -> None:
        self._privacy_redacted = bool(enabled)
        if self._record is not None:
            self.set_record(self._record, keep_preview_state=True)

    def set_record(self, record: WaybillRecord | None, *, keep_preview_state: bool = False) -> None:
        self._record = record
        self.original.setEnabled(record is not None)
        if record is None:
            self._remask_preview()
            self._current_page_id = ""
            self._current_png_bytes = b""
            self._preview_unlocked_page_id = ""
            self.empty_box.show()
            self.scroll.hide()
            return

        pid = ensure_record_page_id(record)
        same_page = pid == self._current_page_id
        self._current_page_id = pid
        if not (keep_preview_state and same_page):
            self._remask_preview()

        self.empty_box.hide()
        self.scroll.setVisible(self.preview.isHidden())
        if not same_page:
            self.scroll.verticalScrollBar().setValue(0)
            self.scroll.horizontalScrollBar().setValue(0)

        # 严格经过隐私安全投影
        safe = project_safe_record(record, reveal_pii=(not self._privacy_redacted))

        # 1. 页头
        carrier = safe["carrier"] or "待确认"
        dot_hex = get_carrier_color(carrier).name()
        self.lbl_carrier_dot.setStyleSheet(f"color: {dot_hex}; font-size: 11px; background: transparent; border: none;")
        self.lbl_carrier.setText(carrier)

        st_key, st_text = resolve_record_status(record)
        st = get_status_style(st_key)
        self.lbl_status_pill.setText(st_text)
        self.lbl_status_pill.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {st.fg}; background: {st.bg};"
            f"border: 1px solid {st.border}; border-radius: 10px; padding: 2px 9px;"
        )

        tn = safe["tracking_no"]
        if tn:
            self.lbl_tracking.setText(tn)
            self.lbl_tracking.setStyleSheet(
                f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 14px; font-weight: 700;"
                f"color: {COLORS['ink_primary']}; background: transparent; border: none;"
            )
            self.btn_copy_tracking.setEnabled(True)
        else:
            self.lbl_tracking.setText("缺运单号 · 待核")
            self.lbl_tracking.setStyleSheet(
                f"font-size: 13px; font-weight: 700; color: {COLORS['amber']}; background: transparent; border: none;"
            )
            self.btn_copy_tracking.setEnabled(False)

        self.lbl_three_seg.setText(
            f"三段码：{safe['three_seg_code'] or '—'}"
            + (f"  ·  子母件 {safe['piece_label']}" if safe.get("piece_label") else "")
        )
        src_desc = f"{safe['source_file'] or safe['source_job'] or '未知来源'} · P{safe['page_index']}"
        self.lbl_meta.setText(break_long_words(src_desc))
        self.lbl_meta.setToolTip(pid)

        # 2. 风险/待核动作条
        has_risk = bool(
            record.needs_review
            or record.is_duplicate
            or record.duplicate_kind != DUPLICATE_KIND_NONE
            or record.batch_state == BATCH_STATE_UNKNOWN
        )
        if has_risk:
            reasons = [redact_free_text(r) for r in (record.review_reasons or []) if r]
            if record.is_duplicate and record.duplicate_info:
                dup_line = redact_free_text(record.duplicate_info)
                if dup_line not in reasons:
                    reasons.insert(0, dup_line)
            if not reasons:
                reasons = ["请核对运单与商品信息后再放行打印"]

            is_critical = bool(
                record.is_duplicate
                or record.duplicate_kind != DUPLICATE_KIND_NONE
                or record.batch_state == BATCH_STATE_UNKNOWN
            )
            bg = COLORS["crimson_bg"] if is_critical else COLORS["amber_bg"]
            bd = COLORS["crimson_border"] if is_critical else COLORS["amber_border"]
            fg = COLORS["crimson"] if is_critical else COLORS["amber"]
            self.risk_card.setStyleSheet(
                f"QFrame {{ background: {bg}; border: 1px solid {bd}; border-radius: 8px; }}"
            )
            self.lbl_risk_title.setStyleSheet(
                f"font-size: 12px; font-weight: 700; color: {fg}; background: transparent; border: none;"
            )
            self.lbl_risk_title.setText("高危拦截告警" if is_critical else "待核查原因")
            self.lbl_risk_reasons.setText("\n".join(f"• {r}" for r in reasons))
            self.risk_card.show()
        else:
            self.risk_card.hide()

        # 3. 一单多款商品明细
        _clear_layout(self._items_container)
        from ..mdparse import DETAIL_NOTICE
        safe_items = safe.get("items") or []
        if record.detail.get("pages"):
            caption = QLabel(f"同号详单 {len(record.detail['pages'])} 页 · 点击运单号查看原页、单打或拆分")
            caption.setWordWrap(True)
            caption.setStyleSheet("color:#146654;font-weight:600;")
            self._items_container.addWidget(caption)
        if safe_items:
            self.lbl_items_badge.setText(f"{len(safe_items)} 款")
            for idx, item in enumerate(safe_items, start=1):
                self._items_container.addWidget(self._make_item_card(idx, item))
        elif record.goods_review == DETAIL_NOTICE:
            self.lbl_items_badge.setText("等待详单")
        else:
            prod_text = (safe.get("product_info") or "").strip()
            self.lbl_items_badge.setText("1 项" if prod_text else "无明细")
            lbl_fb = QLabel(prod_text or "面单未提取到商品明细，可导入 ERP 订单表或人工核正补全。")
            lbl_fb.setWordWrap(True)
            lbl_fb.setStyleSheet(
                f"font-size: 12px; color: {COLORS['ink_primary'] if prod_text else COLORS['ink_muted']};"
                f"background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']};"
                "border-radius: 6px; padding: 8px;"
            )
            self._items_container.addWidget(lbl_fb)

        if record.goods_review:
            source = record.goods_origin
            if getattr(record, "_dispatch_issue", ""):
                source += " + 装箱表"
            issue = QLabel(f"{record.goods_reason}  ·  原页 {record.page_index}  ·  {source}\n{record.goods_review}")
            if record.goods_review == DETAIL_NOTICE:
                issue.setText(DETAIL_NOTICE)
            issue.setTextFormat(Qt.TextFormat.PlainText)
            issue.setWordWrap(True)
            issue.setStyleSheet("color:#975A16;background:#FFF4DF;padding:5px;")
            self._items_container.addWidget(issue)
            action = QPushButton(record.goods_action)
            action.setObjectName("GoodsAction")
            action.setStyleSheet("QPushButton#GoodsAction {background:#204e8d; color:white; "
                                 "border:1px solid #204e8d; font-weight:600;} "
                                 "QPushButton#GoodsAction:hover {background:#143864;}")
            action.clicked.connect(lambda _=False,p=pid: self.goods_requested.emit(p))
            self._items_container.addWidget(action)
        order_rem = (safe.get("order_remark") or "").strip()
        if order_rem:
            self.lbl_order_remark.setText(order_rem)
            self.remark_box.show()
        else:
            self.remark_box.hide()

        # 4. 隐私脱敏收件信息卡
        if self._privacy_redacted:
            self.lbl_privacy_badge.setText("隐私保护中")
            self.lbl_privacy_badge.setStyleSheet(
                f"font-size: 10px; font-weight: 600; color: {COLORS['emerald']};"
                f"background: {COLORS['emerald_bg']}; border: 1px solid {COLORS['emerald_border']};"
                "border-radius: 9px; padding: 1px 7px;"
            )
        else:
            self.lbl_privacy_badge.setText("已解除脱敏")
            self.lbl_privacy_badge.setStyleSheet(
                f"font-size: 10px; font-weight: 600; color: {COLORS['amber']};"
                f"background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']};"
                "border-radius: 9px; padding: 1px 7px;"
            )

        self.lbl_recipient.setText(f"收件人：{safe['recipient'] or '—'}")
        self.lbl_phone.setText(f"电　话：{safe['privacy_phone'] or '—'}")
        addr_val = safe["address"]
        if not addr_val:
            prov_city = " ".join(p for p in (safe["province"], safe["city"]) if p)
            addr_val = f"{prov_city}***（已脱敏）" if prov_city else "—"
        self.lbl_address.setText(f"地　区：{addr_val}")

    def _make_item_card(self, idx: int, item: dict) -> QFrame:
        card = QFrame()
        card.setObjectName("DrawerItemCard")
        card.setStyleSheet(
            f"QFrame#DrawerItemCard {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(6)
        lbl_idx = QLabel(f"#{idx}")
        lbl_idx.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 10px; font-weight: 700;"
            f"color: {COLORS['primary']}; background: {COLORS['primary_soft']}; border: none;"
            "border-radius: 4px; padding: 1px 5px;"
        )
        name_text = str(item.get("name") or item.get("text") or "未命名商品")
        lbl_name = QLabel(name_text)
        lbl_name.setWordWrap(True)
        lbl_name.setMinimumHeight(18)
        lbl_name.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        lbl_name.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {COLORS['ink_primary']}; border: none; background: transparent;"
        )
        top.addWidget(lbl_idx, alignment=Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(lbl_name, stretch=1)

        qty = item.get("quantity")
        unit = str(item.get("unit") or "").strip()
        if qty is not None and qty != "":
            lbl_qty = QLabel(f"×{qty}{unit}")
            lbl_qty.setStyleSheet(
                f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 700;"
                f"color: {COLORS['ink_primary']}; background: {COLORS['surface']};"
                f"border: 1px solid {COLORS['border']}; border-radius: 4px; padding: 0px 5px;"
            )
            top.addWidget(lbl_qty, alignment=Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(top)

        meta_parts: list[str] = []
        sku = str(item.get("sku") or "").strip()
        spec = str(item.get("specification") or "").strip()
        if sku:
            meta_parts.append(f"SKU {sku}")
        if spec:
            meta_parts.append(spec)

        if meta_parts:
            lbl_meta = QLabel(break_long_words(" · ".join(meta_parts)))
            lbl_meta.setWordWrap(True)
            lbl_meta.setMinimumHeight(16)
            lbl_meta.setStyleSheet(
                f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px;"
                f"color: {COLORS['ink_secondary']}; border: none; background: transparent;"
            )
            lay.addWidget(lbl_meta)
        else:
            raw_txt = str(item.get("text") or "").strip()
            if raw_txt and raw_txt != name_text:
                lbl_raw = QLabel(raw_txt)
                lbl_raw.setWordWrap(True)
                lbl_raw.setStyleSheet(
                    f"font-size: 11px; color: {COLORS['ink_muted']}; border: none; background: transparent;"
                )
                lay.addWidget(lbl_raw)

        return card

    def show_preview_loading(self, page_id: str) -> None:
        if page_id != self._current_page_id:
            return
        self._preview_unlocked_page_id = page_id
        self._current_png_bytes = b""
        self.original.hide()
        self.scroll.hide()
        self.preview.show()
        self.view.clear_page()
        self.preview_status.setText("正在读取原单…")
        self.display_width = self.view.target()

    def _refine(self, width):
        if self._preview_unlocked_page_id and self.preview.isVisible():
            self.display_width = width
            self.preview_requested.emit(self._current_page_id)

    def show_preview_png(self, page_id: str, png_bytes: bytes | None, *, error: str = "") -> None:
        if not page_id or page_id != self._current_page_id or page_id != self._preview_unlocked_page_id:
            return
        pm = QPixmap()
        if png_bytes and pm.loadFromData(png_bytes, "PNG"):
            self._current_png_bytes = png_bytes
            self.view.display(pm, self.display_width)
            self.preview_status.setText("滚轮缩放 · 拖动平移 · 双击大图")
        else:
            self._current_png_bytes = b""
            self.view.clear_page()
            self.preview_status.setText(error or "暂无法渲染该页原单预览图")

    def show_raw_preview_summary(self, page_id: str, record: WaybillRecord) -> None:
        if page_id != self._current_page_id:
            return
        self._preview_unlocked_page_id = page_id
        self._current_png_bytes = b""
        self.preview_mask_box.hide()
        lang = record.raw_lang or "RAW"
        raw_text = ""
        if record.raw_payload:
            try:
                raw_text = record.raw_payload[:600].decode("utf-8", errors="replace")
            except Exception:
                raw_text = repr(record.raw_payload[:200])
        safe_cmd = redact_free_text(raw_text)
        self.preview_image_label.setPixmap(QPixmap())
        self.preview_image_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.preview_image_label.setText(
            f"RAW 协议摘要（{lang}，{len(record.raw_payload)} 字节）\n"
            f"────────────────────────\n{safe_cmd or '（无文本预览）'}"
        )
        self.preview_image_label.show()
        self.hide_raw.show()
        self.scroll.ensureWidgetVisible(self.preview_image_label)
        self.lbl_preview_hint.setText("指令摘要")

    def request_hd_preview(self, *, skip_confirm: bool = False) -> None:
        if self._record is None or not self._current_page_id:
            return
        pid = self._current_page_id
        if not skip_confirm:
            ans = QMessageBox.question(
                self,
                "隐私核验确认",
                "原单高清图包含面单原始收件人、电话及地址信息。\n"
                "请确认当前屏幕仅限授权操作员查看，是否继续加载原单预览？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes or self._current_page_id != pid:
                return

        if (self._record.source_format or "XPS").upper() == "RAW":
            self.show_raw_preview_summary(self._current_page_id, self._record)
            return

        self.show_preview_loading(self._current_page_id)
        self.preview_requested.emit(self._current_page_id)

    def collect_visible_text(self) -> str:
        """汇总抽屉当前可见全部文本（供隐私脱敏自动化验收断言）。"""
        parts: list[str] = []
        for lbl in self.findChildren(QLabel):
            if lbl.isVisible() or not self.isHidden():
                t = lbl.text().strip()
                if t:
                    parts.append(t)
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # 内部槽函数
    # ------------------------------------------------------------------
    def _remask_preview(self) -> None:
        self._preview_unlocked_page_id = ""
        self._current_png_bytes = b""
        self.preview_image_label.setPixmap(QPixmap())
        self.preview_image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image_label.hide()
        self.preview.hide()
        self.view.clear_page()
        self.source_stamp = None
        self.hide_raw.hide()
        self.original.show()
        self.scroll.setVisible(self._record is not None)
        self.preview_mask_box.show()
        self.lbl_preview_hint.setText("默认遮罩")

    def _on_copy_clicked(self) -> None:
        if self._record is None:
            return
        tn = (self._record.tracking_no or "").strip()
        if not tn:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(tn)
        self.tracking_copied.emit(tn)

    def _on_reprocess_clicked(self) -> None:
        if self._current_page_id:
            self.reprocess_requested.emit(self._current_page_id)

    def _on_override_clicked(self) -> None:
        if self._current_page_id:
            self.manual_override_requested.emit(self._current_page_id)

    def _on_view_hd_clicked(self) -> None:
        self.request_hd_preview(skip_confirm=False)
