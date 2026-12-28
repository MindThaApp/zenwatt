"""Installing the background tuner service: unit text, systemctl argv, marker
rules and refusals. Every test runs against a temp root with a fake systemctl."""

from __future__ import annotations

import os
import subprocess

import pytest

from corecycler import service_install as si
from corecycler.history.db import HistoryDB
from corecycler.systemd_files import MARKER

SPEC = si.ServiceSpec(
    python="/home/alice/code/corecycler/.venv/bin/python",
    pythonpath="/home/alice/code/corecycler/src",
    owner="alice",
    trust_co_writes=True,
    co_reapply_minutes=10,
    tool_pins={"CORECYCLER_Y_CRUNCHER_BIN": "/home/alice/apps/y-cruncher/y-cruncher"},
)


class FakeRun:
    def __init__(self, fail: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail or {}

    def __call__(self, argv, **kw):
        assert kw.get("timeout"), "systemctl must always run with a timeout"
        assert isinstance(argv, list)
        self.calls.append(argv)
        err = self.fail.get(argv[1])
        return subprocess.CompletedProcess(argv, 1 if err else 0, "", err or "")


@pytest.fixture
def run():
    return FakeRun()


@pytest.fixture
def service(tmp_path, run):
    return si.TunerService(root=tmp_path, run=run)


class TestUnitText:
    def test_unit_pins_everything_explicitly(self):
        text = si.unit_text(SPEC)
        assert text.startswith(MARKER + "\n")
        assert "Type=simple" in text
        assert "After=systemd-modules-load.service" in text
        assert "Restart=on-failure" in text
        assert "RestartSec=30" in text
        assert "StartLimitBurst=" in text and "StartLimitIntervalSec=" in text
        assert "RestartPreventExitStatus=3 4 5 6 7 130" in text
        assert "SuccessExitStatus=3 4" in text
        assert "WantedBy=multi-user.target" in text
        assert "User=alice\nSupplementaryGroups=zenwatt\n" in text and "CORECYCLER_USER" not in text
        assert 'Environment="PYTHONPATH=/home/alice/code/corecycler/src"' in text
        assert 'Environment="CORECYCLER_Y_CRUNCHER_BIN=/home/alice/apps/y-cruncher/y-cruncher"' in text
        assert (
            'ExecStart="/home/alice/code/corecycler/.venv/bin/python" -m corecycler.main service '
            "--co-reapply-minutes 10 --trust-co-writes"
        ) in text
        assert 'ExecStopPost=-"/home/alice/code/corecycler/.venv/bin/python" -m corecycler.tuner.igpu_guard' in text

    def test_trust_off_passes_no_trust_flag(self):
        text = si.unit_text(si.ServiceSpec(python="/p/python", pythonpath="/p/src", owner="alice"))
        assert "--trust-co-writes" not in text

    def test_percent_is_escaped(self):
        spec = si.ServiceSpec(python="/p/python", pythonpath="/p/50%/src", owner="alice")
        assert "PYTHONPATH=/p/50%%/src" in si.unit_text(spec)

    @pytest.mark.parametrize(
        "change",
        [
            {"owner": "Alice; rm"},
            {"python": "relative/python"},
            {"pythonpath": '/p/"quoted"'},
            {"python": "/p/$HOME/python"},
            {"pythonpath": "/p/new\nline"},
            {"co_reapply_minutes": -1},
            {"tool_pins": {"CORECYCLER_MPRIME_BIN": "mprime"}},
        ],
    )
    def test_unsafe_values_are_refused(self, change):
        spec = si.ServiceSpec(**{**SPEC.__dict__, **change})
        with pytest.raises(ValueError):
            si.unit_text(spec)

    def test_unknown_environment_names_are_dropped(self):
        spec = si.ServiceSpec(**{**SPEC.__dict__, "tool_pins": {"LD_PRELOAD": "/x/evil.so"}})
        assert "LD_PRELOAD" not in si.unit_text(spec)


class TestEnableDisable:
    def test_enable_writes_unit_and_enables_without_starting(self, service, run):
        ok, _ = service.enable(SPEC)
        assert ok
        assert service.unit_path.read_text() == si.unit_text(SPEC)
        assert oct(service.unit_path.stat().st_mode & 0o777) == "0o644"
        assert run.calls == [["systemctl", "daemon-reload"], ["systemctl", "enable", si.SERVICE_NAME]]
        assert not list(service.unit_path.parent.glob(".*.tmp"))

    def test_enable_refuses_a_foreign_unit(self, service, run):
        service.unit_path.parent.mkdir(parents=True)
        service.unit_path.write_text("[Service]\nExecStart=/bin/true\n")
        ok, msg = service.enable(SPEC)
        assert not ok and "not managed by ZenWatt" in msg
        assert service.unit_path.read_text() == "[Service]\nExecStart=/bin/true\n"
        assert run.calls == []

    def test_enable_refuses_a_foreign_symlink(self, service, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_text("x")
        service.unit_path.parent.mkdir(parents=True)
        os.symlink(target, service.unit_path)
        ok, _ = service.enable(SPEC)
        assert not ok
        assert target.read_text() == "x"

    def test_enable_reports_systemctl_failure(self, tmp_path):
        service = si.TunerService(root=tmp_path, run=FakeRun(fail={"enable": "boom"}))
        ok, msg = service.enable(SPEC)
        assert not ok and "boom" in msg

    def test_disable_removes_only_our_unit(self, service, run):
        service.enable(SPEC)
        run.calls.clear()
        ok, _ = service.disable()
        assert ok
        assert not service.unit_path.exists()
        assert run.calls == [["systemctl", "disable", si.SERVICE_NAME], ["systemctl", "daemon-reload"]]

    def test_disable_never_stops_a_running_session(self, service, run):
        service.enable(SPEC)
        service.disable()
        assert not any("stop" in c or "--now" in c for c in run.calls)

    def test_disable_leaves_a_foreign_unit_alone(self, service, run):
        service.unit_path.parent.mkdir(parents=True)
        service.unit_path.write_text("[Service]\n")
        ok, _ = service.disable()
        assert ok
        assert service.unit_path.read_text() == "[Service]\n"
        assert run.calls == []

    def test_dry_run_writes_and_runs_nothing(self, tmp_path, run):
        service = si.TunerService(root=tmp_path, run=run, dry_run=True)
        assert service.enable(SPEC)[0]
        assert not service.unit_path.exists()
        assert run.calls == []


class TestStartStop:
    def test_start_refreshes_a_changed_unit_then_starts(self, service, run):
        service.enable(SPEC)
        run.calls.clear()
        changed = si.ServiceSpec(**{**SPEC.__dict__, "co_reapply_minutes": 0})
        ok, _ = service.start(changed)
        assert ok
        assert "--co-reapply-minutes 0" in service.unit_path.read_text()
        assert run.calls == [
            ["systemctl", "daemon-reload"],
            ["systemctl", "start", "--no-block", si.SERVICE_NAME],
        ]

    def test_start_skips_reload_when_unchanged(self, service, run):
        service.enable(SPEC)
        run.calls.clear()
        service.start(SPEC)
        assert run.calls == [["systemctl", "start", "--no-block", si.SERVICE_NAME]]

    def test_start_refuses_when_not_installed(self, service, run):
        ok, msg = service.start(SPEC)
        assert not ok and "not installed" in msg
        assert run.calls == []

    def test_stop_is_non_blocking(self, service, run):
        assert service.stop()[0]
        assert run.calls == [["systemctl", "stop", "--no-block", si.SERVICE_NAME]]

    def test_status(self, service, run):
        assert service.status() == si.ServiceStatus(False, False, False)
        service.enable(SPEC)
        assert service.status() == si.ServiceStatus(True, True, True)


class TestOldDatabases:
    def test_v16_database_opens_and_gains_the_new_columns(self, tmp_path):
        import sqlite3

        path = tmp_path / "old.db"
        db = HistoryDB(path)
        db.close()
        conn = sqlite3.connect(path)
        # Reconstruct a v16 file: drop the v17 columns, roll the version back.
        for col in ("limits_json", "service_resumes", "service_note"):
            conn.execute(f"ALTER TABLE tuner_sessions DROP COLUMN {col}")
        conn.execute("UPDATE schema_version SET version=16")
        conn.execute(
            "INSERT INTO tuner_sessions (created_at, updated_at, status) VALUES ('2026-01-01', '2026-01-01', 'running')"
        )
        conn.commit()
        conn.close()
        db = HistoryDB(path)
        try:
            session = db.list_tuner_sessions()[0]
            assert session.status == "running"
            assert (session.limits_json, session.service_resumes, session.service_note) == ("", 0, "")
            assert db._execute_raw("SELECT version FROM schema_version").fetchone()[0] == HistoryDB.SCHEMA_VERSION
        finally:
            db.close()
