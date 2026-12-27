"""New arrivals in the isolated workbench. Synthetic XPS only."""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from tests.test_queue015 import select, settle as printed
from tests.test_number_guard038 import labels, FIRST, SECOND
from tests.test_xps_profile import ProfileHTTP

from PySide6.QtWidgets import QApplication
import pytest

from src.ui.main_window import MainWindow
from src.ui.recognition import RecognitionDialog
from src.ui.recognition_smoke import stub, reply_flash
from tests.test_live091 import win, deliver, until, wait
from tests.test_read012 import settle


def test_regular_delivery_finishes_without_a_review_question(win):
    deliver(win, 7)
    settle(win)
    h = win.home
    feedback = h.feedback
    assert feedback.record.isVisible() and feedback.record.isEnabled()
    assert not any(control.isVisible() for control in feedback.options), feedback.prompt.text()
    assert feedback.progress.text() and not h.reader


@pytest.fixture
def desk(tmp_path, formal_session):
    with opened(tmp_path) as w:
        yield w


@contextmanager
def opened(tmp_path):
    """Start as the installed EXE does, without first opening the optional receipt view."""
    app = QApplication.instance() or QApplication([])
    w = MainWindow(tmp_path/"formal", enable_harvester=False, enable_tray=False,
                   auto_check_devices=False, read_autostart=False, auto_prompt_unknown=False)
    w.resize(1050, 640)
    w.show()
    try:
        yield w
    finally:
        w.force_quit()
        app.processEvents()


def authorize(w, transport):
    w.recognition._opener = transport
    settings = RecognitionDialog(w)
    settings.show()
    try:
        settings.key.setText(transport.credential)
        settings.mode.setCurrentIndex(1)
        settings.auto.setChecked(True)
        settings.save.click()
        assert settings.auto.isChecked(), settings.message.text()
    finally:
        settings.reject()


def finish(w, pages):
    until(lambda: len(w.records) == pages and not w.intake.busy
          and not w.async_jobs.recognition_depth()
          and all(r.product_issue != "待补识别" for r in w.records), 40)
    wait(1200)


def test_auto_on_default_workbench_without_opening_receipt_view(desk):
    with stub() as remote:
        desk.recognition._opener = remote
        desk.recognition.set_key(remote.credential)
        desk.recognition.auto_generation = desk.recognition.generation
        answer = reply_flash()
        answer["choices"][0]["message"]["content"] = json.dumps(
            dict(line="品目：茶杯(白)计2件", name="茶杯", spec="白", qty=2))
        remote.answers.append((200, answer))
        deliver(desk, 4)
        finish(desk, 1)
        assert not desk.on_home()
        assert len(remote.calls) == 1, (desk.recognition.state, desk.records[0].goods_reason)
        until(lambda: bool(desk.records[0].items), 10)
        rec = desk.records[0]
        assert [(p.name, p.specification, p.quantity) for p in rec.items] == [("茶杯", "白", 2)]
        assert not rec.manual_verified and not rec.goods_review
        assert not desk.history_db.list_print_batches()


def custom(n, title, shop="栖川店", shift=0, font_size=42, extra="", gap=0, face="msyh.ttc"):
    """A synthetic platform header and one independent product bitmap."""
    import os
    from io import BytesIO
    from zipfile import ZipFile, ZIP_DEFLATED
    from PIL import Image, ImageDraw, ImageFont

    im = Image.new("RGB", (620, 116), "white")
    font = ImageFont.truetype(os.path.join(os.environ["SystemRoot"], "Fonts", face), font_size)
    draw = ImageDraw.Draw(im)
    ink = "black" if face == "msyh.ttc" else "#222222"
    if gap:
        left, right = title.split("计")
        draw.text((20, 16), left, font=font, fill="black")
        draw.text((20+round(draw.textlength(left,font=font))+gap,16), "计"+right, font=font, fill="black")
    else:
        draw.text((20, 16), title, font=font, fill=ink)
    png = BytesIO()
    im.save(png, "PNG")
    out = BytesIO()
    with ZipFile("assets/drill/4.xps") as source, ZipFile(out, "w", ZIP_DEFLATED) as dest:
        for part in source.namelist():
            raw = source.read(part)
            if part.endswith(".fpage"):
                xml = raw.decode().replace("YT0000000003076", f"YT0000728{n:06d}")
                xml = xml.replace("店铺：栖川店", "店铺：" + shop)
                xml = xml.replace("14,287", f"14,{287+shift}").replace("270,287", f"270,{287+shift}")
                xml = xml.replace("14,335", f"14,{335+shift}").replace("270,335", f"270,{335+shift}")
                raw = xml.replace("</FixedPage>", extra + "</FixedPage>").encode()
            if part.endswith("goods.png"):
                raw = png.getvalue()
            # Retain timestamps so an identical sample has identical bytes across binaries.
            dest.writestr(source.getinfo(part), raw)
    return out.getvalue()

def push(w, number, item, **kwargs):
    from tests.test_live091 import Memory
    raw = custom(number, item["line"], **kwargs)
    w._tcp_receiver._handle_client(Memory(raw), ("memory", 0), number)


