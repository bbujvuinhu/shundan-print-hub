"""数据驱动的快递公司识别规则加载与消歧引擎（支持外部 carriers.json 覆盖）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .paths import get_base_dir


@dataclass(frozen=True)
class CarrierRule:
    """快递公司识别与版面微调规则。"""

    name: str
    tracking_patterns: tuple[re.Pattern[str], ...]
    page_keywords: tuple[str, ...] = ()
    strong_tracking_prefix: bool = False
    strong_prefix_patterns: tuple[re.Pattern[str], ...] = ()
    three_seg_patterns: tuple[re.Pattern[str], ...] = ()
    has_transit_band: bool = False
    has_stub_sort_code: bool = False
    extra_ignore_patterns: tuple[re.Pattern[str], ...] = ()


# 内置默认规则（与项目根目录 carriers.json 保持一致，确保单文件打包无外部文件时也能正常运行）
DEFAULT_CARRIERS_DATA: list[dict] = [
    {
        "name": "顺丰",
        "tracking_patterns": [r"\bSF\d{12,15}\b"],
        "page_keywords": ["顺丰", "顺丰速运", "sf-express", "95338", "SF Express"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [
            r"^\d{3}[A-Z]?-[A-Z0-9]{2,5}(?:-[A-Z0-9]{1,5})?$",
            r"^\d{3}\s+[A-Z0-9]{2,5}(?:\s+[A-Z0-9]{1,5})?$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"顺丰速运", r"sf-express", r"95338"],
    },
    {
        "name": "圆通",
        "tracking_patterns": [r"\bYT\d{13}\b", r"\bYTG\d{12,13}\b"],
        "page_keywords": ["圆通", "圆通速递", "yto.net", "95554"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [
            r"^[A-Z0-9]{2,4}-[A-Z0-9]{2,4}-[A-Z0-9]{2,4}(?:-[A-Z0-9]{1,4})?$",
        ],
        "has_transit_band": False,
        "has_stub_sort_code": True,
        "extra_ignore_patterns": [r"yto\.net", r"95554"],
    },
    {
        "name": "极兔",
        "tracking_patterns": [r"\bJT\d{13}\b"],
        "page_keywords": ["极兔", "极兔速递", "jtexpress", "956025"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [
            r"^[A-Z0-9]{2,4}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$",
            r"^\d{3}\s+[A-Z0-9-]+$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"jtexpress", r"956025"],
    },
    {
        "name": "京东",
        "tracking_patterns": [r"\bJD[A-Z0-9]{10,16}\b"],
        "page_keywords": ["京东", "京东物流", "京东快递", "jdl.com", "jdwl.com", "950616"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [
            r"^\d{3}-[A-Z0-9]{2,6}-[A-Z0-9]{1,6}$",
            r"^[A-Z0-9]{2,4}\s+\d{2,4}-[A-Z0-9]{2,5}$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"jdl\.com", r"jdwl\.com", r"950616"],
    },
    {
        "name": "德邦",
        "tracking_patterns": [r"\bDPK\d{10,14}\b", r"\bDPK[A-Z0-9]{10,14}\b", r"\bDPL\d{12}\b"],
        "page_keywords": ["德邦", "德邦快递", "deppon.com", "95353"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [r"^[A-Z0-9]{2,5}-[A-Z0-9]{2,5}(?:-[A-Z0-9]{1,5})?$"],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"deppon\.com", r"95353"],
    },
    {
        "name": "菜鸟速递/丹鸟",
        "tracking_patterns": [r"\b(?:CN|DN)\d{12,14}\b", r"\bCN[A-Z0-9]{12,15}\b", r"\b61\d{13}\b"],
        "page_keywords": ["菜鸟速递", "丹鸟", "cainiao", "danniao", "400-178-7878", "9519666"],
        "strong_tracking_prefix": False,
        "strong_prefix_patterns": [r"\b(?:CN|DN)[A-Z0-9]{12,15}\b"],
        "three_seg_patterns": [r"^[A-Z0-9]{2,4}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$"],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"cainiao", r"danniao", r"9519666"],
    },
    {
        "name": "中通",
        "tracking_patterns": [r"\b(?:73|75|78|79)\d{12}\b", r"\b(?:73|75|78|79)\d{10}\b"],
        "page_keywords": ["www.zto.com", "zto.com", "中通", "中通快递", "95311"],
        "strong_tracking_prefix": False,
        "three_seg_patterns": [
            r"^\d{3}-\s*[A-Z0-9]+(?:\s+[A-Z0-9\[\]]+)+$",
            r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [
            r"本次服务使用中通官网",
            r"www\.zto\.com",
            r"95311",
            r"公示的快递服务",
            r"协议条款",
            r"您对此单的签收代表",
            r"您已收到快件",
            r"包装完好无损",
        ],
    },
    {
        "name": "韵达",
        "tracking_patterns": [r"\b(?:31|38|39|43|46|47)\d{11,13}\b"],
        "page_keywords": ["韵达", "韵达快递", "yundaex.com", "95546"],
        "strong_tracking_prefix": False,
        "three_seg_patterns": [
            r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$",
            r"^\d{3}\s+\d{2,4}\s+[A-Z0-9-]+$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"yundaex\.com", r"95546"],
    },
    {
        "name": "申通",
        "tracking_patterns": [r"\b77\d{13}\b", r"\b(?:26|33|36|55|66|88)\d{10,11}\b"],
        "page_keywords": ["申通", "申通快递", "sto.cn", "www.sto.cn", "95543"],
        "strong_tracking_prefix": False,
        "three_seg_patterns": [
            r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$",
            r"^[A-Z0-9]{3}\s+[A-Z0-9]{2,5}\s+[A-Z0-9]{2,5}$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"sto\.cn", r"95543"],
    },
    {
        "name": "邮政/EMS",
        "tracking_patterns": [
            r"\bE[A-Z]\d{9}[A-Z]{2}\b",
            r"\b[A-Z]{2}\d{9}(?:CN|CS)\b",
            r"\b(?:98|97|96|99|11|12)\d{11}\b",
        ],
        "page_keywords": ["邮政", "中国邮政", "EMS", "ems.com.cn", "11183", "11185"],
        "strong_tracking_prefix": False,
        "strong_prefix_patterns": [r"\bE[A-Z]\d{9}[A-Z]{2}\b", r"\b[A-Z]{2}\d{9}(?:CN|CS)\b"],
        "three_seg_patterns": [
            r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$",
            r"^\d{3}\s+\d{3}\s+\d{2,4}$",
        ],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"ems\.com\.cn", r"11183", r"11185"],
    },
    {
        "name": "百世",
        "tracking_patterns": [r"\bBS\d{12,14}\b", r"\b(?:50|51|55|70|71)\d{11,13}\b"],
        "page_keywords": ["百世", "百世快递", "800bestex", "best-inc", "95320"],
        "strong_tracking_prefix": False,
        "strong_prefix_patterns": [r"\bBS\d{12,14}\b"],
        "three_seg_patterns": [r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$"],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"800bestex", r"best-inc", r"95320"],
    },
    {
        "name": "丰网",
        "tracking_patterns": [r"\bFW\d{12,14}\b", r"\b(?:66|68)\d{11,13}\b"],
        "page_keywords": ["丰网", "丰网速运", "fengwang", "400-889-5543"],
        "strong_tracking_prefix": False,
        "strong_prefix_patterns": [r"\bFW\d{12,14}\b"],
        "three_seg_patterns": [r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$"],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"fengwang", r"400-889-5543"],
    },
    {
        "name": "众邮",
        "tracking_patterns": [r"\bZY\d{12,14}\b", r"\bJYM\d{12,14}\b"],
        "page_keywords": ["众邮", "众邮快递", "zhongyou", "400-820-9555"],
        "strong_tracking_prefix": True,
        "three_seg_patterns": [r"^\d{3}-[A-Z0-9]{2,5}-[A-Z0-9]{1,5}$"],
        "has_transit_band": True,
        "has_stub_sort_code": False,
        "extra_ignore_patterns": [r"zhongyou", r"400-820-9555"],
    },
]

GENERIC_TRACKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:SF|JT|JD|ST|STO|YD|EMS|DB|DPK|DPL|KY|TT|YT|YTG|ZTO|BS|FW|ZY|JYM|CN|DN)[A-Z0-9]{10,16}\b"),
    re.compile(r"\b\d{12,18}\b"),
)

_DETACHED_PREFIX = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,5})\s+(\d{10,22})(?![A-Za-z0-9_/-])")
_PRIVACY_PHONE_CLEAN_RE = re.compile(r"\d{11}\s*转\s*\d{3,6}")
_PRINT_TIME_CLEAN_RE = re.compile(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2}:\d{2}")
# 电商订单号/交易号防误撞屏蔽：紧邻订单标签的数字/编码串绝不作为运单号候选
_ORDER_ID_MASK_RE = re.compile(
    r"(?:订单编号|订单号|交易单号|交易号|子订单号?|外部单号|平台单号|网店单号|原始单号|电商单号|商户单号|关联单号|"
    r"(?:商品|订单|货品|店铺|库存)\s*(?:ID|编号)|交易流水号|取件码|退货码|验证码|"
    r"商品(?:编码|条码|编号|货号)|货品编码|商家编码|商品码|货号|批次号|货品编号|(?<![a-zA-Z])SKU(?:编码|编号|号|码)?|"
    r"\bOrder\s*(?:No\.?|ID|Num(?:ber)?|#)?|\bTrade\s*(?:No\.?|ID)?|\bSubOrder\s*(?:No\.?|ID)?|\bTID)"
    r"\s*[:：=#]?\s*([A-Za-z0-9\-_]{6,32})(?![A-Za-z0-9\-_])",
    re.IGNORECASE,
)
_URL_LIKE_RE = re.compile(r"(?:https?://|www\.|://|\.(?:com|cn|net|org|io)/)", re.IGNORECASE)
_CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fa5]")
_NON_TRACKING_PREFIXES = (
    "HTTP",
    "HTTPS",
    "WWW",
    "URL",
    "ORD",
    "ORDER",
    "TID",
    "TRADE",
    "SKU",
    "ITEM",
    "BATCH",
    "BOX",
    "PO",
    "SO",
    "TEL",
    "FAX",
)


def non_shipment_ids(line: str) -> set[str]:
    """Keep the same field boundaries when checking bars and reading the text."""
    return {match[1].upper() for match in _ORDER_ID_MASK_RE.finditer(line)}


def is_valid_tracking_no(
    candidate: str,
    rules: Sequence[CarrierRule] | None = None,
) -> bool:
    """严格校验字符串是否为合法运单号（拒绝 URL、中文、分拣短码、连字符三段码及非运单前缀）。"""
    s = (candidate or "").strip()
    if not s or len(s) < 10 or len(s) > 24:
        return False
    if _URL_LIKE_RE.search(s) or _CHINESE_CHAR_RE.search(s):
        return False
    # 运单号不应含空格、连字符、斜杠、冒号等分拣码/时间分隔符
    if not re.fullmatch(r"[A-Za-z0-9]{10,24}", s):
        return False

    su = s.upper()
    for bad_prefix in _NON_TRACKING_PREFIXES:
        if su.startswith(bad_prefix):
            return False

    active_rules = rules if rules is not None else get_carrier_rules()
    for rule in active_rules:
        for pat in rule.tracking_patterns:
            if pat.fullmatch(su) or pat.fullmatch(s):
                return True
        for pat in rule.strong_prefix_patterns:
            if pat.fullmatch(su) or pat.fullmatch(s):
                return True

    for pat in GENERIC_TRACKING_PATTERNS:
        if pat.fullmatch(su) or pat.fullmatch(s):
            return True

    # 允许 12~22 位纯数字长单号（如部分特殊渠道或带前导零的 18 位单号）
    if re.fullmatch(r"\d{12,22}", s):
        return True

    return False


def select_best_tracking_from_barcodes(
    barcode_texts: Sequence[str],
    rules: Sequence[CarrierRule] | None = None,
) -> tuple[CarrierRule | None, str, str]:
    """从多个条码解码候选中筛选合法主运单号，绝不把 URL、二维码跳转或分拣码塞入运单号。"""
    active_rules = rules if rules is not None else get_carrier_rules()
    valid_candidates: list[str] = []
    seen: set[str] = set()
    for raw in barcode_texts:
        txt = (raw or "").strip()
        if not txt:
            continue
        # 跳过 URL / 中文 / 含分隔符的二维码负载（先检查整体，再拒绝 URL）
        if _URL_LIKE_RE.search(txt) or _CHINESE_CHAR_RE.search(txt):
            continue
        if is_valid_tracking_no(txt, rules=active_rules):
            key = txt.upper()
            if key not in seen:
                seen.add(key)
                valid_candidates.append(txt)

    if not valid_candidates:
        return None, "", "待确认"

    # 优先选强前缀匹配的候选，其次选命中唯一快递规则的候选，最后选合法通用单号
    best_strong: tuple[CarrierRule | None, str, str] | None = None
    best_rule: tuple[CarrierRule | None, str, str] | None = None
    best_generic: tuple[CarrierRule | None, str, str] | None = None

    for cand in valid_candidates:
        rule, tn, carrier = identify_carrier_and_tracking(cand, rules=active_rules)
        if tn.upper() != cand.upper():
            # The text recognizer is allowed to match a substring. A complete
            # symbol (including a long zero-prefixed number) must stay intact.
            if best_generic is None:
                best_generic = (None, cand.upper(), "待确认")
            continue
        if rule is not None:
            is_strong = rule.strong_tracking_prefix or any(
                p.fullmatch(tn) or p.fullmatch(tn.upper()) for p in rule.strong_prefix_patterns
            )
            if is_strong and best_strong is None:
                best_strong = (rule, tn, carrier)
            elif best_rule is None:
                best_rule = (rule, tn, carrier)
        elif best_generic is None:
            best_generic = (None, tn, carrier)

    return best_strong or best_rule or best_generic or (None, "", "待确认")


def _compile_rule(entry: dict) -> CarrierRule:
    name = str(entry.get("name", "")).strip()
    if not name:
        raise ValueError("快递规则缺少 name 字段")
    tpats = tuple(re.compile(p) for p in entry.get("tracking_patterns", []) if p)
    spats = tuple(re.compile(p) for p in entry.get("strong_prefix_patterns", []) if p)
    tspats = tuple(re.compile(p) for p in entry.get("three_seg_patterns", []) if p)
    ipats = tuple(re.compile(p, re.IGNORECASE) for p in entry.get("extra_ignore_patterns", []) if p)
    kws = tuple(str(k) for k in entry.get("page_keywords", []) if k)
    return CarrierRule(
        name=name,
        tracking_patterns=tpats,
        page_keywords=kws,
        strong_tracking_prefix=bool(entry.get("strong_tracking_prefix", False)),
        strong_prefix_patterns=spats,
        three_seg_patterns=tspats,
        has_transit_band=bool(entry.get("has_transit_band", False)),
        has_stub_sort_code=bool(entry.get("has_stub_sort_code", False)),
        extra_ignore_patterns=ipats,
    )


def find_carriers_json(base_dir: Path | None = None) -> Path | None:
    root = base_dir or get_base_dir()
    for cand in (root / "carriers.json", root / "config" / "carriers.json"):
        if cand.is_file():
            return cand
    return None


def load_carrier_rules(path: str | Path | None = None) -> tuple[CarrierRule, ...]:
    """从外部 carriers.json 加载规则；不存在或解析失败时回退内置默认规则。"""
    target: Path | None = Path(path) if path is not None else find_carriers_json()
    if target is not None and target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            entries = raw.get("carriers", raw) if isinstance(raw, dict) else raw
            if isinstance(entries, list):
                rules = tuple(_compile_rule(item) for item in entries if isinstance(item, dict))
                if rules:
                    return rules
        except (OSError, ValueError, TypeError, re.error):
            pass
    return tuple(_compile_rule(item) for item in DEFAULT_CARRIERS_DATA)


_CACHED_RULES: tuple[CarrierRule, ...] | None = None


def get_carrier_rules(force_reload: bool = False, path: str | Path | None = None) -> tuple[CarrierRule, ...]:
    global _CACHED_RULES
    if force_reload or path is not None or _CACHED_RULES is None:
        rules = load_carrier_rules(path)
        if path is None:
            _CACHED_RULES = rules
        return rules
    return _CACHED_RULES


def _keyword_score(full_text_lower: str, rule: CarrierRule) -> int:
    hits = 0
    for kw in rule.page_keywords:
        if kw.lower() in full_text_lower:
            hits += 1
    return hits


def identify_carrier_and_tracking(
    full_text: str,
    rules: Sequence[CarrierRule] | None = None,
) -> tuple[CarrierRule | None, str, str]:
    """根据页面文本识别 (CarrierRule | None, tracking_no, carrier_name)。

    消歧策略：
    1. 强前缀单号（SF/YT/JT/JD/DPK/ZY/CN/DN/BS/FW/EMS国际码等）优先；多条冲突时用页面关键词消歧。
    2. 非强前缀（纯数字）单号：收集全部命中的快递规则；
       - 若有多家正则冲突，使用页面关键词（官网、客服电话、名称）消歧；
       - 仅在关键词明确唯一命中时确认，否则标「待确认」绝不瞎猜；
       - 若无冲突（唯一一家正则命中），直接确认该快递。
    3. 均未命中时用通用正则提取单号，若有唯一页面关键词命中则确认，否则标「待确认」。
    """
    active_rules = rules if rules is not None else get_carrier_rules()
    sanitized = _PRIVACY_PHONE_CLEAN_RE.sub(" ", full_text)
    sanitized = _PRINT_TIME_CLEAN_RE.sub(" ", sanitized)
    sanitized = _ORDER_ID_MASK_RE.sub(" ", sanitized)
    # A detached courier prefix must not turn the remainder into a different
    # numeric shipment. Only a complete independent symbol can confirm it.
    sanitized = _DETACHED_PREFIX.sub(
        lambda m: " " if is_valid_tracking_no(m[1]+m[2], rules=active_rules) else m[0], sanitized)
    text_lower = full_text.lower()

    # 1. 强前缀匹配
    strong_hits: list[tuple[CarrierRule, str, int]] = []
    for rule in active_rules:
        pats = rule.tracking_patterns if rule.strong_tracking_prefix else rule.strong_prefix_patterns
        for pat in pats:
            m = pat.search(sanitized)
            if m:
                strong_hits.append((rule, m.group(0), _keyword_score(text_lower, rule)))
                break

    if strong_hits:
        if len(strong_hits) == 1:
            r, tn, _ = strong_hits[0]
            return r, tn, r.name
        # 多家强前缀冲突：用页面关键词消歧
        max_kw = max(item[2] for item in strong_hits)
        if max_kw > 0:
            best = [item for item in strong_hits if item[2] == max_kw]
            if len(best) == 1:
                return best[0][0], best[0][1], best[0][0].name
        return None, strong_hits[0][1], "待确认"

    # 2. 常规单号正则匹配（纯数字等）
    normal_hits: list[tuple[CarrierRule, str, int]] = []
    for rule in active_rules:
        for pat in rule.tracking_patterns:
            m = pat.search(sanitized)
            if m:
                normal_hits.append((rule, m.group(0), _keyword_score(text_lower, rule)))
                break

    if normal_hits:
        # 先看是否有页面关键词命中（可消歧冲突，也优先于无关键词的误撞）
        kw_hits = [item for item in normal_hits if item[2] > 0]
        if kw_hits:
            max_kw = max(item[2] for item in kw_hits)
            top_kw = [item for item in kw_hits if item[2] == max_kw]
            if len(top_kw) == 1:
                return top_kw[0][0], top_kw[0][1], top_kw[0][0].name
            return None, top_kw[0][1], "待确认"

        # 无页面关键词命中：仅当恰好唯一一家正则命中时才确认；多家冲突标「待确认」
        if len(normal_hits) == 1:
            r, tn, _ = normal_hits[0]
            return r, tn, r.name
        return None, normal_hits[0][1], "待确认"

    # 3. 通用单号兜底
    generic_tn = ""
    for pat in GENERIC_TRACKING_PATTERNS:
        m = pat.search(sanitized)
        if m:
            generic_tn = m.group(0)
            break

    # 若仅有页面关键词唯一命中，仍可确定快递
    kw_only = [(r, _keyword_score(text_lower, r)) for r in active_rules]
    kw_only = [item for item in kw_only if item[1] > 0]
    if kw_only:
        max_kw = max(item[1] for item in kw_only)
        top_kw = [item for item in kw_only if item[1] == max_kw]
        if len(top_kw) == 1:
            return top_kw[0][0], generic_tn, top_kw[0][0].name

    return None, generic_tn, "待确认"
