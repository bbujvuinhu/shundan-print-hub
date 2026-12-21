from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import sqlite3
import pytest

from src.history_db import HistoryDB
from src.dispatch import ShippingDesk, DEFAULT
from src.models import WaybillRecord
from src.paths import migrate_storage_data

DB = "data/history.sqlite"


def seed(src, version="0.1"):
    path = src / DB
    path.parent.mkdir(parents=True)
    (src / "rules").mkdir()
    (src / "rules/demo.json").write_text('{"name":"模拟"}', encoding="utf-8")
    (src / "config").mkdir()
    (src / "config/storage_path.json").write_text('{"storage_root":"OLD"}')
    if version == "0.6":
        with HistoryDB(path) as db:
            desk = ShippingDesk(db)
            rec = WaybillRecord(file_sha256="f"*64, page_index=1, carrier="圆通",
                                tracking_no="YT12345678900", source_file="模拟.xps")
            db.record_received_batch([rec])
            desk.ingest([dict(platform="模拟", shop="甲", order="01", tracking=rec.tracking_no,
                              product="纸杯", sku="007", spec="蓝", qty="2", location="A1",
                              carrier="圆通", source="装箱表")])
            desk.save("rule", "班次", DEFAULT)
            desk.confirm("早班", desk.pending([rec]), DEFAULT)
    c = sqlite3.connect(path)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma wal_autocheckpoint=0")
    if version == "0.1":
        c.executescript(Path(__file__).with_name("schema01.sql").read_text("utf-8"))
    for pid, state, manual in (("p1","pending",'{"product_info":"纸杯","sku":"007"}'),
                               ("p2","confirmed",'{"items":[],"product_info":""}'),
                               ("p3","unknown","{}")):
        c.execute("insert into pages(page_id,batch_state,manual_overrides_json) values(?,?,?)",
                  (pid,state,manual))
    c.execute("insert into waybill_history(tracking_no,received_at) values('TEST0001','2026-12-18')")
    c.commit()
    assert Path(str(path)+"-wal").stat().st_size > 32
    return c


def test_old_migration_must_not_clobber_existing_database(tmp_path):
    src, dst = tmp_path/"source", tmp_path/"used"
    with closing(seed(src)):
        (dst / DB).parent.mkdir(parents=True)
        with closing(sqlite3.connect(dst / DB)) as c:
            c.execute("create table precious(id)")
        with pytest.raises(ValueError):
            migrate_storage_data(src, dst)
        with closing(sqlite3.connect(dst / DB)) as c:
            c.execute("select * from precious")


@pytest.mark.parametrize("version", ["0.1", "0.6"])
def test_wal_preservation_and_non_destructive_rollback(tmp_path, version):
    from src.upgrade import rehearse, reconcile, rollback
    src, dst, recovery = tmp_path/"source", tmp_path/"bundle", tmp_path/"restore"
    with closing(seed(src, version)):
        old = {p.name:p.read_bytes() for p in (src/"data").iterdir() if p.suffix != ".sqlite-shm"}
        result = rehearse(src, dst)
        assert result["version"] == version and not result["differences"]
        counts = result["before"]
        assert counts["人工留空页"] == counts["人工有值页"] == counts["结果未知"] == counts["已打印"] == 1
        assert counts["历史单"] == counts["待打印"] == (1 if version == "0.1" else 2)
        assert counts["批次关联"] == counts["分单规则"] == (0 if version == "0.1" else 1)
        assert not (dst / "升级副本/config/storage_path.json").exists()
        assert not reconcile(dst)["differences"]
        with pytest.raises((ValueError, FileExistsError)):
            rehearse(src, dst)
        rollback(dst, recovery)
        with closing(sqlite3.connect(recovery / DB)) as c:
            assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
            assert c.execute("select count(*) from pages").fetchone()[0] == len(counts["页状态"])
            assert ("field_version" in [r[1] for r in c.execute("pragma table_info(pages)")]) == (version=="0.6")
        assert old == {p.name:p.read_bytes() for p in (src/"data").iterdir() if p.suffix != ".sqlite-shm"}


@pytest.mark.parametrize("change,reason", [("add","新增单"),("print","已打印"),("unknown","结果未知"),
                                            ("manual","pages"),("rule","规则"),("source","来源变化")])
