"""Resolve eligible new XPS product rows in one bounded job. No UI or database writes here."""
from dataclasses import dataclass

from . import goods_review as goods
from . import xps_profile as profiles
from .label_rows import summary_issue
from .page_evidence import inspect
from .reader import protected
from .recognition_cloud import MAX_GROUP, valid_band


def grant(api):
    if (api and api.auto_generation == api.generation and api.key()):
        return api.generation, getattr(api, "layout_consent", None)
    return ()


class Permission:
    def __init__(self, api, token, event, db):
        self.api, self.token, self.event, self.db = api, token, event, db
        self.targets = ()

    def is_set(self):
        return self.event.is_set() or grant(self.api) != self.token

    def before_send(self):
        """A change before dispatch cancels the payload. After dispatch recheck each row."""
        try:
            for ver in self.targets:
                if self.is_set() or protected(goods.verified(self.db, ver)):
                    return False
        except Exception:
            return False
        return not self.is_set()

    def wait(self, seconds):
        return self.event.wait(seconds) or self.is_set()


@dataclass(frozen=True)
class Strip:
    version: object
    page: object
    scope: str
    word: object
    recovered: tuple | None = None


def inspect_row(db, ver):
    rec = goods.verified(db, ver)
    if protected(rec) or rec.quantity_issue:
        return None
    page = profiles.for_profile(inspect(rec))
    if (page.separate_detail or page.note or page.small_print or page.uncertain_total
            or getattr(page, "size_block", None)):
        return None
    if not page.goods() and getattr(page, "ink_gap", None):
        from .strip_gap import recover
        local = recover(db, rec, page)
        return Strip(ver, page, "", None, local) if local else None
    if (len(page.goods()) != 1 or sum(w.role == "商品/数量" for w in page.words) != 1
            or not (page.crop or getattr(page, "product_strip", None)) or len(page.crop) > 250000):
        return None
    word = page.goods()[0]
    _, a, _, b = word.box
    local = profiles.caption(page)
    if (not local or not local["qty"].isdigit() or word.source != "CPU"
            or not .95 <= word.score <= 1 or word.text != page.visible
            or not valid_band(a, b) or a >= 840 or b > 865
            or (("品目" in word.text or "内装" in word.text) and not 450 <= a < 700)
            or goods.contains_private(page.visible, (rec.recipient, rec.tracking_no,
                                     rec.privacy_phone, rec.address, rec.shop_name))):
        return None
    item = profiles.product(page)
    if summary_issue(page, [item]):
        return None
    return Strip(ver, page, profiles.layout(page, rec), word)


def corroborate(row, answer):
    data = {k:v for k,v in answer.items() if k != "plan"}
    item = goods.validate(data["line"], row.page.visible, data)
    if summary_issue(row.page, [item]):
        return None
    plan = answer.get("plan")
    # A good answer alone may fill this page. Require a separate local crop
    # to succeed as well before contributing a layout observation.
    if row.scope and plan and row.word.score >= .97:
        band = profiles.Band.for_training(plan, row.word, row.page.product_strip[1])
        if profiles.reread(row.page, band.frame) is not None:
            return item, profiles.Evidence(row.scope, band, profiles.digest(profiles.compact(row.page.visible)))
    return item, None


def resolve(db, api, versions, token, stop):
    """Per-row local check, then one Flash call for distinct, eligible unresolved strips."""
    if not versions or len(versions) > MAX_GROUP:
        return [], 0, {}
    check = Permission(api, token, stop, db)
    results, observations, groups = [], {}, {}
    failed = 0
    for ver in versions:
        if check.is_set():
            return [], 0, {}
        try:
            row = inspect_row(db, ver)
            if not row:
                continue
            if row.recovered:
                item, observations[ver.page_id] = row.recovered
                results.append((ver, item))
                continue
            if row.scope:
                with db.batch_transaction(read_only=True) as c:
                    band = profiles.lookup(c, row.scope)
                if band:
                    # Nonstandard categories need the original slot and two fresh full reads.
                    plan = None if getattr(row.page, "slot_only", False) else band.target(row.word, row.page.product_strip[1])
                    item = (profiles.reread(row.page, plan) if plan else
                            profiles.confirm_nearby(row.page, band))
                    if item is not None:
                        observations[ver.page_id] = profiles.Evidence(row.scope, band, "", local=True)
                        results.append((ver, item))
                        continue
            if token and row.page.crop:
                groups.setdefault(row.page.crop, []).append(row)
        except Exception:
            failed += 1
    if not groups or check.is_set():
        return results, failed, observations

    try:
        previous = api.earlier_images(groups)
        groups = [rows for i, rows in enumerate(groups.values()) if i not in previous]
        if not groups:
            return results, failed, observations
        check.targets = tuple(r.version for rows in groups for r in rows)
        strips = [(r.page.crop, r.word.box[1], r.word.box[3]) for r, *_ in groups]
        answers = api.read_layouts(strips, cancel=check, generation=token[0])
        if check.is_set():
            return [], 0, {}
        check.targets = ()
    except Exception:
        return results, failed+sum(map(len, groups)), observations

    for rows, answer in zip(groups, answers, strict=True):
        for row in rows:
            if check.is_set():
                return [], 0, {}
            try:
                if protected(goods.verified(db, row.version)):
                    continue
                # Identical pixels can occur at different Y coordinates. The
                # response's crop is bound to the first position we submitted.
                # Recheck the merchandise on each page, never reuse a foreign plan.
                same_place = (row.scope == rows[0].scope and
                              row.word.box[1::2] == rows[0].word.box[1::2])
                found = corroborate(row, answer if same_place else dict(answer, plan=None))
                if found:
                    item, proof = found
                    results.append((row.version, item))
                    if proof:
                        observations[row.version.page_id] = proof
                else:
                    failed += 1
            except Exception:
                failed += 1
    return results, failed, observations
