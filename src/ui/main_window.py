"""顺单聚合打印台旗舰版 PySide6 主窗口（Model/View + 极简侧栏 + 系统托盘 + 全异步内核）。"""

from __future__ import annotations

from copy import deepcopy
from .. import print_plan
import json
import os
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPropertyAnimation, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QFontMetrics, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QInputDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QSizePolicy,
    QStatusBar,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ..async_jobs import AsyncJobManager
from .. import runtime, APP_DISPLAY_NAME, APP_EDITION, APP_NAME
from ..autostart import get_autostart_enabled, set_autostart_enabled
from ..batch_printer import execute_batch_print
from ..config import (
    EXPORT_FIELD_LABEL_MAP,
    ExportRule,
    GatewaySettings,
    TableColumnConfig,
    load_default_sort_rule,
    load_export_rules,
    load_gateway_settings,
    load_table_column_config,
    save_default_sort_rule,
    save_export_rules,
    save_table_column_config,
)
from ..erp_import import guess_column_mapping, merge_erp_into_records, read_tabular_file
from ..excel_export import (
    export_by_custom_rule_xlsx,
    export_completed_tasks_xlsx,
    export_print_ledger_xlsx,
)
from ..dispatch import ShippingDesk
from ..gdi_print import print_xps_via_gdi
from ..history_db import (
    HistoryDB,
    check_record_duplicate_detail,
    compute_file_sha256,
)
from ..mdparse import SUPPORTED_EXTENSIONS, parse_file
from ..models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_FAILED,
    BATCH_STATE_PRINTED,
    BATCH_STATE_REVERTED,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    WaybillRecord,
    apply_safety_review_policy,
    ensure_record_page_id,
)
from ..paths import (
    cleanup_stale_temp_files,
    configure_runtime_temp_dir,
    ensure_app_dirs,
    ensure_default_external_files,
    get_app_dir,
    get_base_dir,
    get_drive_free_space_info,
    get_resource_path,
    is_system_c_drive,
    load_storage_root,
    migrate_storage_data,
    is_isolated_smoke_test,
    save_storage_root,
    validate_storage_dir,
)
from ..ocr_engine import OcrEngineStatus, get_ocr_status, probe_ocr_engine, shutdown_default_ocr_manager
from ..preview_worker import PreviewRenderResult, shutdown_default_preview_worker
from ..print_settings import PrintSettingsStore, PrinterPrintSettings
from ..printer_manager import (
    VIRTUAL_PRINTER_NAME,
    LocalTcpPrintReceiver,
    PhysicalPrinterStatus,
    SpoolHarvester,
    VirtualPrinterStatus,
    cancel_batch_spool_jobs,
    get_virtual_printer_status,
    inspect_physical_printer_status,
    install_or_repair_virtual_printer,
    uninstall_virtual_printer,
    verify_spool_jobs_completion,
)
from ..queue_controller import QueueController
from ..rule_engine import ExternalSortRule, list_python_rule_files, load_rules_from_dir
from ..sample_exporter import export_sample_package
from ..sorting import (
    DEFAULT_SKU_CLUSTER_DESCRIPTION,
    DEFAULT_SKU_CLUSTER_RULE_ID,
    DEFAULT_SKU_CLUSTER_RULE_NAME,
    DEFAULT_SKU_CLUSTER_STRATEGY,
    SortLevel,
    SortPreset,
    load_presets,
    save_presets,
    sort_records,
    sort_records_sku_cluster,
)
from ..xps_preview import render_xps_file_page_png
from ..xps_print import list_printers, print_xps_bytes
from ..xps_rewriter import (
    PageSpec,
    build_calibration_xps_bytes,
    build_reordered_xps_file,
)
from .detail_drawer import WaybillDetailDrawer
from .document_assistant import DocumentAssistantPage
from .dialogs import (
    BatchPrintConfirmDialog,
    CleanupConfirmDialog,
    DeploymentWizardDialog,
    ErpImportDialog,
    ManualOverrideDialog,
    MisprintRecoveryDialog,
    PrintSettingsDialog,
    PrintVerificationDialog,
    ReprintConfirmDialog,
    UnknownRecoveryDialog,
)
from .pages import PrintLedgerPage, RulesAndSortPage, SettingsPage
from .table_model import (
    WaybillFilterProxyModel,
    WaybillTableModel,
    WaybillTableView,
    is_record_safe_printable,
)
from .thermal_board import ThermalBoardPage
from .theme import COLORS, navigation_icon
from .toast import ToastManager


def _compat_symbol(name: str, default: Any) -> Any:
    """支持测试对 src.main_window.<symbol> 的 monkeypatch 兼容解析。"""
    compat_mod = sys.modules.get("src.main_window")
    if compat_mod is not None and hasattr(compat_mod, name):
        return getattr(compat_mod, name)
    return default


def _play_alert_beep(enabled: bool = True) -> None:
    if not enabled or os.environ.get("JUHE_MUTE_BEEP", "").strip() == "1":
        return
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONHAND)
        return
    except Exception:
        pass
    try:
        QApplication.beep()
    except Exception:
        pass


class _HarvesterBridge(QObject):
    job_arrived = Signal(str, str, str)  # (inbox_path, original_doc_name, capture_channel)
    retention_alert = Signal(str)  # 旧版 KeepPrintedJobs 兼容告警
    tcp_alert = Signal(str)  # 非 XPS 字节流告警
    listener_error = Signal(str)
    receipt_waiting = Signal()  # 已封存的并发收件在等前序连接
    external_activate = Signal(list)  # 二次双击单实例唤醒主窗口（附带可选导入文件列表）


class _ClickableCard(QFrame):
    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _ElidedComboBox(QComboBox):
    """长文本自动优雅省略（…）的下拉框，杜绝窄屏半字生硬裁剪。"""

    def paintEvent(self, event) -> None:
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)

        text_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            opt,
            QStyle.SubControl.SC_ComboBoxEditField,
            self,
        )
        avail_w = max(24, text_rect.width() - 4)
        opt.currentText = QFontMetrics(self.font()).elidedText(
            self.currentText(), Qt.TextElideMode.ElideRight, avail_w
        )
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, opt)


