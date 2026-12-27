"""Old stores have no permanent evidence that AI/OCR totals were checked."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from src.history_db import HistoryDB, compute_file_sha256
from src.models import ProductItem, WaybillRecord
from src.reprocess import apply_manual_override


def existing(tmp_path, *, source="AI 阅读 · 本机 OCR", manual=False, unit="双"):
    f=tmp_path/"old.xps"
    f.write_bytes(b"sample")
    old=WaybillRecord(page_index=1, file_sha256=compute_file_sha256(f),
        source_format="XPS",source_path=str(f),source_file=f.name,
        carrier="圆通",tracking_no="YT0000000800111",sku="05-L",
        product_source=source,manual_verified=manual,parse_method="xps-barcode",
        product_info="手套 黑色4"+unit+"，白色2"+unit,
        items=[ProductItem(name="手套",sku="05-L",specification=c,quantity=n,unit=unit)
               for c,n in (("黑色",4),("白色",2))])
    path=tmp_path/"old.sqlite"
    with HistoryDB(path) as db:
        db.record_received_batch([old])
        with db.batch_transaction() as c:
            c.execute("DROP TABLE IF EXISTS quantity_check")
    return path,old


def test_legacy_bad_amount_survives_restart_as_review_not_verified(tmp_path):
    path,old=existing(tmp_path)
    for _ in range(2):
        with HistoryDB(path) as db:
            r,=db.load_active_pages()
            assert "旧单" in r.goods_review
            assert r.items==old.items and not r.manual_verified
            assert db.count_completed_tasks()==0


@pytest.mark.parametrize("source,manual",[("AI 阅读 · 本机 OCR",True),("订单表",False)])
def test_authoritative_rows_are_not_legacy_recognition(tmp_path,source,manual):
    path,old=existing(tmp_path,source=source,manual=manual)
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        assert not r.goods_review and r.items==old.items


def test_manual_correction_releases_old_warning_but_editing_note_does_not(tmp_path):
    path,old=existing(tmp_path)
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        apply_manual_override(r,{"order_remark":"核对中"},db)
        assert "旧单" in db.load_active_pages()[0].goods_review
        fix="商品名称：手套 SKU：05-L 规格：黑色 数量：4双\n商品名称：手套 SKU：05-L 规格：白色 数量：3双"
        with pytest.raises(ValueError):
            apply_manual_override(r,{"product_info":fix+"\n合计8双"},db)
        assert "旧单" in db.load_active_pages()[0].goods_review
        apply_manual_override(r,{"product_info":fix+"\n合计7双"},db)
        assert not r.goods_review
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        assert [i.quantity for i in r.items]==[4,3] and r.manual_verified
        assert not r.goods_review and r.order_remark=="核对中"


def test_no_rescan_of_new_goods(tmp_path):
    path,r=existing(tmp_path)
    path=tmp_path/"fresh.sqlite"
    with HistoryDB(path) as db:
        db.record_received_batch([r])
    with HistoryDB(path) as db:
        assert not db.load_active_pages()[0].goods_review

def test_queue_and_workbook_never_count_unconfirmed_old_rows(tmp_path):
    from openpyxl import load_workbook
    from src.excel_export import export_screen_order_xlsx
    from src.ui.table_model import _format_product_cell
    from src.privacy import project_safe_record
    path,_=existing(tmp_path)
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        assert "旧单" in _format_product_cell(r)[0]
        for reveal in (True,False):
            display=project_safe_record(r,reveal_pii=reveal)
            assert not display["items"] and "旧单" in display["product_info"]
            fp=tmp_path/f"{reveal}.xlsx"
            export_screen_order_xlsx([r],fp,redact_pii=not reveal)
            wb=load_workbook(fp)
            sh=wb["面单明细"]
            assert sh.max_row==2 and sh.cell(2,12).value is None
            assert "旧单" in sh.cell(2,14).value
            wb.close()
        assert [x.quantity for x in r.items]==[4,2]


def test_native_carrier_banner_and_explicit_purchase(tmp_path):
    from tests.test_paired_pages import page
    from zipfile import ZipFile
    from src.mdparse import parse_file
    r=page(tmp_path,"paper")
    with ZipFile(r.source_path) as archive:
        name,=archive.namelist()
        body=archive.read(name).decode().replace("样例笔 ×3件","雨衣（红色）购2件")
    original=tmp_path/"header.xps"
    with ZipFile(original,"w") as archive:archive.writestr(name,body)
    got,=parse_file(original,enable_ocr=False)
    assert [(i.name,i.specification,i.quantity,i.unit) for i in got.items]==[("雨衣","红色",2,"件")]
    assert not got.goods_review

def test_legacy_note_is_not_explicit_product_confirmation(tmp_path):
    from src import quantity_audit
    path,r=existing(tmp_path)
    with HistoryDB(path) as db:
        apply_manual_override(r,{"order_remark":"旧备注"},db)
        with db.batch_transaction() as c:c.execute("DROP TABLE quantity_check")
    with HistoryDB(path) as db:
        r,=db.load_active_pages()
        assert r.manual_verified and r.order_remark=="旧备注" and "旧单" in r.quantity_issue
        assert r.goods_action=="核对旧单"
        ticket=quantity_audit.next_ticket(db)
        assert ticket and not quantity_audit.assess(ticket).corrected


def test_old_native_count_in_name_repaired_only_if_it_matches_page(tmp_path):
    from tests.test_paired_pages import page
    from zipfile import ZipFile
    from src import mdparse,quantity_audit
    r=page(tmp_path,"native")
    with ZipFile(r.source_path) as archive:
        name,=archive.namelist()
        body=archive.read(name).decode().replace("样例笔 ×3件","雨衣（红色）购2件")
    for count in [2,3]:
        original=tmp_path/f"header-{count}.xps"
        with ZipFile(original,"w") as archive:archive.writestr(name,body)
        got,=mdparse.parse_file(original,enable_ocr=False)
        got.product_info=f"雨衣（红色）购{count}件"
        got.items=[ProductItem(name=f"雨衣 购{count}件",quantity=None,unit="",specification="红色",text=got.product_info)]
        path=tmp_path/f"old-{count}.sqlite"
        with HistoryDB(path) as db:
            db.record_received_batch([got])
            with db.batch_transaction() as c:c.execute("DROP TABLE quantity_check")
        with HistoryDB(path) as db:
            ticket=quantity_audit.next_ticket(db)
            assert ticket
            verdict=quantity_audit.assess(ticket)
            assert bool(verdict.corrected)==(count==2)
            assert quantity_audit.finish(db,ticket,verdict)
        with HistoryDB(path) as db:
            r,=db.load_active_pages()
            if count==2:
                assert [(i.name,i.specification,i.quantity,i.unit) for i in r.items]==[("雨衣","红色",2,"件")]
                assert not r.goods_review
            else:assert r.items==got.items and r.goods_review


def test_quantity_proof_survives_rehearsal_and_rejects_changes(tmp_path):
    from src import upgrade
    from src.dispatch import ShippingDesk
    path,r=existing(tmp_path)
    original=tmp_path/"store"
    (original/"data").mkdir(parents=True)
    dbfile=original/upgrade.DB
    path.rename(dbfile)
    with HistoryDB(dbfile) as db:
        ShippingDesk(db)
        with db.batch_transaction(read_only=True) as c:
            saved=[tuple(row) for row in c.execute("select * from quantity_check")]
            assert len(saved)==1 and saved[0][0]==r.page_id and saved[0][3]=="pending"
    draft=tmp_path/"draft"
    assert not upgrade.rehearse(original,draft)["differences"]
    with HistoryDB(draft/upgrade.WORK/upgrade.DB) as db:
        with db.batch_transaction() as c:
            assert [tuple(row) for row in c.execute("select * from quantity_check")]==saved
            c.execute("update quantity_check set state='matched',reason=''")
    assert any('quantity_check' in s for s in upgrade.reconcile(draft,record=False)['differences'])
    with pytest.raises(ValueError):
        upgrade.rollback(draft,tmp_path/"unsafe")
    clean=tmp_path/"clean"
    upgrade.rehearse(original,clean)
    recovered=upgrade.rollback(clean,tmp_path/"recovered")
    with HistoryDB(recovered/upgrade.DB) as db:
        with db.batch_transaction(read_only=True) as c:
            assert [tuple(row) for row in c.execute("select * from quantity_check")]==saved
        assert "旧单" in db.load_active_pages()[0].goods_review


def test_malformed_quantity_table_not_permitted_on_import(tmp_path):
    from src import upgrade
    path,_=existing(tmp_path)
    with HistoryDB(path) as db:
        with db.batch_transaction() as c:
            c.execute("alter table quantity_check add column extra text")
    with pytest.raises(ValueError,match="字段不完整|无法识别"):
        upgrade.summary(path)
