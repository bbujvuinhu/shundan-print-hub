"""3 个精简侧栏功能页：排序与规则中心、打印台账、设备与设置。

所有低频管理与配置功能集中收纳于侧栏功能页，彻底保持主工作台高密度清爽无堆砌。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Sequence

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..history_db import HistoryDB
from ..image_xps import is_rapidocr_available
from ..ocr_engine import OcrEngineStatus, get_ocr_status
from ..models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_REVERTED,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
)
from ..privacy import redact_free_text
from ..config import (
    DEFAULT_TCP_HOST,
    DEFAULT_TCP_PORT,
    EXPORT_FIELD_DEFS,
    MAX_EXPORT_RULE_NAME_LEN,
    MAX_EXPORT_RULES,
    REQUIRED_VISIBLE_COLUMNS,
    ExportRule,
    default_export_rules,
    make_tcp_port_name,
    validate_export_rules,
)
from ..print_settings import PAPER_PRESETS, PAPER_PRESET_MAP, PrinterPrintSettings
from ..printer_manager import VIRTUAL_PRINTER_NAME, VirtualPrinterStatus
from ..rule_engine import ExternalSortRule
from ..sorting import (
    DEFAULT_SKU_CLUSTER_STRATEGY,
    SORT_FIELDS,
    SortLevel,
    SortPreset,
)
from .table_model import TABLE_COLUMNS, StatusPillDelegate
from .theme import COLORS, get_mono_font, get_status_style


def _wrap_scroll(inner: QWidget) -> QScrollArea:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setWidget(inner)
    return scroll


def _clear_layout(layout: QVBoxLayout | QHBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                _clear_layout(sub)


def _clear_table_cell_widgets(table: QTableWidget, col: int) -> None:
    """显式卸载并销毁旧单元格嵌入控件，彻底避免刷新表格后在 viewport (0, 0) 残留孤儿控件。"""
    for r in range(table.rowCount()):
        w = table.cellWidget(r, col)
        if w is not None:
            table.removeCellWidget(r, col)
            w.hide()
            w.setParent(None)
            w.deleteLater()


# ---------------------------------------------------------------------------
# 1. RulesAndSortPage — 排序与规则中心
# ---------------------------------------------------------------------------
class RulesAndSortPage(QWidget):
    """3 级自定义排序方案编辑器 + rules/*.json & *.py 可视化规则卡片 + ERP 订单补全入口。"""

    apply_levels_requested = Signal(list, str)  # (list[SortLevel], label)
    presets_changed = Signal(list)  # list[SortPreset]
    apply_external_rule_requested = Signal(str)  # rule name
    reload_rules_requested = Signal()
    import_erp_requested = Signal()

    def __init__(self, rules_dir: Path, parent: QWidget | None = None):
        super().__init__(parent)
        self._rules_dir = Path(rules_dir)
        self._presets: list[SortPreset] = []
        self._external_rules: list[ExternalSortRule] = []
        self._rule_errors: list[str] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(16, 14, 16, 18)
        root.setSpacing(12)

        # 页头
        hdr = QHBoxLayout()
        title = QLabel("排序与规则中心")
        title.setProperty("role", "view-title")
        sub = QLabel("自定义 3 级多字段排序方案、外置 JSON/Python 规则插件与 ERP 商品补全")
        sub.setProperty("role", "secondary")
        hdr.addWidget(title)
        hdr.addSpacing(10)
        hdr.addWidget(sub)
        hdr.addStretch(1)
        root.addLayout(hdr)

        # 卡片 1：内置 3 级排序方案编辑器
        sort_card = QFrame()
        sort_card.setProperty("card", "true")
        sc_lay = QVBoxLayout(sort_card)
        sc_lay.setContentsMargins(14, 12, 14, 14)
        sc_lay.setSpacing(10)

        sc_top = QHBoxLayout()
        lbl_s = QLabel("自定义 3 级排序方案")
        lbl_s.setProperty("role", "section-title")
        lbl_s.setStyleSheet("border: none;")
        sc_top.addWidget(lbl_s)
        sc_top.addStretch(1)

        self.cb_preset = QComboBox()
        self.cb_preset.setMinimumWidth(200)
        self.cb_preset.currentIndexChanged.connect(self._on_preset_selected)
        sc_top.addWidget(self.cb_preset)

        self.btn_save_preset = QPushButton("保存方案")
        self.btn_save_preset.clicked.connect(self._on_save_preset)
        self.btn_new_preset = QPushButton("另存为新方案")
        self.btn_new_preset.clicked.connect(self._on_save_as_preset)
        self.btn_del_preset = QPushButton("删除")
        self.btn_del_preset.setProperty("variant", "danger-soft")
        self.btn_del_preset.clicked.connect(self._on_delete_preset)
        self.btn_apply_levels = QPushButton("一键应用到工作台")
        self.btn_apply_levels.setProperty("variant", "primary")
        self.btn_apply_levels.clicked.connect(self._on_apply_current_levels)

        for b in (self.btn_save_preset, self.btn_new_preset, self.btn_del_preset, self.btn_apply_levels):
            sc_top.addWidget(b)
        sc_lay.addLayout(sc_top)

        self._level_field_combos: list[QComboBox] = []
        self._level_dir_combos: list[QComboBox] = []
        levels_row = QHBoxLayout()
        levels_row.setSpacing(12)
        for i in range(3):
            lv_frame = QFrame()
            lv_frame.setStyleSheet(
                f"QFrame {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
            )
            lv_lay = QVBoxLayout(lv_frame)
            lv_lay.setContentsMargins(10, 8, 10, 8)
            lv_lay.setSpacing(6)
            lbl_lv = QLabel(f"第 {i + 1} 优先级")
            lbl_lv.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
            )
            cb_field = QComboBox()
            cb_field.addItem("（不启用）", "")
            for key, label in SORT_FIELDS:
                cb_field.addItem(label, key)
            cb_dir = QComboBox()
            cb_dir.addItem("升序 ↑", False)
            cb_dir.addItem("降序 ↓", True)
            lv_lay.addWidget(lbl_lv)
            lv_lay.addWidget(cb_field)
            lv_lay.addWidget(cb_dir)
            levels_row.addWidget(lv_frame, stretch=1)
            self._level_field_combos.append(cb_field)
            self._level_dir_combos.append(cb_dir)
        sc_lay.addLayout(levels_row)
        root.addWidget(sort_card)

        # 卡片 2：外部规则插件（rules/*.json & rules/*.py）
        rules_card = QFrame()
        rules_card.setProperty("card", "true")
        rc_lay = QVBoxLayout(rules_card)
        rc_lay.setContentsMargins(14, 12, 14, 14)
        rc_lay.setSpacing(10)

        rc_top = QHBoxLayout()
        lbl_r = QLabel("外置规则插件（rules/*.json · rules/*.py）")
        lbl_r.setProperty("role", "section-title")
        lbl_r.setStyleSheet("border: none;")
        self.lbl_rules_count = QLabel("0 条规则")
        self.lbl_rules_count.setProperty("role", "muted")
        self.lbl_rules_count.setStyleSheet(f"color: {COLORS['ink_muted']}; border: none;")
        self.btn_reload_rules = QPushButton("热重载规则")
        self.btn_reload_rules.clicked.connect(self.reload_rules_requested.emit)
        self.btn_open_rules_dir = QPushButton("打开 rules 目录")
        self.btn_open_rules_dir.clicked.connect(self._open_rules_dir)

        rc_top.addWidget(lbl_r)
        rc_top.addSpacing(8)
        rc_top.addWidget(self.lbl_rules_count)
        rc_top.addStretch(1)
        rc_top.addWidget(self.btn_reload_rules)
        rc_top.addWidget(self.btn_open_rules_dir)
        rc_lay.addLayout(rc_top)

        self.lbl_rule_errors = QLabel("")
        self.lbl_rule_errors.setWordWrap(True)
        self.lbl_rule_errors.setStyleSheet(
            f"background: {COLORS['amber_bg']}; color: {COLORS['amber']};"
            f"border: 1px solid {COLORS['amber_border']}; border-radius: 6px; padding: 6px 10px; font-size: 11px;"
        )
        self.lbl_rule_errors.hide()
        rc_lay.addWidget(self.lbl_rule_errors)

        self.lbl_py_plugins_notice = QLabel("")
        self.lbl_py_plugins_notice.setWordWrap(True)
        self.lbl_py_plugins_notice.setStyleSheet(
            f"background: {COLORS['surface_subtle']}; color: {COLORS['ink_secondary']};"
            f"border: 1px solid {COLORS['border']}; border-radius: 6px; padding: 6px 10px; font-size: 11px;"
        )
        self.lbl_py_plugins_notice.hide()
        rc_lay.addWidget(self.lbl_py_plugins_notice)

        self._rules_list_lay = QVBoxLayout()
        self._rules_list_lay.setSpacing(6)
        rc_lay.addLayout(self._rules_list_lay)
        root.addWidget(rules_card)

        # 卡片 3：ERP 订单表导入补全商品/SKU
        erp_card = QFrame()
        erp_card.setProperty("card", "true")
        ec_lay = QHBoxLayout(erp_card)
        ec_lay.setContentsMargins(14, 12, 14, 12)
        ec_lay.setSpacing(12)

        ec_text = QVBoxLayout()
        ec_text.setSpacing(4)
        lbl_et = QLabel("ERP 订单表导入（补全商品明细 / SKU / 订单备注）")
        lbl_et.setProperty("role", "section-title")
        lbl_et.setStyleSheet("border: none;")
        lbl_ed = QLabel("支持 .csv / .xlsx 订单表，按运单号自动合并一单多款商品与前导零 SKU，便于按商品与货号高效排序拣货。")
        lbl_ed.setWordWrap(True)
        lbl_ed.setStyleSheet(f"color: {COLORS['ink_secondary']}; border: none;")
        ec_text.addWidget(lbl_et)
        ec_text.addWidget(lbl_ed)

        self.btn_import_erp = QPushButton("选择 ERP 订单表…")
        self.btn_import_erp.setProperty("variant", "primary")
        self.btn_import_erp.setFixedHeight(34)
        self.btn_import_erp.clicked.connect(self.import_erp_requested.emit)

        ec_lay.addLayout(ec_text, stretch=1)
        ec_lay.addWidget(self.btn_import_erp)
        root.addWidget(erp_card)

        root.addStretch(1)
        outer.addWidget(_wrap_scroll(body))

    def set_presets(self, presets: Sequence[SortPreset]) -> None:
        self._presets = list(presets)
        cur_name = self.cb_preset.currentText()
        self.cb_preset.blockSignals(True)
        self.cb_preset.clear()
        for p in self._presets:
            self.cb_preset.addItem(p.name)
        idx = self.cb_preset.findText(cur_name)
        self.cb_preset.setCurrentIndex(idx if idx >= 0 else 0)
        self.cb_preset.blockSignals(False)
        self._on_preset_selected(self.cb_preset.currentIndex())

    def set_external_rules(
        self,
        rules: Sequence[ExternalSortRule],
        errors: Sequence[str] = (),
        *,
        skipped_py_files: Sequence[str] = (),
    ) -> None:
        self._external_rules = list(rules)
        self._rule_errors = list(errors)
        self.lbl_rules_count.setText(f"{len(self._external_rules)} 条已加载")

        if self._rule_errors:
            self.lbl_rule_errors.setText("\n".join(self._rule_errors))
            self.lbl_rule_errors.show()
        else:
            self.lbl_rule_errors.hide()

        if skipped_py_files:
            names = "、".join(skipped_py_files[:4]) + (" 等" if len(skipped_py_files) > 4 else "")
            self.lbl_py_plugins_notice.setText(
                f"安全策略：已跳过 {len(skipped_py_files)} 个 .py 脚本插件（{names}）。"
                "默认仅自动加载声明式 .json 规则；如确认脚本可信，可在「设备与设置」中开启 Python 插件。"
            )
            self.lbl_py_plugins_notice.show()
        else:
            self.lbl_py_plugins_notice.hide()

        _clear_layout(self._rules_list_lay)
        if not self._external_rules:
            lbl = QLabel("rules/ 目录暂无可用外部规则，可将 .json 或 .py 规则放入目录后点击「热重载规则」。")
            lbl.setStyleSheet(f"color: {COLORS['ink_muted']}; padding: 8px; border: none;")
            self._rules_list_lay.addWidget(lbl)
            return

        for rule in self._external_rules:
            self._rules_list_lay.addWidget(self._make_rule_card(rule))

    def _make_rule_card(self, rule: ExternalSortRule) -> QFrame:
        card = QFrame()
        card.setStyleSheet(
            f"QFrame {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        is_py = rule.kind == "python"
        is_default_sku = getattr(rule, "strategy", "") == DEFAULT_SKU_CLUSTER_STRATEGY
        badge_text = "默认 #1" if is_default_sku else ("Python" if is_py else "JSON")
        badge = QLabel(badge_text)
        badge.setFixedWidth(58)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if is_default_sku:
            b_fg, b_bg, b_bd = COLORS["emerald"], COLORS["emerald_bg"], COLORS["emerald_border"]
        elif is_py:
            b_fg, b_bg, b_bd = COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"]
        else:
            b_fg, b_bg, b_bd = COLORS["primary"], COLORS["primary_soft"], COLORS["primary_border"]
        badge.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 10px; font-weight: 700;"
            f"color: {b_fg}; background: {b_bg}; border: 1px solid {b_bd}; border-radius: 9px; padding: 2px 6px;"
        )

        info = QVBoxLayout()
        info.setSpacing(2)
        lbl_name = QLabel(rule.name)
        lbl_name.setStyleSheet(f"font-weight: 600; color: {COLORS['ink_primary']}; border: none; background: transparent;")
        desc = rule.description or rule.source_path.name
        lbl_desc = QLabel(f"{desc}  ·  {rule.source_path.name}")
        lbl_desc.setStyleSheet(f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;")
        info.addWidget(lbl_name)
        info.addWidget(lbl_desc)

        btn_apply = QPushButton("应用规则")
        btn_apply.setFixedHeight(28)
        btn_apply.clicked.connect(lambda _=False, rn=rule.name: self.apply_external_rule_requested.emit(rn))

        lay.addWidget(badge)
        lay.addLayout(info, stretch=1)
        lay.addWidget(btn_apply)
        return card

    def _on_preset_selected(self, idx: int) -> None:
        if not (0 <= idx < len(self._presets)):
            return
        preset = self._presets[idx]
        for i in range(3):
            cb_f = self._level_field_combos[i]
            cb_d = self._level_dir_combos[i]
            if i < len(preset.levels):
                lv = preset.levels[i]
                fi = cb_f.findData(lv.field)
                cb_f.setCurrentIndex(fi if fi >= 0 else 0)
                cb_d.setCurrentIndex(1 if lv.descending else 0)
            else:
                cb_f.setCurrentIndex(0)
                cb_d.setCurrentIndex(0)

    def _read_current_levels(self) -> list[SortLevel]:
        levels: list[SortLevel] = []
        for cb_f, cb_d in zip(self._level_field_combos, self._level_dir_combos):
            fld = str(cb_f.currentData() or "").strip()
            if fld:
                levels.append(SortLevel(field=fld, descending=bool(cb_d.currentData())))
        return levels

    def _on_apply_current_levels(self) -> None:
        levels = self._read_current_levels()
        if not levels:
            QMessageBox.information(self, "提示", "请至少设置 1 级排序字段。")
            return
        name = self.cb_preset.currentText().strip() or "自定义排序"
        self.apply_levels_requested.emit(levels, name)

    def _on_save_preset(self) -> None:
        idx = self.cb_preset.currentIndex()
        levels = self._read_current_levels()
        if not levels:
            QMessageBox.information(self, "提示", "请至少设置 1 级排序字段。")
            return
        if 0 <= idx < len(self._presets):
            self._presets[idx] = SortPreset(name=self._presets[idx].name, levels=levels)
            self.presets_changed.emit(list(self._presets))

    def _on_save_as_preset(self) -> None:
        levels = self._read_current_levels()
        if not levels:
            QMessageBox.information(self, "提示", "请至少设置 1 级排序字段。")
            return
        name, ok = QInputDialog.getText(self, "新建排序方案", "请输入方案名称：")
        if not ok or not name.strip():
            return
        clean = name.strip()
        self._presets = [p for p in self._presets if p.name != clean]
        self._presets.append(SortPreset(name=clean, levels=levels))
        self.set_presets(self._presets)
        idx = self.cb_preset.findText(clean)
        if idx >= 0:
            self.cb_preset.setCurrentIndex(idx)
        self.presets_changed.emit(list(self._presets))

    def _on_delete_preset(self) -> None:
        if len(self._presets) <= 1:
            QMessageBox.information(self, "提示", "至少需保留 1 个排序方案。")
            return
        idx = self.cb_preset.currentIndex()
        if 0 <= idx < len(self._presets):
            self._presets.pop(idx)
            self.set_presets(self._presets)
            self.presets_changed.emit(list(self._presets))

    def _open_rules_dir(self) -> None:
        self._rules_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(self._rules_dir))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 2. PrintLedgerPage — 打印台账（发货簿日期时间总览 + 跨批次全局快搜 ⇄ 单发货簿下钻明细）
# ---------------------------------------------------------------------------
class PrintLedgerPage(QWidget):
    """打印台账双层级视图：
    - 大页面总览：按打印归档时间节点（发货簿）展示已完成打印批次，支持勾选多个时间节点合并导出为一张表格，
      顶部全局快搜可跨全部发货簿秒查运单号并显示对应打印归档时间；
    - 下钻明细视图：点击某个发货簿时间节点进入当时发货面单数据，支持右键重打、导出当前发货簿，
      且页内搜索严格仅在当前发货簿的当前页面可见显示文本中搜索（绝不跨批次，绝不搜隐藏字段）。
    """

    reprint_tasks_requested = Signal(list)  # list[int] completed_task ids
    restore_tasks_requested = Signal(list)  # list[int] completed_task ids
    misprint_batch_requested = Signal(str)  # batch_id
    tracking_copied = Signal(str)
    open_cleanup_settings_requested = Signal()
    export_ledger_requested = Signal()
    export_books_with_rule_requested = Signal(str, list)  # (rule_id, list[(completed_at, batch_id)])
    # 向后兼容保留信号
    confirm_batch_requested = Signal(str)
    reconcile_unknown_requested = Signal()

    def __init__(self, history_db: HistoryDB, parent: QWidget | None = None):
        super().__init__(parent)
        self._history_db = history_db
        self._books: list[dict[str, Any]] = []
        self._tasks: list[dict[str, Any]] = []  # 全局搜索结果或当前全部已打印归档面单
        self._book_tasks: list[dict[str, Any]] = []  # 当前下钻发货簿的全部面单
        self._current_book_batch_id: str = ""
        self._current_book_completed_at: str = ""
        self._current_book_printer: str = ""
        self._checked_book_keys: set[tuple[str, str]] = set()
        self._export_rules: list[ExportRule] = default_export_rules()
        self._total_count: int = 0
        self._page_tracking_map: dict[str, str] = {}
        self._page_carrier_map: dict[str, str] = {}
        self._updating_book_checks: bool = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.view_stack = QStackedWidget()
        outer.addWidget(self.view_stack, stretch=1)

        # ---------------- 层级 0：打印台账大页面总览 ----------------
        self._overview_page = self._build_overview_view()
        self.view_stack.addWidget(self._overview_page)

        # ---------------- 层级 1：单个发货簿下钻明细视图 ----------------
        self._detail_page = self._build_book_detail_view()
        self.view_stack.addWidget(self._detail_page)

        self.view_stack.setCurrentIndex(0)
        self._rebuild_custom_export_buttons()

    def _build_overview_view(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 顶栏
        top = QHBoxLayout()
        top.setSpacing(8)
        title = QLabel("历史归档 · 已入簿与手动移入")
        title.setProperty("role", "workspace-title")
        self.lbl_summary = QLabel("共 0 个发货簿 · 0 张已打印归档面单")
        self.lbl_summary.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 600;"
            f"color: {COLORS['emerald']}; background: {COLORS['emerald_bg']};"
            f"border: 1px solid {COLORS['emerald_border']}; border-radius: 10px; padding: 2px 10px;"
        )

        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.setFixedHeight(28)
        self.btn_refresh.clicked.connect(self.refresh)

        self.btn_cleanup_rule = QPushButton("按天清理规则")
        self.btn_cleanup_rule.setFixedHeight(28)
        self.btn_cleanup_rule.setToolTip("前往「设备与设置」配置已完成任务保留天数或立即按规则清理")
        self.btn_cleanup_rule.clicked.connect(self.open_cleanup_settings_requested.emit)

        self.btn_export_ledger = QPushButton("导出全部台账")
        self.btn_export_ledger.setFixedHeight(28)
        self.btn_export_ledger.clicked.connect(self.export_ledger_requested.emit)

        top.addWidget(title)
        top.addSpacing(6)
        top.addWidget(self.lbl_summary)
        top.addStretch(1)
        top.addWidget(self.btn_refresh)
        top.addWidget(self.btn_cleanup_rule)
        top.addWidget(self.btn_export_ledger)
        root.addLayout(top)

        # 大页面全局快搜与筛选栏
        filter_card = QFrame()
        filter_card.setProperty("card", "true")
        f_lay = QHBoxLayout(filter_card)
        f_lay.setContentsMargins(12, 8, 12, 8)
        f_lay.setSpacing(8)

        self.edt_search = QLineEdit()
        self.edt_search.setPlaceholderText("搜索全部打印归档中的运单、商品、SKU、快递或备注…")
        self.edt_search.setClearButtonEnabled(True)
        self.edt_search.setFixedHeight(30)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(90)
        self._search_timer.timeout.connect(self.refresh)
        self._search_user_edited = False
        self.edt_search.textEdited.connect(self._on_search_user_edited)
        self.edt_search.textChanged.connect(self._on_search_text_changed)

        self.cb_carrier = QComboBox()
        self.cb_carrier.setFixedHeight(30)
        self.cb_carrier.setMinimumWidth(110)
        self.cb_carrier.addItem("全部快递", "")
        self.cb_carrier.currentIndexChanged.connect(self.refresh)

        self.cb_time = QComboBox()
        self.cb_time.setFixedHeight(30)
        self.cb_time.setMinimumWidth(104)
        self.cb_time.addItem("全部时间", "all")
        self.cb_time.addItem("今天", "today")
        self.cb_time.addItem("近 7 天", "7d")
        self.cb_time.addItem("近 30 天", "30d")
        self.cb_time.currentIndexChanged.connect(self.refresh)

        f_lay.addWidget(self.edt_search, stretch=1)
        f_lay.addWidget(self.cb_carrier)
        f_lay.addWidget(self.cb_time)
        root.addWidget(filter_card)

        # 总览内容双态切换：0 = 发货簿日期时间列表（支持多选合并导出）；1 = 跨批次全局搜索结果
        self.overview_body_stack = QStackedWidget()
        root.addWidget(self.overview_body_stack, stretch=1)

        # ---- Sub 0: 发货簿列表 + 多选合并导出工具条 ----
        books_wrap = QWidget()
        bw_lay = QVBoxLayout(books_wrap)
        bw_lay.setContentsMargins(0, 0, 0, 0)
        bw_lay.setSpacing(8)

        merge_bar = QFrame()
        merge_bar.setProperty("card", "true")
        mb_lay = QHBoxLayout(merge_bar)
        mb_lay.setContentsMargins(12, 7, 12, 7)
        mb_lay.setSpacing(8)

        self.chk_select_all_books = QCheckBox("全选发货簿")
        self.chk_select_all_books.setStyleSheet("background: transparent;")
        self.chk_select_all_books.clicked.connect(self._on_toggle_select_all_books)

        self.lbl_selected_books = QLabel("勾选 1 个或多个时间节点可合并导出为同一张表格")
        self.lbl_selected_books.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 12px; border: none;")

        self._overview_rule_btn_layout = QHBoxLayout()
        self._overview_rule_btn_layout.setContentsMargins(0, 0, 0, 0)
        self._overview_rule_btn_layout.setSpacing(6)
        self.overview_export_rule_buttons: list[QPushButton] = []

        mb_lay.addWidget(self.chk_select_all_books)
        mb_lay.addSpacing(4)
        mb_lay.addWidget(self.lbl_selected_books)
        mb_lay.addStretch(1)
        mb_lay.addLayout(self._overview_rule_btn_layout)
        bw_lay.addWidget(merge_bar)

        self.tbl_books = QTableWidget(0, 7)
        self.tbl_books.setHorizontalHeaderLabels(
            ["选", "打印归档时间（点击进入发货簿）", "批次号", "单数", "目标打印机", "快递分布摘要", "操作"]
        )
        self.tbl_books.verticalHeader().setVisible(False)
        self.tbl_books.verticalHeader().setDefaultSectionSize(40)
        self.tbl_books.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_books.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_books.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.tbl_books.setShowGrid(False)
        self.tbl_books.setAlternatingRowColors(True)
        self.tbl_books.setWordWrap(False)
        self.tbl_books.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tbl_books.setColumnWidth(0, 44)
        self.tbl_books.setColumnWidth(1, 178)
        self.tbl_books.setColumnWidth(2, 136)
        self.tbl_books.setColumnWidth(3, 68)
        self.tbl_books.setColumnWidth(4, 152)
        self.tbl_books.setColumnWidth(6, 108)
        self.tbl_books.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.tbl_books.itemChanged.connect(self._on_book_item_changed)
        self.tbl_books.cellClicked.connect(self._on_book_cell_clicked)
        self.tbl_books.cellDoubleClicked.connect(self._on_book_cell_double_clicked)
        bw_lay.addWidget(self.tbl_books, stretch=1)

        hint_books = QLabel(
            "这里按打印时间归档，不能证明已发。查今日已发请到「文档助手」。勾选多次打印可合并导出，进入发货簿后右键可重打。"
        )
        hint_books.setProperty("role", "muted")
        hint_books.setWordWrap(True)
        bw_lay.addWidget(hint_books)
        self.overview_body_stack.addWidget(books_wrap)

        # ---- Sub 1: 大页面全局搜索结果 ----
        search_wrap = QWidget()
        sw_lay = QVBoxLayout(search_wrap)
        sw_lay.setContentsMargins(0, 0, 0, 0)
        sw_lay.setSpacing(8)

        sr_bar = QHBoxLayout()
        sr_bar.setSpacing(8)
        self.lbl_global_search_banner = QLabel("全局搜索命中 0 条面单（显示所属打印归档时间）")
        self.lbl_global_search_banner.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {COLORS['primary']};"
        )
        self.btn_reprint_selected = QPushButton("重打选中面单…")
        self.btn_reprint_selected.setProperty("variant", "primary")
        self.btn_reprint_selected.setFixedHeight(28)
        self.btn_reprint_selected.setEnabled(False)
        self.btn_reprint_selected.clicked.connect(self._on_reprint_selected_clicked)

        self.btn_clear_global_search = QPushButton("返回发货簿列表")
        self.btn_clear_global_search.setFixedHeight(28)
        self.btn_clear_global_search.clicked.connect(self._on_clear_global_search)

        sr_bar.addWidget(self.lbl_global_search_banner)
        sr_bar.addStretch(1)
        sr_bar.addWidget(self.btn_reprint_selected)
        sr_bar.addWidget(self.btn_clear_global_search)
        sw_lay.addLayout(sr_bar)

        self.tbl_completed = QTableWidget(0, 11)
        self.tbl_completed.setHorizontalHeaderLabels(
            [
                "打印归档时间",
                "批次号",
                "目标打印机",
                "快递",
                "运单号",
                "三段码",
                "省 / 市",
                "发货商品明细",
                "备注",
                "打印次数",
                "原件状态",
            ]
        )
        self.tbl_completed.verticalHeader().setVisible(False)
        self.tbl_completed.verticalHeader().setDefaultSectionSize(36)
        self.tbl_completed.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_completed.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_completed.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.tbl_completed.setShowGrid(False)
        self.tbl_completed.setAlternatingRowColors(True)
        self.tbl_completed.setWordWrap(False)
        self.tbl_completed.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tbl_completed.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_completed.customContextMenuRequested.connect(self._on_global_table_context_menu)
        self.tbl_completed.itemSelectionChanged.connect(self._on_global_selection_changed)
        self.tbl_completed.cellDoubleClicked.connect(self._on_global_row_double_clicked)
        self.tbl_completed.setItemDelegateForColumn(10, StatusPillDelegate(self.tbl_completed))
        self.tbl_completed.setColumnWidth(0, 148)
        self.tbl_completed.setColumnWidth(1, 124)
        self.tbl_completed.setColumnWidth(2, 130)
        self.tbl_completed.setColumnWidth(3, 66)
        self.tbl_completed.setColumnWidth(4, 168)
        self.tbl_completed.setColumnWidth(5, 96)
        self.tbl_completed.setColumnWidth(6, 86)
        self.tbl_completed.setColumnWidth(8, 102)
        self.tbl_completed.setColumnWidth(9, 68)
        self.tbl_completed.setColumnWidth(10, 88)
        self.tbl_completed.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        sw_lay.addWidget(self.tbl_completed, stretch=1)
        self.overview_body_stack.addWidget(search_wrap)

        return page

    def _build_book_detail_view(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 面包屑顶栏
        top = QHBoxLayout()
        top.setSpacing(8)
        self.btn_back_overview = QPushButton("← 返回打印台账")
        self.btn_back_overview.setFixedHeight(30)
        self.btn_back_overview.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back_overview.clicked.connect(self.back_to_overview)

        self.lbl_book_breadcrumb = QLabel("发货簿明细")
        self.lbl_book_breadcrumb.setProperty("role", "view-title")

        self.lbl_book_meta = QLabel("")
        self.lbl_book_meta.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; color: {COLORS['ink_secondary']};"
        )

        self._detail_rule_btn_layout = QHBoxLayout()
        self._detail_rule_btn_layout.setContentsMargins(0, 0, 0, 0)
        self._detail_rule_btn_layout.setSpacing(6)
        self.detail_export_rule_buttons: list[QPushButton] = []

        top.addWidget(self.btn_back_overview)
        top.addSpacing(4)
        top.addWidget(self.lbl_book_breadcrumb)
        top.addSpacing(6)
        top.addWidget(self.lbl_book_meta)
        top.addStretch(1)
        top.addLayout(self._detail_rule_btn_layout)
        root.addLayout(top)

        # 发货簿页内局部搜索条（严格仅搜当前发货簿的当前页面可见文本）
        s_card = QFrame()
        s_card.setProperty("card", "true")
        s_lay = QHBoxLayout(s_card)
        s_lay.setContentsMargins(12, 8, 12, 8)
        s_lay.setSpacing(8)

        self.edt_book_search = QLineEdit()
        self.edt_book_search.setPlaceholderText("页内搜索（严格仅搜索当前发货簿页面可见信息，不跨其他发货簿）…")
        self.edt_book_search.setClearButtonEnabled(True)
        self.edt_book_search.setFixedHeight(30)
        self.edt_book_search.textChanged.connect(self._apply_book_local_filter)

        self.lbl_book_match = QLabel("显示 0 / 共 0 单")
        self.lbl_book_match.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 600;"
            f"color: {COLORS['primary']}; background: {COLORS['primary_soft']};"
            f"border: 1px solid {COLORS['primary_border']}; border-radius: 10px; padding: 2px 9px;"
        )

        self.btn_book_reprint = QPushButton("重打选中面单…")
        self.btn_book_reprint.setProperty("variant", "primary")
        self.btn_book_reprint.setFixedHeight(30)
        self.btn_book_reprint.setEnabled(False)
        self.btn_book_reprint.clicked.connect(self._on_book_reprint_clicked)

        s_lay.addWidget(self.edt_book_search, stretch=1)
        s_lay.addWidget(self.lbl_book_match)
        s_lay.addWidget(self.btn_book_reprint)
        root.addWidget(s_card)

        # 单发货簿面单数据表格（9 列，严格仅搜此表可见文本）
        self.tbl_book_tasks = QTableWidget(0, 9)
        self.tbl_book_tasks.setHorizontalHeaderLabels(
            ["序", "快递", "运单号", "三段码", "省 / 市", "发货商品明细", "备注", "打印次数", "原件状态"]
        )
        self.tbl_book_tasks.verticalHeader().setVisible(False)
        self.tbl_book_tasks.verticalHeader().setDefaultSectionSize(36)
        self.tbl_book_tasks.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_book_tasks.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_book_tasks.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.tbl_book_tasks.setShowGrid(False)
        self.tbl_book_tasks.setAlternatingRowColors(True)
        self.tbl_book_tasks.setWordWrap(False)
        self.tbl_book_tasks.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tbl_book_tasks.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_book_tasks.customContextMenuRequested.connect(self._on_book_table_context_menu)
        self.tbl_book_tasks.itemSelectionChanged.connect(self._on_book_selection_changed)
        self.tbl_book_tasks.setItemDelegateForColumn(8, StatusPillDelegate(self.tbl_book_tasks))

        self.tbl_book_tasks.setColumnWidth(0, 48)   # 序
        self.tbl_book_tasks.setColumnWidth(1, 70)   # 快递
        self.tbl_book_tasks.setColumnWidth(2, 178)  # 运单号
        self.tbl_book_tasks.setColumnWidth(3, 102)  # 三段码
        self.tbl_book_tasks.setColumnWidth(4, 96)   # 省 / 市
        self.tbl_book_tasks.setColumnWidth(6, 120)  # 备注
        self.tbl_book_tasks.setColumnWidth(7, 72)   # 打印次数
        self.tbl_book_tasks.setColumnWidth(8, 92)   # 原件状态
        self.tbl_book_tasks.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.tbl_book_tasks, stretch=1)

        hint_detail = QLabel(
            "提示：当前页内搜索仅匹配此发货簿表格中实际展示出来的可见信息；单选或 Ctrl/Shift 多选后右键即可「重新打印」「复制运单号」或「移回待打工作台」。"
        )
        hint_detail.setProperty("role", "muted")
        hint_detail.setWordWrap(True)
        root.addWidget(hint_detail)
        return page

    # ------------------------------------------------------------------
    # 自定义导出规则按钮动态渲染（同步设置页 1~2 套规则）
    # ------------------------------------------------------------------
    def set_export_rules(self, rules: Sequence[ExportRule]) -> None:
        self._export_rules = list(rules)
        self._rebuild_custom_export_buttons()

    def _rebuild_custom_export_buttons(self) -> None:
        _clear_layout(self._overview_rule_btn_layout)
        _clear_layout(self._detail_rule_btn_layout)
        self.overview_export_rule_buttons.clear()
        self.detail_export_rule_buttons.clear()

        enabled_rules = [r for r in self._export_rules if r.enabled]
        for rule in enabled_rules:
            field_labels = "、".join(
                dict(EXPORT_FIELD_DEFS).get(f, f) for f in (rule.fields or [])
            )
            # 总览多选合并导出按钮
            b_ov = QPushButton(f"合并导出·{rule.name}")
            b_ov.setProperty("variant", "primary")
            b_ov.setFixedHeight(28)
            b_ov.setToolTip(f"按规则「{rule.name}」合并导出已勾选的发货簿（字段：{field_labels}）")
            b_ov.clicked.connect(lambda _=False, rid=rule.id: self._on_export_checked_books(rid))
            self._overview_rule_btn_layout.addWidget(b_ov)
            self.overview_export_rule_buttons.append(b_ov)

            # 发货簿详情单批次导出按钮
            b_dt = QPushButton(f"导出·{rule.name}")
            b_dt.setProperty("variant", "primary")
            b_dt.setFixedHeight(28)
            b_dt.setToolTip(f"按规则「{rule.name}」导出当前发货簿（字段：{field_labels}）")
            b_dt.clicked.connect(lambda _=False, rid=rule.id: self._on_export_current_book(rid))
            self._detail_rule_btn_layout.addWidget(b_dt)
            self.detail_export_rule_buttons.append(b_dt)

        self._update_selected_books_bar()

    def _on_export_checked_books(self, rule_id: str) -> None:
        keys = sorted(self._checked_book_keys)
        if not keys:
            QMessageBox.information(self, "请先选择发货簿", "请先勾选 1 个或多个发货簿日期时间节点后再导出。")
            return
        self.export_books_with_rule_requested.emit(rule_id, keys)

    def _on_export_current_book(self, rule_id: str) -> None:
        if not self._current_book_batch_id and not self._current_book_completed_at:
            return
        self.export_books_with_rule_requested.emit(
            rule_id, [(self._current_book_completed_at, self._current_book_batch_id)]
        )

    # ------------------------------------------------------------------
    # 搜索、刷新与总览 / 下钻视图切换
    # ------------------------------------------------------------------
    def _on_search_user_edited(self, _text: str) -> None:
        self._search_user_edited = True
        self._search_timer.start()

    def _on_search_text_changed(self, _text: str) -> None:
        if self._search_user_edited:
            self._search_user_edited = False
            return
        self._search_timer.stop()
        self.refresh()

    def _on_clear_global_search(self) -> None:
        self.edt_search.clear()
        self.cb_carrier.setCurrentIndex(0)
        self.refresh()

    def update_page_lookup_maps(
        self,
        tracking_map: dict[str, str],
        carrier_map: dict[str, str],
    ) -> None:
        self._page_tracking_map = dict(tracking_map)
        self._page_carrier_map = dict(carrier_map)

    def _refresh_carrier_combo(self) -> None:
        cur_val = str(self.cb_carrier.currentData() or "")
        carriers = self._history_db.list_completed_carriers()
        self.cb_carrier.blockSignals(True)
        self.cb_carrier.clear()
        self.cb_carrier.addItem("全部快递", "")
        for c in carriers:
            self.cb_carrier.addItem(c, c)
        idx = self.cb_carrier.findData(cur_val)
        self.cb_carrier.setCurrentIndex(idx if idx >= 0 else 0)
        self.cb_carrier.blockSignals(False)

    def refresh(self) -> None:
        self._refresh_carrier_combo()
        kw = self.edt_search.text().strip()
        carrier = str(self.cb_carrier.currentData() or "")
        tf = str(self.cb_time.currentData() or "all")

        self._total_count = self._history_db.count_completed_tasks()
        self._books = self._history_db.list_shipping_books(time_filter=tf, limit=500)
        valid_keys = {(str(b["completed_at"]), str(b["batch_id"])) for b in self._books}
        self._checked_book_keys &= valid_keys

        # 刷新大页面统计
        self.lbl_summary.setText(f"共 {len(self._books)} 个发货簿 · {self._total_count} 张已打印归档面单")

        # 若当前正处于下钻发货簿详情视图，同步刷新该发货簿数据（若该发货簿已被清理则退回总览）
        if self.view_stack.currentIndex() == 1:
            if (self._current_book_completed_at, self._current_book_batch_id) in valid_keys or self._history_db.get_shipping_book_tasks(
                self._current_book_batch_id, self._current_book_completed_at
            ):
                self._reload_current_book_table()
            else:
                self.back_to_overview()

        # 若有全局搜索词或按快递筛选 -> 展示跨批次全局快搜结果（含所属打印归档时间）
        if kw or carrier:
            self.overview_body_stack.setCurrentIndex(1)
            self._tasks = self._history_db.list_completed_tasks(
                keyword=kw,
                carrier=carrier,
                time_filter=tf,
                limit=1000,
            )
            self.lbl_global_search_banner.setText(
                f"全局快搜命中 {len(self._tasks)} / 共 {self._total_count} 张已打印归档面单（已标注所属打印归档时间）"
            )
            self._populate_global_search_table(self._tasks)
        else:
            self.overview_body_stack.setCurrentIndex(0)
            self._tasks = self._history_db.list_completed_tasks(
                keyword="",
                carrier="",
                time_filter=tf,
                limit=1000,
            )
            self._populate_books_table(self._books)

    def _populate_books_table(self, books: Sequence[dict[str, Any]]) -> None:
        self._updating_book_checks = True
        try:
            mono = get_mono_font(11)
            _clear_table_cell_widgets(self.tbl_books, 6)
            self.tbl_books.setRowCount(0)
            self.tbl_books.setRowCount(len(books))
            for r_i, b in enumerate(books):
                cat = str(b.get("completed_at") or "")
                bid = str(b.get("batch_id") or "")
                bkey = (cat, bid)
                checked = bkey in self._checked_book_keys

                it_chk = QTableWidgetItem("")
                it_chk.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                it_chk.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                it_chk.setData(Qt.ItemDataRole.UserRole, bkey)

                it_time = QTableWidgetItem(cat or "—")
                it_time.setFont(get_mono_font(12, bold=True))
                it_time.setForeground(QColor(COLORS["primary"]))
                it_time.setToolTip("点击进入该时间发货簿查看全部面单明细")

                it_bid = QTableWidgetItem(bid or "—")
                it_bid.setFont(mono)

                it_cnt = QTableWidgetItem(f"{int(b.get('item_count') or 0)} 单")
                it_cnt.setFont(mono)
                it_cnt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                it_pr = QTableWidgetItem(str(b.get("printer_name") or "—"))
                it_car = QTableWidgetItem(str(b.get("carrier_summary") or "—"))
                it_act = QTableWidgetItem("")

                for c_i, it in enumerate((it_chk, it_time, it_bid, it_cnt, it_pr, it_car, it_act)):
                    self.tbl_books.setItem(r_i, c_i, it)

                act_wrap = QWidget()
                act_wrap.setStyleSheet("background: transparent;")
                al = QHBoxLayout(act_wrap)
                al.setContentsMargins(6, 4, 6, 4)
                btn_enter = QPushButton("进入发货簿")
                btn_enter.setFixedHeight(26)
                btn_enter.setStyleSheet("padding: 1px 8px; font-size: 11px;")
                btn_enter.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_enter.clicked.connect(lambda _=False, b_id=bid, c_at=cat: self.open_shipping_book(b_id, c_at))
                al.addWidget(btn_enter)
                self.tbl_books.setCellWidget(r_i, 6, act_wrap)
        finally:
            self._updating_book_checks = False
        self._update_selected_books_bar()

    def _populate_global_search_table(self, tasks: Sequence[dict[str, Any]]) -> None:
        mono = get_mono_font(11)
        self.tbl_completed.setRowCount(len(tasks))
        for r_i, t in enumerate(tasks):
            prov = str(t.get("province") or "").strip()
            city = str(t.get("city") or "").strip()
            if prov and city:
                region = prov if prov == city else f"{prov.removesuffix('省').removesuffix('市')} · {city.removesuffix('市')}"
            else:
                region = prov or city or "—"
            orig_ok = bool(t.get("original_exists"))
            orig_status_key = "confirmed" if orig_ok else "cleaned"
            orig_status_txt = "可重打" if orig_ok else "原件已清理"
            print_cnt = max(1, int(t.get("print_count") or 1))

            vals = [
                str(t.get("completed_at") or ""),
                str(t.get("batch_id") or "—"),
                str(t.get("printer_name") or "—"),
                str(t.get("carrier") or "—"),
                str(t.get("tracking_no") or "—"),
                str(t.get("three_seg_code") or "—"),
                region,
                redact_free_text(str(t.get("product_summary") or "")) or "—",
                redact_free_text(str(t.get("order_remark") or "")) or "—",
                f"{print_cnt} 次",
                orig_status_txt,
            ]
            for c_i, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c_i in (0, 1, 4, 5, 9):
                    item.setFont(mono)
                if c_i == 0:
                    item.setForeground(QColor(COLORS["primary"]))
                    item.setData(Qt.ItemDataRole.UserRole, int(t.get("id") or 0))
                if c_i in (3, 9, 10):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if c_i == 7 and v != "—":
                    item.setToolTip(v)
                if c_i == 10:
                    item.setData(Qt.ItemDataRole.UserRole, orig_status_key)
                self.tbl_completed.setItem(r_i, c_i, item)
        self._on_global_selection_changed()

    def _on_book_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_book_checks or item.column() != 0:
            return
        bkey = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(bkey, tuple) or len(bkey) != 2:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._checked_book_keys.add(bkey)
        else:
            self._checked_book_keys.discard(bkey)
        self._update_selected_books_bar()

    def _on_book_cell_clicked(self, row: int, col: int) -> None:
        if col == 0 or col == 6:
            return
        if 0 <= row < len(self._books):
            b = self._books[row]
            self.open_shipping_book(str(b.get("batch_id") or ""), str(b.get("completed_at") or ""))

    def _on_book_cell_double_clicked(self, row: int, col: int) -> None:
        if col == 0:
            return
        if 0 <= row < len(self._books):
            b = self._books[row]
            self.open_shipping_book(str(b.get("batch_id") or ""), str(b.get("completed_at") or ""))

    def _on_toggle_select_all_books(self, checked: bool) -> None:
        self._updating_book_checks = True
        try:
            self._checked_book_keys.clear()
            for r_i, b in enumerate(self._books):
                bkey = (str(b.get("completed_at") or ""), str(b.get("batch_id") or ""))
                if checked:
                    self._checked_book_keys.add(bkey)
                it = self.tbl_books.item(r_i, 0)
                if it is not None:
                    it.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            self._updating_book_checks = False
        self._update_selected_books_bar()

    def set_shipping_book_checked(self, row: int, checked: bool) -> None:
        if not (0 <= row < self.tbl_books.rowCount()):
            return
        it = self.tbl_books.item(row, 0)
        if it is not None:
            it.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def checked_shipping_books(self) -> list[dict[str, Any]]:
        return [
            b
            for b in self._books
            if (str(b.get("completed_at") or ""), str(b.get("batch_id") or "")) in self._checked_book_keys
        ]

    def _update_selected_books_bar(self) -> None:
        sel_books = self.checked_shipping_books()
        n_books = len(sel_books)
        n_items = sum(int(b.get("item_count") or 0) for b in sel_books)
        if n_books > 0:
            self.lbl_selected_books.setText(f"已选 {n_books} 个发货簿（共 {n_items} 单），点击右侧按钮合并导出为一张表")
        else:
            self.lbl_selected_books.setText("勾选 1 个或多个时间节点可合并导出为同一张表格")
        for btn in self.overview_export_rule_buttons:
            btn.setEnabled(n_books > 0)
        self.chk_select_all_books.blockSignals(True)
        self.chk_select_all_books.setChecked(bool(self._books) and n_books == len(self._books))
        self.chk_select_all_books.blockSignals(False)

    # ------------------------------------------------------------------
    # 下钻进入指定日期时间的发货簿（含严格页内可见信息局部搜索）
    # ------------------------------------------------------------------
    def open_shipping_book(self, batch_id: str, completed_at: str = "") -> None:
        self._current_book_batch_id = str(batch_id or "").strip()
        self._current_book_completed_at = str(completed_at or "").strip()
        self.edt_book_search.blockSignals(True)
        self.edt_book_search.clear()
        self.edt_book_search.blockSignals(False)
        self._reload_current_book_table()
        self.view_stack.setCurrentIndex(1)

    def back_to_overview(self) -> None:
        self.view_stack.setCurrentIndex(0)

    def _reload_current_book_table(self) -> None:
        self._book_tasks = self._history_db.get_shipping_book_tasks(
            self._current_book_batch_id, self._current_book_completed_at
        )
        if self._book_tasks:
            self._current_book_printer = str(self._book_tasks[0].get("printer_name") or "")
            if not self._current_book_completed_at:
                self._current_book_completed_at = str(self._book_tasks[0].get("completed_at") or "")
        title_ts = self._current_book_completed_at or "发货簿"
        self.lbl_book_breadcrumb.setText(f"发货簿：{title_ts}（共 {len(self._book_tasks)} 单）")
        self.lbl_book_meta.setText(
            f"批次：{self._current_book_batch_id or '—'}  ·  打印机：{self._current_book_printer or '—'}"
        )

        mono = get_mono_font(11)
        self.tbl_book_tasks.setRowCount(len(self._book_tasks))
        for r_i, t in enumerate(self._book_tasks):
            prov = str(t.get("province") or "").strip()
            city = str(t.get("city") or "").strip()
            if prov and city:
                region = prov if prov == city else f"{prov.removesuffix('省').removesuffix('市')} · {city.removesuffix('市')}"
            else:
                region = prov or city or "—"
            orig_ok = bool(t.get("original_exists"))
            orig_status_key = "confirmed" if orig_ok else "cleaned"
            orig_status_txt = "可重打" if orig_ok else "原件已清理"
            print_cnt = max(1, int(t.get("print_count") or 1))

            vals = [
                str(r_i + 1),
                str(t.get("carrier") or "—"),
                str(t.get("tracking_no") or "—"),
                str(t.get("three_seg_code") or "—"),
                region,
                redact_free_text(str(t.get("product_summary") or "")) or "—",
                redact_free_text(str(t.get("order_remark") or "")) or "—",
                f"{print_cnt} 次",
                orig_status_txt,
            ]
            for c_i, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c_i in (0, 2, 3, 7):
                    item.setFont(mono)
                if c_i in (0, 1, 7, 8):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if c_i == 0:
                    item.setData(Qt.ItemDataRole.UserRole, int(t.get("id") or 0))
                if c_i == 5 and v != "—":
                    item.setToolTip(v)
                if c_i == 8:
                    item.setData(Qt.ItemDataRole.UserRole, orig_status_key)
                self.tbl_book_tasks.setItem(r_i, c_i, item)
            self.tbl_book_tasks.setRowHidden(r_i, False)

        for btn in self.detail_export_rule_buttons:
            btn.setEnabled(bool(self._book_tasks))
        self._apply_book_local_filter(self.edt_book_search.text())
        self._on_book_selection_changed()

    def _apply_book_local_filter(self, query: str) -> None:
        """严格限定页内搜索：仅过滤当前发货簿表格中实际展示出来的可见单元格文本！

        - 绝不跨其他发货簿搜索；
        - 绝不匹配未在当前表格显示的隐藏列或内部字段（如 page_id / file_hash / source_path / PII）。
        """
        tokens = [tok for tok in (query or "").strip().lower().split() if tok]
        total = self.tbl_book_tasks.rowCount()
        col_cnt = self.tbl_book_tasks.columnCount()
        visible_cols = [c for c in range(col_cnt) if not self.tbl_book_tasks.isColumnHidden(c)]

        shown = 0
        for r in range(total):
            if not tokens:
                self.tbl_book_tasks.setRowHidden(r, False)
                shown += 1
                continue
            visible_texts: list[str] = []
            for c in visible_cols:
                it = self.tbl_book_tasks.item(r, c)
                if it is not None:
                    txt = it.text().strip()
                    if txt and txt != "—":
                        visible_texts.append(txt)
            haystack = " ".join(visible_texts).lower()
            matched = all(tok in haystack for tok in tokens)
            self.tbl_book_tasks.setRowHidden(r, not matched)
            if matched:
                shown += 1

        self.lbl_book_match.setText(f"显示 {shown} / 共 {total} 单")

    def visible_book_task_rows(self) -> list[dict[str, Any]]:
        """返回当前发货簿详情页中未被页内搜索隐藏的行数据列表（便于自动化测试断言）。"""
        out: list[dict[str, Any]] = []
        for r in range(self.tbl_book_tasks.rowCount()):
            if not self.tbl_book_tasks.isRowHidden(r) and r < len(self._book_tasks):
                out.append(self._book_tasks[r])
        return out

    # ------------------------------------------------------------------
    # 选择集与右键菜单（全局搜索结果 & 单发货簿明细共用）
    # ------------------------------------------------------------------
    def _selected_rows_from_table(self, table: QTableWidget, backing: list[dict[str, Any]]) -> list[dict[str, Any]]:
        sel_rows = sorted(
            {
                idx.row()
                for idx in table.selectionModel().selectedRows()
                if not table.isRowHidden(idx.row())
            }
        )
        return [backing[r] for r in sel_rows if 0 <= r < len(backing)]

    def selected_tasks(self) -> list[dict[str, Any]]:
        if self.view_stack.currentIndex() == 1:
            return self._selected_rows_from_table(self.tbl_book_tasks, self._book_tasks)
        return self._selected_rows_from_table(self.tbl_completed, self._tasks)

    def selected_task_ids(self) -> list[int]:
        return [int(t["id"]) for t in self.selected_tasks() if int(t.get("id") or 0) > 0]

    def current_tasks(self) -> list[dict[str, Any]]:
        if self.view_stack.currentIndex() == 1:
            return list(self._book_tasks)
        return list(self._tasks)

    def _on_global_selection_changed(self) -> None:
        sel = self._selected_rows_from_table(self.tbl_completed, self._tasks)
        self.btn_reprint_selected.setEnabled(bool(sel))
        self.btn_reprint_selected.setText(
            f"重打选中的 {len(sel)} 张面单…" if len(sel) > 1 else "重打选中面单…"
        )

    def _on_book_selection_changed(self) -> None:
        sel = self._selected_rows_from_table(self.tbl_book_tasks, self._book_tasks)
        self.btn_book_reprint.setEnabled(bool(sel))
        self.btn_book_reprint.setText(
            f"重打选中的 {len(sel)} 张面单…" if len(sel) > 1 else "重打选中面单…"
        )

    def _on_reprint_selected_clicked(self) -> None:
        sel = self._selected_rows_from_table(self.tbl_completed, self._tasks)
        ids = [int(t["id"]) for t in sel if int(t.get("id") or 0) > 0]
        if ids:
            self.reprint_tasks_requested.emit(ids)

    def _on_book_reprint_clicked(self) -> None:
        sel = self._selected_rows_from_table(self.tbl_book_tasks, self._book_tasks)
        ids = [int(t["id"]) for t in sel if int(t.get("id") or 0) > 0]
        if ids:
            self.reprint_tasks_requested.emit(ids)

    def _on_global_row_double_clicked(self, row: int, _col: int) -> None:
        if 0 <= row < len(self._tasks):
            t = self._tasks[row]
            self.open_shipping_book(str(t.get("batch_id") or ""), str(t.get("completed_at") or ""))

    def build_context_menu(self, selected: Sequence[dict[str, Any]], *, allow_enter_book: bool = False) -> QMenu:
        """构建已打印归档面单右键上下文菜单（支持单选与多选，便于自动化 GUI 测试断言）。"""
        menu = QMenu(self)
        sel = list(selected)
        if not sel:
            return menu
        ids = [int(t["id"]) for t in sel if int(t.get("id") or 0) > 0]

        if allow_enter_book and len(sel) == 1:
            cat = str(sel[0].get("completed_at") or "")
            bid = str(sel[0].get("batch_id") or "")
            act_enter = QAction(f"进入该时间发货簿（{cat or bid}）", menu)
            act_enter.triggered.connect(lambda _=False, b=bid, c=cat: self.open_shipping_book(b, c))
            menu.addAction(act_enter)
            menu.addSeparator()

        reprint_label = f"重新打印选中的 {len(ids)} 张面单…" if len(ids) > 1 else "重新打印此面单…"
        act_reprint = QAction(reprint_label, menu)
        act_reprint.triggered.connect(lambda _=False, tids=ids: self.reprint_tasks_requested.emit(tids))
        menu.addAction(act_reprint)

        tns = [str(t.get("tracking_no") or "").strip() for t in sel if str(t.get("tracking_no") or "").strip()]
        act_copy = QAction("复制运单号" if len(tns) <= 1 else f"复制选中的 {len(tns)} 个运单号", menu)
        act_copy.setEnabled(bool(tns))
        act_copy.triggered.connect(lambda _=False, items=tns: self._copy_trackings(items))
        menu.addAction(act_copy)

        menu.addSeparator()

        restore_label = f"移回待打工作台（{len(ids)} 张）" if len(ids) > 1 else "移回待打工作台"
        act_restore = QAction(restore_label, menu)
        act_restore.triggered.connect(lambda _=False, tids=ids: self.restore_tasks_requested.emit(tids))
        menu.addAction(act_restore)

        if len(sel) == 1:
            bid = str(sel[0].get("batch_id") or "").strip()
            if bid:
                menu.addSeparator()
                act_misprint = QAction("所属批次错打处理（回退 / 重打）…", menu)
                act_misprint.triggered.connect(lambda _=False, b=bid: self.misprint_batch_requested.emit(b))
                menu.addAction(act_misprint)

        return menu

    def _on_global_table_context_menu(self, pos: QPoint) -> None:
        item = self.tbl_completed.itemAt(pos)
        if item is not None:
            row = item.row()
            selected_rows = {idx.row() for idx in self.tbl_completed.selectionModel().selectedRows()}
            if row not in selected_rows:
                self.tbl_completed.clearSelection()
                self.tbl_completed.selectRow(row)
        sel = self._selected_rows_from_table(self.tbl_completed, self._tasks)
        if not sel:
            return
        menu = self.build_context_menu(sel, allow_enter_book=True)
        menu.exec(self.tbl_completed.viewport().mapToGlobal(pos))

    def _on_book_table_context_menu(self, pos: QPoint) -> None:
        item = self.tbl_book_tasks.itemAt(pos)
        if item is not None:
            row = item.row()
            selected_rows = {idx.row() for idx in self.tbl_book_tasks.selectionModel().selectedRows()}
            if row not in selected_rows:
                self.tbl_book_tasks.clearSelection()
                self.tbl_book_tasks.selectRow(row)
        sel = self._selected_rows_from_table(self.tbl_book_tasks, self._book_tasks)
        if not sel:
            return
        menu = self.build_context_menu(sel, allow_enter_book=False)
        menu.exec(self.tbl_book_tasks.viewport().mapToGlobal(pos))

    def _copy_trackings(self, tracking_nos: Sequence[str]) -> None:
        text = "\n".join(tracking_nos)
        if not text:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self.tracking_copied.emit(tracking_nos[0] if len(tracking_nos) == 1 else f"{len(tracking_nos)} 个运单号")


# ---------------------------------------------------------------------------
# 3. SettingsPage — 设备与设置
# ---------------------------------------------------------------------------
class SettingsPage(QWidget):
    """设备与设置页：顶部双分段导航「设备与偏好设置 | 操作日志与批次对账」。"""

    install_virtual_requested = Signal()
    open_wizard_requested = Signal()
    uninstall_virtual_requested = Signal()
    refresh_printers_requested = Signal()
    check_printer_status_requested = Signal(str)  # printer_name
    printer_selection_changed = Signal(str)
    save_print_settings_requested = Signal(str, object, bool)  # (printer_name, PrinterPrintSettings, ocr_enabled)
    print_calibration_requested = Signal(str, object)  # (printer_name, PrinterPrintSettings)
    preferences_changed = Signal(dict)
    autostart_toggled = Signal(bool)
    cleanup_originals_requested = Signal(int)  # retention_days
    cleanup_all_history_requested = Signal()  # 清理全部历史记录（需输入「确认」）
    export_sample_pack_requested = Signal()
    column_visibility_changed = Signal(int, bool)  # (logical_col, visible)
    reset_table_columns_requested = Signal()
    # 操作日志与批次对账动作信号
    refresh_batch_reconcile_requested = Signal(str)  # batch_id
    misprint_batch_requested = Signal(str)  # batch_id
    reconcile_unknown_requested = Signal()
    export_batches_requested = Signal()
    export_rules_changed = Signal(list)  # list[ExportRule]
    # 数据与文件保存目录管理信号
    change_storage_dir_requested = Signal(bool)  # migrate_existing
    open_storage_dir_requested = Signal()
    reset_storage_dir_requested = Signal(bool)  # migrate_existing
    # OCR 快识别增强包探测信号
    ocr_probe_requested = Signal()

    def __init__(
        self,
        expected_spool_dir: Path,
        parent: QWidget | None = None,
        *,
        tcp_host: str = DEFAULT_TCP_HOST,
        tcp_port: int = DEFAULT_TCP_PORT,
        history_db: HistoryDB | None = None,
    ):
        super().__init__(parent)
        self._expected_spool_dir = Path(expected_spool_dir).resolve()
        self._tcp_host = tcp_host
        self._tcp_port = int(tcp_port)
        self._history_db: HistoryDB | None = history_db
        self._op_logs: list[dict[str, Any]] = []
        self._log_category: str = "all"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 顶部固定分段导航栏（设备与偏好设置 | 操作日志与批次对账）
        top_nav = QFrame()
        top_nav.setObjectName("SettingsTopBar")
        top_nav.setStyleSheet(
            f"QFrame#SettingsTopBar {{ background: {COLORS['surface']}; border-bottom: 1px solid {COLORS['border']}; }}"
        )
        tn_lay = QHBoxLayout(top_nav)
        tn_lay.setContentsMargins(16, 10, 16, 10)
        tn_lay.setSpacing(10)

        title = QLabel("设备与设置")
        title.setProperty("role", "view-title")
        title.setStyleSheet("border: none; background: transparent;")
        tn_lay.addWidget(title)
        tn_lay.addSpacing(8)

        self._tab_btn_group = QButtonGroup(self)
        self._tab_btn_group.setExclusive(True)

        self.btn_tab_device = QPushButton("设备与偏好设置")
        self.btn_tab_device.setProperty("toggle-pill", "true")
        self.btn_tab_device.setCheckable(True)
        self.btn_tab_device.setChecked(True)
        self.btn_tab_device.setFixedHeight(28)
        self.btn_tab_device.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tab_device.clicked.connect(lambda: self.switch_tab(0))

        self.btn_tab_logs = QPushButton("操作日志与批次对账")
        self.btn_tab_logs.setProperty("toggle-pill", "true")
        self.btn_tab_logs.setCheckable(True)
        self.btn_tab_logs.setFixedHeight(28)
        self.btn_tab_logs.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tab_logs.clicked.connect(lambda: self.switch_tab(1))

        self._tab_btn_group.addButton(self.btn_tab_device, 0)
        self._tab_btn_group.addButton(self.btn_tab_logs, 1)
        tn_lay.addWidget(self.btn_tab_device)
        tn_lay.addWidget(self.btn_tab_logs)
        tn_lay.addStretch(1)
        outer.addWidget(top_nav)

        # 双子页堆叠容器
        self.tab_stack = QStackedWidget()
        outer.addWidget(self.tab_stack, stretch=1)

        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(16, 14, 16, 18)
        root.setSpacing(12)

        # 卡片 1：虚拟打印队列卡片（整齐键值表单对齐）
        vp_card = QFrame()
        vp_card.setProperty("card", "true")
        vp_lay = QVBoxLayout(vp_card)
        vp_lay.setContentsMargins(16, 14, 16, 14)
        vp_lay.setSpacing(10)

        vp_top = QHBoxLayout()
        lbl_vp_t = QLabel(f"虚拟打印网关（{VIRTUAL_PRINTER_NAME}）")
        lbl_vp_t.setProperty("role", "section-title")
        lbl_vp_t.setStyleSheet("border: none;")
        self.lbl_vp_badge = QLabel("检测中")
        self.lbl_vp_badge.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {COLORS['slate']};"
            f"background: {COLORS['slate_bg']}; border: 1px solid {COLORS['slate_border']};"
            "border-radius: 10px; padding: 2px 10px;"
        )
        vp_top.addWidget(lbl_vp_t)
        vp_top.addStretch(1)
        vp_top.addWidget(self.lbl_vp_badge)
        vp_lay.addLayout(vp_top)

        def _make_kv_key(text: str) -> QLabel:
            k = QLabel(text)
            k.setFixedWidth(96)
            k.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            k.setStyleSheet(f"color: {COLORS['ink_muted']}; font-size: 12px; font-weight: 500; border: none; background: transparent;")
            return k

        vp_kv = QFrame()
        vp_kv.setObjectName("VpStatusKvBox")
        vp_kv.setStyleSheet(
            f"QFrame#VpStatusKvBox {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        vp_form = QFormLayout(vp_kv)
        vp_form.setContentsMargins(12, 10, 12, 10)
        vp_form.setHorizontalSpacing(12)
        vp_form.setVerticalSpacing(6)
        vp_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.lbl_vp_detail = QLabel("正在读取虚拟打印网关与本地 TCP 拦截通道状态…")
        self.lbl_vp_detail.setWordWrap(True)
        self.lbl_vp_detail.setStyleSheet(f"color: {COLORS['ink_primary']}; font-size: 12px; border: none; background: transparent;")

        self.lbl_vp_channel = QLabel(
            f"{self._tcp_host}:{self._tcp_port} 本地 TCP 拦截通道（RAW · 端口 {make_tcp_port_name(self._tcp_port)}）"
        )
        self.lbl_vp_channel.setWordWrap(True)
        self.lbl_vp_channel.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )
        # 向后兼容旧属性引用
        self.lbl_vp_spool = self.lbl_vp_channel

        lbl_protect = QLabel(
            "正式模式只在本机收单，不自动出纸。新电脑请点安装或修复，"
            "授权后选择「聚合单打印助手」发送面单。"
        )
        lbl_protect.setWordWrap(True)
        lbl_protect.setStyleSheet(f"font-size: 12px; color: {COLORS['emerald']}; border: none; background: transparent;")

        vp_form.addRow(_make_kv_key("运行状态"), self.lbl_vp_detail)
        vp_form.addRow(_make_kv_key("本地拦截通道"), self.lbl_vp_channel)
        vp_form.addRow(_make_kv_key("打印保护"), lbl_protect)
        vp_lay.addWidget(vp_kv)

        vp_btns = QHBoxLayout()
        vp_btns.setSpacing(8)
        self.btn_install_vp = QPushButton("一键安装 / 修复虚拟打印机")
        self.btn_install_vp.setProperty("variant", "primary")
        self.btn_install_vp.clicked.connect(self.install_virtual_requested.emit)

        self.btn_rerun_wizard = QPushButton("重跑部署引导")
        self.btn_rerun_wizard.clicked.connect(self.open_wizard_requested.emit)

        self.btn_uninstall_vp = QPushButton("安全卸载本程序虚拟打印机")
        self.btn_uninstall_vp.setProperty("variant", "danger-soft")
        self.btn_uninstall_vp.clicked.connect(self.uninstall_virtual_requested.emit)

        vp_btns.addWidget(self.btn_install_vp)
        vp_btns.addWidget(self.btn_rerun_wizard)
        vp_btns.addStretch(1)
        vp_btns.addWidget(self.btn_uninstall_vp)
        vp_lay.addLayout(vp_btns)
        root.addWidget(vp_card)

        # 卡片 2：真实热敏打印机参数配置（严格网格左对齐）
        pr_card = QFrame()
        pr_card.setProperty("card", "true")
        pr_lay = QVBoxLayout(pr_card)
        pr_lay.setContentsMargins(16, 14, 16, 14)
        pr_lay.setSpacing(10)

        pr_top = QHBoxLayout()
        lbl_pr_t = QLabel("热敏打印机")
        lbl_pr_t.setToolTip("每台打印机单独保存参数")
        lbl_pr_t.setProperty("role", "section-title")
        lbl_pr_t.setStyleSheet("border: none;")
        self.cb_printer = QComboBox()
        self.cb_printer.setMinimumWidth(150)
        self.cb_printer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cb_printer.setFixedHeight(28)
        self.cb_printer.currentTextChanged.connect(self.printer_selection_changed.emit)
        btn_ref_pr = QPushButton("刷新列表")
        btn_ref_pr.setFixedHeight(28)
        btn_ref_pr.clicked.connect(self.refresh_printers_requested.emit)
        self.btn_check_printer = QPushButton("检测状态")
        self.btn_check_printer.setFixedHeight(28)
        self.btn_check_printer.setToolTip("通过 Win32 GetPrinterW 实时检测目标热敏机是否缺纸、开盖、卡纸或离线")
        self.btn_check_printer.clicked.connect(
            lambda: self.check_printer_status_requested.emit(self.cb_printer.currentText().strip())
        )
        pr_top.addWidget(lbl_pr_t)
        pr_top.addWidget(self.cb_printer,1)
        pr_top.addWidget(self.btn_check_printer)
        pr_top.addWidget(btn_ref_pr)
        pr_lay.addLayout(pr_top)

        self.lbl_printer_health = QLabel("")
        self.lbl_printer_health.setWordWrap(True)
        self.lbl_printer_health.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )
        self.lbl_printer_health.hide()
        pr_lay.addWidget(self.lbl_printer_health)

        def _grid_label(text: str, width: int | None = None) -> QLabel:
            lbl = QLabel(text)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            if width is not None:
                lbl.setFixedWidth(width)
            lbl.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 12px; border: none; background: transparent;")
            return lbl

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(5, 1)

        self.cb_paper = QComboBox()
        self.cb_paper.setFixedHeight(30)
        for key, label, _, _ in PAPER_PRESETS:
            self.cb_paper.addItem(label, key)
        self.cb_paper.currentIndexChanged.connect(self._on_paper_preset_changed)

        self.sp_width = QDoubleSpinBox()
        self.sp_width.setFixedHeight(30)
        self.sp_width.setRange(20.0, 300.0)
        self.sp_width.setDecimals(1)
        self.sp_width.setSuffix(" mm")

        self.sp_height = QDoubleSpinBox()
        self.sp_height.setFixedHeight(30)
        self.sp_height.setRange(20.0, 400.0)
        self.sp_height.setDecimals(1)
        self.sp_height.setSuffix(" mm")

        grid.addWidget(_grid_label("纸张规格", 72), 0, 0)
        grid.addWidget(self.cb_paper, 0, 1)
        grid.addWidget(_grid_label("宽度", 48), 0, 2)
        grid.addWidget(self.sp_width, 0, 3)
        grid.addWidget(_grid_label("高度", 56), 0, 4)
        grid.addWidget(self.sp_height, 0, 5)

        self.cb_orient = QComboBox()
        self.cb_orient.setFixedHeight(30)
        self.cb_orient.addItem("纵向 (Portrait)", "portrait")
        self.cb_orient.addItem("横向 (Landscape)", "landscape")

        self.cb_scale = QComboBox()
        self.cb_scale.setFixedHeight(30)
        self.cb_scale.addItem("按原尺寸打印", "actual")
        self.cb_scale.addItem("自适应缩放至纸张", "fit")

        self.sp_copies = QSpinBox()
        self.sp_copies.setFixedHeight(30)
        self.sp_copies.setRange(1, 99)
        self.sp_copies.setSuffix(" 份")

        grid.addWidget(_grid_label("打印方向", 72), 1, 0)
        grid.addWidget(self.cb_orient, 1, 1)
        grid.addWidget(_grid_label("缩放", 48), 1, 2)
        grid.addWidget(self.cb_scale, 1, 3)
        grid.addWidget(_grid_label("打印份数", 56), 1, 4)
        grid.addWidget(self.sp_copies, 1, 5)

        self.sp_off_x = QDoubleSpinBox()
        self.sp_off_x.setFixedHeight(30)
        self.sp_off_x.setRange(-30.0, 30.0)
        self.sp_off_x.setSingleStep(0.5)
        self.sp_off_x.setSuffix(" mm")

        self.sp_off_y = QDoubleSpinBox()
        self.sp_off_y.setFixedHeight(30)
        self.sp_off_y.setRange(-30.0, 30.0)
        self.sp_off_y.setSingleStep(0.5)
        self.sp_off_y.setSuffix(" mm")

        self.cb_dpi = QComboBox()
        self.cb_dpi.setFixedHeight(30)
        self.cb_dpi.addItem("203 DPI", 203)
        self.cb_dpi.addItem("300 DPI", 300)

        grid.addWidget(_grid_label("X 偏移", 72), 2, 0)
        grid.addWidget(self.sp_off_x, 2, 1)
        grid.addWidget(_grid_label("Y 偏移", 48), 2, 2)
        grid.addWidget(self.sp_off_y, 2, 3)
        grid.addWidget(_grid_label("GDI DPI", 56), 2, 4)
        grid.addWidget(self.cb_dpi, 2, 5)

        self.chk_gdi = QCheckBox("启用 GDI 兼容通道（老旧热敏驱动防偏位/白纸，单次几何变换绝不双重偏移）")
        grid.addWidget(self.chk_gdi, 3, 1, 1, 5)

        # OCR 快识别增强包状态与开关（仅在缺商品/缺省市且含位图或转曲字形时按需触发，矢量单 0 减速）
        ocr_box = QFrame()
        ocr_box.setStyleSheet(
            f"QFrame {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        ocr_lay = QVBoxLayout(ocr_box)
        ocr_lay.setContentsMargins(10, 8, 10, 8)
        ocr_lay.setSpacing(6)

        ocr_top = QHBoxLayout()
        ocr_top.setSpacing(8)
        self.chk_ocr = QCheckBox("启用 OCR 快识别增强包（仅对 Win10 纯图/混合面单补齐商品与省市，正常矢量单 0 减速）")
        self.chk_ocr.setStyleSheet("border: none; background: transparent;")
        self.btn_probe_ocr = QPushButton("一键检测 OCR")
        self.btn_probe_ocr.setFixedHeight(26)
        self.btn_probe_ocr.clicked.connect(self.ocr_probe_requested.emit)
        ocr_top.addWidget(self.chk_ocr, stretch=1)
        ocr_top.addWidget(self.btn_probe_ocr)
        ocr_lay.addLayout(ocr_top)

        self.lbl_ocr_status = QLabel("")
        self.lbl_ocr_status.setWordWrap(True)
        self.lbl_ocr_status.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )
        ocr_lay.addWidget(self.lbl_ocr_status)
        self.refresh_ocr_status()

        grid.addWidget(ocr_box, 4, 1, 1, 5)
        pr_lay.addLayout(grid)

        pr_btns = QHBoxLayout()
        self.btn_cal = QPushButton("打印 10mm 校准页")
        self.btn_cal.clicked.connect(self._on_calibration_clicked)
        self.btn_save_pr = QPushButton("保存当前打印机设置")
        self.btn_save_pr.setProperty("variant", "primary")
        self.btn_save_pr.clicked.connect(self._on_save_printer_settings)
        pr_btns.addWidget(self.btn_cal)
        pr_btns.addStretch(1)
        pr_btns.addWidget(self.btn_save_pr)
        pr_lay.addLayout(pr_btns)
        root.addWidget(pr_card)

        # 卡片 3：表格列显示与顺序配置（与主表格表头右键菜单双向实时同步）
        col_card = QFrame()
        col_card.setProperty("card", "true")
        col_lay = QVBoxLayout(col_card)
        col_lay.setContentsMargins(16, 14, 16, 14)
        col_lay.setSpacing(10)

        col_top = QHBoxLayout()
        lbl_col_t = QLabel("表格列显示与顺序")
        lbl_col_t.setProperty("role", "section-title")
        lbl_col_t.setStyleSheet("border: none;")
        self.btn_reset_table_columns = QPushButton("恢复默认列显示与顺序")
        self.btn_reset_table_columns.setFixedHeight(28)
        self.btn_reset_table_columns.clicked.connect(self.reset_table_columns_requested.emit)
        col_top.addWidget(lbl_col_t)
        col_top.addStretch(1)
        col_top.addWidget(self.btn_reset_table_columns)
        col_lay.addLayout(col_top)

        lbl_col_hint = QLabel(
            "勾选在「面单工作台」主表格中显示的列；「选/序」「快递」「运单号」「AI 状态」为必显列不可取消。"
            "也可在工作台表头右键快速隐藏列，或按住业务列头左右拖动自由调整列顺序（实时持久化生效）。"
        )
        lbl_col_hint.setWordWrap(True)
        lbl_col_hint.setStyleSheet(
            f"color: {COLORS['ink_secondary']}; font-size: 11px; border: none; background: transparent;"
        )
        col_lay.addWidget(lbl_col_hint)

        col_box = QFrame()
        col_box.setObjectName("TableColumnsGridBox")
        col_box.setStyleSheet(
            f"QFrame#TableColumnsGridBox {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        col_grid = QGridLayout(col_box)
        col_grid.setContentsMargins(12, 10, 12, 10)
        col_grid.setHorizontalSpacing(18)
        col_grid.setVerticalSpacing(8)

        self.column_checkboxes: dict[int, QCheckBox] = {}
        for col_idx, col_name in enumerate(TABLE_COLUMNS):
            is_req = col_idx in REQUIRED_VISIBLE_COLUMNS
            cb = QCheckBox(f"{col_name}（必显）" if is_req else col_name)
            cb.setChecked(True)
            cb.setStyleSheet("background: transparent;")
            if is_req:
                cb.setEnabled(False)
                cb.setToolTip(f"「{col_name}」为必显列，不可隐藏")
            else:
                cb.toggled.connect(
                    lambda checked, c=col_idx: self.column_visibility_changed.emit(c, bool(checked))
                )
            self.column_checkboxes[col_idx] = cb
            col_grid.addWidget(cb, col_idx // 3, col_idx % 3)

        col_lay.addWidget(col_box)
        root.addWidget(col_card)

        # 卡片 3.5：导出设置（最多 2 套自定义命名导出规则，名称 ≤ 5 字，严格零 PII 安全字段）
        exp_card = QFrame()
        exp_card.setProperty("card", "true")
        exp_lay = QVBoxLayout(exp_card)
        exp_lay.setContentsMargins(16, 14, 16, 14)
        exp_lay.setSpacing(10)

        exp_top = QHBoxLayout()
        lbl_exp_t = QLabel("导出设置（自定义导出规则 · 最多 2 个 · 名称 ≤ 5 字）")
        lbl_exp_t.setProperty("role", "section-title")
        lbl_exp_t.setStyleSheet("border: none;")
        self.lbl_export_rules_count = QLabel("0 / 2 个规则")
        self.lbl_export_rules_count.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 11px; font-weight: 600;"
            f"color: {COLORS['primary']}; background: {COLORS['primary_soft']};"
            f"border: 1px solid {COLORS['primary_border']}; border-radius: 9px; padding: 1px 8px;"
        )
        self.btn_add_export_rule = QPushButton("+ 新增导出规则")
        self.btn_add_export_rule.setFixedHeight(28)
        self.btn_add_export_rule.clicked.connect(self._on_add_export_rule_clicked)

        self.btn_save_export_rules = QPushButton("保存导出规则")
        self.btn_save_export_rules.setProperty("variant", "primary")
        self.btn_save_export_rules.setFixedHeight(28)
        self.btn_save_export_rules.clicked.connect(self._on_save_export_rules_clicked)

        exp_top.addWidget(lbl_exp_t)
        exp_top.addSpacing(8)
        exp_top.addWidget(self.lbl_export_rules_count)
        exp_top.addStretch(1)
        exp_top.addWidget(self.btn_add_export_rule)
        exp_top.addWidget(self.btn_save_export_rules)
        exp_lay.addLayout(exp_top)

        lbl_exp_hint = QLabel(
            "最多配置 2 套快捷导出规则（每套名称不超过 5 个字，如「揽收信息」「发货信息」），保存后立即在主工作台原界面与打印台账同步展示，"
            "所有规则变更与导出操作均记入操作日志；地址列严格仅输出省/市，绝不泄露个人隐私。"
        )
        lbl_exp_hint.setWordWrap(True)
        lbl_exp_hint.setStyleSheet(
            f"color: {COLORS['ink_secondary']}; font-size: 11px; border: none; background: transparent;"
        )
        exp_lay.addWidget(lbl_exp_hint)

        self._export_rules_container = QVBoxLayout()
        self._export_rules_container.setContentsMargins(0, 0, 0, 0)
        self._export_rules_container.setSpacing(8)
        self._export_rule_editors: list[dict[str, Any]] = []
        exp_lay.addLayout(self._export_rules_container)
        root.addWidget(exp_card)

        # 卡片 3.8：数据与文件保存位置（全链路非 C 盘隔离 + 一键切换其他盘 + 自动迁移）
        storage_card = QFrame()
        storage_card.setProperty("card", "true")
        st_lay = QVBoxLayout(storage_card)
        st_lay.setContentsMargins(16, 14, 16, 14)
        st_lay.setSpacing(10)

        st_top = QHBoxLayout()
        lbl_st_t = QLabel("数据与文件保存位置")
        lbl_st_t.setProperty("role", "section-title")
        lbl_st_t.setStyleSheet("border: none;")
        self.lbl_storage_badge = QLabel("非 C 盘 · 安全")
        self.lbl_storage_badge.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {COLORS['emerald']};"
            f"background: {COLORS['emerald_bg']}; border: 1px solid {COLORS['emerald_border']};"
            "border-radius: 10px; padding: 2px 10px;"
        )
        st_top.addWidget(lbl_st_t)
        st_top.addStretch(1)
        st_top.addWidget(self.lbl_storage_badge)
        st_lay.addLayout(st_top)

        st_kv = QFrame()
        st_kv.setObjectName("StorageLocationKvBox")
        st_kv.setStyleSheet(
            f"QFrame#StorageLocationKvBox {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        st_form = QFormLayout(st_kv)
        st_form.setContentsMargins(12, 10, 12, 10)
        st_form.setHorizontalSpacing(12)
        st_form.setVerticalSpacing(6)
        st_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.lbl_storage_dir = QLabel("正在读取当前保存目录与磁盘剩余空间…")
        self.lbl_storage_dir.setWordWrap(True)
        self.lbl_storage_dir.setStyleSheet(
            f"font-family: 'Cascadia Mono', 'Consolas', monospace; font-size: 12px; font-weight: 600; color: {COLORS['ink_primary']}; border: none; background: transparent;"
        )

        self.lbl_storage_scope = QLabel(
            "面单原件 (inbox)、历史库 (data)、日志 (logs)、默认导出 (exports) 与运行时临时缓存 (tmp) 均统一落盘至上述目录，绝不占用系统 C 盘。"
        )
        self.lbl_storage_scope.setWordWrap(True)
        self.lbl_storage_scope.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )

        self.lbl_storage_mode = QLabel("默认（程序所在盘目录）")
        self.lbl_storage_mode.setWordWrap(True)
        self.lbl_storage_mode.setStyleSheet(
            f"font-size: 11px; color: {COLORS['ink_secondary']}; border: none; background: transparent;"
        )

        st_form.addRow(_make_kv_key("当前保存目录"), self.lbl_storage_dir)
        st_form.addRow(_make_kv_key("数据位置"), self.lbl_storage_scope)
        st_form.addRow(_make_kv_key("保存模式"), self.lbl_storage_mode)
        st_lay.addWidget(st_kv)

        self.chk_storage_migrate = QCheckBox(
            "自动复制迁移现有面单 / 历史库 / 日志到新目录（安全复制，保留原目录文件不删除）"
        )
        self.chk_storage_migrate.setChecked(True)
        self.chk_storage_migrate.setStyleSheet("background: transparent;")
        st_lay.addWidget(self.chk_storage_migrate)

        st_btns = QHBoxLayout()
        st_btns.setSpacing(8)
        self.btn_change_storage_dir = QPushButton("切换保存目录到其他盘...")
        self.btn_change_storage_dir.setProperty("variant", "primary")
        self.btn_change_storage_dir.setFixedHeight(30)
        self.btn_change_storage_dir.clicked.connect(
            lambda: self.change_storage_dir_requested.emit(self.chk_storage_migrate.isChecked())
        )

        self.btn_open_storage_dir = QPushButton("打开保存目录")
        self.btn_open_storage_dir.setFixedHeight(30)
        self.btn_open_storage_dir.clicked.connect(self.open_storage_dir_requested.emit)

        self.btn_reset_storage_dir = QPushButton("恢复默认（程序所在盘目录）")
        self.btn_reset_storage_dir.setFixedHeight(30)
        self.btn_reset_storage_dir.clicked.connect(
            lambda: self.reset_storage_dir_requested.emit(self.chk_storage_migrate.isChecked())
        )

        st_btns.addWidget(self.btn_change_storage_dir)
        st_btns.addWidget(self.btn_open_storage_dir)
        st_btns.addStretch(1)
        st_btns.addWidget(self.btn_reset_storage_dir)
        st_lay.addLayout(st_btns)
        root.addWidget(storage_card)

        # 卡片 4：系统偏好与运维
        pref_card = QFrame()
        pref_card.setProperty("card", "true")
        pf_lay = QVBoxLayout(pref_card)
        pf_lay.setContentsMargins(14, 12, 14, 14)
        pf_lay.setSpacing(8)

        lbl_pf_t = QLabel("系统偏好、安全策略与仓库运维")
        lbl_pf_t.setProperty("role", "section-title")
        lbl_pf_t.setStyleSheet("border: none;")
        pf_lay.addWidget(lbl_pf_t)

        self.chk_autostart_minimized = QCheckBox("开机自动启动")
        self.chk_autostart_minimized.setChecked(False)
        self.chk_autostart_minimized.toggled.connect(self.autostart_toggled.emit)
        pf_lay.addWidget(self.chk_autostart_minimized)

        self.chk_minimize_tray = QCheckBox("关闭主窗口（×）时最小化到系统托盘继续后台收单")
        self.chk_minimize_tray.setChecked(True)
        self.chk_privacy_redacted = QCheckBox("默认开启隐私脱敏保护（隐藏明文收件人姓名、手机号与街道门牌）")
        self.chk_privacy_redacted.setChecked(True)
        self.chk_dup_beep = QCheckBox("检测到重复运单号时播放提示音")
        self.chk_dup_beep.setChecked(True)
        self.chk_allow_py_plugins = QCheckBox("允许加载 rules/*.py 自定义 Python 排序插件（默认仅自动加载安全的 .json 规则）")
        self.chk_allow_py_plugins.setChecked(False)
        self.chk_reduce_motion = QCheckBox("减少队列、AI 和状态提示动效")

        for cb in (
            self.chk_minimize_tray,
            self.chk_privacy_redacted,
            self.chk_dup_beep,
            self.chk_allow_py_plugins,
            self.chk_reduce_motion,
        ):
            cb.toggled.connect(self._emit_prefs)
            pf_lay.addWidget(cb)

        # 清理规则（按保留天数清理超期的已完成任务面单信息与不再引用的原件，严格保护活跃工作台）
        clean_box = QFrame()
        clean_box.setObjectName("CleanupRuleBox")
        clean_box.setStyleSheet(
            f"QFrame#CleanupRuleBox {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        cb_lay = QVBoxLayout(clean_box)
        cb_lay.setContentsMargins(12, 10, 12, 10)
        cb_lay.setSpacing(8)

        clean_top = QHBoxLayout()
        clean_top.setSpacing(8)
        lbl_clean_t = QLabel("已完成任务（打印台账）保留与清理规则")
        lbl_clean_t.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {COLORS['ink_primary']}; border: none; background: transparent;"
        )
        clean_top.addWidget(lbl_clean_t)
        clean_top.addStretch(1)
        for preset_days in (7, 15, 30):
            b_day = QPushButton(f"{preset_days} 天")
            b_day.setProperty("pill", "true")
            b_day.setFixedHeight(22)
            b_day.setCursor(Qt.CursorShape.PointingHandCursor)
            b_day.clicked.connect(lambda _=False, d=preset_days: self.sp_cleanup_days.setValue(d))
            clean_top.addWidget(b_day)
        cb_lay.addLayout(clean_top)

        clean_row = QHBoxLayout()
        clean_row.setSpacing(8)
        self.chk_auto_cleanup = QCheckBox("启动时自动按保留天数清理超过")
        self.chk_auto_cleanup.setChecked(False)
        self.chk_auto_cleanup.setStyleSheet("background: transparent;")
        self.chk_auto_cleanup.toggled.connect(self._emit_prefs)
        self.sp_cleanup_days = QSpinBox()
        self.sp_cleanup_days.setRange(1, 365)
        self.sp_cleanup_days.setValue(14)
        self.sp_cleanup_days.setFixedHeight(28)
        self.sp_cleanup_days.setSuffix(" 天")
        self.sp_cleanup_days.valueChanged.connect(self._emit_prefs)
        lbl_clean_tail = QLabel("的已完成任务面单信息与关联原件")
        lbl_clean_tail.setStyleSheet(f"color: {COLORS['ink_secondary']}; font-size: 12px; border: none; background: transparent;")
        self.btn_cleanup_now = QPushButton("立即按规则清理")
        self.btn_cleanup_now.setFixedHeight(28)
        self.btn_cleanup_now.setToolTip("按上述保留天数清理超期已完成任务与不再引用的原件（需输入「确认」二次确认）")
        self.btn_cleanup_now.clicked.connect(
            lambda: self.cleanup_originals_requested.emit(int(self.sp_cleanup_days.value()))
        )
        self.btn_cleanup_all_history = QPushButton("清理全部历史记录")
        self.btn_cleanup_all_history.setProperty("variant", "danger")
        self.btn_cleanup_all_history.setFixedHeight(28)
        self.btn_cleanup_all_history.setToolTip("清空之前的全部已完成台账、历史批次、操作日志与查重历史（必须输入「确认」解锁，绝不删待打工作台活跃面单）")
        self.btn_cleanup_all_history.clicked.connect(self.cleanup_all_history_requested.emit)
        clean_row.addWidget(self.chk_auto_cleanup)
        clean_row.addWidget(self.sp_cleanup_days)
        clean_row.addWidget(lbl_clean_tail)
        clean_row.addStretch(1)
        clean_row.addWidget(self.btn_cleanup_now)
        clean_row.addWidget(self.btn_cleanup_all_history)
        cb_lay.addLayout(clean_row)

        lbl_clean_guard = QLabel(
            "安全保护：手动清理均需弹出确认窗口并输入「确认」解锁；清理仅删除历史记录与不再被活跃工作台引用的原件，绝对禁止删除待打工作台中的活跃/未完成/待核面单。"
        )
        lbl_clean_guard.setWordWrap(True)
        lbl_clean_guard.setStyleSheet(
            f"font-size: 11px; color: {COLORS['emerald']}; border: none; background: transparent;"
        )
        cb_lay.addWidget(lbl_clean_guard)
        from .. import runtime
        if runtime.formal():
            lbl_clean_t.setText("目录保护 · 仅手动清理")
            for b in clean_box.findChildren(QPushButton):
                if b != self.btn_cleanup_now:
                    b.hide()
            self.sp_cleanup_days.hide()
            lbl_clean_tail.hide()
            self.chk_auto_cleanup.hide()
            self.btn_cleanup_now.setText("检测、清理与恢复")
            self.btn_cleanup_now.setToolTip("查看受保护的原件和可恢复清理预览")
            lbl_clean_guard.setText("保留待打任务、已打原件和全部历史。只允许将可核对的冗余副本移入恢复区。")
        pf_lay.addWidget(clean_box)

        pf_btns = QHBoxLayout()
        self.btn_export_samples = QPushButton("一键导出疑难样本包 (.zip)")
        self.btn_export_samples.clicked.connect(self.export_sample_pack_requested.emit)
        pf_btns.addWidget(self.btn_export_samples)
        pf_btns.addStretch(1)
        pf_lay.addLayout(pf_btns)
        root.addWidget(pref_card)

        root.addStretch(1)
        self._device_scroll = _wrap_scroll(body)
        self.tab_stack.addWidget(self._device_scroll)  # Tab 0: 设备与偏好设置

        # Tab 1: 操作日志与批次对账
        self._logs_tab = self._build_operation_logs_tab()
        self.tab_stack.addWidget(self._logs_tab)
        self.tab_stack.setCurrentIndex(0)

    def _build_operation_logs_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(16, 12, 16, 14)
        lay.setSpacing(10)

        # 筛选与操作条
        top_card = QFrame()
        top_card.setProperty("card", "true")
        tc_lay = QVBoxLayout(top_card)
        tc_lay.setContentsMargins(12, 10, 12, 10)
        tc_lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self._log_cat_group = QButtonGroup(self)
        self._log_cat_group.setExclusive(True)
        self._log_cat_buttons: dict[str, QPushButton] = {}
        cat_defs = [
            ("all", "全部"),
            ("capture", "捕捉收单"),
            ("print", "打印与批次对账"),
            ("error_revert", "异常与回退"),
            ("export", "导出与规则"),
            ("cleanup", "清理与维护"),
        ]
        for key, label in cat_defs:
            btn = QPushButton(label)
            btn.setProperty("pill", "true")
            btn.setCheckable(True)
            btn.setFixedHeight(26)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if key == "all":
                btn.setChecked(True)
            btn.clicked.connect(lambda _=False, k=key: self._on_log_category_selected(k))
            self._log_cat_group.addButton(btn)
            self._log_cat_buttons[key] = btn
            row1.addWidget(btn)

        row1.addStretch(1)

        self.lbl_log_summary = QLabel("共 0 条记录")
        self.lbl_log_summary.setProperty("role", "secondary")
        tc_lay.addLayout(row1)
        row1=QHBoxLayout()
        row1.addWidget(self.lbl_log_summary,1)

        self.btn_open_unknown = QPushButton("核对中断未知批次")
        self.btn_open_unknown.setProperty("variant", "danger-soft")
        self.btn_open_unknown.setFixedHeight(26)
        self.btn_open_unknown.setEnabled(False)
        self.btn_open_unknown.clicked.connect(self.reconcile_unknown_requested.emit)
        row1.addWidget(self.btn_open_unknown)

        self.btn_export_batches = QPushButton("导出批次对账 Excel")
        self.btn_export_batches.setFixedHeight(26)
        self.btn_export_batches.clicked.connect(self.export_batches_requested.emit)
        row1.addWidget(self.btn_export_batches)
        tc_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.edt_log_search = QLineEdit()
        self.edt_log_search.setPlaceholderText("按批次号、打印机、状态或摘要关键词筛选操作日志…")
        self.edt_log_search.setClearButtonEnabled(True)
        self.edt_log_search.setFixedHeight(28)
        self._log_search_timer = QTimer(self)
        self._log_search_timer.setSingleShot(True)
        self._log_search_timer.setInterval(90)
        self._log_search_timer.timeout.connect(self.refresh_operation_logs)
        self._log_search_user_edited = False
        self.edt_log_search.textEdited.connect(self._on_log_search_edited)
        self.edt_log_search.textChanged.connect(self._on_log_search_changed)

        self.btn_refresh_logs = QPushButton("刷新日志")
        self.btn_refresh_logs.setFixedHeight(28)
        self.btn_refresh_logs.clicked.connect(self.refresh_operation_logs)

        row2.addWidget(self.edt_log_search, stretch=1)
        row2.addWidget(self.btn_refresh_logs)
        tc_lay.addLayout(row2)
        lay.addWidget(top_card)

        # 操作日志与批次对账表格（6 列）
        self.tbl_op_logs = QTableWidget(0, 6)
        self.tbl_op_logs.setHorizontalHeaderLabels(
            ["事件时间", "事件类型", "捕捉/涉及单数", "批次与对账状态", "详情摘要", "操作"]
        )
        self.tbl_op_logs.verticalHeader().setVisible(False)
        self.tbl_op_logs.verticalHeader().setDefaultSectionSize(38)
        self.tbl_op_logs.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_op_logs.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl_op_logs.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.tbl_op_logs.setShowGrid(False)
        self.tbl_op_logs.setAlternatingRowColors(True)
        self.tbl_op_logs.setWordWrap(False)
        self.tbl_op_logs.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tbl_op_logs.setItemDelegateForColumn(1, StatusPillDelegate(self.tbl_op_logs))
        self.tbl_op_logs.setItemDelegateForColumn(3, StatusPillDelegate(self.tbl_op_logs))

        self.tbl_op_logs.setColumnWidth(0, 148)  # 事件时间
        self.tbl_op_logs.setColumnWidth(1, 102)  # 事件类型
        self.tbl_op_logs.setColumnWidth(2, 98)   # 捕捉/涉及单数
        self.tbl_op_logs.setColumnWidth(3, 186)  # 批次与对账状态
        self.tbl_op_logs.setColumnWidth(5, 148)  # 操作
        self.tbl_op_logs.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.tbl_op_logs, stretch=1)

        note = QLabel(
            "说明：操作日志严格遵循零 PII 原则，持久化记录收单捕捉、打印与批次对账、错打回退/重打及清理维护事件（绝不记录排序、拖拽、勾选等视图交互）。"
        )
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        lay.addWidget(note)
        return tab

    def set_history_db(self, history_db: HistoryDB) -> None:
        self._history_db = history_db

    def switch_tab(self, index: int) -> None:
        idx = 1 if int(index) == 1 else 0
        self.tab_stack.setCurrentIndex(idx)
        self.btn_tab_device.setChecked(idx == 0)
        self.btn_tab_logs.setChecked(idx == 1)
        if idx == 1:
            self.refresh_operation_logs()

    def _on_log_category_selected(self, category: str) -> None:
        self._log_category = (category or "all").strip().lower()
        self.refresh_operation_logs()

    def _on_log_search_edited(self, _text: str) -> None:
        self._log_search_user_edited = True
        self._log_search_timer.start()

    def _on_log_search_changed(self, _text: str) -> None:
        if self._log_search_user_edited:
            self._log_search_user_edited = False
            return
        self._log_search_timer.stop()
        self.refresh_operation_logs()

    @staticmethod
    def _event_type_meta(event_type: str) -> tuple[str, str]:
        et = (event_type or "").strip().lower()
        mapping = {
            "capture": ("captured", "捕捉收单"),
            "print_submit": ("submitted", "提交打印"),
            "print_verify": ("verified", "打印核验"),
            "print_reconcile": ("confirmed", "批次对账"),
            "print_archive": ("archived", "归档台账"),
            "print_reprint": ("reprinted", "批次重打"),
            "print_revert": ("reverted", "错打回退"),
            "print_error": ("verify_failed", "打印异常"),
            "export_data": ("confirmed", "规则导出"),
            "export_rule": ("pending", "导出规则"),
            "cleanup": ("cleaned", "按天清理"),
            "maintenance": ("pending", "系统维护"),
        }
        return mapping.get(et, ("pending", et or "维护"))

    @staticmethod
    def _resolve_batch_reconcile_pill(row: dict[str, Any]) -> tuple[str, str]:
        bid = str(row.get("batch_id") or "").strip()
        if not bid:
            st = str(row.get("status") or "").strip().lower()
            if st == "captured":
                return "captured", "已入库"
            if st == "cleaned":
                return "cleaned", "已清理"
            if st == "restored":
                return "restored", "已移回工作台"
            return "pending", "—"

        short_bid = bid if len(bid) <= 16 else bid[:16]
        b_st = str(row.get("batch_status") or row.get("status") or "").strip().lower()
        v_st = str(row.get("batch_verify_status") or "").strip().lower()
        if b_st == BATCH_STATE_REVERTED or v_st == "reverted":
            return "reverted", f"{short_bid} · 已回退"
        if b_st == BATCH_STATE_UNKNOWN:
            return "unknown", f"{short_bid} · 中断未知"
        if b_st in ("failed", "partial_failed") or v_st in ("verify_failed", "printer_fault", "spooler_error", "job_cancelled", "render_failed"):
            return "verify_failed", f"{short_bid} · 打印异常"
        if v_st == "archived":
            return "archived", f"{short_bid} · 已归档"
        if v_st == "verified":
            return "verified", f"{short_bid} · 队列已核"
        if b_st == BATCH_STATE_CONFIRMED:
            return "confirmed", f"{short_bid} · 已打印"
        if b_st == BATCH_STATE_SUBMITTED:
            return "submitted", f"{short_bid} · 已提交"
        return "pending", short_bid

    def refresh_operation_logs(self) -> None:
        if self._history_db is None:
            return
        kw = self.edt_log_search.text().strip()
        self._op_logs = self._history_db.list_operation_logs(
            category=self._log_category,
            keyword=kw,
            limit=300,
        )
        all_batches = self._history_db.unresolved()
        unknown_cnt = sum(1 for b in all_batches if b.get("status") == BATCH_STATE_UNKNOWN)
        self.btn_open_unknown.setEnabled(unknown_cnt > 0)
        self.lbl_log_summary.setText(
            f"显示 {len(self._op_logs)} 条记录"
            + (f" · 中断未知 {unknown_cnt} 批" if unknown_cnt else "")
        )

        mono = get_mono_font(11)
        _clear_table_cell_widgets(self.tbl_op_logs, 5)
        self.tbl_op_logs.setRowCount(0)
        self.tbl_op_logs.setRowCount(len(self._op_logs))
        for r_i, row in enumerate(self._op_logs):
            ev_key, ev_label = self._event_type_meta(str(row.get("event_type") or ""))
            cnt_val = int(row.get("item_count") or 0)
            cnt_txt = f"{cnt_val} 单" if cnt_val > 0 else "—"
            rec_key, rec_label = self._resolve_batch_reconcile_pill(row)
            summary_txt = redact_free_text(str(row.get("summary") or "")) or "—"
            bid = str(row.get("batch_id") or "").strip()

            it0 = QTableWidgetItem(str(row.get("created_at") or ""))
            it0.setFont(mono)
            it1 = QTableWidgetItem(ev_label)
            it1.setData(Qt.ItemDataRole.UserRole, ev_key)
            it1.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            it2 = QTableWidgetItem(cnt_txt)
            it2.setFont(mono)
            it2.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            it3 = QTableWidgetItem(rec_label)
            it3.setData(Qt.ItemDataRole.UserRole, rec_key)
            it3.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if bid:
                jids = row.get("batch_spool_job_ids") or []
                vdet = redact_free_text(str(row.get("batch_verify_detail") or ""))
                it3.setToolTip(f"批次：{bid}" + (f"\nSpooler作业：{jids}" if jids else "") + (f"\n对账说明：{vdet}" if vdet else ""))
            it4 = QTableWidgetItem(summary_txt)
            it4.setToolTip(summary_txt)
            it5 = QTableWidgetItem("" if bid else "—")
            it5.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            for c_i, it in enumerate((it0, it1, it2, it3, it4, it5)):
                self.tbl_op_logs.setItem(r_i, c_i, it)

            if bid:
                act_box = QWidget()
                act_box.setStyleSheet("background: transparent;")
                a_lay = QHBoxLayout(act_box)
                a_lay.setContentsMargins(4, 3, 4, 3)
                a_lay.setSpacing(4)

                btn_ref = QPushButton("刷新对账")
                btn_ref.setFixedHeight(24)
                btn_ref.setStyleSheet("padding: 1px 6px; font-size: 11px;")
                btn_ref.clicked.connect(lambda _=False, b=bid: self.refresh_batch_reconcile_requested.emit(b))

                btn_mis = QPushButton("错打处理")
                btn_mis.setProperty("variant", "warning-soft")
                btn_mis.setFixedHeight(24)
                btn_mis.setStyleSheet("padding: 1px 6px; font-size: 11px;")
                btn_mis.clicked.connect(lambda _=False, b=bid: self.misprint_batch_requested.emit(b))

                a_lay.addWidget(btn_ref)
                a_lay.addWidget(btn_mis)
                self.tbl_op_logs.setCellWidget(r_i, 5, act_box)
            else:
                self.tbl_op_logs.removeCellWidget(r_i, 5)

    def current_operation_logs(self) -> list[dict[str, Any]]:
        return list(self._op_logs)

    # ------------------------------------------------------------------
    # 导出设置：自定义导出规则（最多 2 个，名称 ≤ 5 字）
    # ------------------------------------------------------------------
    def set_export_rules(self, rules: Sequence[ExportRule]) -> None:
        _clear_layout(self._export_rules_container)
        self._export_rule_editors.clear()
        for idx, rule in enumerate(list(rules)[:MAX_EXPORT_RULES], start=1):
            self._append_export_rule_editor(rule, idx)
        self._sync_export_rule_header_state()

    def _append_export_rule_editor(self, rule: ExportRule, seq: int) -> None:
        card = QFrame()
        card.setObjectName(f"ExportRuleCard_{seq}")
        card.setStyleSheet(
            f"QFrame#ExportRuleCard_{seq} {{ background: {COLORS['surface_alt']}; border: 1px solid {COLORS['hairline']}; border-radius: 6px; }}"
        )
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(12, 10, 12, 10)
        c_lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        lbl_tag = QLabel(f"规则 {seq}")
        lbl_tag.setStyleSheet(
            f"font-size: 11px; font-weight: 700; color: {COLORS['primary']}; background: {COLORS['primary_soft']};"
            f"border: 1px solid {COLORS['primary_border']}; border-radius: 4px; padding: 2px 7px;"
        )
        edt_name = QLineEdit(str(rule.name or "")[:MAX_EXPORT_RULE_NAME_LEN])
        edt_name.setMaxLength(MAX_EXPORT_RULE_NAME_LEN)
        edt_name.setFixedWidth(136)
        edt_name.setFixedHeight(28)
        edt_name.setPlaceholderText("≤5字，如揽收信息")

        lbl_len = QLabel(f"{len(edt_name.text().strip())}/{MAX_EXPORT_RULE_NAME_LEN}字")
        lbl_len.setFont(get_mono_font(11))
        lbl_len.setStyleSheet(f"color: {COLORS['ink_muted']}; border: none; background: transparent;")
        edt_name.textChanged.connect(
            lambda txt, lb=lbl_len: lb.setText(f"{len(txt.strip())}/{MAX_EXPORT_RULE_NAME_LEN}字")
        )

        chk_en = QCheckBox("启用并在原界面显示")
        chk_en.setChecked(bool(rule.enabled))
        chk_en.setStyleSheet("background: transparent;")

        btn_del = QPushButton("删除")
        btn_del.setProperty("variant", "danger-soft")
        btn_del.setFixedHeight(26)

        top.addWidget(lbl_tag)
        top.addWidget(edt_name)
        top.addWidget(lbl_len)
        top.addSpacing(8)
        top.addWidget(chk_en)
        top.addStretch(1)
        top.addWidget(btn_del)
        c_lay.addLayout(top)

        f_grid = QGridLayout()
        f_grid.setContentsMargins(0, 2, 0, 0)
        f_grid.setHorizontalSpacing(14)
        f_grid.setVerticalSpacing(6)
        selected_set = set(rule.fields or [])
        field_cbs: dict[str, QCheckBox] = {}
        for f_idx, (fk, flabel) in enumerate(EXPORT_FIELD_DEFS):
            cb = QCheckBox(flabel)
            cb.setChecked(fk in selected_set)
            cb.setStyleSheet("background: transparent;")
            field_cbs[fk] = cb
            f_grid.addWidget(cb, f_idx // 5, f_idx % 5)
        c_lay.addLayout(f_grid)

        editor_entry = {
            "id": str(rule.id or f"rule_{seq}"),
            "card": card,
            "edt_name": edt_name,
            "chk_enabled": chk_en,
            "field_cbs": field_cbs,
        }
        btn_del.clicked.connect(lambda _=False, ed=editor_entry: self._on_delete_export_rule(ed))
        self._export_rule_editors.append(editor_entry)
        self._export_rules_container.addWidget(card)

    def _sync_export_rule_header_state(self) -> None:
        cnt = len(self._export_rule_editors)
        self.lbl_export_rules_count.setText(f"{cnt} / {MAX_EXPORT_RULES} 个规则")
        self.btn_add_export_rule.setEnabled(cnt < MAX_EXPORT_RULES)

    def _on_add_export_rule_clicked(self) -> None:
        if len(self._export_rule_editors) >= MAX_EXPORT_RULES:
            QMessageBox.information(self, "已达规则上限", f"最多仅支持配置 {MAX_EXPORT_RULES} 个自定义导出规则。")
            return
        cur = self.read_export_rules()
        next_idx = len(cur) + 1
        used_ids = {r.id for r in cur}
        new_id = "rule_1" if "rule_1" not in used_ids else "rule_2"
        default_name = "发货信息" if next_idx == 2 else "揽收信息"
        new_rule = ExportRule(
            id=new_id,
            name=default_name,
            fields=["seq", "tracking_no", "carrier", "product_info", "region", "ship_time"],
            enabled=True,
        )
        cur.append(new_rule)
        self.set_export_rules(cur)

    def _on_delete_export_rule(self, editor_entry: dict[str, Any]) -> None:
        remaining = [self._editor_to_rule(ed, i + 1) for i, ed in enumerate(self._export_rule_editors) if ed is not editor_entry]
        self.set_export_rules(remaining)

    @staticmethod
    def _editor_to_rule(ed: dict[str, Any], idx: int) -> ExportRule:
        fields = [fk for fk, cb in ed["field_cbs"].items() if cb.isChecked()]
        return ExportRule(
            id=str(ed.get("id") or f"rule_{idx}"),
            name=ed["edt_name"].text().strip(),
            fields=fields,
            enabled=ed["chk_enabled"].isChecked(),
        )

    def read_export_rules(self) -> list[ExportRule]:
        return [self._editor_to_rule(ed, i + 1) for i, ed in enumerate(self._export_rule_editors)]

    def _on_save_export_rules_clicked(self) -> None:
        raw_rules = self.read_export_rules()
        try:
            validated = validate_export_rules(raw_rules)
        except ValueError as exc:
            QMessageBox.warning(self, "导出规则校验未通过", str(exc))
            return
        self.export_rules_changed.emit(validated)

    def set_virtual_status(self, status: VirtualPrinterStatus) -> None:
        host = status.tcp_host or self._tcp_host
        port = status.tcp_port or self._tcp_port
        port_label = status.port_name or make_tcp_port_name(port)
        self.lbl_vp_channel.setText(
            f"{host}:{port} 本地 TCP 拦截通道（RAW · 当前端口 {port_label}）"
        )

        if status.state == "listener_error":
            self._set_vp_badge("监听异常", COLORS["crimson"], COLORS["crimson_bg"], COLORS["crimson_border"])
            self.lbl_vp_detail.setText(status.detail)
        elif status.state == "queue_error":
            self._set_vp_badge("队列异常", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_vp_detail.setText(status.detail)
        elif status.state == "checking":
            self._set_vp_badge("正在验证", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_vp_detail.setText(status.detail)
        elif not status.installed or status.state == "not_installed":
            self._set_vp_badge("未部署", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_vp_detail.setText("未检测到本程序虚拟打印机，请点击「一键安装 / 修复虚拟打印机」完成部署。")
        elif status.state == "tcp_ready":
            self._set_vp_badge("在线 · TCP 收单中", COLORS["emerald"], COLORS["emerald_bg"], COLORS["emerald_border"])
            self.lbl_vp_detail.setText(status.detail)
        elif status.state == "legacy_nul":
            self._set_vp_badge("旧版 NUL · 建议升级", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_vp_detail.setText(
                status.detail
                or f"当前为旧版 NUL 通道，建议点击「一键安装 / 修复虚拟打印机」平滑升级至 {host}:{port} 本地 TCP 拦截通道。"
            )
        else:
            self._set_vp_badge("配置待修复", COLORS["amber"], COLORS["amber_bg"], COLORS["amber_border"])
            self.lbl_vp_detail.setText(status.detail)

    def _set_vp_badge(self, text: str, fg: str, bg: str, border: str) -> None:
        self.lbl_vp_badge.setText(text)
        self.lbl_vp_badge.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {fg}; background: {bg};"
            f"border: 1px solid {border}; border-radius: 10px; padding: 2px 10px;"
        )

    def set_printers(self, printers: Sequence[str], current: str = "") -> None:
        self.cb_printer.blockSignals(True)
        self.cb_printer.clear()
        self.cb_printer.addItems(list(printers))
        if current:
            idx = self.cb_printer.findText(current)
            if idx >= 0:
                self.cb_printer.setCurrentIndex(idx)
        self.cb_printer.blockSignals(False)

    def load_printer_settings(self, cfg: PrinterPrintSettings, *, ocr_enabled: bool) -> None:
        idx_p = self.cb_paper.findData(cfg.paper_preset)
        self.cb_paper.setCurrentIndex(idx_p if idx_p >= 0 else 0)
        self.sp_width.setValue(cfg.width_mm)
        self.sp_height.setValue(cfg.height_mm)
        self.cb_orient.setCurrentIndex(1 if cfg.orientation == "landscape" else 0)
        self.cb_scale.setCurrentIndex(1 if cfg.scale_mode == "fit" else 0)
        self.sp_off_x.setValue(cfg.offset_x_mm)
        self.sp_off_y.setValue(cfg.offset_y_mm)
        self.sp_copies.setValue(cfg.copies)
        self.chk_gdi.setChecked(cfg.compat_gdi)
        if cfg.compat_gdi and cfg.gdi_auto_enabled_reason:
            self.chk_gdi.setToolTip(f"已自动记住优先走 GDI 兼容通道（原因：{cfg.gdi_auto_enabled_reason}）")
        else:
            self.chk_gdi.setToolTip("勾选后直接走 Win32 GDI 兼容通道，跳过 XPS 尝试")
        self.cb_dpi.setCurrentIndex(1 if cfg.dpi >= 260 else 0)
        self.chk_ocr.setChecked(ocr_enabled)
        self.refresh_ocr_status()
        self._on_paper_preset_changed()

    def refresh_ocr_status(self, status: OcrEngineStatus | None = None) -> None:
        st = status if status is not None else get_ocr_status(refresh=False, check_winrt=False)
        parts = [f"当前引擎：{st.engine_label}"]
        if st.call_count > 0:
            parts.append(f"平均耗时：{st.avg_ms:.1f} ms（累计 {st.call_count} 次")
            if st.cache_hits > 0:
                parts[-1] += f" · 缓存命中 {st.cache_hits}"
            if st.blank_skips > 0:
                parts[-1] += f" · 空白跳过 {st.blank_skips}"
            parts[-1] += "）"
        if st.detail:
            parts.append(st.detail)
        self.lbl_ocr_status.setText(" ｜ ".join(parts))
        color = COLORS["emerald"] if st.engine_id in ("rapidocr_pack", "rapidocr_local") else (
            COLORS["primary"] if st.engine_id == "windows_ocr" else COLORS["ink_secondary"]
        )
        self.lbl_ocr_status.setStyleSheet(
            f"font-size: 11px; color: {color}; border: none; background: transparent;"
        )

    def read_printer_settings(self) -> PrinterPrintSettings:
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

    def set_printer_health_text(self, text: str, *, ok: bool = True) -> None:
        if not text:
            self.lbl_printer_health.hide()
            return
        fg = COLORS["emerald"] if ok else COLORS["crimson"]
        bg = COLORS["emerald_bg"] if ok else COLORS["crimson_bg"]
        bd = COLORS["emerald_border"] if ok else COLORS["crimson_border"]
        self.lbl_printer_health.setText(text)
        self.lbl_printer_health.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {fg}; background: {bg};"
            f"border: 1px solid {bd}; border-radius: 6px; padding: 5px 10px;"
        )
        self.lbl_printer_health.show()

    def set_autostart_checked(self, enabled: bool) -> None:
        self.chk_autostart_minimized.blockSignals(True)
        self.chk_autostart_minimized.setChecked(bool(enabled))
        self.chk_autostart_minimized.blockSignals(False)

    def set_storage_location(
        self,
        current_dir: Path,
        default_dir: Path,
        *,
        is_custom: bool,
        drive_label: str,
        free_gb: float,
        is_c_drive: bool,
        pending_restart_dir: Path | None = None,
    ) -> None:
        """刷新设置页「数据与文件保存位置」卡片的路径、盘符与实时剩余空间。"""
        disp_dir = Path(pending_restart_dir).resolve() if pending_restart_dir else Path(current_dir).resolve()
        self.lbl_storage_dir.setText(f"{disp_dir} · {drive_label} 剩余 {free_gb:.1f} GB")

        if is_c_drive:
            self.lbl_storage_badge.setText("位于 C 盘 · 建议迁移")
            self.lbl_storage_badge.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['amber']};"
                f"background: {COLORS['amber_bg']}; border: 1px solid {COLORS['amber_border']};"
                "border-radius: 10px; padding: 2px 10px;"
            )
        else:
            self.lbl_storage_badge.setText(f"{drive_label} 盘 · 本地数据")
            self.lbl_storage_badge.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {COLORS['emerald']};"
                f"background: {COLORS['emerald_bg']}; border: 1px solid {COLORS['emerald_border']};"
                "border-radius: 10px; padding: 2px 10px;"
            )

        if pending_restart_dir is not None:
            self.lbl_storage_mode.setText(
                f"已切换并保存新目录（临时缓存与导出已立即生效，重启程序后面单收单与历史库将完全切换至新目录；默认目录：{default_dir}）"
            )
        elif is_custom:
            self.lbl_storage_mode.setText(f"自定义保存目录（程序默认目录：{default_dir}）")
        else:
            self.lbl_storage_mode.setText("默认（程序所在盘目录）")

        self.btn_reset_storage_dir.setEnabled(bool(is_custom or pending_restart_dir is not None))

    def set_table_column_visibility(self, hidden_columns: Iterable[int]) -> None:
        """双向同步主表格隐藏列到设置页复选框（必显 3 列始终强制勾选且禁用）。"""
        hidden_set = {int(c) for c in hidden_columns} - set(REQUIRED_VISIBLE_COLUMNS)
        for col_idx, cb in self.column_checkboxes.items():
            cb.blockSignals(True)
            if col_idx in REQUIRED_VISIBLE_COLUMNS:
                cb.setChecked(True)
                cb.setEnabled(False)
            else:
                cb.setChecked(col_idx not in hidden_set)
            cb.blockSignals(False)

    def set_preferences(
        self,
        *,
        minimize_to_tray: bool,
        privacy_redacted: bool,
        duplicate_beep: bool,
        allow_python_plugins: bool = False,
        auto_cleanup_enabled: bool = False,
        auto_cleanup_days: int = 14,
        reduce_motion: bool = False,
    ) -> None:
        for cb, val in (
            (self.chk_minimize_tray, minimize_to_tray),
            (self.chk_privacy_redacted, privacy_redacted),
            (self.chk_dup_beep, duplicate_beep),
            (self.chk_allow_py_plugins, allow_python_plugins),
            (self.chk_auto_cleanup, auto_cleanup_enabled),
            (self.chk_reduce_motion, reduce_motion),
        ):
            cb.blockSignals(True)
            cb.setChecked(bool(val))
            cb.blockSignals(False)
        self.sp_cleanup_days.blockSignals(True)
        self.sp_cleanup_days.setValue(max(1, min(365, int(auto_cleanup_days or 14))))
        self.sp_cleanup_days.blockSignals(False)

    def _on_paper_preset_changed(self) -> None:
        key = self.cb_paper.currentData()
        is_custom = key == "custom"
        self.sp_width.setEnabled(is_custom)
        self.sp_height.setEnabled(is_custom)
        if key in PAPER_PRESET_MAP and key not in ("original", "custom"):
            _, w, h = PAPER_PRESET_MAP[key]
            self.sp_width.setValue(w)
            self.sp_height.setValue(h)

    def _on_save_printer_settings(self) -> None:
        pname = self.cb_printer.currentText().strip()
        self.save_print_settings_requested.emit(pname, self.read_printer_settings(), self.chk_ocr.isChecked())

    def _on_calibration_clicked(self) -> None:
        pname = self.cb_printer.currentText().strip()
        self.print_calibration_requested.emit(pname, self.read_printer_settings())

    def _emit_prefs(self) -> None:
        self.preferences_changed.emit(
            {
                "minimize_to_tray": self.chk_minimize_tray.isChecked(),
                "privacy_redacted": self.chk_privacy_redacted.isChecked(),
                "duplicate_beep": self.chk_dup_beep.isChecked(),
                "allow_python_plugins": self.chk_allow_py_plugins.isChecked(),
                "auto_cleanup_enabled": self.chk_auto_cleanup.isChecked(),
                "auto_cleanup_days": int(self.sp_cleanup_days.value()),
                "reduce_motion": self.chk_reduce_motion.isChecked(),
            }
        )