def item(name, spec, n):
    return dict(name=name, spec=spec, qty=n, line=f"品目：{name}（{spec}）计{n}件")


def ready(w, pages):
    finish(w, pages)
    until(lambda: not (w.arrival_ai.waiting or w.arrival_ai.inflight), 40)


def quantities(w):
    return [[(i.name, i.specification, i.quantity) for i in r.items] for r in w.records]


def test_learns_where_to_read_not_what_to_ship(desk):
    remote = train(desk)
    assert all("DeepSeek" in r.product_source and not r.manual_verified for r in desk.records)
    # No key or network. The next order has an unseen product and a new quantity.
    settings = RecognitionDialog(desk)
    settings.erase()
    settings.reject()
    push(desk, 3, item("手套", "黑", 7))
    ready(desk, 3)
    assert quantities(desk)[-1] == [("手套", "黑", 7)], desk.records[-1].goods_review
    assert "版式" in desk.records[-1].product_source and "DeepSeek" not in desk.records[-1].product_source
    assert len(remote.posts) == 1
    # Different shop, changed geometry and an explicit separate detail all stay separate.
    push(desk, 4, item("雨衣", "蓝", 5), shop="隔离店")
    push(desk, 5, item("雨伞", "白", 8), shift=43)
    push(desk, 6, item("雨衣", "红", 4), extra='<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="商品详单另出"/>')
    ready(desk, 6)
    assert quantities(desk)[-3:] == [[], [], []]
    assert len(remote.posts) == 1
    assert not desk.history_db.list_print_batches()

def train(desk):
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2), item("毛巾","灰",3)]
    authorize(desk, remote)
    for n, row in enumerate(remote.items, 1):
        push(desk, n, row)
    ready(desk, 2)
    assert quantities(desk) == [[("茶杯","白",2)], [("毛巾","灰",3)]]
    assert remote.n == 1
    return remote


def test_cloud_disagreement_only_leaves_the_bad_row(desk):
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2), item("毛巾","灰",8)]
    authorize(desk, remote)
    push(desk, 1, remote.items[0])
    push(desk, 2, item("毛巾","灰",3))
    ready(desk, 2)
    assert remote.n == 1 and quantities(desk) == [[("茶杯","白",2)], []]
    assert desk.records[1].goods_review
    desk.recognition.set_key("")
    push(desk, 3, item("手套","黑",7))
    ready(desk, 3)
    assert not desk.records[-1].items


def test_preexisting_holds_and_budget_no_requests(desk):
    remote = ProfileHTTP()
    authorize(desk, remote)
    from src.recognition_cloud import Policy
    desk.recognition.meter.save(Policy(1, 50, 0, 50))
    push(desk, 3, item("手套","黑",7))
    ready(desk, 1)
    assert not remote.n and not desk.records[0].items
    desk.recognition.meter.save(Policy(1, 50, 10, 50))
    for n, text in enumerate(("商品详单另出", "合计 9 件", "总计 5 套"), 4):
        tag = f'<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{text}"/>'
        push(desk, n, item("雨衣","蓝",5), extra=tag)
    ready(desk, 4)
    assert not remote.n and quantities(desk) == [[], [], [], []]
    assert not desk.history_db.list_print_batches()


def test_reissue_of_same_key_never_restores_an_old_reply(desk):
    remote = ProfileHTTP()
    remote.items = [item("手套","黑",7)]
    authorize(desk, remote)
    api = desk.recognition
    def revoke():
        api.authorize_arrivals(False)
        api.authorize_arrivals(True)
    remote.during = revoke
    push(desk, 11, remote.items[0])
    ready(desk, 1)
    assert remote.n == 1 and not desk.records[0].items and not desk.reader.claims
    assert not desk.reader.last and not desk.history_db.list_print_batches()


def test_identical_crop_neither_bills_nor_teaches_twice(desk):
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2)]
    authorize(desk, remote)
    for n in (1,2):
        push(desk, n, remote.items[0])
    ready(desk, 2)
    assert remote.n == 1 and len(remote.posts[0]["messages"][1]["content"]) == 2
    assert quantities(desk) == [[("茶杯","白",2)]] * 2
    desk.recognition.set_key("")
    push(desk, 3, item("手套","黑",7))
    ready(desk, 3)
    assert not desk.records[-1].items


def test_undo_removes_evidence_without_approving_anything(desk):
    remote = train(desk)
    desk.recognition.set_key("")
    desk.reader.rollback()
    until(lambda: not desk.reader.job)
    assert quantities(desk) == [[], []]
    push(desk, 11, item("手套","黑",7))
    ready(desk, 3)
    assert not desk.records[-1].items and remote.n == 1


