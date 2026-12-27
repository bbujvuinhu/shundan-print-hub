"""旗舰版核心业务弹窗集合。

包含：
- BatchPrintConfirmDialog: 锁定可见已勾选屏序、隐藏项告警、重复/待核/未知三类异常独立分块（默认全部跳过拦截，需逐类人工取消跳过并确认授权才放行）；
- UnknownRecoveryDialog: 启动检测到上次中断遗留 unknown 批次时人工逐批核对出纸/未出纸；
- ManualOverrideDialog: 人工核正快递、运单号、三段码、商品明细与订单备注并持久化；
- DeploymentWizardDialog: 3 步部署向导（环境体检 → 一键部署虚拟打印机 → 就绪进入工作台），含目录失配修复与跳过逃生门；
- ErpImportDialog / FullPreviewDialog / PrintSettingsDialog / DuplicatePrintDialog。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..erp_import import ErpColumnMapping
from ..history_db import HistoryDB
from ..image_xps import is_rapidocr_available
from ..ocr_engine import get_ocr_status
from ..models import (
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    WaybillRecord,
    ensure_record_page_id,
)
from ..config import DEFAULT_TCP_HOST, DEFAULT_TCP_PORT, make_tcp_port_name
from ..print_settings import PAPER_PRESETS, PAPER_PRESET_MAP, PrinterPrintSettings
from ..printer_manager import (
    VIRTUAL_DRIVER_NAME,
    VIRTUAL_PRINTER_NAME,
    PhysicalPrinterStatus,
    VirtualPrinterStatus,
    inspect_physical_printer_status,
)
from ..privacy import redact_free_text
from ..reprocess import apply_manual_override
from .table_model import StatusPillDelegate, resolve_record_status
from .theme import COLORS, get_mono_font, get_status_style


def _classify_batch_anomalies(
    records: Sequence[WaybillRecord],
) -> tuple[list[WaybillRecord], list[WaybillRecord], list[WaybillRecord], list[WaybillRecord]]:
    """把锁定打印列表分为：安全可打 / 重复运单 / 待核缺单号 / 中断未知态（互斥归类，按高危优先）。"""
    safe: list[WaybillRecord] = []
    unknowns: list[WaybillRecord] = []
    duplicates: list[WaybillRecord] = []
    reviews: list[WaybillRecord] = []

    for rec in records:
        if rec.batch_state == BATCH_STATE_UNKNOWN:
            unknowns.append(rec)
        elif rec.is_duplicate or rec.is_archived_reloaded or rec.duplicate_kind != DUPLICATE_KIND_NONE:
            duplicates.append(rec)
        elif rec.needs_review or rec.detail_warning or not (rec.tracking_no or "").strip():
            reviews.append(rec)
        else:
            safe.append(rec)
    return safe, duplicates, reviews, unknowns


# ---------------------------------------------------------------------------
# 1. BatchPrintConfirmDialog — 筛选态锁定屏序 + 异常三类分块默认跳过拦截
# ---------------------------------------------------------------------------
class BatchPrintConfirmDialog(QDialog):
    """确认批次打印弹窗。"""

    def __init__(
        self,
        selected_visible_records: Sequence[WaybillRecord],
        printer_name: str,
        print_settings: PrinterPrintSettings,
        *,
        hidden_selected_count: int = 0,
        shipping_review: set[str] | None = None,
        live: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("确认批次打印 — 锁定屏幕顺序")
        area = self.screen().availableGeometry()
        self._compact_preview = area.height() <= 530 or bool(parent and parent.height() < 490)
        height = min(580, max(420, parent.height()-44)) if parent else 570
        if self._compact_preview:
            height = min(height, area.height()-44, parent.height() if parent else 580)
        self.resize(min(790, area.width()-24, parent.width() if parent else 790), height)
        self.setModal(True)

        self.live = live
        self._locked_records: list[WaybillRecord] = list(selected_visible_records)
        self._printer_name = printer_name
        self._print_settings = print_settings
        self._hidden_selected_count = int(hidden_selected_count or 0)

        self._safe_recs, self._dup_recs, self._review_recs, self._unknown_recs = _classify_batch_anomalies(
            self._locked_records
        )
        # A repeat can also carry an independent number discrepancy.
        self._review_recs.extend(r for r in self._dup_recs if r.detail_warning)
        self._shipping_ids = set(shipping_review or ())
        self._dup_ids = {ensure_record_page_id(r) for r in self._dup_recs}
        self._review_ids = {ensure_record_page_id(r) for r in self._review_recs}
        self._unknown_ids = {ensure_record_page_id(r) for r in self._unknown_recs}

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(6)

        # 顶部打印摘要卡
        summary_card = QFrame()
        summary_card.setProperty("card", "true")
        s_lay = QVBoxLayout(summary_card)
        s_lay.setContentsMargins(14, 12, 14, 12)
        s_lay.setSpacing(6)

        row_top = QHBoxLayout()
        lbl_printer = QLabel(f"目标打印机：{printer_name or '未选择'}")
        lbl_printer.setStyleSheet(f"font-size: 14px; font-weight: 700; color: {COLORS['ink_primary']}; border: none;")

        channel_text = self._detect_channel_label()
        lbl_channel = QLabel(channel_text)
        lbl_channel.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 600;"
            f"color: {COLORS['primary']}; background: {COLORS['primary_soft']};"
            f"border: 1px solid {COLORS['primary_border']}; border-radius: 10px; padding: 2px 10px;"
        )
        row_top.addWidget(lbl_printer)
        row_top.addStretch(1)
        row_top.addWidget(lbl_channel)
        s_lay.addLayout(row_top)

        lbl_cfg = QLabel(f"打印参数：{print_settings.summary_text()}")
        lbl_cfg.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 12px; border: none;")
        s_lay.addWidget(lbl_cfg)

        self.lbl_count_summary = QLabel("")
        self.lbl_count_summary.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {COLORS['primary']}; border: none;"
        )
        s_lay.addWidget(self.lbl_count_summary)
        root.addWidget(summary_card)

        # 隐藏已勾选警告条
        self.hidden_banner = QFrame()
        self.hidden_banner.setObjectName("HiddenBanner")
        self.hidden_banner.setStyleSheet(
            f"QFrame#HiddenBanner {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 8px; }}"
        )
        hb_lay = QHBoxLayout(self.hidden_banner)
        hb_lay.setContentsMargins(12, 8, 12, 8)
        self.lbl_hidden_warning = QLabel(
            f"当前仅打印当前筛选可见的 {len(self._locked_records)} 张，"
            f"已排除被筛选隐藏的 {self._hidden_selected_count} 张。"
        )
        self.lbl_hidden_warning.setWordWrap(True)
        self.lbl_hidden_warning.setStyleSheet(
            f"color: {COLORS['amber']}; font-weight: 600; font-size: 12px; border: none; background: transparent;"
        )
        hb_lay.addWidget(self.lbl_hidden_warning)
        if self._hidden_selected_count <= 0:
            self.hidden_banner.hide()
        root.addWidget(self.hidden_banner)

        # 异常拦截专区（重复 / 待核 / 中断未知，全部默认跳过不打）
        self.chk_skip_duplicates = QCheckBox(f"跳过「重复 / 补打」（{len(self._dup_recs)} 张，防重复出纸）")
        self.chk_skip_duplicates.setChecked(True)
        # Keep the existing single review control when there is only one category.
        # A mixed batch must allow either category to stay behind independently.
        conflicts = [r for r in self._review_recs if r.detail_warning and r.tracking_no]
        others = [r for r in self._review_recs if not (r.detail_warning and r.tracking_no)]
        self._detail_ids = {ensure_record_page_id(r) for r in conflicts}
        detail_text = f"跳过「单号待核」（{len(conflicts)} 张）· 请对照原件核对主单号"
        self.chk_skip_detail = QCheckBox(detail_text, self)
        self.chk_skip_detail.setChecked(True)
        self.chk_skip_detail.hide()
        self._mixed_reviews = bool(conflicts and others)
        self.chk_skip_review = QCheckBox(
            detail_text if conflicts and not others else f"跳过「待核 / 缺单号」（{len(others)} 张）")
        self.chk_skip_review.setChecked(True)
        self.chk_skip_unknown = QCheckBox(f"跳过「中断未知态」（{len(self._unknown_recs)} 张，请先核对热敏纸卷）")
        self.chk_skip_unknown.setChecked(True)
        self.chk_skip_shipping = QCheckBox(
            f"跳过商品待核、未入批或已登记打印的面单（{len(self._shipping_ids)} 张）"
        )
        self.chk_skip_shipping.setChecked(True)
        self.chk_authorize_risk = QCheckBox("我已人工核实上述未跳过的异常面单，明确授权放行打印")
        self.chk_authorize_risk.setChecked(False)

        has_any_anomaly = bool(self._dup_recs or self._review_recs or self._unknown_recs or self._shipping_ids)
        self.anomaly_box = QFrame()
        self.anomaly_box.setObjectName("AnomalyCard")
        self.anomaly_box.setStyleSheet(
            f"QFrame#AnomalyCard {{ background: {COLORS['crimson_bg']}; border: 1px solid {COLORS['crimson_border']}; border-radius: 8px; }}"
        )
        ab_lay = QVBoxLayout(self.anomaly_box)
        ab_lay.setContentsMargins(12, 10, 12, 10)
        ab_lay.setSpacing(6)

        lbl_ab_t = QLabel("异常面单安全拦截（默认全部跳过不打，须人工逐类取消跳过并勾选授权才放行）")
        lbl_ab_t.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {COLORS['crimson']}; border: none; background: transparent;"
        )
        ab_lay.addWidget(lbl_ab_t)

        if self._shipping_ids:
            ab_lay.addWidget(self.chk_skip_shipping)
            hint = QLabel("仅需打印面单时，可取消此项并勾选人工授权。打印不会确认发货。")
            hint.setWordWrap(True)
            ab_lay.addWidget(hint)
        if self._dup_recs:
            ab_lay.addWidget(self._make_risk_row(self.chk_skip_duplicates, self._dup_recs))
        if self._review_recs:
            ab_lay.addWidget(self._make_risk_row(self.chk_skip_review, others or conflicts))
        if self._mixed_reviews:
            ab_lay.addWidget(self._make_risk_row(self.chk_skip_detail, conflicts))
            self.chk_skip_detail.setVisible(True)
        if self._unknown_recs:
            ab_lay.addWidget(self._make_risk_row(self.chk_skip_unknown, self._unknown_recs))

        self.chk_authorize_risk.setStyleSheet(
            f"color: {COLORS['crimson']}; font-weight: 600; background: transparent;"
        )
        ab_lay.addWidget(self.chk_authorize_risk)

        if not has_any_anomaly:
            self.anomaly_box.hide()
        if self._compact_preview and has_any_anomaly:
            # Keep the two footer buttons outside the scroll area even when the
            # selection has several kinds of exceptions or many long numbers.
            warning = QScrollArea()
            warning.setFrameShape(QFrame.NoFrame)
            warning.setWidgetResizable(True)
            warning.setWidget(self.anomaly_box)
            warning.setMinimumHeight(86)
            root.addWidget(warning, 2)
        else:
            root.addWidget(self.anomaly_box)
        if live:
            self.resize(min(980,self.parent().width()-56), min(570, max(440,min(self.parent().height()-36,self.screen().availableGeometry().height()-66))))
            self.setStyleSheet("QDialog{background:#FAFCFD;} QPushButton[variant=primary]{background:#006958;color:white;} QPushButton[variant=primary]:disabled{background:#72868D;}")
            root.setSpacing(8)
            self.setWindowTitle("核对面单顺序  ·  "+live)
            if self._shipping_ids and not (self._dup_recs or self._review_recs or self._unknown_recs):
                # 纯面单模式只允许受保护首页筛过的同批页。勾选前仍为零放行。
                lbl_ab_t.setText("原批次用于排单。未进发货批次或商品待核的面单需授权，不登记发货。")
                hint.hide()
                self.chk_skip_shipping.hide()
                self.chk_skip_shipping.setChecked(False)
                self.chk_authorize_risk.setText(
                    f"共 {len(self._locked_records)} 张，其中 {len(self._shipping_ids)} 张需另行核对。已核实，授权仅打印面单")
                self.anomaly_box.setStyleSheet("QFrame#AnomalyCard{background:#fff7e9;border:1px solid #f0d9a7;border-radius:8px}")
                for text in (lbl_ab_t,self.chk_authorize_risk):
                    text.setStyleSheet("color:#824716;font-weight:600;background:transparent;border:none")
                self.chk_authorize_risk.setStyleSheet("QCheckBox{color:#824716;font-weight:600;} QCheckBox::indicator{width:15px;height:15px;border:1px solid #986231;background:white;border-radius:3px;} QCheckBox::indicator:checked{background:#067f72;border:2px solid #045550;}")
        for cb in (
            self.chk_skip_duplicates,
            self.chk_skip_review,
            self.chk_skip_detail,
            self.chk_skip_unknown,
            self.chk_skip_shipping,
            self.chk_authorize_risk,
        ):
            if cb is not self.chk_authorize_risk and self._detail_ids:
                cb.toggled.connect(lambda: self.chk_authorize_risk.setChecked(False))
            cb.toggled.connect(self._refresh_preview_and_buttons)

        # 锁定顺序前 8 条预览表
        lbl_prev = self.order_label = QLabel("按下表顺序打印原件 · 发货另行登记")
        if live:
            from .. import manifest, quantities
            facts=manifest.plan(self._locked_records,print_settings)
            preview=manifest.summarize(facts)
            lbl_prev.setText(f"{live}　 {facts['bills']} 单 / {len(facts['pages'])} 页 × {print_settings.copies} 份"
                             f"　 分店统计 {len(preview['groups'])} 项　{quantities.text(quantities.grouped(preview),'—')}　 未选入 {len(facts['other'])} 页　 范围外 {facts['hidden']} 页")
        lbl_prev.setProperty("role", "section-title")
        root.addWidget(lbl_prev)

        self.preview_table = QTableWidget(0, 5)
        self.preview_table.setHorizontalHeaderLabels(["序", "店铺 / 原批", "运单号", "来源", "商品和数量"] if live else
                                                      ["序", "快递", "运单号", "三段码", "状态"])
        self.preview_table.verticalHeader().setVisible(False)
        self.preview_table.verticalHeader().setDefaultSectionSize(34)
        self.preview_table.setMinimumHeight(88)
        self.preview_table.setAlternatingRowColors(True)
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.preview_table.setShowGrid(False)
        if not live:
            self.preview_table.setItemDelegateForColumn(4, StatusPillDelegate(self.preview_table))
        self.preview_table.setColumnWidth(0, 48)
        self.preview_table.setColumnWidth(1, 154 if live else 82)
        self.preview_table.setColumnWidth(2, 200)
        self.preview_table.setColumnWidth(3, 182 if live else 128)
        self.preview_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.preview_table, stretch=1)

        # 底部操作栏
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_cancel.setDefault(True)
        self.btn_confirm = QPushButton("确认打印")
        self.btn_confirm.setAutoDefault(False)
        self.btn_confirm.setDefault(False)
        self.btn_confirm.setProperty("variant", "primary")
        self.btn_confirm.clicked.connect(self._on_confirm_clicked)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        root.addLayout(btn_row)

        if self._compact_preview:
            self.resize(min(self.width(), area.width()-24, parent.width() if parent else 790), height)
            root.setContentsMargins(8, 6, 8, 6)
            root.setSpacing(3)
            s_lay.setContentsMargins(7, 5, 7, 5)
            s_lay.setSpacing(2)
            ab_lay.setContentsMargins(7, 4, 7, 4)
            ab_lay.setSpacing(2)
            self.preview_table.setMinimumHeight(60)
            lbl_printer.setMinimumWidth(1)
            lbl_printer.setToolTip(lbl_printer.text())
        self._refresh_preview_and_buttons()

    def _detect_channel_label(self) -> str:
        fmts = {(r.source_format or "XPS").upper() for r in self._locked_records}
        if len(fmts) > 1:
            return "混合分段 (XPS+RAW)"
        only = next(iter(fmts), "XPS")
        if only == "RAW":
            return "RAW 透传通道"
        return f"GDI 兼容 ({self._print_settings.dpi} DPI)" if self._print_settings.compat_gdi else "XPS 原生通道"

    def _make_risk_row(self, checkbox: QCheckBox, recs: Sequence[WaybillRecord]) -> QWidget:
        box = QWidget()
        box.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(2)
        checkbox.setStyleSheet(f"color: {COLORS['ink_primary']}; font-weight: 600; background: transparent;")
        lay.addWidget(checkbox)
        samples = [
            f"{r.carrier or '待确认'} {r.tracking_no or '缺单号'}"
            + (f" · {r.shop_name} · 同号原批 {r._print_source}" if getattr(r,"_print_source","") else "")
            for r in recs[:4]
        ]
        suffix = f" 等共 {len(recs)} 张" if len(recs) > 4 else ""
        lbl = QLabel("涉及：" + "、".join(samples) + suffix)
        lbl.setWordWrap(True)
        lbl.setContentsMargins(24, 0, 0, 0)
        lbl.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px;"
            f"color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )
        lay.addWidget(lbl)
        return box

    def _has_unskipped_anomaly(self) -> bool:
        return bool(
            (self._shipping_ids and not self.chk_skip_shipping.isChecked())
            or (self._dup_recs and not self.chk_skip_duplicates.isChecked())
            or (self._review_recs and not self.chk_skip_review.isChecked())
            or (self._mixed_reviews and not self.chk_skip_detail.isChecked())
            or (self._unknown_recs and not self.chk_skip_unknown.isChecked())
        )

    def get_confirmed_records(self) -> list[WaybillRecord]:
        """返回最终放行打印的锁定顺序记录列表。

        若存在未跳过的异常类但未勾选人工授权，则自动排除该异常类，绝不意外放行。
        """
        allow_risk = self.chk_authorize_risk.isChecked()
        skip_dup = self.chk_skip_duplicates.isChecked() or (not allow_risk)
        skip_rev = self.chk_skip_review.isChecked() or (not allow_risk)
        skip_unk = self.chk_skip_unknown.isChecked() or (not allow_risk)

        out: list[WaybillRecord] = []
        for rec in self._locked_records:
            pid = ensure_record_page_id(rec)
            if rec.quantity_issue:
                continue
            if pid in self._shipping_ids and (self.chk_skip_shipping.isChecked() or not allow_risk):
                continue
            if pid in self._dup_ids and skip_dup:
                continue
            if self._mixed_reviews and pid in self._detail_ids:
                if self.chk_skip_detail.isChecked() or not allow_risk:
                    continue
            elif pid in self._review_ids and skip_rev:
                continue
            if pid in self._unknown_ids and skip_unk:
                continue
            out.append(rec)
        return out

    def has_reprint_override(self) -> bool:
        """是否包含人工授权放行的重复/未知补打记录。"""
        if not self.chk_authorize_risk.isChecked():
            return False
        return bool(
            (self._dup_recs and not self.chk_skip_duplicates.isChecked())
            or (self._unknown_recs and not self.chk_skip_unknown.isChecked())
        )

    def _refresh_preview_and_buttons(self) -> None:
        needs_auth = self._has_unskipped_anomaly()
        self.chk_authorize_risk.setEnabled(needs_auth)
        if self._detail_ids:
            detail_control = self.chk_skip_detail if self._mixed_reviews else self.chk_skip_review
            self.chk_authorize_risk.setText(
                "我已对照原件核实主单号及未跳过的异常，授权打印"
                if not detail_control.isChecked() else "我已人工核实未跳过的异常面单，授权打印")
        if not needs_auth:
            self.chk_authorize_risk.blockSignals(True)
            self.chk_authorize_risk.setChecked(False)
            self.chk_authorize_risk.blockSignals(False)

        confirmed = self.get_confirmed_records()
        skipped_cnt = len(self._locked_records) - len(confirmed)
        self.lbl_count_summary.setText(
            f"本次实际放行：{len(confirmed)} 张   |   已安全跳过异常：{skipped_cnt} 张"
        )

        if self.live and self.preview_table.rowCount():
            self._set_confirm_state(confirmed, needs_auth)
            return
        preview_slice = self._locked_records if self.live else confirmed
        self.preview_table.setRowCount(len(preview_slice))
        mono = get_mono_font(12)
        for row_i, rec in enumerate(preview_slice):
            st_key, st_text = resolve_record_status(rec)
            it0 = QTableWidgetItem(str(row_i + 1))
            it0.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            it0.setFont(mono)
            it1 = QTableWidgetItem(rec.carrier or "待确认")
            it2 = QTableWidgetItem(rec.tracking_no or "缺单号")
            it2.setFont(mono)
            it3 = QTableWidgetItem(rec.three_seg_code or "—")
            it3.setFont(mono)
            if not self.live and rec.page_id in self._dup_ids:
                st_text="授权补打" if rec.last_attempt_id else "授权重复"
            if rec.detail_warning and rec.page_id in self._detail_ids:
                st_text = "已核主单号"
            it4 = QTableWidgetItem(st_text)
            it4.setData(Qt.ItemDataRole.UserRole, st_key)
            if self.live:
                line=rec._preview_line
                from ..manifest import shop,describe
                it1.setText((shop(line) or "未注")+" / "+line.batch)
                it1.setToolTip(f"{rec.carrier} · {line.source} · 原件第 {rec.page_index} 页")
                it3.setText(("需授权 · " if rec.page_id in self._shipping_ids else "")+(line.source or "—"))
                it3.setToolTip("三段码  "+(rec.three_seg_code or "—"))
                it4.setText(describe(line).replace("、","\n") if len(line.items)>1 else describe(line))
                if len(line.items)>1:
                    self.preview_table.setRowHeight(row_i, 12+22*len(line.items))
                it4.setToolTip(line.issue or it4.text())
                it3.setToolTip(it3.text())
                it1.setToolTip(it1.text()+" · "+it1.toolTip())
            if rec.quantity_issue:
                it4.setText("旧单数量待核 · 已跳过")
                it4.setToolTip(rec.quantity_issue)
            for c_i, item in enumerate((it0, it1, it2, it3, it4)):
                self.preview_table.setItem(row_i, c_i, item)

        self._set_confirm_state(confirmed, needs_auth)

    def _set_confirm_state(self,confirmed,needs_auth):
        can_submit = bool(confirmed) and (not needs_auth or self.chk_authorize_risk.isChecked())
        self.btn_confirm.setEnabled(can_submit)
        self.btn_confirm.setText(f"确认打印（{len(confirmed)} 张）" if confirmed else "无可放行面单")
        if self.live:
            from .. import runtime
            count = len(confirmed)*self._print_settings.copies
            self.btn_confirm.setText((f"确认打印 {count} 张" if runtime.formal() else f"模拟打印 {count} 张")
                                     if can_submit else "请先核对面单")
            self.lbl_count_summary.setText("按下表顺序预览，试用不会发送到打印机" if not runtime.formal() else
                f"核对后放行 {count} 张，后来收的面单留到下一轮")
            self.btn_cancel.setText("返回调序")
        held = sum(bool(r.quantity_issue) for r in self._locked_records)
        if held:
            self.lbl_count_summary.setText(f"放行 {len(confirmed)} 张 · 跳过旧单 {held} 张，请先右键人工核正商品")

    def _on_confirm_clicked(self) -> None:
        if self._has_unskipped_anomaly() and not self.chk_authorize_risk.isChecked():
            QMessageBox.warning(self, "需要人工授权", "请先勾选异常放行确认复选框，或重新勾选跳过异常面单。")
            return
        if not self.get_confirmed_records():
            QMessageBox.information(self, "无可打印面单", "当前筛选和跳过规则下没有可提交的面单。")
            return
        self.accept()


# ---------------------------------------------------------------------------
# 2. UnknownRecoveryDialog — 崩溃中断遗留 unknown 批次人工核对
# ---------------------------------------------------------------------------
class UnknownRecoveryDialog(QDialog):
    """启动检测到上次中断遗留 unknown 批次时的核对弹窗。"""

    batch_reconciled = Signal(str, str)  # (batch_id, resolution)

    def __init__(
        self,
        unknown_batches: Sequence[dict[str, Any]],
        history_db: HistoryDB,
        *,
        page_tracking_map: dict[str, str] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("打印中断核对 — 发现未确认出纸批次")
        area=self.screen().availableGeometry()
        self.resize(min(926,area.width()-32,parent.width()-24 if parent else 926),
                    min(440,area.height()-52,parent.height()-26 if parent else 440))
        self.setModal(True)

        self._history_db = history_db
        self._batches = [dict(b,unknown_attempt=a) for b in unknown_batches
                         for a in history_db.list_print_attempts(b["batch_id"],limit=-1) if a["status"]=="unknown"]
        self._resolved=set()
        self._tracking_map = dict(page_tracking_map or {})
        self.reconciled_results: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        banner = QFrame()
        banner.setStyleSheet(
            f"QFrame {{ background: {COLORS['crimson_bg']}; border: 1px solid {COLORS['crimson_border']}; border-radius: 8px; }}"
        )
        b_lay = QVBoxLayout(banner)
        b_lay.setContentsMargins(12, 10, 12, 10)
        lbl = QLabel(
            f"检测到 {len(self._batches)} 页未确认的打印结果。\n"
            "系统已自动锁定这些面单并取消默认勾选（绝不自动重打）。请核对实际出纸及设备任务，逐页确认。"
        )
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {COLORS['crimson']}; font-weight: 600; border: none; background: transparent;")
        b_lay.addWidget(lbl)
        root.addWidget(banner)

        self.table = QTableWidget(len(self._batches), 5)
        self.table.setHorizontalHeaderLabels(["批次号", "打印机", "提交时间", "涉及运单", "处理状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setColumnWidth(0, 136)
        self.table.setColumnWidth(1, 132)
        self.table.setColumnWidth(2, 136)
        self.table.setColumnWidth(4, 110)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)

        mono = get_mono_font(11)
        for row_i, b in enumerate(self._batches):
            bid = str(b.get("batch_id") or "")
            att=b["unknown_attempt"]
            pid=att["page_id"]
            tn_summary=f"第 {att['seq_in_batch']} 张  {self._tracking_map.get(pid,pid[:12])}"

            it0 = QTableWidgetItem(bid)
            it0.setFont(mono)
            it1 = QTableWidgetItem(str(b.get("printer_name") or ""))
            it2 = QTableWidgetItem(str(b.get("created_at") or ""))
            it2.setFont(mono)
            it3 = QTableWidgetItem(tn_summary)
            it4 = QTableWidgetItem("出纸待确认")
            for c_i, it in enumerate((it0, it1, it2, it3, it4)):
                self.table.setItem(row_i, c_i, it)

        if self._batches:
            self.table.selectRow(0)
        root.addWidget(self.table, stretch=1)

        btn_row = QHBoxLayout()
        self.btn_confirm_printed = QPushButton("所选页已确认出纸")
        self.btn_confirm_printed.setAutoDefault(False)
        self.btn_confirm_printed.setProperty("variant", "primary")
        self.btn_confirm_printed.clicked.connect(lambda: self.reconcile_selected("confirmed"))

        self.btn_not_printed = QPushButton("所选页未出纸")
        self.btn_not_printed.setAutoDefault(False)
        self.btn_not_printed.setProperty("variant", "warning-soft")
        self.btn_not_printed.clicked.connect(lambda: self.reconcile_selected("not_printed"))

        self.btn_close = QPushButton("稍后处理 / 关闭")
        self.btn_close.setAutoDefault(False)
        self.btn_close.clicked.connect(self.accept)

        btn_row.addWidget(self.btn_confirm_printed)
        btn_row.addWidget(self.btn_not_printed)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        root.addLayout(btn_row)

    def reconcile_batch_at(self, row_index: int, resolution: str) -> dict[str, Any] | None:
        if not (0 <= row_index < len(self._batches)):
            return None
        bid = str(self._batches[row_index].get("batch_id") or "")
        if not bid:
            return None
        if row_index in self._resolved:
            return None
        aid=self._batches[row_index]["unknown_attempt"]["attempt_id"]
        updated=self._history_db.reconcile_batch(bid,resolution,attempt_ids=[aid])
        self._resolved.add(row_index)
        self.reconciled_results.append(updated)
        label = "已确认出纸" if resolution == "confirmed" else "未出纸 · 可重打"
        item = self.table.item(row_index, 4)
        if item is not None:
            item.setText(label)
        self.batch_reconciled.emit(bid, resolution)
        return updated

    def reconcile_selected(self, resolution: str) -> dict[str, Any] | None:
        row = self.table.currentRow()
        if row < 0 and self._batches:
            row = 0
        return self.reconcile_batch_at(row, resolution)


# ---------------------------------------------------------------------------
# 3. ManualOverrideDialog — 人工核正持久化
# ---------------------------------------------------------------------------
class ManualOverrideDialog(QDialog):
    """人工核正面单核心业务字段弹窗（保存立即写回 SQLite 并重算重复与待核状态）。"""

    def __init__(
        self,
        record: WaybillRecord,
        *,
        history_db: HistoryDB | None = None,
        existing_records: Sequence[WaybillRecord] = (),
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("人工核正面单信息")
        height = min(420, self.screen().availableGeometry().height() - 52)
        self.resize(520, height)
        self.setModal(True)

        self._record = record
        self._history_db = history_db
        self._existing_records = list(existing_records)
        self._initial_row = history_db.get_page(record.page_id) if history_db else None
        self.updated_record: WaybillRecord | None = None

        root = QVBoxLayout(self)
        margin_y = 8 if height < 420 else 16
        root.setContentsMargins(16, margin_y, 16, margin_y)
        root.setSpacing(6 if height < 420 else 10)

        lbl_id = QLabel(f"页身份：{ensure_record_page_id(record)}  ·  {record.source_file} P{record.page_index}")
        lbl_id.setProperty("mono", "true")
        lbl_id.setStyleSheet(f"color: {COLORS['ink_muted']}; font-size: 11px;")
        root.addWidget(lbl_id)

        form = QFormLayout()
        form.setSpacing(8)

        self.cb_carrier = QComboBox()
        self.cb_carrier.setEditable(True)
        carriers = ["顺丰", "圆通", "中通", "韵达", "申通", "极兔", "京东", "邮政", "德邦", "菜鸟", "待确认"]
        self.cb_carrier.addItems(carriers)
        self.cb_carrier.setCurrentText(record.carrier or "")
        form.addRow("快递公司：", self.cb_carrier)

        self.edt_tracking = QLineEdit(record.tracking_no or "")
        self.edt_tracking.setFont(get_mono_font(12))
        self.edt_tracking.setPlaceholderText("输入完整真实运单号（10~22位）")
        form.addRow("运单号：", self.edt_tracking)

        self.edt_three_seg = QLineEdit(record.three_seg_code or "")
        self.edt_three_seg.setFont(get_mono_font(12))
        self.edt_three_seg.setPlaceholderText("例如 200-A01-05")
        form.addRow("三段码：", self.edt_three_seg)

        region_row = QHBoxLayout()
        self.edt_province = QLineEdit(record.province or "")
        self.edt_province.setPlaceholderText("省份")
        self.edt_city = QLineEdit(record.city or "")
        self.edt_city.setPlaceholderText("城市")
        region_row.addWidget(self.edt_province)
        region_row.addWidget(self.edt_city)
        form.addRow("省 / 市：", region_row)

        initial = redact_free_text(record.product_info or "")
        if record.quantity_issue:
            from ..quantity_audit import editable
            initial = editable(record.items)
            lbl_id.setText("旧单数量待核 · 请按原件逐行核正。无法确定时，清空商品框后只打印面单。")
        self.edt_product = QPlainTextEdit(initial)
        self._initial_product = self.edt_product.toPlainText()
        self.edt_product.setFixedHeight(84)
        self.edt_product.setPlaceholderText("输入商品名称、SKU、规格与数量（支持多款用分号或换行分隔）")
        form.addRow("商品明细：", self.edt_product)

        self.edt_order_remark = QLineEdit(redact_free_text(record.order_remark or ""))
        self.edt_order_remark.setPlaceholderText("买家留言或卖家备注")
        form.addRow("订单备注：", self.edt_order_remark)

        root.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("已核对整单，保存" if record.quantity_issue else "保存核正并重算校验")
        self.btn_save.setProperty("variant", "primary")
        self.btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self.btn_save)
        root.addLayout(btn_row)

    def _on_save(self) -> None:
        overrides = {
            "carrier": self.cb_carrier.currentText().strip(),
            "tracking_no": self.edt_tracking.text().strip(),
            "three_seg_code": self.edt_three_seg.text().strip(),
            "province": self.edt_province.text().strip(),
            "city": self.edt_city.text().strip(),
            "product_info": self.edt_product.toPlainText(),
            "order_remark": self.edt_order_remark.text().strip(),
        }
        from contextlib import nullcontext
        # 只保存实际改动，避免拿脱敏后的展示文本覆盖原始 SKU 或人工清空。
        if self._record.quantity_issue:
            from .queue_side import confirm_action
            if not overrides["product_info"]:
                prompt = "商品将明确留空，不计商品数量。保留原件，稍后可从发货簿补录。"
            else:
                prompt = "请逐行核对原件、商品规格、数量、单位及合计。保存后将按这些明细统计。"
            if not confirm_action(self, "核正旧单", prompt, "确认核正"):
                return
        elif overrides["product_info"].strip() == self._initial_product.strip():
            del overrides["product_info"]
        if overrides["order_remark"] == redact_free_text(self._record.order_remark or "").strip():
            del overrides["order_remark"]
        try:
            from ..reader import REPROCESS_CONFLICT, confirmed_fields
            if (self._record.product_issue==REPROCESS_CONFLICT and "product_info" not in overrides
                    and all(getattr(self._record,k)==v for k,v in overrides.items())):
                overrides.update(confirmed_fields(self._record,records=self._existing_records))
            with self._history_db.batch_transaction() if self._history_db else nullcontext():
                if self._initial_row:
                    row = self._history_db.get_page(self._record.page_id)
                    if not row or row["field_version"] != self._initial_row["field_version"]:
                        raise ValueError("页面已更新，请重新核对")
                self.updated_record = apply_manual_override(
                    self._record, overrides, history_db=self._history_db,
                    existing_records=self._existing_records, preserve_selection=True, require_quantity=True)
        except ValueError as exc:
            QMessageBox.warning(self, "已保留原值", str(exc))
            return
        self.accept()


# ---------------------------------------------------------------------------
# 4. DeploymentWizardDialog — 3 步首次部署向导（只读体检，不自动改 Spooler）
# ---------------------------------------------------------------------------
class DeploymentWizardDialog(QDialog):
    """3 步首次部署引导向导（1. 环境体检 → 2. 一键部署虚拟打印机 → 3. 就绪进入工作台）。"""

    install_requested = Signal()

    def __init__(
        self,
        expected_spool_dir: Path,
        initial_status: VirtualPrinterStatus | None = None,
        *,
        on_install_clicked: Callable[[], str | None] | None = None,
        tcp_host: str = DEFAULT_TCP_HOST,
        tcp_port: int = DEFAULT_TCP_PORT,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("顺单聚合打印台 — 首次部署引导")
        self.resize(640, 430)
        self.setModal(True)

        self._expected_spool_dir = Path(expected_spool_dir).resolve()
        self._tcp_host = tcp_host
        self._tcp_port = int(tcp_port)
        self._on_install_cb = on_install_clicked
        self._deploying = False
        self._install_error = ""
        self._status = initial_status

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)

        # 步骤指示栏
        step_bar = QHBoxLayout()
        step_bar.setSpacing(8)
        self._step_labels: list[QLabel] = []
        for idx, text in enumerate(("1. 环境体检", "2. 一键部署虚拟打印机", "3. 就绪进入工作台"), start=1):
            lbl = QLabel(text)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setFixedHeight(30)
            self._step_labels.append(lbl)
            step_bar.addWidget(lbl, stretch=1)
        root.addLayout(step_bar)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, stretch=1)

        # Step 1: 环境体检（纯只读 · 4 条状态胶囊检测项卡片）
        p1 = QFrame()
        p1.setProperty("card", "true")
        p1_lay = QVBoxLayout(p1)
        p1_lay.setContentsMargins(14, 14, 14, 14)
        p1_lay.setSpacing(8)
        lbl_p1_t = QLabel("环境体检（只读检测，绝不擅自修改系统设置）")
        lbl_p1_t.setProperty("role", "section-title")
        lbl_p1_t.setStyleSheet("border: none; background: transparent;")
        p1_lay.addWidget(lbl_p1_t)

        row_q, self.lbl_check_queue, self._badge_check_queue = self._make_check_item_card(
            f"虚拟打印机队列（{VIRTUAL_PRINTER_NAME}）",
            "正在检测本机虚拟打印队列状态…",
            "检测中",
            COLORS["slate"],
            COLORS["slate_bg"],
            COLORS["slate_border"],
        )
        row_d, self.lbl_check_driver, _ = self._make_check_item_card(
            "所需 Windows 兼容驱动",
            VIRTUAL_DRIVER_NAME,
            "按需检测",
            COLORS["emerald"],
            COLORS["emerald_bg"],
            COLORS["emerald_border"],
            mono_detail=True,
        )
        row_s, self.lbl_check_spool, _ = self._make_check_item_card(
            "本地 TCP 拦截收单通道",
            f"{self._tcp_host}:{self._tcp_port} 本地 TCP 拦截通道（RAW · 端口 {make_tcp_port_name(self._tcp_port)}）",
            "本机回环",
            COLORS["primary"],
            COLORS["primary_soft"],
            COLORS["primary_border"],
            mono_detail=True,
        )
        row_p, _, _ = self._make_check_item_card(
            "系统默认打印机安全保护",
            "部署与卸载全程绝不篡改您现有的系统默认打印机与物理热敏驱动",
            "保留默认",
            COLORS["emerald"],
            COLORS["emerald_bg"],
            COLORS["emerald_border"],
        )

        self.lbl_mismatch_alert = QLabel("")
        self.lbl_mismatch_alert.setWordWrap(True)
        self.lbl_mismatch_alert.setStyleSheet(
            f"background: {COLORS['amber_bg']}; color: {COLORS['amber']};"
            f"border: 1px solid {COLORS['amber_border']}; border-radius: 6px; padding: 7px 10px; font-size: 11px; font-weight: 600;"
        )
        self.lbl_mismatch_alert.hide()

        p1_lay.addWidget(row_q)
        p1_lay.addWidget(row_d)
        p1_lay.addWidget(row_s)
        p1_lay.addWidget(row_p)
        p1_lay.addWidget(self.lbl_mismatch_alert)
        p1_lay.addStretch(1)
        self.stack.addWidget(p1)

        # Step 2: 一键部署
        p2 = QFrame()
        p2.setProperty("card", "true")
        p2_lay = QVBoxLayout(p2)
        p2_lay.setContentsMargins(16, 16, 16, 16)
        p2_lay.setSpacing(10)
        lbl_p2_t = QLabel("一键部署虚拟打印网关")
        lbl_p2_t.setProperty("role", "section-title")
        p2_lay.addWidget(lbl_p2_t)

        lbl_p2_desc = QLabel(
            f"点击下方按钮将通过 Windows 管理员授权创建或平滑升级虚拟打印机「{VIRTUAL_PRINTER_NAME}」：\n"
            f"绑定本机回环 Standard TCP/IP Port（{make_tcp_port_name(self._tcp_port)} -> {self._tcp_host}:{self._tcp_port} RAW，关闭 SNMP 与双向探针），"
            "仅使用系统内置的兼容驱动。原队列有作业时请先核对。"
        )
        lbl_p2_desc.setWordWrap(True)
        lbl_p2_desc.setStyleSheet(f"color: {COLORS['ink_secondary']};")
        p2_lay.addWidget(lbl_p2_desc)

        self.btn_run_install = QPushButton("一键安装 / 修复虚拟打印机（需管理员授权）")
        self.btn_run_install.setProperty("variant", "primary")
        self.btn_run_install.setFixedHeight(36)
        self.btn_run_install.clicked.connect(self._on_install_pressed)
        p2_lay.addWidget(self.btn_run_install)

        self.lbl_install_feedback = QLabel("")
        self.lbl_install_feedback.setWordWrap(True)
        self.lbl_install_feedback.setStyleSheet(f"color: {COLORS['ink_secondary']};")
        p2_lay.addWidget(self.lbl_install_feedback)
        p2_lay.addStretch(1)
        self.stack.addWidget(p2)

        # Step 3: 就绪
        p3 = QFrame()
        p3.setProperty("card", "true")
        p3_lay = QVBoxLayout(p3)
        p3_lay.setContentsMargins(16, 20, 16, 16)
        p3_lay.setSpacing(10)
        lbl_p3_t = QLabel("虚拟打印网关已就绪")
        lbl_p3_t.setStyleSheet(f"font-size: 16px; font-weight: 700; color: {COLORS['emerald']};")
        lbl_p3_desc = QLabel(
            f"现在可以在 ERP、电商打单软件或浏览器中直接选择打印机「{VIRTUAL_PRINTER_NAME}」打印面单，\n"
            "收到的面单会加密保存在本机，只有您发起打印才会出纸。"
        )
        lbl_p3_desc.setWordWrap(True)
        lbl_p3_desc.setStyleSheet(f"color: {COLORS['ink_secondary']};")
        p3_lay.addWidget(lbl_p3_t)
        p3_lay.addWidget(lbl_p3_desc)
        p3_lay.addStretch(1)
        self.stack.addWidget(p3)

        # 底部导航栏（含清晰浅描边次级跳过逃生门）
        foot = QHBoxLayout()
        self.btn_skip = QPushButton("跳过，先进入工作台")
        self.btn_skip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_skip.setStyleSheet(
            f"QPushButton {{ background: {COLORS['surface']}; color: {COLORS['ink_secondary']};"
            f"border: 1px solid {COLORS['border_strong']}; border-radius: 6px; padding: 5px 12px; }}"
            f"QPushButton:hover {{ background: {COLORS['surface_alt']}; color: {COLORS['ink_primary']}; }}"
        )
        self.btn_skip.clicked.connect(self.reject)

        self.btn_prev = QPushButton("上一步")
        self.btn_prev.clicked.connect(self._go_prev)
        self.btn_next = QPushButton("下一步")
        self.btn_next.setProperty("variant", "primary")
        self.btn_next.clicked.connect(self._go_next)

        foot.addWidget(self.btn_skip)
        foot.addStretch(1)
        foot.addWidget(self.btn_prev)
        foot.addWidget(self.btn_next)
        root.addLayout(foot)

        self.set_step(0)
        if initial_status is not None:
            self.apply_status(initial_status)

    @staticmethod
    def _make_check_item_card(
        title: str,
        detail: str,
        badge_text: str,
        fg: str,
        bg: str,
        border: str,
        *,
        mono_detail: bool = False,
    ) -> tuple[QFrame, QLabel, QLabel]:
        card = QFrame()
        card.setObjectName("WizardCheckCard")
        card.setStyleSheet(
            f"QFrame#WizardCheckCard {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        lay = QHBoxLayout(card)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(10)

        txt_col = QVBoxLayout()
        txt_col.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {COLORS['ink_primary']}; border: none; background: transparent;")
        lbl_d = QLabel(detail)
        lbl_d.setWordWrap(True)
        if mono_detail:
            lbl_d.setStyleSheet(
                f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
            )
        else:
            lbl_d.setStyleSheet(f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;")
        txt_col.addWidget(lbl_t)
        txt_col.addWidget(lbl_d)

        badge = QLabel(badge_text)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedHeight(22)
        badge.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {fg}; background: {bg};"
            f"border: 1px solid {border}; border-radius: 11px; padding: 0px 9px;"
        )

        lay.addLayout(txt_col, stretch=1)
        lay.addWidget(badge, alignment=Qt.AlignmentFlag.AlignVCenter)
        return card, lbl_d, badge

    def _set_queue_badge(self, text: str, fg: str, bg: str, border: str) -> None:
        self._badge_check_queue.setText(text)
        self._badge_check_queue.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {fg}; background: {bg};"
            f"border: 1px solid {border}; border-radius: 11px; padding: 0px 9px;"
        )

    def _refresh_deployment(self) -> None:
        status = self._status
        ready = bool(status and status.is_tcp_ready and status.listener_alive is True)
        allowed = bool(status and status.can_configure)
        self.btn_run_install.setEnabled(allowed and not self._deploying)
        if self._deploying:
            message = "正在配置虚拟打印机…"
        elif status is None:
            message = "正在检测接收端口和虚拟打印机，尚未开始安装。"
        elif not status.listener_alive:
            message = status.listener_error or "本机接收服务未就绪，暂不安装。"
        elif not ready and not allowed:
            message = status.detail or "等待本机接收状态确认。"
        else:
            message = self._install_error
        self.lbl_install_feedback.setText(message)
        if self.stack.currentIndex() == 0:
            self.btn_next.setText("已就绪，进入工作台" if ready else "前往部署 →")

    def apply_status(self, status: VirtualPrinterStatus) -> None:
        self._status = status
        ready = status.is_tcp_ready and status.listener_alive is True
        if ready:
            self._install_error = ""
        page = self.stack.currentIndex()
        if page == 1 and ready and not self._deploying:
            self.set_step(2)
        elif page == 2 and not ready:
            self.set_step(1)
        self._refresh_deployment()
        host = status.tcp_host or self._tcp_host
        port = status.tcp_port or self._tcp_port
        self.lbl_check_spool.setText(
            f"{host}:{port} 本地 TCP 拦截通道（RAW · 端口 {make_tcp_port_name(port)}）"
        )

        if status.state == "queue_error":
            self.lbl_check_queue.setText(status.detail)
            self._set_queue_badge("队列异常", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_mismatch_alert.hide()
        elif status.state in ("checking", "listener_error"):
            self.lbl_check_queue.setText(status.detail or "等待接收端口验证。")
            if status.state == "listener_error":
                self._set_queue_badge("监听异常", COLORS["crimson"], COLORS["crimson_bg"], COLORS["crimson_border"])
            else:
                self._set_queue_badge("正在验证", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_mismatch_alert.setText("请先确认本机接收状态，无需反复安装。")
            self.lbl_mismatch_alert.show()
        elif not status.installed or status.state == "not_installed":
            self.lbl_check_queue.setText(status.detail or "尚未创建虚拟打印队列，可在下一步一键部署")
            self._set_queue_badge("未安装", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_mismatch_alert.hide()
        elif status.state == "legacy_nul":
            self.lbl_check_queue.setText(
                status.detail or f"当前使用旧版 NUL 通道，建议升级至 {host}:{port} 本地 TCP 拦截通道"
            )
            self._set_queue_badge("旧版 NUL", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_mismatch_alert.setText(
                f"检测到旧版 NUL 虚拟队列：进入下一步一键平滑升级至 {host}:{port} 本地 TCP 拦截通道，彻底免疫外部程序清空保留作业并支持离线保单。"
            )
            self.lbl_mismatch_alert.show()
        elif ready:
            self.lbl_check_queue.setText(status.detail or f"本地 TCP 拦截通道（{host}:{port}）运行正常")
            self._set_queue_badge("在线 · TCP 就绪", COLORS["emerald"], COLORS["emerald_bg"], COLORS["emerald_border"])
            self.lbl_mismatch_alert.hide()
        else:
            self.lbl_check_queue.setText(status.detail)
            self._set_queue_badge("待修复", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_mismatch_alert.setText("可在下一步修复虚拟打印机。" if status.can_configure
                                            else "请先检查打印队列和服务，暂不安装。")
            self.lbl_mismatch_alert.show()

    def notify_install_result(self, ok: bool, message: str) -> None:
        self._deploying = False
        self._install_error = "" if ok else f"部署未完成：{message}"
        self._refresh_deployment()
        if ok:
            self._status = None
            self.btn_run_install.setEnabled(False)
            self.lbl_install_feedback.setText("配置已执行，正在核对队列与本机接收状态…")

    def set_step(self, idx: int) -> None:
        idx = max(0, min(2, idx))
        self.stack.setCurrentIndex(idx)
        self.btn_next.setEnabled(idx != 1)
        for i, lbl in enumerate(self._step_labels):
            if i == idx:
                lbl.setStyleSheet(
                    f"background: {COLORS['primary_soft']}; color: {COLORS['primary']};"
                    f"border: 1px solid {COLORS['primary_border']}; border-radius: 6px; font-weight: 700;"
                )
            elif i < idx:
                lbl.setStyleSheet(
                    f"background: {COLORS['emerald_bg']}; color: {COLORS['emerald']};"
                    f"border: 1px solid {COLORS['emerald_border']}; border-radius: 6px; font-weight: 600;"
                )
            else:
                lbl.setStyleSheet(
                    f"background: {COLORS['surface_subtle']}; color: {COLORS['ink_muted']};"
                    f"border: 1px solid {COLORS['border']}; border-radius: 6px;"
                )
        self.btn_prev.setVisible(idx == 1)
        if idx == 0:
            self.btn_next.setText("前往部署 →")
        elif idx == 1:
            self.btn_next.setText("下一步")
        else:
            self.btn_next.setText("进入工作台")
        self._refresh_deployment()

    def _go_prev(self) -> None:
        self.set_step(self.stack.currentIndex() - 1)

    def _go_next(self) -> None:
        cur = self.stack.currentIndex()
        if cur == 0 and self._status and self._status.is_tcp_ready and self._status.listener_alive:
            self.accept()
        elif cur < 2:
            self.set_step(cur + 1)
        else:
            self.accept()

    def _on_install_pressed(self) -> None:
        if not self.btn_run_install.isEnabled():
            return
        self._deploying = True
        self._install_error = ""
        self._refresh_deployment()
        self.install_requested.emit()
        if self._on_install_cb is not None:
            job = self._on_install_cb()
            if job == "":
                self.notify_install_result(False, "本次未启动安装，请查看当前接收状态。")


# ---------------------------------------------------------------------------
# 5. FullPreviewDialog — 原单高清大图弹窗
# ---------------------------------------------------------------------------
class FullPreviewDialog(QDialog):
    """双击原单预览后弹出的高清大图查看器。"""

    def __init__(self, title: str, png_bytes: bytes, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"原单高清核验 — {title}")
        self.resize(620, 820)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        notice = QLabel("敏感核验视图：包含原始面单收件信息，仅供授权操作员核对。")
        notice.setStyleSheet(
            f"background: {COLORS['amber_bg']}; color: {COLORS['amber']};"
            f"border: 1px solid {COLORS['amber_border']}; border-radius: 6px; padding: 6px 10px; font-size: 11px;"
        )
        root.addWidget(notice)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pix = QPixmap()
        if pix.loadFromData(png_bytes, "PNG"):
            lbl.setPixmap(pix)
        else:
            lbl.setText("无法解码预览图像")
        scroll.setWidget(lbl)
        root.addWidget(scroll, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)


# ---------------------------------------------------------------------------
# 6. ErpImportDialog / PrintSettingsDialog / DuplicatePrintDialog（新主题精修 + 兼容）
# ---------------------------------------------------------------------------
class ErpImportDialog(QDialog):
    """ERP CSV/Excel 列映射确认弹窗。"""

    def __init__(
        self,
        file_name: str,
        headers: Sequence[str],
        sample_rows: Sequence[dict[str, str]],
        initial_mapping: ErpColumnMapping,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"导入 ERP 订单表 — {file_name}")
        self.resize(680, 440)
        self._headers = list(headers)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        tip = QLabel(
            f"已读取表格「{file_name}」（共 {len(sample_rows)} 行示例预览）。"
            "请确认列映射，点击「开始合并」后按运单号自动补全商品明细、SKU 与订单备注。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {COLORS['ink_secondary']};")
        root.addWidget(tip)

        form = QFormLayout()
        form.setSpacing(8)
        options = ["（不使用）"] + self._headers

        def _make_combo(selected_col: str) -> QComboBox:
            cb = QComboBox()
            cb.addItems(options)
            if selected_col and selected_col in self._headers:
                cb.setCurrentText(selected_col)
            return cb

        self.cb_tracking = _make_combo(initial_mapping.tracking_col)
        self.cb_product = _make_combo(initial_mapping.product_col)
        self.cb_sku = _make_combo(initial_mapping.sku_col)
        self.cb_qty = _make_combo(initial_mapping.qty_col)
        self.cb_remark = _make_combo(initial_mapping.remark_col)

        form.addRow("运单号列（必填）：", self.cb_tracking)
        form.addRow("商品名称列：", self.cb_product)
        form.addRow("SKU / 商家编码列：", self.cb_sku)
        form.addRow("数量列：", self.cb_qty)
        form.addRow("订单备注列：", self.cb_remark)
        root.addLayout(form)

        preview_cols = self._headers[:6]
        preview = QTableWidget(min(5, len(sample_rows)), len(preview_cols))
        preview.setHorizontalHeaderLabels(preview_cols)
        preview.verticalHeader().setVisible(False)
        preview.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for r_i, row in enumerate(sample_rows[:5]):
            for c_i, col in enumerate(preview_cols):
                preview.setItem(r_i, c_i, QTableWidgetItem(redact_free_text(row.get(col, ""))))
        root.addWidget(preview, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("开始按运单号合并")
        btn_ok.setProperty("variant", "primary")
        btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        root.addLayout(btn_row)

    def get_mapping(self) -> ErpColumnMapping:
        def _val(cb: QComboBox) -> str:
            t = cb.currentText()
            return "" if t == "（不使用）" else t

        return ErpColumnMapping(
            tracking_col=_val(self.cb_tracking),
            product_col=_val(self.cb_product),
            sku_col=_val(self.cb_sku),
            qty_col=_val(self.cb_qty),
            remark_col=_val(self.cb_remark),
        )


class DuplicatePrintDialog(QDialog):
    """兼容旧入口的重复运单拦截弹窗（新视觉主题）。"""

    ACTION_CANCEL = 0
    ACTION_SKIP = 1
    ACTION_REPRINT = 2

    def __init__(
        self,
        duplicate_items: Sequence[tuple[WaybillRecord, str]],
        total_selected: int,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.choice = self.ACTION_CANCEL
        self.setWindowTitle("警告：检测到重复或已打印运单")
        self.resize(680, 420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        non_dup_count = max(0, total_selected - len(duplicate_items))
        header = QLabel(
            f"本次勾选的 {total_selected} 单中，发现 {len(duplicate_items)} 单存在重复或历史已打印记录！\n"
            f"请明确选择「跳过重复（仅打印其余 {non_dup_count} 单）」或「仍然打印（补打并记录日志）」。"
        )
        header.setWordWrap(True)
        header.setStyleSheet(
            f"background: {COLORS['crimson_bg']}; color: {COLORS['crimson']};"
            f"border: 1px solid {COLORS['crimson_border']}; border-radius: 6px; padding: 10px; font-weight: 600;"
        )
        layout.addWidget(header)

        tbl = QTableWidget(len(duplicate_items), 4)
        tbl.setHorizontalHeaderLabels(["行号", "快递公司", "运单号", "重复/历史详情"])
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tbl.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        tbl.setColumnWidth(0, 56)
        tbl.setColumnWidth(1, 84)
        tbl.setColumnWidth(2, 170)

        for row, (rec, reason) in enumerate(duplicate_items):
            tbl.setItem(row, 0, QTableWidgetItem(str(rec.seq)))
            tbl.setItem(row, 1, QTableWidgetItem(rec.carrier))
            tbl.setItem(row, 2, QTableWidgetItem(rec.tracking_no))
            tbl.setItem(row, 3, QTableWidgetItem(redact_free_text(reason)))
        layout.addWidget(tbl, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        btn_skip = QPushButton(f"跳过重复（打印 {non_dup_count} 单）")
        btn_skip.setProperty("variant", "primary")
        btn_skip.setEnabled(non_dup_count > 0)
        btn_skip.clicked.connect(self._on_skip)
        btn_row.addWidget(btn_skip)

        btn_reprint = QPushButton("仍然打印（补打）")
        btn_reprint.setProperty("variant", "danger")
        btn_reprint.clicked.connect(self._on_reprint)
        btn_row.addWidget(btn_reprint)

        btn_cancel = QPushButton("取消打印")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        layout.addLayout(btn_row)

    def _on_skip(self) -> None:
        self.choice = self.ACTION_SKIP
        self.accept()

    def _on_reprint(self) -> None:
        self.choice = self.ACTION_REPRINT
        self.accept()


class PrintSettingsDialog(QDialog):
    """打印机参数快捷设置弹窗（兼容 app.py --open-print-settings 验收入口）。"""

    def __init__(
        self,
        printer_name: str,
        settings: PrinterPrintSettings,
        *,
        ocr_enabled: bool = True,
        on_test_calibration: Callable[[PrinterPrintSettings], None] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.printer_name = printer_name or "默认热敏打印机"
        self._on_test_calibration = on_test_calibration
        self.setWindowTitle(f"打印设置 — {self.printer_name}")
        self.resize(520, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        grp_paper = QGroupBox("纸张与缩放")
        form_paper = QFormLayout(grp_paper)
        self.cb_paper = QComboBox()
        for key, label, _, _ in PAPER_PRESETS:
            self.cb_paper.addItem(label, key)
        idx_p = self.cb_paper.findData(settings.paper_preset)
        if idx_p >= 0:
            self.cb_paper.setCurrentIndex(idx_p)

        size_row = QHBoxLayout()
        self.sp_width = QDoubleSpinBox()
        self.sp_width.setRange(20.0, 300.0)
        self.sp_width.setDecimals(1)
        self.sp_width.setSuffix(" mm")
        self.sp_width.setValue(settings.width_mm)
        self.sp_height = QDoubleSpinBox()
        self.sp_height.setRange(20.0, 400.0)
        self.sp_height.setDecimals(1)
        self.sp_height.setSuffix(" mm")
        self.sp_height.setValue(settings.height_mm)
        size_row.addWidget(QLabel("宽"))
        size_row.addWidget(self.sp_width)
        size_row.addWidget(QLabel("高"))
        size_row.addWidget(self.sp_height)

        self.cb_orient = QComboBox()
        self.cb_orient.addItem("纵向 (Portrait)", "portrait")
        self.cb_orient.addItem("横向 (Landscape)", "landscape")
        self.cb_orient.setCurrentIndex(1 if settings.orientation == "landscape" else 0)

        self.cb_scale = QComboBox()
        self.cb_scale.addItem("按原尺寸打印", "actual")
        self.cb_scale.addItem("自适应缩放至纸张", "fit")
        self.cb_scale.setCurrentIndex(1 if settings.scale_mode == "fit" else 0)

        form_paper.addRow("面单纸张：", self.cb_paper)
        form_paper.addRow("自定义尺寸：", size_row)
        form_paper.addRow("打印方向：", self.cb_orient)
        form_paper.addRow("缩放策略：", self.cb_scale)
        root.addWidget(grp_paper)

        grp_adj = QGroupBox("偏移微调与输出通道")
        form_adj = QFormLayout(grp_adj)
        off_row = QHBoxLayout()
        self.sp_off_x = QDoubleSpinBox()
        self.sp_off_x.setRange(-30.0, 30.0)
        self.sp_off_x.setSingleStep(0.5)
        self.sp_off_x.setSuffix(" mm")
        self.sp_off_x.setValue(settings.offset_x_mm)
        self.sp_off_y = QDoubleSpinBox()
        self.sp_off_y.setRange(-30.0, 30.0)
        self.sp_off_y.setSingleStep(0.5)
        self.sp_off_y.setSuffix(" mm")
        self.sp_off_y.setValue(settings.offset_y_mm)
        off_row.addWidget(QLabel("水平 X"))
        off_row.addWidget(self.sp_off_x)
        off_row.addWidget(QLabel("垂直 Y"))
        off_row.addWidget(self.sp_off_y)

        self.sp_copies = QSpinBox()
        self.sp_copies.setRange(1, 99)
        self.sp_copies.setValue(settings.copies)

        self.chk_gdi = QCheckBox("启用 GDI 兼容模式（老旧热敏驱动防偏位/白纸）")
        self.chk_gdi.setChecked(settings.compat_gdi)
        self.cb_dpi = QComboBox()
        self.cb_dpi.addItem("203 DPI（常见热敏）", 203)
        self.cb_dpi.addItem("300 DPI（高清热敏）", 300)
        self.cb_dpi.setCurrentIndex(1 if settings.dpi >= 260 else 0)

        ocr_st = get_ocr_status(refresh=False, check_winrt=False)
        ocr_tag = ocr_st.engine_label if ocr_st.available else "未安装，自动走矢量与条码"
        self.chk_ocr = QCheckBox(
            f"纯图/混合面单启用高速 ROI OCR（{ocr_tag}）"
        )
        self.chk_ocr.setChecked(ocr_enabled)

        form_adj.addRow("偏移微调：", off_row)
        form_adj.addRow("打印份数：", self.sp_copies)
        form_adj.addRow("", self.chk_gdi)
        form_adj.addRow("GDI DPI：", self.cb_dpi)
        form_adj.addRow("", self.chk_ocr)
        root.addWidget(grp_adj)

        self.cb_paper.currentIndexChanged.connect(self._on_paper_changed)
        self._on_paper_changed()

        btn_row = QHBoxLayout()
        btn_cal = QPushButton("打印 10mm 校准页")
        btn_cal.clicked.connect(self._on_cal_clicked)
        btn_row.addWidget(btn_cal)
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("保存设置")
        btn_save.setProperty("variant", "primary")
        btn_save.clicked.connect(self.accept)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_save)
        root.addLayout(btn_row)

    def _on_paper_changed(self) -> None:
        key = self.cb_paper.currentData()
        is_custom = key == "custom"
        self.sp_width.setEnabled(is_custom)
        self.sp_height.setEnabled(is_custom)
        if key in PAPER_PRESET_MAP and key not in ("original", "custom"):
            _, w, h = PAPER_PRESET_MAP[key]
            self.sp_width.setValue(w)
            self.sp_height.setValue(h)

    def get_settings(self) -> PrinterPrintSettings:
        return PrinterPrintSettings(
            paper_preset=str(self.cb_paper.currentData() or "original"),
            width_mm=float(self.sp_width.value()),
            height_mm=float(self.sp_height.value()),
            orientation=str(self.cb_orient.currentData() or "portrait"),
            scale_mode=str(self.cb_scale.currentData() or "actual"),
            offset_x_mm=float(self.sp_off_x.value()),
            offset_y_mm=float(self.sp_off_y.value()),
            copies=int(self.sp_copies.value()),
            compat_gdi=self.chk_gdi.isChecked(),
            dpi=int(self.cb_dpi.currentData() or 203),
        )

    def get_ocr_enabled(self) -> bool:
        return self.chk_ocr.isChecked()

    def _on_cal_clicked(self) -> None:
        if self._on_test_calibration is not None:
            self._on_test_calibration(self.get_settings())


# ---------------------------------------------------------------------------
# 9. PrintVerificationDialog — 渲染与打印核验后弹窗询问「是否移动至完成任务」
# ---------------------------------------------------------------------------
class PrintVerificationDialog(QDialog):
    """渲染与打印核验完成（或异常）后的引导确认弹窗。

    核验通过：提供「移动至完成任务」（推荐）/「暂留在工作台」/「本批次打印出错？（回退 / 重打）」。
    核验失败：明确说明失败原因，不诱导归档，直达「这次打印不算」回退或「重新打印本批次」。
    """

    def __init__(
        self,
        *,
        batch_id: str,
        printer_name: str,
        page_count: int,
        verified_ok: bool,
        verify_detail: str = "",
        channel: str = "",
        spool_job_ids: Sequence[int] = (),
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("渲染与打印核验结果" if verified_ok else "打印核验异常预警")
        self.resize(560, 320 if verified_ok else 310)
        self.setModal(True)

        self.batch_id = str(batch_id or "")
        self.printer_name = str(printer_name or "")
        self.page_count = int(page_count or 0)
        self.verified_ok = bool(verified_ok)
        self.action_choice: str = "keep" if verified_ok else "close"

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # 顶部状态横幅
        banner = QFrame()
        if verified_ok:
            b_bg, b_bd, b_fg = COLORS["emerald_bg"], COLORS["emerald_border"], COLORS["emerald"]
            badge_txt = "渲染与打印核验完成"
            headline = (
                f"本批次共 {self.page_count} 单已完成渲染与打印核验（打印机：{self.printer_name or '未知'}），"
                "请到发货簿核对本次记录。归档不代表实际出纸或发货。"
            )
        else:
            b_bg, b_bd, b_fg = COLORS["crimson_bg"], COLORS["crimson_border"], COLORS["crimson"]
            badge_txt = "渲染 / 打印核验异常"
            headline = (
                f"本批次（共 {self.page_count} 单 · 打印机：{self.printer_name or '未知'}）"
                "渲染或出纸核验未通过，暂不归档至完成任务。"
            )

        banner.setStyleSheet(
            f"QFrame {{ background: {b_bg}; border: 1px solid {b_bd}; border-radius: 8px; }}"
        )
        b_lay = QVBoxLayout(banner)
        b_lay.setContentsMargins(14, 12, 14, 12)
        b_lay.setSpacing(6)

        pill_row = QHBoxLayout()
        lbl_badge = QLabel(badge_txt)
        lbl_badge.setStyleSheet(
            f"font-size: 11px; font-weight: 700; color: {b_fg}; background: {COLORS['surface']};"
            f"border: 1px solid {b_bd}; border-radius: 10px; padding: 2px 10px;"
        )
        lbl_bid = QLabel(f"批次号：{self.batch_id or '—'}")
        lbl_bid.setFont(get_mono_font(11))
        lbl_bid.setStyleSheet(f"color: {COLORS['ink_secondary']}; border: none; background: transparent;")
        pill_row.addWidget(lbl_badge)
        pill_row.addStretch(1)
        pill_row.addWidget(lbl_bid)
        b_lay.addLayout(pill_row)

        self.lbl_headline = QLabel(headline)
        self.lbl_headline.setWordWrap(True)
        self.lbl_headline.setStyleSheet(
            f"font-size: 13px; font-weight: 700; color: {COLORS['ink_primary']}; border: none; background: transparent;"
        )
        b_lay.addWidget(self.lbl_headline)
        root.addWidget(banner)

        # 核验详情摘要卡
        detail_card = QFrame()
        detail_card.setProperty("card", "true")
        d_lay = QFormLayout(detail_card)
        d_lay.setContentsMargins(14, 10, 14, 10)
        d_lay.setSpacing(6)
        d_lay.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        def _val_lbl(txt: str, *, mono: bool = False, color: str = COLORS["ink_primary"]) -> QLabel:
            lb = QLabel(txt)
            lb.setWordWrap(True)
            if mono:
                lb.setFont(get_mono_font(11))
            lb.setStyleSheet(f"color: {color}; border: none; background: transparent;")
            return lb

        job_str = ", ".join(f"#{j}" for j in spool_job_ids) if spool_job_ids else "—"
        ch_str = (channel or "XPS").upper()
        d_lay.addRow("目标打印机：", _val_lbl(self.printer_name or "—"))
        d_lay.addRow("打印通道 / 作业：", _val_lbl(f"{ch_str}  ·  Spooler 作业 {job_str}", mono=True))
        d_lay.addRow(
            "核验结论：" if verified_ok else "失败原因：",
            _val_lbl(
                redact_free_text(verify_detail) or ("渲染与打印提交核验通过" if verified_ok else "打印过程发生异常"),
                color=COLORS["emerald"] if verified_ok else COLORS["crimson"],
            ),
        )
        root.addWidget(detail_card)

        root.addStretch(1)

        # 底部操作按钮
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        if verified_ok:
            self.btn_misprint = QPushButton("本批次打印出错？（回退 / 重打）")
            self.btn_misprint.setProperty("variant", "warning-soft")
            self.btn_misprint.setFixedHeight(32)
            self.btn_misprint.clicked.connect(lambda: self._choose("misprint"))

            self.btn_keep = QPushButton("保留在工作台")
            self.btn_keep.setFixedHeight(32)
            self.btn_keep.clicked.connect(lambda: self._choose("keep"))

            self.btn_archive = QPushButton("归档并移出")
            self.btn_archive.setProperty("variant", "primary")
            self.btn_archive.setFixedHeight(32)
            self.btn_archive.setDefault(True)
            self.btn_archive.clicked.connect(lambda: self._choose("archive"))

            btn_row.addWidget(self.btn_misprint)
            btn_row.addStretch(1)
            btn_row.addWidget(self.btn_keep)
            btn_row.addWidget(self.btn_archive)
        else:
            self.btn_close = QPushButton("稍后处理")
            self.btn_close.setFixedHeight(32)
            self.btn_close.clicked.connect(self.reject)

            self.btn_revert = QPushButton("撤回并核实出纸")
            self.btn_revert.setProperty("variant", "warning-soft")
            self.btn_revert.setFixedHeight(32)
            self.btn_revert.clicked.connect(lambda: self._choose("revert"))

            self.btn_reprint = QPushButton("重新打印本批次…")
            self.btn_reprint.setProperty("variant", "primary")
            self.btn_reprint.setFixedHeight(32)
            self.btn_reprint.clicked.connect(lambda: self._choose("reprint"))

            btn_row.addWidget(self.btn_close)
            btn_row.addStretch(1)
            btn_row.addWidget(self.btn_revert)
            btn_row.addWidget(self.btn_reprint)
        root.addLayout(btn_row)

    def _choose(self, choice: str) -> None:
        self.action_choice = choice
        self.accept()


# ---------------------------------------------------------------------------
# 10. MisprintRecoveryDialog — 错打批次双选项应急恢复弹窗
# ---------------------------------------------------------------------------
class MisprintRecoveryDialog(QDialog):
    """机器打印一半不想要了 / 错打批次双选项应急恢复弹窗。

    提供两个核心选项：
    - revert: 「这次打印不算」（已送出或可能送出的首打须人工核实）
    - reprint: 「重新打印本批次」（进入选机 + 打字确认重打弹窗）
    """

    def __init__(
        self,
        batch: dict[str, Any],
        *,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("错打批次应急处理 — 选择恢复方式")
        self.resize(620, 410)
        self.setModal(True)

        self.batch = dict(batch or {})
        self.batch_id = str(self.batch.get("batch_id") or "")
        self.choice: str = ""  # "revert" | "reprint"

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # 批次信息头卡
        info_card = QFrame()
        info_card.setProperty("card", "true")
        info_lay = QVBoxLayout(info_card)
        info_lay.setContentsMargins(14, 10, 14, 10)
        info_lay.setSpacing(6)

        top_r = QHBoxLayout()
        lbl_t = QLabel(f"打印批次：{self.batch_id}")
        lbl_t.setFont(get_mono_font(12, bold=True))
        lbl_t.setStyleSheet(f"color: {COLORS['ink_primary']}; border: none;")

        raw_st = str(self.batch.get("verify_status") or self.batch.get("status") or "submitted")
        st_style = get_status_style(raw_st)
        lbl_st = QLabel(st_style.label)
        lbl_st.setStyleSheet(
            f"font-size: 11px; font-weight: 700; color: {st_style.fg}; background: {st_style.bg};"
            f"border: 1px solid {st_style.border}; border-radius: 10px; padding: 2px 9px;"
        )
        top_r.addWidget(lbl_t)
        top_r.addStretch(1)
        top_r.addWidget(lbl_st)
        info_lay.addLayout(top_r)

        meta_txt = (
            f"打印时间：{self.batch.get('created_at') or '—'}   ·   "
            f"共 {int(self.batch.get('total_pages') or 0)} 单   ·   "
            f"原打印机：{self.batch.get('printer_name') or '—'}"
        )
        lbl_meta = QLabel(meta_txt)
        lbl_meta.setWordWrap(True)
        lbl_meta.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 12px; border: none;")
        info_lay.addWidget(lbl_meta)
        root.addWidget(info_card)

        # 选项一卡片：「这次打印不算」
        opt1 = QFrame()
        opt1.setObjectName("MisprintOpt1")
        opt1.setStyleSheet(
            f"QFrame#MisprintOpt1 {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 8px; }}"
        )
        o1_lay = QVBoxLayout(opt1)
        o1_lay.setContentsMargins(14, 12, 14, 12)
        o1_lay.setSpacing(6)
        o1_t = QLabel("选项一：撤回并核实出纸")
        o1_t.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {COLORS['amber']}; border: none; background: transparent;")
        o1_d = QLabel(
            "• 尽力取消 Windows 打印队列中该批次尚未打完的残留作业；\n"
            "• 首打可能已送出，请到操作日志逐页核实已出或未出；\n"
            "• 已知补打撤回后保留上一次有效记录。取消作业不代表未出纸。"
        )
        o1_d.setWordWrap(True)
        o1_d.setStyleSheet(f"font-size: 12px; color: {COLORS['ink_primary']}; border: none; background: transparent;")
        self.btn_revert = QPushButton("选择「这次打印不算」并回退")
        self.btn_revert.setProperty("variant", "warning-soft")
        self.btn_revert.setFixedHeight(32)
        self.btn_revert.clicked.connect(lambda: self._pick("revert"))
        if str(self.batch.get("status") or "") == "reverted":
            self.btn_revert.setEnabled(False)
            self.btn_revert.setText("该批次已执行过「这次打印不算」回退")
        o1_lay.addWidget(o1_t)
        o1_lay.addWidget(o1_d)
        o1_lay.addWidget(self.btn_revert, alignment=Qt.AlignmentFlag.AlignRight)
        root.addWidget(opt1)

        # 选项二卡片：「重新打印本批次」
        opt2 = QFrame()
        opt2.setObjectName("MisprintOpt2")
        opt2.setStyleSheet(
            f"QFrame#MisprintOpt2 {{ background: {COLORS['primary_soft']}; border: 1px solid {COLORS['primary_border']}; border-radius: 8px; }}"
        )
        o2_lay = QVBoxLayout(opt2)
        o2_lay.setContentsMargins(14, 12, 14, 12)
        o2_lay.setSpacing(6)
        o2_t = QLabel("选项二：「重新打印本批次」（换机或原地重打 · 打字二次确认）")
        o2_t.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {COLORS['primary']}; border: none; background: transparent;")
        o2_d = QLabel(
            "• 可自由选择目标真实打印机（默认原机）并实时体检缺纸/开盖/离线状态；\n"
            "• 需手动输入「确认」后解锁提交，严格按本批次原屏幕页序从归档原件重打。"
        )
        o2_d.setWordWrap(True)
        o2_d.setStyleSheet(f"font-size: 12px; color: {COLORS['ink_primary']}; border: none; background: transparent;")
        self.btn_reprint = QPushButton("选择「重新打印本批次」…")
        self.btn_reprint.setProperty("variant", "primary")
        self.btn_reprint.setFixedHeight(32)
        self.btn_reprint.clicked.connect(lambda: self._pick("reprint"))
        o2_lay.addWidget(o2_t)
        o2_lay.addWidget(o2_d)
        o2_lay.addWidget(self.btn_reprint, alignment=Qt.AlignmentFlag.AlignRight)
        root.addWidget(opt2)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        foot.addWidget(self.btn_cancel)
        root.addLayout(foot)

    def _pick(self, choice: str) -> None:
        self.choice = choice
        self.accept()


# ---------------------------------------------------------------------------
# 11. ReprintConfirmDialog — 选机 + Win32 体检 + 打字输入「确认」解锁重打
# ---------------------------------------------------------------------------
class ReprintConfirmDialog(QDialog):
    """专属重新打印确认对话框（用于错打重打本批次与打印台账右键重打面单）。

    安全铁律：
    - 实时枚举真实打印机（排除虚拟打印机），默认选中原打印机并展示 Win32 物理状态体检；
    - 「确认重新打印」按钮默认禁用，仅当输入框去除首尾空格后精确等于「确认」且存在可打原件时解锁。
    """

    def __init__(
        self,
        *,
        printers: Sequence[str],
        default_printer: str = "",
        page_count: int = 1,
        batch_id: str = "",
        tracking_preview: Sequence[str] = (),
        missing_original_count: int = 0,
        title: str = "重新打印本批次确认",
        prompt_subject: str = "本批次",
        check_number: bool = False,
        inspect_printer_fn: Callable[[str], PhysicalPrinterStatus] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 390)
        self.setModal(True)

        self._inspect_fn = inspect_printer_fn or inspect_physical_printer_status
        self._page_count = max(0, int(page_count or 0))
        self._missing_count = max(0, int(missing_original_count or 0))
        self._printable_count = max(0, self._page_count - self._missing_count)
        self._last_printer_status: PhysicalPrinterStatus | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # 顶部批次/面单摘要卡
        sum_card = QFrame()
        sum_card.setProperty("card", "true")
        s_lay = QVBoxLayout(sum_card)
        s_lay.setContentsMargins(14, 10, 14, 10)
        s_lay.setSpacing(5)

        title_line = f"即将重新打印{prompt_subject}：共 {self._page_count} 张面单"
        if batch_id:
            title_line += f"（原批次 {batch_id}）"
        lbl_head = QLabel(title_line)
        lbl_head.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {COLORS['ink_primary']}; border: none;")
        s_lay.addWidget(lbl_head)

        if tracking_preview:
            preview_items = [str(t) for t in tracking_preview[:4] if t]
            suffix = f" 等共 {self._page_count} 单" if self._page_count > len(preview_items) else ""
            lbl_tns = QLabel("涉及运单：" + "、".join(preview_items) + suffix)
            lbl_tns.setFont(get_mono_font(11))
            lbl_tns.setWordWrap(True)
            lbl_tns.setToolTip("\n".join(f"{i} · {v}" for i,v in enumerate(tracking_preview,1)))
            lbl_tns.setStyleSheet(f"color: {COLORS['ink_secondary']}; border: none;")
            s_lay.addWidget(lbl_tns)
        root.addWidget(sum_card)

        # 原件缺失警告（若部分或全部原件已被按天清理）
        self.missing_banner = QLabel("")
        self.missing_banner.setWordWrap(True)
        self.missing_banner.setStyleSheet(
            f"background: {COLORS['crimson_bg']}; color: {COLORS['crimson']};"
            f"border: 1px solid {COLORS['crimson_border']}; border-radius: 6px; padding: 8px 10px; font-size: 12px; font-weight: 600;"
        )
        if self._missing_count > 0:
            if self._printable_count <= 0:
                self.missing_banner.setText(
                    f"所选 {self._missing_count} 张面单的归档原件文件已被清理或不存在，无法重新打印。"
                )
            else:
                self.missing_banner.setText(
                    f"注意：有 {self._missing_count} 张面单原件已被清理，本次仅可重打其余 {self._printable_count} 张原件完好的面单。"
                )
            self.missing_banner.show()
        else:
            self.missing_banner.hide()
        root.addWidget(self.missing_banner)

        # 打印机选择与 Win32 实时状态预检
        pr_card = QFrame()
        pr_card.setProperty("card", "true")
        pr_lay = QVBoxLayout(pr_card)
        pr_lay.setContentsMargins(14, 10, 14, 10)
        pr_lay.setSpacing(8)

        pr_row = QHBoxLayout()
        lbl_pr = QLabel("目标打印机：")
        lbl_pr.setStyleSheet(f"font-weight: 600; color: {COLORS['ink_primary']}; border: none;")
        self.cb_printer = QComboBox()
        self.cb_printer.setFixedHeight(30)
        clean_printers = [p for p in printers if (p or "").strip() and p.strip() != VIRTUAL_PRINTER_NAME]
        self.cb_printer.addItems(clean_printers)
        if default_printer and default_printer.strip():
            idx = self.cb_printer.findText(default_printer.strip())
            if idx >= 0:
                self.cb_printer.setCurrentIndex(idx)
        self.btn_recheck_printer = QPushButton("检测状态")
        self.btn_recheck_printer.setFixedHeight(30)
        self.btn_recheck_printer.clicked.connect(self.refresh_printer_status)

        pr_row.addWidget(lbl_pr)
        pr_row.addWidget(self.cb_printer, stretch=1)
        pr_row.addWidget(self.btn_recheck_printer)
        pr_lay.addLayout(pr_row)

        self.lbl_printer_status = QLabel("正在预检打印机状态…")
        self.lbl_printer_status.setWordWrap(True)
        self.lbl_printer_status.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_secondary']}; background: {COLORS['surface_alt']};"
            f"border: 1px solid {COLORS['hairline']}; border-radius: 6px; padding: 6px 10px;"
        )
        pr_lay.addWidget(self.lbl_printer_status)
        root.addWidget(pr_card)

        # 强制打字输入「确认」安全闸门
        confirm_card = QFrame()
        confirm_card.setObjectName("ReprintTypeGuard")
        confirm_card.setStyleSheet(
            f"QFrame#ReprintTypeGuard {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 8px; }}"
        )
        c_lay = QVBoxLayout(confirm_card)
        c_lay.setContentsMargins(14, 10, 14, 12)
        c_lay.setSpacing(6)

        prompt = ("请先对照原件核对主单号，确认无误再输入「确认」补打" if check_number else
                  f"安全二次确认：请输入「确认」后才能重新打印{prompt_subject}")
        self.lbl_confirm_prompt = QLabel(prompt)
        self.lbl_confirm_prompt.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {COLORS['amber']}; border: none; background: transparent;"
        )
        self.edt_confirm_text = QLineEdit()
        self.edt_confirm_text.setPlaceholderText("请输入：确认")
        self.edt_confirm_text.setFixedHeight(32)
        self.edt_confirm_text.textChanged.connect(self._update_confirm_button_state)
        c_lay.addWidget(self.lbl_confirm_prompt)
        c_lay.addWidget(self.edt_confirm_text)
        root.addWidget(confirm_card)

        root.addStretch(1)

        # 底部按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setFixedHeight(32)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = QPushButton("确认重新打印")
        self.btn_confirm.setAutoDefault(False)
        self.btn_confirm.setDefault(False)
        self.btn_confirm.setProperty("variant", "primary")
        self.btn_confirm.setFixedHeight(32)
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self._on_confirm_clicked)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        root.addLayout(btn_row)

        info = QLabel()
        info.setWordWrap(True)
        pr_lay.addWidget(info)
        def display_settings():
            from copy import deepcopy
            self.approved_settings=deepcopy(parent._get_current_print_settings(self.selected_printer())) if hasattr(parent,"_get_current_print_settings") else None
            if self.approved_settings:
                info.setText(self.approved_settings.summary_text()+" · 旧批无版式快照时仅按原件")
        display_settings()
        self.cb_printer.currentTextChanged.connect(display_settings)
        self.cb_printer.currentTextChanged.connect(lambda _t: self.refresh_printer_status())
        self.refresh_printer_status()
        self._update_confirm_button_state()

    def selected_printer(self) -> str:
        return self.cb_printer.currentText().strip()

    def is_confirmation_valid(self) -> bool:
        return (
            self.edt_confirm_text.text().strip() == "确认"
            and bool(self.selected_printer())
            and self._printable_count > 0
        )

    def refresh_printer_status(self) -> PhysicalPrinterStatus | None:
        pname = self.selected_printer()
        if not pname:
            self._last_printer_status = None
            self.lbl_printer_status.setText("未检测到可用的真实打印机，请先安装或刷新打印机列表。")
            self.lbl_printer_status.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['crimson']}; background: {COLORS['crimson_bg']};"
                f"border: 1px solid {COLORS['crimson_border']}; border-radius: 6px; padding: 6px 10px;"
            )
            self._update_confirm_button_state()
            return None
        try:
            st = self._inspect_fn(pname)
        except Exception as exc:  # noqa: BLE001
            st = PhysicalPrinterStatus(
                printer_name=pname,
                reachable=False,
                ok=False,
                fault_codes=("INSPECT_ERROR",),
                fault_labels=("状态预检异常",),
                detail=str(exc),
            )
        self._last_printer_status = st
        if st.ok:
            self.lbl_printer_status.setText(f"Win32 预检正常 · {st.detail}")
            self.lbl_printer_status.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['emerald']}; background: {COLORS['emerald_bg']};"
                f"border: 1px solid {COLORS['emerald_border']}; border-radius: 6px; padding: 6px 10px;"
            )
        else:
            self.lbl_printer_status.setText(f"Win32 预检提醒 · {st.detail}")
            self.lbl_printer_status.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['crimson']}; background: {COLORS['crimson_bg']};"
                f"border: 1px solid {COLORS['crimson_border']}; border-radius: 6px; padding: 6px 10px;"
            )
        self._update_confirm_button_state()
        return st

    def _update_confirm_button_state(self) -> None:
        self.btn_confirm.setEnabled(self.is_confirmation_valid())

    def _on_confirm_clicked(self) -> None:
        if not self.is_confirmation_valid():
            return
        self.accept()


# ---------------------------------------------------------------------------
# 12. CleanupConfirmDialog — 清理二次确认弹窗（必须输入「确认」才解锁清理）
# ---------------------------------------------------------------------------
class CleanupConfirmDialog(QDialog):
    """数据清理安全确认对话框。

    安全铁律：
    - 「确认清理」按钮默认禁用；
    - 仅当输入框去除首尾空格后精确等于「确认」时才解锁，防止误触清空历史台账或原件。
    """

    def __init__(
        self,
        *,
        title: str = "确认清理数据",
        summary_lines: Sequence[str] = (),
        warning_text: str = "",
        confirm_button_text: str = "确认清理",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 320)
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # 待清理内容摘要卡片
        sum_card = QFrame()
        sum_card.setProperty("card", "true")
        s_lay = QVBoxLayout(sum_card)
        s_lay.setContentsMargins(14, 10, 14, 10)
        s_lay.setSpacing(5)

        lbl_head = QLabel(title)
        lbl_head.setStyleSheet(
            f"font-size: 13px; font-weight: 700; color: {COLORS['ink_primary']}; border: none;"
        )
        s_lay.addWidget(lbl_head)

        for line in summary_lines:
            lbl = QLabel(str(line))
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"font-size: 12px; color: {COLORS['ink_secondary']}; border: none;")
            s_lay.addWidget(lbl)
        root.addWidget(sum_card)

        if warning_text:
            lbl_warn = QLabel(warning_text)
            lbl_warn.setWordWrap(True)
            lbl_warn.setStyleSheet(
                f"background: {COLORS['crimson_bg']}; color: {COLORS['crimson']};"
                f"border: 1px solid {COLORS['crimson_border']}; border-radius: 6px; padding: 8px 10px; font-size: 11px; font-weight: 600;"
            )
            root.addWidget(lbl_warn)

        # 强制打字输入「确认」安全闸门
        guard_card = QFrame()
        guard_card.setObjectName("CleanupTypeGuard")
        guard_card.setStyleSheet(
            f"QFrame#CleanupTypeGuard {{ background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']}; border-radius: 8px; }}"
        )
        g_lay = QVBoxLayout(guard_card)
        g_lay.setContentsMargins(14, 10, 14, 12)
        g_lay.setSpacing(6)

        self.lbl_confirm_prompt = QLabel("安全二次确认：请输入「确认」后才能执行清理（此操作不可撤销）")
        self.lbl_confirm_prompt.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {COLORS['amber']}; border: none; background: transparent;"
        )
        self.edt_confirm_text = QLineEdit()
        self.edt_confirm_text.setPlaceholderText("请输入：确认")
        self.edt_confirm_text.setFixedHeight(32)
        self.edt_confirm_text.textChanged.connect(self._update_confirm_button_state)
        g_lay.addWidget(self.lbl_confirm_prompt)
        g_lay.addWidget(self.edt_confirm_text)
        root.addWidget(guard_card)

        root.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setFixedHeight(32)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = QPushButton(confirm_button_text)
        self.btn_confirm.setAutoDefault(False)
        self.btn_confirm.setProperty("variant", "danger")
        self.btn_confirm.setFixedHeight(32)
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self._on_confirm_clicked)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_confirm)
        root.addLayout(btn_row)

        self._update_confirm_button_state()

    def is_confirmation_valid(self) -> bool:
        return self.edt_confirm_text.text().strip() == "确认"

    def _update_confirm_button_state(self) -> None:
        self.btn_confirm.setEnabled(self.is_confirmation_valid())

    def _on_confirm_clicked(self) -> None:
        if not self.is_confirmation_valid():
            return
        self.accept()
