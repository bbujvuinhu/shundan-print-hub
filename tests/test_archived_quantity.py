"""Reopen and rehearse older stores through the counter and shipping book."""
from contextlib import closing
from threading import Event
import sqlite3

import pytest
from src import book,book_local,manifest,shipped,upgrade,quantity_audit,isolated_guard
from src.history_db import HistoryDB
from src.models import ProductItem
from src.reprocess import apply_manual_override
from tests.test_queue015 import desk,select,click,wait,settle
from tests.test_book016 import remove_dup
from tests.test_book038 import open_row,enter
from tests.test_legacy_book import check_reports

GOODS="商品名称：手套 SKU：05-L 规格：黑色 数量：4双\n商品名称：手套 SKU：05-L 规格：白色 数量：3双\n合计7双"


def sample(w):
    remove_dup(w)
    r=w.proxy_model.visible_records()[4]
    assert not r.manual_verified and not r.items
    return w.history_db,r


def insert_legacy_goods(db,r):
    r.product_source="AI 阅读 · 本机 OCR"
    r.product_issue=""
    r.sku="05-L"
    r.product_info="手套 黑色4双，白色2双"
    r.items=[ProductItem(name="手套",sku=r.sku,specification=color,quantity=n,unit="双")
             for color,n in [("黑色",4),("白色",2)]]
    db.upsert_pages_batch([r])


def print_demo(w,r):
    index,=[i for i,page in enumerate(w.proxy_model.visible_records()) if page.page_id==r.page_id]
    w.table_model.set_record_selected(r.page_id,False)
    select(w,index)
    click(w.btn_direct)
    settle(w)
    if w.side.isVisible() and w.side.proceed.isVisible():
        click(w.side.proceed)
        settle(w)


def archive(w,case,*,sent=False):
    db,r=sample(w)
    if not case.startswith("post"):
        insert_legacy_goods(db,r)
        if case=="note":
            apply_manual_override(r,{"order_remark":"只改备注"},db)
        if case=="manual":
            apply_manual_override(r,{"items":[item.to_dict() for item in r.items]},db)
    print_demo(w,r)
    first,=book.snapshot(db)
    assert first["pid"]==r.page_id and len(w.sent)==1
    if case.startswith("post"):
        _,version=book_local.source(db,first)
        goods=[dict(name="手套",spec=c,sku="05-L",unit="双",qty=n,row=i+1)
               for i,(c,n) in enumerate([("黑色",4),("白色",2)])]
        assert book_local.write(db,first,version,goods,stop=Event())
        w.book.refresh()
        if case=="post_repeat":
            click(w.book.back)
            w._on_restore_completed_tasks_requested([db.list_completed_tasks()[0]["id"]])
            wait(700)
            print_demo(w,r)
            assert len(w.sent)==2
    if sent:
        w.book.refresh()
        click(w.book.all)
        click(w.book.send)
    row,=book.snapshot(db)
    assert row["qty"]==6 and row["state"]==("已发" if sent else "待发")
    return db,row


def as_previous(db,tmp_path,*,first=False):
    """Only the in-memory replica is stripped of the newer migration marker."""
    assert isolated_guard.active()
    folder=tmp_path/"previous"
    path=folder/upgrade.DB
    path.parent.mkdir(parents=True)
    assert not path.exists()
    with closing(sqlite3.connect(":memory:")) as image:
        with db.batch_transaction(read_only=True) as c:
            c.backup(image)
        image.execute("DROP TABLE IF EXISTS quantity_migration")
        if first:
            image.execute("DROP TABLE quantity_check")
        with closing(sqlite3.connect(path)) as out:
            image.backup(out)
    return folder


@pytest.mark.parametrize("case",["note","post_repeat"])
def test_already_opened_store_rehearsal_preserves_history(desk,tmp_path,case):
    db,old=archive(desk,case,sent=True)
    origin=as_previous(db,tmp_path)
    before=upgrade.summary(origin/upgrade.DB)
    draft=tmp_path/"preview"
    info=upgrade.rehearse(origin,draft)
    assert not info["differences"] and upgrade.summary(origin/upgrade.DB)==before
    path=draft/upgrade.WORK/upgrade.DB
    for _ in range(2):
        with HistoryDB(path) as new:
            row,=book.snapshot(new)
            assert row.get("quantity_issue") and row["qty"]==0
            assert row["held_goods"]==old["goods"] and row["sent"]==old["sent"]
            assert row["receipts"]==old["receipts"]
            day=shipped.read_today(new)
            assert (day.packages,day.units)==(1,0)
    assert any("6 双" in note and "待核" in note for note in info["notes"])