def test_opt_out_and_erase_remember_no_product_values(desk):
    from src import reading_memory
    remote = train(desk)
    desk.recognition.set_key("")
    with desk.history_db.batch_transaction() as c:
        data = c.execute("SELECT k,v FROM read_preference WHERE k GLOB 'xps_band/*'").fetchall()
        assert len(data)==2
        for k, v in data:
            assert set(json.loads(v)) == {"plan","number","row","time"}
            assert not any(s in k+v for s in ("茶杯","毛巾","栖川店","YT0000","sku","qty"))
        c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)", (reading_memory.SETTING,"false"))
    push(desk, 5, item("雨衣","蓝",5))
    ready(desk, 3)
    assert not desk.records[-1].items
    with desk.history_db.batch_transaction() as c:
        c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)", (reading_memory.SETTING,"true"))
    dlg = RecognitionDialog(desk)
    dlg.forget_bands.click()
    dlg.reject()
    push(desk, 6, item("手套","黑",7))
    ready(desk, 4)
    assert quantities(desk) == [[("茶杯","白",2)], [("毛巾","灰",3)], [], []]
    assert remote.n == 1

def install_printer(w, monkeypatch):
    from src import batch_printer, isolated_guard, main_window
    from src.ui import main_window as mw

    w._apply_printer_list(["隔离打印"])
    w.cb_printer.setCurrentText("隔离打印")
    w._preflight_physical_printer = lambda name: name == "隔离打印"
    for mod in (main_window, mw):
        monkeypatch.setattr(mod, "inspect_physical_printer_status",
                            lambda name: SimpleNamespace(has_fault=False), raising=False)
    sent = []

    def device(payload, printer, **kwargs):
        assert isolated_guard.active() and printer == "隔离打印"
        sent.append(payload)
        return {"ok":True, "job_id":304}

    def unexpected(*args, **kwargs):
        raise AssertionError("unexpected print route")

    monkeypatch.setattr(batch_printer, "print_xps_bytes", device)
    monkeypatch.setattr(batch_printer, "print_xps_via_gdi", unexpected)
    monkeypatch.setattr(batch_printer, "print_raw_bytes", unexpected)
    monkeypatch.setattr(batch_printer, "verify_spool_jobs_completion",
                        lambda *a,**kw:dict(ok=True, state="verified"))
    return sent


def deliver_disputed(w, folder):
    from tests.test_live091 import Memory
    raw = labels(folder, [FIRST, SECOND]).read_bytes()
    w._tcp_receiver._handle_client(Memory(raw), ("memory", 0), 91)


def test_auto_direct_separates_dual_numbers_and_preserves_the_good_original(desk, tmp_path, monkeypatch):
    w = desk
    sent = install_printer(w, monkeypatch)
    remote = ProfileHTTP()
    authorize(w, remote)
    deliver_disputed(w, tmp_path)
    ready(w, 1)
    assert w.records[0].detail_warning and not remote.n
    select(w, 0)
    w.btn_direct.click()
    printed(w)
    assert not sent and not w.side.proceed.isVisible() and not w.history_db.list_print_batches()
    assert "隔离" in w.lbl_status_left.text()
    deliver(w, 7)  # four valid pages in one XPS
    ready(w, 5)
    assert all(not r.detail_warning for r in w.records[1:])
    for i, r in enumerate(w.records):
        if not r.selected:
            select(w, i)
    assert len(w.proxy_model.selection()[0]) == 5
    good = [r.tracking_no for r in w.records[1:]]
    w.btn_direct.click()
    printed(w)
    assert len(sent) == 1 and not w.side.proceed.isVisible()
    assert len(w.records) == 1 and w.records[0].detail_warning
    from src.mdparse import parse_file
    out = tmp_path / "sent.xps"
    out.write_bytes(sent[0])
    assert [r.tracking_no for r in parse_file(out, enable_ocr=False)] == good
    assert len(w.history_db.list_print_batches()) == 1

def test_restart_reuses_local_band_even_for_split_quantity(tmp_path, formal_session):
    from src.page_evidence import inspect
    with opened(tmp_path) as w:
        remote = train(w)
    with opened(tmp_path) as w:
        assert not w.recognition.key() and not w.recognition.layout_consent
        w.recognition._opener = remote
        push(w, 4, item("手套","黑",7))
        push(w, 5, item("雨衣","蓝",5), gap=55)
        ready(w, 4)
        assert quantities(w)[2] == [("手套","黑",7)]
        page = inspect(w.records[3])
        assert not page.crop  # split lines must never become an upload
        assert quantities(w)[3] == [("雨衣","蓝",5)]
        assert all("版式" in r.product_source for r in w.records[2:])
        assert remote.n == 1

def test_explicit_separate_detail_does_not_ask_for_manual_review(desk):
    from src.ui.table_model import ROLE_STATUS_TEXT
    remote = ProfileHTTP()
    authorize(desk, remote)
    tag = '<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="商品详单另出"/>'
    push(desk, 8, item("雨衣", "红", 4), extra=tag)
    ready(desk, 1)
    assert remote.n == 0 and not desk.records[0].items
    assert "等待详单" in desk.records[0].product_issue
    index = desk.table_model.index(0, 0)
    assert index.data(ROLE_STATUS_TEXT) == "等待详单"
    assert "待核" not in desk._status_pills["goods"].text()
    assert "等详单 1" in desk.receipt.text()