class MainWindow(QMainWindow):
    """顺单聚合打印台旗舰版主窗口。"""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        app_dir: Path | None = None,
        enable_tray: bool = True,
        enable_harvester: bool = True,
        auto_check_devices: bool = True,
        auto_prompt_unknown: bool = True,
        tcp_port: int | None = None,
        read_autostart: bool = True,
    ):
        super().__init__()
        self.base_dir = runtime.local(base_dir, tree=True) if base_dir else (runtime.root() or runtime.claim(get_base_dir(), "trial"))
        if runtime.root() is not None and self.base_dir != runtime.root():
            raise PermissionError("窗口数据目录与本次授权不一致")
        self.ownership = runtime.inspect_owner()
        if not runtime.formal():
            enable_tray = enable_harvester = auto_check_devices = read_autostart = auto_prompt_unknown = False
        self._storage_app_dir = (
            Path(app_dir).resolve()
            if app_dir is not None
            else (self.base_dir if base_dir is not None else get_app_dir())
        )
        self._pending_storage_root: Path | None = None
        self.dirs = ensure_app_dirs(self.base_dir)
        self.settings_path = self.dirs["config"] / "settings.json"
        self.gateway_settings: GatewaySettings = GatewaySettings() if runtime.root() or not runtime.formal() else load_gateway_settings(self.settings_path)
        self.table_column_config: TableColumnConfig = load_table_column_config(self.settings_path)
        self.default_sort_rule: str = load_default_sort_rule(self.settings_path)
        self.export_rules: list[ExportRule] = load_export_rules(self.settings_path)
        self._explicit_tcp_port: int | None = tcp_port
        self.presets_path = self.dirs["config"] / "sort_presets.json"
        self.print_settings_path = self.dirs["config"] / "print_settings.json"
        self.prefs_path = self.dirs["config"] / "ui_prefs.json"
        self.log_path = self.dirs["logs"] / "print_log.csv"
        self.history_db = HistoryDB(self.dirs["data"] / "history.sqlite")
        self.shipping = ShippingDesk(self.history_db)
        self._recognition = None
        self.dispatch_window = None
        self.print_settings_store = PrintSettingsStore(self.print_settings_path)

        # 用户界面偏好
        self._prefs: dict[str, Any] = self._load_ui_prefs()
        self._force_quit: bool = False
        self._is_headless: bool = os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"

        # 业务状态
        self.presets: list[SortPreset] = load_presets(self.presets_path)
        self.external_rules: list[ExternalSortRule] = []
        self.rule_load_errors: list[str] = []
        self._active_session_hashes: set[str] = set()
        self._pending_print_scopes={}
        self._consumed_prints={}
        self._received_job_count: int = 0
        self._last_scan_code: str = ""
        self._last_scan_cursor: int = -1
        self._last_virtual_status: VirtualPrinterStatus | None = None
        self._active_wizard: DeploymentWizardDialog | None = None
        self.pending_unknown_batches: list[dict[str, Any]] = []
        self._syncing_printers: bool = False
        self._latest_batch_id: str = ""
        self._document_sort_undo: tuple[list[str], list[str]] | None = None
        self._auto_show_print_verify_dialog = False

        # 全异步任务调度器
        self.async_jobs = AsyncJobManager(self)
        self.async_jobs.scanner.fast = self._prefs["fast_ocr"]
        self._connect_async_signals()

        # 窗口基础设置与图标
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.setMinimumSize(744, 340)
        available=self.screen().availableGeometry()
        self.resize(min(1360,available.width()-24),min(820,available.height()-44))
        self.setAcceptDrops(True)
        self._app_icon = self._load_app_icon()
        if not self._app_icon.isNull():
            self.setWindowIcon(self._app_icon)

        # Model / Proxy
        self.table_model = WaybillTableModel(self)
        self.proxy_model = WaybillFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.table_model)

        # 搜索防抖计时器（交互键入 90ms 防抖；程序 setText 立即生效）
        self._search_debounce = QTimer(self)
        self._search_debounce.setSingleShot(True)
        self._search_debounce.setInterval(90)
        self._search_debounce.timeout.connect(self._apply_search_text_now)
        self._search_from_user_edit = False

        # 构建界面
        self._build_ui(read_autostart=read_autostart)
        self.toast = ToastManager(self)
        self.toast.overlay.motion_enabled = not self._prefs["reduce_motion"]

        # 系统托盘
        self.tray_icon: QSystemTrayIcon | None = None
        self._tray_status_action: QAction | None = None
        if enable_tray and not self._is_headless:
            self._init_system_tray()

        # 快捷键
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search_box)
        QShortcut(QKeySequence("Ctrl+P"), self, activated=self._on_print_shortcut)
        self._search_escape = QShortcut(QKeySequence("Escape"), self.edt_search, activated=self._on_search_escape_pressed)
        self._search_escape.setContext(Qt.ShortcutContext.WidgetShortcut)
        for number, index in enumerate((0, 2, 4, 5, 1, 3), 1):
            QShortcut(QKeySequence(f"Alt+{number}"), self, activated=lambda i=index: self._keyboard_page(i))
        QShortcut(QKeySequence("F5"), self, activated=self._on_refresh_devices_shortcut)

        # 绑定模型信号
        self.table_model.accept_update = lambda r: (
            not getattr(r,"_committed_field_version","")
            or (self.history_db.get_page(r.page_id) or {}).get("field_version") == r._committed_field_version)
        self.table_model.records_changed.connect(self._on_model_changed)
        self.table_model.selection_state_changed.connect(self._update_counters_and_badges)
        self.table_model.order_changed.connect(self._persist_sort_orders)
        self.table_model.pending_flushed.connect(self._on_pending_mutations_flushed)
        self.proxy_model.filter_changed.connect(self._update_counters_and_badges)

        # 加载外部规则与启动恢复（先做崩溃恢复，再加载活跃队列）
        self.reload_external_rules(show_errors=False)
        self._detail_job=""
        self._detail_pending=set()
        self.async_jobs.job_finished.connect(self._detail_done)
        if runtime.formal():
            self.proxy_model.set_status_filter("work")
            self._sync_status_pills_ui("work")
        self._startup_recover_and_restore()
        from .legacy_quantities import LegacyQuantities
        self.legacy_quantities = LegacyQuantities(self)
        if runtime.formal():
            from ..book import outstanding
            for run in outstanding(self.history_db):
                QTimer.singleShot(0,self,lambda bid=run:self.finish_book(bid))
        from ..desk_queue import trial_states
        trial_states(self.history_db,self.records)
        self._update_counters_and_badges()

        # 后台本地 TCP 拦截接收器（主通道）+ 历史孤儿 .SPL 兜底收割线程
        from .intake import Intake
        self.intake = Intake(self)
        from .receiving import attach
        attach(self, primary=True)
        self._harvester_bridge = _HarvesterBridge(self)
        self._harvester_bridge.job_arrived.connect(self._on_harvested_job)
        self._harvester_bridge.retention_alert.connect(self._on_harvester_retention_alert)
        self._harvester_bridge.tcp_alert.connect(self._on_tcp_receiver_alert)
        self._harvester_bridge.listener_error.connect(self._on_listener_error)
        self._harvester_bridge.receipt_waiting.connect(self.intake.changed)
        self._harvester_bridge.external_activate.connect(self._on_external_instance_activate)

        self._tcp_receiver = self._harvester = None
        if runtime.formal() and (not runtime.root() or not getattr(sys, "_shundan_guard", False)):
            receiver_port = (
                int(self._explicit_tcp_port)
                if self._explicit_tcp_port is not None
                else self.gateway_settings.tcp_port
            )
            receiver_cls = _compat_symbol("LocalTcpPrintReceiver", LocalTcpPrintReceiver)
            self._tcp_receiver: LocalTcpPrintReceiver = receiver_cls(
                inbox_dir=self.dirs["inbox"],
                tcp_host=self.gateway_settings.tcp_host,
                tcp_port=receiver_port,
                printer_name=VIRTUAL_PRINTER_NAME,
                log_dir=self.dirs["logs"],
                on_job_received=lambda p, d: self._harvester_bridge.job_arrived.emit(str(p), d, f"TCP {receiver_port} 自动收单"),
                on_non_xps_alert=self._harvester_bridge.tcp_alert.emit,
                on_status_error=self._harvester_bridge.listener_error.emit,
                auto_wake_queue=False,
            )
            self._tcp_receiver.on_backlog_changed = self._harvester_bridge.receipt_waiting.emit

        self._harvester_stop = threading.Event()
        self._harvester_thread: threading.Thread | None = None
        from .gateway import GatewayMonitor
        self.gateway = GatewayMonitor(self, enable_harvester, auto_check_devices)
        self.gateway.start()
        self.refresh_mode_status()
        self.mode_timer = QTimer(self)
        self.mode_timer.timeout.connect(self.refresh_mode_status)
        self.mode_timer.start(10000)
        if runtime.formal():
            self.page_settings.btn_install_vp.setEnabled(False)
            self.page_settings.btn_uninstall_vp.hide()
            self.page_settings.btn_install_vp.setToolTip("仅在未配置时点击。若缺少兼容驱动，按部署向导核查系统打印组件。")
            self.page_settings.lbl_storage_mode.setText("本账户专用 · Windows 用户保护 · 加密存储")
            self.page_settings.lbl_storage_scope.setText("请勿移动或误删。导出表格请单独保管。")
            from ..ocr_engine import missing_media
            from ..continuity import discover
            if missing_media():
                self.lbl_status_left.setText("OCR 缺少 Windows 媒体组件，可继续接收文字面单和打印原件。")
            elif discover():
                self.lbl_status_left.setText("附近有旧数据目录 · 可在「目录保护」中核对并升级副本")
            if getattr(runtime,"interrupted",[]):
                self.intake.error = "发现中断收件，打开目录保护核对"
                self.lbl_status_left.setText(self.intake.error)
            elif self.ownership.blocked and not self._is_headless and (not self._tcp_receiver or not self._tcp_receiver.is_listening):
                self.lbl_status_left.setText("收单暂停 · " + self.ownership.summary + "，请核查原程序")

        # 异步只读探测打印机与虚拟网关状态（绝不阻塞主线程，绝不自动修改系统 Spooler）
        if auto_check_devices:
            self.refresh_virtual_printer_status_async()
            self.refresh_target_printers_async()

        # 若用户开启了「自动清理 N 天前已确认出纸的原件」，启动 4 秒后在后台安全静默执行
        if self._prefs.get("auto_cleanup_enabled", False) and not self._is_headless:
            QTimer.singleShot(4000, self._run_auto_cleanup_if_enabled)

        # 若发现崩溃遗留 unknown 批次，进入事件循环后提示核对（离屏/自动化验收由外部按需触发）
        if self.pending_unknown_batches and auto_prompt_unknown and not self._is_headless:
            self.lbl_status_left.setText("有未明回执，请在设备与设置中核实")

    # ------------------------------------------------------------------
    # 向后兼容属性与基础配置
    # ------------------------------------------------------------------
    @property
    def records(self) -> list[WaybillRecord]:
        return self.table_model.records

    @property
    def table(self) -> WaybillTableView:
        return self.table_view

    def _load_app_icon(self) -> QIcon:
        for rel in ("assets/shundan_icon.ico", "assets/shundan_icon.png"):
            for cand in (self.base_dir / rel, get_resource_path(rel)):
                if cand.is_file():
                    icon = QIcon(str(cand))
                    if not icon.isNull():
                        return icon
        return QIcon()

    def _load_logo_pixmap(self, size: int = 28) -> QPixmap:
        for cand in (
            self.base_dir / "assets" / "shundan_icon.png",
            get_resource_path("assets/shundan_icon.png"),
        ):
            if cand.is_file():
                pix = QPixmap(str(cand))
                if not pix.isNull():
                    return pix.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        return QPixmap()

    def _load_ui_prefs(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "minimize_to_tray": True,
            "privacy_redacted": True,
            "duplicate_beep": True,
            "allow_python_plugins": False,
            "auto_cleanup_enabled": False,
            "auto_cleanup_days": 14,
            "reduce_motion": False,
            "fast_ocr": False,
        }
        if self.prefs_path.is_file():
            try:
                raw = json.loads(self.prefs_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in ("minimize_to_tray", "privacy_redacted", "duplicate_beep", "allow_python_plugins", "auto_cleanup_enabled", "reduce_motion", "fast_ocr"):
                        if k in raw:
                            defaults[k] = bool(raw[k])
                    share = raw.get("verification_share")
                    if type(share) is int and 1 <= share <= 999:
                        defaults["verification_share"] = share
                    if "auto_cleanup_days" in raw:
                        try:
                            defaults["auto_cleanup_days"] = max(1, min(365, int(raw["auto_cleanup_days"])))
                        except (TypeError, ValueError):
                            pass
            except (OSError, ValueError):
                pass
        if not runtime.formal() or runtime.root():
            defaults.update(allow_python_plugins=False, auto_cleanup_enabled=False)
        return defaults

    def _save_ui_prefs(self) -> None:
        try:
            self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
            self.prefs_path.write_text(json.dumps(self._prefs, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 主窗口骨架搭建（160px 侧栏 + 4 页 QStackedWidget）
    # ------------------------------------------------------------------
    def _build_ui(self, *, read_autostart: bool) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 左侧 160px 极简导航栏
        self.sidebar = self._build_sidebar()
        outer.addWidget(self.sidebar)

        # 右侧主内容堆叠页
        self.page_stack = QStackedWidget()
        self.page_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.page_workbench = self._build_workbench_page()
        self.page_rules = RulesAndSortPage(self.dirs["rules"], self)
        self.page_ledger = PrintLedgerPage(self.history_db, self)
        self.page_settings = SettingsPage(
            self.dirs["spool"],
            self,
            tcp_host=self.gateway_settings.tcp_host,
            tcp_port=self.gateway_settings.tcp_port,
            history_db=self.history_db,
        )
        self.page_assistant = DocumentAssistantPage(
            self.history_db, self.dirs["config"] / "document_assistant.json",
            self._document_scope, self._sort_document_scope, self,
        )
        self.page_assistant.tracking_committed.connect(self._on_document_tracking_committed)
        self.page_thermal = ThermalBoardPage(self.dirs["data"], self.dirs["exports"], self.async_jobs, self,
                                             native_enabled=runtime.formal())

        self.page_stack.addWidget(self.page_workbench)  # 0
        self.page_stack.addWidget(self.page_rules)      # 1
        from .book import Book
        self.book = Book(self)
        self.page_stack.addWidget(self.book)            # 2
        self.page_stack.addWidget(self.page_settings)   # 3
        self.page_stack.addWidget(self.page_assistant)  # 4
        self.page_stack.addWidget(self.page_thermal)    # 5
        outer.addWidget(self.page_stack, stretch=1)

        # 绑定侧栏页面信号
        self.page_rules.set_presets(self.presets)
        self.page_rules.apply_levels_requested.connect(self._apply_custom_levels)
        self.page_rules.presets_changed.connect(self._on_presets_changed)
        self.page_rules.apply_external_rule_requested.connect(self.apply_rule_by_name)
        self.page_rules.reload_rules_requested.connect(lambda: self.reload_external_rules(show_errors=True))
        self.page_rules.import_erp_requested.connect(self._on_import_erp_clicked)

        self.page_ledger.reprint_tasks_requested.connect(self._on_reprint_completed_tasks_requested)
        self.page_ledger.restore_tasks_requested.connect(self._on_restore_completed_tasks_requested)
        self.page_ledger.misprint_batch_requested.connect(self.open_misprint_recovery_dialog)
        self.page_ledger.tracking_copied.connect(self._on_tracking_copied)
        self.page_ledger.open_cleanup_settings_requested.connect(self._open_cleanup_rule_settings)
        self.page_ledger.confirm_batch_requested.connect(self._on_confirm_batch_printed)
        self.page_ledger.reconcile_unknown_requested.connect(lambda: self.open_unknown_recovery_dialog(auto_exec=True))
        self.page_ledger.export_ledger_requested.connect(self._on_export_completed_ledger_clicked)
        self.page_ledger.export_books_with_rule_requested.connect(self._on_export_shipping_books_with_rule)
        self.page_ledger.set_export_rules(self.export_rules)

        self.page_settings.install_virtual_requested.connect(self.install_virtual_printer_async)
        self.page_settings.open_wizard_requested.connect(self.open_deployment_wizard)
        self.page_settings.uninstall_virtual_requested.connect(self._on_uninstall_virtual_clicked)
        self.page_settings.refresh_printers_requested.connect(self.refresh_target_printers_async)
        self.page_settings.check_printer_status_requested.connect(self._on_check_printer_status_clicked)
        self.page_settings.printer_selection_changed.connect(self._on_settings_printer_changed)
        self.page_settings.save_print_settings_requested.connect(self._on_save_printer_settings)
        self.page_settings.print_calibration_requested.connect(self._on_print_calibration_from_settings)
        self.page_settings.preferences_changed.connect(self._on_preferences_changed)
        self.page_settings.autostart_toggled.connect(self._on_autostart_toggled)
        self.page_settings.cleanup_originals_requested.connect(lambda *_: self.open_upgrade())
        self.page_settings.cleanup_all_history_requested.connect(self.open_upgrade)
        self.page_settings.export_sample_pack_requested.connect(self._on_export_sample_pack_clicked)
        self.page_settings.column_visibility_changed.connect(self._on_settings_column_visibility_changed)
        self.page_settings.reset_table_columns_requested.connect(self._on_reset_table_columns_requested)
        self.page_settings.refresh_batch_reconcile_requested.connect(self._on_refresh_batch_reconcile_clicked)
        self.page_settings.misprint_batch_requested.connect(self.open_misprint_recovery_dialog)
        self.page_settings.reconcile_unknown_requested.connect(lambda: self.open_unknown_recovery_dialog(auto_exec=True))
        self.page_settings.export_batches_requested.connect(self._on_export_ledger_clicked)
        self.page_settings.export_rules_changed.connect(self._on_export_rules_changed)
        self.page_settings.ocr_probe_requested.connect(self._on_probe_ocr_clicked)
        self.page_settings.change_storage_dir_requested.connect(self._on_change_storage_dir_clicked)
        self.page_settings.open_storage_dir_requested.connect(self._on_open_storage_dir_clicked)
        self.page_settings.reset_storage_dir_requested.connect(self._on_reset_storage_dir_clicked)
        self.page_settings.set_export_rules(self.export_rules)
        if read_autostart:
            self.page_settings.set_autostart_checked(get_autostart_enabled())
        self.page_settings.set_table_column_visibility(self.table_column_config.hidden)
        self._refresh_storage_location_card()
        self.page_settings.set_preferences(
            minimize_to_tray=self._prefs["minimize_to_tray"],
            privacy_redacted=self._prefs["privacy_redacted"],
            duplicate_beep=self._prefs["duplicate_beep"],
            allow_python_plugins=self._prefs["allow_python_plugins"],
            auto_cleanup_enabled=self._prefs["auto_cleanup_enabled"],
            auto_cleanup_days=self._prefs["auto_cleanup_days"],
            reduce_motion=self._prefs["reduce_motion"],
        )

        # 状态栏
        sb = QStatusBar()
        self.setStatusBar(sb)
        self.lbl_status_left = QLabel("就绪 · 本地原件只读保护已启用")
        self.lbl_status_left.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        self.lbl_status_right = QLabel("显示 0 单")
        self.lbl_status_right.setProperty("role", "muted")
        sb.addWidget(self.lbl_status_left, 1)
        sb.addPermanentWidget(self.lbl_status_right)

        from .reader import Reader
        self.reader=Reader(self)
        from .auto_read import Automatic
        self.arrival_ai=Automatic(self)
        self.table_view.read_requested.connect(lambda pid:self.reader.start([pid]))
        self.table_view.read_three_requested.connect(lambda pid:self.reader.three([pid]))
        self.mode_label = QLabel()
        sb.addPermanentWidget(self.mode_label)
        if not runtime.formal():
            self.cb_printer.addItem("QR-368BT")
            self.cb_printer.setEnabled(False)
        self.switch_page(0)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(166)
        lay = QVBoxLayout(sidebar)
        lay.setContentsMargins(11, 19, 11, 12)
        lay.setSpacing(5)

        brand = QHBoxLayout()
        brand.setSpacing(8)
        logo = QLabel()
        logo.setFixedSize(30, 30)
        logo.setPixmap(self._load_logo_pixmap(30))
        brand.addWidget(logo)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(1)
        app = self.sidebar_name = QLabel("顺单打印工作台")
        app.setStyleSheet("color: #FFFFFF; font-size: 15px; font-weight: 700;")
        edition = QLabel(APP_EDITION)
        edition.setStyleSheet("color: #ACC1DD; font-size: 10px;")
        brand_text.addWidget(app)
        brand_text.addWidget(edition)
        brand.addLayout(brand_text, 1)
        lay.addLayout(brand)
        home = self.receive_detail = QPushButton("接收详情")
        home.setToolTip("打开实时队列，查看收件、独立勾选和印后清单")
        home.setProperty("nav", "true")
        home.clicked.connect(self.start_workbench)
        nav_defs = (
            (0, "排单工作台", "Alt+1"),
            (2, "发货簿", "Alt+2"),
            (4, "AI 文档助手", "Alt+3"),
            (5, "热敏画板", "Alt+4"),
            (1, "排序与规则", "Alt+5"),
            (3, "设备与设置", "Alt+6"),
        )
        buttons: dict[int, QPushButton] = {}
        self._navigation_group = QButtonGroup(self)
        for idx, text, keys in nav_defs:
            if idx == 4:
                lay.addWidget(home)
                self.tools_toggle = QPushButton("工具与设置  +")
                self.tools_toggle.setProperty("nav", "true")
                self.tools_toggle.setCheckable(True)
                self.tools_toggle.toggled.connect(self._tools_visible)
                lay.addWidget(self.tools_toggle)
            btn = QPushButton(text)
            btn.setProperty("nav", "true")
            btn.setProperty("active", "false")
            btn.setCheckable(True)
            btn.setIcon(navigation_icon(idx))
            btn.setIconSize(QSize(18, 18))
            btn.setToolTip(f"{text} ({keys})")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, i=idx: self.switch_page(i))
            self._navigation_group.addButton(btn, idx)
            buttons[idx] = btn
            lay.addWidget(btn)

        self._nav_buttons = [buttons[i] for i in range(len(buttons))]
        (self.nav_btn_workbench, self.nav_btn_rules, self.nav_btn_ledger, self.nav_btn_settings,
         self.nav_btn_assistant, self.nav_btn_thermal) = self._nav_buttons
        lay.addStretch(1)

        self.heartbeat_card = _ClickableCard()
        self.heartbeat_card.setObjectName("HeartbeatCard")
        self.heartbeat_card.setAccessibleName("打印网关与部署")
        self.heartbeat_card.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.heartbeat_card.setCursor(Qt.CursorShape.PointingHandCursor)
        self.heartbeat_card.clicked.connect(self._on_heartbeat_card_clicked)
        hb_lay = QVBoxLayout(self.heartbeat_card)
        hb_lay.setContentsMargins(9, 8, 8, 8)
        hb_lay.setSpacing(3)
        hb_top = QHBoxLayout()
        hb_top.setSpacing(5)
        self.lbl_hb_dot = QLabel("●")
        self.lbl_hb_dot.setFixedWidth(10)
        self.lbl_hb_dot.setStyleSheet("color: #ADC2DD; font-size: 10px; border: none; background: transparent;")
        self.lbl_hb_title = QLabel("打印网关检测中")
        self.lbl_hb_title.setWordWrap(True)
        self.lbl_hb_title.setStyleSheet("font-size: 11px; font-weight: 700; color: #FFFFFF; border: none;")
        hb_top.addWidget(self.lbl_hb_dot)
        hb_top.addWidget(self.lbl_hb_title, 1)
        hb_lay.addLayout(hb_top)
        self.lbl_hb_sub = QLabel(VIRTUAL_PRINTER_NAME)
        self.lbl_hb_sub.setWordWrap(True)
        self.lbl_hb_sub.setMinimumHeight(2 * self.lbl_hb_sub.fontMetrics().height())
        self.lbl_hb_sub.setStyleSheet("font-size: 10px; color: #C0D1E6; border: none;")
        hb_lay.addWidget(self.lbl_hb_sub)
        self.btn_upgrade = QPushButton("目录保护" if runtime.formal() else "备份与切换")
        self.btn_upgrade.setStyleSheet("background:#234364;color:white;border:1px solid #436586;padding:6px;")
        self.btn_upgrade.clicked.connect(self.open_upgrade)
        self.scan_toggle = QPushButton()
        self.scan_toggle.setStyleSheet("background:#234364;color:white;padding:5px 2px;")
        self.scan_toggle.clicked.connect(lambda:self.book.toggle_scan())
        self.scan_toggle.hide()
        lay.addWidget(self.scan_toggle)
        lay.addWidget(self.btn_upgrade)
        lay.addWidget(self.heartbeat_card)
        self._tools_visible(False)
        return sidebar

    def _tools_visible(self, opened):
        self.tools_toggle.setText("收起工具" if opened else "工具与设置  +")
        for i in (4,5,1,3):
            self._nav_buttons[i].setVisible(opened)
        self.btn_upgrade.setVisible(opened or not runtime.formal())

    def open_upgrade(self):
        if runtime.formal():
            from .vault_dialog import Protection
            Protection(self).exec()
            return
        from .upgrade_dialog import UpgradeDialog
        UpgradeDialog(self).exec()
        self.refresh_mode_status()

    def refresh_mode_status(self):
        self.ownership = runtime.inspect_owner()
        from .intake import source_status
        text, receiving = source_status(self)
        self.intake.changed.emit()
        self.setWindowTitle(f"{APP_DISPLAY_NAME}  |  {text}  |  {self.base_dir}")
        self.mode_label.setText(f"{APP_EDITION}   {text}")
        color = "#16695C" if receiving else "#965013" if runtime.formal() else "#506486"
        style = f"color:{color};font-weight:600"
        if self.mode_label.styleSheet() != style:
            self.mode_label.setStyleSheet(style)
        self.mode_label.setToolTip(str(self.base_dir))
        self.heartbeat_card.setAccessibleName("查看收单状态、目录和备份")
        self.heartbeat_card.setToolTip(self.ownership.detail + "\n" + str(self.base_dir))
        if not runtime.formal():
            self.lbl_hb_title.setText("试用 · 收单关闭")
            self.lbl_hb_sub.setText(self.ownership.summary + "\n点击查看归属")
            settings = self.page_settings
            settings.lbl_vp_badge.setText("安全试用")
            settings.lbl_vp_detail.setText(self.ownership.detail)
            settings.lbl_vp_channel.setText("本窗口未接单、不扫队列、不访问实体设备。")
            settings.lbl_storage_mode.setText("当前试用库独立保存，重开仍为试用。")
            settings.lbl_storage_scope.setText("在「备份与切换」另开正式库。旧版须先退出。")
            for item in (settings.btn_install_vp, settings.btn_rerun_wizard, settings.btn_uninstall_vp,
                         settings.btn_check_printer, settings.btn_cal, settings.chk_minimize_tray):
                item.hide()
        if runtime.root() or not runtime.formal():
            settings = self.page_settings
            for item in (settings.btn_change_storage_dir, settings.btn_reset_storage_dir, settings.chk_storage_migrate,
                         settings.chk_autostart_minimized, settings.chk_allow_py_plugins, settings.chk_auto_cleanup):
                item.hide()

    def open_task(self,message="",paths=None,*,digest=""):
        self.open_dispatch(task=message,paths=paths,digest=digest)

    def open_sort_chat(self):
        if not hasattr(self.side,"assistant"):
            from .arrange import Assistant
            self.side.assistant=Assistant(self.side)
        self.side.assistant.show_panel()

    def open_current_proof(self):
        selected=self.table_view.current_page_id()
        self.open_dispatch(task="当前包" if selected else "这批还有什么问题",page_id=selected)

    def set_fast(self, checked):
        self.async_jobs.scanner.fast = checked
        self._prefs["fast_ocr"] = checked
        self._save_ui_prefs()
        for view in (self, getattr(self,"home",None)):
            box = getattr(view,"fast",None)
            if box and box.isChecked()!=checked:
                box.blockSignals(True)
                box.setChecked(checked)
                box.blockSignals(False)

    def start_workbench(self):
        self.flush_pending_search()
        self.side.print_flow.invalidate()
        from .live import LiveDesk
        entering=not self.on_home()
        if not hasattr(self, "home"):
            self.home = LiveDesk(self)
            self.centralWidget().layout().addWidget(self.home, 1)
        if entering:self.home.inherit_scope()
        self.book.scan_controls()
        self.sidebar.hide()
        self.page_stack.hide()
        self.statusBar().hide()
        self.home.show()
        self.show()
        if hasattr(self,"home"): self.home.schedule()
        return self.home

    def start_dispatch(self):
        """独立启动直接显示发货台，按需打开原排单、文档或画板。"""
        from .dispatch import DispatchWindow
        if self.dispatch_window is None:
            self.dispatch_window=DispatchWindow(self)
        w=self.dispatch_window
        self.hide()
        w.show()
        w.activateWindow()
        w.rejected.connect(self._close_home)
        return w

    def _close_home(self):
        if not self.isVisible() and self.close() and self.tray_icon is None:
            QApplication.instance().quit()

    def open_dispatch(self, *, task="",paths=None,page_id="",digest=""):
        from .dispatch import DispatchWindow
        if self.dispatch_window is None:
            self.dispatch_window = DispatchWindow(self)
        try:
            desk=self.dispatch_window
            if not task and not paths:
                desk.sync()
            desk.refresh()
            if task or paths:
                desk.tabs.setCurrentIndex(0)
                desk.wave.setCurrentIndex(0)
                desk.filter.setCurrentIndex(0)
                desk.search.clear()
                if paths:
                    from .review import guard
                    QTimer.singleShot(0,lambda:guard(desk,lambda:desk.flow.start(paths,supplement=bool(digest),expected=digest)))
                elif page_id:
                    target=next((i for i,p in enumerate(desk.preview) if p["page_id"]==page_id),None)
                    if target is not None:
                        desk.table.setCurrentCell(target,1)
                        QTimer.singleShot(0,lambda:desk.proof_for_row(force=True))
                    else:
                        desk.status.setText("当前页已锁定或未唯一关联，请到批次记录或异常列表核对。")
                else:
                    from .review import guard
                    QTimer.singleShot(0,lambda:guard(desk,lambda:desk.task(task)))
            else:
                desk.prefer_labels()
        except Exception as exc:
            QMessageBox.warning(self,"发货工作台",f"订单核对失败，请重试。{exc}")
            return
        self.dispatch_window.exec()
        if self.on_home():
            if hasattr(self,"home"): self.home.schedule()
        # 结束模态对话框后，焦点可能仍属于已关闭的窗口，导致主窗口快捷键失效。
        if self.isVisible() and not self.isMinimized():
            self.activateWindow()
            if self.page_stack.currentIndex() == 0:
                self.table_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def refresh_goods_review(self, parcels=None):
        by_page, by_tracking = {}, {}
        if parcels is None:
            parcels=self.shipping.pending(self.records)
        from ..dispatch import summarize
        _, ready, pieces = summarize(parcels)
        self.badge_ready.setText(str(ready))
        self.badge_ready.setToolTip(f"已核实且尚未锁定的 {ready} 包，共 {pieces} 件")
        for parcel in parcels:
            if not parcel["issue"]:
                continue
            if parcel["page_id"]:
                by_page[parcel["page_id"]] = parcel["issue"]
            elif parcel["items"][0]["tracking"]:
                by_tracking[parcel["items"][0]["tracking"]] = parcel["issue"]
        changed = False
        for rec in self.records:
            issue = by_page.get(rec.page_id) or by_tracking.get(rec.tracking_no.upper(), "")
            if issue != getattr(rec, "_dispatch_issue", ""):
                rec._dispatch_issue = issue
                changed = True
        if changed:
            self.proxy_model._refresh_filter()
            self.table_view.viewport().update()
            self._refresh_current_drawer()
        self._update_counters_and_badges()

    def _refresh_dispatch(self):
        if self.on_home():
            if hasattr(self,"home"): self.home.schedule()
            if not (self.dispatch_window and self.dispatch_window.isVisible()):
                return
        if self.dispatch_window is not None and self.dispatch_window.isVisible():
            self.dispatch_window.refresh()
        else:
            self.refresh_goods_review()

    @property
    def recognition(self):
        if self._recognition is None:
            from ..recognition_cloud import Gateway
            self._recognition = Gateway(self.dirs["data"]/"recognition.sqlite")
            if not runtime.formal():self._recognition.set_key("")
        return self._recognition

    def recognition_queue(self):
        # No configuration, meter failure or absent key must not affect local imports.
        try:
            if self._recognition or (self.dirs["data"]/"recognition.sqlite").exists() or (runtime.formal() and os.getenv("DEEPSEEK_API_KEY")):
                return self.recognition
        except Exception:
            pass
        return None

    def open_recognition(self, parent=None):
        from .recognition import RecognitionDialog
        try:
            dlg = RecognitionDialog(self, parent if isinstance(parent,QWidget) else self)
            dlg.exec()
            dlg.deleteLater()
            self.btn_recognition.setText("识别设置")
        except Exception:
            self.toast.error("识别设置无法打开，请检查数据目录。已保留本地模式。")

    def _build_workbench_page(self) -> QWidget:
        page = QWidget()
        frame=QVBoxLayout(page)
        frame.setContentsMargins(18,12,18,10)
        frame.setSpacing(9)
        from .verification import WorkSplit
        split=self.split=WorkSplit(self)
        self.work_frame=frame
        frame.addWidget(split,1)
        root=self.queue_layout=QVBoxLayout(split.queue)
        root.setContentsMargins(0,0,0,0)
        root.setSpacing(9)

        head = QHBoxLayout()
        heading = self.queue_heading = QVBoxLayout()
        heading.setSpacing(2)
        title = QLabel("排单工作台")
        title.setProperty("role", "workspace-title")
        heading.addWidget(title)
        intro = QLabel("点运单号看原件，商品待补也能打印。" if runtime.formal() else
                       "右键 AI 读写，试用不出纸。")
        intro.setProperty("role", "secondary")
        if runtime.formal():
            from PySide6.QtWidgets import QCheckBox
            self.fast = QCheckBox("高效模式")
            self.fast.setChecked(self.async_jobs.scanner.fast)
            self.fast.setToolTip("不勾选为均衡。收单、打印优先。更多 → 识别设置可离线测速。")
            self.fast.toggled.connect(self.set_fast)
            heading.addWidget(self.fast)
        else:
            heading.addWidget(intro)
        head.addLayout(heading, 1)
        self.btn_recognition = QPushButton("识别设置")
        self.btn_recognition.setMinimumHeight(34)
        self.btn_recognition.clicked.connect(self.open_recognition)
        self.btn_recognition.hide()
        from .queue_side import action
        self.demo=action(head,"试用 9 张",self.seed_demo)
        from . import priority
        self.priority_button=action(head,"单号表排序", lambda:priority.show_menu(self))
        self.priority_button.setToolTip("按表格中的单号行序排列整台面单，可下载模板、导出和撤销")
        self.priority_button.setFixedHeight(34)
        self.btn_proof=QPushButton("排单助手")
        self.btn_proof.setMinimumHeight(34)
        QShortcut(QKeySequence("Ctrl+K"), page, activated=self.open_sort_chat)
        self.btn_proof.setToolTip("Ctrl+K　按图表排单、交流与本机学习")
        self.btn_proof.clicked.connect(self.open_sort_chat)
        head.addWidget(self.btn_proof)
        self.btn_dispatch = QPushButton("装箱分单")
        self.btn_dispatch.setMinimumHeight(34)
        self.btn_dispatch.clicked.connect(self.open_dispatch)
        head.addWidget(self.btn_dispatch)
        self.btn_import = QPushButton("导入面单 / 装箱表")
        self.btn_import.setToolTip("表格用于装箱分单。按单号表排顺序，请点单号表排序。")
        self.priority_button.setProperty("variant","primary")
        self.btn_import.setMinimumHeight(34)
        self.btn_import.clicked.connect(self._on_import_files_clicked)
        head.addWidget(self.btn_import)
        self.btn_more = QPushButton("更多")
        self.btn_more.setObjectName("MoreBtn")
        self.btn_more.setAccessibleName("更多队列操作")
        self.btn_more.setFixedSize(48, 34)
        self.btn_more.setToolTip("装箱分单、读商品、导出、维护、检查更新")
        self.btn_more.clicked.connect(self._show_more_queue_menu)
        head.addWidget(self.btn_more)
        root.addLayout(head)

        summary = QFrame()
        summary.setObjectName("QueueSummary")
        self._workbench_row1 = QHBoxLayout(summary)
        row1 = self._workbench_row1
        row1.setContentsMargins(14, 7, 14, 7)
        row1.setSpacing(16)
        for attribute, text, color in (("badge_total", "全台（张）", "ink_primary"), ("badge_safe", "可首打（张）", "emerald"),
                                       ("badge_review", "打印提醒（张）", "amber"), ("badge_ready", "装箱可用（包）", "emerald"), ("badge_goods", "商品未齐（张）", "amber"),
                                       ("badge_dup", "重复面单", "crimson")):
            metric = QVBoxLayout()
            metric.setSpacing(0)
            label = QLabel(text)
            label.setProperty("role", "secondary")
            metric.addWidget(label)
            count = QLabel("0")
            count.setStyleSheet(f"color: {COLORS[color]}; font-size: 23px; font-weight: 700;")
            count.setAccessibleName(text)
            metric.addWidget(count)
            metric.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            row1.addLayout(metric, 1)
            setattr(self, attribute, count)

        # 仅在存在重复或 unknown 时出现的紧凑告警条（兼容 alert_banner / lbl_alert 属性）
        self.alert_banner = _ClickableCard()
        self.alert_banner.setObjectName("AlertBanner")
        self.alert_banner.setAccessibleName("查看待处理提醒")
        self.alert_banner.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.alert_banner.setCursor(Qt.CursorShape.PointingHandCursor)
        self.alert_banner.setStyleSheet(
            f"QFrame#AlertBanner {{ background: {COLORS['crimson_bg']}; border: 1px solid {COLORS['crimson_border']}; border-radius: 5px; }}"
            f"QFrame#AlertBanner:focus {{ border-color: {COLORS['primary']}; }}"
        )
        ab_lay = QHBoxLayout(self.alert_banner)
        ab_lay.setContentsMargins(9, 2, 9, 2)
        ab_lay.setSpacing(4)
        self.lbl_alert = QLabel("")
        self.lbl_alert.setStyleSheet(
            f"color: {COLORS['crimson']}; font-size: 11px; font-weight: 600; border: none; background: transparent;"
        )
        ab_lay.addWidget(self.lbl_alert)
        self.alert_banner.clicked.connect(self._on_alert_banner_clicked)
        self.alert_banner.hide()
        self._alert_full_text = ""
        self._alert_compact_text = ""
        row1.addWidget(self.alert_banner, alignment=Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(summary)

        list_actions = QHBoxLayout()
        list_actions.setSpacing(6)
        list_label = QLabel("点蓝色单号看原件")
        list_label.setProperty("role", "section-title")
        list_actions.addWidget(list_label)
        list_actions.addStretch(1)
        self.btn_goods=action(list_actions,"批次商品",lambda:self.side.batch())
        self.btn_goods.setToolTip("核对批次商品与印时明细")
        self.mutations = QWidget()
        actions = QHBoxLayout(self.mutations)
        actions.setContentsMargins(0,0,0,0)
        actions.setSpacing(5)
        list_actions.addWidget(self.mutations)
        self.btn_remove=action(actions,"移出所选",lambda:self.discard_selected(False))
        self.btn_remove.setStyleSheet("color:#BA2626")
        self.btn_keep=action(actions,"按号留一",lambda:self.discard_selected(True))
        self.btn_keep.setToolTip("只删已选的同店、同批、同包复收页，保留明确的首张")
        self.btn_undo=action(actions,"撤销移出",self.undo_selected)
        self.btn_recent_misprint = QPushButton("错打处理")
        self.btn_recent_misprint.setProperty("variant", "warning-soft")
        self.btn_recent_misprint.setFixedHeight(28)
        self.btn_recent_misprint.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_recent_misprint.setToolTip("对最近一次打印批次执行「这次打印不算」回退或「重新打印本批次」")
        self.btn_recent_misprint.clicked.connect(self._on_recent_misprint_clicked)
        self.btn_recent_misprint.hide()

        lbl_pr = QLabel("打印机")
        lbl_pr.setProperty("role", "secondary")
        self.cb_printer = _ElidedComboBox()
        self.cb_printer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cb_printer.setMinimumContentsLength(10)
        self.cb_printer.setMinimumWidth(210)
        self.cb_printer.setMaximumWidth(250)
        self.cb_printer.setFixedHeight(32)
        self.cb_printer.setAccessibleName("面单目标打印机")
        lbl_pr.setBuddy(self.cb_printer)
        self.cb_printer.currentTextChanged.connect(self._on_workbench_printer_changed)
        self.cb_printer.currentTextChanged.connect(lambda _:self._update_counters_and_badges() if hasattr(self,'intake') else None)

        self.btn_toggle_drawer = QPushButton("核验详情")
        self.btn_toggle_drawer.setProperty("toggle-pill", "true")
        self.btn_toggle_drawer.setCheckable(True)
        self.btn_toggle_drawer.setChecked(True)
        self.btn_toggle_drawer.setFixedHeight(28)
        self.btn_toggle_drawer.toggled.connect(self._on_drawer_toggled)

        row2 = QHBoxLayout()
        row2.setSpacing(5)

        self.edt_search = QLineEdit()
        self.edt_search.setPlaceholderText("筛选 / 扫码定位 (Ctrl+F)")
        self.edt_search.setClearButtonEnabled(True)
        self.edt_search.setMinimumWidth(110)
        self.edt_search.setFixedHeight(31)
        self.edt_search.setAccessibleName("筛选或扫码定位")
        self.edt_search.textEdited.connect(self._on_search_user_edited)
        self.edt_search.textChanged.connect(self._on_search_text_changed)
        self.edt_search.returnPressed.connect(self._on_search_return_pressed)
        row2.addWidget(self.edt_search, stretch=1)

        # 状态快筛胶囊组
        self._status_pill_group = QButtonGroup(self)
        self._status_pill_group.setExclusive(True)
        self._status_pills: dict[str, QPushButton] = {}
        pill_defs = [
            ("work", "待处理"),
            ("all", "全部"),
            ("printable", "可打"),
            ("review", "打印提醒"),
            ("goods", "商品未齐"),
            ("duplicate", "重复"),
            ("submitted", "提交历史"),
            ("unknown", "回执待核"),
            ("failed", "失败"),
        ]
        self.filter_compact = QComboBox()
        self.filter_compact.setAccessibleName("状态筛选")
        self.filter_compact.setMinimumWidth(102)
        self.filter_compact.activated.connect(lambda i:self._status_pills[self.filter_compact.itemData(i)].click())
        row2.addWidget(self.filter_compact)
        self.filters = QWidget()
        filters = QHBoxLayout(self.filters)
        filters.setContentsMargins(0,0,0,0)
        filters.setSpacing(5)
        row2.addWidget(self.filters)
        for key, label in pill_defs:
            self.filter_compact.addItem(label,key)
            btn = QPushButton(label)
            btn.setProperty("pill", "true")
            btn.setCheckable(True)
            btn.setFixedHeight(26)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if key == "all":
                btn.setChecked(True)
            if key in ("unknown", "failed"):
                btn.hide()
            btn.clicked.connect(lambda _=False, k=key: self._on_status_pill_clicked(k))
            self._status_pill_group.addButton(btn)
            self._status_pills[key] = btn
            filters.addWidget(btn)

        # 「按快递分组」一键开关
        self.btn_group_carrier = QPushButton("快递分组")
        self.btn_group_carrier.setToolTip("按快递公司分组聚合显示")
        self.btn_group_carrier.setProperty("toggle-pill", "true")
        self.btn_group_carrier.setCheckable(True)
        self.btn_group_carrier.setFixedHeight(28)
        self.btn_group_carrier.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_group_carrier.toggled.connect(self._on_group_carrier_toggled)
        row2.addWidget(self.btn_group_carrier)

        # 排序规则快捷下拉（第一项固定为默认同款 SKU 邻近规则，后接外置规则与内置方案）
        self.cb_rules = _ElidedComboBox()
        self.cb_rules.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cb_rules.setMinimumContentsLength(8)
        self.cb_rules.setMinimumWidth(112)
        self.cb_rules.setMaximumWidth(182)
        self.cb_rules.setFixedHeight(28)
        self.cb_rules.setToolTip(f"{DEFAULT_SKU_CLUSTER_RULE_NAME}：{DEFAULT_SKU_CLUSTER_DESCRIPTION}")
        self.cb_rules.activated.connect(self._on_quick_sort_activated)
        self.cb_rules.setParent(self)
        self.cb_rules.hide()

        self.queue_tools = QVBoxLayout()
        self.queue_tools.addLayout(row2)
        root.addLayout(self.queue_tools)

        # 自定义导出规则快捷按钮区（1~2 个按钮直接在原界面显示；若全部停用则回退显示默认「导出Excel」）
        self._workbench_export_btn_layout = QHBoxLayout()
        self._workbench_export_btn_layout.setContentsMargins(0, 0, 0, 0)
        self._workbench_export_btn_layout.setSpacing(5)
        self.workbench_export_rule_buttons: list[QPushButton] = []
        list_actions.addLayout(self._workbench_export_btn_layout)

        self.btn_export_xlsx = QPushButton("导出Excel")
        self.btn_export_xlsx.setFixedHeight(28)
        self.btn_export_xlsx.clicked.connect(self._on_export_xlsx_clicked)
        list_actions.addWidget(self.btn_export_xlsx)
        self._rebuild_workbench_export_buttons()
        actions.addWidget(self.btn_recent_misprint)
        self.btn_toggle_drawer.hide()
        list_actions.addWidget(self.btn_toggle_drawer)
        self.queue_tools.addLayout(list_actions)

        station = QFrame()
        station.setObjectName("PrintStation")
        output = QHBoxLayout(station)
        output.setContentsMargins(12, 6, 8, 6)
        output.setSpacing(8)
        selected = QVBoxLayout()
        selected.setSpacing(1)
        print_title = self.print_title = QLabel("按原件打印")
        print_title.setProperty("role", "section-title")
        selected.addWidget(print_title)
        self.print_selection = QLabel("尚未勾选面单")
        self.print_selection.setProperty("role", "secondary")
        self.print_selection.setMinimumWidth(120)
        self.print_selection.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        selected.addWidget(self.print_selection)
        output.addLayout(selected, 1)
        output.addWidget(lbl_pr)
        output.addWidget(self.cb_printer)
        self.btn_print = QPushButton("确认打印")
        self.btn_print.setProperty("variant", "secondary")
        self.btn_print.setMinimumHeight(34)
        self.btn_print.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_print.clicked.connect(self._on_confirm_print_clicked)
        output.addWidget(self.btn_print)
        self.btn_direct=action(output,"直接打印",lambda:self.side.print_flow.send(False),True)
        self.btn_direct.setFixedHeight(34)

        # ---------------- 主体区：Model/View 表格 + 可折叠右侧核验抽屉 ----------------
        body_row = QHBoxLayout()
        body_row.setSpacing(10)

        self.table_view = WaybillTableView(self)
        self.table_view.bind_models(self.table_model, self.proxy_model)
        self.table_view.before_selection.connect(self.flush_pending_search)
        self.table_view.setAccessibleName("排单列表。空格勾选，回车查看原件，Alt 加上下方向键调序")
        self.table_view.apply_column_config(self.table_column_config)
        self.table_view.tracking_copied.connect(self._on_tracking_copied)
        self.table_view.page_selected.connect(self._on_table_page_selected)
        self.table_view.select_all_applied.connect(self._on_header_select_all_applied)
        self.table_view.status_hint.connect(self._on_table_status_hint)
        self.table_view.column_layout_changed.connect(self._on_table_column_layout_changed)
        self.table_view.drag_reordered.connect(self._on_table_drag_reordered)
        self.table_view.action_reprocess_requested.connect(self.reprocess_page_by_id)
        self.table_view.action_manual_override_requested.connect(self.open_manual_override_dialog)
        self.table_view.action_move_requested.connect(self._on_context_move_page)
        self.table_view.action_preview_hd_requested.connect(self._on_context_preview_hd)
        self.table_view.action_export_sample_requested.connect(self._on_context_export_sample)
        self.table_view.action_remove_page_requested.connect(self._on_remove_single_page)
        self.table_view.action_archive_page_requested.connect(self._on_archive_single_page_requested)
        self.table_view.action_misprint_batch_requested.connect(self.open_misprint_recovery_dialog)
        body_row.addWidget(self.table_view, stretch=1)

        self.detail_drawer = WaybillDetailDrawer(self)
        self.detail_drawer.set_privacy_redacted(self._prefs["privacy_redacted"])
        self.detail_drawer.collapse_requested.connect(lambda: self.set_drawer_visible(False))
        self.detail_drawer.tracking_copied.connect(self._on_tracking_copied)
        self.detail_drawer.reprocess_requested.connect(self.reprocess_page_by_id)
        self.detail_drawer.goods_requested.connect(self.resolve_goods)
        self.detail_drawer.manual_override_requested.connect(self.open_manual_override_dialog)
        self.detail_drawer.preview_requested.connect(self.request_preview_for_page)
        self.detail_drawer.btn_ad.clicked.connect(self.edit_label_output)
        self.detail_drawer.view.enlarge.connect(lambda:split.toggle_large(self.detail_drawer.view))
        split.addWidget(self.detail_drawer)
        self._drawer_effect = QGraphicsOpacityEffect(self.detail_drawer)
        self._drawer_effect.setOpacity(1)
        self._drawer_effect.setEnabled(False)
        self.detail_drawer.setGraphicsEffect(self._drawer_effect)
        self._drawer_enter = QPropertyAnimation(self._drawer_effect, b"opacity", self)
        self._drawer_enter.setDuration(145)
        self._drawer_enter.setStartValue(.68)
        self._drawer_enter.setEndValue(1.)
        self._drawer_enter.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._drawer_enter.finished.connect(lambda: self._drawer_effect.setEnabled(False))
        self.set_drawer_visible(False,user_action=False)

        from .queue_side import Side
        self.summary=summary
        self.intro=intro
        self.list_label=list_label
        self.side=Side(self,split)
        self.table_view.original_requested.connect(self.side.original)
        root.addLayout(body_row, stretch=1)
        frame.addWidget(station)
        return page

    # ------------------------------------------------------------------
    # 系统托盘与窗口生命周期
    # ------------------------------------------------------------------
    def _init_system_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        if not self._app_icon.isNull():
            tray.setIcon(self._app_icon)
        tray.setToolTip("顺单聚合打印台 · 正在检测接收通道")

        menu = QMenu(self)
        act_open = QAction("打开主界面", menu)
        act_open.triggered.connect(self._restore_from_tray)
        menu.addAction(act_open)

        self._tray_status_action = QAction("状态：正在检测虚拟打印网关…", menu)
        self._tray_status_action.setEnabled(False)
        menu.addAction(self._tray_status_action)

        menu.addSeparator()

        act_restart = QAction("重启后台收单", menu)
        act_restart.triggered.connect(self.restart_harvester)
        menu.addAction(act_restart)

        menu.addSeparator()

        act_quit = QAction("彻底退出程序", menu)
        act_quit.triggered.connect(self.force_quit)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray_icon = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        # Windows 前台置顶兜底：确保二次双击或托盘点击真正将窗口带到前台
        if sys.platform == "win32" and not self._is_headless:
            try:
                import ctypes

                hwnd = int(self.winId())
                user32 = ctypes.windll.user32
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    def request_external_activate(self, files: list[str] | None = None) -> None:
        """供单实例命名管道后台线程安全投递窗口唤醒事件至主线程。"""
        self._harvester_bridge.external_activate.emit(list(files or []))

    def _on_external_instance_activate(self, files: list[str]) -> None:
        self._restore_from_tray()
        valid_paths = [Path(f) for f in files if f and Path(f).exists()]
        if valid_paths:
            self.load_xps_files_async(valid_paths)
        else:
            self.toast.info("顺单聚合打印台已在运行，已为您唤至前台")

    def force_quit(self) -> None:
        self._force_quit = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        can_minimize = (
            not self._force_quit
            and not self._is_headless
            and self._prefs.get("minimize_to_tray", True)
            and self.tray_icon is not None
            and self.tray_icon.isVisible()
        )
        if can_minimize:
            event.ignore()
            self.hide()
            self.tray_icon.showMessage(
                "顺单聚合打印台仍在后台运行",
                f"{self.lbl_hb_title.text()}。右键托盘图标可查看状态或彻底退出。",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )
            return

        switching = getattr(self, "_version_change", False)
        if switching:
            from .update_dialog import busy
            try:
                safe = not busy(self)
            except Exception:
                safe = False
            if not safe:
                self._force_quit = False
                event.ignore()
                self.showNormal()
                self.toast.warning("正在处理作业或存在未核对的打印回执，已保留窗口，请完成后再退出。")
                return

        flow = getattr(self.dispatch_window,"flow",None)
        if flow and flow.job:
            flow.cancel()
            event.ignore()
            QTimer.singleShot(150,self.close)
            return
        if self.page_assistant.tasks.job:
            self.page_assistant.tasks.cancel()
            event.ignore()
            QTimer.singleShot(100,self.close)
            return
        if self.page_assistant.jobs.busy:
            self.page_assistant.stop(all_conversations=True)
            event.ignore()
            QTimer.singleShot(150, self.close)
            return
        if self.page_thermal.preview is not None:
            event.ignore()
            self.page_thermal.preview.raise_()
            return
        if not self.page_thermal.can_discard():
            self._force_quit = False
            event.ignore()
            return

        if switching:
            try:
                safe = not busy(self) and (not self._tcp_receiver or self._tcp_receiver.prepare_update_shutdown())
            except Exception:
                safe = False
            if not safe:
                self._force_quit = False
                event.ignore()
                self.showNormal()
                self.toast.warning("有新作业，退出已暂停，请处理后再试。")
                return
        self.gateway.close()
        if getattr(self, "_updates", None):
            self._updates.cancel.set()
        for pasted in self.page_assistant.pasted:
            try:
                pasted.unlink(missing_ok=True)
            except OSError:
                pass

        self.legacy_quantities.stop()
        self.book.shutdown()
        for timer in (self.receipt_timer,self._ocr_timer,self.mode_timer,self.intake.timer,self.intake.advanced,self.intake.relink_timer):
            timer.stop()
        self.arrival_ai.shutdown()
        self.reader.cancel.set()
        self.reader.job=""
        if self.split.save.isActive():
            self.split.save.stop()
            self._save_ui_prefs()
        self.side.ai.cancel.set()
        if hasattr(self.side,"assistant"):
            self.side.assistant.cancel.set()
            self.side.assistant.scope_timer.stop()
        if hasattr(self,"home"):
            self.home.retire()
        # 彻底退出：优雅释放本地 TCP 监听 Socket、停止后台线程、常驻 WPF 渲染子进程与 WAL 数据库
        self._stop_tcp_receiver(close_logger=True)
        self._stop_harvester_thread()
        if hasattr(self._harvester, "close"):
            try:
                self._harvester.close()
            except Exception:
                pass
        try:
            self.async_jobs.shutdown(wait_ms=4000, shutdown_preview=True)
        except Exception:
            pass
        try:
            shutdown_default_preview_worker()
        except Exception:
            pass
        try:
            shutdown_default_ocr_manager()
        except Exception:
            pass
        try:
            self.history_db.close()
        except Exception:
            pass
        try:
            cleanup_stale_temp_files(self.dirs["tmp"], max_age_seconds=0.0)
        except Exception:
            pass
        if self.tray_icon is not None:
            self.tray_icon.hide()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if not hasattr(self, "_screen_timer"):
            self._screen_timer = QTimer(self, interval=140, singleShot=True)
            self._screen_timer.timeout.connect(self._fit_work_area)
            self.windowHandle().screenChanged.connect(self._watch_screen)
            self._watch_screen(self.screen())
            self._screen_timer.stop()  # initial size already uses the primary work area

    def _watch_screen(self, screen):
        old = getattr(self, "_active_screen", None)
        if old is not None:
            try:
                old.availableGeometryChanged.disconnect(self._work_area_changed)
            except (RuntimeError, TypeError):
                pass  # the old display can already have been disconnected
        self._active_screen = screen
        if screen:
            screen.availableGeometryChanged.connect(self._work_area_changed)
            self._screen_timer.start()

    def _work_area_changed(self, area):
        self._screen_timer.start()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "_screen_timer"):
            self._screen_timer.start()

    def _fit_work_area(self):
        # Qt applies native DPI and frame changes asynchronously. Let a move finish first.
        if not self.isVisible() or self.isMaximized() or self.isMinimized() or self.isFullScreen():
            return
        if QApplication.mouseButtons() & Qt.LeftButton:
            self._screen_timer.start()
            return
        area = self.screen().availableGeometry()
        frame = self.frameGeometry()
        if not area.isValid() or area.contains(frame):
            return
        extra = frame.size() - self.size()
        self.resize(min(self.width(), area.width() - extra.width() - 2),
                    min(self.height(), area.height() - extra.height() - 2))
        frame = self.frameGeometry()
        self.move(max(area.left(), min(frame.left(), area.right() - frame.width() + 1)),
                  max(area.top(), min(frame.top(), area.bottom() - frame.height() + 1)))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_header_layout()

    def fit_queue_controls(self, left):
        # 根据左栏实际宽度收纳工具，筛选和低频动作始终可达。
        short = self.height() < 610
        low = self.height() < 508
        inline = low and left >= 310
        self.queue_layout.setSpacing(3 if self.height() < 400 else 5 if short else 9)
        self.queue_heading.setDirection(QHBoxLayout.LeftToRight if low and left >= 380 else QVBoxLayout.TopToBottom)
        self.queue_tools.setDirection(QHBoxLayout.LeftToRight if inline else QVBoxLayout.TopToBottom)
        self.queue_tools.setStretch(0, int(inline))
        if hasattr(self, "receipt_list"):
            self.receipt_list.setMinimumHeight(56 if self.height() < 400 and left >= 380 else 30)
            self.receipt_list.setMaximumHeight(56 if self.height() < 400 else 86)
        # Reserve a full checkbox and tracking row even when the receipt list is open.
        table = self.table_view
        one_row = (table.horizontalHeader().sizeHint().height() + table.verticalHeader().defaultSectionSize()
                   + table.horizontalScrollBar().sizeHint().height() + 2 * table.frameWidth())
        table.setMinimumHeight(one_row if short else 0)
        self.intro.setVisible(not runtime.formal() and left >= 660 and not short)
        self.summary.setVisible(left >= 805 and self.height() >= 508)
        self.btn_proof.setVisible(left >= 650)
        self.btn_dispatch.hide()
        self.priority_button.setVisible(left >= 430)
        self.btn_import.setText("导入面单 / 装箱表" if left>=640 else "导入")
        self.list_label.setVisible(left >= 810 and not inline)
        self.btn_group_carrier.hide()
        status = self.proxy_model.status_filter
        self._sync_status_pills_ui(status)
        self.filter_compact.setCurrentIndex(self.filter_compact.findData(status))
        compact = inline or left < max(950, self.filters.minimumSizeHint().width() + 215)
        self.filters.setVisible(not compact)
        self.filter_compact.setVisible(compact)
        self.mutations.setVisible(left >= self.mutations.minimumSizeHint().width() + (365 if inline else 245))

    def _apply_responsive_header_layout(self) -> None:
        compact = self.width() < 1180
        if hasattr(self, "sidebar"):
            self.sidebar.setFixedWidth(124 if self.width() < 840 else 143 if self.width() < 1050 else 166)
            self.sidebar_name.setText("顺单" if self.width() < 1050 else "顺单打印工作台")
            short = self.height() < 540
            tight = self.height() < 438
            self.sidebar.layout().setContentsMargins(9, 4 if tight else 8 if short else 19,
                                                     9, 4 if tight else 8 if short else 12)
            self.sidebar.layout().setSpacing(1 if tight else 2 if short else 5)
            margins = (6, 4, 6, 4) if tight else (9, 8, 8, 8)
            self.heartbeat_card.layout().setContentsMargins(*margins)
            style = 'QPushButton[nav="true"] {padding:4px 6px}' if short else ""
            if tight:
                style = 'QPushButton[nav="true"] {padding:1px 5px;font-size:13px}'
            if self.sidebar.styleSheet() != style:
                self.sidebar.setStyleSheet(style)
        if hasattr(self,"side"):
            tiny = self.width() < 840
            self.split.queue.setMinimumWidth(276 if tiny else 334)
            edge = 5 if tiny else 9 if self.width() < 1050 else 18
            pad = 3 if self.height() < 400 else 6 if self.height() < 540 else 11
            self.work_frame.setContentsMargins(edge,pad,edge,pad)
            self.work_frame.setSpacing(pad)
            self.side.adapt()
        if hasattr(self, "_workbench_row1"):
            self._workbench_row1.setSpacing(10 if compact else 16)
        if hasattr(self, "cb_printer"):
            self.cb_printer.setMinimumWidth(138 if compact else 210)
            self.cb_printer.setMaximumWidth(168 if compact else 250)
            self.cb_printer.setToolTip(self.cb_printer.currentText().strip())
        if hasattr(self, "cb_rules"):
            self.cb_rules.setMinimumWidth(112 if compact else 172)
            self.cb_rules.setMaximumWidth(140 if compact else 206)
        if hasattr(self, "lbl_alert") and self._alert_full_text:
            self.lbl_alert.setText(self._alert_compact_text if compact else self._alert_full_text)
            self.alert_banner.setToolTip(self._alert_full_text)

    # ------------------------------------------------------------------
    # 侧栏切换与抽屉控制
    # ------------------------------------------------------------------
    def on_home(self):
        return hasattr(self, "home") and not self.home.isHidden()

    def switch_page(self, index: int) -> None:
        if self.on_home():
            self.home.hide()
            self.sidebar.show()
            self.page_stack.show()
            self.statusBar().show()
            self.refresh_goods_review()
        idx = max(0, min(self.page_stack.count() - 1, int(index)))
        if idx not in (0,2):
            self.tools_toggle.setChecked(True)
        nav_has_focus = any(btn.hasFocus() for btn in self._nav_buttons)
        if self.page_stack.currentIndex()==2 and idx!=2:
            self.lbl_status_left.setText("就绪")
        self.page_stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == idx)
            btn.setProperty("active", "true" if i == idx else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if nav_has_focus:
            self._nav_buttons[idx].setFocus(Qt.FocusReason.OtherFocusReason)
        self.lbl_status_right.setVisible(idx == 0)
        if idx == 2:
            if getattr(self, "_book_revisit", False):
                self._book_revisit = False
                self.book.show_prints()
            self._sync_ledger_page()
        elif idx == 3:
            self._sync_settings_printer_form()
            self.page_settings.refresh_operation_logs()

    def _keyboard_page(self, index: int) -> None:
        self.switch_page(index)
        self._nav_buttons[index].setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _on_print_shortcut(self) -> None:
        if self.on_home():
            self.home.preview()
            return
        page = self.page_stack.currentWidget()
        if page is self.page_workbench:
            self._on_confirm_print_clicked()
        elif page is self.page_thermal:
            self.page_thermal.open_preview()

    def set_drawer_visible(self, visible: bool, *, user_action: bool = True) -> None:
        if visible and hasattr(self,"side"):
            self.side.dismiss()
        if user_action:
            self._user_pinned_drawer = bool(visible)
        animate = visible and user_action and self.detail_drawer.isHidden() and not self._prefs["reduce_motion"]
        self._drawer_enter.stop()
        self._drawer_effect.setEnabled(animate)
        if not visible:
            self.detail_drawer._remask_preview()
        self.detail_drawer.setVisible(bool(visible))
        if hasattr(self,"side"):
            self.split.place()
        if animate:
            self._drawer_enter.start()
        self.btn_toggle_drawer.blockSignals(True)
        self.btn_toggle_drawer.setChecked(bool(visible))
        self.btn_toggle_drawer.blockSignals(False)

    def _on_drawer_toggled(self, checked: bool) -> None:
        self.set_drawer_visible(checked, user_action=True)

    # ------------------------------------------------------------------
    # 异步任务信号连接
    # ------------------------------------------------------------------
    def _connect_async_signals(self) -> None:
        self.async_jobs.job_progress.connect(self._on_async_progress)
        self.async_jobs.job_failed.connect(self._on_async_failed)
        self.async_jobs.import_finished.connect(self._on_async_import_finished)
        self.async_jobs.reprocess_finished.connect(self._on_async_reprocess_finished)
        self._ocr_rows = {}
        self._ocr_timer = QTimer(self, singleShot=True)
        self._ocr_timer.timeout.connect(self._flush_ocr_rows)
        self.async_jobs.ocr_backfill_page_ready.connect(self._queue_ocr_row)
        self.async_jobs.ocr_backfill_finished.connect(self._on_async_ocr_backfill_finished)
        self.async_jobs.print_finished.connect(self._on_async_print_finished)
        self.async_jobs.export_finished.connect(self._on_async_export_finished)
        self.async_jobs.preview_ready.connect(self._on_async_preview_ready)
        self.async_jobs.printer_task_finished.connect(self._on_async_printer_task_finished)

    def _on_async_progress(self, _job_id: str, cur: int, total: int, message: str) -> None:
        self.lbl_status_left.setText(message or f"处理中 {cur}/{total}")

    def _on_async_failed(self, _job_id: str, kind: str, error_msg: str) -> None:
        if self.gateway.closed:
            return
        if self.gateway.install == _job_id and _job_id:
            self._on_async_printer_task_finished(_job_id, "install_virtual", (False, error_msg))
            return
        if _job_id==getattr(self,"_detail_job",None):
            self._detail_job=""
            self.toast.warning("旧队列详单未能全部核对，保留原件，请重开检查")
        if kind == "thermal" or (hasattr(self,"reader") and _job_id==self.reader.job):
            return
        if kind=="print" and runtime.formal():
            self._pending_print_scopes.pop(_job_id,None)
            self.pending_unknown_batches=self.history_db.unresolved()
            self.page_settings.refresh_operation_logs()
            if hasattr(self,"home"): self.home.schedule()
        self.lbl_status_left.setText(f"后台任务异常 ({kind}): {error_msg}")
        self.toast.error(f"操作失败：{error_msg}")

    # ------------------------------------------------------------------
    # 启动崩溃恢复与队列还原
    # ------------------------------------------------------------------
    def _startup_recover_and_restore(self) -> None:
        recovered = self.history_db.recover_interrupted_batches()
        existing_unknowns = [
            b
            for b in self.history_db.unresolved()
            if b.get("status") == BATCH_STATE_UNKNOWN
        ]
        # 合并去重（按 batch_id）
        by_id: dict[str, dict[str, Any]] = {}
        for b in recovered + existing_unknowns:
            bid = str(b.get("batch_id") or "")
            if bid:
                by_id[bid] = b
        self.pending_unknown_batches = list(by_id.values())

        # 恢复上次未清空的活跃队列
        active_pages = self.history_db.load_active_pages()
        if active_pages:
            for rec in active_pages:
                rec.selected=False
                if rec.file_sha256:
                    self._active_session_hashes.add(rec.file_sha256)
            self.table_model.set_records(active_pages)
            if any(r.source_format=="XPS" and not r.detail for r in active_pages):
                from ..detail_links import upgrade
                enabled=self.print_settings_store.ocr_enabled
                self._detail_job=self.async_jobs.submit_dispatch(lambda:upgrade(self.history_db,enabled))
            self.refresh_goods_review()
            resume = [r for r in active_pages if r.product_issue == "待补识别" and not r.manual_verified]
            if resume and self.print_settings_store.ocr_enabled:
                self.async_jobs.submit_ocr_backfill(resume, automatic=True, history_db=self.history_db, existing_records=active_pages)
            self.lbl_status_left.setText(f"已从本地数据库恢复 {len(active_pages)} 张工作台面单")

        self._update_counters_and_badges()

    def open_unknown_recovery_dialog(self, *, auto_exec: bool = True) -> UnknownRecoveryDialog | None:
        """打开上次中断遗留 unknown 批次人工核对弹窗。"""
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        unknowns = [
            b
            for b in self.history_db.unresolved()
            if b.get("status") == BATCH_STATE_UNKNOWN
        ]
        self.pending_unknown_batches = unknowns
        if not unknowns:
            return None

        tracking_map = {ensure_record_page_id(r): (r.tracking_no or r.page_id) for r in self.records}
        from ..book_recovery import tracking
        with self.history_db.batch_transaction(read_only=True) as con:
            for batch in unknowns:
                for a in batch["attempts"]:
                    code=tracking(con,a)
                    if code:tracking_map[a["page_id"]]=code
        dlg = UnknownRecoveryDialog(unknowns, self.history_db, page_tracking_map=tracking_map, parent=self)
        dlg.batch_reconciled.connect(self._on_unknown_batch_reconciled)
        if auto_exec:
            self.table_model.set_mutations_paused(True)
            try:
                dlg.exec()
            finally:
                self.table_model.set_mutations_paused(False)
        return dlg

    def _on_unknown_batch_reconciled(self, batch_id: str, resolution: str) -> None:
        """unknown 批次核对后同步原地刷新工作台相关页状态与打印台账。"""
        fresh_pages = {ensure_record_page_id(r): r for r in self.history_db.load_active_pages()}
        for rec in list(self.records):
            pid = ensure_record_page_id(rec)
            if pid in fresh_pages:
                updated = fresh_pages[pid]
                if rec.last_batch_id == batch_id or rec.batch_state != updated.batch_state:
                    rec.last_batch_id,rec.last_attempt_id = updated.last_batch_id,updated.last_attempt_id
                    rec.batch_state = updated.batch_state
                    rec.print_status = updated.print_status
                    rec.selected = False
                    rec.review_reasons = list(updated.review_reasons)
                    rec.needs_review = updated.needs_review
                    self.table_model.update_record_in_place(rec)

        self.pending_unknown_batches = [
            b for b in self.history_db.unresolved() if b.get("status") == BATCH_STATE_UNKNOWN
        ]
        from ..book import outstanding
        batch=self.history_db.get_print_batch(batch_id)
        touched={a["page_id"] for a in batch["attempts"]} if batch else set()
        other={r.last_batch_id for pid,r in fresh_pages.items() if pid in touched and r.last_batch_id!=batch_id}
        closed=resolution=="confirmed" and self.finish_book(batch_id)
        if other:
            for run in outstanding(self.history_db):
                if run in other:closed=self.finish_book(run) or closed
        if closed:return
        if resolution=="confirmed":
            batch=self.history_db.get_print_batch(batch_id)
            if batch:
                try:
                    registered=[a["page_id"] for a in batch["attempts"] if a["status"]=="confirmed"
                                and (a["page_id"] not in fresh_pages or fresh_pages[a["page_id"]].tracking_no)]
                    if registered:self.shipping.registered_print(batch_id,registered)
                except Exception:
                    self.toast.warning("出纸已核实，原发货批次请人工复查")
        current=set(fresh_pages)-{r.page_id for r in self.records}
        if current:
            self._restore_unchecked(list(fresh_pages.values()))
        self.page_settings.refresh_operation_logs()
        if hasattr(self,"home"): self.home.schedule()
        self._update_counters_and_badges()
        self._sync_ledger_page()
        self._refresh_current_drawer()
        label = "已确认出纸" if resolution == "confirmed" else "已标记未出纸，可手动重勾"
        self.toast.success(f"批次 {batch_id} {label}")

    # ------------------------------------------------------------------
    # 虚拟打印网关状态与热敏打印机列表（纯异步）
    # ------------------------------------------------------------------
    def _effective_tcp_port(self) -> int:
        if self._tcp_receiver is not None and self._tcp_receiver.bound_port > 0:
            return int(self._tcp_receiver.bound_port)
        return int(self.gateway_settings.tcp_port)

    def _resolve_virtual_status(self) -> VirtualPrinterStatus:
        runtime.require_formal()
        fn = _compat_symbol("get_virtual_printer_status", get_virtual_printer_status)
        alive = bool(self._tcp_receiver and self._tcp_receiver.check_channel())
        err = self._tcp_receiver.listen_error if self._tcp_receiver is not None else ""
        return fn(
            VIRTUAL_PRINTER_NAME,
            expected_port=self.gateway_settings.tcp_port,
            expected_host=self.gateway_settings.tcp_host,
            listener_alive=alive,
            listener_error=err,
            inspect_queue=True,
        )

    def _resolve_list_printers(self) -> list[str]:
        runtime.require_formal()
        fn = _compat_symbol("list_printers", list_printers)
        return fn(exclude_names={VIRTUAL_PRINTER_NAME})

    def refresh_virtual_printer_status_async(self) -> str:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        return self.gateway.refresh()

    def refresh_target_printers_async(self) -> str:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        return self.async_jobs.submit_printer_task("list_printers", task_fn=self._resolve_list_printers)

    def refresh_target_printers(self) -> None:
        """同步刷新打印机下拉（兼容 app.py 自动化钩子调用）。"""
        try:
            printers = self._resolve_list_printers()
        except Exception:
            printers = []
        self._apply_printer_list(printers)

    def _apply_printer_list(self, printers: Sequence[str]) -> None:
        self._syncing_printers = True
        try:
            prev = self.cb_printer.currentText().strip()
            self.cb_printer.clear()
            self.cb_printer.addItems(list(printers))
            if prev:
                idx = self.cb_printer.findText(prev)
                if idx >= 0:
                    self.cb_printer.setCurrentIndex(idx)
            cur = self.cb_printer.currentText().strip()
            self.page_settings.set_printers(printers, current=cur)
            self._sync_settings_printer_form()
        finally:
            self._syncing_printers = False

    def _apply_virtual_status(self, status: VirtualPrinterStatus) -> None:
        status = self.gateway.review(status)
        self._last_virtual_status = status
        self.refresh_mode_status()
        self.page_settings.set_virtual_status(status)
        self.page_settings.btn_install_vp.setEnabled(
            self.gateway.current and not self.gateway.install and status.can_configure)
        if self._active_wizard is not None:
            self._active_wizard.apply_status(status)

        host = status.tcp_host or self.gateway_settings.tcp_host
        port = status.tcp_port or self.gateway_settings.tcp_port

        if status.state == "listener_error":
            self.lbl_hb_dot.setStyleSheet("color: #FF9CA8; font-size: 10px; border: none;")
            retrying = self.gateway.retry_at is not None
            self.lbl_hb_title.setText("监听异常" if self.gateway.enabled else "未启用收单")
            self.lbl_hb_sub.setText("等待传输完成后重连" if retrying and self._tcp_receiver.has_active_transfer
                                     else "正在自动重连" if retrying else f"{host}:{port} 未就绪")
            tray_txt = f"状态：{self.lbl_hb_sub.text()}"
        elif status.state == "queue_error":
            self.lbl_hb_dot.setStyleSheet("color: #F4BB68; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("打印队列异常")
            self.lbl_hb_sub.setText(status.detail.split("，")[0])
            tray_txt = f"状态：{status.detail}"
        elif status.state == "checking":
            self.lbl_hb_dot.setStyleSheet("color: #F4BB68; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("正在验证收单")
            self.lbl_hb_sub.setText("等待心跳和队列")
            tray_txt = "状态：正在验证本机接收和打印队列"
        elif not status.installed or status.state == "not_installed":
            self.lbl_hb_dot.setStyleSheet("color: #F4BB68; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("虚拟网关未部署")
            self.lbl_hb_sub.setText("点击打开部署向导")
            tray_txt = "状态：虚拟打印机未部署"
        elif status.state == "tcp_ready":
            self.lbl_hb_dot.setStyleSheet("color: #70DFBA; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("TCP 收单中")
            beat = self.gateway.heartbeat
            self.lbl_hb_sub.setText(f"{host}:{port}\n{beat}")
            tray_txt = f"状态：TCP {port} 收单中 · {beat} · 已收 {self._received_job_count} 批"
            self.page_settings.lbl_vp_detail.setText(f"{beat} · {status.detail}")
        elif status.state == "legacy_nul":
            self.lbl_hb_dot.setStyleSheet("color: #F4BB68; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("旧版 NUL")
            self.lbl_hb_sub.setText(f"点击一键升级至 TCP {port}")
            tray_txt = f"状态：旧版 NUL 通道（建议一键升级至 TCP {host}:{port}）"
        else:
            self.lbl_hb_dot.setStyleSheet("color: #F4BB68; font-size: 10px; border: none;")
            self.lbl_hb_title.setText("网关配置待修复")
            self.lbl_hb_sub.setText("查看设备与设置")
            tray_txt = f"状态：{status.detail}"

        if self._tray_status_action is not None:
            self._tray_status_action.setText(tray_txt)
        if self.tray_icon is not None:
            self.tray_icon.setToolTip("顺单聚合打印台 · " + tray_txt.removeprefix("状态："))

        # 若状态栏仍停留在安装/修复/卸载/检测中的过渡态文案，则随最新虚拟打印机状态同步恢复
        cur_status = (self.lbl_status_left.text() or "").strip()
        if (cur_status == getattr(self, "_gateway_footer", None)
                or cur_status.startswith(("已执行配置", "正在检测收单通道", "收单暂停 · "))):
            if status.state == "checking":
                self._set_ready_status_text("正在检测收单通道…")
            elif status.state == "queue_error":
                self._set_ready_status_text(status.detail)
            elif status.state == "listener_error":
                self._set_ready_status_text(f"端口监听异常 · {status.detail}")
            elif status.state == "tcp_ready":
                self._set_ready_status_text(f"就绪 · 本地 TCP 拦截通道（{host}:{port}）在线收单")
            elif status.state == "legacy_nul":
                self._set_ready_status_text(f"就绪 · 旧版 NUL 通道（建议点击一键修复升级至 TCP {host}:{port}）")
            elif not status.installed or status.state == "not_installed":
                self._set_ready_status_text("就绪 · 虚拟打印机未部署（可点击左下角卡片一键部署）")
            else:
                self._set_ready_status_text(f"虚拟打印网关需修复 · {status.detail}")
            self._gateway_footer = self.lbl_status_left.text()

    def _set_ready_status_text(self, detail: str = "") -> None:
        self.lbl_status_left.setText(detail or "就绪 · 本地原件只读保护已启用")

    def _on_async_printer_task_finished(self, _job_id: str, action: str, result: Any) -> None:
        if self.gateway.closed:
            return
        if action == "list_printers" and isinstance(result, list):
            self._apply_printer_list(result)
        elif action == "install_virtual":
            if _job_id != self.gateway.install:
                return
            self.gateway.install = ""
            ok, msg = result if isinstance(result, tuple) else (False, str(result))
            self.history_db.add_operation_log(
                "maintenance",
                status="ok" if ok else "failed",
                summary=f"虚拟打印机配置{'已执行，需复核接收' if ok else '未完成'}：{msg}",
            )
            if ok:
                self._set_ready_status_text("已执行配置，正在复核队列和监听状态…")
            else:
                self.lbl_status_left.setText(f"虚拟打印机安装/修复未完成：{msg}")
                self.toast.warning(f"虚拟打印机安装未完成：{msg}")
            if self._active_wizard is not None:
                self._active_wizard.notify_install_result(bool(ok), str(msg))
            self.refresh_virtual_printer_status_async()
        elif action == "uninstall_virtual":
            ok, msg = result if isinstance(result, tuple) else (False, str(result))
            self.history_db.add_operation_log(
                "maintenance",
                status="ok" if ok else "failed",
                summary=f"虚拟打印机卸载{'成功' if ok else '未完成'}：{msg}",
            )
            if ok:
                self._set_ready_status_text("就绪 · 已卸载虚拟打印机并清理专属 TCP 端口（本地历史与原件已保留）")
                self.toast.info(f"已卸载虚拟打印机：{msg}")
            else:
                self.lbl_status_left.setText(f"虚拟打印机卸载未完成：{msg}")
                self.toast.warning(f"卸载未完成：{msg}")
            self.refresh_virtual_printer_status_async()
        elif action == "export_ledger" and isinstance(result, dict):
            out_p = result.get("output_path", "")
            self.toast.success(f"打印台账已导出：{Path(out_p).name}")
            self.lbl_status_left.setText(f"台账已导出至 {out_p}")
        elif action == "check_physical_printer" and isinstance(result, PhysicalPrinterStatus):
            if result.ok:
                self.page_settings.set_printer_health_text(f"设备状态正常 · {result.detail}", ok=True)
                self.toast.success(f"「{result.printer_name}」状态正常，可随时出纸")
            else:
                self.page_settings.set_printer_health_text(f"设备状态异常 · {result.detail}", ok=False)
                self.toast.warning(f"「{result.printer_name}」{result.detail}")
        elif action == "probe_ocr" and isinstance(result, OcrEngineStatus):
            self.page_settings.refresh_ocr_status(result)
            if result.available:
                self.toast.success(f"OCR 引擎检测通过：{result.engine_label}")
            else:
                self.toast.info("未检测到独立 OCR 增强包（放入 ocr_pack 文件夹即可自动启用）")
        elif action == "auto_cleanup" and isinstance(result, dict):
            task_cnt = int(result.get("deleted_task_count") or 0)
            file_cnt = int(result.get("deleted_file_count", result.get("deleted_count") or 0))
            freed_mb = (int(result.get("freed_bytes") or 0)) / (1024 * 1024)
            if task_cnt > 0 or file_cnt > 0:
                self._sync_ledger_page()
                self.page_settings.refresh_operation_logs()
                self.toast.info(f"已自动清理 {task_cnt} 条过期已完成面单与 {file_cnt} 个关联原件，释放 {freed_mb:.2f} MB")
                self._set_ready_status_text(
                    f"就绪 · 启动自动清理 {task_cnt} 条已完成任务与 {file_cnt} 个过期原件（释放 {freed_mb:.2f} MB）"
                )
        elif action == "refresh_reconcile" and isinstance(result, dict):
            bid = str(result.get("batch_id") or "")
            v_ok = bool(result.get("ok"))
            detail = str(result.get("detail") or "")
            self.page_settings.refresh_operation_logs()
            if v_ok:
                self.toast.success(f"批次 {bid} 对账已刷新：{detail}")
            else:
                self.toast.warning(f"批次 {bid} 对账异常：{detail}")

    def _on_heartbeat_card_clicked(self) -> None:
        if not runtime.formal():
            self.open_upgrade()
            return
        st = self._last_virtual_status
        needs_wizard = st is None or st.state in ("not_installed", "legacy_nul", "needs_repair")
        if needs_wizard:
            self.open_deployment_wizard()
        else:
            self.switch_page(3)

    def open_deployment_wizard(self) -> DeploymentWizardDialog:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        dlg = DeploymentWizardDialog(
            self.dirs["spool"],
            initial_status=self._last_virtual_status,
            on_install_clicked=self.install_virtual_printer_async,
            tcp_host=self.gateway_settings.tcp_host,
            tcp_port=self.gateway_settings.tcp_port,
            parent=self,
        )
        self._active_wizard = dlg
        try:
            dlg.exec()
        finally:
            self._active_wizard = None
        return dlg

    def install_virtual_printer_async(self) -> str:
        if not runtime.formal() or self.gateway.closed or self.gateway.install:
            return ""
        status = self._last_virtual_status
        if not self.gateway.current or not status or not status.can_configure:
            if self.gateway.current and status and status.is_tcp_ready:
                self.toast.info("聚合单打印助手已就绪，无需重新安装")
            else:
                self.toast.warning("接收通道尚未就绪，未请求管理员授权。请查看收单状态。")
                self.refresh_virtual_printer_status_async()
            return ""
        if self._tcp_receiver.has_active_transfer:
            self.toast.warning("有正在传输的作业，请等收单完成后再配置。")
            return ""
        fn = _compat_symbol("install_or_repair_virtual_printer", install_or_repair_virtual_printer)
        self.page_settings.btn_install_vp.setEnabled(False)
        self.lbl_status_left.setText("正在后台安装/修复虚拟打印机…")
        generation = self._tcp_receiver.listen_generation

        def _run_install():
            # Check again after waiting for a worker. A previous queue check
            # cannot authorize setup on a different or interrupted listener.
            current = self._resolve_virtual_status()
            if self.gateway.closed or not self.gateway.current or self._tcp_receiver.listen_generation != generation or (
                    not self._tcp_receiver.channel_verified or self._tcp_receiver.has_active_transfer):
                return False, "接收状态变化，未请求授权。"
            if current.is_tcp_ready:
                return True, "队列已就绪，无需重新安装。"
            if not current.can_configure:
                return False, "队列状态已变化，未执行安装。"
            return fn(self.dirs["spool"], VIRTUAL_PRINTER_NAME,
                      tcp_host=self.gateway_settings.tcp_host, tcp_port=self.gateway_settings.tcp_port)

        self.gateway.request = None  # discard a delayed pre-install result
        self.gateway.install = self.async_jobs.submit_printer_task("install_virtual", task_fn=_run_install)
        return self.gateway.install

    def _on_uninstall_virtual_clicked(self) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        ans = QMessageBox.question(
            self,
            "确认卸载虚拟打印机",
            f"仅卸载本程序创建的虚拟打印机「{VIRTUAL_PRINTER_NAME}」及其专属 TCP 端口，不会影响真实热敏机与默认打印机，\n"
            "且保留全部本地打印历史、面单记录与日志。是否继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        fn = _compat_symbol("uninstall_virtual_printer", uninstall_virtual_printer)
        self.lbl_status_left.setText("正在后台卸载虚拟打印机…")

        def _run_uninstall():
            try:
                return fn(VIRTUAL_PRINTER_NAME, tcp_port=self.gateway_settings.tcp_port)
            except TypeError:
                return fn(VIRTUAL_PRINTER_NAME)

        self.async_jobs.submit_printer_task("uninstall_virtual", task_fn=_run_uninstall)

    # ------------------------------------------------------------------
    # 本地 TCP 拦截接收器（主通道）+ 历史孤儿 .SPL 兜底收割线程
    # ------------------------------------------------------------------
    def _start_tcp_receiver(self) -> tuple[bool, str]:
        if not runtime.formal():
            return False, "试用禁止收单"
        if self._tcp_receiver is None:
            return False, "未初始化本地 TCP 接收器"
        return self._tcp_receiver.start()

    def _stop_tcp_receiver(self, *, close_logger: bool = False) -> None:
        if self._tcp_receiver is None:
            return
        try:
            if close_logger:
                self._tcp_receiver.close()
            else:
                self._tcp_receiver.stop()
        except Exception:
            pass

    def _should_use_event_watch(self) -> bool:
        if self._is_headless or not hasattr(self._harvester, "watch_loop"):
            return False
        poll_attr = getattr(self._harvester, "poll_once", None)
        poll_func = getattr(poll_attr, "__func__", None)
        return poll_func is SpoolHarvester.poll_once

    def _start_harvester_thread(self) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        from .. import vault
        if vault.active:
            return
        if self._harvester_thread is not None and self._harvester_thread.is_alive():
            return
        self._harvester_stop.clear()

        def _emit_job(inbox_path: Path, doc_name: str, channel: str = "后台补收") -> None:
            self._harvester_bridge.job_arrived.emit(str(inbox_path), doc_name, channel)

        poll_attr = getattr(self._harvester, "poll_once", None)
        poll_is_mocked = getattr(poll_attr, "__func__", None) is not SpoolHarvester.poll_once

        def _loop() -> None:
            # 1. 启动兜底扫描旧版 spool\ 孤儿 .SPL（连续两次观测稳定即可补收升级前残留历史作业）
            if not poll_is_mocked and hasattr(self._harvester, "scan_orphan_spl_files"):
                for _ in range(2):
                    if self._harvester_stop.is_set():
                        return
                    try:
                        orphans = self._harvester.scan_orphan_spl_files(active_job_ids=set())
                        for inbox_path, doc_name in orphans:
                            _emit_job(inbox_path, doc_name, "孤儿 .SPL 兜底补收")
                    except Exception:  # noqa: BLE001
                        logger = getattr(self._harvester, "_logger", None)
                        if logger is not None:
                            logger.exception("startup_orphan_scan_exception")
                    if self._harvester_stop.wait(0.35):
                        return

            # 2. 若仍为旧版 NUL 队列或测试注入了 mock poll_once，保留轻量轮询兼容；TCP 模式无需高频刷 Spooler
            while not self._harvester_stop.is_set():
                st = self._last_virtual_status
                in_legacy_nul = (st is not None and st.state == "legacy_nul")
                if poll_is_mocked or in_legacy_nul:
                    try:
                        items = self._harvester.poll_once()
                        for inbox_path, doc_name in items:
                            _emit_job(inbox_path, doc_name, "离线 / 队列补收")
                    except Exception:  # noqa: BLE001
                        logger = getattr(self._harvester, "_logger", None)
                        if logger is not None:
                            logger.exception("harvester_poll_loop_exception")
                    self._harvester_stop.wait(0.35)
                else:
                    self._harvester_stop.wait(1.0)

        self._harvester_thread = threading.Thread(target=_loop, name="SpoolHarvester", daemon=True)
        self._harvester_thread.start()

    def _stop_harvester_thread(self) -> None:
        self._harvester_stop.set()
        if self._harvester_thread is not None and self._harvester_thread.is_alive():
            self._harvester_thread.join(timeout=2.0)
        self._harvester_thread = None

    def restart_harvester(self, *, silent: bool = False) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        if self._tcp_receiver and self._tcp_receiver.is_listening:
            # 在同一把接收锁内核对活跃及待接连接，并阻止新接入。
            if not self._tcp_receiver.prepare_update_shutdown():
                self.toast.warning("有传输中或待接收的作业，未重启。请先暂停上游发送并等待接收完成。")
                return
        if not self.gateway.enabled or self.gateway.closed:
            return
        if self._tcp_receiver and self._tcp_receiver.has_active_transfer:
            self.toast.warning("正在接收中的作业还未完成，将在完成后自动恢复。")
            return
        self._stop_tcp_receiver(close_logger=False)
        self._stop_harvester_thread()
        if hasattr(self._harvester, "reset"):
            try:
                self._harvester.reset()
            except Exception:
                pass
        self.gateway.reconnect()
        if self._tcp_receiver.is_listening:
            if self._harvester is not None:
                self._start_harvester_thread()
            if not silent:
                self.toast.info("已重启接收服务，正在验证收单。")

    def _on_listener_error(self, message: str) -> None:
        if (self.gateway.enabled and not self.gateway.closed and not self.gateway.starting
                and not self._tcp_receiver.is_listening and self.gateway.retry_at is None):
            self.gateway.disconnected(message)

    def _on_tcp_receiver_alert(self, message: str) -> None:
        if self.gateway.closed:
            return
        if "加密隔离" in message:
            self.intake.batch.isolated += 1
        self.intake.error = message
        self.intake.changed.emit()
        self.refresh_mode_status()
        self.lbl_status_left.setText(f"本地 TCP 拦截通道告警：{message}")
        self.toast.warning(message)
        if not getattr(sys, '_shundan_guard', False):
            self.refresh_virtual_printer_status_async()

    def _on_harvester_retention_alert(self, message: str) -> None:
        self.lbl_status_left.setText("虚拟打印机「保留打印作业」被外部关闭，请点击修复")
        self.toast.warning(message)
        self.refresh_virtual_printer_status_async()

    def _on_harvested_job(self, inbox_path_str: str, doc_name: str, capture_channel: str = "TCP 19000 自动收单") -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        from ..incoming import Arrival
        self.intake.push(Arrival(Path(inbox_path_str), doc_name, capture_channel or "自动收单"))

    # ------------------------------------------------------------------
    # 文件导入（异步为主 + 同步兼容接口）
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if not self.on_home() and self.page_stack.currentWidget() is self.page_thermal:
            event.ignore()
            return
        if not self.on_home() and self.page_stack.currentWidget() is self.page_assistant:
            self.page_assistant.dragEnterEvent(event)
            return
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_dir() or p.suffix.lower() in (*SUPPORTED_EXTENSIONS,".xlsx",".csv",".xlsm"):
                        event.acceptProposedAction()
                        return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if not self.on_home() and self.page_stack.currentWidget() is self.page_thermal:
            event.ignore()
            return
        if not self.on_home() and self.page_stack.currentWidget() is self.page_assistant:
            self.page_assistant.dropEvent(event)
            return
        if event.mimeData().hasUrls():
            paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                self.import_paths(paths,"拖拽导入")
                event.acceptProposedAction()
                return
        event.ignore()

    def import_paths(self,paths,channel):
        if any(p.suffix.lower() in (".xlsx",".csv",".xlsm") for p in paths):
            self.open_task(paths=paths)
        else:
            self.load_xps_files_async(paths,capture_channel=channel)

    def _on_import_files_clicked(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "导入面单或装箱订单。按表排序请用「单号表排序」",
            str(self.dirs["inbox"]),
            "面单与订单 (*.xps *.oxps *.spl *.raw *.prn *.zpl *.tspl *.csv *.xlsx *.xlsm *.epl *.cpcl);;所有文件 (*.*)",
        )
        if files:
            self.import_paths([Path(f) for f in files],"手动导入")

    def load_xps_files_async(
        self,
        paths: Sequence[Path],
        *,
        source_job: str = "",
        capture_channel: str = "手动导入",
        checkpoint=None,
    ) -> str:
        """后台异步解析文件并单事务入库，完成后通过 beginInsertRows 原地追加（零卡顿）。"""
        self.lbl_status_left.setText("正在后台解析面单文件…")
        return self.async_jobs.submit_import(
            paths,
            history_db=self.history_db,
            existing_records=self.records,
            active_session_hashes=self._active_session_hashes,
            enable_ocr=self.print_settings_store.ocr_enabled,
            defer_ocr=bool(self.print_settings_store.ocr_enabled),
            source_job=source_job,
            capture_channel=capture_channel,
            checkpoint=checkpoint,
            reconcile=self.shipping.reconcile if checkpoint else None,
        )

    def _on_async_import_finished(self, _job_id: str, res: dict[str, Any]) -> None:
        if res.get("cancelled"):
            self._set_ready_status_text("已取消后台面单解析")
            return
        new_recs: list[WaybillRecord] = list(res.get("records") or [])
        committed = res.get("dispatch_changes")
        checkpoint = res.get("checkpoint")
        applied = {r.page_id:r for r in committed or ()}
        if applied:
            new_recs = [applied.get(r.page_id,r) for r in new_recs]
        errors: list[str] = list(res.get("errors") or [])
        skipped: list[str] = list(res.get("skipped_files") or [])

        for r in new_recs:
            if r.file_sha256:
                self._active_session_hashes.add(r.file_sha256)

        if new_recs:
            for r in new_recs:
                r.selected=False
            self.table_model.append_records(new_recs)
            dup_cnt = sum(1 for r in new_recs if r.is_duplicate)
            if res.get("live"):
                if dup_cnt:
                    _play_alert_beep(self._prefs.get("duplicate_beep", True))
            elif dup_cnt > 0:
                _play_alert_beep(self._prefs.get("duplicate_beep", True))
                self.toast.warning(f"收到 {len(new_recs)} 张面单，其中 {dup_cnt} 张重复（已自动取消勾选）")
            elif self.table_model.mutations_paused:
                self.toast.info(f"后台收到 {len(new_recs)} 张新单，将在当前操作结束后平滑合入")
            else:
                self.toast.success(f"已合入 {len(new_recs)} 张面单")
            self._set_ready_status_text(f"就绪 · 已合入 {len(new_recs)} 张面单（当前队列共 {len(self.records)} 张）")
        elif skipped:
            self.toast.info(f"跳过 {len(skipped)} 个当前队列已载入的文件")
            self._set_ready_status_text(f"就绪 · 跳过 {len(skipped)} 个已载入文件")
        elif errors:
            self.lbl_status_left.setText(f"部分文件解析失败：{errors[0]}")
        else:
            self._set_ready_status_text()
        if errors and not res.get("protected_count"):
            self.toast.error(f"部分文件解析失败：{errors[0]}")
        self.refresh_links(res.get("linked"))
        # Stage 2：若有缺商品/缺省市且含位图或转曲字形的页面，自动走后台异步 ROI OCR 流水线无闪烁补全
        ocr_pending: list[WaybillRecord] = list(res.get("ocr_pending_records") or [])
        if new_recs and (res.get("live") or not self.table_model.mutations_paused):
            try:
                if committed is None:
                    updates = self.shipping.reconcile(self.records)
                else:
                    incoming = {r.page_id for r in new_recs}
                    updates = [r for r in committed if r.page_id not in incoming]
                for rec in updates:
                    self.table_model.update_record_in_place(rec)
                    applied[rec.page_id] = rec
                ocr_pending = [applied.get(r.page_id,r) for r in ocr_pending
                               if not (r.page_id in applied and applied[r.page_id].items and (r.province or checkpoint))]
                if not checkpoint and not res.get("live"):
                    self._refresh_dispatch()
                    if self.dispatch_window and self.dispatch_window.isVisible():
                        self.dispatch_window.prefer_labels()
            except Exception:
                self.toast.error("关联订单写入失败，请在发货工作台重试")
        if res.get("ad_summary"):
            if self.on_home():
                self.home.message(res["ad_summary"])
            else:
                self.toast.info(res["ad_summary"])
            if self.dispatch_window and self.dispatch_window.isVisible():
                self.dispatch_window.status.setText(res["ad_summary"])
        if ocr_pending and self.print_settings_store.ocr_enabled:
            self.lbl_status_left.setText(f"已合入队列 · 后台正在为 {len(ocr_pending)} 张图片/混合面单补齐商品与省市…")
            res["ocr_job"] = self.async_jobs.submit_ocr_backfill(
                ocr_pending,
                automatic=checkpoint is None,
                checkpoint=checkpoint,
                gateway=None if checkpoint else self.recognition_queue(),
                history_db=self.history_db,
                existing_records=self.records,
            )
        if new_recs:
            cid = ""
            if hasattr(self,"home"):
                self.home.feedback.receive(new_recs,res.get("ocr_job",""))
                cid = self.home.feedback.rounds.active
                self.home.schedule()
            if not self.arrival_ai.receive(new_recs, cid):
                self.side.ai.arrival(new_recs)
        self._update_counters_and_badges()
        if self.page_stack.currentIndex() == 3:
            self.page_settings.refresh_operation_logs()
            self.page_settings.refresh_ocr_status()

        if res.get("kept_history"):
            self.toast.info(f"已保留 {res['kept_history']} 张旧页，未重复导入。补打请查看发货簿和历史归档")
        if res.get("protected_count"):
            self._protected_import_warning(res["protected_count"])

    def _protected_import_warning(self, count):
        from ..vault import PROTECTED_IMPORT
        message = f"{count} 份{PROTECTED_IMPORT}"
        self.lbl_status_left.setText(message)
        self.toast.warning(message, duration_ms=9000)
        if self.on_home():
            self.home.message(message)

    def load_xps_files(
        self,
        paths: Sequence[Path],
        *,
        source_job: str = "",
        allow_duplicate_prompt: bool = True,
        capture_channel: str = "手动导入",
    ) -> int:
        """同步导入接口（保留与 M1 内核单测及 --import-file CLI 完全兼容）。"""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        parsed: list[WaybillRecord] = []
        files_to_register: list[tuple[str, str, str, str]] = []

        from .. import vault
        rejected = 0
        claimed = set(self._active_session_hashes)
        for raw_p in paths:
            fpath = Path(raw_p)
            if not fpath.is_file():
                continue
            try:
                vault.check_import_file(fpath)
            except vault.ProtectedOriginal:
                rejected += 1
                continue
            fhash = compute_file_sha256(fpath)
            decision = self.history_db.check_source_file_load_status(
                fhash, active_session_hashes=claimed
            )
            if decision.action == "skip_active":
                continue

            recs = parse_file(fpath, source_job=source_job, enable_ocr=self.print_settings_store.ocr_enabled)
            for r in recs:
                r.received_at = now_str
                if decision.action == "reload_printed":
                    r.is_archived_reloaded = True
            parsed.extend(recs)
            claimed.add(fhash)
            stype = "raw" if recs and (recs[0].source_format or "").upper() == "RAW" else "xps"
            files_to_register.append((fhash, fpath.name, str(fpath.resolve()), stype))

        if rejected:
            self._protected_import_warning(rejected)
        if not parsed:
            return 0

        prior = len(parsed)
        parsed = self.history_db.importable_pages(parsed)
        if len(parsed)!=prior:
            self.toast.info(f"已保留 {prior-len(parsed)} 张旧页，未重复导入。补打请查看发货簿和历史归档")
        if not parsed:
            return 0
        hist_cache = self.history_db.query_tracking_summaries_bulk([r.tracking_no for r in parsed])
        running = list(self.records)
        base_order = max((r.orig_order for r in running), default=0)

        for offset, rec in enumerate(parsed, start=1):
            ensure_record_page_id(rec)
            rec.orig_order = base_order + offset
            rec.seq = len(running) + 1
            is_dup, occ_n, dup_info, dup_kind = check_record_duplicate_detail(
                rec.tracking_no,
                existing_table_records=running,
                history_db=self.history_db,
                history_cache=hist_cache,
                piece_index=rec.piece_index,
                piece_total=rec.piece_total,
            )
            rec.is_duplicate = bool(is_dup)
            rec.duplicate_count = int(occ_n)
            rec.duplicate_info = dup_info if is_dup else (dup_info if rec.is_multi_piece else "")
            rec.duplicate_kind = dup_kind
            apply_safety_review_policy(rec)
            running.append(rec)

        with self.history_db.batch_transaction():
            parsed = self.history_db.importable_pages(parsed)
            if not parsed:
                return 0
            admitted = {r.file_sha256 for r in parsed}
            for fhash, fname, fpath_s, stype in files_to_register:
                if fhash not in admitted:
                    continue
                self.history_db.register_source_file(
                    fhash, fname, fpath_s, received_at=now_str, source_type=stype
                )
            self.history_db.record_received_batch(parsed, received_at=now_str)
            from ..detail_links import reconcile
            linked=reconcile(self.history_db,parsed)
            if linked:
                latest={r.page_id:r for r in self.history_db.load_active_pages()}
                parsed=[latest.get(r.page_id,r) for r in parsed if r.page_id in latest]
            dup_n = sum(1 for r in parsed if r.is_duplicate)
            rev_n = sum(1 for r in parsed if r.needs_review)
            extra = []
            if dup_n:
                extra.append(f"重复 {dup_n} 单")
            if rev_n:
                extra.append(f"未齐 {rev_n} 单")
            extra_txt = f"（{'，'.join(extra)}）" if extra else ""
            ch = (capture_channel or "手动导入").strip()
            self.history_db.add_operation_log(
                "capture",
                item_count=len(parsed),
                status="captured",
                summary=f"通道：{ch} · 捕捉入库 {len(parsed)} 单（{len(files_to_register)} 个文件）{extra_txt}",
                meta={
                    "channel": ch,
                    "file_count": len(files_to_register),
                    "duplicate_count": dup_n,
                    "needs_review_count": rev_n,
                },
                created_at=now_str,
            )

        if self.records or runtime.formal() and not self._is_headless:
            for r in parsed:
                r.selected=False
        self._active_session_hashes.update(r.file_sha256 for r in parsed)
        self.table_model.append_records(parsed)
        self.refresh_links(linked)
        for rec in self.shipping.reconcile(self.records):
            self.table_model.update_record_in_place(rec)
        self._refresh_dispatch()
        if allow_duplicate_prompt and any(r.is_duplicate for r in parsed):
            _play_alert_beep(self._prefs.get("duplicate_beep", True))
        self._update_counters_and_badges()
        return len(parsed)

    # ------------------------------------------------------------------
    # 搜索、扫码定位、状态快筛与分组
    # ------------------------------------------------------------------
    def _focus_search_box(self) -> None:
        if not self.on_home() and self.page_stack.currentWidget() is self.book and not self.book.stack.currentIndex():
            self.book.search.setFocus()
            self.book.search.selectAll()
            return
        if self.on_home():
            self.home.search.setFocus()
            self.home.search.selectAll()
            return
        self.switch_page(0)
        self.edt_search.setFocus()
        self.edt_search.selectAll()

    def _on_search_escape_pressed(self) -> None:
        if self.edt_search.text():
            self.edt_search.clear()
            self.flush_pending_search()
        self.table_view.setFocus()

    def _on_refresh_devices_shortcut(self) -> None:
        if not runtime.formal():
            self.refresh_mode_status()
            self.toast.info(self.ownership.summary)
            return
        self.refresh_virtual_printer_status_async()
        self.refresh_target_printers_async()
        self.toast.info("正在刷新虚拟打印网关与目标热敏机状态…")

    def _on_search_user_edited(self, _text: str) -> None:
        self._search_from_user_edit = True
        self._search_debounce.start()

    def _on_search_text_changed(self, text: str) -> None:
        if self._search_from_user_edit:
            self._search_from_user_edit = False
            return
        # 程序调用 setText(...) 时立即生效，避免单测或扫码脚本等待防抖
        self._search_debounce.stop()
        self.proxy_model.set_search_query(text)

    def _apply_search_text_now(self) -> None:
        self.proxy_model.set_search_query(self.edt_search.text())

    def flush_pending_search(self) -> None:
        if self._search_debounce.isActive():
            self._search_debounce.stop()
            self._apply_search_text_now()

    def _on_search_return_pressed(self) -> None:
        self.flush_pending_search()
        code = self.edt_search.text().strip()
        if code:
            self.locate_by_scanner(code)

    def locate_by_scanner(self, code: str) -> bool:
        """扫码定位：查找全部重复匹配项并循环跳转，给出明确提示。"""
        target = (code or "").strip()
        if not target:
            return False
        qc = QueueController(self.records)
        qc.search_query = self.proxy_model.search_query
        lookup = qc.locate_all_by_barcode(target)
        if not lookup.matched_page_ids:
            self.toast.warning(f"未找到运单号：{target}")
            return False

        norm = target.upper()
        if norm == self._last_scan_code:
            self._last_scan_cursor = (self._last_scan_cursor + 1) % len(lookup.matched_page_ids)
        else:
            self._last_scan_code = norm
            self._last_scan_cursor = 0

        pid = lookup.matched_page_ids[self._last_scan_cursor]
        # 若该命中在当前筛选下被隐藏，则重置筛选让其显现
        if self.proxy_model.proxy_row_for_page_id(pid) < 0:
            self.proxy_model.reset_filters()
            self._sync_status_pills_ui("all")

        found = self.table_view.select_page_id(pid, scroll=True)
        if found:
            pos_1 = self._last_scan_cursor + 1
            if lookup.total_matches > 1:
                self.toast.warning(
                    f"扫码命中重复单号 {target}（第 {pos_1}/{lookup.total_matches} 条，再次回车切换下一条）"
                )
            else:
                self.toast.info(f"已定位运单：{target}")
        return found

    def _on_status_pill_clicked(self, key: str) -> None:
        self.proxy_model.set_status_filter(key)

    def _sync_status_pills_ui(self, active_key: str) -> None:
        btn = self._status_pills.get(active_key)
        if btn is not None:
            btn.setChecked(True)

    def _on_group_carrier_toggled(self, checked: bool) -> None:
        cur_pid = self.table_view.current_page_id()
        self.table_model.set_grouped_by_carrier(checked)
        if cur_pid:
            self.table_view.select_page_id(cur_pid, scroll=False)
        self.toast.info("已开启按快递分组视图" if checked else "已切换为自由排序视图")

    def _on_alert_banner_clicked(self) -> None:
        if self.pending_unknown_batches:
            self._sync_status_pills_ui("unknown")
            self.proxy_model.set_status_filter("unknown")
        else:
            self._sync_status_pills_ui("duplicate")
            self.proxy_model.set_status_filter("duplicate")

    # ------------------------------------------------------------------
    # 排序方案与外置规则（第 1 项恒为「同款SKU邻近优先（默认）」）
    # ------------------------------------------------------------------
    def _rebuild_quick_sort_combo(self) -> None:
        self.cb_rules.blockSignals(True)
        self.cb_rules.clear()

        # 第 1 项固定为第一默认规则：同款 SKU 邻近匹配 + 短长与自然数字排序
        self.cb_rules.addItem(DEFAULT_SKU_CLUSTER_RULE_NAME, ("builtin", DEFAULT_SKU_CLUSTER_RULE_ID))
        self.cb_rules.setItemData(0, DEFAULT_SKU_CLUSTER_DESCRIPTION, Qt.ItemDataRole.ToolTipRole)

        # 其余外置规则（去重已置顶的默认同款规则）
        for r in self.external_rules:
            if getattr(r, "strategy", "") == DEFAULT_SKU_CLUSTER_STRATEGY or r.name == DEFAULT_SKU_CLUSTER_RULE_NAME:
                continue
            tag = "PY" if r.kind == "python" else "规则"
            idx = self.cb_rules.count()
            self.cb_rules.addItem(f"{tag} · {r.name}", ("rule", r.name))
            if r.description:
                self.cb_rules.setItemData(idx, r.description, Qt.ItemDataRole.ToolTipRole)

        # 内置 3 级排序方案
        for p in self.presets:
            self.cb_rules.addItem(f"方案 · {p.name}", ("preset", p.name))

        # 按持久化的 default_sort_rule 选中对应项；缺失或老配置平滑升级选中第 1 默认规则
        target_idx = 0
        saved = (self.default_sort_rule or "").strip()
        if saved and saved != DEFAULT_SKU_CLUSTER_RULE_ID:
            for i in range(self.cb_rules.count()):
                data = self.cb_rules.itemData(i)
                if not isinstance(data, tuple) or len(data) != 2:
                    continue
                kind, name = data
                if saved == f"{kind}:{name}" or saved == name:
                    target_idx = i
                    break
        self.cb_rules.setCurrentIndex(target_idx)
        cur_tip = self.cb_rules.itemData(target_idx, Qt.ItemDataRole.ToolTipRole)
        self.cb_rules.setToolTip(
            f"{self.cb_rules.currentText()}：{cur_tip}" if cur_tip else self.cb_rules.currentText()
        )
        self.cb_rules.blockSignals(False)

    def reload_external_rules(self, *, show_errors: bool = False) -> None:
        allow_py = bool(self._prefs.get("allow_python_plugins", False))
        rules, errors = load_rules_from_dir(self.dirs["rules"], allow_python_plugins=allow_py)
        skipped_py: list[str] = []
        if not allow_py:
            skipped_py = [p.name for p in list_python_rule_files(self.dirs["rules"])]
        self.external_rules = rules
        self.rule_load_errors = errors
        self.page_rules.set_external_rules(rules, errors, skipped_py_files=skipped_py)
        self._rebuild_quick_sort_combo()
        self._update_counters_and_badges()
        if show_errors and errors:
            self.toast.warning(f"加载规则有 {len(errors)} 条告警，请到「排序与规则」查看")
        elif show_errors:
            self.toast.success(f"已热重载 {len(rules)} 条外部排序规则")

    def _select_combo_rule(self, kind: str, name: str) -> None:
        self.cb_rules.blockSignals(True)
        for i in range(self.cb_rules.count()):
            if self.cb_rules.itemData(i) == (kind, name):
                self.cb_rules.setCurrentIndex(i)
                tip = self.cb_rules.itemData(i, Qt.ItemDataRole.ToolTipRole)
                self.cb_rules.setToolTip(f"{self.cb_rules.currentText()}：{tip}" if tip else self.cb_rules.currentText())
                break
        self.cb_rules.blockSignals(False)

    def _on_quick_sort_activated(self, index: int) -> None:
        data = self.cb_rules.itemData(index)
        if not isinstance(data, tuple) or len(data) != 2:
            return
        kind, name = data
        if kind == "builtin" and name == DEFAULT_SKU_CLUSTER_RULE_ID:
            self.apply_sku_cluster_default_sort(persist_default=True)
        elif kind == "preset" and name:
            self.apply_preset_by_name(name, persist_default=True)
        elif kind == "rule" and name:
            self.apply_rule_by_name(name, persist_default=True)

    def _document_scope(self, scope: str) -> list[str]:
        self.flush_pending_search()
        if scope == "current":
            page_id = self.table_view.current_page_id()
            return [page_id] if page_id else []
        if scope == "checked":
            return [record.page_id for record in self.proxy_model.visible_records() if record.selected]
        return [record.page_id for record in self.records] if scope == "pending" else []

    def _sort_document_scope(self, scope: str, undo: bool) -> int:
        if self.table_model.mutations_paused:
            return -1
        if undo:
            if self._document_sort_undo is None:
                return 0
            ordered, expected = self._document_sort_undo
        else:
            eligible = self.history_db.sortable_document_page_ids(self._document_scope(scope))
            records = [record for record in self.records if record.page_id in eligible]
            expected = [record.page_id for record in records]
            rule = self.default_sort_rule or DEFAULT_SKU_CLUSTER_RULE_ID
            preset = next((item for item in self.presets if rule == f"preset:{item.name}"), None)
            external = next((item for item in self.external_rules
                             if item.kind == "json" and rule == f"rule:{item.name}"), None)
            if preset is not None:
                sorted_records = sort_records(records, preset.levels)
            elif external is not None:
                sorted_records = external.apply(records)
            else:
                sorted_records = sort_records_sku_cluster(records)
            ordered = [record.page_id for record in sorted_records]
        changed = sum(before != after for before, after in zip(expected, ordered))
        if not changed:
            return 0
        scope_set = set(expected)
        if [record.page_id for record in self.records if record.page_id in scope_set] != expected:
            return -1
        try:
            if not self.history_db.reorder_document_pages(expected, ordered):
                return -1
        except Exception:
            return -1
        by_id = {record.page_id: record for record in self.records if record.page_id in scope_set}
        ordered_records = iter(by_id[page_id] for page_id in ordered)
        page_id = self.table_view.current_page_id()
        self.table_model.reorder_records(
            [next(ordered_records) if record.page_id in scope_set else record for record in self.records], emit_order=False,
        )
        if page_id:
            self.table_view.select_page_id(page_id, scroll=False)
        self._document_sort_undo = None if undo else (expected, ordered)
        return changed

    def _on_document_tracking_committed(self, page_id: str, version: str) -> None:
        current = self.table_model.get_record(page_id)
        stored = self.history_db.document_updated_record(page_id, version)
        if current is None or stored is None:
            return
        updated = replace(current, tracking_no=stored.tracking_no, review_reasons=stored.review_reasons,
                          needs_review=stored.needs_review, is_duplicate=stored.is_duplicate,
                          duplicate_count=stored.duplicate_count, duplicate_info=stored.duplicate_info,
                          duplicate_kind=stored.duplicate_kind, history_row_id=stored.history_row_id,
                          selected=current.selected and not stored.needs_review)
        self.table_model.update_record_in_place(updated)

    def apply_sku_cluster_default_sort(
        self,
        *,
        persist_default: bool = True,
        show_toast: bool = True,
    ) -> bool:
        """应用第一默认规则「同款SKU邻近优先（默认）」（自动兼容按快递分组/全表自由视图）。"""
        cur_pid = self.table_view.current_page_id()
        sorted_recs = sort_records_sku_cluster(self.records)
        self.table_model.reorder_records(sorted_recs)
        if cur_pid:
            self.table_view.select_page_id(cur_pid, scroll=False)
        if persist_default:
            self.default_sort_rule = DEFAULT_SKU_CLUSTER_RULE_ID
            save_default_sort_rule(self.settings_path, self.default_sort_rule)
            self._select_combo_rule("builtin", DEFAULT_SKU_CLUSTER_RULE_ID)
        self.switch_page(0)
        if show_toast:
            self.toast.success(f"已按「{DEFAULT_SKU_CLUSTER_RULE_NAME}」完成排序")
        return True

    def apply_default_sort_rule(self, *, show_toast: bool = True) -> bool:
        """按当前生效的默认排序规则重排队列（默认即为同款SKU邻近优先）。"""
        saved = (self.default_sort_rule or DEFAULT_SKU_CLUSTER_RULE_ID).strip()
        if saved == DEFAULT_SKU_CLUSTER_RULE_ID:
            return self.apply_sku_cluster_default_sort(persist_default=False, show_toast=show_toast)
        if saved.startswith("preset:"):
            if self.apply_preset_by_name(saved.removeprefix("preset:"), persist_default=False):
                return True
        elif saved.startswith("rule:"):
            if self.apply_rule_by_name(saved.removeprefix("rule:"), persist_default=False):
                return True
        return self.apply_sku_cluster_default_sort(persist_default=False, show_toast=show_toast)

    def _apply_custom_levels(self, levels: list[SortLevel], label: str) -> None:
        if not self.records:
            return
        cur_pid = self.table_view.current_page_id()
        sorted_recs = sort_records(self.records, levels)
        self.table_model.reorder_records(sorted_recs)
        if cur_pid:
            self.table_view.select_page_id(cur_pid, scroll=False)
        self.switch_page(0)
        self.toast.success(f"已按「{label}」完成排序")

    def apply_preset_by_name(self, name: str, *, persist_default: bool = False) -> bool:
        for p in self.presets:
            if p.name == name:
                cur_pid = self.table_view.current_page_id()
                sorted_recs = sort_records(self.records, p.levels)
                self.table_model.reorder_records(sorted_recs)
                if cur_pid:
                    self.table_view.select_page_id(cur_pid, scroll=False)
                if persist_default:
                    self.default_sort_rule = f"preset:{p.name}"
                    save_default_sort_rule(self.settings_path, self.default_sort_rule)
                    self._select_combo_rule("preset", p.name)
                self.toast.success(f"已应用排序方案：{p.name}")
                return True
        return False

    def apply_rule_by_name(self, name: str, *, persist_default: bool = False) -> bool:
        target = (name or "").strip().lower()
        if target in (
            DEFAULT_SKU_CLUSTER_RULE_NAME.lower(),
            DEFAULT_SKU_CLUSTER_RULE_ID.lower(),
            "00_sku_cluster_default",
            "00_sku_cluster_default.json",
            DEFAULT_SKU_CLUSTER_STRATEGY.lower(),
        ):
            return self.apply_sku_cluster_default_sort(persist_default=persist_default)
        for r in self.external_rules:
            if r.name.lower() == target or r.source_path.name.lower() == target or r.source_path.stem.lower() == target:
                if getattr(r, "strategy", "") == DEFAULT_SKU_CLUSTER_STRATEGY:
                    return self.apply_sku_cluster_default_sort(persist_default=persist_default)
                cur_pid = self.table_view.current_page_id()
                sorted_recs = r.apply(self.records)
                self.table_model.reorder_records(sorted_recs)
                if cur_pid:
                    self.table_view.select_page_id(cur_pid, scroll=False)
                if persist_default:
                    self.default_sort_rule = f"rule:{r.name}"
                    save_default_sort_rule(self.settings_path, self.default_sort_rule)
                    self._select_combo_rule("rule", r.name)
                self.switch_page(0)
                self.toast.success(f"已应用外部规则：{r.name}")
                return True
        return False

    def _on_presets_changed(self, new_presets: list[SortPreset]) -> None:
        self.presets = list(new_presets)
        save_presets(self.presets_path, self.presets)
        self._rebuild_quick_sort_combo()
        self.toast.success("排序方案已保存")

    # ------------------------------------------------------------------
    # 表格交互：勾选、调序、单页补识别、人工核正、移除、原单预览
    # ------------------------------------------------------------------
    def seed_demo(self):
        from ..desk_sample import seed
        try:
            seed(self)
        except Exception as exc:
            self.lbl_status_left.setText(str(exc))

    def _sync_active_hashes(self):
        # Linked detail pages may come from separate files. Retain only live and queued sources.
        self._active_session_hashes = {r.file_sha256 for r in
            (*self.records, *self.table_model._pending_appends) if r.file_sha256}

    def discard_selected(self,keep):
        self.flush_pending_search()
        self._discard(self.proxy_model.selection()[0],keep)

    def _discard(self,chosen,keep=False):
        from ..desk_queue import discard
        if self.side.print_flow.busy() or self.table_model.mutations_paused:
            self.lbl_status_left.setText("请先完成当前核对或打印")
            return
        gone=discard(self.history_db,self.records,chosen,keep)
        if gone:
            self.side.dismiss()
            self.table_model.remove_pages(gone,emit_order=False)
            self._sync_active_hashes()
            linked={child for r in chosen if r.page_id in gone for child in r.detail.get("pages",()) if isinstance(child,str)}
            self.intake.batch.retire(gone|linked)
            self._refresh_current_drawer()
            self.refresh_goods_review()
        note=f"已移出 {len(gone)} 张，队列剩 {len(self.records)} 张"
        if gone: note+="，可撤销"
        if len(chosen)>len(gone):
            note+=f" · {len(chosen)-len(gone)} 张未移出（在途、已锁定、版本变化或无明确首张）"
        self.lbl_status_left.setText(note)
        self._update_counters_and_badges()

    def undo_selected(self):
        from ..desk_queue import undo,trial_states
        if getattr(getattr(self.side,"print_flow",None),"locked",False):
            return
        before=len(self.records)
        rows=undo(self.history_db,self.records)
        if rows:
            trial_states(self.history_db,rows)
            self.table_model.set_records(rows)
            self._sync_active_hashes()
            self.refresh_goods_review()
            self.lbl_status_left.setText(f"已恢复 {len(rows)-before} 张，未选中新单")
        self._update_counters_and_badges()

    def _on_header_toggle_select_safe(self) -> None:
        self.table_view.toggle_select_all_visible()

    def _on_header_select_all_applied(self, checked: bool, count: int) -> None:
        self._update_counters_and_badges()
        if count <= 0:
            self.toast.info("当前可见范围内没有可勾选的面单")
            return
        if checked:
            self.lbl_status_left.setText(f"已全选当前可见 {count} 张面单")
        else:

            self.lbl_status_left.setText(f"已取消勾选当前可见 {count} 张面单")

    def _on_table_status_hint(self, text: str) -> None:
        if text:
            self.lbl_status_left.setText(text)

    def _on_table_column_layout_changed(self, col_cfg: TableColumnConfig) -> None:
        # Automatically compacted columns belong to the side panel, not the saved layout.
        if hasattr(getattr(self,"side",None),"saved_columns"):
            saved=self.side.saved_columns
            saved.order=col_cfg.order
            saved.user_resized=col_cfg.user_resized
            col_cfg=saved
        self.table_column_config = col_cfg
        save_table_column_config(self.settings_path, col_cfg)
        self.page_settings.set_table_column_visibility(col_cfg.hidden)

    def _on_settings_column_visibility_changed(self, logical_col: int, visible: bool) -> None:
        self.table_view.set_column_visible(logical_col, visible)

    def _on_reset_table_columns_requested(self) -> None:
        self.table_view.reset_column_layout()
        self.toast.info("已恢复主表格默认列显示与顺序")

    def _on_tracking_copied(self, tracking_no: str) -> None:
        self.toast.success(f"已复制运单号：{tracking_no}")

    def _on_table_page_selected(self, page_id: str) -> None:
        self.async_jobs.prioritize_page(page_id)
        rec = self.table_model.get_record(page_id) if page_id else None
        self.detail_drawer.set_record(rec)

    def _on_table_drag_reordered(self, _src_pid: str, _dst_pid: str) -> None:
        # 同步分组按钮态（若跨组拖拽自动退出了分组模式）
        self.btn_group_carrier.blockSignals(True)
        self.btn_group_carrier.setChecked(self.table_model.grouped_by_carrier)
        self.btn_group_carrier.blockSignals(False)
        self.toast.info("已更新面单打印顺序")

    def _on_context_move_page(self, page_id: str, direction: str) -> None:
        self.flush_pending_search()
        vis = self.proxy_model.visible_page_ids()
        if page_id not in vis:
            return
        idx = vis.index(page_id)
        if direction == "top":
            delta = -idx
        elif direction == "up":
            delta = -1
        elif direction == "down":
            delta = 1
        elif direction == "bottom":
            delta = (len(vis) - 1) - idx
        else:
            return
        if delta != 0 and self.proxy_model.move_visible_page(page_id, delta):
            self.btn_group_carrier.blockSignals(True)
            self.btn_group_carrier.setChecked(self.table_model.grouped_by_carrier)
            self.btn_group_carrier.blockSignals(False)
            self.table_view.select_page_id(page_id, scroll=True)

    def resolve_goods(self, page_id):
        rec = self.table_model.get_record(page_id)
        if not rec or not rec.goods_review:
            return
        try:
            self._resolve_goods(rec)
        except (ValueError, OSError, RuntimeError) as exc:
            self.toast.warning(str(exc))

    def _resolve_goods(self, rec):
        from ..dispatch import positive
        from ..reprocess import apply_manual_override
        from .dispatch import DispatchWindow
        pid = rec.page_id
        version = self.history_db.pending_document_pages([pid])
        if not version or rec.print_status != "待打印" or rec.is_archived_reloaded:
            raise ValueError("该页已锁定、已打印或原件信息不完整，无法改写。")
        reason = rec.goods_reason
        if rec.quantity_issue or reason == "详单待核":
            self.open_manual_override_dialog(pid)
            return
        if reason == "疑似漏读":
            if rec.manual_verified or rec.erp_product or rec.product_source == "订单表":
                raise ValueError("保留已核商品。请按原件人工核正。")
            self.async_jobs.submit_ocr_backfill([rec],history_db=self.history_db,existing_records=self.records)
            self.async_jobs.prioritize_page(pid)
            self.lbl_status_left.setText(f"第 {rec.page_index} 页已排入本地局部识别")
            return
        linked = getattr(rec, "_dispatch_issue", "")
        if reason == "件数缺失" and rec.items and not linked:
            updates = [i.to_dict() for i in rec.items]
            for item in updates:
                if positive(item["quantity"]):
                    continue
                qty, ok = QInputDialog.getText(self, "核对本包件数",
                    f"原页 {rec.page_index}　{item['name']}　{item['specification']}\n按原件输入正整数。无证据请取消。")
                if not ok:
                    return
                if not positive(qty.strip()):
                    raise ValueError("件数未确认，已保留原值")
                item["quantity"] = int(qty)
                item["text"] = f"{item['name']} {item['specification']} ×{int(qty)}"
            with self.history_db.batch_transaction():
                if not self.history_db.document_page_matches(version[0]):
                    raise ValueError("原页状态已变化，请重新核对")
                updated = apply_manual_override(rec,{"items":updates},self.history_db,
                                                existing_records=self.records,preserve_selection=True)
            self.table_model.update_record_in_place(updated)
            self.detail_drawer.set_record(updated,keep_preview_state=True)
            self._refresh_dispatch()
            return
        if self.dispatch_window is None:
            self.dispatch_window = DispatchWindow(self)
        desk = self.dispatch_window
        desk.sync()
        desk.refresh()
        desk.tabs.setCurrentIndex(0)
        desk.wave.setCurrentIndex(0)
        desk.filter.setCurrentIndex(0)
        desk.search.setText(rec.tracking_no)
        desk.render_queue()
        for i,p in enumerate(desk.preview):
            if p["page_id"] == pid:
                desk.table.selectRow(i)
                break
        desk.status.setText(f"原页 {rec.page_index}　{rec.goods_origin}　核对店铺、包裹和件数")
        QTimer.singleShot(0,lambda:desk.proof_for_row(force=True))
        desk.exec()
        self._refresh_current_drawer()

    def reprocess_page_by_id(self, page_id: str) -> str | None:
        rec = self.table_model.get_record(page_id)
        if rec is None:
            return None
        if not self.history_db.pending_document_pages([page_id]) or rec.manual_verified:
            self.toast.warning("已核正、锁定或无可读原件，保留现有字段")
            return None
        self.lbl_status_left.setText(f"正在后台重新识别 {page_id}…")
        self._reprocess_job = self.async_jobs.submit_reprocess(
            rec,
            history_db=self.history_db,
            existing_records=self.records,
            enable_ocr=self.print_settings_store.ocr_enabled,
        )
        return self._reprocess_job

    def _on_async_reprocess_finished(self, _job_id: str, page_id: str, updated_rec: WaybillRecord) -> None:
        if getattr(updated_rec,"_linked",None):
            self.refresh_links(updated_rec._linked)
            return
        version = getattr(updated_rec, "_committed_field_version", "")
        if not version or (self.history_db.get_page(page_id) or {}).get("field_version") != version:
            # A late or discarded reply must not leave a perpetual loading
            # indicator, or clear the status of a newer read or print job.
            if (getattr(self, "_reprocess_job", _job_id) == _job_id
                    and self.lbl_status_left.text() == f"正在后台重新识别 {page_id}…"):
                self._set_ready_status_text("就绪 · 面单已变化，保留当前内容")
            return
        self.table_model.update_record_in_place(updated_rec)
        if self.table_view.current_page_id() == page_id:
            self.detail_drawer.set_record(updated_rec, keep_preview_state=True)
        self._refresh_dispatch()
        if updated_rec.goods_review:
            self.toast.warning(updated_rec.goods_review)
        else:
            self.toast.success("已更新商品与面单")
        self._set_ready_status_text(
            f"就绪 · 单页补识别完成（{updated_rec.carrier or '待确认'} {updated_rec.tracking_no or '缺单号'}）"
        )
        self._update_counters_and_badges()

    def _queue_ocr_row(self, job, pid, rec):
        self._ocr_rows[pid] = (job, pid, rec)
        if not self._ocr_timer.isActive():
            self._ocr_timer.start(45)

    def _flush_ocr_rows(self):
        self._ocr_timer.stop()
        rows, self._ocr_rows = self._ocr_rows, {}
        self.table_model.coalescing = True
        try:
            for row in rows.values():
                self._on_async_ocr_backfill_page_ready(*row)
        finally:
            self.table_model.coalescing = False
            if rows:
                self.table_model.records_changed.emit()

    def _on_async_ocr_backfill_page_ready(self, _job_id: str, page_id: str, updated_rec: WaybillRecord) -> None:
        if getattr(updated_rec,"_linked",None):
            self.refresh_links(updated_rec._linked)
            return
        version = getattr(updated_rec, "_committed_field_version", "")
        if not version or self.history_db.document_updated_record(page_id, version) is None:
            return
        previous = self.table_model.get_record(page_id)
        if not previous:
            if self.table_model.mutations_paused and page_id in self.table_model._pending_append_ids:
                self.table_model.update_record_in_place(updated_rec)
            return
        updated_rec.selected = previous.selected and not updated_rec.needs_review
        self.table_model.update_record_in_place(updated_rec)
        if self.table_view.current_page_id() == page_id:
            self.detail_drawer.set_record(updated_rec, keep_preview_state=True)
        if not getattr(self.table_model, "coalescing", False):
            self._update_counters_and_badges()

    def _on_async_ocr_backfill_finished(self, _job_id: str, summary: dict[str, Any]) -> None:
        self._flush_ocr_rows()
        if hasattr(self,"home"):
            self.home.feedback.rounds.pending.pop(_job_id,None)
            if not self.async_jobs.recognition_depth():
                self.home.timer.stop()
            if hasattr(self,"home"): self.home.schedule()
        if not self.dispatch_window or self.dispatch_window.flow.job != _job_id:
            self._refresh_dispatch()
        updated = int(summary.get("updated", 0) or 0)
        source_changed = int(summary.get("source_changed", 0) or 0)
        messages: list[str] = []
        if summary.get("write_failed"):
            messages.append(f"{summary['write_failed']} 页写入失败，原记录已保留，请重试")
            self.toast.error(messages[-1])
        if summary.get("unread"):
            messages.append(f"{summary['unread']} 页商品未齐")
        if updated > 0:
            messages.append(f"OCR 快识别已后台补全 {updated} 张面单信息")
        if source_changed > 0:
            messages.append(f"{source_changed} 张面单因原件内容变化已跳过，请重新导入")
        self._set_ready_status_text("就绪 · " + "，".join(messages) if messages else "")
        self.page_settings.refresh_ocr_status()
        self._update_counters_and_badges()
        self.arrival_ai.wake()

    def open_manual_override_dialog(self, page_id: str) -> None:
        rec = self.table_model.get_record(page_id)
        if rec is None:
            return
        if not self.history_db.pending_document_pages([page_id]):
            self.toast.warning("已打印、已锁定或原件信息不完整，无法核正")
            return
        self.table_model.set_mutations_paused(True)
        try:
            dlg = ManualOverrideDialog(
                deepcopy(rec),
                history_db=self.history_db,
                existing_records=self.records,
                parent=self,
            )
            if dlg.exec() == ManualOverrideDialog.DialogCode.Accepted and dlg.updated_record is not None:
                self.table_model.update_record_in_place(dlg.updated_record, _bypass_pause=True)
                self.detail_drawer.set_record(dlg.updated_record, keep_preview_state=True)
                self.toast.success("人工核正已保存并同步重算校验")
        finally:
            self.table_model.set_mutations_paused(False)
        self._refresh_dispatch()

    def edit_label_output(self):
        from .ad_editor import open_editor
        page_id=self.table_view.current_page_id()
        records=list(self.proxy_model.visible_records())
        current=next((n for n,r in enumerate(records) if r.page_id==page_id),0)
        if records:
            open_editor(self,records,current)

    def request_preview_for_page(self, page_id: str) -> tuple[str, int] | None:
        rec = self.table_model.get_record(page_id)
        if rec is None:
            return None
        if (rec.source_format or "XPS").upper() == "RAW":
            self.detail_drawer.show_raw_preview_summary(page_id, rec)
            return None
        if not rec.source_path:
            self.detail_drawer.show_preview_png(page_id, None, error="缺少原件路径")
            return None

        # 兼容测试对 render_xps_file_page_png 的 mock
        compat_mod = sys.modules.get("src.main_window")
        custom_render = None
        if compat_mod is not None and getattr(compat_mod, "render_xps_file_page_png", render_xps_file_page_png) is not render_xps_file_page_png:
            mock_fn = getattr(compat_mod, "render_xps_file_page_png")

            def _wrapped_render(src_path, page_idx, *, page_id="", dpi=150, max_width=720):
                png = mock_fn(src_path, page_idx, dpi=dpi, max_width=max_width)
                return PreviewRenderResult(
                    ok=bool(png),
                    png_bytes=png,
                    from_cache=False,
                    error="" if png else "无预览图",
                )

            custom_render = _wrapped_render

        from ..label_output import output_spec
        spec=output_spec(self.history_db,rec)
        if spec.layout:
            def custom_render(*args,**kwargs):
                from ..ad_footer import render, encode
                return PreviewRenderResult(ok=True,png_bytes=encode(render(spec)))

        if custom_render is None:
            from .queue_side import render
            source=deepcopy(rec)
            def custom_render(*args, max_width, **kwargs):
                png=render(source,max_width)
                return PreviewRenderResult(ok=bool(png),png_bytes=png)
        self.detail_drawer.source_stamp=(rec.file_sha256,rec.source_path,rec.page_index)
        return self.async_jobs.submit_preview(
            rec.source_path, rec.page_index, page_id=page_id,
            max_width=self.detail_drawer.display_width, render_fn=custom_render,
            on_error=lambda _:self.detail_drawer.show_preview_png(page_id,None),
        )

    def _on_async_preview_ready(self, key: str, _gen: int, result: PreviewRenderResult) -> None:
        current = self.table_model.get_record(key)
        if current is None or (current.file_sha256,current.source_path,current.page_index) != self.detail_drawer.source_stamp:
            self.detail_drawer.show_preview_png(key,None,error="原件已变，请重新选择。")
        elif result.ok and result.png_bytes:
            self.detail_drawer.show_preview_png(key, result.png_bytes)
        else:
            self.detail_drawer.show_preview_png(key, None, error=result.error or "预览渲染失败")

    def _on_context_preview_hd(self, page_id: str) -> None:
        self.set_drawer_visible(True)
        self.table_view.select_page_id(page_id, scroll=False)
        rec = self.table_model.get_record(page_id)
        if rec is not None:
            self.detail_drawer.set_record(rec)
            self.detail_drawer.request_hd_preview(skip_confirm=False)

    def _on_remove_single_page(self, page_id: str) -> None:
        self.flush_pending_search()
        self._discard([r for r in self.proxy_model.visible_records() if r.page_id==page_id])

    def _on_clear_all(self, expected=None) -> None:
        self.flush_pending_search()
        pages=list(self.records)
        if expected is not None and expected!=[r.page_id for r in pages]:
            self.toast.warning("队列已变化，请重新核对。未清空。")
            return
        self._discard(pages)

    # ------------------------------------------------------------------
    # 安全打印流程（严格仅打印当前筛选可见已勾选页 + 异常默认跳过）
    # ------------------------------------------------------------------
    def get_selected_printable_records(self, *, visible_only: bool = True) -> list[WaybillRecord]:
        self.flush_pending_search()
        if visible_only:
            recs, _ = self.proxy_model.visible_selected_records()
            return self.shipping.print_order(recs)
        return self.shipping.print_order([r for r in self.records if r.selected and r.is_printable])

    def _get_current_print_settings(self, printer_name: str = "") -> PrinterPrintSettings:
        pname = (printer_name or self.cb_printer.currentText() or "").strip()
        return self.print_settings_store.get(pname)

    def _preflight_physical_printer(self, printer_name: str) -> bool:
        """打印前实时体检物理热敏机状态（缺纸/开盖/卡纸/离线/暂停等），发现异常清晰拦截并提供重试或强制继续。"""
        runtime.require_formal()
        inspect_fn = _compat_symbol("inspect_physical_printer_status", inspect_physical_printer_status)
        while True:
            try:
                status: PhysicalPrinterStatus = inspect_fn(printer_name)
            except Exception:
                return True
            if not status.has_fault:
                return True

            if self._is_headless:
                return False

            fault_desc = "、".join(status.fault_labels) if status.fault_labels else status.detail
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("目标热敏机状态异常预警")
            box.setText(f"目标打印机「{printer_name}」当前处于异常状态，建议处理后再出纸：")
            box.setInformativeText(
                f"检测到状态：{fault_desc}\n"
                f"详细信息：{status.detail}\n\n"
                "为避免整批已排好序的面单积压进缺纸或开盖队列，系统已暂停提交。"
            )
            btn_retry = box.addButton("重试检测", QMessageBox.ButtonRole.ActionRole)
            btn_cancel = box.addButton("取消打印", QMessageBox.ButtonRole.RejectRole)
            btn_force = box.addButton("强制继续打印", QMessageBox.ButtonRole.AcceptRole)
            box.setDefaultButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is btn_retry:
                continue
            if clicked is btn_force:
                return True
            return False

    def _on_confirm_print_clicked(self) -> None:
        flow=self.side.print_flow
        if flow.snapshot is not None or not flow.acquire():return
        try:
            flow.freeze()
            self._preview_checked(flow)
        except (ValueError,OSError) as exc:
            self.lbl_status_left.setText(str(exc))
            self.toast.warning(str(exc))
        finally:
            flow.rows=flow.ready=[]
            if not flow.job:flow.unlock()

    def _preview_checked(self,flow):
        selected=flow.rows
        printer,cfg=flow.printer,flow.cfg
        reviewed=()
        reserved = {}
        if runtime.formal():
            reserved = flow.unavailable()
            selected = [r for r in selected if r.page_id not in reserved]
            if not selected:
                self.lbl_status_left.setText(f"原件缺失或回执未明，{len(reserved)} 张留队，未送打")
                return
            reviewed,_=print_plan.capture(self.history_db,selected,"queue")
            if any(p.conflict or (p.prior and not p.parent) for p in reviewed):
                raise ValueError("含已提交或归属冲突页，请先核对原批。")
            if any(p.parent or p.related for p in reviewed):
                for r,p in zip(selected,reviewed):
                    if p.parent or p.related:
                        r.is_duplicate=True
                        r._print_source=p.parent[0] if p.parent else p.related[1]
                        active=self.table_model.get_record(r.page_id)
                        if active:active._print_source=r._print_source
        shipping={p.pid for p in reviewed if p.risk[0]} if any(p.lock for p in reviewed) else set()
        held = flow.isolate_numbers({p.pid:p for p in reviewed})
        if held:
            selected = [r for r in selected if r.page_id not in held]
            if not selected:
                self.lbl_status_left.setText(f"同页异号 {len(held)} 张已隔离，原件留队，未送打")
                return
        # This dialog confirms original labels only. Missing goods do not authorize shipping.
        self.table_model.set_mutations_paused(True)
        dlg=None
        try:
            dlg=BatchPrintConfirmDialog(selected,printer,cfg,hidden_selected_count=flow.hidden,
                                        shipping_review=shipping,parent=self)
            if flow.reordered:
                dlg.setWindowTitle("锁定批次顺序与表格不同 · 按下表打印")
                dlg.order_label.setText("锁定批次顺序与表格不同 · 请核对下表")
            if held:
                dlg.setWindowTitle(f"本次预检 · 另有 {len(held)} 张同页异号已隔离")
                dlg.order_label.setText(f"同页异号 {len(held)} 张留在队列 · " + dlg.order_label.text())
            if reserved:
                dlg.order_label.setText(f"原件缺失或回执未明 {len(reserved)} 张留队 · " + dlg.order_label.text())
            if not runtime.formal():
                dlg.setWindowTitle("试用预检 · 不提交打印")
                dlg.btn_confirm.hide()
            if dlg.exec()!=BatchPrintConfirmDialog.DialogCode.Accepted or not runtime.formal():return
            confirmed=dlg.get_confirmed_records()
            authorized=dlg.chk_authorize_risk.isChecked()
            is_reprint=dlg.has_reprint_override()
        finally:
            self.table_model.set_mutations_paused(False)
            if dlg is not None:dlg.deleteLater()
        if not confirmed:return
        if not flow.matches():raise ValueError(print_plan.CHANGED)
        if not self._preflight_physical_printer(printer):return
        if not flow.matches():raise ValueError(print_plan.CHANGED)
        allowed={r.page_id for r in confirmed}
        excluded=[print_plan.manifest.page(p.line,0,held.get(p.pid,"预检跳过")) for p in reviewed if p.pid not in allowed and p.line]
        excluded.extend(flow.exclusions(reserved))
        if not authorized and any(p.pid in shipping or p.parent or p.related or any(p.risk[1:]) for p in reviewed if p.pid in allowed):
            raise ValueError("请核对待核面单")
        plan=print_plan.approve("queue",reviewed,confirmed,printer,cfg,authorized=True,
                                excluded=excluded,hidden=flow.hidden,
                                checked_numbers=allowed if authorized else ())
        self.lbl_status_left.setText(f"正在提交 {len(confirmed)} 张原件…")
        flow.job=self._submit_print(confirmed,printer,approval=plan,print_settings=cfg,
                    log_path=self.log_path,history_db=self.history_db,is_reprint=is_reprint,verify_spooler=True)

    def _print_scope(self):
        # Freeze only checked original pages. New clicks may occur during verification.
        desk=frozenset(r.page_id for r in self.records if r.selected)
        live=frozenset(self.home.seen-self.home.queue.omitted) if hasattr(self,"home") else frozenset()
        return desk,live

    def _submit_print(self,*args,**kwargs):
        scope=self._print_scope()
        job=self.async_jobs.submit_print(*args,**kwargs)
        if job:self._pending_print_scopes[job]=scope
        return job

    def _remember_print_scope(self,bid,scope):
        # Keep the job snapshot for manual confirmation, never infer it from the current view.
        if not bid or bid in self._consumed_prints:return
        self._consumed_prints[bid]=scope
        if len(self._consumed_prints)>256:self._consumed_prints.pop(next(iter(self._consumed_prints)))

    def _close_print_scope(self,bid):
        previous=self._consumed_prints.get(bid)
        if previous is None:return 0
        self._consumed_prints[bid]=None
        self.table_view.clear_check_anchor()
        desk,live=previous
        cleared=self.table_model.set_page_ids_selected(list(desk),False)
        if hasattr(self,"home"):
            h=self.home
            h.queue.omitted.update(desk|live)
            h.queue.number()
            h.queue.viewport().update()
            h.footer()
        return cleared

    def finish_book(self,bid):
        from .. import book, page_evidence, preview_worker
        if not runtime.formal() or not bid:
            return False
        try:
            ids=book.close_run(self.shipping,bid)
        except Exception as exc:
            self.book.unfinished.add(bid)
            self.book.retry.show()
            reason="旧批凭据或原件待核，保留原记录" if isinstance(exc,ValueError) else "请核实本批原件及回执"
            self.book.retry.setToolTip(reason+"。只重试归档，不会重新打印。")
            message="本批入簿归档未完成，原单保留。请到发货簿点「重试入簿」，勿重复打印"
            self.lbl_status_left.setText(message)
            self.toast.warning(message)
            return True
        self.book.unfinished.discard(bid)
        self.book.retry.setVisible(bool(self.book.unfinished))
        if not ids:
            if ids is not None:
                self._close_print_scope(bid)
                self._update_counters_and_badges()
            return False
        for pid in ids:
            self._ocr_rows.pop(pid,None)
        self._detail_pending.difference_update(ids)
        side=self.side
        flow=side.print_flow
        if not flow.locked:
            flow.invalidate()
            flow.rows=flow.ready=[]
            side.checks.setRowCount(0)
        if side.pid in ids:
            side.dismiss()
            if side.pid:
                side.release_original()
        if self.table_view.current_page_id() in ids:
            self.table_view.clearSelection()
            self.detail_drawer.set_record(None)
        self.async_jobs.failed_pages.difference_update(ids)
        linked={child for r in self.records if r.page_id in ids for child in r.detail.get("pages",[]) if isinstance(child,str)}
        self.intake.batch.retire(ids|linked)
        removed=self.table_model.remove_pages(ids,emit_order=False)
        self._sync_active_hashes()
        cleared=self._close_print_scope(bid)
        for r in removed:
            r.selected=False
        page_evidence.release_pages({(r.file_sha256,r.page_index) for r in removed})
        preview_worker.release_pages(removed)
        if hasattr(self,"home"):
            h=self.home
            h.lines=[x for x in h.lines if x.pid not in ids]
            h.queue.omitted.difference_update(ids)
            h.queue.update_lines([x for x in h.queue.lines if x.pid not in ids and
                                  (current:=self.table_model.get_record(x.pid)) and current.batch_state=="pending"],False)
            h.schedule()
        self._book_revisit=False
        self.switch_page(2)
        self.book.focus_run(bid)
        self.book.wake()
        self._update_counters_and_badges()
        note=f" · 剩余 {cleared} 张已取消勾选" if cleared else ""
        self.lbl_status_left.setText("提交已入簿 · 请核实实际出纸，发货另行登记"+note)
        return True

    def _on_async_print_finished(self, _job_id: str, res: dict[str, Any]) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        batch_id = str(res.get("batch_id") or "")
        printer_name = str(res.get("printer_name") or self.cb_printer.currentText().strip())
        completed_task_ids: list[int] = list(res.get("completed_task_ids") or [])
        verification: dict[str, Any] = dict(res.get("verification") or {})
        verified_ok = bool(res.get("ok")) and bool(verification.get("ok", True))
        verify_detail = str(verification.get("detail") or res.get("error") or "")

        scope=self._pending_print_scopes.pop(_job_id,None)
        if batch_id and batch_id in self._consumed_prints:return
        self._remember_print_scope(batch_id,scope)
        direct=bool(_job_id and _job_id==self.side.print_flow.job)
        if direct:
            self.side.print_flow.unlock()
        inline_result=direct
        if hasattr(self,"home"):
            from_home=_job_id==self.home.print_job
            self.home.printed(_job_id,res)
            inline_result=direct or (from_home and self.home.result.isVisible() and bool(self.home.result.report)
                           and self.home.result.report["run"]==batch_id)
        if batch_id:
            updated = {r.page_id:r for r in self.history_db.load_active_pages()}
            printed_ids=set(res.get("page_ids",()))
            for rec in self.records:
                if rec.page_id in printed_ids and rec.page_id in updated:
                    actual=updated[rec.page_id]
                    rec.last_attempt_id,rec.last_batch_id=actual.last_attempt_id,actual.last_batch_id
                    rec.batch_state,rec.print_status=actual.batch_state,actual.print_status
                    rec.selected=False
            if hasattr(self,"home"): self.home.schedule()
        # One range notification for a bulk receipt. No per-page layout or counter refresh.
        if direct and self.table_model.rowCount():
            model=self.table_model
            model.dataChanged.emit(model.index(0,0),model.index(model.rowCount()-1,model.columnCount()-1))
            self.proxy_model._refresh_filter()
        else:
            for rec in self.records:
                if rec.last_batch_id and rec.last_batch_id == batch_id:
                    self.table_model.update_record_in_place(rec)
        if batch_id:
            self._latest_batch_id = batch_id

        if batch_id and not verified_ok:
            self.pending_unknown_batches = [b for b in self.history_db.unresolved()
                                            if b.get("status")==BATCH_STATE_UNKNOWN]
        if batch_id and not completed_task_ids and self.finish_book(batch_id):
            self.page_settings.refresh_operation_logs()
            if verified_ok and printer_name and (res.get("auto_prefer_gdi") or any(
                    isinstance(s,dict) and s.get("channel")=="GDI(回退)" for s in res.get("segments",()))):
                cfg=self.print_settings_store.remember_gdi_preferred(printer_name,
                    str(res.get("auto_prefer_gdi_reason") or "XPS 失败自动回退 GDI"))
                if self.page_settings.cb_printer.currentText().strip()==printer_name:
                    self.page_settings.load_printer_settings(cfg,ocr_enabled=self.print_settings_store.ocr_enabled)
            if not verified_ok:
                self.toast.warning("仅已核验部分转出，请返回待处理核实其余页，勿重复打印")
            self._refresh_dispatch()
            return
        if verified_ok and batch_id and verification.get("ok"):
            if not completed_task_ids and any(
                    r.last_batch_id==batch_id and not r.tracking_no for r in self.records):
                self._update_counters_and_badges()
                self.page_settings.refresh_operation_logs()
                self.toast.warning("提交中有无号页，已按批次和原页保留待核，勿重复打印")
                self.lbl_status_left.setText("无号页已提交，请在待处理按原页核实，勿重复送打")
                return
            try:
                pages = (self.history_db.get_completed_tasks_by_ids(completed_task_ids) if completed_task_ids
                         else self.history_db.list_print_attempts(batch_id))
                self.shipping.registered_print(batch_id, [p["page_id"] for p in pages], reprint=bool(completed_task_ids))
                self._refresh_dispatch()
            except Exception:
                self.toast.warning("打印已核验，发货批次状态写入失败，请手工核对登记")
        # 打印台账右键重打分支：成功则累加 print_count 并刷新台账与操作日志
        if completed_task_ids:
            if verified_ok:
                self._sync_ledger_page()
                self.page_settings.refresh_operation_logs()
                self.toast.success(
                    f"已提交 {len(completed_task_ids)} 张台账面单补打（打印机：{printer_name}，请核对实际出纸）"
                )
                self._set_ready_status_text(f"就绪 · 台账补打已提交（批次 {batch_id} · {len(completed_task_ids)} 单）")
            else:
                self.page_settings.refresh_operation_logs()
                self.toast.error(f"台账面单重打核验未通过：{verify_detail or res.get('error', '')}")
                self.lbl_status_left.setText(f"台账重打失败：{verify_detail or res.get('error', '')}")
            self._update_counters_and_badges()
            return

        self._update_counters_and_badges()
        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._refresh_current_drawer()

        segs = res.get("segments") or []
        used_gdi_fallback = bool(res.get("auto_prefer_gdi")) or any(
            isinstance(s, dict) and s.get("channel") == "GDI(回退)" for s in segs
        )
        if verified_ok:
            if used_gdi_fallback:
                if printer_name:
                    reason = str(res.get("auto_prefer_gdi_reason") or "XPS 失败自动回退 GDI")
                    updated_cfg = self.print_settings_store.remember_gdi_preferred(
                        printer_name, reason=reason
                    )
                    if self.page_settings.cb_printer.currentText().strip() == printer_name:
                        self.page_settings.load_printer_settings(
                            updated_cfg, ocr_enabled=self.print_settings_store.ocr_enabled
                        )
                self.toast.success(
                    f"已通过 GDI 自动回退打印并完成核验（{batch_id}），已为「{printer_name}」记住优先走 GDI 兼容通道"
                )
            elif not inline_result:
                self.toast.success(f"批次 {batch_id} 已提交。发货簿可查首打及补打依据，实际出纸请另行核实")
            self._book_revisit = True
            self._set_ready_status_text(f"批次 {batch_id} 已提交，核对出纸后请查发货簿 Alt+2")
        elif res.get("partial_ok"):
            self.toast.warning(f"批次部分分段异常：{verify_detail or res.get('error', '')}")
            self.lbl_status_left.setText(f"打印批次部分分段异常：{verify_detail or res.get('error', '')}")
        else:
            self.toast.error(f"打印核验未通过：{verify_detail or res.get('error', '')}")
            self.lbl_status_left.setText(f"打印核验未通过：{verify_detail or res.get('error', '')}")

        # 弹窗询问是否移动至「完成任务（打印台账）」或处理异常
        if self._auto_show_print_verify_dialog and batch_id and not inline_result:
            self.show_print_verification_dialog(res)

    def show_print_verification_dialog(self, res: dict[str, Any]) -> str:
        """展示渲染打印核验后弹窗并执行用户选择，返回用户所选动作。"""
        batch_id = str(res.get("batch_id") or "")
        printer_name = str(res.get("printer_name") or self.cb_printer.currentText().strip())
        locked_recs: list[WaybillRecord] = list(res.get("locked_records") or [])
        page_count = int(res.get("page_count") or len(locked_recs) or 0)
        verification: dict[str, Any] = dict(res.get("verification") or {})
        verified_ok = bool(res.get("ok")) and bool(verification.get("ok", True))
        verify_detail = str(verification.get("detail") or res.get("error") or "")
        spool_job_ids = list(res.get("spool_job_ids") or verification.get("spool_job_ids") or [])
        segs = res.get("segments") or []
        channel = str(segs[0].get("channel") or "") if segs and isinstance(segs[0], dict) else ""

        self.table_model.set_mutations_paused(True)
        try:
            dlg = PrintVerificationDialog(
                batch_id=batch_id,
                printer_name=printer_name,
                page_count=page_count,
                verified_ok=verified_ok,
                verify_detail=verify_detail,
                channel=channel,
                spool_job_ids=spool_job_ids,
                parent=self,
            )
            dlg.exec()
            choice = dlg.action_choice
        finally:
            self.table_model.set_mutations_paused(False)

        self.handle_print_verification_choice(choice, res)
        return choice

    def handle_print_verification_choice(self, choice: str, res: dict[str, Any]) -> None:
        """处理打印核验弹窗选择（纯逻辑可被自动化测试直接驱动）。"""
        batch_id = str(res.get("batch_id") or "")
        printer_name = str(res.get("printer_name") or self.cb_printer.currentText().strip())
        locked_recs: list[WaybillRecord] = list(res.get("locked_records") or [])
        if not locked_recs and batch_id:
            locked_recs = [r for r in self.records if r.last_batch_id == batch_id]
        if not locked_recs and batch_id:
            locked_recs = self.history_db.get_batch_records(batch_id)

        if choice == "archive":
            self.archive_batch_to_completed(batch_id, locked_recs, printer_name)
        elif choice == "keep":
            self.toast.info(f"提交历史保留 {len(locked_recs)} 张，出纸及发货请另行核实")
        elif choice == "misprint" and batch_id:
            self.open_misprint_recovery_dialog(batch_id)
        elif choice == "revert" and batch_id:
            self.revert_batch_as_misprint(batch_id)
        elif choice == "reprint" and batch_id:
            self.open_reprint_batch_dialog(batch_id)

    def archive_batch_to_completed(
        self,
        batch_id: str,
        records: Sequence[WaybillRecord],
        printer_name: str = "",
    ) -> list[dict[str, Any]]:
        """将已打印面单归档至「完成任务（打印台账）」并从待打工作台移出。"""
        runtime.require_formal()
        recs = list(records)
        if not recs:
            return []
        archived = self.history_db.archive_pages_to_completed(
            recs,
            batch_id=batch_id,
            printer_name=printer_name,
        )
        pids = [ensure_record_page_id(r) for r in recs]
        self.table_model.remove_pages(pids, emit_order=False)
        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._update_counters_and_badges()
        self._refresh_current_drawer()
        self.toast.success(f"已将 {len(archived)} 张面单移动至「完成任务」（打印台账）")
        self._set_ready_status_text(f"就绪 · 已归档 {len(archived)} 张面单至打印台账")
        return archived

    def _on_archive_single_page_requested(self, page_id: str) -> None:
        if not runtime.formal():
            self.toast.warning("安全试用不登记出纸")
            return
        rec = self.table_model.get_record(page_id)
        if rec is None:
            return
        pname = self.cb_printer.currentText().strip()
        if rec.last_batch_id:
            b = self.history_db.get_print_batch(rec.last_batch_id)
            if b and b.get("printer_name"):
                pname = str(b["printer_name"])
        self.archive_batch_to_completed(rec.last_batch_id or "", [rec], pname)

    def _on_recent_misprint_clicked(self) -> None:
        bid = self._latest_batch_id
        if not bid:
            latest = self.history_db.get_latest_printable_batch(exclude_reverted=True)
            if latest:
                bid = str(latest.get("batch_id") or "")
        if not bid:
            self.toast.info("暂无可处理的最近打印批次")
            return
        self.open_misprint_recovery_dialog(bid)

    def open_misprint_recovery_dialog(self, batch_id: str) -> str:
        """打开错打批次双选项应急恢复弹窗（这次打印不算回退 / 重新打印本批次）。"""
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        batch = self.history_db.get_print_batch(batch_id)
        if batch is None:
            self.toast.warning(f"未找到打印批次：{batch_id}")
            return ""
        self.table_model.set_mutations_paused(True)
        try:
            dlg = MisprintRecoveryDialog(batch, parent=self)
            accepted = dlg.exec() == MisprintRecoveryDialog.DialogCode.Accepted
            choice = dlg.choice if accepted else ""
        finally:
            self.table_model.set_mutations_paused(False)

        if choice == "revert":
            self.revert_batch_as_misprint(batch_id)
        elif choice == "reprint":
            self.open_reprint_batch_dialog(batch_id)
        return choice

    def revert_batch_as_misprint(self, batch_id: str) -> dict[str, Any]:
        """取消残留作业，按尝试撤回。可能送出的首打仍需核实。"""
        runtime.require_formal()
        batch = self.history_db.get_print_batch(batch_id)
        if batch is None:
            self.toast.warning(f"未找到打印批次：{batch_id}")
            return {"ok": False, "error": "未找到打印批次"}

        from ..print_receipts import shipped_run
        if shipped_run(self.history_db,batch_id):
            msg="已登记发货，不能直接回退。核对后请先撤销对应发货登记。"
            self.lbl_status_left.setText(msg)
            self.toast.warning(msg)
            return dict(ok=False,blocked=True,error=msg)
        pname = str(batch.get("printer_name") or "")
        spool_jids = list(batch.get("spool_job_ids") or [])
        if not spool_jids:
            for att in batch.get("attempts") or []:
                raw_jid = str(att.get("spool_job_id") or "").strip()
                if raw_jid.isdigit():
                    ival = int(raw_jid)
                    if ival > 0 and ival not in spool_jids:
                        spool_jids.append(ival)

        cancel_fn = _compat_symbol("cancel_batch_spool_jobs", cancel_batch_spool_jobs)
        try:
            cancel_res = cancel_fn(pname, spool_jids)
        except Exception:
            cancel_res = {"cancelled": []}
        cancelled_jobs = list((cancel_res or {}).get("cancelled") or [])

        res = self.history_db.revert_print_batch(batch_id, cancelled_spool_jobs=cancelled_jobs)
        if res.get("blocked"):
            self.toast.warning(res["error"])
            return res
        if res.get("already_reverted"):
            self.toast.info(f"批次 {batch_id} 已执行过「这次打印不算」回退")
            return res

        # 重新从数据库按原始 sort_order 加载活跃工作台队列，确保已归档面单完整迁回并恢复原序
        active_pages = self.history_db.load_active_pages()
        self._restore_unchecked(active_pages)

        latest = self.history_db.get_latest_printable_batch(exclude_reverted=True)
        self._latest_batch_id = str(latest.get("batch_id") or "") if latest else ""

        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._update_counters_and_badges()
        self._refresh_current_drawer()

        msg=f"已撤回 {res['reverted_count']} 页，待核实 {res['pending']} 页。取消队列不能证明未出纸。"
        self.toast.info(msg)
        if hasattr(self,"home"): self.home.schedule()
        self.pending_unknown_batches=self.history_db.unresolved()
        self._set_ready_status_text(msg)
        return res

    def open_reprint_batch_dialog(self, batch_id: str) -> bool:
        """打开「重新打印本批次」选机 + 打字输入「确认」弹窗并按原序重新打印。"""
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        batch = self.history_db.get_print_batch(batch_id)
        if batch is None:
            self.toast.warning(f"未找到打印批次：{batch_id}")
            return False
        records = self.history_db.get_batch_records(batch_id)
        if not records:
            self.toast.warning(f"批次 {batch_id} 没有可恢复的面单记录")
            return False

        printable_recs: list[WaybillRecord] = []
        missing_cnt = 0
        for rec in records:
            if (rec.source_format or "XPS").upper() == "RAW":
                if rec.raw_payload or (rec.source_path and Path(rec.source_path).is_file()):
                    printable_recs.append(rec)
                else:
                    missing_cnt += 1
            else:
                if rec.source_path and Path(rec.source_path).is_file():
                    printable_recs.append(rec)
                else:
                    missing_cnt += 1

        if not printable_recs:
            QMessageBox.warning(
                self,
                "归档原件已清理",
                f"批次 {batch_id} 的全部 {len(records)} 张面单原件均已被清理或不存在，无法重新打印。",
            )
            return False

        if [r.page_id for r in records]!=batch["locked_page_ids"] or len(records)!=len(batch["attempts"]):
            self.toast.warning("原批页序或记录缺失，不能按整批补打")
            return False
        try:
            reviewed,_=print_plan.capture(self.history_db,printable_recs,"batch",
                                         parents={r.page_id:batch_id for r in printable_recs})
        except ValueError as exc:
            self.toast.warning(str(exc))
            return False
        printers = self._resolve_list_printers()
        orig_printer = str(batch.get("printer_name") or "")
        inspect_fn = _compat_symbol("inspect_physical_printer_status", inspect_physical_printer_status)

        self.table_model.set_mutations_paused(True)
        target_printer = ""
        accepted = False
        try:
            dlg = ReprintConfirmDialog(
                printers=printers,
                default_printer=orig_printer,
                page_count=len(records),
                batch_id=batch_id,
                tracking_preview=[r.tracking_no or r.page_id for r in records],
                missing_original_count=missing_cnt,
                title="重新打印本批次确认",
                prompt_subject="本批次",
                check_number=any(p.check_number for p in reviewed),
                inspect_printer_fn=inspect_fn,
                parent=self,
            )
            if dlg.exec() == ReprintConfirmDialog.DialogCode.Accepted:
                accepted = True
                target_printer = dlg.selected_printer()
        finally:
            self.table_model.set_mutations_paused(False)

        if not accepted or not target_printer:
            return False

        self.execute_reprint_records(
            printable_recs,
            target_printer,
            reprint_of_batch_id=batch_id, reviewed=reviewed, settings=dlg.approved_settings,
            checked_numbers=tuple(p.pid for p in reviewed if p.check_number),
            missing=[r.page_id for r in records if r not in printable_recs],
        )
        return True

    def execute_reprint_records(
        self,
        records: Sequence[WaybillRecord],
        target_printer: str,
        *,
        reviewed=(), settings=None, missing=(), checked_numbers=(),
        reprint_of_batch_id: str = "",
        completed_task_ids: Sequence[int] | None = None,
    ) -> str:
        """按锁定原序发起后台重打并走完整渲染打印核验流程。"""
        runtime.require_formal()
        cfg = self._get_current_print_settings(target_printer)
        if cfg!=settings:
            self.toast.warning(print_plan.CHANGED)
            return ""
        try:
            plan=print_plan.approve("ledger" if completed_task_ids else "batch",reviewed,records,
                        target_printer,cfg,authorized=True,excluded=missing,
                        checked_numbers=checked_numbers)
        except ValueError as exc:
            self.toast.warning(str(exc))
            return ""
        self.lbl_status_left.setText(f"正在后台重新打印 {len(records)} 张面单至「{target_printer}」…")
        flow=self.side.print_flow
        if flow.snapshot is not None or not flow.acquire():return ""
        try:
            flow.job=self._submit_print(
                list(records),
                target_printer,
                approval=plan,
                print_settings=cfg,
                log_path=self.log_path,
                history_db=self.history_db,
                is_reprint=True,
                reprint_of_batch_id=reprint_of_batch_id,
                completed_task_ids=completed_task_ids,
                verify_spooler=True,
            )
            return flow.job
        finally:
            if not flow.job:flow.unlock()

    def _on_reprint_completed_tasks_requested(self, task_ids: list[int]) -> None:
        """打印台账右键重打（兼容单选与多选）：弹出选机 + 打字输入「确认」对话框并从归档原件重打。"""
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        tasks = self.history_db.get_completed_tasks_by_ids(task_ids)
        if not tasks:
            return

        printable_recs: list[WaybillRecord] = []
        printable_ids: list[int] = []
        missing_cnt = 0
        for idx, t in enumerate(tasks, start=1):
            if not bool(t.get("original_exists")):
                missing_cnt += 1
                continue
            rec = self.history_db.completed_task_to_waybill_record(t, seq=idx)
            printable_recs.append(rec)
            printable_ids.append(int(t["id"]))

        if not printable_recs:
            QMessageBox.warning(
                self,
                "归档原件已清理，无法重打",
                "所选已完成面单的归档原件文件已被按保留天数清理或不存在，无法发起重新打印。",
            )
            return

        if len(tasks)!=len(set(task_ids)):
            self.toast.warning("台账记录已变，请重新选择")
            return
        try:
            reviewed,_=print_plan.capture(self.history_db,printable_recs,"ledger",
                            parents={t["page_id"]:t["batch_id"] for t in tasks},
                            tasks={t["page_id"]:t["id"] for t in tasks})
        except ValueError as exc:
            self.toast.warning(str(exc))
            return
        printers = self._resolve_list_printers()
        default_pr = str(tasks[0].get("printer_name") or self.cb_printer.currentText().strip())
        inspect_fn = _compat_symbol("inspect_physical_printer_status", inspect_physical_printer_status)
        subject = f"选中的 {len(tasks)} 张已完成面单" if len(tasks) > 1 else "此已完成面单"

        dlg = ReprintConfirmDialog(
            printers=printers,
            default_printer=default_pr,
            page_count=len(tasks),
            batch_id=str(tasks[0].get("batch_id") or "") if len(tasks) == 1 else "",
            tracking_preview=[str(t.get("tracking_no") or t.get("page_id") or "") for t in tasks],
            missing_original_count=missing_cnt,
            title="重新打印已完成面单确认",
            prompt_subject=subject,
            check_number=any(p.check_number for p in reviewed),
            inspect_printer_fn=inspect_fn,
            parent=self,
        )
        if dlg.exec() != ReprintConfirmDialog.DialogCode.Accepted:
            return
        target_printer = dlg.selected_printer()
        if not target_printer:
            return

        self.execute_reprint_records(
            printable_recs,
            target_printer,
            reprint_of_batch_id=str(tasks[0].get("batch_id") or "") if len(tasks) == 1 else "",
            completed_task_ids=printable_ids, reviewed=reviewed, settings=dlg.approved_settings,
            checked_numbers=tuple(p.pid for p in reviewed if p.check_number),
            missing=[t["page_id"] for t in tasks if t["id"] not in printable_ids],
        )

    def _restore_unchecked(self, active_pages):
        # A persisted parse default is not a live checkbox, even for an unrelated page.
        for rec in active_pages:
            rec.selected=False
        self._active_session_hashes = {r.file_sha256 for r in active_pages if r.file_sha256}
        self.table_view.clear_check_anchor()
        self.table_model.set_records(active_pages)

    def _on_restore_completed_tasks_requested(self, task_ids: list[int]) -> None:
        restored = self.history_db.restore_completed_tasks_to_workbench(task_ids)
        if not restored:
            return
        active_pages = self.history_db.load_active_pages()
        self._restore_unchecked(active_pages)
        self.edt_search.clear()
        self.flush_pending_search()
        # A deliberate restore should expose the selected history without reprinting it.
        self.proxy_model.reset_filters()
        self._sync_status_pills_ui("all")
        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._update_counters_and_badges()
        self.toast.success(f"已移回 {len(restored)} 张历史面单，请在工作台「全部」核对，未重新打印")

    def _open_cleanup_rule_settings(self) -> None:
        self.switch_page(3)
        self.page_settings.switch_tab(0)

    def _on_refresh_batch_reconcile_clicked(self, batch_id: str) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        batch = self.history_db.get_print_batch(batch_id)
        if batch is None:
            self.toast.warning(f"未找到批次：{batch_id}")
            return
        pname = str(batch.get("printer_name") or "")
        spool_jids = list(batch.get("spool_job_ids") or [])
        verify_fn = _compat_symbol("verify_spool_jobs_completion", verify_spool_jobs_completion)

        def _do_reconcile() -> dict[str, Any]:
            vres = verify_fn(pname, spool_jids, timeout_sec=0.3)
            vdict = vres.to_dict() if hasattr(vres, "to_dict") else dict(vres)
            v_ok = bool(vdict.get("ok"))
            v_state = str(vdict.get("state") or ("verified" if v_ok else "verify_failed"))
            v_detail = str(vdict.get("detail") or "")
            self.history_db.update_batch_verification(
                batch_id,
                verify_status="verified" if v_ok else v_state,
                verify_detail=f"手动刷新对账：{v_detail}",
                spool_job_ids=spool_jids,
                log_event=True,
            )
            return {"batch_id": batch_id, "ok": v_ok, "detail": v_detail}

        self.async_jobs.submit_printer_task("refresh_reconcile", task_fn=_do_reconcile)

    def print_selected_to(
        self,
        printer_name: str,
        *,
        silent: bool = False,
        duplicate_policy: str = "block",
    ) -> dict[str, Any]:
        """兼容 app.py 自动化验收与测试调用的同步打印入口（严格遵循可见优先策略）。"""
        runtime.require_formal()
        if self.side.print_flow.busy() or self.side.print_flow.snapshot is not None:
            return dict(ok=False,blocked=True,error="请先完成当前核对或提交")
        selected = self.get_selected_printable_records(visible_only=True)
        if not selected:
            return {"ok": False, "status": "无记录", "error": "没有勾选任何可见可打印面单"}

        if self.shipping.print_review(selected):
            return {"ok": False, "blocked": True, "status": "已拦截",
                    "error": "商品未齐、未入批或已登记打印。请在排单工作台手动核对打印。"}
        dups = [r for r in selected if r.is_duplicate or r.duplicate_kind != DUPLICATE_KIND_NONE]
        is_reprint = False
        if dups:
            if duplicate_policy == "block":
                return {
                    "ok": False,
                    "blocked": True,
                    "status": "已拦截",
                    "duplicate_count": len(dups),
                    "error": f"检测到 {len(dups)} 张重复运单，已被安全策略拦截",
                }
            if duplicate_policy == "skip":
                selected = [r for r in selected if not (r.is_duplicate or r.duplicate_kind != DUPLICATE_KIND_NONE)]
                if not selected:
                    return {"ok": False, "status": "已全部跳过", "error": "跳过重复后无可打印面单"}
            elif duplicate_policy == "reprint":
                is_reprint = True

        cfg = self._get_current_print_settings(printer_name)
        selected=self.shipping.print_order(selected)
        try:
            reviewed,_=print_plan.capture(self.history_db,selected,"sync")
            plan=print_plan.approve("sync",reviewed,selected,printer_name,cfg,authorized=is_reprint)
        except ValueError as exc:
            return dict(ok=False,blocked=True,error=str(exc))
        scope=self._print_scope()
        res = execute_batch_print(
            selected,
            printer_name,
            print_settings=cfg,
            print_settings_store=self.print_settings_store,
            approval=plan,verify_spooler=True,
            log_path=self.log_path,
            history_db=self.history_db,
            is_reprint=is_reprint,
        )
        for rec in selected:
            self.table_model.update_record_in_place(rec)
        self._update_counters_and_badges()
        self._remember_print_scope(res.get("batch_id"),scope)
        self.finish_book(res.get("batch_id"))
        if not silent:
            if res.get("ok"):
                self.toast.info("已提交，请核对实际出纸和回执")
            else:
                self.toast.error(f"打印失败：{res.get('error', '')}")
        return res

    def print_calibration_page(
        self,
        printer_name: str,
        settings: PrinterPrintSettings,
        *,
        silent: bool = False,
    ) -> dict[str, Any]:
        """打印 10mm 校准页（GDI 通道下严格传 apply_geometry=False，绝不双重偏移）。"""
        runtime.require_formal()
        pname = (printer_name or self.cb_printer.currentText() or "").strip()
        if not pname:
            return {"ok": False, "status": "失败", "error": "未指定目标打印机"}

        if settings.compat_gdi:
            cal_xps = build_calibration_xps_bytes(settings, printer_name=pname, apply_geometry=False)
            gdi_fn = _compat_symbol("print_xps_via_gdi", print_xps_via_gdi)
            res = gdi_fn(cal_xps, pname, settings=settings, job_name="顺单聚合打印台_校准页")
        else:
            cal_xps = build_calibration_xps_bytes(settings, printer_name=pname, apply_geometry=True)
            xps_fn = _compat_symbol("print_xps_bytes", print_xps_bytes)
            res = xps_fn(cal_xps, pname, job_name="顺单聚合打印台_校准页")

        if not silent:
            if res.get("ok"):
                self.toast.success(f"已向「{pname}」发送 10mm 校准页")
            else:
                self.toast.error(f"校准页打印失败：{res.get('error', '')}")
        return res

    # ------------------------------------------------------------------
    # 数据与文件保存目录管理 & 默认导出目录
    # ------------------------------------------------------------------
    def get_exports_dir(self) -> Path:
        """返回默认导出目录（<数据根目录>\\exports\\，自动创建，绝不落到 C 盘桌面或文档）。"""
        exp_dir = Path(self.dirs["exports"]).resolve()
        exp_dir.mkdir(parents=True, exist_ok=True)
        return exp_dir

    def _refresh_storage_location_card(self) -> None:
        if not hasattr(self, "page_settings"):
            return
        active_or_pending = self._pending_storage_root or self.base_dir
        configured = "" if runtime.root() or not runtime.formal() else load_storage_root(self._storage_app_dir)
        is_custom = bool(
            configured
            and os.path.normcase(str(Path(configured).resolve()))
            != os.path.normcase(str(self._storage_app_dir.resolve()))
        )
        info = get_drive_free_space_info(active_or_pending)
        self.page_settings.set_storage_location(
            self.base_dir,
            self._storage_app_dir,
            is_custom=is_custom,
            drive_label=str(info["drive"]),
            free_gb=float(info["free_gb"]),
            is_c_drive=bool(info["is_c_drive"]),
            pending_restart_dir=self._pending_storage_root,
        )

    def _on_open_storage_dir_clicked(self) -> None:
        target = self._pending_storage_root or self.base_dir
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(target))
        except OSError as exc:
            self.toast.warning(f"无法打开保存目录：{exc}")

    def _on_change_storage_dir_clicked(self, migrate_existing: bool) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        start_dir = str(self._pending_storage_root or self.base_dir)
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择数据与文件保存目录（建议选择 D: / G: / H: 等非 C 盘目录）",
            start_dir,
        )
        if not chosen:
            return
        self.change_storage_root(Path(chosen), migrate_existing=bool(migrate_existing), interactive=True)

    def _on_reset_storage_dir_clicked(self, migrate_existing: bool) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        self.reset_storage_root(migrate_existing=bool(migrate_existing), interactive=True)

    def change_storage_root(
        self,
        target_dir: Path,
        *,
        migrate_existing: bool = True,
        interactive: bool = True,
    ) -> dict[str, Any]:
        """切换并持久化数据保存根目录（校验可写性、误选 C 盘警告、可选安全复制迁移并立即切导出/临时区）。"""
        if not runtime.formal() or runtime.root():
            raise PermissionError("请通过备份与切换创建独立副本")
        target = Path(target_dir).resolve()
        current_effective = (self._pending_storage_root or self.base_dir).resolve()
        if os.path.normcase(str(target)) == os.path.normcase(str(current_effective)):
            if interactive:
                self.toast.info("所选目录已是当前数据保存目录")
            return {"ok": True, "changed": False, "target": str(target)}

        ok, err = validate_storage_dir(target)
        if not ok:
            if interactive:
                QMessageBox.warning(self, "目标目录不可用", f"无法切换至所选目录：\n{target}\n\n原因：{err}")
            return {"ok": False, "changed": False, "error": err}

        if is_system_c_drive(target) and interactive:
            c_info = get_drive_free_space_info(target)
            ans = QMessageBox.warning(
                self,
                "系统盘（C 盘）空间警告",
                f"检测到您选择了系统盘目录：\n{target}\n\n"
                f"当前 C: 盘可用空间仅剩 {c_info['free_gb']:.1f} GB。\n"
                "将面单原件、历史库与临时缓存放在 C: 盘极易导致系统盘告急并引发打印假脱机失败（Win32=112）。\n\n"
                "强烈建议改为选择 D: / G: / H: 等非系统盘目录。\n是否仍坚持切换至 C: 盘？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return {"ok": False, "changed": False, "cancelled": True, "c_drive_warning": True}

        migration_res: dict[str, Any] = {"copied_files": 0, "copied_bytes": 0, "skipped_files": 0, "errors": []}
        if migrate_existing:
            migration_res = migrate_storage_data(self.base_dir, target)

        save_storage_root(target, app_dir=self._storage_app_dir)
        ensure_default_external_files(target)
        new_dirs = ensure_app_dirs(target)
        # 立即将导出默认目录与运行时临时缓存切至新目录（零 C 盘即时生效）
        self.dirs["exports"] = new_dirs["exports"]
        self.dirs["tmp"] = new_dirs["tmp"]
        configure_runtime_temp_dir(target)

        if os.path.normcase(str(target)) == os.path.normcase(str(self.base_dir.resolve())):
            self._pending_storage_root = None
        else:
            self._pending_storage_root = target

        self._refresh_storage_location_card()
        try:
            self.history_db.add_operation_log(
                "maintenance",
                item_count=int(migration_res.get("copied_files") or 0),
                status="ok",
                summary=(
                    f"切换数据保存目录至 {target}"
                    + (
                        f"（已复制迁移 {migration_res['copied_files']} 个文件）"
                        if migrate_existing
                        else "（未迁移旧文件）"
                    )
                ),
                meta={"target": str(target), "migrate_existing": bool(migrate_existing)},
            )
            self.page_settings.refresh_operation_logs()
        except Exception:
            pass

        if interactive:
            mig_line = (
                f"\n已安全复制迁移 {migration_res['copied_files']} 个文件"
                f"（{migration_res['copied_bytes'] / (1024 * 1024):.2f} MB，原目录文件保留未删除）。"
                if migrate_existing
                else ""
            )
            QMessageBox.information(
                self,
                "保存目录已更新",
                f"新的数据与文件保存目录已生效配置：\n{target}{mig_line}\n\n"
                "• 导出默认目录 (exports) 与临时缓存 (tmp) 已立即切换；\n"
                "• 请退出并重新启动「顺单聚合打印台」，使面单收单 (inbox) 与历史库 (data) 完全切换至新目录。",
            )
        else:
            self.toast.success(f"数据保存目录已切换至 {target}")

        return {
            "ok": True,
            "changed": True,
            "target": str(target),
            "migration": migration_res,
            "restart_recommended": self._pending_storage_root is not None,
        }

    def reset_storage_root(
        self,
        *,
        migrate_existing: bool = False,
        interactive: bool = True,
    ) -> dict[str, Any]:
        """恢复默认数据保存目录（程序所在盘目录）。"""
        return self.change_storage_root(
            self._storage_app_dir,
            migrate_existing=migrate_existing,
            interactive=interactive,
        )

    # ------------------------------------------------------------------
    # Excel 导出（屏序明细 & 台账）、排序 XPS 导出、ERP 导入、样本包导出
    # ------------------------------------------------------------------
    def _allow_queue_export(self, records) -> bool:
        held = self.shipping.print_review(records)
        if not held:
            return True
        return QMessageBox.question(
            self, "导出排单资料",
            f"当前范围有 {len(held)} 张商品未齐、未入批或已登记打印。\n"
            "发货清单请从「发货工作台 → 批次记录」导出。仍要导出当前排单资料吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _on_export_xlsx_clicked(self) -> None:
        self.flush_pending_search()
        vis = self.proxy_model.visible_records()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if not self._allow_queue_export(vis):
            return
        default_path = str(self.get_exports_dir() / f"顺单屏序明细_{ts}.xlsx")
        out_file, _ = QFileDialog.getSaveFileName(
            self,
            f"导出当前筛选与屏序 Excel（共 {len(vis)} 页）",
            default_path,
            "Excel 工作簿 (*.xlsx)",
        )
        if out_file:
            self.export_current_view_xlsx_async(Path(out_file))

    def export_current_view_xlsx_async(
        self,
        output_path: Path,
        *,
        include_review: bool = True,
        redact_pii: bool | None = None,
    ) -> str:
        """按当前筛选结果与屏幕顺序异步导出严格文本单元格 .xlsx。"""
        self.flush_pending_search()
        visible_recs = self.proxy_model.visible_records()
        use_redact = self._prefs.get("privacy_redacted", True) if redact_pii is None else bool(redact_pii)
        filters_summary = self.proxy_model.filters_summary_dict()
        self.lbl_status_left.setText(f"正在后台导出 {len(visible_recs)} 页屏序 Excel…")
        return self.async_jobs.submit_export_xlsx(
            visible_recs,
            output_path,
            include_review=include_review,
            redact_pii=use_redact,
            filters_summary=filters_summary,
        )

    def _on_async_export_finished(self, _job_id: str, res: dict[str, Any]) -> None:
        out_p = str(res.get("output_path") or "")
        rows = int(res.get("total_rows") or 0)
        pages = int(res.get("total_pages") or 0)
        self.toast.success(f"导出完成：{pages} 页（{rows} 条明细）→ {Path(out_p).name}")
        self.lbl_status_left.setText(f"Excel 已导出：{out_p}")

    def _on_export_completed_ledger_clicked(self) -> None:
        tasks = self.page_ledger.current_tasks()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_path = str(self.get_exports_dir() / f"顺单已完成台账_{ts}.xlsx")
        out_file, _ = QFileDialog.getSaveFileName(
            self,
            f"导出打印台账已完成面单 Excel（共 {len(tasks)} 张）",
            default_path,
            "Excel 工作簿 (*.xlsx)",
        )
        if not out_file:
            return
        self.async_jobs.submit_printer_task(
            "export_ledger",
            task_fn=lambda: export_completed_tasks_xlsx(tasks, Path(out_file)),
        )

    # ------------------------------------------------------------------
    # 自定义导出规则（≤2套，≤5字）：原界面按钮同步、单/多发货簿合并导出与日志留痕
    # ------------------------------------------------------------------
    def _rebuild_workbench_export_buttons(self) -> None:
        while self._workbench_export_btn_layout.count():
            item = self._workbench_export_btn_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self.workbench_export_rule_buttons.clear()

        enabled_rules = [r for r in self.export_rules if r.enabled]
        for rule in enabled_rules:
            fields_desc = "、".join(EXPORT_FIELD_LABEL_MAP.get(f, f) for f in (rule.fields or []))
            btn = QPushButton(f"导出·{rule.name}")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"按自定义规则「{rule.name}」导出当前工作台可见面单（字段：{fields_desc}）")
            btn.clicked.connect(lambda _=False, rid=rule.id: self._on_workbench_custom_export_clicked(rid))
            self._workbench_export_btn_layout.addWidget(btn)
            self.workbench_export_rule_buttons.append(btn)

            btn.hide()
        self.btn_export_xlsx.hide()

    def _find_export_rule(self, rule_id: str) -> ExportRule | None:
        for r in self.export_rules:
            if r.id == rule_id:
                return r
        return None

    def _on_export_rules_changed(self, new_rules: list[ExportRule]) -> None:
        try:
            saved = save_export_rules(self.settings_path, new_rules)
        except ValueError as exc:
            self.toast.warning(str(exc))
            return
        self.export_rules = saved
        self._rebuild_workbench_export_buttons()
        self.page_ledger.set_export_rules(self.export_rules)
        self.page_settings.set_export_rules(self.export_rules)

        if saved:
            parts = []
            for r in saved:
                flabels = "、".join(EXPORT_FIELD_LABEL_MAP.get(f, f) for f in r.fields)
                st_tag = "启用" if r.enabled else "停用"
                parts.append(f"「{r.name}」({st_tag}: {flabels})")
            summary = f"更新自定义导出规则（共 {len(saved)} 套）：" + "；".join(parts)
        else:
            summary = "已清空自定义导出规则配置（当前 0 套）"

        self.history_db.add_operation_log(
            "export_rule",
            item_count=len(saved),
            status="ok",
            summary=summary,
            meta={"rules": [r.to_dict() for r in saved]},
        )
        self.page_settings.refresh_operation_logs()
        self.toast.success(f"导出规则已保存并同步至工作台与打印台账（{len(saved)} 套）")

    def _on_workbench_custom_export_clicked(self, rule_id: str) -> None:
        rule = self._find_export_rule(rule_id)
        if rule is None:
            return
        self.flush_pending_search()
        vis = self.proxy_model.visible_records()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if not self._allow_queue_export(vis):
            return
        default_path = str(self.get_exports_dir() / f"{rule.name}_{ts}.xlsx")
        out_file, _ = QFileDialog.getSaveFileName(
            self,
            f"按规则「{rule.name}」导出工作台面单（共 {len(vis)} 单）",
            default_path,
            "Excel 工作簿 (*.xlsx)",
        )
        if out_file:
            self.export_workbench_with_rule(rule, Path(out_file))

    def export_workbench_with_rule(self, rule: ExportRule, output_path: Path) -> dict[str, Any]:
        """按自定义导出规则导出当前工作台筛选屏序面单并记入操作日志。"""
        self.flush_pending_search()
        vis = self.proxy_model.visible_records()
        res = export_by_custom_rule_xlsx(vis, rule, output_path, source_label="面单工作台")
        fields_desc = "、".join(EXPORT_FIELD_LABEL_MAP.get(f, f) for f in rule.fields)
        self.history_db.add_operation_log(
            "export_data",
            item_count=int(res.get("total_orders") or 0),
            status="ok",
            summary=f"工作台按规则「{rule.name}」导出 {res['total_orders']} 单（{res['total_rows']} 行，字段：{fields_desc}）",
            meta={
                "source": "workbench",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "total_orders": res["total_orders"],
                "total_rows": res["total_rows"],
            },
        )
        self.page_settings.refresh_operation_logs()
        self.toast.success(f"已按「{rule.name}」导出 {res['total_orders']} 单 → {Path(output_path).name}")
        self._set_ready_status_text(f"就绪 · 已按「{rule.name}」导出 {res['total_orders']} 单")
        return res

    def _on_export_shipping_books_with_rule(self, rule_id: str, book_keys: list) -> None:
        rule = self._find_export_rule(rule_id)
        if rule is None:
            return
        norm_keys = [(str(k[0]), str(k[1])) for k in book_keys if isinstance(k, (tuple, list)) and len(k) == 2]
        if not norm_keys:
            return
        tasks = self.history_db.get_tasks_for_shipping_books(norm_keys)
        if not tasks:
            self.toast.warning("所选发货簿中没有可导出的面单数据")
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_tag = f"合并{len(norm_keys)}批" if len(norm_keys) > 1 else "单批"
        default_path = str(self.get_exports_dir() / f"{rule.name}_{batch_tag}_{ts}.xlsx")
        out_file, _ = QFileDialog.getSaveFileName(
            self,
            f"按规则「{rule.name}」导出（{len(norm_keys)} 个发货簿 · 共 {len(tasks)} 单）",
            default_path,
            "Excel 工作簿 (*.xlsx)",
        )
        if out_file:
            self.export_shipping_books_with_rule(rule, norm_keys, Path(out_file))

    def export_shipping_books_with_rule(
        self,
        rule: ExportRule,
        book_keys: Sequence[tuple[str, str]],
        output_path: Path,
    ) -> dict[str, Any]:
        """按自定义导出规则合并导出 1 个或多个发货簿时间节点到同一张 .xlsx 表格并记入操作日志。"""
        tasks = self.history_db.get_tasks_for_shipping_books(book_keys)
        res = export_by_custom_rule_xlsx(
            tasks,
            rule,
            output_path,
            source_label="打印台账发货簿",
            batch_count=len(book_keys),
        )
        batch_desc = f"合并 {len(book_keys)} 个发货簿时间节点" if len(book_keys) > 1 else f"发货簿 {book_keys[0][0] if book_keys else ''}"
        fields_desc = "、".join(EXPORT_FIELD_LABEL_MAP.get(f, f) for f in rule.fields)
        self.history_db.add_operation_log(
            "export_data",
            item_count=int(res.get("total_orders") or 0),
            batch_id=str(book_keys[0][1]) if len(book_keys) == 1 else "",
            status="ok",
            summary=f"打印台账按规则「{rule.name}」导出（{batch_desc}，共 {res['total_orders']} 单 / {res['total_rows']} 行，字段：{fields_desc}）",
            meta={
                "source": "print_ledger",
                "rule_id": rule.id,
                "rule_name": rule.name,
                "batch_count": len(book_keys),
                "total_orders": res["total_orders"],
                "total_rows": res["total_rows"],
            },
        )
        self.page_settings.refresh_operation_logs()
        self.toast.success(
            f"已按「{rule.name}」导出 {len(book_keys)} 个发货簿共 {res['total_orders']} 单 → {Path(output_path).name}"
        )
        self._set_ready_status_text(
            f"就绪 · 已按「{rule.name}」合并导出 {len(book_keys)} 个发货簿（{res['total_orders']} 单）"
        )
        return res

    def _on_export_ledger_clicked(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_path = str(self.get_exports_dir() / f"顺单批次对账台账_{ts}.xlsx")
        out_file, _ = QFileDialog.getSaveFileName(
            self,
            "导出批次对账台账 Excel",
            default_path,
            "Excel 工作簿 (*.xlsx)",
        )
        if not out_file:
            return
        batches = self.history_db.list_print_batches(limit=-1)
        attempts = self.history_db.list_print_attempts(limit=-1)
        tn_map = {ensure_record_page_id(r): r.tracking_no for r in self.records}
        car_map = {ensure_record_page_id(r): r.carrier for r in self.records}
        self.async_jobs.submit_printer_task(
            "export_ledger",
            task_fn=lambda: export_print_ledger_xlsx(
                batches,
                attempts,
                Path(out_file),
                page_tracking_map=tn_map,
                page_carrier_map=car_map,
            ),
        )

    def export_sorted_xps_to(
        self,
        output_path: Path,
        *,
        print_settings: PrinterPrintSettings | None = None,
        apply_geometry: bool = False,
    ) -> int:
        selected = [r for r in self.get_selected_printable_records(visible_only=True) if (r.source_format or "XPS").upper() == "XPS"]
        if not selected:
            return 0
        from ..label_output import output_spec
        specs = [output_spec(self.history_db,r) for r in selected]
        build_reordered_xps_file(
            specs,
            output_path,
            print_settings=print_settings,
            apply_geometry=apply_geometry,
        )
        return len(specs)

    def _on_import_erp_clicked(self) -> None:
        fpath, _ = QFileDialog.getOpenFileName(
            self,
            "选择 ERP 订单表（CSV / Excel）",
            str(self.dirs["base"]),
            "表格文件 (*.xlsx *.xlsm *.csv);;所有文件 (*.*)",
        )
        if fpath:
            self.import_erp_file(Path(fpath), interactive=True)

    def import_erp_file(self, path: Path, *, interactive: bool = True) -> tuple[int, int]:
        headers, rows = read_tabular_file(path)
        if not headers:
            if interactive:
                self.toast.warning("ERP 文件为空或未读取到表头")
            return 0, 0
        mapping = guess_column_mapping(headers)
        if interactive:
            dlg = ErpImportDialog(path.name, headers, rows[:5], mapping, parent=self)
            if dlg.exec() != ErpImportDialog.DialogCode.Accepted:
                return 0, 0
            mapping = dlg.get_mapping()
            if not mapping.tracking_col:
                self.toast.warning("未指定运单号列，已取消合并")
                return 0, 0

        from copy import deepcopy
        candidates = deepcopy(self.records)
        matched, indexed = merge_erp_into_records(candidates, rows, mapping)
        changes = [r for r, old in zip(candidates, self.records) if r != old]
        if changes:
            with self.history_db.batch_transaction() as con:
                for rec in changes:
                    if con.execute("SELECT 1 FROM dispatch_lock WHERE page_id=?", (rec.page_id,)).fetchone():
                        raise ValueError("ERP 涉及已确认批次，已取消本次更新")
                    row = self.history_db.get_page(rec.page_id)
                    if (not row or not row["is_active"] or row["batch_state"] != "pending"
                            or row["manual_overrides_json"] not in ("{}", "", "null")
                            or not self.history_db._document_fields(row)
                            or con.execute("SELECT 1 FROM completed_tasks WHERE page_id=?",(rec.page_id,)).fetchone()):
                        raise ValueError("面单状态已改变，请刷新后重试")
                    self.history_db.upsert_page(rec, sort_order=row["sort_order"], is_active=True)
                    rec._committed_field_version = self.history_db.get_page(rec.page_id)["field_version"]
            for rec in changes:
                self.table_model.update_record_in_place(rec)
            self._refresh_current_drawer()
        if interactive:
            self.toast.success(f"ERP 合并完成：命中 {matched} 张面单（表内 {indexed} 个单号）")
        return matched, indexed

    def _on_export_sample_pack_clicked(self) -> None:
        targets = [r for r in self.records if r.needs_review or r.is_duplicate]
        if not targets:
            pid = self.table_view.current_page_id()
            rec = self.table_model.get_record(pid) if pid else None
            if rec is not None:
                targets = [rec]
        if not targets:
            self.toast.info("当前没有待核/疑难面单或选中页可供打包")
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_zip, _ = QFileDialog.getSaveFileName(
            self,
            f"导出疑难样本包（{len(targets)} 页）· 含面单原文，请勿公开",
            str(self.get_exports_dir() / f"疑难样本包_{ts}.zip"),
            "ZIP 压缩包 (*.zip)",
        )
        if not out_zip:
            return
        try:
            zip_p, cnt = export_sample_package(targets, Path(out_zip))
            self.toast.success(f"已导出 {cnt} 页疑难样本至 {zip_p.name}")
        except Exception as exc:  # noqa: BLE001
            self.toast.error(f"导出样本包失败：{exc}")

    def _on_context_export_sample(self, page_id: str) -> None:
        rec = self.table_model.get_record(page_id)
        if rec is None:
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_zip, _ = QFileDialog.getSaveFileName(
            self,
            "导出单页疑难样本包 · 含面单原文，请勿公开",
            str(self.get_exports_dir() / f"单页样本_{ts}.zip"),
            "ZIP 压缩包 (*.zip)",
        )
        if not out_zip:
            return
        try:
            zip_p, cnt = export_sample_package([rec], Path(out_zip))
            self.toast.success(f"已导出 {cnt} 页样本至 {zip_p.name}")
        except Exception as exc:  # noqa: BLE001
            self.toast.error(f"导出失败：{exc}")

    def _show_more_queue_menu(self) -> None:
        self.flush_pending_search()
        menu = QMenu(self)
        from .update_dialog import open_updates
        menu.addAction("检查更新", lambda: open_updates(self))
        menu.addSeparator()
        if self.priority_button.isHidden():
            from .priority import add_actions
            add_actions(self, menu.addMenu("单号表排序"))
        if self.btn_proof.isHidden():
            menu.addAction(self.btn_proof.text(),self.btn_proof.click)
        menu.addAction("装箱分单", self.btn_dispatch.click)
        ordering=menu.addMenu("按规则排整台")
        total=len(self.records)
        stamp=[r.page_id for r in self.records]
        ordering.addAction(f"整台 {total} 张 · 含筛选隐藏页 · 同时设为默认规则").setEnabled(False)
        def choose(index):
            if (stamp!=[r.page_id for r in self.records] or self.table_model.mutations_paused
                    or self.side.print_flow.busy()):
                self.toast.warning("队列已变或正在打印，请重新选择排序规则")
                return
            self._on_quick_sort_activated(index)
        for i in range(self.cb_rules.count()):
            option=ordering.addAction(self.cb_rules.itemText(i),lambda checked=False,index=i:choose(index))
            option.setCheckable(True)
            option.setChecked(i==self.cb_rules.currentIndex())
        ordering.addSeparator()
        grouping=ordering.addAction("按快递分组",self.btn_group_carrier.click)
        grouping.setCheckable(True)
        grouping.setChecked(self.btn_group_carrier.isChecked())
        menu.addAction("导入 ERP 补商品 / SKU…",self._on_import_erp_clicked)
        menu.addSeparator()
        from .reader import checked
        ids=checked(self)
        hidden=sum(r.selected for r in self.records)-len(ids)
        read=menu.addAction(f"AI 读写 · 读取勾选（{len(ids)} 张）")
        read.setEnabled(bool(ids) and not self.reader.job)
        if hidden:
            menu.addAction(f"筛选隐藏 {hidden} 张 · 不参与阅读").setEnabled(False)
        def run():
            if ids==checked(self):self.reader.start(ids)
            else:self.reader.note("筛选或勾选已变，请重新打开更多")
        read.triggered.connect(run)
        quick=menu.addAction(f"整批快读 · 按需识图（{len(ids)} 张）")
        quick.setEnabled(read.isEnabled())
        quick.setStatusTip("先核本机，已授权时仅对能安全分离的疑难商品行合并识图，最多一次请求")
        quick.triggered.connect(lambda:self.reader.quick(ids) if ids==checked(self)
                                else self.reader.note("筛选或勾选已变，请重新打开更多"))
        lines=menu.addMenu("三行读取与副本")
        for label,fill in [("三行读取",False),("三行读取并补空商品",True)]:
            mode=lines.addAction(f"{label}（勾选 {len(ids)} 张）")
            mode.setEnabled(bool(ids) and not self.reader.job)
            mode.triggered.connect(lambda _,fill=fill:self.reader.three(ids,fill) if ids==checked(self)
                            else self.reader.note("筛选或勾选已变化，请重开菜单"))
        lines.addAction("查看结果与加密副本…",self.reader.report)
        menu.addSeparator()
        menu.addAction(self.btn_recognition.text(),self.open_recognition)
        export=menu.addMenu("导出")
        for btn in self.workbench_export_rule_buttons:
            export.addAction(btn.text(),btn.click)
        export.addAction("可见明细 Excel…",self.btn_export_xlsx.click)
        export.addAction("已选排序 XPS…",self._on_export_sorted_xps_clicked)
        export.addAction("待核样本包…",self._on_export_sample_pack_clicked)
        menu.addSeparator()
        if self._latest_batch_id and runtime.formal():
            menu.addAction("最近批次错打处理…",self.btn_recent_misprint.click)
        cleanup=menu.addMenu("队列维护")
        if self.mutations.isHidden():
            for btn in (self.btn_remove,self.btn_keep,self.btn_undo):
                if not btn.isHidden():
                    cleanup.addAction(btn.text(),btn.click).setEnabled(btn.isEnabled())
        cleanup.addAction("清空当前工作台队列…", self._on_clear_all_confirmed)
        anchor=self.btn_more.rect().bottomRight()
        anchor.setX(anchor.x()-menu.sizeHint().width()+1)
        menu.exec(self.btn_more.mapToGlobal(anchor))
        menu.deleteLater()

    def _on_export_sorted_xps_clicked(self) -> None:
        if not self._allow_queue_export(self.get_selected_printable_records()):
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_p, _ = QFileDialog.getSaveFileName(
            self,
            "导出排序后 XPS",
            str(self.get_exports_dir() / f"顺单聚合_{ts}.xps"),
            "XPS 文档 (*.xps)",
        )
        if not out_p:
            return
        cnt = self.export_sorted_xps_to(Path(out_p))
        if cnt:
            self.toast.success(f"已导出 {cnt} 页排序 XPS")
        else:
            self.toast.warning("没有可导出的可见已选 XPS 面单")

    def _on_clear_all_confirmed(self) -> None:
        if not self.records:
            return
        self.flush_pending_search()
        expected=[r.page_id for r in self.records]
        hidden=len(expected)-len(self.proxy_model.visible_records())
        ans = QMessageBox.question(
            self,
            "清空当前工作台队列",
            f"全台共 {len(expected)} 张，含筛选隐藏的 {hidden} 张。移出可清理的面单？待核回执和锁定页保留。\n"
            "（历史打印记录与原件文件不会删除，未打印文件清空后可重新导入。）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._on_clear_all(expected)
            self.toast.info(self.lbl_status_left.text())

    # ------------------------------------------------------------------
    # 打印台账与设置页联动
    # ------------------------------------------------------------------
    def _sync_ledger_page(self) -> None:
        tn_map = {ensure_record_page_id(r): r.tracking_no for r in self.records}
        car_map = {ensure_record_page_id(r): r.carrier for r in self.records}
        self.page_ledger.update_page_lookup_maps(tn_map, car_map)
        self.page_ledger.refresh()
        if hasattr(self, 'book') and self.page_stack.currentIndex()==2:
            self.book.refresh()

    def _on_confirm_batch_printed(self, batch_id: str) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        try:
            batch=self.history_db.get_print_batch(batch_id)
            if batch and batch["status"]=="unknown":
                return self.open_unknown_recovery_dialog()
            if batch and batch["status"] in ("partial_failed","failed","reverted"):
                return self.toast.warning("该批包含未成功或撤回页，请按原记录逐页核实。")
            checked=self.history_db.reconcile_batch(batch_id, "confirmed")
            if checked["status"]!="confirmed":
                return self.toast.warning("尚未完成提交核验，请先查出纸结果")
        except Exception as exc:  # noqa: BLE001
            self.toast.error(f"确认出纸失败：{exc}")
            return
        for rec in self.records:
            if rec.last_batch_id == batch_id:
                rec.batch_state = BATCH_STATE_CONFIRMED
                rec.print_status = "已确认出纸"
                rec.selected = False
                self.table_model.update_record_in_place(rec)
        self.finish_book(batch_id)
        self._sync_ledger_page()
        self._update_counters_and_badges()
        self._refresh_current_drawer()
        self.toast.success(f"批次 {batch_id} 已确认出纸")

    def _on_workbench_printer_changed(self, printer_name: str) -> None:
        self.cb_printer.setToolTip((printer_name or "").strip())
        if self._syncing_printers:
            return
        self._syncing_printers = True
        try:
            idx = self.page_settings.cb_printer.findText(printer_name)
            if idx >= 0:
                self.page_settings.cb_printer.setCurrentIndex(idx)
            self._sync_settings_printer_form()
        finally:
            self._syncing_printers = False

    def _on_settings_printer_changed(self, printer_name: str) -> None:
        if self._syncing_printers:
            return
        self._syncing_printers = True
        try:
            idx = self.cb_printer.findText(printer_name)
            if idx >= 0:
                self.cb_printer.setCurrentIndex(idx)
            self._sync_settings_printer_form()
        finally:
            self._syncing_printers = False

    def _sync_settings_printer_form(self) -> None:
        pname = self.page_settings.cb_printer.currentText().strip() or self.cb_printer.currentText().strip()
        cfg = self.print_settings_store.get(pname)
        self.page_settings.load_printer_settings(cfg, ocr_enabled=self.print_settings_store.ocr_enabled)

    def _on_save_printer_settings(self, printer_name: str, cfg: PrinterPrintSettings, ocr_enabled: bool) -> None:
        self.side.print_flow.invalidate()
        QTimer.singleShot(0,self._update_counters_and_badges)
        self.print_settings_store.ocr_enabled = bool(ocr_enabled)
        if ocr_enabled:
            self.legacy_quantities.wake()
            self.book.wake()
        else:
            self.arrival_ai.cancel()
            self.side.ai.stop_pending()
            if self.book.scan_stop:
                self.book.set_pause(True)
        if printer_name:
            self.print_settings_store.set(printer_name, cfg)
        else:
            self.print_settings_store.save()
        self.toast.success(f"已保存打印参数（{printer_name or '全局'}）")

    def _on_print_calibration_from_settings(self, printer_name: str, cfg: PrinterPrintSettings) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        self.print_calibration_page(printer_name, cfg, silent=False)

    def _on_preferences_changed(self, prefs: dict[str, Any]) -> None:
        prev_allow_py = bool(self._prefs.get("allow_python_plugins", False))
        self._prefs.update(prefs)
        if not runtime.formal() or runtime.root():
            self._prefs.update(allow_python_plugins=False, auto_cleanup_enabled=False)
        self._save_ui_prefs()
        self.toast.overlay.motion_enabled = not self._prefs["reduce_motion"]
        if self._prefs["reduce_motion"]:
            self._drawer_enter.stop()
            self._drawer_effect.setEnabled(False)
        self.detail_drawer.set_privacy_redacted(bool(self._prefs.get("privacy_redacted", True)))
        if bool(self._prefs.get("allow_python_plugins", False)) != prev_allow_py:
            self.reload_external_rules(show_errors=True)
        self.toast.info("系统偏好已保存")

    def _on_check_printer_status_clicked(self, printer_name: str) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        pname = (printer_name or "").strip()
        if not pname:
            self.toast.warning("请先选择一台目标热敏打印机")
            return
        inspect_fn = _compat_symbol("inspect_physical_printer_status", inspect_physical_printer_status)
        self.page_settings.set_printer_health_text(f"正在检测「{pname}」实时状态…", ok=True)
        self.async_jobs.submit_printer_task(
            "check_physical_printer",
            task_fn=lambda: inspect_fn(pname),
        )

    def _on_probe_ocr_clicked(self) -> None:
        self.page_settings.lbl_ocr_status.setText("正在检测本地 OCR 增强包与引擎状态…")
        self.async_jobs.submit_printer_task(
            "probe_ocr",
            task_fn=probe_ocr_engine,
        )

    def _on_autostart_toggled(self, enabled: bool) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        ok, msg = set_autostart_enabled(bool(enabled), minimized=True)
        if ok:
            self.toast.success("已开启开机自启动并最小化到托盘" if enabled else "已关闭开机自启动")
        else:
            self.page_settings.set_autostart_checked(not enabled)
            self.toast.error(msg)

    def _run_auto_cleanup_if_enabled(self) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        if not self._prefs.get("auto_cleanup_enabled", False):
            return
        days = max(1, int(self._prefs.get("auto_cleanup_days", 14) or 14))
        self.async_jobs.submit_printer_task(
            "auto_cleanup",
            task_fn=lambda: self.history_db.cleanup_completed_tasks_and_originals(
                self.dirs["inbox"], days, dry_run=False
            ),
        )

    def _on_cleanup_originals_clicked(self, retention_days: int) -> None:
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        days = max(1, int(retention_days or 14))
        preview = self.history_db.cleanup_completed_tasks_and_originals(
            self.dirs["inbox"], days, dry_run=True
        )
        task_cnt = int(preview["expired_task_count"])
        file_cnt = int(preview["candidate_file_count"])
        freed_mb = int(preview["freed_bytes"]) / (1024 * 1024)
        if task_cnt <= 0 and file_cnt <= 0:
            QMessageBox.information(
                self,
                "无需清理",
                f"未发现超过 {days} 天的超期已完成任务记录或可安全清理的原件文件。\n"
                f"（所有待打工作台中的活跃/未完成/已打印暂留/待核面单及其原件均受到严格保护，绝不会被删除。）",
            )
            return

        dlg = CleanupConfirmDialog(
            title=f"确认按规则清理超期已完成任务（超过 {days} 天）",
            summary_lines=[
                f"• 超期已完成任务面单记录：{task_cnt} 条",
                f"• 不再被工作台引用的归档原件：{file_cnt} 个（预计释放 {freed_mb:.2f} MB）",
            ],
            warning_text="清理绝不触碰待打工作台中的活跃/未完成/待核面单，清理结果将记入操作日志。",
            confirm_button_text="确认清理",
            parent=self,
        )
        if dlg.exec() != CleanupConfirmDialog.DialogCode.Accepted:
            return

        res = self.history_db.cleanup_completed_tasks_and_originals(
            self.dirs["inbox"], days, dry_run=False
        )
        del_tasks = int(res["deleted_task_count"])
        del_files = int(res["deleted_file_count"])
        real_mb = int(res["freed_bytes"]) / (1024 * 1024)
        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._update_counters_and_badges()
        if res["errors"]:
            self.toast.warning(
                f"已清理 {del_tasks} 条已完成面单与 {del_files} 个原件（释放 {real_mb:.2f} MB），{len(res['errors'])} 个文件被占用跳过"
            )
        else:
            self.toast.success(f"清理完成：删除 {del_tasks} 条超期已完成面单与 {del_files} 个关联原件，释放 {real_mb:.2f} MB")
        self._set_ready_status_text(f"就绪 · 已按规则清理 {del_tasks} 条已完成任务与 {del_files} 个原件")

    def _on_cleanup_all_history_clicked(self) -> None:
        """确认清理之前的全部历史记录（必须输入「确认」二次确认；严格保护活跃工作台待打面单）。"""
        if not runtime.formal():
            self.lbl_status_left.setText("安全试用 · 已拦截业务操作，可预览或导出")
            return
        preview = self.history_db.cleanup_all_history_records(
            self.dirs["inbox"], log_path=self.log_path, dry_run=True
        )
        total_rec = int(preview["total_record_count"])
        file_cnt = int(preview["candidate_file_count"])
        freed_mb = int(preview["freed_bytes"]) / (1024 * 1024)
        if total_rec <= 0 and file_cnt <= 0:
            QMessageBox.information(
                self,
                "无需清理",
                "当前没有可清理的历史记录（已完成台账、历史批次、操作日志、查重历史与归档原件均为空）。\n"
                "（待打工作台中的活跃面单受到保护，不会被此操作删除。）",
            )
            return

        dlg = CleanupConfirmDialog(
            title="确认清理全部历史记录",
            summary_lines=[
                f"• 已完成任务（打印台账）记录：{int(preview['completed_task_count'])} 条",
                f"• 历史打印批次与明细：{int(preview['batch_count'])} 个批次 / {int(preview['attempt_count'])} 条明细",
                f"• 历史操作日志：{int(preview['operation_log_count'])} 条",
                f"• 历史已打查重记录：{int(preview['history_count'])} 条",
                f"• 不再被待打工作台引用的归档原件：{file_cnt} 个（预计释放 {freed_mb:.2f} MB）",
            ],
            warning_text="此操作将彻底清空之前的所有历史记录且不可撤销；待打工作台中的当前活跃面单及其原件将完整保留。",
            confirm_button_text="确认清理全部历史",
            parent=self,
        )
        if dlg.exec() != CleanupConfirmDialog.DialogCode.Accepted:
            return

        res = self.history_db.cleanup_all_history_records(
            self.dirs["inbox"], log_path=self.log_path, dry_run=False
        )
        self._latest_batch_id = ""
        del_tasks = int(res["completed_task_count"])
        del_batches = int(res["batch_count"])
        del_logs = int(res["operation_log_count"])
        del_files = int(res["deleted_file_count"])
        real_mb = int(res["freed_bytes"]) / (1024 * 1024)
        self._sync_ledger_page()
        self.page_settings.refresh_operation_logs()
        self._update_counters_and_badges()
        if res["errors"]:
            self.toast.warning(
                f"已清理全部历史记录（台账 {del_tasks} 条、批次 {del_batches} 条、日志 {del_logs} 条、原件 {del_files} 个，释放 {real_mb:.2f} MB），{len(res['errors'])} 个文件被占用跳过"
            )
        else:
            self.toast.success(
                f"已清理全部历史记录：台账 {del_tasks} 条、批次 {del_batches} 条、日志 {del_logs} 条、原件 {del_files} 个（释放 {real_mb:.2f} MB）"
            )
        self._set_ready_status_text(
            f"就绪 · 已清理全部历史记录（台账 {del_tasks} / 批次 {del_batches} / 日志 {del_logs} / 原件 {del_files}）"
        )

    # ------------------------------------------------------------------
    # 状态计数、导航徽标与持久化排序位
    # ------------------------------------------------------------------
    def _persist_sort_orders(self, ordered_ids: list[str]) -> None:
        if ordered_ids:
            try:
                locked=self.shipping.print_order(self.records)
                actual=[r.page_id for r in locked]
                if actual!=ordered_ids:
                    self.table_model.reorder_records(locked,emit_order=False)
                    self.toast.warning("装箱批次已锁序，已按锁定顺序显示")
                    ordered_ids=actual
                self.history_db.update_page_sort_orders(ordered_ids)
            except Exception:
                pass

    def _detail_done(self,jid,kind,result):
        if jid==self._detail_job:
            self._detail_job=""
            self.refresh_links(result)

    def refresh_links(self,ids):
        if not ids: return
        model=self.table_model
        if model.mutations_paused:
            self._detail_pending.update(ids)
            if not getattr(self,"_detail_timer",None):
                self._detail_timer=QTimer(self,singleShot=True)
                self._detail_timer.timeout.connect(self._flush_details)
            self._detail_timer.start(150)
            return
        rows=self.history_db.load_active_pages()
        current={r.page_id:r for r in rows}
        focus=self.table_view.current_page_id()
        source=self.side.pid
        target=next((r.page_id for r in rows if r.page_id in ids and r.detail.get("pages")),None)
        model.remove_pages(set(ids)-current.keys(),emit_order=False)
        restored=[]
        for r in rows:
            if r.page_id not in ids: continue
            prev=model.get_record(r.page_id)
            if prev:
                r.selected=prev.selected and not r.needs_review and r.batch_state=="pending"
                model.update_record_in_place(r)
            else:
                r.selected=False
                restored.append(r)
        if restored:
            model.append_records(restored)
            rank={r.page_id:i for i,r in enumerate(rows)}
            model.reorder_records(sorted(self.records,key=lambda r:rank.get(r.page_id,len(rank))),emit_order=False)
        self._sync_active_hashes()
        self.side.print_flow.invalidate()
        if focus in ids and (focus in current or target):
            self.table_view.select_page_id(focus if focus in current else target,scroll=False)
        if source in ids and not self.side.isHidden():
            if source in current or target:
                self.side.original(source if source in current else target)
            else:
                self.side.dismiss()
        self._refresh_dispatch()
        self._refresh_current_drawer()
        if target:
            self.lbl_status_left.setText("同号详单已合并 · 点击运单号可查看、单打或拆分")

    def _flush_details(self):
        pending,self._detail_pending=self._detail_pending,set()
        self.refresh_links(pending)

    def _on_pending_mutations_flushed(self, appended: int, updated: int) -> None:
        self._flush_details()
        parts = []
        if appended:
            parts.append(f"合入 {appended} 张新单")
        if updated:
            parts.append(f"更新 {updated} 张识别结果")
        if parts:
            self.toast.info("后台变更已平滑合入：" + "、".join(parts))

    def _on_model_changed(self) -> None:
        if self.on_home():
            self.home.schedule()
            return
        self._update_counters_and_badges()
        self._refresh_current_drawer()

    def _refresh_current_drawer(self) -> None:
        pid = self.table_view.current_page_id()
        rec = self.table_model.get_record(pid) if pid else None
        self.detail_drawer.set_record(rec, keep_preview_state=True)

    def _update_counters_and_badges(self) -> None:
        if self.on_home():
            return
        recs = self.records
        total = len(recs)
        safe_cnt = sum(is_record_safe_printable(r) for r in recs)
        review_cnt = sum(1 for r in recs if r.needs_review and r.batch_state=="pending" and not getattr(r,"_trial",""))
        dup_cnt = sum(1 for r in recs if r.is_duplicate or r.duplicate_kind != DUPLICATE_KIND_NONE)
        unk_cnt = sum(1 for r in recs if r.batch_state == BATCH_STATE_UNKNOWN)

        self.badge_total.setText(str(total))
        self.badge_safe.setText(str(safe_cnt))
        self.badge_review.setText(str(review_cnt))
        goods_count = sum(bool(r.goods_review) for r in recs)
        self.badge_goods.setText(str(goods_count))
        self.badge_safe.setToolTip("只统计打印条件，商品和发货批次须另行核对。")
        self._status_pills["goods"].setText("商品未齐")
        self.badge_dup.setText(str(dup_cnt))

        self._status_pills["unknown"].setVisible(unk_cnt > 0 or bool(self.pending_unknown_batches))
        self._status_pills["failed"].setVisible(any(r.batch_state == BATCH_STATE_FAILED for r in recs))

        # 仅当存在重复或 unknown 时显示紧凑告警胶囊（窄屏 <1180px 自动切换紧凑文案防截断）
        alerts_full: list[str] = []
        alerts_compact: list[str] = []
        unk_total = max(unk_cnt, len(self.pending_unknown_batches))
        if unk_total > 0:
            alerts_full.append(f"中断未知 {unk_total} 项待核对")
            alerts_compact.append(f"未知 {unk_total}")
        waiting=sum(1 for r in recs if (r.is_duplicate or r.duplicate_kind!=DUPLICATE_KIND_NONE)
                    and r.batch_state=="pending" and not getattr(r,"_trial",""))
        self.badge_dup.setToolTip(f"重复记录 {dup_cnt} 张，其中未处理 {waiting} 张")
        if waiting:
            alerts_full.append(f"处理 {waiting} 张重复面单")
            alerts_compact.append(f"待处理重复 {waiting}")
        if alerts_full:
            self._alert_full_text = " · ".join(alerts_full)
            self._alert_compact_text = " · ".join(alerts_compact)
            self.alert_banner.setToolTip(self._alert_full_text)
            self.lbl_alert.setText(self._alert_compact_text if self.width() < 1180 else self._alert_full_text)
            self.alert_banner.show()
        else:
            self._alert_full_text = ""
            self._alert_compact_text = ""
            self.alert_banner.setToolTip("")
            self.lbl_alert.setText("")
            self.alert_banner.hide()

        unk_batches = len(self.pending_unknown_batches)
        self.nav_btn_settings.setToolTip(f"设备与设置 (Alt+6) {'待核实批次 ' + str(unk_batches) if unk_batches else ''}".strip())

        # 最近批次错打处理快捷入口
        if not self._latest_batch_id:
            latest = self.history_db.get_latest_printable_batch(exclude_reverted=True)
            if latest:
                self._latest_batch_id = str(latest.get("batch_id") or "")
        if hasattr(self, "btn_recent_misprint"):
            has_recent = bool(self._latest_batch_id)
            self.btn_recent_misprint.hide()
            if has_recent:
                self.btn_recent_misprint.setToolTip(
                    f"最近打印批次 {self._latest_batch_id} 错打处理（「这次打印不算」回退 / 换机打字确认重打）"
                )

        # 同步表头三态全选复选框与底部右侧已选计数
        self.table_view.sync_header_check_state()
        vis_recs = self.proxy_model.visible_records()
        vis_total = len(vis_recs)
        vis_checked = sum(1 for r in vis_recs if r.selected)
        self.table_view.set_empty_message(
            ("当前筛选没有结果", "清除搜索词或切换为全部状态。") if total else
            ("队列为空", "导入面单，或在打单软件中选择聚合单打印助手。" if runtime.formal() else "点上方「试用 9 张」开始演练。"),
        )

        from ..desk_queue import removed
        selected,hidden_sel=self.proxy_model.selection(vis_recs)
        n=len(selected)
        safe=sum(is_record_safe_printable(r) for r in selected)
        dup=sum(bool(r.is_duplicate or r.duplicate_kind!=DUPLICATE_KIND_NONE) for r in selected)
        pending=sum(r.product_issue=="待补识别" for r in selected)
        goods=sum(bool(r.goods_review) and r.product_issue!="待补识别" for r in selected)
        flow=self.side.print_flow
        confirming=flow.snapshot is not None
        history=removed(self.history_db)
        self.demo.setVisible(not total and not runtime.formal() and not history)
        self.btn_keep.setVisible(bool(dup))
        self.btn_remove.setVisible(bool(n))
        self.btn_remove.setEnabled(bool(n) and not flow.busy())
        self.btn_undo.setVisible(bool(history))
        self.btn_undo.setEnabled(not flow.busy())
        self.btn_keep.setEnabled(not flow.busy())
        self.btn_print.setText("打印预检" if runtime.formal() else "模拟预检")
        self.btn_direct.setText("请看右栏" if confirming else f"直接打印（{n} 张）" if n else "直接打印")
        can_start=flow.available(selected)
        self.btn_print.setEnabled(can_start)
        self.btn_direct.setEnabled(can_start)
        copies=self._get_current_print_settings().copies
        self.print_title.setText(("按原件打印" if runtime.formal() else "演练 · 不出纸")+f"   {copies} 份")
        tip=f"勾选 {n} · 可首打 {safe}" if n else "勾选后按表格顺序打印"
        if hidden_sel: tip+=f" · 隐藏 {hidden_sel} 不打"
        if n-safe: tip+=f" · 需核对 {n-safe}"
        if pending: tip+=f" · 待读 {pending}"
        if goods: tip+=f" · 商品未齐 {goods}"
        if dup: tip+=f" · 重复 {dup}"
        self.print_selection.setText(tip)
        self.print_selection.setToolTip(tip)
        self.btn_print.setToolTip("Ctrl+P 核对原件、顺序和张数。"+tip)
        self.btn_direct.setToolTip(tip+"。商品缺失可按原件打印。补打、留队和批次顺序变化需另行核对。")
        self.fit_queue_controls(self.split.queue.width())
        if hasattr(self, "lbl_status_right"):
            if vis_total > 0:
                self.lbl_status_right.setText(f"已选 {vis_checked}/{vis_total} 单")
            else:
                self.lbl_status_right.setText("显示 0 单")