@pytest.mark.parametrize("case",["note","post_repeat"])
@pytest.mark.parametrize("sent",[False,True])
def test_correct_archived_quantities_once(desk,tmp_path,case,sent):
    db,old=archive(desk,case,sent=sent)
    before_count=len(desk.sent)
    path=as_previous(db,tmp_path,first=True)/upgrade.DB
    with HistoryDB(path) as new:
        row,=book.snapshot(new)
        frozen=manifest.load(new,old["run"])
        assert row["qty"]==0 and row["quantity_issue"] and row["held_goods"]==old["goods"]
        check_reports(new,frozen,row,0)
        _,ver=book_local.source(new,row,registered=sent,for_edit=True)
        assert book_local.supplement(new,row,Event())=="保留"
        with pytest.raises(ValueError):
            book_local.correct_all(new,row,ver,GOODS.replace("7双","8双"),registered=sent)
        assert book.snapshot(new)==[row]
        assert book_local.correct_all(new,row,ver,GOODS,registered=sent)
        with pytest.raises(ValueError):
            book_local.correct_all(new,row,ver,GOODS,registered=sent)
    with HistoryDB(path) as reopened:
        after,=book.snapshot(reopened)
        assert after["qty"]==7 and not after.get("quantity_issue")
        assert after["receipts"]==old["receipts"] and after["sent"]==old["sent"]
        assert manifest.load(reopened,old["run"])==frozen
        check_reports(reopened,frozen,after,7)
        if sent:
            day=shipped.read_today(reopened)
            assert (day.packages,day.units)==(1,7)
    assert len(desk.sent)==before_count


def test_legacy_product_editor_masks_and_refuses_placeholder(desk,monkeypatch):
    from src.ui import dialogs,queue_side
    from src.privacy import redact_free_text
    db,r=sample(desk)
    insert_legacy_goods(db,r)
    marker="13800138000"
    r.items[0].name+=" "+marker
    r.items[1].sku="13800138001"
    with db.batch_transaction() as c:
        quantity_audit._add(c,r.page_id,"",r.items)
    r.quantity_issue=quantity_audit.PENDING
    before=db.get_page(r.page_id)
    monkeypatch.setattr(queue_side,"confirm_action",lambda *a:True)
    warnings=[]
    monkeypatch.setattr(dialogs.QMessageBox,"warning",lambda *a:warnings.append(a[2]))
    win=dialogs.ManualOverrideDialog(r,history_db=db)
    try:
        text=win.edt_product.toPlainText()
        assert marker not in text and redact_free_text(marker) in text
        assert "SKU：13800138001" in text
        win._on_save()
        assert warnings and "原件" in warnings[-1] and db.get_page(r.page_id)==before
        for unsafe in (text,text.replace(redact_free_text(marker),marker)):
            with pytest.raises(ValueError,match="原件"):
                book_local.checked_goods(r,unsafe)
        clear=text.replace(" "+redact_free_text(marker),"")
        quantity_audit.check_product_text(clear)  # explicit SKU survives this display check
        # The archive has a separate, stricter identifier policy. Do not relax it.
        archived=clear.replace("SKU：13800138001","SKU：05-M")
        assert book_local.checked_goods(r,archived)[1]["sku"]=="05-M"
        win.edt_product.setPlainText(clear)
        win._on_save()
        assert win.result()==1 and win.updated_record.items[0].name=="手套"
    finally:
        win.reject()


def test_empty_stays_protected_except_deliberate_entry(desk):
    db,r=sample(desk)
    insert_legacy_goods(db,r)
    apply_manual_override(r,{"product_info":""},db)
    print_demo(desk,r)
    before,=book.snapshot(db)
    assert not before["goods"] and len(desk.sent)==1
    original=db.get_page(r.page_id)
    with pytest.raises(ValueError):
        book_local.source(db,before)
    assert book_local.supplement(db,before,Event())=="保留"
    _,rev=book_local.source(db,before,for_edit=True)
    with pytest.raises(ValueError):
        book_local.write(db,before,rev,[],stop=Event())
    assert book.snapshot(db)==[before]
    open_row(desk.book)
    click(desk.side.fix)
    enter(desk.side,"05-L","手套","黑色",4,"双")
    wait(60)
    after,=book.snapshot(db)
    assert after["qty"]==4 and after["changes"][-1][0]=="人工补录"
    assert len(desk.sent)==1 and db.get_page(r.page_id)==original
    assert book_local.supplement(db,after,Event())=="保留"
    assert book.snapshot(db)==[after]


