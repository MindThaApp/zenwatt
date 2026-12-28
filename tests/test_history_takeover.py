"""Taking over another history: nothing left out, nothing twice; a first start cut off halfway."""

from __future__ import annotations

import contextlib
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from corecycler.config import user_db
from corecycler.history import db as history
from corecycler.history.db import HistoryDB, RunRecord
from tests.test_history_db import _V1_SCHEMA

OWN = {"schema_version", "adopted_histories"}  # about the file itself, not records


def tables(conn) -> list[str]:
    names = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    return [r[0] for r in names.fetchall()]


def layout(db: HistoryDB) -> dict:
    return {t: sorted(tuple(r)[1:4] for r in db._execute_raw(f"PRAGMA table_info({t})")) for t in tables(db_conn(db))}


def db_conn(db: HistoryDB):
    return db._HistoryDB__conn


def fill(path: Path) -> dict[str, dict]:
    """One row in every table, with its own value in every column that is no reference."""
    HistoryDB(path).close()
    conn = sqlite3.connect(path)
    want = {}
    for t in tables(conn):
        if t in OWN:
            continue
        refs = {r[3] for r in conn.execute(f"PRAGMA foreign_key_list({t})")}
        row = {}
        for n, name, kind, *_ in conn.execute(f"PRAGMA table_info({t})").fetchall():
            row[name] = 7 if name == "id" or name in refs else f"{t}.{name}" if kind == "TEXT" else 40 + n
        conn.execute(f"INSERT INTO {t} VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        want[t] = row
    conn.commit()
    conn.close()
    return want


@pytest.fixture
def dst(tmp_path):
    db = HistoryDB(tmp_path / "dst.db")
    yield db
    db.close()


def test_every_table_and_column_of_the_newest_layout_is_taken_over(tmp_path, dst):
    want = fill(tmp_path / "src.db")
    dst.create_run(RunRecord(cpu_model="here before"))  # so new ids differ from the old ones
    assert dst.merge_from(tmp_path / "src.db") == {"contexts": 1, "runs": 1, "tuner_sessions": 1}
    ids = {t: dst._execute_raw(f"SELECT max(id) FROM {t}").fetchone()[0] for t, row in want.items() if "id" in row}
    assert ids["runs"] == 2
    assert set(want) == set(tables(db_conn(dst))) - OWN
    for t, row in want.items():
        refs = {r["from"]: r["table"] for r in dst._execute_raw(f"PRAGMA foreign_key_list({t})").fetchall()}
        got = dict(dst._execute_raw(f"SELECT * FROM {t} ORDER BY rowid DESC LIMIT 1").fetchone())
        expected = {c: ids[refs[c]] if c in refs else v for c, v in row.items() if c != "id"}
        assert {c: v for c, v in got.items() if c != "id"} == expected, t


def test_the_source_keeps_its_records_and_layout(tmp_path, dst):
    src = tmp_path / "old.db"
    conn = sqlite3.connect(src, isolation_level=None)
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO runs (started_at, cpu_model, backend) VALUES ('2025-01-01', 'old', 'mprime')")
    before = list(conn.iterdump())
    conn.close()
    assert dst.merge_from(src)["runs"] == 1
    with sqlite3.connect(src) as conn:
        assert list(conn.iterdump()) == before


def test_records_still_in_the_log_file_are_taken_over(tmp_path, dst):
    src = HistoryDB(tmp_path / "src.db")
    src.create_run(RunRecord(cpu_model="not yet in the main file"))
    try:  # still open, as after a program that was killed
        assert dst.merge_from(tmp_path / "src.db")["runs"] == 1
    finally:
        src.close()


def test_a_missing_source_is_an_error_and_makes_no_file(tmp_path, dst):
    with pytest.raises(sqlite3.Error):
        dst.merge_from(tmp_path / "nothing.db")
    assert not (tmp_path / "nothing.db").exists()


class TestAdopt:
    @pytest.fixture(autouse=True)
    def _root(self):
        with patch.object(history.os, "geteuid", return_value=0):
            yield

    def test_cut_off_before_the_rename_nothing_comes_twice(self, tmp_path, dst):
        root = tmp_path / "root.db"
        fill(root)
        with patch.object(Path, "replace", side_effect=OSError("cut off")), pytest.raises(OSError, match="cut off"):
            history.adopt_legacy_root_db(dst, root)
        assert root.exists()
        history.adopt_legacy_root_db(dst, root)
        assert not root.exists() and (tmp_path / "root.db.adopted").exists()
        assert len(dst.list_runs()) == len(dst.list_tuner_sessions()) == 1

    def test_cut_off_during_the_merge_it_all_comes_later(self, tmp_path, dst):
        root = tmp_path / "root.db"
        fill(root)
        with patch.object(dst, "_now_iso", side_effect=OSError("cut off")), pytest.raises(OSError, match="cut off"):
            history.adopt_legacy_root_db(dst, root)
        assert dst.list_runs() == [] and root.exists()
        assert history.adopt_legacy_root_db(dst, root)["runs"] == 1

    def test_two_different_histories_are_both_taken_over(self, tmp_path, dst):
        for name in ("one", "two"):
            src = HistoryDB(tmp_path / "root.db")
            src.create_run(RunRecord(cpu_model=name))
            src.close()
            history.adopt_legacy_root_db(dst, tmp_path / "root.db")
        assert {r.cpu_model for r in dst.list_runs()} == {"one", "two"}

    def test_a_log_file_left_over_is_kept_with_it(self, tmp_path, dst):
        root = tmp_path / "root.db"
        fill(root)
        with patch.object(dst, "merge_from", return_value={}):
            (tmp_path / "root.db-wal").write_text("rows")
            history.adopt_legacy_root_db(dst, root)
        assert (tmp_path / "root.db.adopted-wal").read_text() == "rows"

    def test_the_users_folder_is_only_touched_with_the_users_rights(self, tmp_path, dst, monkeypatch):
        """Root would follow a link, or a planted journal, that the user put next to the copy."""
        fill(tmp_path / "root.db")
        inside, opened = [], []

        @contextlib.contextmanager
        def as_user():
            inside.append(1)
            try:
                yield
            finally:
                inside.pop()

        def connect(path, *a, _real=sqlite3.connect, **k):
            opened.append((str(path), bool(inside)))
            return _real(path, *a, **k)

        def open_file(self, *a, _real=Path.open, **k):
            opened.append((str(self), bool(inside)))
            return _real(self, *a, **k)

        for module in (history, user_db):
            monkeypatch.setattr(module, "as_user", as_user)
        monkeypatch.setattr(history, "rights_for", lambda _p: contextlib.nullcontext())
        monkeypatch.setattr(sqlite3, "connect", connect)
        monkeypatch.setattr(Path, "open", open_file)
        dst.merge_from(tmp_path / "root.db")
        assert {p for p, users in opened if not users} == {":memory:", f"{(tmp_path / 'root.db').as_uri()}?mode=rw"}
        assert any(users and "zenwatt-history-" in p for p, users in opened)

    def test_it_is_on_the_disk_before_the_old_file_is_renamed(self, tmp_path, dst):
        fill(tmp_path / "root.db")
        said = []
        db_conn(dst).set_trace_callback(said.append)
        dst.merge_from(tmp_path / "root.db")
        db_conn(dst).set_trace_callback(None)
        full = said.index("PRAGMA main.synchronous=FULL")
        assert full < said.index("BEGIN IMMEDIATE") < said.index("COMMIT")
        assert said.index("COMMIT") < said.index("PRAGMA main.synchronous=NORMAL")
        assert dst._execute_raw("PRAGMA synchronous").fetchone()[0] == 1

    def test_a_rename_that_fails_is_told_apart(self, tmp_path, dst):
        fill(tmp_path / "root.db")
        with patch.object(Path, "replace", side_effect=OSError("read-only")), pytest.raises(history.OldFileStaysError):
            history.adopt_legacy_root_db(dst, tmp_path / "root.db")
        assert len(dst.list_runs()) == 1

    def test_a_damaged_source_is_named_itself(self, tmp_path, dst):
        with (
            patch.object(history, "HistoryDB", side_effect=RuntimeError("the copy")),
            pytest.raises(RuntimeError, match="src.db is damaged"),
        ):
            sqlite3.connect(tmp_path / "src.db").close()
            dst.merge_from(tmp_path / "src.db")


V18_TABLES = [
    t for t in re.findall(r"CREATE TABLE IF NOT EXISTS \w+ \(.*?\n\);", HistoryDB._DDL_FRESH, re.S)
    if "tuner_stretch_refs" not in t and "adopted_histories" not in t
]


@pytest.mark.parametrize("made", range(1, len(V18_TABLES) + 1))
def test_a_first_start_of_version_18_cut_off_at_any_table_is_completed(tmp_path, dst, made):
    path = tmp_path / "cut.db"
    conn = sqlite3.connect(path)
    for ddl in V18_TABLES[:made]:
        conn.execute(re.sub(r"\n    stretch_pending .*", "", ddl))
    conn.execute("INSERT INTO schema_version VALUES (18)")
    conn.commit()
    conn.close()
    db = HistoryDB(path)
    try:
        assert layout(db) == layout(dst)
    finally:
        db.close()


@pytest.mark.parametrize("version_written", [False, True])
def test_a_first_start_an_older_version_did_not_finish_is_completed(tmp_path, dst, version_written):
    path = tmp_path / "cut.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    if version_written:
        conn.execute("INSERT INTO schema_version VALUES (19)")
    conn.commit()
    conn.close()
    db = HistoryDB(path)
    try:
        assert layout(db) == layout(dst)
        assert [r[0] for r in db._execute_raw("SELECT version FROM schema_version")] == [HistoryDB.SCHEMA_VERSION]
    finally:
        db.close()


def test_a_first_start_is_all_or_nothing(tmp_path):
    path = tmp_path / "h.db"
    conn = sqlite3.connect(path, isolation_level=None)
    for statement in HistoryDB._DDL_FRESH.split(";")[:6]:
        conn.execute(statement)
    conn.close()  # cut off
    with sqlite3.connect(path) as conn:
        assert tables(conn) == []


@pytest.mark.parametrize("version", range(2, HistoryDB.SCHEMA_VERSION + 1))
def test_an_upgrade_cut_off_before_its_number_runs_again(tmp_path, dst, version):
    path = tmp_path / "h.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript(_V1_SCHEMA)
    conn.close()
    with patch.object(HistoryDB, "SCHEMA_VERSION", version), patch.object(HistoryDB, "_DDL_FRESH", ""):
        HistoryDB(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE schema_version SET version=?", (version - 1,))
    db = HistoryDB(path)
    try:
        assert layout(db) == layout(dst)
    finally:
        db.close()
