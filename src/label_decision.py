"""Resolve tracking evidence by field role, independently of the carrier's layout."""
from dataclasses import dataclass
import re
from unicodedata import normalize

from .carriers import is_valid_tracking_no, non_shipment_ids

# QR payloads, EAN/UPC stock labels and unknown symbologies are not linear
# shipping evidence. Never throw away the format before making this decision.
LINEAR = frozenset({"CODE128", "CODE39", "CODE93", "ITF", "CODABAR", "RAW"})
_LABEL = re.compile(
    r"(?P<parent>母(?:件?运单号|件?单号|件号))|(?P<child>子(?:件?运单号|件?单号|件号))|"
    r"(?P<main>快递运单号|快递单号|运单号码?|物流单号|物流号|面单号|快递号|运单编号|"
    r"(?<![A-Z0-9])(?:TRACKING(?:\s*(?:NO\.?|NUMBER|ID))?|AWB(?:\s*NO\.?)?|WAYBILL(?:\s*NO\.?)?))"
)
_TOKEN = re.compile(r"\s*[:#=]?\s*([A-Z0-9]{10,24})(?![A-Z0-9_/-])")
_PARCEL = re.compile(r"(?<![A-Z0-9])([A-Z0-9]{10,24})[-_/]\d")
# A number split across print runs can contradict a barcode. It cannot
# independently supply a shipment ID, even when deleting spaces gives a match.
_SPACED = re.compile(
    r"\s*[:#=]?\s*([A-Z]{1,5}[ \t]+\d{10,22}|"
    r"(?:[A-Z]{1,5}[ \t]*)?\d{1,10}(?:[ \t]+\d{1,12}){1,6})(?![A-Z0-9_/-])"
)


def canonical(value):
    return normalize("NFKC", value or "").strip().upper()


def linear_format(fmt):
    return str(fmt).replace(" ", "").upper() in LINEAR


def tracking(value, fmt, rules=None):
    if not linear_format(fmt):
        return ""
    number = canonical(value)
    return number if is_valid_tracking_no(number, rules=rules) else ""


def linear_numbers(pairs, rules=None):
    return [n for raw, fmt in pairs if (n := tracking(raw, fmt, rules))]


def matrix_checks(pairs):
    """A second explicit carrier ID in a matrix code warrants inspection.
    Purely numeric QR payloads are common order, sorting and service IDs.
    """
    return {n for raw, fmt in pairs
            if str(fmt).replace(" ", "").upper() in {"QRCODE", "DATAMATRIX", "AZTEC", "PDF417"}
            if (n := canonical(raw)) and n[0].isalpha() and is_valid_tracking_no(n)}


@dataclass(frozen=True)
class Choice:
    number: str
    conflict: bool
    excluded: frozenset[str]
    parent: str = ""

    def allowed(self, candidates):
        """Keep extra candidates subject to the same field and parcel rules."""
        return set(candidates) - self.excluded - {self.parent}


def _product_symbol(runs, bars, primary, excluded):
    """A GTIN in Code 128 is ambiguous until BOTH roles are independently printed.

    The check digit is necessary here, never sufficient. A bare order ID,
    a SKU or a string returned by OCR does not count as an original field.
    """
    if len(bars) != 2 or len(primary) != 1 or not primary < bars:
        return ""
    shipment, = primary
    product, = bars-primary
    if (not shipment[0].isalpha() or product not in excluded or len(set(product)) < 3
            or not re.fullmatch(r"[0-9]{12,14}", product)
            or sum(int(d)*(3 if i%2 else 1) for i,d in enumerate(reversed(product))) % 10):
        return ""
    if (any(re.fullmatch(r"(?:快递单号|运单号|物流单号)\s*:\s*"+re.escape(shipment), t) for t in runs)
            and any(re.fullmatch(r"商品条码\s*:\s*"+product, t) for t in runs)):
        return product
    return ""


def decide(lines, symbols, *, weak=(), matrix=(), runs=(), current=""):
    """Use the same page evidence for capture, preview, reprint and local readers.

    The caller owns any existing record. This function cannot change manual or
    historical fields. Weak readings may veto a result, never create one.
    """
    bars = set(symbols)
    native = set()
    parents, children, primary = set(), set(), set()
    auxiliary = set()
    partial = set()
    checks = set(weak)
    for line in lines:
        row = canonical(line)
        auxiliary.update(non_shipment_ids(row))
        partial.update(_PARCEL.findall(row))
        for field in _LABEL.finditer(row):
            token = _TOKEN.match(row, field.end())
            if token and is_valid_tracking_no(token[1]):
                bucket = parents if field["parent"] else children if field["child"] else primary
                bucket.add(token[1])
            elif spaced := _SPACED.match(row, field.end()):
                joined = "".join(spaced[1].split())
                if is_valid_tracking_no(joined):
                    checks.add(joined)
        if row and row[0].isalpha() and is_valid_tracking_no(row):
            native.add(row)
    # Some drivers place two complete runs on the same physical baseline.
    visible = tuple(map(canonical, runs))
    for value in visible:
        if value and value[0].isalpha() and is_valid_tracking_no(value):
            native.add(value)
    excluded = (auxiliary | (partial - bars)) - (parents | children | primary)
    native.difference_update(excluded)
    if not parents and not children:
        stock = _product_symbol(visible, bars, primary, excluded)
        if stock:
            bars.remove(stock)
    # A mother number printed on a child label is a cross-reference only when
    # its single matching child symbol proves that role. Two bars never cancel.
    parent = ""
    if (len(parents) == len(children) == 1 and children == bars and
            not parents & children and not parents & primary and
            all(n.startswith("SF") for n in parents | children)):
        parent = next(iter(parents))
    printed = (primary | children | parents | native) - {parent}
    evidence = bars | printed
    if evidence:
        checks.update(matrix)
    conflict = (len(evidence | checks) > 1 or bool(bars & excluded)
                or bool(canonical(current) in excluded))
    # The old free-text rules still decide bare unlabelled numbers.
    candidates = bars | primary | children | (parents - {parent})
    number = next(iter(candidates)) if len(candidates) == 1 and not conflict else ""
    return Choice(number, conflict, frozenset(excluded), parent)


def ocr_disagrees(labels, number, symbols):
    """Use reliable labelled OCR as a veto only, never as a fallback number."""
    value = canonical(number)
    if not value:
        return False
    fields = [row for line in labels if (row := canonical(line))
              and (_LABEL.search(row) or non_shipment_ids(row))]
    if not fields:
        return False
    choice = decide(fields, symbols or (value,), current=value)
    return choice.conflict or bool(choice.number and choice.number != value)


def visible_runs(page):
    if page is None:
        return ()
    glyphs, width, height, _ = page
    return (g.text for g in glyphs if 0 <= g.x < width and 0 <= g.y <= height)