@pytest.mark.parametrize("change",["none","damaged","unknown","manual"])
def test_background_result_requires_live_first_receipt(desk,tmp_path,change):
    """A matching offline read is usable only while the ledger still supports it."""
    from src.reader import version
    db,old=archive(desk,"post_repeat",sent=True)
    path=as_previous(db,tmp_path)/upgrade.DB
    with HistoryDB(path) as new:
        ticket=quantity_audit.next_ticket(new)
        assert ticket.aid==old["aid"] and [i.quantity for i in ticket.record.items]==[4,2]
        matching=quantity_audit.Verdict("",stat=version(ticket.record.source_path))
        current,=book.snapshot(new)
        if change=="manual":
            _,ver=book_local.source(new,current,registered=True,for_edit=True)
            assert book_local.correct_all(new,current,ver,GOODS,registered=True)
        elif change!="none":
            with new.batch_transaction() as c:
                if change=="damaged":
                    c.execute("UPDATE book_detail SET checksum='broken' WHERE aid=?",(old["aid"],))
                else:
                    c.execute("UPDATE print_attempts SET status='unknown' WHERE attempt_id=?",
                              (old["receipts"][-1][0],))
        assert quantity_audit.finish(new,ticket,matching)==(change!="manual")
        with new.batch_transaction(read_only=True) as c:
            state=c.execute("select state from quantity_check where aid=?",(ticket.aid,)).fetchone()[0]
        assert state=={"none":"matched","manual":"manual"}.get(change,"review")
        if change in {"none","manual"}:
            row,=book.snapshot(new)
            assert row["qty"]==(6 if change=="none" else 7)
            assert row["sent"]==old["sent"] and row["receipts"]==old["receipts"]
    assert len(desk.sent)==2


@pytest.mark.parametrize("case",["manual","machine","post","note"])
def test_no_unrelated_incremental_rescan(desk,tmp_path,case):
    db,old=archive(desk,case,sent=True)
    if case=="note":
        with db.batch_transaction() as c:
            quantity_audit._add(c,old["pid"],"",quantity_audit.from_book(old["goods"]))
            quantity_audit.confirmed(c,old["pid"])
    path=as_previous(db,tmp_path)/upgrade.DB
    for _ in range(2):
        with HistoryDB(path) as new:
            assert book.snapshot(new)==[old]
            with new.batch_transaction(read_only=True) as c:
                assert c.execute("select added from quantity_migration").fetchone()[0]==0
                assert [x[0] for x in c.execute("select state from quantity_check")]==(
                    ["manual"] if case=="note" else [])


@pytest.mark.parametrize("case,sent",[("note",False),("post_repeat",True)])
def test_incremental_migration_interrupted_then_operator_approves(desk,monkeypatch,case,sent):
    from PySide6.QtCore import QTimer,Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDialog,QMessageBox,QPlainTextEdit,QPushButton
    from tests.test_legacy_book import DIALOG_EXEC,BOX_EXEC
    db,old=archive(desk,case,sent=sent)
    assert isolated_guard.active()
    with db.batch_transaction() as c:
        c.execute("UPDATE quantity_migration SET version=1")
        # Fail exactly at the final statement, after the new ticket was inserted.
        c.execute("""CREATE TEMP TRIGGER abort_revision BEFORE INSERT ON quantity_migration
                     BEGIN SELECT raise(ABORT,'simulated interruption'); END""")
    with pytest.raises(sqlite3.IntegrityError,match="simulated interruption"):
        quantity_audit.install(db)
    with db.batch_transaction() as c:
        assert c.execute("SELECT COUNT(*) FROM quantity_check").fetchone()[0]==0
        assert c.execute("SELECT max(version) FROM quantity_migration").fetchone()[0]==1
        c.execute("DROP TRIGGER abort_revision")
        c.execute("DELETE FROM quantity_migration WHERE version=1")
    quantity_audit.install(db)
    quantity_audit.install(db)
    before,=book.snapshot(db)
    assert before.get("quantity_issue") and not before["qty"]
    desk.book.refresh()
    open_row(desk.book)
    side=desk.side
    action=side.edit_sent if sent else side.fix
    assert action.isVisible() and action.isEnabled()
    prompts=[]
    def ask(box):
        prompts.append(box.text())
        assert box.defaultButton()==box.button(QMessageBox.No)
        yes=box.button(QMessageBox.Yes)
        assert yes.text()=="确认货号并更正"
        button=box.defaultButton() if len(prompts)==1 else yes
        QTimer.singleShot(0,box,lambda:QTest.mouseClick(button,Qt.LeftButton))
        return BOX_EXEC(box)
    def editor(dlg):
        edit=dlg.findChild(QPlainTextEdit)
        save=next(b for b in dlg.findChildren(QPushButton) if b.text()=="核对整单")
        def act():
            try:
                edit.setPlainText(GOODS.replace("手套","棉手套"))
                QTest.mouseClick(save,Qt.LeftButton)
                assert dlg.isVisible() and book.snapshot(db)==[before]
                QTest.mouseClick(save,Qt.LeftButton)
            finally:
                if dlg.isVisible():
                    dlg.reject()
        QTimer.singleShot(0,dlg,act)
        return DIALOG_EXEC(dlg)
    monkeypatch.setattr(QDialog,"exec",editor)
    monkeypatch.setattr(QMessageBox,"exec",ask)
    click(action)
    assert len(prompts)==2 and all("第 1、2 行" in s for s in prompts)
    final,=book.snapshot(db)
    assert final["qty"]==7 and final["sent"]==old["sent"] and final["receipts"]==old["receipts"]
    assert len(desk.sent)==len(old["receipts"])
    assert not quantity_audit.next_ticket(db)
