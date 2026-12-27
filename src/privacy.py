"""隐私脱敏投影模块：确定性、可复用脱敏函数与安全记录视图。

确保 UI 表格、右侧核验抽屉、日志与默认导出绝不泄露明文收件人姓名、手机号、转机隐私号与详细门牌地址，
同时完整保留业务核验所需的 page_id、快递公司、运单号、三段码、省市、结构化商品明细、订单备注与状态字段。
"""

from __future__ import annotations

import re
from typing import Any

from .mdparse import parse_province_city
from .models import WaybillRecord, ensure_record_page_id

# 转机隐私号（含明文 11 位与部分星号掩码 11 位）
_PRIVACY_EXT_RAW_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(\s*转\s*)(\d{2,8})(?!\d)")
_PRIVACY_EXT_MASKED_RE = re.compile(r"(?<!\d)(1[3-9]\d\*+\d{3,4})(\s*转\s*)(\d{2,8})(?!\d)")
# 标准 11 位手机号（严格边界，避免误伤 14~22 位数字运单号）
_MOBILE_11_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
# 自由文本脱敏专用：豁免带「货号/编码/SKU/款号/条码」前缀的 11 位商品编码，仍严格打码真实手机号
_PRODUCT_CODE_OR_MOBILE_11_RE = re.compile(
    r"(?P<prod>(?:货号|商家编码|商品编码|编码|SKU|款号|条形码|条码)\s*[:：#\-]?\s*1[3-9]\d{9}(?!\d))"
    r"|(?P<mob>(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d))",
    re.IGNORECASE,
)
# 固话（区号-号码）
_LANDLINE_RE = re.compile(r"(?<!\d)(0\d{2,3})([-－\s]?)(\d{2})\d{3,4}(\d{2})(?!\d)")
# 姓名字段内可能伴随的手机号/掩码号提取
_PHONE_IN_RECIPIENT_RE = re.compile(
    r"(?:1[3-9]\d{9}\s*转\s*\d{2,8}|1[3-9]\d\*+\d{3,4}\s*转\s*\d{2,8}|(?<!\d)1[3-9]\d{9}(?!\d)|1[3-9]\d\*+\d{3,4}|\*{3,}\d{4}|0\d{2,3}[-－]?\d{7,8})"
)


def _mask_single_name_token(token: str) -> str:
    s = (token or "").strip()
    if not s:
        return ""
    if "*" in s:
        return s
    if len(s) == 1:
        return "*"
    if len(s) == 2:
        return s[0] + "*"
    return s[0] + ("*" * (len(s) - 2)) + s[-1]


def mask_phone(phone: str) -> str:
    """确定性脱敏手机号、转机隐私号与固话。

    示例：
    - 13812345678 -> 138****5678
    - 13812345678 转 1234 -> 138****5678 转 ****
    - 17000001234转5678 -> 170****1234转****
    """
    raw = (phone or "").strip()
    if not raw:
        return ""

    out = _PRIVACY_EXT_RAW_RE.sub(
        lambda m: f"{m.group(1)}****{m.group(2)}{m.group(3)}{'*' * len(m.group(4))}",
        raw,
    )
    out = _PRIVACY_EXT_MASKED_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{'*' * len(m.group(3))}",
        out,
    )
    out = _MOBILE_11_RE.sub(r"\1****\2", out)
    out = _LANDLINE_RE.sub(r"\1\2\3****\4", out)

    if out != raw or "*" in out:
        return out

    # 兜底：若仍为较长纯数字号码，隐藏中间位
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 7:
        return digits[:3] + "****" + digits[-4:]
    if len(digits) >= 4:
        return digits[0] + "*" * (len(digits) - 2) + digits[-1]
    return "*" * len(raw)


def mask_name(name: str) -> str:
    """确定性脱敏收件人姓名（若混有电话号码则同步脱敏电话）。

    示例：
    - 张三丰 -> 张*丰
    - 李四 -> 李*
    - 张三丰 13812345678 -> 张*丰 138****5678
    """
    raw = (name or "").strip()
    if not raw:
        return ""

    # 若收件人字符串内附带电话，分别脱敏姓名段与电话段
    if _PHONE_IN_RECIPIENT_RE.search(raw):
        parts: list[str] = []
        last_end = 0
        for m in _PHONE_IN_RECIPIENT_RE.finditer(raw):
            prefix = raw[last_end : m.start()].strip()
            if prefix:
                parts.append(_mask_single_name_token(prefix))
            parts.append(mask_phone(m.group(0)))
            last_end = m.end()
        tail = raw[last_end:].strip()
        if tail:
            parts.append(_mask_single_name_token(tail))
        return " ".join(p for p in parts if p)

    # 多词姓名按词分别脱敏（纯中文连续名作为一个整体）
    tokens = [t for t in raw.split() if t]
    if len(tokens) == 1:
        return _mask_single_name_token(tokens[0])
    return " ".join(_mask_single_name_token(t) for t in tokens)


