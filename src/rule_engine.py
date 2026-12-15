"""可扩展排序规则引擎：支持 rules/*.json 声明式规则与 rules/*.py Python 插件。"""

from __future__ import annotations

import importlib.util
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .mdparse import WaybillRecord
from .sorting import (
    DEFAULT_SKU_CLUSTER_STRATEGY,
    _natural_key,
    sort_records_sku_cluster,
)


@dataclass
class JsonRuleLevel:
    """JSON 规则单级定义：支持字段、升降序、正则提取、映射表、自定义值顺序列表。"""

    field: str
    descending: bool = False
    order: list[str] = field(default_factory=list)
    mapping: dict[str, str] = field(default_factory=dict)
    mapping_mode: str = "auto"  # "auto" | "exact" | "prefix" | "contains"
    mapping_default: str = ""
    regex: str = ""
    regex_group: int | None = None
    empty_last: bool = True

    def _compile_regex(self) -> re.Pattern[str] | None:
        if not self.regex:
            return None
        return re.compile(self.regex, re.IGNORECASE)

    def extract_value(self, rec: WaybillRecord) -> str:
        if self.field == "orig_order":
            return str(int(rec.orig_order or 0))
        raw = str(getattr(rec, self.field, "") or "").strip()

        # 1. 正则提取
        if self.regex:
            pat = self._compile_regex()
            if pat is not None:
                m = pat.search(raw)
                if not m:
                    raw = ""
                else:
                    if self.regex_group is not None:
                        try:
                            raw = (m.group(self.regex_group) or "").strip()
                        except IndexError:
                            raw = m.group(0).strip()
                    elif m.lastindex and m.lastindex >= 1:
                        raw = (m.group(1) or "").strip()
                    else:
                        raw = m.group(0).strip()

        # 2. 映射表转换
        if self.mapping:
            raw = self._apply_mapping(raw)

        return raw

    def _apply_mapping(self, val: str) -> str:
        if not val:
            return self.mapping_default
        mode = (self.mapping_mode or "auto").lower()
        val_upper = val.upper()

        # exact 优先
        if mode in ("exact", "auto"):
            for k, v in self.mapping.items():
                if val == k or val_upper == k.upper():
                    return str(v)
            if mode == "exact":
                return self.mapping_default

        # prefix（按前缀长度降序匹配最长前缀）
        if mode in ("prefix", "auto"):
            for k in sorted(self.mapping.keys(), key=len, reverse=True):
                if k and val_upper.startswith(k.upper()):
                    return str(self.mapping[k])
            if mode == "prefix":
                return self.mapping_default

        # contains
        if mode in ("contains", "auto"):
            for k in sorted(self.mapping.keys(), key=len, reverse=True):
                if k and k.upper() in val_upper:
                    return str(self.mapping[k])

        return self.mapping_default


@dataclass
class ExternalSortRule:
    """外部加载的排序规则（JSON 规则或 Python 插件）。"""

    name: str
    kind: str  # "json" | "python"
    source_path: Path
    description: str = ""
    json_levels: list[JsonRuleLevel] = field(default_factory=list)
    py_sort_key: Callable[[WaybillRecord], Any] | None = None
    strategy: str = ""

    def apply(self, records: Sequence[WaybillRecord]) -> list[WaybillRecord]:
        if self.strategy == DEFAULT_SKU_CLUSTER_STRATEGY:
            return sort_records_sku_cluster(records)
        if self.kind == "json":
            return apply_json_levels(records, self.json_levels)
        if self.kind == "python" and self.py_sort_key is not None:
            return sorted(records, key=self.py_sort_key)
        return list(records)


def apply_json_levels(
    records: Sequence[WaybillRecord],
    levels: Sequence[JsonRuleLevel],
) -> list[WaybillRecord]:
    """按 JSON 多级规则稳定排序（支持自定义顺序列表、映射表、正则提取、升降序、空值置尾）。"""
    if not levels:
        return list(records)

    result = list(records)
    for lv in reversed(levels):
        if lv.field == "orig_order" and not lv.mapping and not lv.order and not lv.regex:
            result.sort(key=lambda r: int(r.orig_order or 0), reverse=lv.descending)
            continue

        order_index = {v.strip().upper(): idx for idx, v in enumerate(lv.order) if str(v).strip()}

        def _val_for(rec: WaybillRecord, level: JsonRuleLevel = lv) -> str:
            return level.extract_value(rec)

        if lv.empty_last:
            non_empty = [r for r in result if _val_for(r)]
            empty = [r for r in result if not _val_for(r)]
        else:
            non_empty = list(result)
            empty = []

        if order_index:
            # 命中 order 列表的项按 order 优先顺序（descending 仅反转命中列表内部优先级）；
            # 未命中 order 的其余项始终排在命中项之后（并按自然序排列），绝不被 descending 翻到最前！
            matched: list[WaybillRecord] = []
            unmatched: list[WaybillRecord] = []
            for rec in non_empty:
                vu = lv.extract_value(rec).strip().upper()
                if vu in order_index:
                    matched.append(rec)
                else:
                    unmatched.append(rec)

            matched.sort(
                key=lambda r, omap=order_index, level=lv: omap[level.extract_value(r).strip().upper()],
                reverse=lv.descending,
            )
            unmatched.sort(
                key=lambda r, level=lv: _natural_key(level.extract_value(r)),
                reverse=False,
            )
            non_empty = matched + unmatched
        else:
            def _nat_key(rec: WaybillRecord, level=lv):
                v = level.extract_value(rec)
                return _natural_key(v)

            non_empty.sort(key=_nat_key, reverse=lv.descending)

        result = non_empty + empty

    return result


