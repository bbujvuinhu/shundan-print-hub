"""Counter guardrails around whole-sheet corrections and distinct image counts."""
import pytest
from src import book,book_local
from src.recognition_cloud import MAX_GROUP,Policy,reservation
from tests.test_legacy_book import old_postprint,GOOD
from tests.test_quick_read import group,png
from tests.test_queue015 import desk


@pytest.mark.parametrize("registered",[False,True])
def test_renamed_item_needs_sku_confirmation(desk,registered):
    _,db=old_postprint(desk,registered)
    held,=book.snapshot(db)
    _,version=book_local.source(db,held,registered=registered,for_edit=True)
    changed=GOOD.replace("雨衣","围裙")
    with pytest.raises(ValueError,match="货号"):
        book_local.correct_all(db,held,version,changed,registered=registered)
    assert book.snapshot(db)==[held]
    assert book_local.correct_all(db,held,version,changed,registered=registered,sku_confirmed=True)
    row,=book.snapshot(db)
    assert row["sent"]==held["sent"] and row["qty"]==5 and len(desk.sent)==1
    assert all(g["name"]=="围裙" and g["sku"]=="007-A" for g in row["goods"])


def test_sent_and_cached_crops_count_images_separately(group):
    from src.ui import reader as panel
    build,run,pages,sink,api,db,logs,cancel=group
    jobs=build(MAX_GROUP+2,range(MAX_GROUP+2))
    pages[jobs[8][0].page_id].crop=png(0)
    api.meter.save(Policy(1,10,1,reservation("flash",MAX_GROUP)//10000+1))
    sent=run(jobs)
    again=run(jobs)
    assert len(sink.posts)==1
    imgs=[x for x in sink.posts[0]["messages"][1]["content"] if x["type"]=="image_url"]
    assert len(imgs)==MAX_GROUP and sum(d.batch_image for d in sent)==MAX_GROUP+1
    for decisions,mode in ((sent,"附图核对"),(again,"缓存")):
        assert sum(d.batch_crops for d in decisions)==len(imgs)
        assert f"{mode} {len(imgs)} 张，覆盖 {MAX_GROUP+1} 页" in panel.quick_images(decisions)
    assert "附图核对 0 张" in panel.quick_images(again)
