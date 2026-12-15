"""多级排序引擎与排序方案持久化（支持最多 3 级字段 + 升/降序）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Sequence

from .mdparse import WaybillRecord
from .privacy import redact_free_text

DEFAULT_SKU_CLUSTER_RULE_ID = "builtin:sku_cluster_default"
DEFAULT_SKU_CLUSTER_RULE_NAME = "同款SKU邻近优先（默认）"
DEFAULT_SKU_CLUSTER_STRATEGY = "sku_cluster_natural"
DEFAULT_SKU_CLUSTER_DESCRIPTION = (
    "同款商品信息归簇紧邻（完全相同聚在一起，同前缀先短后长，"
    "含不同内嵌数字的同款骨架归簇并按自然数字升序），再按件/个数从小到大排序，无商品单沉底。"
)

SORT_FIELDS: list[tuple[str, str]] = [
    ("orig_order", "原顺序"),
    ("carrier", "快递公司"),
    ("three_seg_code", "三段码"),
    ("province", "省份"),
    ("city", "城市"),
    ("product_info", "商品信息"),
    ("sku", "SKU/商家编码"),
    ("tracking_no", "运单号"),
    ("print_time", "打印时间"),
]

VALID_FIELD_KEYS = {k for k, _ in SORT_FIELDS}
FIELD_LABEL_TO_KEY = {label: key for key, label in SORT_FIELDS}
FIELD_KEY_TO_LABEL = {key: label for key, label in SORT_FIELDS}

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class SortLevel:
    field: str  # SORT_FIELDS 中的 key，或 "" 表示不启用
    descending: bool = False


@dataclass
class SortPreset:
    name: str
    levels: list[SortLevel]


DEFAULT_PRESETS: list[SortPreset] = [
    SortPreset(
        name="快递公司 → 三段码",
        levels=[
            SortLevel("carrier", False),
            SortLevel("three_seg_code", False),
            SortLevel("orig_order", False),
        ],
    ),
    SortPreset(
        name="省份 → 城市 → 三段码",
        levels=[
            SortLevel("province", False),
            SortLevel("city", False),
            SortLevel("three_seg_code", False),
        ],
    ),
    SortPreset(
        name="商品信息 → 快递公司",
        levels=[
            SortLevel("product_info", False),
            SortLevel("carrier", False),
            SortLevel("orig_order", False),
        ],
    ),
    SortPreset(
        name="恢复原顺序",
        levels=[SortLevel("orig_order", False)],
    ),
]


def _natural_key(text: str) -> tuple[tuple[int, int | str], ...]:
    """自然排序键：数字按数值比较，字母按大写比较，保证三段码/单号排序直观。"""
    s = (text or "").strip().upper()
    parts = _NATURAL_SPLIT_RE.split(s)
    key: list[tuple[int, int | str]] = []
    for p in parts:
        if not p:
            continue
        if p.isdigit():
            key.append((0, int(p)))
        else:
            key.append((1, p))
    return tuple(key)


def _natural_key_lower(text: str) -> tuple[tuple[int, int | str], ...]:
    """小写自然排序键：纯文本段按小写字典序、数字段按整数值比较（如 34 < 36 < 100）。"""
    s = (text or "").strip().lower()
    parts = _NATURAL_SPLIT_RE.split(s)
    key: list[tuple[int, int | str]] = []
    for p in parts:
        if not p:
            continue
        if p.isdigit():
            key.append((0, int(p)))
        else:
            key.append((1, p))
    return tuple(key)


# ---------------------------------------------------------------------------
# 第一默认规则：同款 SKU 邻近匹配 + 短长与自然数字排序
# ---------------------------------------------------------------------------
_QTY_UNITS = "件|个|条|套|盒|包|双|支|瓶|袋|只|组|片|张"
_NON_QTY_TAIL = r"(?![0-9A-Za-z装码号寸尺%])"

# 1. 括号包裹件数：【1件】、【10个】、[2件]、(3个)、（2套）、【共3件】
_BRACKET_QTY_RE = re.compile(
    r"[【\[\(（]\s*(?:共\s*)?(\d+(?:\.\d+)?)\s*(?:" + _QTY_UNITS + r")\s*[】\]\)）]"
)
# 2. 明确数量前缀：共2件、数量:3、数量：10个、件数:2
_LABEL_QTY_RE = re.compile(
    r"(?:共|数量|件数)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(?:" + _QTY_UNITS + r")?" + _NON_QTY_TAIL
)
# 3. 乘号数量：×2件、*3、×10（不误伤 70×140cm 尺寸）
_MULT_SYM_QTY_RE = re.compile(
    r"(?<![0-9])[×\*]\s*(\d+(?:\.\d+)?)\s*(?:" + _QTY_UNITS + r")?" + _NON_QTY_TAIL
)
# 4. 字母乘号数量：x2、X10件（不误伤 Box2 / Max3 / 2XL）
_MULT_X_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9])[xX]\s*(\d+(?:\.\d+)?)\s*(?:" + _QTY_UNITS + r")?" + _NON_QTY_TAIL
)
# 5. 独立数量单位：2件、10个、3条（不误伤 36码、80B、34/75B、500ml、160cm、5双装）
_STANDALONE_QTY_RE = re.compile(
    r"(?<![0-9A-Za-z./-])(\d+(?:\.\d+)?)\s*(?:" + _QTY_UNITS + r")(?![0-9A-Za-z装])"
)
_EMPTY_BRACKETS_RE = re.compile(r"[【\[\(（]\s*[】\]\)）]")
_EMBEDDED_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_HAS_DIGIT_RE = re.compile(r"\d")


def _normalize_halfwidth_alnum(text: str) -> str:
    """将全角数字/英文字母与全角空格归一化为半角，折叠多余空白。"""
    out: list[str] = []
    for ch in text or "":
        code = ord(ch)
        if 0xFF10 <= code <= 0xFF19 or 0xFF21 <= code <= 0xFF3A or 0xFF41 <= code <= 0xFF5A:
            out.append(chr(code - 0xFEE0))
        elif ch == "\u3000":
            out.append(" ")
        else:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _parse_positive_number(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if num > 0:
        return num
    return None


def extract_and_strip_quantity(text: str) -> tuple[str, list[float]]:
    """从商品文本中精准提取并剥离个/件数数量，同时绝对保护尺码/容量/规格数字（如 36码/34/75B/500ml/160cm）。"""
    work = _normalize_halfwidth_alnum(text)
    if not work or work in ("—", "-", "--"):
        return "", []

    qtys: list[float] = []

    def _consume(pattern: re.Pattern[str], s: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            num = _parse_positive_number(m.group(1))
            if num is not None:
                qtys.append(num)
            return " "

        return pattern.sub(_repl, s)

    for pat in (
        _BRACKET_QTY_RE,
        _LABEL_QTY_RE,
        _MULT_SYM_QTY_RE,
        _MULT_X_QTY_RE,
        _STANDALONE_QTY_RE,
    ):
        work = _consume(pat, work)

    work = _EMPTY_BRACKETS_RE.sub(" ", work)
    work = re.sub(r"^[\s,，;；/、\-]+|[\s,，;；/、]+$", "", work)
    work = re.sub(r"\s+", " ", work).strip()
    if work in ("—", "-", "--"):
        work = ""
    return work, qtys


def extract_product_sort_components(rec: WaybillRecord) -> dict[str, Any]:
    """提取记录的商品信息栏规范核心串、骨架与件/个数数值，供同款 SKU 邻近默认排序使用。"""
    item_texts: list[str] = []
    item_qtys: list[float] = []

    if rec.items:
        for it in rec.items:
            parts: list[str] = []
            name = redact_free_text(it.name or it.text or "").strip()
            spec = redact_free_text(it.specification or "").strip()
            if name:
                parts.append(name)
            if spec and spec not in name:
                parts.append(spec)
            raw_item = " ".join(parts).strip()
            if not raw_item and it.sku:
                raw_item = str(it.sku).strip()

            clean_item, parsed_qtys = extract_and_strip_quantity(raw_item)
            if not clean_item and it.sku:
                clean_item = _normalize_halfwidth_alnum(str(it.sku))

            q = _parse_positive_number(it.quantity)
            if q is None:
                q = sum(parsed_qtys) if parsed_qtys else 1.0

            if clean_item:
                item_texts.append(clean_item)
                item_qtys.append(q)
    else:
        raw_prod = redact_free_text(rec.product_info or "").strip()
        if not raw_prod or raw_prod in ("—", "-", "--"):
            raw_prod = redact_free_text(rec.erp_product or "").strip()
        if not raw_prod or raw_prod in ("—", "-", "--"):
            raw_prod = (rec.sku or "").strip()

        clean_prod, parsed_qtys = extract_and_strip_quantity(raw_prod)
        if not clean_prod and rec.sku:
            clean_prod = _normalize_halfwidth_alnum(rec.sku)

        if clean_prod:
            item_texts.append(clean_prod)
            if parsed_qtys:
                item_qtys.extend(parsed_qtys)
            else:
                erp_q = _parse_positive_number(rec.erp_qty)
                item_qtys.append(erp_q if erp_q is not None else 1.0)

    core_text = " + ".join(item_texts).strip()
    if not core_text or core_text in ("—", "-", "--"):
        return {
            "empty_bucket": 1,
            "core_text": "",
            "core_lower": "",
            "text_only": "",
            "has_embedded_digits": 0,
            "digit_slot_skeleton": "",
            "total_qty": 0.0,
            "item_count": 0,
            "item_qtys": (),
        }

    core_lower = core_text.lower()
    # Level 1 纯文字骨架：剔除内嵌数字后折叠空格，保证「同前缀先短后长」且「仅数字不同的相同字符串」紧邻归簇
    text_only = re.sub(r"\s+", " ", _EMBEDDED_NUMBER_RE.sub("", core_lower)).strip()
    # Level 2 同骨架内无数字纯文本优先，再按数字槽位模板归簇
    has_embedded_digits = 1 if _HAS_DIGIT_RE.search(core_lower) else 0
    digit_slot_skeleton = _EMBEDDED_NUMBER_RE.sub("#", core_lower)

    total_qty = float(sum(item_qtys)) if item_qtys else 1.0
    item_count = max(1, len(rec.items)) if rec.items else 1

    return {
        "empty_bucket": 0,
        "core_text": core_text,
        "core_lower": core_lower,
        "text_only": text_only,
        "has_embedded_digits": has_embedded_digits,
        "digit_slot_skeleton": digit_slot_skeleton,
        "total_qty": total_qty,
        "item_count": item_count,
        "item_qtys": tuple(item_qtys) if item_qtys else (1.0,),
    }


def sku_cluster_sort_key(rec: WaybillRecord) -> tuple:
    """第一默认规则多级确定性排序键（商品主轴归簇 → 先短后长 → 同骨架自然数序 → 个/件数升序 → 稳定兜底）。"""
    comp = extract_product_sort_components(rec)
    if comp["empty_bucket"] == 1:
        return (
            1,
            "",
            0,
            "",
            (),
            "",
            0.0,
            0,
            (),
            _natural_key(rec.sku),
            _natural_key(rec.three_seg_code),
            _natural_key(rec.tracking_no),
            int(rec.orig_order or 0),
        )

    return (
        0,  # Level 0: 有商品信息优先，无商品单沉底
        comp["text_only"],  # Level 1: 纯文字骨架归簇（字典前缀序天然保证同前缀先短后长）
        comp["has_embedded_digits"],  # Level 2a: 同骨架内纯文本优先于带内嵌数字变体
        comp["digit_slot_skeleton"],  # Level 2b: 同数字槽位模板变体严格连续
        _natural_key_lower(comp["core_lower"]),  # Level 3a: 同骨架内字符串与内嵌数字自然递增
        comp["core_lower"],  # Level 3b: 完全相同字符串严格连续
        comp["total_qty"],  # Level 4a: 个/件数等其他数字从小到大
        comp["item_count"],  # Level 4b: 款数少者优先
        comp["item_qtys"],  # Level 4c: 各款数量元组从小到大
        _natural_key(rec.sku),  # Level 5: 稳定兜底
        _natural_key(rec.three_seg_code),
        _natural_key(rec.tracking_no),
        int(rec.orig_order or 0),
    )


def sort_records_sku_cluster(records: Sequence[WaybillRecord]) -> list[WaybillRecord]:
    """按「同款SKU邻近优先（默认）」规则稳定排序。"""
    return sorted(records, key=sku_cluster_sort_key)


def _field_sort_key(rec: WaybillRecord, field: str):
    if field == "orig_order":
        return (0, int(rec.orig_order or 0))
    val = getattr(rec, field, "") or ""
    if field in ("three_seg_code", "tracking_no"):
        return _natural_key(str(val))
    return str(val).strip().lower()


def sort_records(
    records: Sequence[WaybillRecord],
    levels: Sequence[SortLevel],
) -> list[WaybillRecord]:
    """按多级规则稳定排序（最多 3 级，支持每级独立升/降序）。

    空值字段（非 orig_order）在升序时排到后面、降序时也保持稳定可预期。
    使用 Python 稳定排序从最低优先级到最高优先级逐级排。
    """
    active = [lv for lv in levels[:3] if lv.field in VALID_FIELD_KEYS]
    if not active:
        return list(records)

    result = list(records)
    for lv in reversed(active):
        if lv.field == "orig_order":
            result.sort(key=lambda r: int(r.orig_order or 0), reverse=lv.descending)
        else:
            # 拆分为非空与空值：空值始终放在末尾（升序或降序都不抢占最前面）
            non_empty = [r for r in result if (getattr(r, lv.field, "") or "").strip()]
            empty = [r for r in result if not (getattr(r, lv.field, "") or "").strip()]
            non_empty.sort(key=lambda r, f=lv.field: _field_sort_key(r, f), reverse=lv.descending)
            result = non_empty + empty
    return result


def load_presets(config_path: Path) -> list[SortPreset]:
    """从 JSON 读取排序方案；若文件不存在则返回默认方案并写入磁盘。"""
    if not config_path.is_file():
        save_presets(config_path, DEFAULT_PRESETS)
        return list(DEFAULT_PRESETS)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        presets: list[SortPreset] = []
        for item in raw:
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            levels = [
                SortLevel(
                    field=str(lv.get("field", "")),
                    descending=bool(lv.get("descending", False)),
                )
                for lv in item.get("levels", [])[:3]
                if str(lv.get("field", "")) in VALID_FIELD_KEYS
            ]
            if levels:
                presets.append(SortPreset(name=name, levels=levels))
        return presets or list(DEFAULT_PRESETS)
    except (OSError, ValueError, TypeError):
        return list(DEFAULT_PRESETS)


def save_presets(config_path: Path, presets: Sequence[SortPreset]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {"name": p.name, "levels": [asdict(lv) for lv in p.levels[:3]]}
        for p in presets
    ]
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
