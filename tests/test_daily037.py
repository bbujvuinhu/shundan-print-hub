"""v0.3.7. Exercise workbench events with the isolated device fixture."""
from tests.test_queue015 import desk,select,click,header,settle
from src import book_scan,print_plan
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
import sqlite3


def test_no_default_and_live_search(desk):
    w=desk
    assert all(not b.autoDefault() and not b.isDefault() for b in (w.btn_print,w.btn_direct,w.side.proceed))
    w.edt_search.setText("no-such-waybill-037")
    w.table_view.setFocus()
    QTest.keyClick(w.table_view,Qt.Key_A,Qt.ControlModifier)
    assert not any(r.selected for r in w.records)
    w.edt_search.clear()
    header(w)
    assert sum(r.selected for r in w.records)==len(w.proxy_model.visible_records())>0
    assert not w.sent


def test_after_print_hidden_selection_cleared(desk):
    w=desk
    click(w._status_pills["duplicate"])
    header(w)
    assert sum(r.selected for r in w.records)==4
    click(w.btn_remove)
    click(w._status_pills["all"])
    for i in range(3):select(w,i)
    w.edt_search.setText(w.records[0].tracking_no)
    w.flush_pending_search()
    assert len(w.proxy_model.visible_records())==1
    assert sum(r.selected for r in w.records)>1
    click(w.btn_direct)
    settle(w)
    assert len(w.sent)==1 and not any(r.selected for r in w.records)


def test_pause_and_manual_never_start_on_timer(desk):
    db=desk.history_db
    book_scan.pause(db,True)
    assert book_scan.paused(db)
    book_scan.pause(db,False)
    assert not book_scan.paused(db)
    with db.batch_transaction() as c:
        c.execute("CREATE TEMP TABLE book_scan(aid TEXT,run TEXT,state TEXT,automatic INTEGER)")
        c.execute("INSERT INTO book_scan VALUES ('A','old','waiting',0),('B','new','waiting',1)")
        assert book_scan.next_run(db)=="new"
        assert not book_scan.candidates(db,"old")
        c.execute("DROP TABLE temp.book_scan")


def test_unresolved_link_in_both_directions():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE print_attempts(attempt_id TEXT,page_id TEXT,batch_id TEXT,status TEXT,spool_job_id TEXT);
            CREATE TABLE print_evidence(attempt TEXT,parent TEXT);
            CREATE TABLE print_batches(batch_id TEXT,status TEXT,verify_status TEXT);
            INSERT INTO print_attempts VALUES ('a','A','1','submitted','8'),('b','B','2','unknown',''),('c','C','3','confirmed','10');
            INSERT INTO print_evidence VALUES ('a',''),('b','a'),('c','');
            INSERT INTO print_batches VALUES ('1','submitted','verified'),('2','unknown',''),('3','submitted','verified');
        """)
        assert print_plan.unresolved_page(db,"A")
        assert not print_plan.unresolved_page(db,"C")
        db.execute("UPDATE print_attempts SET status='confirmed' WHERE page_id='B'")
        assert not print_plan.unresolved_page(db,"A")
        db.execute("UPDATE print_attempts SET status='submitting' WHERE page_id='A'")
        assert print_plan.unresolved_page(db,"B")


def test_receiving_does_not_widen_zero_or_selected(desk):
    from src.ui.accept091 import until
    w=desk
    def enter():
        click(w.receive_detail)
        h=w.home
        until(lambda:not h.projection and not h.dirty and bool(h.lines),12)
        return h
    h=enter()
    assert not h.selected() and not h.cta.isEnabled()
    h.preview()
    assert not w.sent
    click(h.pick)
    assert len(h.selected())==len(h.queue.lines)>0
    click(h.pick)
    assert not h.selected()
    w.switch_page(0)
    select(w,0)
    chosen=[r.page_id for r in w.records if r.selected]
    assert len(chosen)==1
    h=enter()
    # The first demo row has a same-number conflict and stays out of ordinary printing.
    assert "冲突" in next(r.issue for r in h.lines if r.pid==chosen[0])
    assert not h.selected() and not h.cta.isEnabled()
    w.switch_page(0)
    select(w,0)
    select(w,4)
    chosen=[r.page_id for r in w.records if r.selected]
    assert len(chosen)==1
    h=enter()
    assert [r.pid for r in h.selected()]==chosen
    w.switch_page(0)
    w.edt_search.setText("no-such-waybill-037")
    h=enter()
    assert not h.selected() and not h.cta.isEnabled()
    assert not w.sent
