"""商业级视觉系统（High-Contrast Daylight Warehouse）与全局 QSS。

严格遵循 desktop-frontend-design 规范：
- 外框与侧栏 #F3F5F8，分割线 #E2E7EF；
- 主卡片与表格纯白 #FFFFFF，仅保留水平细发丝线 #EEF2F6，选中行 #E8F1FF + 左侧 3px #2563EB 聚焦边；
- 高对比语义状态胶囊（翠绿已核验 / 钴蓝已打印与主 CTA / 中性灰待打印 / 琥珀待核与已回退 / 赤红重复失败未知）；
- 全局 Microsoft YaHei UI + 等宽数字 Consolas / Cascadia Mono。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

from ..paths import get_resource_path

# ---------------------------------------------------------------------------
# 核心色板常量
# ---------------------------------------------------------------------------
COLORS: dict[str, str] = {
    # 表面与层级
    "frame_bg": "#F3F5F8",
    "sidebar_bg": "#F3F5F8",
    "surface": "#FFFFFF",
    "surface_alt": "#F8FAFC",
    "surface_subtle": "#F1F5F9",
    "border": "#E2E7EF",
    "hairline": "#EEF2F6",
    "border_strong": "#CBD5E1",
    # 选中与悬停
    "selection_bg": "#E8F1FF",
    "selection_accent": "#2563EB",
    "hover_bg": "#F1F6FF",
    # 墨色层级
    "ink_primary": "#0F172A",
    "ink_secondary": "#475569",
    "ink_muted": "#94A3B8",
    # 主色 CTA
    "primary": "#2563EB",
    "primary_hover": "#1D4ED8",
    "primary_pressed": "#1E40AF",
    "primary_soft": "#EFF6FF",
    "primary_border": "#BFDBFE",
    # 语义主色
    "emerald": "#059669",
    "emerald_bg": "#ECFDF5",
    "emerald_border": "#A7F3D0",
    "amber": "#B45309",
    "amber_bg": "#FFFBEB",
    "amber_border": "#FDE68A",
    "crimson": "#DC2626",
    "crimson_bg": "#FEF2F2",
    "crimson_border": "#FECACA",
    "slate": "#475569",
    "slate_bg": "#F1F5F9",
    "slate_border": "#CBD5E1",
}


@dataclass(frozen=True)
class StatusPillStyle:
    key: str
    label: str
    fg: str
    bg: str
    border: str


STATUS_STYLES: dict[str, StatusPillStyle] = {
    "confirmed": StatusPillStyle("confirmed", "已打印", "#059669", "#ECFDF5", "#A7F3D0"),
    "submitted": StatusPillStyle("submitted", "已打印", "#2563EB", "#EFF6FF", "#BFDBFE"),
    "printed": StatusPillStyle("printed", "已打印", "#2563EB", "#EFF6FF", "#BFDBFE"),
    "verified": StatusPillStyle("verified", "核验完成", "#059669", "#ECFDF5", "#A7F3D0"),
    "archived": StatusPillStyle("archived", "已归档", "#059669", "#ECFDF5", "#A7F3D0"),
    "reprinted": StatusPillStyle("reprinted", "已重打", "#2563EB", "#EFF6FF", "#BFDBFE"),
    "reverted": StatusPillStyle("reverted", "已回退", "#B45309", "#FFFBEB", "#FDE68A"),
    "verify_failed": StatusPillStyle("verify_failed", "打印异常", "#DC2626", "#FEF2F2", "#FECACA"),
    "captured": StatusPillStyle("captured", "已捕捉", "#0369A1", "#F0F9FF", "#BAE6FD"),
    "cleaned": StatusPillStyle("cleaned", "已清理", "#475569", "#F1F5F9", "#CBD5E1"),
    "restored": StatusPillStyle("restored", "已移回", "#0369A1", "#F0F9FF", "#BAE6FD"),
    "pending": StatusPillStyle("pending", "待打印", "#475569", "#F1F5F9", "#CBD5E1"),
    "needs_review": StatusPillStyle("needs_review", "待核", "#B45309", "#FFFBEB", "#FDE68A"),
    "duplicate": StatusPillStyle("duplicate", "重复", "#DC2626", "#FEF2F2", "#FECACA"),
    "failed": StatusPillStyle("failed", "失败", "#DC2626", "#FEF2F2", "#FECACA"),
    "unknown": StatusPillStyle("unknown", "未知 · 待核实", "#DC2626", "#FEF2F2", "#FECACA"),
    "partial_failed": StatusPillStyle("partial_failed", "部分失败", "#B45309", "#FFFBEB", "#FDE68A"),
    "submitting": StatusPillStyle("submitting", "打印中", "#2563EB", "#EFF6FF", "#BFDBFE"),
    "multi_piece": StatusPillStyle("multi_piece", "子母件", "#0369A1", "#F0F9FF", "#BAE6FD"),
}


CARRIER_COLORS: dict[str, str] = {
    "顺丰": "#1E293B",
    "顺丰速运": "#1E293B",
    "圆通": "#6D28D9",
    "圆通速递": "#6D28D9",
    "中通": "#1D4ED8",
    "中通快递": "#1D4ED8",
    "韵达": "#B45309",
    "韵达快递": "#B45309",
    "申通": "#C2410C",
    "申通快递": "#C2410C",
    "极兔": "#BE123C",
    "极兔速递": "#BE123C",
    "京东": "#DC2626",
    "京东物流": "#DC2626",
    "邮政": "#047857",
    "邮政快递": "#047857",
    "EMS": "#047857",
    "德邦": "#0F766E",
    "德邦快递": "#0F766E",
    "菜鸟": "#0284C7",
    "菜鸟速递": "#0284C7",
    "丹鸟": "#0284C7",
    "百世": "#EA580C",
    "跨越": "#7C3AED",
    "待确认": "#92400E",
    "未知": "#92400E",
    "RAW 未解析": "#92400E",
}


def get_carrier_color(carrier: str) -> QColor:
    name = (carrier or "").strip()
    if name in CARRIER_COLORS:
        return QColor(CARRIER_COLORS[name])
    for key, hex_color in CARRIER_COLORS.items():
        if key and key in name:
            return QColor(hex_color)
    return QColor("#64748B")


def get_status_style(status_key: str) -> StatusPillStyle:
    return STATUS_STYLES.get(status_key, STATUS_STYLES["pending"])


def get_ui_font(pixel_size: int = 12, *, bold: bool = False) -> QFont:
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(pixel_size)
    font.setBold(bold)
    return font


def get_mono_font(pixel_size: int = 12, *, bold: bool = False) -> QFont:
    font = QFont("Consolas")
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(pixel_size)
    font.setBold(bold)
    return font


def _icon_qss_url(filename: str) -> str:
    """返回 QSS 可直接加载的 POSIX 路径 url("...")（兼容源码与 PyInstaller 打包）。"""
    path = get_resource_path(f"assets/icons/{filename}")
    return f'url("{path.as_posix()}")'


def build_stylesheet() -> str:
    """生成高对比日间工业工作台全局 QSS。"""
    c = COLORS
    url_check = _icon_qss_url("check_white.svg")
    url_chevron = _icon_qss_url("chevron_down.svg")
    url_spin_up = _icon_qss_url("spin_up.svg")
    url_spin_down = _icon_qss_url("spin_down.svg")
    return f"""
