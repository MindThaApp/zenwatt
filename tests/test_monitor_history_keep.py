"""Keeping the sensor history for a shorter time deletes readings for good, so it asks first."""

from __future__ import annotations

import sqlite3
import sys
import time

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QMessageBox

from corecycler.vendor.corex.app.recorder import Recorder
from corecycler.vendor.corex.ui.history import HistoryDialog

_app = QApplication.instance() or QApplication([])
DAY = 86400


@pytest.fixture
def dialog(tmp_path):
    rec = Recorder(tmp_path / "history.db", keep_days=30)
    now = int(time.time())
    for age in (1, 10, 20):
        rec.db.execute("INSERT INTO minutes (ts, data) VALUES (?, ?)", (now - age * DAY, b""))
    rec.db.commit()
    yield HistoryDialog(rec, None, 30)
    rec.close()


def _answer(monkeypatch, button):
    asked = []

    def question(_parent, _title, text, _buttons, default):
        asked.append(text)
        assert default == QMessageBox.StandardButton.No
        return button

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def _choose(dialog, days):
    dialog.keep.setCurrentIndex(dialog.keep.findData(days))


def _rows(dialog):
    return dialog.recorder.db.execute("SELECT COUNT(*) FROM minutes").fetchone()[0]


def test_no_keeps_every_reading_and_the_old_choice(dialog, monkeypatch):
    asked = _answer(monkeypatch, QMessageBox.StandardButton.No)
    _choose(dialog, 7)
    oldest = time.strftime("%Y-%m-%d", time.localtime(time.time() - 20 * DAY))
    assert len(asked) == 1 and "older than 7 days" in asked[0] and "cannot be undone" in asked[0]
    assert "2 minutes" in asked[0] and oldest in asked[0]
    assert dialog.keep.currentData() == dialog.keep_days == dialog.recorder.keep_days == 30
    dialog.recorder.set_keep_days(dialog.recorder.keep_days)  # the clean-up that runs every hour
    assert _rows(dialog) == 3


def test_a_time_that_is_not_in_the_list_is_shown(dialog):
    dlg = HistoryDialog(dialog.recorder, None, 60)
    assert dlg.keep.currentText() == "60 days"


def test_yes_deletes_only_what_is_older(dialog, monkeypatch):
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    _choose(dialog, 7)
    assert _rows(dialog) == 1 and dialog.keep_days == dialog.recorder.keep_days == 7


@pytest.mark.parametrize("days", [90, 365])
def test_a_choice_that_deletes_nothing_does_not_ask(dialog, monkeypatch, days):
    asked = _answer(monkeypatch, QMessageBox.StandardButton.No)
    _choose(dialog, days)
    assert not asked and dialog.keep_days == days and _rows(dialog) == 3


@pytest.mark.parametrize("locked", ["before", "during"])
def test_a_locked_history_file_keeps_everything_and_says_so(dialog, monkeypatch, tmp_path, locked):
    rec, told = dialog.recorder, []
    rec.db.execute("PRAGMA busy_timeout = 1")
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text: told.append(text))
    other = sqlite3.connect(tmp_path / "history.db", isolation_level=None)
    if locked == "before":
        monkeypatch.setattr(rec, "older_than", lambda _days: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    else:
        other.execute("BEGIN IMMEDIATE")
        _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    rec._minute, rec._acc = int(time.time()) // 60, {"cpu": [1.0, 1, 1.0, 1.0]}
    monkeypatch.setattr("corecycler.vendor.corex.app.recorder._pack", lambda _acc: b"")
    _choose(dialog, 7)
    if locked == "during":
        other.execute("ROLLBACK")
    other.close()
    assert len(told) == 1 and "locked" in told[0] and "Nothing was deleted" in told[0]
    assert dialog.keep.currentData() == dialog.keep_days == rec.keep_days == 30
    assert rec._acc  # the minute being recorded is not lost
    rec.flush()
    assert _rows(dialog) == 4


def test_a_failed_delete_is_not_carried_out_later(dialog, monkeypatch):
    rec = dialog.recorder
    real = rec.db

    class CommitFails:
        """The delete itself works; saving it does not."""

        deleted = False

        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *args):
            self.deleted = self.deleted or sql.startswith("DELETE")
            return real.execute(sql, *args)

        def commit(self):
            if self.deleted:
                raise sqlite3.OperationalError("database is locked")
            real.commit()

    rec.db = CommitFails()
    with pytest.raises(sqlite3.OperationalError):
        rec.set_keep_days(7)
    rec.db = real
    real.commit()
    assert _rows(dialog) == 3 and rec.keep_days == 30


def test_a_lock_when_a_minute_ends_does_not_lose_that_minute(dialog, tmp_path):
    rec = dialog.recorder
    rec.db.execute("PRAGMA busy_timeout = 1")
    rec._minute, rec._acc = int(time.time()) // 60, {1: [1.0, 1, 1.0]}
    other = sqlite3.connect(tmp_path / "history.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        rec.flush()
    other.execute("ROLLBACK")
    other.close()
    rec.flush()
    assert _rows(dialog) == 4


def test_a_minute_that_could_not_be_saved_is_kept_for_the_next_try(dialog):
    rec = dialog.recorder
    real = rec.db

    class DiskError:
        def execute(self, sql, *args):
            return real.execute(sql, *args)

        def commit(self):
            real.rollback()  # what SQLite does itself after a write error
            raise sqlite3.OperationalError("disk I/O error")

    rec._minute, rec._acc = int(time.time()) // 60, {1: [1.0, 1, 1.0]}
    rec.db = DiskError()
    with pytest.raises(sqlite3.OperationalError):
        rec.flush()
    rec.db = real
    rec.flush()
    assert _rows(dialog) == 4


def test_a_closed_history_changes_nothing(dialog, monkeypatch):
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text: told.append(text))
    dialog.recorder.close()
    _choose(dialog, 7)
    assert len(told) == 1 and dialog.keep.currentData() == dialog.keep_days == 30
