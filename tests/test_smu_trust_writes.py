"""Trust-writes mode: accepted CO writes are assumed applied (no read-back)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

import corecycler.smu.driver as driver_mod
from corecycler.smu.commands import CPUGeneration, get_commands
from corecycler.smu.driver import RyzenSMU, SMUResponse

STRIX_HALO = get_commands(CPUGeneration.ZEN5_STRIX_HALO)
ZEN5 = get_commands(CPUGeneration.ZEN5_GRANITE_RIDGE)

OK = SMUResponse(success=True, args=(0,) * 6, raw=b"")
FAIL = SMUResponse(success=False, args=(0,) * 6, raw=b"")
# What the broken read command returns on Strix Halo.
GARBAGE = SMUResponse(success=True, args=(525,) + (0,) * 5, raw=b"")


class _Mailbox:
    """Records every command; set commands answer ``set_ok``, reads answer garbage."""

    def __init__(self, commands, *, set_ok: bool = True) -> None:
        self.commands = commands
        self.set_ok = set_ok
        self.sent: list[tuple[int, int]] = []

    def send(self, cmd, args=(0,) * 6):
        self.sent.append((cmd, args[0] if args else 0))
        if cmd == self.commands.get_co_cmd:
            return GARBAGE
        return OK if self.set_ok else FAIL

    def set_calls(self) -> list[int]:
        return [a for c, a in self.sent if c == self.commands.set_co_cmd]

    def reads(self) -> int:
        return sum(1 for c, _ in self.sent if c == self.commands.get_co_cmd)


@pytest.fixture
def boot_id(monkeypatch):
    state = {"id": "boot-A"}
    monkeypatch.setattr(driver_mod, "_read_boot_id", lambda path=None: state["id"])
    return state


@pytest.fixture
def shadow_path(tmp_path):
    return tmp_path / "state" / "co_shadow.json"


def _smu(commands, shadow_path, *, trust=True, dry_run=False, cores=16, set_ok=True):
    smu = RyzenSMU(commands, MagicMock(), dry_run=dry_run, trust_writes=trust, shadow_path=shadow_path)
    box = _Mailbox(commands, set_ok=set_ok)
    smu._send_command = box.send
    smu._send_rsmu_command = box.send
    smu.check_writable = lambda: (True, "OK")
    smu.check_smn_readable = lambda: (False, "no SMN in tests")
    topo = MagicMock()
    topo.cores = {i: MagicMock(ccd=i // 8) for i in range(cores)}
    smu.set_topology(topo)
    return smu, box


class TestTrustWrites:
    def test_accepted_write_skips_readback_and_updates_shadow(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        assert smu.set_co_offset(3, -15) is True
        assert box.reads() == 0
        assert len(box.set_calls()) == 1
        assert smu.shadow_offsets() == {3: -15}

    def test_rejected_write_returns_false_and_leaves_shadow(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        assert smu.set_co_offset(3, -10) is True
        box.set_ok = False
        assert smu.set_co_offset(3, -20) is False
        assert smu.shadow_offsets() == {3: -10}
        assert smu.get_co_offset(3) == -10

    def test_get_co_offset_returns_shadow_not_hardware(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        assert smu.get_co_offset(5) == 0  # nothing written this boot
        smu.set_co_offset(5, -12)
        assert smu.get_co_offset(5) == -12
        assert box.reads() == 0

    def test_range_check_still_applies(self, boot_id, shadow_path):
        smu, _ = _smu(STRIX_HALO, shadow_path)
        with pytest.raises(ValueError):
            smu.set_co_offset(0, -51)

    def test_set_all_co_updates_every_known_core(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        assert smu.set_all_co(-15) is True
        assert box.reads() == 0
        assert smu.shadow_offsets() == {c: -15 for c in range(16)}
        assert smu.reset_all_co() is True
        assert smu.shadow_offsets() == {c: 0 for c in range(16)}

    def test_set_all_co_rejected_leaves_shadow(self, boot_id, shadow_path):
        smu, _ = _smu(STRIX_HALO, shadow_path, set_ok=False)
        assert smu.set_all_co(-15) is False
        assert smu.shadow_offsets() == {}


class TestShadowPersistence:
    def test_shadow_persists_within_the_same_boot(self, boot_id, shadow_path):
        smu, _ = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(2, -8)
        data = json.loads(shadow_path.read_text())
        assert data.pop("asleep") is not None
        assert data == {"boot_id": "boot-A", "offsets": {"2": -8}}
        again, _ = _smu(STRIX_HALO, shadow_path)
        assert again.get_co_offset(2) == -8

    def test_shadow_discarded_after_reboot(self, boot_id, shadow_path):
        smu, _ = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(2, -8)
        boot_id["id"] = "boot-B"
        after, box = _smu(STRIX_HALO, shadow_path)
        assert after.shadow_offsets() == {}
        assert after.get_co_offset(2) == 0
        assert after.reapply_shadow() is True
        assert box.set_calls() == []

    def test_unreadable_shadow_starts_empty(self, boot_id, shadow_path):
        shadow_path.parent.mkdir(parents=True)
        shadow_path.write_text("{not json")
        smu, _ = _smu(STRIX_HALO, shadow_path)
        assert smu.shadow_offsets() == {}

    def test_dry_run_never_writes_shadow(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path, dry_run=True)
        assert smu.set_co_offset(1, -10) is True
        assert smu.set_all_co(-10) is True
        assert box.sent == []
        assert smu.shadow_offsets() == {}
        assert not shadow_path.exists()

    def test_trust_off_never_touches_shadow_file(self, boot_id, shadow_path):
        smu, _ = _smu(ZEN5, shadow_path, trust=False)
        smu.set_co_offset(1, -10)
        assert not shadow_path.exists()


class TestReapplyShadow:
    def test_resends_only_non_zero_values(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(1, -10)
        smu.set_co_offset(2, 0)
        smu.set_co_offset(3, -5)
        box.sent.clear()
        assert smu.reapply_shadow() is True
        assert len(box.set_calls()) == 2
        assert box.reads() == 0

    def test_reports_rejection(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(1, -10)
        box.set_ok = False
        assert smu.reapply_shadow() is False
        assert smu.shadow_offsets() == {1: -10}

    def test_noop_in_dry_run(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(1, -10)
        smu.dry_run = True
        box.sent.clear()
        assert smu.reapply_shadow() is True
        assert box.sent == []


class TestTrustOffKeepsVerification:
    def test_readback_mismatch_fails(self, boot_id, shadow_path):
        smu, box = _smu(STRIX_HALO, shadow_path, trust=False)
        assert smu.set_co_offset(0, -15) is False
        assert box.reads() == 1

    def test_set_all_readback_mismatch_fails(self, boot_id, shadow_path):
        smu, _ = _smu(STRIX_HALO, shadow_path, trust=False)
        assert smu.set_all_co(-15) is False


class TestReapplier:
    def test_run_once_reports_rejection(self, boot_id, shadow_path):
        from corecycler.smu.reapply import CoReapplier

        smu, box = _smu(STRIX_HALO, shadow_path)
        smu.set_co_offset(1, -10)
        reapplier = CoReapplier(smu, 1)
        assert reapplier.run_once() is True
        box.set_ok = False
        assert reapplier.run_once() is False

    def test_start_only_when_enabled_with_interval(self, boot_id, shadow_path):
        from corecycler.smu.reapply import start_reapplier

        smu, _ = _smu(STRIX_HALO, shadow_path)
        assert start_reapplier(smu, False, 5) is None
        assert start_reapplier(smu, True, 0) is None
        assert start_reapplier(None, True, 5) is None
        reapplier = start_reapplier(smu, True, 5)
        try:
            assert reapplier is not None and reapplier.running
        finally:
            reapplier.stop()
        assert not reapplier.running


class TestTrustSetting:
    def test_flag_then_setting_then_env(self, monkeypatch):
        from corecycler.config.settings import TRUST_CO_WRITES_ENV, AppSettings, trust_co_writes_enabled

        monkeypatch.delenv(TRUST_CO_WRITES_ENV, raising=False)
        assert trust_co_writes_enabled(AppSettings()) is False
        assert trust_co_writes_enabled(AppSettings(trust_co_writes=True)) is True
        assert trust_co_writes_enabled(AppSettings(trust_co_writes=True), flag=False) is False
        monkeypatch.setenv(TRUST_CO_WRITES_ENV, "1")
        assert trust_co_writes_enabled(AppSettings()) is True
        assert trust_co_writes_enabled(AppSettings(), flag=False) is False


class TestTunerWithTrustMode:
    """The tuner resumes on a CPU whose CO read returns garbage once trust mode is on."""

    def _engine(self, db, topo, backend, smu):
        from corecycler.tuner.config import TunerConfig
        from corecycler.tuner.engine import TunerEngine

        cfg = TunerConfig(cores_to_test=[0, 1], start_offset=-5, search_duration_seconds=1)
        eng = TunerEngine(db=db, topology=topo, smu=smu, backend=backend, config=cfg)
        eng._start_worker = lambda *a, **k: None  # no real worker threads
        return eng

    def _session(self, db, topo, backend, smu):
        from unittest.mock import patch

        eng = self._engine(db, topo, backend, smu)
        with patch.object(eng, "_run_next"):
            eng.start()
        assert eng._apply_co(0, -5) and eng._apply_co(1, -5)
        assert eng._apply_co(0, -10)  # mid-test offset resident at exit
        return eng._session_id

    def _smu_for(self, topo, shadow_path, *, trust=True):
        smu = RyzenSMU(STRIX_HALO, MagicMock(), trust_writes=trust, shadow_path=shadow_path)
        box = _Mailbox(STRIX_HALO)
        smu._send_command = box.send
        smu._send_rsmu_command = box.send
        smu.check_writable = lambda: (True, "OK")
        smu.check_smn_readable = lambda: (False, "no SMN in tests")
        smu.set_topology(topo)
        return smu, box

    @pytest.fixture
    def db(self):
        from corecycler.history.db import HistoryDB

        d = HistoryDB(":memory:")
        yield d
        d.close()

    def test_resume_without_reboot_restores_baselines_and_sees_no_drift(
        self, db, topo_single_ccd, mock_backend, boot_id, shadow_path, monkeypatch
    ):
        import corecycler.tuner.engine as engine_mod

        monkeypatch.setattr(engine_mod, "_rebooted_since", lambda *a, **k: False)
        smu, _ = self._smu_for(topo_single_ccd, shadow_path)
        sid = self._session(db, topo_single_ccd, mock_backend, smu)

        again, _ = self._smu_for(topo_single_ccd, shadow_path)  # app restarted, same boot
        assert again.get_co_offset(0) == -10
        eng = self._engine(db, topo_single_ccd, mock_backend, again)
        drift: list[str] = []
        eng.co_drift_detected.connect(drift.append)
        eng.resume(sid)
        assert drift == []
        assert eng.status != "paused"
        # Every value the tuner believes resident went through the write path.
        applied = {c: v for c, v in eng._co_applied.items() if v is not None}
        assert applied and again.shadow_offsets() == applied

    def test_resume_after_reboot_starts_from_empty_shadow(
        self, db, topo_single_ccd, mock_backend, boot_id, shadow_path
    ):
        smu, _ = self._smu_for(topo_single_ccd, shadow_path)
        sid = self._session(db, topo_single_ccd, mock_backend, smu)

        boot_id["id"] = "boot-B"
        after, _ = self._smu_for(topo_single_ccd, shadow_path)
        assert after.shadow_offsets() == {}
        eng = self._engine(db, topo_single_ccd, mock_backend, after)
        drift: list[str] = []
        eng.co_drift_detected.connect(drift.append)
        eng.resume(sid)
        assert drift == []
        assert eng.status != "paused"
        applied = {c: v for c, v in eng._co_applied.items() if v is not None}
        assert applied and after.shadow_offsets() == applied

    def test_without_trust_mode_garbage_readback_pauses_resume(
        self, db, topo_single_ccd, mock_backend, boot_id, shadow_path
    ):
        smu, _ = self._smu_for(topo_single_ccd, shadow_path)
        sid = self._session(db, topo_single_ccd, mock_backend, smu)

        strict, _ = self._smu_for(topo_single_ccd, shadow_path, trust=False)
        eng = self._engine(db, topo_single_ccd, mock_backend, strict)
        logs: list[str] = []
        eng.log_message.connect(logs.append)
        eng.resume(sid)
        assert any("Baselines could not be restored" in m for m in logs)