def test_stop_rollback_on_any_difference(tmp_path, change, reason):
    from src.upgrade import rehearse, reconcile, rollback, check_activation
    src, dst = tmp_path/"old", tmp_path/"bundle"
    with closing(seed(src, "0.6")) as source:
        rehearse(src, dst)
        work = dst / "升级副本"
        check_activation(work)
        if change == "source":
            source.execute("insert into pages(page_id) values('new')")
            source.commit()
        elif change == "rule":
            (work/"rules/demo.json").write_text("{}")
        else:
            with closing(sqlite3.connect(work/DB)) as c:
                c.execute({"add":"insert into pages(page_id) values('p4')",
                           "print":"update pages set batch_state='confirmed' where page_id='p1'",
                           "unknown":"update pages set batch_state='unknown' where page_id='p1'",
                           "manual":"update pages set manual_overrides_json='{}' where page_id='p1'"}[change])
                c.commit()
        assert reason in " ".join(reconcile(dst)["differences"])
        with pytest.raises(PermissionError):
            check_activation(work)
        with pytest.raises(ValueError, match="差异"):
            rollback(dst, tmp_path/"recovery")
        assert not (tmp_path/"recovery").exists() and list(dst.glob("差异清单-*.json"))


def test_cannot_reuse_incomplete_bad_or_changed_snapshot(tmp_path):
    from src import upgrade
    src, dst = tmp_path/"old", tmp_path/"bundle"
    with closing(seed(src)):
        with pytest.raises(ValueError, match="重叠"):
            upgrade.rehearse(src, src/"嵌套")
        with patch("shutil.disk_usage",return_value=SimpleNamespace(free=5)):
            with pytest.raises(OSError, match="磁盘不足"):
                upgrade.rehearse(src, dst)
            assert not dst.exists()
        with patch.object(upgrade,"copy_snapshot",side_effect=InterruptedError("中断")):
            with pytest.raises(InterruptedError):
                upgrade.rehearse(src, dst)
            with pytest.raises(ValueError,match="不完整"):
                upgrade.reconcile(dst)
        with pytest.raises(FileExistsError):
            upgrade.rehearse(src,dst)
        dst=tmp_path/"second"
        upgrade.rehearse(src,dst)
        (dst/"原版快照"/DB).write_bytes(b"damage")
        with pytest.raises(ValueError,match="快照损坏"):
            upgrade.rollback(dst,tmp_path/"restore")
        assert not (tmp_path/"restore").exists()


def test_source_changed_during_copy_and_malformed_lock(tmp_path):
    from src import upgrade
    src, dst = tmp_path/"old", tmp_path/"bundle"
    with closing(seed(src,"0.6")) as c:
        copy = upgrade.copy_file
        def replace(a,b):
            copy(a,b)
            if a.name=="history.sqlite":
                c.execute("insert into pages(page_id) values('change')")
                c.commit()
        with patch.object(upgrade,"copy_file",side_effect=replace):
            with pytest.raises(ValueError,match="变化"):
                upgrade.rehearse(src,dst)
        c.execute("update dispatch_lock set seq=8")
        c.commit()
        with pytest.raises(ValueError,match="锁定"):
            upgrade.rehearse(src,tmp_path/"badlock")
        c.execute("pragma user_version=65535")
        with pytest.raises(ValueError,match="版本"):
            upgrade.rehearse(src,tmp_path/"badversion")


def test_wal_damage_rejected(tmp_path):
    from src import upgrade
    import shutil
    src = tmp_path/"source"
    with closing(seed(src)):
        bad = tmp_path/"bad"
        shutil.copytree(src,bad)
        wal=bad/(DB+"-wal")
        content=bytearray(wal.read_bytes())
        content[-20] ^= 32
        wal.write_bytes(content)
        with pytest.raises(ValueError,match="WAL"):
            upgrade.rehearse(bad,tmp_path/"dest")


def test_extra_incompatible_columns_and_corrupt_batch_rejected(tmp_path):
    from src.upgrade import rehearse
    src=tmp_path/"old"
    with closing(seed(src)) as c:
        c.execute("alter table pages add column future_data text")
        c.commit()
        with pytest.raises(ValueError,match="字段"):
            rehearse(src,tmp_path/"bundle")


def test_in_use_copy_cannot_be_rolled_back(tmp_path):
    from src.upgrade import rehearse, rollback
    from src.single_instance import SingleInstanceGuard
    src,dst=tmp_path/"old",tmp_path/"bundle"
    with closing(seed(src)):
        rehearse(src,dst)
        with SingleInstanceGuard(dst/"升级副本") as active:
            assert active.is_acquired
            with pytest.raises(ValueError,match="使用"):
                rollback(dst,tmp_path/"recover")
        assert not (tmp_path/"recover").exists()


def test_legacy_print_flag_is_not_pending(tmp_path):
    from src.upgrade import rehearse
    src=tmp_path/"old"
    with closing(seed(src)) as c:
        c.execute("update pages set parsed_snapshot_json=? where page_id='p1'",
                  (json.dumps({"print_status":"已打印"}),))
        c.commit()
        result = rehearse(src,tmp_path/"bundle")
        assert result["before"]["已打印"]==result["after"]["已打印"]==2