def mask_address(address: str, province: str = "", city: str = "") -> str:
    """地址脱敏：仅保留省/市 + '***（已脱敏）'，绝不泄露区县、街道、楼栋或门牌。"""
    addr = (address or "").strip()
    prov = (province or "").strip()
    cty = (city or "").strip()

    if not addr and not prov and not cty:
        return ""

    if (not prov or not cty) and addr:
        parsed_prov, parsed_city = parse_province_city(addr)
        prov = prov or parsed_prov
        cty = cty or parsed_city

    if prov and cty:
        prefix = prov if prov == cty else f"{prov}{cty}"
    else:
        prefix = prov or cty

    if prefix:
        return f"{prefix}***（已脱敏）"
    return "***（已脱敏）"


def redact_free_text(text: str) -> str:
    """防御性抹除自由文本中意外夹带的 11 位手机号与转机隐私号（豁免货号/编码/SKU/款号/条码 11 位商品码，不破坏 14~22 位运单号）。"""
    if not text:
        return ""
    out = _PRIVACY_EXT_RAW_RE.sub(
        lambda m: f"{m.group(1)}****{m.group(2)}{m.group(3)}{'*' * len(m.group(4))}",
        text,
    )
    out = _PRIVACY_EXT_MASKED_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{'*' * len(m.group(3))}",
        out,
    )
    out = _PRODUCT_CODE_OR_MOBILE_11_RE.sub(
        lambda m: m.group("prod") if m.group("prod") is not None else f"{m.group(3)}****{m.group(4)}",
        out,
    )
    return out


def project_safe_record(record: WaybillRecord, *, reveal_pii: bool = False) -> dict[str, Any]:
    """生成可供 UI 模型、右侧核验抽屉、日志与导出共用的安全视图字典。

    默认 reveal_pii=False：姓名/电话/地址严格脱敏，商品与备注自由文本做手机号防御性抹除，
    完整保留 page_id、carrier、tracking_no、three_seg_code、province、city、items、
    product_info、order_remark、needs_review、review_reasons、duplicate_kind、batch_state。
    """
    pid = ensure_record_page_id(record)

    if reveal_pii:
        recipient_val = record.recipient or ""
        phone_val = record.privacy_phone or ""
        address_val = record.address or ""
        product_info_val = record.product_info or ""
        order_remark_val = record.order_remark or ""
        remark_val = record.remark or ""
        items_val = [it.to_dict() for it in (record.items or [])]
    else:
        recipient_val = mask_name(record.recipient)
        phone_val = mask_phone(record.privacy_phone)
        address_val = mask_address(record.address, record.province, record.city)
        product_info_val = redact_free_text(record.product_info)
        order_remark_val = redact_free_text(record.order_remark)
        remark_val = redact_free_text(record.remark)
        items_val = []
        for it in record.items or []:
            d = it.to_dict()
            d["name"] = redact_free_text(d["name"])
            d["specification"] = redact_free_text(d["specification"])
            d["text"] = redact_free_text(d["text"])
            items_val.append(d)

    if record.quantity_issue:
        # Keep the literal rows on the record for explicit whole-sheet repair.
        # Neither a custom spreadsheet nor an unmasked one may count them.
        items_val=[]
        product_info_val=record.quantity_issue

    return {
        "page_id": pid,
        "seq": int(record.seq or 0),
        "orig_order": int(record.orig_order or 0),
        "source_file": record.source_file or "",
        "source_path": record.source_path or "",
        "source_job": record.source_job or "",
        "source_format": record.source_format or "XPS",
        "raw_lang": record.raw_lang or "",
        "page": record.page,
        "page_index": int(record.page_index or 0),
        "carrier": record.carrier or "",
        "tracking_no": record.tracking_no or "",
        "three_seg_code": record.three_seg_code or "",
        "province": record.province or "",
        "city": record.city or "",
        "transit_hub": record.transit_hub or "",
        "recipient": recipient_val,
        "privacy_phone": phone_val,
        "address": address_val,
        "items": items_val,
        "product_info": product_info_val,
        "order_remark": order_remark_val,
        "remark": remark_val,
        "sku": record.sku or "",
        "print_time": record.print_time or "",
        "received_at": record.received_at or "",
        "selected": bool(record.selected),
        "print_status": record.print_status or "",
        "parse_method": record.parse_method or "",
        "needs_review": bool(record.needs_review),
        "review_reasons": list(record.review_reasons or []),
        "is_duplicate": bool(record.is_duplicate),
        "duplicate_count": int(record.duplicate_count or 1),
        "duplicate_info": record.duplicate_info or "",
        "duplicate_kind": record.duplicate_kind or "none",
        "batch_state": record.batch_state or "pending",
        "last_batch_id": record.last_batch_id or "",
        "last_attempt_id": record.last_attempt_id or "",
        "manual_verified": bool(record.manual_verified),
        "piece_index": int(record.piece_index or 0),
        "piece_total": int(record.piece_total or 0),
        "is_multi_piece": bool(record.is_multi_piece),
        "piece_label": record.piece_label,
        "pii_redacted": not reveal_pii,
    }