/* ---------- 全局基础 ---------- */
QWidget {{
    font-family: "Microsoft YaHei UI", "微软雅黑", "Segoe UI", sans-serif;
    font-size: 12px;
    color: {c["ink_primary"]};
}}

QMainWindow, QDialog {{
    background-color: {c["frame_bg"]};
}}

QToolTip {{
    background-color: #0F172A;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
}}

/* ---------- 左侧极简导航栏 ---------- */
QFrame#Sidebar {{
    background-color: {c["sidebar_bg"]};
    border-right: 1px solid {c["border"]};
}}

QPushButton[nav="true"] {{
    background-color: transparent;
    color: {c["ink_secondary"]};
    border: none;
    border-radius: 8px;
    text-align: left;
    padding: 9px 12px;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton[nav="true"]:hover {{
    background-color: #E7ECF3;
    color: {c["ink_primary"]};
}}

QPushButton[nav="true"][active="true"] {{
    background-color: {c["primary_soft"]};
    color: {c["primary"]};
    font-weight: 600;
    border: 1px solid {c["primary_border"]};
}}

/* ---------- 卡片容器 ---------- */
QFrame[card="true"] {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
}}

QFrame#HeartbeatCard {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
}}

QFrame#HeartbeatCard:hover {{
    border-color: {c["primary_border"]};
    background-color: #FAFBFD;
}}

QFrame#DetailDrawer {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
}}

/* ---------- 标题与次级文字 ---------- */
QLabel[role="view-title"] {{
    font-size: 16px;
    font-weight: 700;
    color: {c["ink_primary"]};
}}

QLabel[role="section-title"] {{
    font-size: 13px;
    font-weight: 600;
    color: {c["ink_primary"]};
}}

QLabel[role="muted"] {{
    font-size: 11px;
    color: {c["ink_muted"]};
}}

QLabel[role="secondary"] {{
    font-size: 12px;
    color: {c["ink_secondary"]};
}}

QLabel[mono="true"] {{
    font-family: "Cascadia Mono", "Consolas", monospace;
}}

/* ---------- 按钮层级 ---------- */
QPushButton {{
    background-color: {c["surface"]};
    color: {c["ink_primary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 4px 10px;
    font-weight: 500;
    min-height: 18px;
}}

QPushButton#MoreBtn {{
    padding: 0px;
    font-weight: 700;
}}