def test_ocr_off_does_not_fall_through_to_the_second_queue(desk):
    with stub() as remote:
        authorize(desk, remote)
        desk.side.grant.setChecked(True)
        desk.side.auto.setChecked(True)
        assert desk.side.grant.isChecked()
        desk.print_settings_store.ocr_enabled = False
        remote.answers.append((200, reply_flash()))
        deliver(desk, 4)
        finish(desk, 1)
        until(lambda: not desk.side.ai.job and not desk.side.ai.pending, 20)
        assert not remote.calls and not desk.records[0].items
        assert not desk.reader.claims


def test_preview_skips_unresolved_print_receipts(desk, monkeypatch):
    from src.ui.dialogs import BatchPrintConfirmDialog
    sent = install_printer(desk, monkeypatch)
    deliver(desk, 7)
    ready(desk, 4)
    for n in range(4):
        select(desk, n)
    desk.records[0].batch_state = "unknown"
    shown = []
    def cancel(dlg):
        shown.append([r.page_id for r in dlg.get_confirmed_records()])
        return dlg.DialogCode.Rejected
    monkeypatch.setattr(BatchPrintConfirmDialog, "exec", cancel)
    desk.btn_print.click()
    printed(desk)
    assert shown == [[r.page_id for r in desk.records[1:]]], desk.lbl_status_left.text()
    assert not sent and not desk.history_db.list_print_batches()

@pytest.mark.parametrize("case", ["top", "footer", "partial", "weak", "private"])
def test_partial_or_displaced_rows_stay_on_device(desk, monkeypatch, case):
    from src import arrival_goods
    from dataclasses import replace
    from copy import copy
    original = arrival_goods.inspect
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2)]
    authorize(desk, remote)

    def inspect(r):
        page = copy(original(r))
        if case == "private":
            r.recipient = "茶 杯"
        if page.goods():
            word = page.goods()[0]
            if case == "partial":
                page.words = page.words + [replace(word, score=.68, text="另有商品")]
            elif case == "weak":
                page.words = [replace(w, score=.92) if w == word else w for w in page.words]
        return page

    monkeypatch.setattr(arrival_goods, "inspect", inspect)
    push(desk, 1, remote.items[0], shift={"top":-145,"footer":90}.get(case,0))
    ready(desk,1)
    assert not remote.n and quantities(desk)==[[]], (remote.n, quantities(desk))


@pytest.mark.parametrize("edit,pause", [(True,False), (False,True), (True,True)])
def test_delayed_group_survives_a_single_edit_or_busy_print(desk, edit, pause):
    from threading import Event
    posted, release = Event(), Event()
    def delay():
        posted.set()
        assert release.wait(12)
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2), item("毛巾","灰",3)]
    remote.during = delay
    authorize(desk, remote)
    for n, row in enumerate(remote.items, 1):
        push(desk, n, row)
    until(posted.is_set, 40)
    try:
        if edit:
            record = desk.records[0]
            record.remark = "临时改动"
            record.manual_verified = True
            desk.history_db.upsert_pages_batch([record])
        if pause:
            desk.table_model.set_mutations_paused(True)
        release.set()
        wait(660)
        if pause:
            assert quantities(desk) == [[], []]
    finally:
        release.set()
        desk.table_model.set_mutations_paused(False)
    ready(desk,2)
    assert quantities(desk) == [[] if edit else [("茶杯","白",2)], [("毛巾","灰",3)]]
    assert remote.n == 1 and not desk.reader.claims


def test_gap_during_budget_check_blocks_send(desk, monkeypatch):
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2)]
    authorize(desk,remote)
    api = desk.recognition
    reserve = api.meter.reserve
    expired = []
    def changed(*args, **kwargs):
        rid = reserve(*args, **kwargs)
        expired.append(rid)
        return rid
    original = desk.history_db.document_page_matches
    monkeypatch.setattr(api.meter, "reserve", changed)
    monkeypatch.setattr(desk.history_db, "document_page_matches",
                        lambda version: not expired and original(version))
    push(desk,1,remote.items[0])
    ready(desk,1)
    assert expired and remote.n == 0 and not desk.records[0].items
    assert api.meter.status()[1] == [("flash", "refused", 1, 0)]


@pytest.mark.parametrize("preview", [False, True])
def test_mixed_receipt_holds_only_the_uncertain_page(desk, monkeypatch, preview, tmp_path):
    from src.ui.dialogs import BatchPrintConfirmDialog
    from src.mdparse import parse_file
    sent = install_printer(desk, monkeypatch)
    deliver(desk, 7)
    ready(desk, 4)
    for n in range(4):
        select(desk, n)
    desk.records[0].batch_state = "unknown"
    expected = [r.tracking_no for r in desk.records[1:]]
    if preview:
        monkeypatch.setattr(BatchPrintConfirmDialog, "exec", lambda d: d.DialogCode.Accepted)
        desk.btn_print.click()
    else:
        desk.btn_direct.click()
    printed(desk)
    assert len(sent) == 1, desk.lbl_status_left.text()
    copy = tmp_path / "kept.xps"
    copy.write_bytes(sent[0])
    assert [r.tracking_no for r in parse_file(copy, enable_ocr=False)] == expected
    assert len(desk.history_db.list_print_batches()) == 1