def load_json_rule_file(path: Path) -> ExternalSortRule:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("JSON 规则根节点必须为对象")
    name = str(raw.get("name", "")).strip() or path.stem
    desc = str(raw.get("description", "")).strip()
    strategy = str(raw.get("strategy", "") or "").strip().lower()
    if strategy == DEFAULT_SKU_CLUSTER_STRATEGY:
        return ExternalSortRule(
            name=name,
            kind="json",
            source_path=path,
            description=desc,
            strategy=strategy,
        )

    raw_levels = raw.get("levels", [])
    if not isinstance(raw_levels, list) or not raw_levels:
        raise ValueError("JSON 规则缺少非空 levels 数组")

    levels: list[JsonRuleLevel] = []
    for idx, item in enumerate(raw_levels):
        if not isinstance(item, dict):
            raise ValueError(f"levels[{idx}] 必须为对象")
        fld = str(item.get("field", "")).strip()
        if not fld:
            raise ValueError(f"levels[{idx}] 缺少 field")
        regex_str = str(item.get("regex", "") or "")
        if regex_str:
            re.compile(regex_str)  # 提前校验正则语法
        order_raw = item.get("order", [])
        if order_raw and not isinstance(order_raw, list):
            raise ValueError(f"levels[{idx}].order 必须为数组")
        mapping_raw = item.get("mapping", {})
        if mapping_raw and not isinstance(mapping_raw, dict):
            raise ValueError(f"levels[{idx}].mapping 必须为对象")
        rg = item.get("regex_group", None)
        levels.append(
            JsonRuleLevel(
                field=fld,
                descending=bool(item.get("descending", False)),
                order=[str(x) for x in (order_raw or [])],
                mapping={str(k): str(v) for k, v in (mapping_raw or {}).items()},
                mapping_mode=str(item.get("mapping_mode", "auto") or "auto"),
                mapping_default=str(item.get("mapping_default", "") or ""),
                regex=regex_str,
                regex_group=int(rg) if rg is not None else None,
                empty_last=bool(item.get("empty_last", True)),
            )
        )

    return ExternalSortRule(
        name=name,
        kind="json",
        source_path=path,
        description=desc,
        json_levels=levels,
    )


def load_python_rule_file(path: Path) -> ExternalSortRule:
    mod_name = f"juhe_rule_plugin_{path.stem}_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为插件创建加载器: {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    name = getattr(module, "name", None)
    sort_key = getattr(module, "sort_key", None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"插件 {path.name} 必须导出非空字符串变量 name")
    if not callable(sort_key):
        raise ValueError(f"插件 {path.name} 必须导出可调用函数 sort_key(record) -> tuple")

    desc = str(getattr(module, "description", "") or "").strip()
    return ExternalSortRule(
        name=name.strip(),
        kind="python",
        source_path=path,
        description=desc,
        py_sort_key=sort_key,
    )


def list_python_rule_files(rules_dir: str | Path) -> list[Path]:
    """列出 rules/ 目录下所有非下划线开头的 .py 排序插件文件（只读，不执行）。"""
    d = Path(rules_dir)
    if not d.is_dir():
        return []
    return [
        child
        for child in sorted(d.iterdir(), key=lambda p: p.name.lower())
        if child.is_file() and child.suffix.lower() == ".py" and not child.name.startswith("_")
    ]


def load_rules_from_dir(
    rules_dir: str | Path,
    *,
    allow_python_plugins: bool = True,
) -> tuple[list[ExternalSortRule], list[str]]:
    """扫描 rules/ 目录加载所有 *.json 和可选 *.py 排序规则；单个文件失败只报错不崩溃。"""
    d = Path(rules_dir)
    if not d.is_dir():
        return [], []

    loaded: list[ExternalSortRule] = []
    errors: list[str] = []

    for child in sorted(d.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_file():
            continue
        low = child.suffix.lower()
        if low == ".json":
            try:
                loaded.append(load_json_rule_file(child))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"规则加载失败 [{child.name}]: {exc}")
        elif low == ".py":
            if child.name.startswith("_"):
                continue
            if not allow_python_plugins:
                continue
            try:
                loaded.append(load_python_rule_file(child))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"插件加载失败 [{child.name}]: {exc}")

    return loaded, errors
