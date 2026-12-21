"""应用网关、本地 TCP 拦截通道与主表格列配置管理（config/settings.json）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Sequence

DEFAULT_TCP_HOST = "127.0.0.1"
DEFAULT_TCP_PORT = 19000
TCP_PORT_NAME_PREFIX = "ShunDan_TCP_"
DEFAULT_SORT_RULE_ID = "builtin:sku_cluster_default"

# 主表格列契约常量（与 src/ui/table_model.py 保持一致）
TABLE_COLUMN_COUNT = 10
FIXED_LEFT_COLUMN = 0
REQUIRED_VISIBLE_COLUMNS: frozenset[int] = frozenset({0, 1, 2, 9})  # 选/序、快递、运单号、AI 状态
DEFAULT_COLUMN_ORDER: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6, 9, 7, 8)
DEFAULT_COLUMN_WIDTHS: dict[int, int] = {
    0: 66,   # 选/序（含表头三态复选框）
    1: 62,   # 快递
    2: 160,  # 运单号
    3: 74,   # 三段码
    4: 76,   # 省 / 市
    5: 132,  # 发货商品明细，宽屏自动扩展
    6: 64,   # 备注
    7: 82,   # 状态
    8: 70,   # 来源
    9: 80,  # AI 状态，旧列编号不动
}
MIN_COLUMN_WIDTH = 46
MIN_SELECT_COLUMN_WIDTH = 64
MAX_COLUMN_WIDTH = 1200


def make_tcp_port_name(port: int = DEFAULT_TCP_PORT) -> str:
    """返回指定端口对应的 Windows Standard TCP/IP Port 名称（例如 ShunDan_TCP_19000）。"""
    return f"{TCP_PORT_NAME_PREFIX}{normalize_tcp_port(port)}"


def normalize_tcp_port(port: object, default: int = DEFAULT_TCP_PORT) -> int:
    """校验并规范化本地 TCP 监听端口（允许 1024..65535，非法值回退默认值）。"""
    try:
        val = int(port)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if 1024 <= val <= 65535:
        return val
    return default


def normalize_tcp_host(host: object) -> str:
    """安全约束：本地拦截通道仅允许绑定本机回环地址 127.0.0.1，绝不对外网暴露。"""
    s = str(host or "").strip().lower()
    if s in ("127.0.0.1", "localhost"):
        return DEFAULT_TCP_HOST
    return DEFAULT_TCP_HOST


@dataclass
class GatewaySettings:
    """本地虚拟打印网关 TCP 拦截配置。"""

    tcp_host: str = DEFAULT_TCP_HOST
    tcp_port: int = DEFAULT_TCP_PORT

    def __post_init__(self) -> None:
        self.tcp_host = normalize_tcp_host(self.tcp_host)
        self.tcp_port = normalize_tcp_port(self.tcp_port)

    @property
    def port_name(self) -> str:
        return make_tcp_port_name(self.tcp_port)

    @property
    def endpoint(self) -> str:
        return f"{self.tcp_host}:{self.tcp_port}"


def load_gateway_settings(settings_path: str | Path | None = None) -> GatewaySettings:
    """从 config/settings.json 加载本地 TCP 拦截通道配置，支持环境变量 JUHE_TCP_PORT 覆盖。"""
    host = DEFAULT_TCP_HOST
    port = DEFAULT_TCP_PORT

    if settings_path is not None:
        p = Path(settings_path)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    host = normalize_tcp_host(raw.get("tcp_host", host))
                    port = normalize_tcp_port(raw.get("tcp_port", port))
            except (OSError, ValueError, TypeError):
                pass

    env_port = os.environ.get("JUHE_TCP_PORT", "").strip()
    if env_port:
        port = normalize_tcp_port(env_port, default=port)

    return GatewaySettings(tcp_host=host, tcp_port=port)


def save_gateway_settings(settings_path: str | Path, settings: GatewaySettings) -> None:
    """持久化本地 TCP 拦截通道配置到 config/settings.json（保留其他扩展字段）。"""
    p = Path(settings_path)
    payload: dict = {}
    if p.is_file():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, ValueError, TypeError):
            pass

    payload["tcp_host"] = normalize_tcp_host(settings.tcp_host)
    payload["tcp_port"] = normalize_tcp_port(settings.tcp_port)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@dataclass
class TableColumnConfig:
    """主表格列顺序（逻辑列索引）、隐藏列与列宽持久化配置。"""

    order: list[int] = field(default_factory=lambda: list(DEFAULT_COLUMN_ORDER))
    hidden: list[int] = field(default_factory=list)
    widths: dict[int, int] = field(default_factory=lambda: dict(DEFAULT_COLUMN_WIDTHS))
    user_resized: bool = False

    def __post_init__(self) -> None:
        norm = normalize_table_column_config(
            order=self.order,
            hidden=self.hidden,
            widths=self.widths,
            user_resized=self.user_resized,
        )
        self.order = norm["order"]
        self.hidden = norm["hidden"]
        self.widths = norm["widths"]
        self.user_resized = norm["user_resized"]


def normalize_table_column_config(
    *,
    order: Sequence[object] | None = None,
    hidden: Iterable[object] | None = None,
    widths: Mapping[object, object] | None = None,
    user_resized: object = False,
    total_columns: int = TABLE_COLUMN_COUNT,
    fixed_left: int = FIXED_LEFT_COLUMN,
    required_visible: frozenset[int] = REQUIRED_VISIBLE_COLUMNS,
) -> dict:
    """安全规范化主表格列配置：确保选/序恒在视觉位 0、必显列永不隐藏、损坏/新增列自动兼容补齐。"""
    n = max(1, int(total_columns))
    clean_order: list[int] = []
    seen: set[int] = set()

    if isinstance(order, (list, tuple)):
        for item in order:
            if isinstance(item, bool):
                continue
            try:
                col = int(item)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if 0 <= col < n and col not in seen:
                seen.add(col)
                clean_order.append(col)

    # 强制固定首列（选/序）位于视觉位置 0
    if 0 <= fixed_left < n:
        if fixed_left in clean_order:
            clean_order.remove(fixed_left)
        clean_order.insert(0, fixed_left)
        seen.add(fixed_left)

    # 补齐任何缺失或未来新增的列
    for col in range(n):
        if col not in seen:
            clean_order.append(col)

    if n==TABLE_COLUMN_COUNT and 9 not in seen:
        clean_order.remove(9)
        clean_order.insert(clean_order.index(7),9)

    clean_hidden_set: set[int] = set()
    if hidden is not None and not isinstance(hidden, (str, bytes, dict)):
        for item in hidden:
            if isinstance(item, bool):
                continue
            try:
                col = int(item)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if 0 <= col < n and col not in required_visible:
                clean_hidden_set.add(col)
    clean_hidden = sorted(clean_hidden_set)

    clean_widths: dict[int, int] = {
        col: int(DEFAULT_COLUMN_WIDTHS.get(col, 80)) for col in range(n)
    }
    if isinstance(widths, Mapping):
        for raw_k, raw_v in widths.items():
            if isinstance(raw_k, bool) or isinstance(raw_v, bool):
                continue
            try:
                col = int(raw_k)  # type: ignore[arg-type]
                w = int(raw_v)    # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if 0 <= col < n:
                min_w = MIN_SELECT_COLUMN_WIDTH if col == fixed_left else MIN_COLUMN_WIDTH
                clean_widths[col] = max(min_w, min(MAX_COLUMN_WIDTH, w))

    return {
        "order": clean_order,
        "hidden": clean_hidden,
        "widths": clean_widths,
        "user_resized": bool(user_resized),
    }


def load_table_column_config(
    settings_path: str | Path | None = None,
    *,
    total_columns: int = TABLE_COLUMN_COUNT,
) -> TableColumnConfig:
    """从 config/settings.json 加载主表格列顺序、隐藏列与列宽配置（容错且向后兼容）。"""
    if settings_path is not None:
        p = Path(settings_path)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    tc = raw.get("table_columns")
                    if isinstance(tc, dict):
                        norm = normalize_table_column_config(
                            order=tc.get("order"),
                            hidden=tc.get("hidden"),
                            widths=tc.get("widths"),
                            user_resized=tc.get("user_resized", False),
                            total_columns=total_columns,
                        )
                        return TableColumnConfig(
                            order=norm["order"],
                            hidden=norm["hidden"],
                            widths=norm["widths"],
                            user_resized=norm["user_resized"],
                        )
            except (OSError, ValueError, TypeError):
                pass
    return TableColumnConfig()


def save_table_column_config(
    settings_path: str | Path,
    col_cfg: TableColumnConfig,
) -> None:
    """将主表格列顺序、隐藏列与列宽持久化写入 config/settings.json（保留 tcp_host/tcp_port 等既有字段）。"""
    p = Path(settings_path)
    payload: dict = {}
    if p.is_file():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, ValueError, TypeError):
            pass

    if "tcp_host" not in payload:
        payload["tcp_host"] = DEFAULT_TCP_HOST
    if "tcp_port" not in payload:
        payload["tcp_port"] = DEFAULT_TCP_PORT

    norm = normalize_table_column_config(
        order=col_cfg.order,
        hidden=col_cfg.hidden,
        widths=col_cfg.widths,
        user_resized=col_cfg.user_resized,
    )
    payload["table_columns"] = {
        "order": norm["order"],
        "hidden": norm["hidden"],
        "widths": {str(k): int(v) for k, v in sorted(norm["widths"].items())},
        "user_resized": bool(norm["user_resized"]),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_default_sort_rule(settings_path: str | Path | None = None) -> str:
    """从 config/settings.json 读取默认排序规则标识；缺失/空值/旧默认自动平滑升级为同款 SKU 邻近默认规则。"""
    if settings_path is not None:
        p = Path(settings_path)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    val = str(raw.get("default_sort_rule", "") or "").strip()
                    if val and val not in ("none", "default"):
                        return val
            except (OSError, ValueError, TypeError):
                pass
    return DEFAULT_SORT_RULE_ID


def save_default_sort_rule(settings_path: str | Path, rule_id: str) -> None:
    """持久化用户选定的默认排序规则到 config/settings.json（保留其他字段）。"""
    p = Path(settings_path)
    payload: dict = {}
    if p.is_file():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, ValueError, TypeError):
            pass

    if "tcp_host" not in payload:
        payload["tcp_host"] = DEFAULT_TCP_HOST
    if "tcp_port" not in payload:
        payload["tcp_port"] = DEFAULT_TCP_PORT

    clean = str(rule_id or "").strip() or DEFAULT_SORT_RULE_ID
    payload["default_sort_rule"] = clean
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 自定义导出规则配置（最多 2 套，每套名称严格 ≤ 5 字，零 PII 安全字段）
# ---------------------------------------------------------------------------
MAX_EXPORT_RULES = 2
MAX_EXPORT_RULE_NAME_LEN = 5

EXPORT_FIELD_DEFS: tuple[tuple[str, str], ...] = (
    ("seq", "序号"),
    ("tracking_no", "面单号"),
    ("carrier", "快递"),
    ("product_info", "发货商品"),
    ("item_qty", "商品数量"),
    ("region", "地址（省/市）"),
    ("three_seg_code", "三段码"),
    ("order_remark", "备注"),
    ("ship_time", "发货时间"),
    ("batch_id", "批次号"),
    ("printer_name", "目标打印机"),
    ("print_count", "打印次数"),
    ("status", "状态"),
    ("source", "来源"),
)
EXPORT_FIELD_LABEL_MAP: dict[str, str] = dict(EXPORT_FIELD_DEFS)
EXPORT_FIELD_KEYS: frozenset[str] = frozenset(k for k, _ in EXPORT_FIELD_DEFS)


@dataclass
class ExportRule:
    """用户自定义 Excel 导出规则（最多 2 套，名称 1~5 字，仅允许零 PII 业务字段）。"""

    id: str
    name: str
    fields: list[str] = field(default_factory=list)
    enabled: bool = True

    def to_dict(self) -> dict:
        return {
            "id": str(self.id or "").strip(),
            "name": str(self.name or "").strip(),
            "fields": list(self.fields),
            "enabled": bool(self.enabled),
        }


DEFAULT_EXPORT_RULES: tuple[ExportRule, ...] = (
    ExportRule(
        id="rule_1",
        name="揽收信息",
        fields=["seq", "tracking_no", "carrier", "three_seg_code", "region", "ship_time"],
        enabled=True,
    ),
    ExportRule(
        id="rule_2",
        name="发货信息",
        fields=["seq", "tracking_no", "carrier", "product_info", "item_qty", "region", "order_remark", "ship_time"],
        enabled=True,
    ),
)


def default_export_rules() -> list[ExportRule]:
    return [ExportRule(id=r.id, name=r.name, fields=list(r.fields), enabled=r.enabled) for r in DEFAULT_EXPORT_RULES]


def validate_export_rule_name(name: str) -> str:
    """校验导出规则名称：去首尾空白后必须在 1~5 个字以内。"""
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("导出规则名称不能为空")
    if len(clean) > MAX_EXPORT_RULE_NAME_LEN:
        raise ValueError(f"导出规则名称「{clean}」不能超过 {MAX_EXPORT_RULE_NAME_LEN} 个字（当前 {len(clean)} 字）")
    return clean


def validate_export_rules(rules: Sequence[ExportRule]) -> list[ExportRule]:
    """严格校验自定义导出规则列表（数量 ≤ 2、名称 1~5 字、每套至少含 1 个合法字段）。"""
    rule_list = list(rules)
    if len(rule_list) > MAX_EXPORT_RULES:
        raise ValueError(f"最多仅支持配置 {MAX_EXPORT_RULES} 个自定义导出规则（当前 {len(rule_list)} 个）")

    validated: list[ExportRule] = []
    seen_ids: set[str] = set()
    for idx, r in enumerate(rule_list, start=1):
        clean_name = validate_export_rule_name(r.name)
        clean_fields: list[str] = []
        for f in r.fields or []:
            fk = str(f or "").strip()
            if fk in EXPORT_FIELD_KEYS and fk not in clean_fields:
                clean_fields.append(fk)
        if not clean_fields:
            raise ValueError(f"导出规则「{clean_name}」至少需勾选 1 个导出字段")
        rid = str(r.id or "").strip() or f"rule_{idx}"
        if rid in seen_ids:
            rid = f"rule_{idx}"
        seen_ids.add(rid)
        validated.append(
            ExportRule(
                id=rid,
                name=clean_name,
                fields=clean_fields,
                enabled=bool(r.enabled),
            )
        )
    return validated


def load_export_rules(settings_path: str | Path | None = None) -> list[ExportRule]:
    """从 config/settings.json 加载自定义导出规则（旧配置缺失/损坏自动平滑回退内置 2 套默认规则）。"""
    if settings_path is not None:
        p = Path(settings_path)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "export_rules" in raw and isinstance(raw["export_rules"], list):
                    parsed: list[ExportRule] = []
                    for idx, item in enumerate(raw["export_rules"][:MAX_EXPORT_RULES], start=1):
                        if not isinstance(item, dict):
                            continue
                        nm = str(item.get("name") or "").strip()[:MAX_EXPORT_RULE_NAME_LEN]
                        raw_fields = item.get("fields") or []
                        fields = [
                            str(f).strip()
                            for f in raw_fields
                            if isinstance(f, str) and str(f).strip() in EXPORT_FIELD_KEYS
                        ]
                        # 去重保序
                        fields = list(dict.fromkeys(fields))
                        if nm and fields:
                            parsed.append(
                                ExportRule(
                                    id=str(item.get("id") or f"rule_{idx}").strip(),
                                    name=nm,
                                    fields=fields,
                                    enabled=bool(item.get("enabled", True)),
                                )
                            )
                    if parsed or len(raw["export_rules"]) == 0:
                        return parsed
            except (OSError, ValueError, TypeError):
                pass
    return default_export_rules()


def save_export_rules(settings_path: str | Path, rules: Sequence[ExportRule]) -> list[ExportRule]:
    """校验并持久化自定义导出规则到 config/settings.json（保留其他既有配置字段）。"""
    validated = validate_export_rules(rules)
    p = Path(settings_path)
    payload: dict = {}
    if p.is_file():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, ValueError, TypeError):
            pass

    if "tcp_host" not in payload:
        payload["tcp_host"] = DEFAULT_TCP_HOST
    if "tcp_port" not in payload:
        payload["tcp_port"] = DEFAULT_TCP_PORT

    payload["export_rules"] = [r.to_dict() for r in validated]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return validated


# ---------------------------------------------------------------------------
# 数据与文件保存根目录引导配置（config/storage_path.json）
# ---------------------------------------------------------------------------
from .paths import (  # noqa: E402
    get_app_dir,
    get_drive_free_space_info,
    get_storage_config_path,
    is_system_c_drive,
    load_storage_root,
    migrate_storage_data,
    save_storage_root,
    validate_storage_dir,
)

__all_storage_helpers__ = (
    "get_app_dir",
    "get_storage_config_path",
    "load_storage_root",
    "save_storage_root",
    "validate_storage_dir",
    "is_system_c_drive",
    "get_drive_free_space_info",
    "migrate_storage_data",
)