def test_automatic_settings_keep_manual_tools_optional_even_on_short_screens(desk):
    from PySide6.QtWidgets import QScrollArea
    desk.resize(780, 360)
    dialog = RecognitionDialog(desk)
    dialog.show()
    try:
        wait(80)
        assert not dialog.consent.isVisible() and not dialog.submit.isVisible()
        assert not dialog.inspect.isVisible() and not dialog.accept_item.isVisible()
        assert dialog.auto.isVisible() and dialog.save.isVisible()
        assert dialog.frameGeometry().height() <= 380
        area = dialog.findChild(QScrollArea)
        assert area.horizontalScrollBar().maximum() == 0
        assert not dialog.api.key() and not dialog.auto.isChecked()
        dialog.single.click()
        wait(80)
        assert dialog.inspect.isVisible() and dialog.consent.isVisible()
        assert not dialog.consent.isChecked() and not dialog.submit.isEnabled()
        dialog.single.click()
        wait(80)
        assert not dialog.accept_item.isVisible() and not dialog.consent.isVisible()
    finally:
        dialog.reject()


@pytest.mark.parametrize("which", ["session", "older"])
def test_disable_ocr_while_request_is_outstanding(desk, which):
    from threading import Event
    sent, release = Event(), Event()
    def delay():
        sent.set()
        assert release.wait(15)
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2)]
    with stub() as old:
        authorize(desk, remote if which=="session" else old)
        if which == "older":
            api = desk.recognition
            api.authorize_arrivals(False)
            desk.side.grant.setChecked(True)
            desk.side.auto.setChecked(True)
            actual = old.open
            def hold(*args, **kwargs):
                reply = actual(*args, **kwargs)
                delay()
                return reply
            old.open = hold
            old.answers.append((200,reply_flash()))
        else:
            remote.during = delay
        push(desk,1,remote.items[0])
        try:
            until(sent.is_set, 30)
            desk._on_save_printer_settings("",desk._get_current_print_settings(""),False)
        finally:
            release.set()
        ready(desk,1)
        until(lambda:not desk.side.ai.job)
        assert not desk.reader.claims and quantities(desk) == [[]]
        assert remote.n + len(old.calls) == 1


def test_recognition_progress_reflects_usable_bands(desk):
    from src import reading_memory
    remote = train(desk)
    dlg = RecognitionDialog(desk)
    try:
        assert "可用版式 1" in dlg.learned.text()
        assert "自动补齐已授权" in dlg.info.text()
        with desk.history_db.batch_transaction() as c:
            c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)",(reading_memory.SETTING,"false"))
        dlg.status()
        assert "学习已关闭" in dlg.learned.text()
        with desk.history_db.batch_transaction() as c:
            c.execute("INSERT OR REPLACE INTO read_preference VALUES(?,?)",(reading_memory.SETTING,"true"))
        dlg.forget_bands.click()
        assert "可用版式 0" in dlg.learned.text() and "已清除" in dlg.message.text()
        assert quantities(desk)==[[("茶杯","白",2)], [("毛巾","灰",3)]] and remote.n==1
    finally:
        dlg.reject()


def test_learned_band_tracks_tiny_drift_and_rechecks_marginal_ink(desk):
    remote=train(desk)
    desk.recognition.set_key("")
    held=[("浴巾","白",4),("浴巾","白",1),("浴巾","白",2),("毛毯","白",4),("皮鞋","粉",2)]
    for n, row in enumerate(held,3):
        push(desk,n,item(*row))
    ready(desk,7)
    assert quantities(desk)[2:] == [[row] for row in held]
    assert remote.n == 1
    assert all("版式" in r.product_source for r in desk.records[2:])


def test_count_units_and_local_only_names_are_never_an_upload(desk):
    remote = train(desk)
    expected = [("手套", "黑", 7, "双"), ("雨衣", "红", 4, "套"), ("书包", "蓝", 2, "件")]
    for n,(name,spec,qty,unit) in enumerate(expected,3):
        push(desk, n, {"line":f"品目：{name}（{spec}）计{qty}{unit}"})
    ready(desk,5)
    observed = [[(p.name, p.specification, p.quantity, p.unit) for p in r.items] for r in desk.records[2:]]
    assert observed == [[r] for r in expected], observed
    assert all("版式" in r.product_source for r in desk.records[2:])
    for n, (text, total) in enumerate([
          ("品目：雨衣（红）计4套","合计 4 件"), ("品目：手套（黑）计7双","合计 8 双"),
          ("品目：书包（蓝）计2件","合计 5 件"), ("品目：赵某（白）计3双",""),
          ("品目：手套（黑）计7双","商品详单另出"), ("品目：手套（黑）计7箱","")], 6):
        note = f'<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{total}"/>' if total else ""
        push(desk,n,{"line":text},extra=note)
    ready(desk,11)
    assert all(not r.items for r in desk.records[5:])
    assert remote.n==1
    assert not desk.history_db.list_print_batches()


