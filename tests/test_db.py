import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402
from schema import open_db  # noqa: E402


def test_database_is_encrypted_on_disk(tmp_path):
    path = str(tmp_path / "m.db")
    conn = open_db(path)
    conn.execute("INSERT INTO meta VALUES ('secret', 'tremor data')")
    conn.commit()
    conn.close()
    raw = open(path, "rb").read()
    assert not raw.startswith(db.PLAINTEXT_HEADER)
    assert b"tremor data" not in raw
    assert os.path.exists(db.key_path(path))
    assert db.get_key(path) not in open(db.key_path(path), "rb").read()   # key file is DPAPI-wrapped
    # The normal sqlite3 module can't read it.
    with pytest.raises(sqlite3.DatabaseError):
        sqlite3.connect(path).execute("SELECT * FROM meta").fetchall()
    # db.connect can, read-only too.
    ro = db.connect(path, readonly=True)
    assert ro.execute("SELECT value FROM meta WHERE key='secret'").fetchone()[0] == "tremor data"


def test_existing_plain_database_is_encrypted_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    plain = sqlite3.connect(path)
    plain.execute("PRAGMA journal_mode=WAL")
    plain.execute("CREATE TABLE t (x)")
    plain.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(1000)])
    plain.commit()
    plain.close()
    assert db.is_plaintext(path)

    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*), SUM(x) FROM t").fetchone() == (1000, sum(range(1000)))
    conn.close()
    assert not db.is_plaintext(path)


def test_wrong_or_missing_key_fails_cleanly(tmp_path):
    path = str(tmp_path / "m.db")
    open_db(path).close()
    os.remove(db.key_path(path))
    with pytest.raises(db.KeyMissing):
        db.connect(path)


def test_delete_database_removes_key(tmp_path):
    path = str(tmp_path / "m.db")
    open_db(path).close()
    db.delete_database(path)
    assert not any(os.path.exists(path + s) for s in ("", "-wal", "-shm", ".key"))