QPushButton:hover {{
    background-color: {c["surface_alt"]};
    border-color: #94A3B8;
}}

QPushButton:pressed {{
    background-color: {c["surface_subtle"]};
}}

QPushButton:disabled {{
    background-color: {c["surface_subtle"]};
    color: {c["ink_muted"]};
    border-color: {c["border"]};
}}

QPushButton[variant="primary"] {{
    background-color: {c["primary"]};
    color: #FFFFFF;
    border: 1px solid {c["primary"]};
    font-weight: 600;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {c["primary_hover"]};
    border-color: {c["primary_hover"]};
}}

QPushButton[variant="primary"]:pressed {{
    background-color: {c["primary_pressed"]};
}}

QPushButton[variant="primary"]:disabled {{
    background-color: #93C5FD;
    border-color: #93C5FD;
    color: #FFFFFF;
}}

QPushButton[variant="danger"] {{
    background-color: {c["crimson"]};
    color: #FFFFFF;
    border: 1px solid {c["crimson"]};
    font-weight: 600;
}}

QPushButton[variant="danger"]:hover {{
    background-color: #B91C1C;
    border-color: #B91C1C;
}}

QPushButton[variant="danger-soft"] {{
    background-color: {c["crimson_bg"]};
    color: {c["crimson"]};
    border: 1px solid {c["crimson_border"]};
    font-weight: 600;
}}

QPushButton[variant="danger-soft"]:hover {{
    background-color: #FEE2E2;
}}

QPushButton[variant="warning-soft"] {{
    background-color: {c["amber_bg"]};
    color: {c["amber"]};
    border: 1px solid {c["amber_border"]};
    font-weight: 600;
}}

QPushButton[variant="warning-soft"]:hover {{
    background-color: #FEF3C7;
}}

QPushButton[variant="subtle"] {{
    background-color: transparent;
    color: {c["ink_secondary"]};
    border: 1px solid transparent;
    padding: 4px 8px;
}}

QPushButton[variant="subtle"]:hover {{
    background-color: {c["surface_subtle"]};
    color: {c["ink_primary"]};
    border-color: {c["border"]};
}}

/* ---------- 筛选胶囊按钮 ---------- */
QPushButton[pill="true"] {{
    background-color: {c["surface"]};
    color: {c["ink_secondary"]};
    border: 1px solid {c["border"]};
    border-radius: 13px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 500;
    min-height: 16px;
}}

QPushButton[pill="true"]:hover {{
    background-color: {c["surface_alt"]};
    border-color: {c["border_strong"]};
    color: {c["ink_primary"]};
}}

QPushButton[pill="true"]:checked {{
    background-color: {c["primary"]};
    color: #FFFFFF;
    border: 1px solid {c["primary"]};
    font-weight: 600;
}}

QPushButton[toggle-pill="true"] {{
    background-color: {c["surface"]};
    color: {c["ink_secondary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 3px 8px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton[toggle-pill="true"]:checked {{
    background-color: {c["primary_soft"]};
    color: {c["primary"]};
    border: 1px solid {c["primary"]};
    font-weight: 600;
}}

/* ---------- 输入框与下拉框 ---------- */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit, QPlainTextEdit {{
    background-color: {c["surface"]};
    color: {c["ink_primary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 4px 9px;
    selection-background-color: {c["primary_soft"]};
    selection-color: {c["ink_primary"]};
}}

QComboBox {{
    padding: 4px 26px 4px 9px;
}}

QSpinBox, QDoubleSpinBox {{
    padding: 4px 24px 4px 9px;
}}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTextEdit:focus, QPlainTextEdit:focus {{
    border: 1.5px solid {c["primary"]};
}}

QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    background-color: {c["surface_subtle"]};
    color: {c["ink_muted"]};
    border-color: {c["border"]};
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border: none;
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
    background: transparent;
}}

QComboBox::down-arrow {{
    image: {url_chevron};
    width: 12px;
    height: 12px;
}}

QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
    border-left: 1px solid {c["hairline"]};
    border-bottom: 1px solid {c["hairline"]};
    border-top-right-radius: 5px;
    background-color: {c["surface_alt"]};
}}

QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
    border-left: 1px solid {c["hairline"]};
    border-bottom-right-radius: 5px;
    background-color: {c["surface_alt"]};
}}

QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background-color: {c["surface_subtle"]};
}}

QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed,
QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed {{
    background-color: {c["border"]};
}}

QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: {url_spin_up};
    width: 10px;
    height: 10px;
}}

QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: {url_spin_down};
    width: 10px;
    height: 10px;
}}

