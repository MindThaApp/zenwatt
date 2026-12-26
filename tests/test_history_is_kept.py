"""Test runs and sensor history are never deleted without the user knowing."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict

import pytest

if not hasattr(sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from corecycler.config.settings import AppSettings, load_settings, save_settings
from corecycler.history.db import RunRecord
from corecycler.vendor.corex.app.settings import Settings
from tests.test_main_window_wiring import _build, _settings, _shutdown_windows, db, no_modal  # noqa: F401


@pytest.fixture
def old_run(db):  # noqa: F811
    db.create_run(RunRecord(cpu_model="old", started_at="2020-01-01T00:00:00+00:00"))
    return db


@pytest.mark.parametrize(("days", "left"), [(None, 1), (30, 0)])
def test_starting_keeps_old_runs_unless_a_time_was_chosen(monkeypatch, tmp_path, old_run, days, left):
    chosen = {} if days is None else {"history_retention_days": days}
    win = _build(monkeypatch, tmp_path, db=old_run, settings=_settings(tmp_path, **chosen))
    assert len(old_run.list_runs()) == left
    win._history_db = None


def test_a_failed_clean_up_does_not_take_the_history_away(monkeypatch, tmp_path, old_run):
    def fail(_date):
        raise RuntimeError("a tuning log points to this run")

    monkeypatch.setattr(old_run, "purge_before", fail)
    win = _build(monkeypatch, tmp_path, db=old_run, settings=_settings(tmp_path, history_retention_days=30))
    assert win._history_db is old_run
    win._history_db = None


@pytest.mark.parametrize("odd", [999999999, None])
def test_an_odd_number_of_days_deletes_nothing(monkeypatch, tmp_path, old_run, odd):
    win = _build(monkeypatch, tmp_path, db=old_run, settings=_settings(tmp_path, history_retention_days=odd))
    assert win._history_db is old_run and len(old_run.list_runs()) == 1
    win._history_db = None


def test_upgrading_with_the_old_settings_file_keeps_the_runs(monkeypatch, tmp_path, old_run):
    """What 0.0.1 wrote: every setting, with the 90 days nobody chose."""
    monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
    old = {**asdict(AppSettings()), "history_retention_days": 90}
    (tmp_path / "settings.json").write_text(json.dumps(old, default=str))
    settings = load_settings()
    assert (tmp_path / "settings.json").exists()  # it was read, not set aside
    win = _build(monkeypatch, tmp_path, db=old_run, settings=settings)
    assert len(old_run.list_runs()) == 1
    win._history_db = None
    save_settings(settings)
    assert json.loads((tmp_path / "settings.json").read_text())["history_retention_days"] == 0


@pytest.mark.parametrize(("saved", "days"), [("", 0), ('"history_retention_days": 90', 0)])
def test_the_old_default_keeps_everything(tmp_path, monkeypatch, saved, days):
    monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
    (tmp_path / "settings.json").write_text(f"{{{saved}}}")
    assert load_settings().history_retention_days == days == AppSettings().history_retention_days


def test_a_chosen_time_still_counts(tmp_path, monkeypatch):
    monkeypatch.setattr("corecycler.config.settings.CONFIG_DIR", tmp_path)
    (tmp_path / "settings.json").write_text('{"history_retention_days": 30}')
    assert load_settings().history_retention_days == 30


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("{half", 365),
        ("[]", 365),
        ('{"history_days": null}', 365),
        ('{"history_days": 0}', 365),
        ('{"history_days": 7}', 7),
        ("{}", 30),
        (None, 30),
    ],
)
def test_unreadable_monitor_settings_keep_the_sensor_history(tmp_path, text, days):
    path = tmp_path / "settings.json"
    if text is not None:
        path.write_text(text)
    assert Settings.load(path).history_days == days