def test_local_units_without_a_profile_stay_offline(desk):
    remote=ProfileHTTP()
    authorize(desk,remote)
    for k, text in enumerate(("品目：书包（蓝）计2件","品目：手套（黑）计7双","品目：雨衣（红）计4套"),1):
        push(desk,k,{"line":text})
    ready(desk,3)
    assert remote.n==0 and quantities(desk)==[[],[],[]]


def panel(n, text, *, shop="栖川店", y=1024, second="", thin=False, moved=False):
    """Full-size print bitmap underneath the native waybill header."""
    from io import BytesIO
    from zipfile import ZipFile, ZIP_DEFLATED
    from PIL import Image, ImageDraw, ImageFont
    from pathlib import Path
    import re
    import os
    im = Image.new("RGB", (1000, 1710), "white")
    font = ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"), 25 if thin else 46)
    draw = ImageDraw.Draw(im)
    draw.text((52, y), text, font=font, fill="black")
    draw.text((52,1340), "收件人：春风测试", font=font, fill="black")
    if second:
        draw.text((52, y+82), second, font=font, fill="black")
    png = BytesIO()
    im.save(png, "PNG")
    out = BytesIO()
    with ZipFile("assets/drill/4.xps") as source, ZipFile(out, "w", ZIP_DEFLATED) as dest:
        for part in source.namelist():
            raw = source.read(part)
            if part.endswith(".fpage"):
                xml = raw.decode().replace("YT0000000003076", f"YT0000728{n:06d}").replace("店铺：栖川店", "店铺：" + shop)
                panel = ('<Path Data="M 0,0 L 287,0 L 287,491 L 0,491 Z"><Path.Fill>'
                         '<ImageBrush ImageSource="/Documents/1/Resources/goods.png" '
                         'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="0,0,1000,1710" '
                         'ViewboxUnits="Absolute"/></Path.Fill></Path>')
                if moved:
                    panel = panel.replace("0,0,1000,1710","0,600,1000,1110")
                xml = re.sub(r'<Path Data="M 14,287 .*?</Path>', "", xml)
                raw = xml.replace('<Path Fill="#254DC1"',panel+'<Path Fill="#254DC1"').encode()
            if part.endswith("goods.png"):
                raw = png.getvalue()
            dest.writestr(source.getinfo(part),raw)
    return out.getvalue()


def test_personalization_on_full_sheet_bitmaps(desk):
    """A native header, synthetic customer line and merchandise on the same large bitmap."""
    from base64 import b64decode
    from io import BytesIO
    from PIL import Image
    from tests.test_live091 import Memory
    from src.page_evidence import inspect
    from src.xps_profile import available_count

    def send(n, row, **opts):
        payload = panel(n, row["line"], **opts)
        desk._tcp_receiver._handle_client(Memory(payload), ("memory", 0), n)

    remote = ProfileHTTP()
    remote.items = [item("茶杯", "白", 2), item("毛巾", "灰", 3)]
    authorize(desk, remote)
    for n, example in enumerate(remote.items, 1):
        send(n, example)
    ready(desk, 2)
    assert remote.n == 1
    assert quantities(desk) == [[("茶杯", "白", 2)], [("毛巾", "灰", 3)]]
    content = remote.posts[0]["messages"][1]["content"]
    assert len(content) == 4 and "春风测试" not in json.dumps(content, ensure_ascii=False)
    for n, rec in enumerate(desk.records):
        data = b64decode(content[2*n+1]["image_url"]["url"].split(",")[1], validate=True)
        assert data == inspect(rec).crop
        with Image.open(BytesIO(data)) as im:
            assert im.mode == "L" and im.width < 620 and im.height < 100
    assert available_count(desk.history_db) == 1
    desk.recognition.set_key("")
    send(3, item("手套", "黑", 7))
    send(4, item("雨衣", "蓝", 5), shop="换一家")
    send(5, item("雨衣", "蓝", 5), y=1070)
    # Same shop and line coordinates but a different, short-strip layout.
    push(desk, 6, item("手套", "黑", 7))
    ready(desk, 6)
    assert quantities(desk)[2:] == [[("手套", "黑", 7)], [], [], []]
    assert "版式" in desk.records[2].product_source and remote.n == 1
    assert not desk.history_db.list_print_batches()


def test_bands_keep_minor_offsets_and_reject_another_shop_or_move(desk):
    remote = train(desk)
    desk.recognition.set_key("")
    push(desk, 3, item("手套","黑",7), shift=1)
    push(desk, 4, item("雨衣","蓝",5), shift=-1)
    push(desk, 5, item("手套","黑",7), shift=8)
    push(desk, 6, item("雨衣","蓝",5), shop="另一家")
    ready(desk,6)
    assert quantities(desk)[2:]==[[("手套","黑",7)],[("雨衣","蓝",5)],[],[]]
    assert all("版式" in desk.records[i].product_source for i in (2,3))
    assert len(remote.posts)==1 and not desk.history_db.list_print_batches()


