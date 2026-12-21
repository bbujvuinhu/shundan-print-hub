"""只对当前包请求原件。图像局部显示与联网授权完全分离。"""
from __future__ import annotations

from html import escape
import json
from pathlib import Path
import re
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout

from ..dispatch import LABEL
from ..document_source import LocalBook
from ..history_db import compute_file_sha256
from ..mdparse import extract_page_glyphs_and_size
from ..work_tasks import GUIDE, reason


def _line_crop(rec):
    """只显示可分离的文字层商品行。复杂变换、图码混排、相邻隐私行一律不自动展示。"""
    with LocalBook(Path(rec.source_path)) as book:
        if book.digest != rec.file_sha256:
            return None, "面单已变化，不能作为当前证据"
        if book.kind != "xps":
            return None, "此格式无可用商品裁片"
        raw = book.pages[rec.page_index - 1][2]
        if re.search(rb"ImageBrush|RenderTransform|<Canvas|Indices=|OpacityMask|<Image", raw):
            return None, "复杂版面已遮盖，请局部重读"
        glyphs, width, height = extract_page_glyphs_and_size(raw, visible_only=True)
        safe = []
        for g in glyphs:
            if (re.fullmatch(r"(?:商品名称|商品|品名|货品|商品明细)[:：][\u4e00-\u9fffA-Za-z ]{2,24}"
                             r"(?:[（(][\u4e00-\u9fffA-Za-z\d ]{1,12}[）)])?(?:\s*[×x*]\s*\d{1,4}件?)?", g.text)
                    and not re.search("收件|地址|姓名|电话|快递|寄件|联系|街道|指令|忽略|订单|发货|打印", g.text)
                    and not any(v and v in g.text for v in (rec.recipient,rec.address,rec.privacy_phone,rec.tracking_no))):
                safe.append(g)
        if not safe or not width or not height or len(safe) > 8:
            return None, "未找到可安全显示的商品行，其余区域已遮盖"
        for g in safe:
            if (not 0 < g.font_size < height / 10 or
                    any(o is not g and abs(g.y-o.y) < 1.6*max(g.font_size,o.font_size) for o in glyphs)):
                return None, "商品与其他内容相邻，已遮盖"
        # WPF 普通预览会裁白边，不能用整页坐标反算隐私区。只让原页白名单字形进入渲染器。
        import tempfile
        import zipfile
        from xml.etree import ElementTree as ET
        from ..preview_worker import get_default_preview_worker
        from ..xps_rewriter import PageSpec, build_reordered_xps_file
        from io import BytesIO
        from ..xps_rewriter import build_reordered_xps_bytes
        with BytesIO() as masked:
            src = BytesIO(build_reordered_xps_bytes([PageSpec(rec.source_path, rec.page_index)], apply_geometry=False))
            copied = 0
            with zipfile.ZipFile(src) as z, zipfile.ZipFile(masked,"w") as out:
                for entry in z.namelist():
                    content = z.read(entry)
                    if entry.lower().endswith(".fpage"):
                        root = ET.fromstring(content)
                        namespace = root.tag.split("}")[0]+"}"
                        page = ET.Element(root.tag, {k:root.attrib[k] for k in ("Width","Height")})
                        page.set("{http://www.w3.org/XML/1998/namespace}lang","zh-CN")
                        for glyph in root.iter(namespace+"Glyphs"):
                            if glyph.get("UnicodeString") not in {g.raw_text for g in safe}:
                                continue
                            attrs = {k:glyph.attrib[k] for k in ("OriginX","OriginY","FontRenderingEmSize","FontUri","UnicodeString")}
                            ET.SubElement(page, glyph.tag, dict(attrs, Fill="#162B42"))
                            copied += 1
                        content = ET.tostring(page, encoding="utf-8")
                    out.writestr(entry,content)
            if copied != len(safe) or compute_file_sha256(Path(rec.source_path)) != book.digest:
                return None, "商品字形或原件已变，不能展示"
            result = get_default_preview_worker().render_standard_xps(
                masked.getvalue(), dpi=192, max_width=1000, max_dim=1400, timeout_sec=12, use_cache=False)
            if not result.ok:
                return None, "未能渲染商品行，请重试"
            return result.png_bytes, ""


