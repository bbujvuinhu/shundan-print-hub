"""Synthetic cross-version check. No profile, DPAPI, production data or network."""
from __future__ import annotations

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from unittest.mock import patch


OLD_RELEASE = "aa0b3ec56934e351a9002aa67acf27a445c9dc13b18f950a59812535f2c0cb34"
OLD_WHEEL = "0b4eebca17f96ec1e59bd0e749a84fd1f3f2aa3e48cb22bef6382bda4bab9281"
ORIGINAL = b"synthetic print file, no personal data"
EXT = "sqlcipher3/_sqlite3.cp311-win_amd64.pyd"


def exercise(root, phase, seed):
    from src.vault import Store, DB, KEY
    from sqlcipher3 import dbapi2 as sql

    assert len(seed) == 64
    old = phase.startswith("old")
    db = root / DB
    if phase == "old-create":
        db.parent.mkdir(parents=True)
        (root / "inbox/originals").mkdir(parents=True)
        (root / KEY).write_bytes(b"synthetic test marker only")
    store = Store(root, "synthetic", seed)
    store.verify(init=phase == "old-create")
    from src.history_db import HistoryDB
    with patch("src.vault.active", store), closing(HistoryDB(db)) as history:
        assert history.get_journal_mode() == "wal"
        if phase == "old-create":
            with history.batch_transaction() as c:
                c.execute("create table synthetic_queue(id integer primary key)")
        if phase == "new-update":
            def record(index):
                with history.batch_transaction() as c:
                    c.execute("insert into synthetic_queue values (?)", (index,))
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(record, range(32)))
        with history.batch_transaction(read_only=True) as c:
            assert c.execute("select count(*) from synthetic_queue").fetchone()[0] == (
                0 if phase == "old-create" else 32)
    if phase == "old-create":
        store.archive(ORIGINAL, ".raw")
    archived = root / "inbox/originals" / (sha256(ORIGINAL).hexdigest() + ".raw")
    assert ORIGINAL not in archived.read_bytes() and store.read(archived) == ORIGINAL
    with closing(store.connect(db)) as c:
        def pragma(name):
            return c.execute("PRAGMA " + name).fetchone()[0]

        ver = pragma("cipher_version")
        provider = pragma("cipher_provider_version")
        assert ver.split()[0] == ("4.12.0" if old else "4.22.0")
        assert sql.sqlite_version == ("3.51.1" if old else "3.55.0")
        assert provider.startswith("OpenSSL 3.6.0 " if old else "OpenSSL 3.5.10 ")
        assert pragma("cipher_page_size") == "4096" and pragma("cipher_use_hmac") == "1"
        assert pragma("cipher_plaintext_header_size") == "0"
        assert pragma("cipher_hmac_algorithm") == "HMAC_SHA512"
        assert pragma("cipher_kdf_algorithm") == "PBKDF2_HMAC_SHA512"
        assert pragma("kdf_iter") == "256000"
        assert pragma("temp_store") == 2 and pragma("trusted_schema") == 0
        assert pragma("journal_mode=WAL") == "wal"
        if phase == "old-create":
            c.execute("create table jobs(id integer primary key, label text unique)")
        if phase in ("old-create", "new-update", "old-update"):
            c.execute("insert into jobs(label) values(?)", (phase,))
            c.commit()
        expected = ["old-create", "new-update", "old-update"]
        count = {"old-create": 1, "new-update": 2, "old-update": 3,
                 "new-reopen": 3, "new-restore": 2, "old-restore": 2}[phase]
        with closing(store.connect(db, readonly=True)) as reader:
            reader.row_factory = sql.Row
            assert [r["label"] for r in reader.execute("select label from jobs order by id")] == expected[:count]
            assert reader.execute("pragma cipher_integrity_check").fetchall() == []
        if phase == "new-update":
            with closing(store.connect(root / "snapshot")) as target:
                c.backup(target)
                assert target.execute("select count(*) from jobs").fetchone() == (2,)
            c.execute('ATTACH DATABASE ? AS safe KEY "x\'' + store.dbkey.hex() + '\'"',
                      (str(root / "export"),))
            c.execute("select sqlcipher_export('safe')").fetchall()
            c.execute("DETACH DATABASE safe")
    assert not db.read_bytes().startswith(b"SQLite format 3")
    print(phase, ver, sql.sqlite_version, provider, "rows", count, "HistoryDB WAL PASS", flush=True)


def test(old_exe, old_wheel):
    if not __debug__:
        raise RuntimeError("Assertions required")
    data = old_exe.read_bytes()
    assert sha256(data).hexdigest() == OLD_RELEASE
    assert sha256(old_wheel.read_bytes()).hexdigest() == OLD_WHEEL
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        with ZipFile(BytesIO(data[:data.rindex(b"PK\5\6") + 22])) as release, ZipFile(old_wheel) as wheel:
            assert release.read("_internal/" + EXT) == wheel.read(EXT)
            for name in (EXT, "sqlcipher3/dbapi2.py", "sqlcipher3/__init__.py"):
                wheel.extract(name, work / "old")
        seed = secrets.token_bytes(64)
        root = work / "synthetic"
        def step(phase, location=root):
            subprocess.run([sys.executable, "-IB", __file__, "--exercise", phase, str(location)],
                           input=seed, check=True, timeout=45)

        for phase in ("old-create", "new-update", "old-update", "new-reopen"):
            step(phase)
        for member in ("snapshot", "export"):
            from src.vault import DB, KEY
            copy = work / ("restore-" + member)
            (copy / DB).parent.mkdir(parents=True)
            shutil.copytree(root / "inbox", copy / "inbox")
            shutil.copy2(root / KEY, copy / KEY)
            shutil.copy2(root / member, copy / DB)
            print("Restore", member, flush=True)
            step("new-restore", copy)
            step("old-restore", copy)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if sys.argv[1] == "--exercise":
        folder = Path(sys.argv[3])
        if sys.argv[2].startswith("old"):
            sys.path.insert(0, str(folder.parent / "old"))
        exercise(folder, sys.argv[2], sys.stdin.buffer.read())
    else:
        test(Path(sys.argv[1]), Path(sys.argv[2]))