def test_cloud_waits_for_the_last_queued_workbench_update(desk):
    """Even after the worker exits, the window may still be applying its final row."""
    remote = ProfileHTTP()
    remote.items = [item("茶杯","白",2), item("毛巾","灰",3)]
    authorize(desk,remote)
    original = desk._flush_ocr_rows
    desk._ocr_timer.timeout.disconnect(original)

    def pause_last():
        waiting = {pid:v for pid,v in desk._ocr_rows.items() if v[2].tracking_no.endswith("002")}
        for pid in waiting:
            desk._ocr_rows.pop(pid)
        original()
        desk._ocr_rows.update(waiting)

    desk._flush_ocr_rows=pause_last
    try:
        for n,row in enumerate(remote.items,1):
            push(desk,n,row)
        until(lambda:len(desk.records)==2 and not desk.intake.busy and not desk.async_jobs.recognition_depth()
              and bool(desk._ocr_rows), 40)
        wait(630)
        assert len(desk._ocr_rows)==1
        assert remote.n==0 and len(desk.arrival_ai.waiting)==2
    finally:
        desk._flush_ocr_rows=original
        desk._ocr_timer.timeout.connect(original)
        original()
    ready(desk,2)
    assert remote.n==1 and quantities(desk)==[[("茶杯","白",2)],[("毛巾","灰",3)]]


def test_secondary_scale_and_overlapped_first_pass_are_strictly_local(desk):
    from src.xps_profile import available_count
    remote=train(desk)
    push(desk, 3, item("运动鞋","蓝",2),font_size=44)
    push(desk, 4, item("腰包","红",1),font_size=42,shift=1)
    push(desk, 5, item("汤碗","黑",40),font_size=44)
    push(desk, 6, item("运动鞋","蓝",2),font_size=44,
         extra='<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="合计 3 件"/>')
    push(desk, 7, item("运动鞋","蓝",2),font_size=44,shop="另一家")
    ready(desk, 7)
    assert remote.n==1 and available_count(desk.history_db)==1
    assert quantities(desk)[2:]==[[("运动鞋","蓝",2)],[("腰包","红",1)],[("汤碗","黑",40)],[],[]]
    assert all("版式" in r.product_source for r in desk.records[2:5])
    from src.page_evidence import inspect
    assert not inspect(desk.records[2]).crop


def test_ink_position_can_change_with_font_but_not_its_slot(tmp_path,formal_session):
    with opened(tmp_path) as desk:
        remote=train(desk)
    with opened(tmp_path) as desk:
        desk.recognition._opener=remote
        push(desk,3,item("被子","灰",30),face="simsun.ttc")
        push(desk,4,item("运动鞋","青",16),face="simhei.ttf")
        push(desk,5,item("长裙","红",6),face="msyhbd.ttc")
        push(desk,6,item("饭盒","白",33),face="msyhbd.ttc")
        push(desk,7,item("被子","灰",30),face="simsun.ttc",shift=-2)
        ready(desk,7)
        assert quantities(desk)[2:]==[[("被子","灰",30)],[("运动鞋","青",16)],
                                     [("长裙","红",6)],[("饭盒","白",33)],[]]
        assert all("版式" in r.product_source for r in desk.records[2:6])
        assert remote.n==1



def test_learns_despite_different_padding_suggestions(tmp_path, formal_session):
    from src.xps_profile import available_count

    def variable_margins(result):
        first, second = result["rows"]
        # Both are valid plans. The first is too tight for a clean OCR boundary.
        first["plan"][0] += 3
        second["plan"][0] -= 1
        second["plan"][1] += 2
        second["plan"][2] = 3
        return result

    remote = ProfileHTTP()
    remote.items = [item("茶杯", "白", 2), item("毛巾", "灰", 3)]
    remote.change = variable_margins
    with opened(tmp_path) as desk:
        authorize(desk, remote)
        for n, row in enumerate(remote.items, 1):
            push(desk, n, row, shop="溪谷店")
        ready(desk, 2)
        assert quantities(desk) == [[("茶杯", "白", 2)], [("毛巾", "灰", 3)]]
        assert available_count(desk.history_db) == 1
    with opened(tmp_path) as desk:
        desk.recognition._opener = remote
        push(desk, 3, item("手套", "黑", 7), shop="溪谷店")
        push(desk, 4, item("手套", "黑", 8), shop="邻家店")
        push(desk, 5, item("手套", "黑", 9), shop="溪谷店", shift=30)
        ready(desk, 5)
        assert quantities(desk)[2:] == [[("手套", "黑", 7)], [], []]
        assert "版式" in desk.records[2].product_source
        assert remote.n == 1