def _check(rec, origins):
    verified = set()
    errors = []
    for origin in origins:
        path, sha = origin.get("path"), origin.get("sha")
        if (path,sha) in verified:
            continue
        verified.add((path,sha))
        if not path:
            errors.append("无表格原路径，仅显示留存值")
            continue
        try:
            if compute_file_sha256(Path(path)) != sha:
                errors.append("原表已变，仅显示导入快照")
        except OSError:
            errors.append("原表不可用，仅显示导入快照")
    if rec is None:
        return None, "未唯一关联原页", errors
    try:
        data, message = _line_crop(rec)
        return data, message, errors
    except Exception:
        return None, "原图不可用，请恢复原件后重试", errors


def compare(p, rec, goods):
    title = reason(p)
    rows = [] if p.get("orphan") else p["items"]
    diff = set()
    if title == "同号跨店":
        diff = {k for k in ("platform","shop") if len({r[k] for r in rows}) > 1}
    elif title == "重复明细":
        diff.add("line")
    elif title in ("拆包缺分摊", "合包缺分摊", "件数不明"):
        diff.add("qty")
    elif title == "缺少品名":
        diff = {k for k in ("product","sku") if any(not r[k] for r in rows)}
    if len(goods) == len(rows) == 1:
        for k in ("product","spec","qty","sku"):
            if goods[0][k] and rows[0][k] and str(goods[0][k]) != rows[0][k]:
                diff.add(k)

    def field(r, k, name=""):
        value = escape(str(r.get(k) or "空白"))
        if k in diff:
            return f'<span style="background:#ffe6bd;color:#803900"><b>{escape(name or LABEL[k])} {value}</b></span>'
        return value

    def product(r, qty_label=""):
        return (field(r, "product")+"　"+field(r,"spec")+"　"+field(r,"qty",qty_label)+" 件"+
                ("　编码 "+field(r, "sku") if r.get("sku") or "sku" in diff else ""))

    def origin(text):
        return '<span style="font-size:12px;color:#516781">'+escape(text)+'</span>'

    lines = []
    if rec:
        lines.append(origin(f"面单　{Path(rec.source_path).name}　第 {rec.page_index} 页"))
        lines.extend(product(r) for r in goods)
        if not goods:
            lines.append("商品区没有可读明细")
    else:
        lines.append("未唯一关联面单，请核对来源")
    if not rows:
        lines.append("尚未关联表格，补表后核对归属与实装量")
    for r in rows:
        o = r.get("_origin", {})
        lines.append(origin(f'{o.get("file","无原表")}　第 {o.get("row","—")} 行　{r["source"]}'))
        qty_label = o.get("quantity_column", "") if not r.get("packing") else "件数"
        identity=field(r,"platform")+"　"+field(r,"shop")+"　"+("明细 " if "line" not in diff else "")+field(r,"line")
        if title in ("同号跨店","重复明细"):
            lines.append(identity)
        else:
            lines.append(product(r, qty_label))
            lines.append(identity)
            lines.append(origin(f'订单 {r["order"]}　包裹 {r["parcel"] or "未填"}'))
        if r.get("_manual") or r.get("source") == "已核商品映射":
            lines.append(origin("已核正，原表　"+" ".join(str(o.get(k) or "—") for k in ("product","spec","qty","sku"))))
    if title in ("同号跨店","重复明细"):
        for r in rows:
            lines.append(origin(f'订单 {r["order"]}　包裹 {r["parcel"] or "未填"}'))
            lines.append(product(r))
    return "<br>".join(lines)