QComboBox QAbstractItemView {{
    background-color: {c["surface"]};
    color: {c["ink_primary"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    selection-background-color: {c["selection_bg"]};
    selection-color: {c["ink_primary"]};
    padding: 3px;
    outline: 0;
}}

/* ---------- 数据表格 ---------- */
QTableView, QTableWidget {{
    background-color: {c["surface"]};
    alternate-background-color: {c["surface_alt"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    gridline-color: transparent;
    selection-background-color: {c["selection_bg"]};
    selection-color: {c["ink_primary"]};
    outline: 0;
}}

QHeaderView::section {{
    background-color: {c["surface_alt"]};
    color: {c["ink_secondary"]};
    border: none;
    border-bottom: 1px solid {c["border"]};
    padding: 7px 8px;
    font-size: 11px;
    font-weight: 600;
    text-align: left;
}}

QHeaderView::section:hover {{
    background-color: {c["surface_subtle"]};
    color: {c["ink_primary"]};
}}

/* ---------- 复选框 ---------- */
QCheckBox {{
    spacing: 7px;
    color: {c["ink_primary"]};
}}

QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1.5px solid {c["border_strong"]};
    background-color: {c["surface"]};
}}

QCheckBox::indicator:hover {{
    border-color: {c["primary"]};
}}

QCheckBox::indicator:checked {{
    background-color: {c["primary"]};
    border-color: {c["primary"]};
    image: {url_check};
}}

QCheckBox::indicator:checked:hover {{
    background-color: {c["primary_hover"]};
    border-color: {c["primary_hover"]};
    image: {url_check};
}}

QCheckBox::indicator:disabled {{
    background-color: {c["surface_subtle"]};
    border-color: {c["border"]};
}}

QCheckBox::indicator:checked:disabled {{
    background-color: #93C5FD;
    border-color: #93C5FD;
    image: {url_check};
}}

/* ---------- 分组框 ---------- */
QGroupBox {{
    background-color: {c["surface"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    margin-top: 10px;
    padding: 12px 12px 10px 12px;
    font-weight: 600;
    color: {c["ink_primary"]};
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: {c["ink_primary"]};
}}

/* ---------- 8px 细圆角滚动条 ---------- */
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 0;
}}

QScrollBar::handle:vertical {{
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background: #94A3B8;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 0 2px;
}}

QScrollBar::handle:horizontal {{
    background: #CBD5E1;
    border-radius: 4px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background: #94A3B8;
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* ---------- 菜单 ---------- */
QMenu {{
    background-color: {c["surface"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 8px;
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 20px 6px 12px;
    border-radius: 5px;
    color: {c["ink_primary"]};
}}

QMenu::item:selected {{
    background-color: {c["selection_bg"]};
    color: {c["primary"]};
}}

QMenu::item:disabled {{
    color: {c["ink_muted"]};
}}

QMenu::indicator {{
    width: 14px;
    height: 14px;
    margin-left: 4px;
    border-radius: 3px;
    border: 1.5px solid {c["border_strong"]};
    background-color: {c["surface"]};
}}

QMenu::indicator:checked {{
    background-color: {c["primary"]};
    border-color: {c["primary"]};
    image: {url_check};
}}

QMenu::indicator:checked:disabled {{
    background-color: #93C5FD;
    border-color: #93C5FD;
    image: {url_check};
}}

QMenu::indicator:disabled {{
    background-color: {c["surface_subtle"]};
    border-color: {c["border"]};
}}

QMenu::separator {{
    height: 1px;
    background: {c["hairline"]};
    margin: 4px 8px;
}}

/* ---------- 滚动区域 ---------- */
QScrollArea {{
    border: none;
    background: transparent;
}}

/* ---------- 状态栏 ---------- */
QStatusBar {{
    background-color: {c["frame_bg"]};
    border-top: 1px solid {c["border"]};
    color: {c["ink_secondary"]};
    font-size: 11px;
}}

QStatusBar::item {{
    border: none;
}}
"""


def apply_app_theme(app: QApplication) -> None:
    """统一应用高对比日间工业工作台主题与 Fusion 调色板，屏蔽 Windows 深色模式异常。"""
    app.setStyle("Fusion")
    app.setFont(get_ui_font(12))

    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(COLORS["frame_bg"]))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(COLORS["ink_primary"]))
    pal.setColor(QPalette.ColorRole.Base, QColor(COLORS["surface"]))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(COLORS["surface_alt"]))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#0F172A"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#F8FAFC"))
    pal.setColor(QPalette.ColorRole.Text, QColor(COLORS["ink_primary"]))
    pal.setColor(QPalette.ColorRole.Button, QColor(COLORS["surface"]))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(COLORS["ink_primary"]))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(COLORS["selection_bg"]))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(COLORS["ink_primary"]))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(COLORS["ink_muted"]))
    app.setPalette(pal)
    app.setStyleSheet(build_stylesheet())