def test_same_product_under_different_headings_counts_once(tmp_path, formal_session, monkeypatch):
    from tests.test_queue015 import click
    from src import book, shipped

    with opened(tmp_path) as w:
        sent = install_printer(w, monkeypatch)
        for n, title in enumerate(("商品：水杯（青）共2件", "品目：水杯（青）数量7件",
                                   "内装：水杯（青）计3件", "物品：水杯（青）计4件"), 1):
            push(w, n, dict(line=title), font_size=36)
        ready(w, 4)
        assert quantities(w) == [[("水杯", "青", q)] for q in (2, 7, 3, 4)]
        for i,r in enumerate(w.records):
            if not r.selected:
                select(w, i)
        w.btn_direct.click()
        printed(w)
        assert not w.records and len(sent) == 1 and len(book.snapshot(w.history_db)) == 4
        click(w.book.all)
        click(w.book.send)
        wait(120)
        day = shipped.read_today(w.history_db)
        assert day.packages == 4 and day.kind_count == 1
        assert day.goods_by_unit == {("", "水杯", "青", "件"): 16}
    with opened(tmp_path) as w:
        wait(550)
        assert not w.records and len(w.history_db.list_print_batches()) == len(sent) == 1
        assert shipped.read_today(w.history_db).goods_by_unit == day.goods_by_unit


def test_additional_count_headings_reject_unusable_evidence(desk):
    remote = ProfileHTTP()
    authorize(desk, remote)
    note = '<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{}"/>'
    for n, (title, trailer, shift) in enumerate([
        ("内装：水杯（青）计3件", "合计5件", 0),
        ("物品：水杯（青）计4件", "合计4双", 0),
        ("内装：雨伞（红）计5件", "商品详单另出", 0),
        ("物品：张明（青）计3件", "", 0),
        ("内装：合计水杯（青）计2件", "", 0),
        ("物品：赠品雨伞（红）计2件", "", 0),
        ("内装：雨伞（红）计5件", "", 80),
    ], 1):
        push(desk, n, dict(line=title), font_size=36,
             extra=note.format(trailer) if trailer else "", shift=shift)
    ready(desk, 7)
    assert quantities(desk) == [[]] * 7 and remote.n == 0


def test_dedup_across_identical_crops_never_reuses_another_position(desk):
    from src.xps_profile import PREFIX
    remote = ProfileHTTP()
    remote.items = [item("茶杯", "白", 2)]
    authorize(desk, remote)
    push(desk, 1, remote.items[0])
    push(desk, 2, remote.items[0], shop="隔壁店", shift=-14)
    ready(desk, 2)
    assert remote.n == 1 and len(remote.posts[0]["messages"][1]["content"]) == 2
    assert quantities(desk) == [[("茶杯", "白", 2)]] * 2
    # No guidance about the second location was requested. Do not train it.
    with desk.history_db.batch_transaction(read_only=True) as c:
        assert c.execute("SELECT count(*) FROM read_preference WHERE k GLOB ?", (PREFIX+"*",)).fetchone()[0] == 1


def test_quantity_conflicts_outside_independent_strip(desk):
    remote = ProfileHTTP()
    authorize(desk, remote)
    glyph = '<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{}"/>'
    for n, (line, extra) in enumerate([
        ("品目：水杯（青）数量7件", "合计8件"),
        ("内装：水杯（青）数量7件", "合计7套"),
        ("物品：水杯（青）数量7件", "合计9件"),
        ("内装：水杯（青）计7件", "合计七件"),
        ("内装：水杯（青）计7件", "装箱共3盒"),
    ], 1):
        push(desk, n, dict(line=line), font_size=36, extra=glyph.format(extra))
    ready(desk, 5)
    assert quantities(desk)==[[]]*5 and remote.n==0

def test_a_new_product_kind_uses_only_a_proven_position_and_never_leaves_the_pc(desk):
    from src.goods_review import match_line
    remote = train(desk)
    line = item("榉木衣架", "米白", 12)
    assert not match_line(line["line"])
    push(desk, 9, line)
    ready(desk, 3)
    assert remote.n == 1
    assert quantities(desk)[2] == [("榉木衣架", "米白", 12)]
    assert "版式" in desk.records[-1].product_source
    assert not desk.history_db.list_print_batches()

def test_carton_subtotal_and_separate_sheet_notes_are_never_products(desk):
    remote = train(desk)
    for i, text in enumerate(("装箱3件", "商品详单另发", "小计4件", "促销满3件"), 20):
        note = f'<Glyphs OriginX="17" OriginY="380" FontRenderingEmSize="13" UnicodeString="{text}"/>'
        push(desk, i, item("衣架", "白", 3), extra=note)
    ready(desk, 6)
    assert quantities(desk)[2:] == [[], [], [], []]
    assert remote.n == 1
    assert not desk.history_db.list_print_batches()


def test_unfamiliar_stock_needs_two_examples_and_keeps_the_cloud_out(desk):
    remote = ProfileHTTP()
    remote.items = [item("茶杯", "白", 2)]
    authorize(desk, remote)
    push(desk, 1, remote.items[0])
    push(desk, 2, item("榉木衣架", "米白", 9))
    ready(desk, 2)
    assert quantities(desk) == [[("茶杯", "白", 2)], []]
    push(desk, 3, item("地板刷", "红", 11))
    ready(desk, 3)
    assert quantities(desk)[2] == []
    assert remote.n == 1
    assert not desk.history_db.list_print_batches()