class Proof(QFrame):
    def __init__(self, owner):
        super().__init__()
        self.w = owner
        self.setObjectName("proof")
        self.setStyleSheet("QFrame#proof {background:#f3f6f9;border-left:3px solid #adc8ed;} "
                           "QTextBrowser {background:white;border:0;font-size:14px;}")
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 6, 10, 7)
        root.setSpacing(5)
        top = QHBoxLayout()
        root.addLayout(top)
        self.title = QLabel()
        self.title.setStyleSheet("font-size:16px;font-weight:700;color:#914209")
        top.addWidget(self.title, 1)
        back = QPushButton("收起")
        back.clicked.connect(lambda: owner.close_proof())
        top.addWidget(back)
        self.tip = QLabel()
        self.tip.setWordWrap(True)
        self.tip.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.tip)
        self.crop = QLabel()
        self.crop.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.crop.setStyleSheet("color:#536b83;font-size:12px")
        self.crop.setFixedHeight(44)
        root.addWidget(self.crop)
        self.body = QTextBrowser()
        self.body.setOpenLinks(False)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByKeyboard |
                                          Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.setMinimumHeight(65)
        self.body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.body,1)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("color:#914209;font-size:12px")
        root.addWidget(self.warning)
        buttons = QHBoxLayout()
        root.addLayout(buttons)
        from .goods_fix import open_fix
        self.fast = owner.action(buttons,"核正商品",lambda:open_fix(owner),True)
        self.edit = owner.action(buttons,"核对明细",owner.edit_row)
        self.supplement = owner.action(buttons,"补表",owner.supplement)
        self.reread = owner.action(buttons,"局部重读",owner.local_read)
        self.exclude = owner.action(buttons,"排除行",owner.exclude_current)
        self.next = owner.action(buttons,"保留待核，下一包", owner.next_issue, True)
        self.next.setToolTip("保留待核，转至下一包（Alt+N）")
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.fetch)
        self.job = ""
        self.busy = ""
        self.queued = False
        owner.host.async_jobs.job_finished.connect(self.receive)
        owner.host.async_jobs.job_failed.connect(self.failed)
        self.hide()

    def present(self, p):
        rec = self.w.host.table_model.get_record(p["page_id"]) if p["page_id"] else None
        items = [i.to_dict() for i in rec.items] if rec else []
        if rec and rec.product_source == "订单表":
            with self.w.desk.db.batch_transaction() as con:
                orig = con.execute("SELECT original FROM dispatch_evidence WHERE page_id=?", (rec.page_id,)).fetchone()
            if orig:
                items = json.loads(orig[0])
        goods = [dict(product=i["name"],spec=i.get("specification",""),qty=i.get("quantity"),sku=i.get("sku",""))
                 for i in items]
        name = reason(p)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setStyleSheet("font-size:16px;font-weight:700;color:"+("#914209" if p["issue"] else "#086859"))
        self.title.setText(f'尾号 {p["items"][0]["tracking"][-4:]}　{ name }')
        self.title.setToolTip(p["items"][0]["tracking"])
        from ..goods_memory import eligible,signature
        first=p["items"][0]
        quick=eligible(p) and rec is not None and not rec.manual_verified and not rec.is_multi_piece
        self.fast.setVisible(quick)
        self.reread.setVisible(not quick)
        if quick:
            count=sum(eligible(x) and signature(x)==signature(p) for x in self.w.preview)
            self.fast.setText(f"核正同类 {count} 包" if p["issue"] and count>1 else "核正商品")
        memory=first.get("_memory")
        self.tip.setText((f'已用 {first["platform"]} / {first["shop"]} 的商品记忆，依据明细 #{memory["example"]}，{memory["at"][:10]}。'
                          if memory else "") + (p["issue"] if first.get("_blocked") else
                          GUIDE.get(name, "已通过核对，可选入批次。")))
        if p.get("suggested"):
            self.tip.setText("原页规格、件数吻合，建议品名为「"+p["suggested"]+"」，请核正后采用。")
        self.tip.setToolTip(p["issue"])
        self.body.setHtml(compare(p,rec,goods))
        self.body.verticalScrollBar().setValue(0)
        self.warning.hide()
        self.crop.setToolTip("")
        self.crop.setText("正在核对原件与商品区域…")
        self.edit.setText("面单建包" if p.get("orphan") else "核对明细")
        self.reread.setEnabled(bool(rec))
        self.exclude.setVisible(name in ("同号跨店","重复明细"))
        self.next.setVisible(bool(p["issue"]))
        self.rec = rec
        self.origins = [] if p.get("orphan") else [i.get("_origin",{}) for i in p["items"]]
        self.job = ""
        self.queued = False
        self.timer.start(140)

    def fetch(self):
        if not self.isVisible():
            return
        if self.busy:
            self.queued = True
            return
        rec, origins = self.rec, self.origins
        self.busy = self.job = self.w.host.async_jobs.submit_dispatch(lambda: _check(rec,origins))

    def failed(self, job, kind, error):
        self.receive(job,kind,(None,"无法获取原件，请重新选择该包",[]))

    def receive(self, job, kind, result):
        if job != self.busy:
            return
        self.busy = ""
        if self.queued:
            self.queued = False
            self.fetch()
            return
        if job != self.job or not self.isVisible():
            return
        data, message, warnings = result
        self.warning.setVisible(bool(warnings))
        self.warning.setText("　".join(dict.fromkeys(warnings)))
        if not data:
            self.crop.setText(message)
        else:
            image = QPixmap()
            image.loadFromData(data)
            self.crop.setPixmap(image.scaled(self.crop.size(),Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))
            self.crop.setToolTip("原页商品裁片，其他区域已遮盖。仅本地显示。")
