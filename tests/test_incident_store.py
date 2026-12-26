"""Synthetic historical SQLite files only. Each test owns a fresh temporary directory."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from core import incident_store as store

KEY = "L2-ABCDEF0123456789"
INC = "INC000000001"
STAMP = "2026-01-02T03:04:05+00:00"

# Deliberately independent of current DDL: legacy readers rely on these columns.
LEGACY = """
CREATE TABLE diagnostic_cases (
    id TEXT PRIMARY KEY, input_key TEXT NOT NULL, external_inc TEXT UNIQUE
);
CREATE TABLE diagnostic_runs (
    id INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
    payload TEXT NOT NULL, recorded_at TEXT NOT NULL, UNIQUE(case_id, payload)
);
CREATE TABLE incident_checks (
    id INTEGER PRIMARY KEY, incident TEXT NOT NULL, uuid TEXT NOT NULL, source TEXT NOT NULL,
    search_window TEXT NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL,
    source_link TEXT NOT NULL DEFAULT '', recorded_at TEXT NOT NULL
);
CREATE TABLE incident_attachments (
    id INTEGER PRIMARY KEY,
    check_id INTEGER NOT NULL REFERENCES incident_checks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, caption TEXT NOT NULL, excerpt TEXT NOT NULL, image BLOB NOT NULL
);
"""
IMPORTS = """
CREATE TABLE case_call_imports (
    id INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
    digest TEXT NOT NULL, imported_at TEXT NOT NULL, original TEXT NOT NULL,
    parsed TEXT NOT NULL, UNIQUE(case_id,digest)
);
"""


def populate(conn, variant):
    if variant == "empty":
        return
    conn.executescript(LEGACY)
    conn.execute("INSERT INTO diagnostic_cases VALUES (?,?,?)", (KEY, "fixture", INC))
    payload = {"title": "Синтетика", "facts": "Сводка", "services": [], "status": "OK"}
    if variant == "ux":
        payload.update(kind="diagnostic", context={"product": "recording", "window": 60})
    conn.execute("INSERT INTO diagnostic_runs VALUES (1,?,?,?)", (KEY, json.dumps(payload), STAMP))
    conn.execute(
        "INSERT INTO incident_checks VALUES (1,?,'','Demo','old','found','note','',?)",
        (KEY, STAMP),
    )
    conn.execute("INSERT INTO incident_attachments VALUES (1,1,'image','demo','',?)", (b"example",))
    if variant == "preview":
        conn.executescript(IMPORTS)
        conn.execute(
            "INSERT INTO case_call_imports VALUES (1,?,'digest',?,'example','[]')", (KEY, STAMP)
        )
    conn.commit()


def submit(path, request_id="first", case_id="", inc="", separate=False):
    return store.save(
        path,
        request_id=request_id,
        case_id=case_id,
        inc=inc,
        separate=separate,
        snapshot={"title": "Test", "form": {"window": 90}},
    )


def check_database(conn):
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("variant", ["empty", "feature", "ux", "preview"])
def test_migration_restart_interruption_and_restore(tmp_path, variant):
    path = tmp_path / "source.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    restored = tmp_path / "restored.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        populate(conn, variant)
        before = store.details(path, KEY)
        assert before == store.details(path, INC)
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        original = list(conn.iterdump())
        with closing(sqlite3.connect(backup)) as target:
            conn.backup(target)
        store.migrate(path)
        store.migrate(path)
        assert conn.execute("PRAGMA user_version").fetchone() == (store.VERSION,)
        assert store.details(path, KEY) == before
        if before:
            assert before["checks"][0]["search_window"] == "old"
            assert before["attachments"][0]["check_id"] == 1
            if variant == "ux":
                assert before["runs"][0]["context"]["window"] == 60
            if variant == "preview":
                assert before["imports"] == [{"id": 1, "imported_at": STAMP}]
                assert conn.execute("SELECT original FROM case_call_imports").fetchone() == (
                    "example",
                )
        conn.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON case_save_requests
                         BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            submit(path)
        assert store.details(path, KEY) == before
        assert len(store.search(path)) == int(bool(before))
        conn.execute("DROP TRIGGER interrupt")
        key = submit(path, case_id=KEY if before else "")
        result = store.details(path, key)
        assert len(result["runs"]) == 1 + int(bool(before))
        if before:
            assert result["checks"] == before["checks"]
            assert result["attachments"] == before["attachments"]
            assert result["imports"] == before["imports"]
        check_database(conn)

    with closing(sqlite3.connect(backup)) as src, closing(sqlite3.connect(restored)) as dest:
        src.backup(dest)
        check_database(dest)
        assert dest.execute("PRAGMA user_version").fetchone() == (0,)
        assert list(dest.iterdump()) == original
        if before:
            assert dest.execute(
                "SELECT image FROM incident_attachments WHERE check_id=1"
            ).fetchone() == (b"example",)
    assert store.details(restored, KEY) == before


def test_repeated_and_concurrent_save(tmp_path):
    path = tmp_path / "history.sqlite3"
    assert store.search(path) == []
    assert store.details(path, KEY) is None
    assert not path.exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: submit(path, inc=INC), range(2))
    assert first == second
    assert len(store.details(path, first)["runs"]) == 1
    with pytest.raises(store.DuplicateIncident) as exc:
        submit(path, request_id="retry", inc=INC)
    assert [item["id"] for item in exc.value.cases] == [first]
    other = submit(path, request_id="retry", inc=INC, separate=True)
    assert first != other
    assert {item["id"] for item in store.search(path, INC)} == {first, other}
    assert store.details(path, INC) is None
    assert submit(path, request_id="update", case_id=other, inc=INC) == other
    assert len(store.details(path, other)["runs"]) == 2


def test_check_only_legacy_incident(tmp_path):
    path = tmp_path / "checks.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(LEGACY)
        conn.execute(
            "INSERT INTO incident_checks VALUES (1,?,'','Demo','','found','','',?)", (INC, STAMP)
        )
        conn.commit()
    assert store.details(path, INC)["checks"][0]["source"] == "Demo"
    assert submit(path, case_id=INC) == INC
    assert store.details(path, INC)["inc"] == INC
    assert len(store.search(path)) == 1
    with pytest.raises(store.DuplicateIncident):
        submit(path, request_id="other", inc=INC)


def test_request_cannot_be_reused_for_another_edit(tmp_path):
    path = tmp_path / "history.sqlite3"
    key = submit(path)
    assert submit(path, request_id="correction", case_id=key) == key
    for changes in ({"form": {"window": 30}}, {"secondary_form": {"uuid": "demo"}}):
        with pytest.raises(ValueError, match="другими данными"):
            store.save(
                path,
                request_id="correction",
                case_id=key,
                inc="",
                separate=False,
                snapshot={"title": "Test", "form": {"window": 90}, **changes},
            )
    assert len(store.details(path, key)["runs"]) == 2


def test_schema_upgrade_rollback(tmp_path):
    path = tmp_path / "fault.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE VIEW case_save_requests AS SELECT 1")
        with pytest.raises(sqlite3.Error):
            submit(path)
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [
            ("case_save_requests",)
        ]
