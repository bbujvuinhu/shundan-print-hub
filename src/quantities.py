"""Read-only presentation of reviewed quantities. Never convert distinct units."""
from collections import Counter


def totals(pairs):
    counts = Counter()
    for unit, n in pairs:
        if n and int(n) > 0:
            counts[unit or "件"] += int(n)
    return {u: counts[u] for u in sorted(counts, key=lambda u: (u != "件", u))}


def goods(items):
    return totals((g.get("unit"), g["qty"]) for g in items)


def grouped(report):
    return totals((g.get("unit"), g["units"]) for g in report["groups"])


def unit_at(line, index):
    units = getattr(line, "item_units", ())
    return (units[index] if index < len(units) else None) or "件"


def selection(lines):
    return totals((unit_at(r, i), item[-1]) for r in lines for i, item in enumerate(r.items))


def text(counts, empty="待核"):
    return "、".join(f"{n} {unit}" for unit, n in counts.items()) or empty


def standard(counts):
    return not counts or list(counts) == ["件"]


def annotate(cell, counts):
    """Keep the original numeric cell and column order for downstream imports."""
    from openpyxl.comments import Comment
    cell.comment = Comment(f"{text(counts)}。不同单位不换算，合计仅保留原数值，详见分单位数量。", "顺单")
    if counts:
        label = text(counts).replace('"', '""')
        if len(label) < 100:
            cell.number_format = f'0"（{label}）"'


def column(counts, legacy="件数", prefix=""):
    if standard(counts):
        return legacy
    return prefix + "数量" + ("合计" if len(counts) > 1 else f"（{next(iter(counts))}）")


def cell(counts):
    return str(counts["件"]) if list(counts) == ["件"] else text(counts, "—")


def order_count(n):
    return f"{n} 单" if n else "无平台订单号"
