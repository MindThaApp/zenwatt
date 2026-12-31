"""Read all on the Power & Clocks tab: the root command, every state of the page, and the figures."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

qt = pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402

from corecycler import access  # noqa: E402
from corecycler.access import setup  # noqa: E402
from corecycler.access import zenwatt_helper as h  # noqa: E402
from corecycler.gui.widgets import cpu_figures_box as box  # noqa: E402
from corecycler.power import cpu_figures as cf  # noqa: E402
from corecycler.power import zensmu as zs  # noqa: E402
from corecycler.power.zensmu import ZenSmu  # noqa: E402

CAPS = frozenset({"pbo_limits", "curve_optimizer_read"})
ACCESS = access.AccessState(
    is_root=False,
    helper_installed=True,
    helper_current=True,
    group_exists=True,
    user_listed=True,
    process_in_group=True,
    smu_present=True,
    cpufreq_writable=True,
    msr_readable=False,
    installed_version=h.HELPER_VERSION,
)
STATUS = {
    "codename": "granite-ridge",
    "is_root": True,
    "telemetry": {
        "ppt_limit_w": 162.0,
        "ppt_value_w": 101.26,
        "tdc_limit_a": 120.0,
        "tdc_value_a": 50.0,
        "edc_limit_a": 180.0,
        "edc_value_a": None,
        "tctl_limit_c": 95.0,
        "tctl_value_c": 70.5,
        "ccd_temps_c": {"1": 71.25, "2": 50.0},
        "fclk_mhz": 2000.0,
        "uclk_mhz": 3000.0,
        "mclk_mhz": 3000.0,
        "vddcr_soc_v": 1.2,
    },
    "co": {
        "cores": [{"core_index": i, "ccd": i // 8, "margin": -10 - i} for i in reversed(range(16))],
        "igpu": None,
    },
    "curve_shaper": {t: {"low": 0, "med": -5, "high": 5} for t in ("min", "low", "med", "high", "max")},
    "pbo": {
        "scalar": 1.0,
        "fmax_mhz": 5750,
        "fused": {"ppt_w": 162, "vdd_tdc_a": 120, "edc_a": 180, "tdp_w": 120, "tjmax_c": 95, "slow_w": None},
        "flags": {"overclockable": True, "expo_active": True, "ln2_mode": False},
        "core_perf_scores": [[3, 2], [5, 1], [0, 3]],
    },
    "guard_tripped": False,
    "notes": [],
}


@pytest.fixture
def app():
    return qt.QApplication.instance() or qt.QApplication([])


# --- the root command ---------------------------------------------------------


class TestRootCommand:
    def _runs(self, monkeypatch):
        ran = []
        monkeypatch.setattr(h, "find_tool", lambda name, root: f"/usr/bin/{name}")

        def run(argv, **kw):
            ran.append((argv, kw))
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(h.subprocess, "run", run)
        return ran

    def test_it_runs_one_fixed_reading_and_passes_nothing_on(self, tmp_path, monkeypatch):
        (tmp_path / "run").mkdir()
        ran = self._runs(monkeypatch)
        monkeypatch.setattr(h, "read_stdin", MagicMock(side_effect=AssertionError("stdin read")))
        assert h.dispatch("extreme", "zensmu-status", [], tmp_path) == 0
        ((argv, kw),) = ran
        assert argv == ["/usr/bin/zensmu", "status", "--json"]
        assert kw["stdin"] is subprocess.DEVNULL and not kw.get("shell") and kw["timeout"]

    @pytest.mark.parametrize("extra", [["--dry-run"], ["--sysfs-path", "/tmp/x"], ["--state-dir=/tmp/x"], [""]])
    def test_any_argument_is_refused(self, extra, tmp_path, monkeypatch):
        ran = self._runs(monkeypatch)
        with pytest.raises(h.HelperError):
            h.dispatch("extreme", "zensmu-status", extra, tmp_path)
        assert not ran

    @pytest.mark.parametrize("role", ["hw", "admin"])
    def test_only_the_program_that_asks_every_time_has_it(self, role, tmp_path, monkeypatch):
        ran = self._runs(monkeypatch)
        with pytest.raises(h.HelperError):
            h.dispatch(role, "zensmu-status", [], tmp_path)
        assert not ran

    def test_an_untrusted_zensmu_is_never_run(self, tmp_path, monkeypatch):
        (tmp_path / "usr/bin").mkdir(parents=True)
        (tmp_path / "usr/bin/zensmu").write_text("#!/bin/sh\n")
        (tmp_path / "usr/bin/zensmu").chmod(0o777)
        monkeypatch.setattr(h.subprocess, "run", MagicMock(side_effect=AssertionError("ran")))
        with pytest.raises(h.HelperError):
            h.dispatch("extreme", "zensmu-status", [], tmp_path)

    def test_it_is_no_write_the_group_could_send(self):
        with pytest.raises(h.HelperError):
            h.validate_zensmu_args(["status", "--json"], extreme=True)

    def test_the_password_is_asked_each_time_and_the_prompt_names_the_reading(self):
        action = h.POLKIT_POLICY_TEXT.split(f'<action id="{h.ACTION_EXTREME}">')[1].split("</action>")[0]
        assert "auth_admin<" in action and "keep" not in action and "read all CPU figures" in action
        assert h.ACTION_EXTREME not in h.polkit_rules_text()


# --- the reading as the app runs it --------------------------------------------


class TestReadAll:
    def _read(self, monkeypatch, code=0, out="", err="", exc=None, uid=1000):
        ran = []

        def run(argv, **kw):
            ran.append((argv, kw))
            if exc:
                raise exc
            return SimpleNamespace(returncode=code, stdout=out, stderr=err)

        monkeypatch.setattr(zs.subprocess, "run", run)
        monkeypatch.setattr(zs.os, "geteuid", lambda: uid)
        monkeypatch.setattr(zs.power_writes, "mark", MagicMock(side_effect=AssertionError("counted as a write")))
        return ZenSmu("/usr/bin/zensmu").read_all(), ran

    def test_through_the_helper_with_time_to_type(self, monkeypatch):
        (outcome, data), ran = self._read(monkeypatch, out=json.dumps(STATUS))
        assert outcome == zs.READ_DONE and data == STATUS
        assert ran[0][0] == ["pkexec", access.EXTREME_PATH, "zensmu-status"]
        assert ran[0][1]["timeout"] > zs.PROMPT_GRACE_S and "input" not in ran[0][1]

    def test_as_root_directly(self, monkeypatch):
        (outcome, _), ran = self._read(monkeypatch, out=json.dumps(STATUS), uid=0)
        assert outcome == zs.READ_DONE and ran[0][0] == ["/usr/bin/zensmu", "status", "--json"]

    @pytest.mark.parametrize(
        ("kw", "outcome", "says"),
        [
            ({"code": 126}, zs.READ_CANCELLED, ""),
            ({"code": 127, "err": "Error executing command as another user: Not authorized"}, zs.READ_CANCELLED, ""),
            ({"exc": subprocess.TimeoutExpired("pkexec", 1)}, zs.READ_TIMED_OUT, ""),
            (
                {"code": 1, "err": "zenwatt-helper: command not allowed for extreme: zensmu-status"},
                zs.READ_OLD_HELPER,
                "",
            ),
            ({"exc": FileNotFoundError("pkexec")}, zs.READ_FAILED, "pkexec"),
            ({"code": 1, "err": "zenwatt-helper: zensmu not found"}, zs.READ_FAILED, "zensmu not found"),
            ({"code": 1, "out": '{"ok": false, "error": "no driver"}'}, zs.READ_FAILED, "no driver"),
            ({"code": 0, "out": "not json"}, zs.READ_FAILED, "could not be understood"),
            ({"code": 0, "out": "[1]"}, zs.READ_FAILED, "could not be understood"),
            ({"code": 3}, zs.READ_FAILED, "exit code 3"),
        ],
    )
    def test_each_way_it_can_end(self, monkeypatch, kw, outcome, says):
        (got, why), _ = self._read(monkeypatch, **kw)
        assert got == outcome and says in why


# --- the state model ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "step"),
    [
        ({}, None),
        ({"available": False}, cf.Step.ABSENT),
        ({"checking": True, "caps": frozenset()}, cf.Step.CHECKING),
        ({"caps": frozenset()}, cf.Step.UNSUPPORTED),
        ({"caps": frozenset(), "known_cpu": False}, cf.Step.NO_ANSWER),
        ({"access": replace(ACCESS, helper_installed=False)}, cf.Step.NO_ACCESS),
        ({"access": replace(ACCESS, installed_version=8)}, cf.Step.OLD_HELPER),
        ({"access": replace(ACCESS, installed_version=None)}, cf.Step.OLD_HELPER),
        # Another copy that has the command works, and so does a login from before the group.
        ({"access": replace(ACCESS, helper_current=False, installed_version=h.HELPER_VERSION + 1)}, None),
        ({"access": replace(ACCESS, process_in_group=False)}, None),
        ({"access": replace(ACCESS, is_root=True, helper_installed=False)}, None),
    ],
)
def test_what_stops_a_reading(change, step):
    base = {"available": True, "checking": False, "caps": CAPS, "known_cpu": True, "access": ACCESS}
    assert cf.blocked(**{**base, **change}) is step


def test_this_helper_has_the_command():
    assert h.HELPER_VERSION >= cf.HELPER_WITH_READ


def test_every_step_has_its_own_status_and_a_reason_when_off():
    views = {step: cf.view(step, "10:00", "why") for step in cf.Step}
    assert len({v.status for v in views.values()}) == len(cf.Step)
    off = {s for s, v in views.items() if not v.enabled}
    assert off == {cf.Step.ABSENT, cf.Step.CHECKING, cf.Step.NO_ANSWER, cf.Step.UNSUPPORTED, cf.Step.READING}
    assert all(v.tip and v.tip != cf.view(cf.Step.READY).tip for s, v in views.items() if s in off)
    assert {s for s, v in views.items() if v.action == cf.SETUP} == {cf.Step.NO_ACCESS, cf.Step.OLD_HELPER}
    assert "why" in views[cf.Step.FAILED].status and "10:00" in views[cf.Step.DONE].status


# --- the page -------------------------------------------------------------------


class _Now:
    """threading.Thread that runs at once, or only when told."""

    held: list = []
    hold = False

    def __init__(self, target, daemon=True):
        self._target = target

    def start(self):
        if _Now.hold:
            _Now.held.append(self._target)
        else:
            self._target()


@pytest.fixture
def page(app, monkeypatch):
    monkeypatch.setattr(box.threading, "Thread", _Now)
    _Now.hold, _Now.held = False, []
    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    zen.read_all.return_value = (zs.READ_DONE, STATUS)
    now = SimpleNamespace(zen=zen, access=ACCESS)
    monkeypatch.setattr(box.access, "detect", lambda: now.access)
    now.box = box.CpuFiguresBox(zen)
    now.box.set_cpu(CAPS, True, False)
    return now


def _texts(b):
    return [lab.text() for lab in b.findChildren(qt.QLabel)]


def test_a_reading_fills_the_page_and_says_when(page):
    b, got = page.box, []
    b.read.connect(got.append)
    assert b.button.text() == "Read all" and b.button.isEnabled() and b.status.text() == "Not read yet."
    b.button.click()
    assert b.step is cf.Step.DONE and b.status.text().startswith("Read at ")
    assert "101.3 / 162 W" in _texts(b) and "-25" in _texts(b) and "5750 MHz" in _texts(b)
    assert got[0].ppt_w == 162 and got[0].scalar == 1 and got[0].fused["edc_a"] == 180
    b.settings_changed()
    assert "changed on this page since" in b.status.text()
    b.button.click()  # read again: the old figures are replaced, not added to
    assert "since then" not in b.status.text()
    b.settings_changed()
    page.zen.read_all.return_value = (zs.READ_CANCELLED, "")
    b.button.click()
    assert "The figures below are from" in b.status.text() and "101.3 / 162 W" in _texts(b)


def test_all_text_on_it_can_be_selected(page):
    page.box.button.click()
    labels = page.box.findChildren(qt.QLabel)
    assert len(labels) > 40
    assert all(lab.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse for lab in labels)


def test_one_reading_at_a_time(page):
    _Now.hold = True
    page.box.button.click()
    assert page.box.step is cf.Step.READING and not page.box.button.isEnabled()
    page.box.refresh()  # the page is shown again meanwhile
    page.box.button.click()
    assert page.box.step is cf.Step.READING and len(_Now.held) == 1
    page.box.settings_changed()
    _Now.held[0]()
    assert page.box.step is cf.Step.DONE and "since then" in page.box.status.text()


@pytest.mark.parametrize(
    ("answer", "step", "says"),
    [
        ((zs.READ_CANCELLED, ""), cf.Step.CANCELLED, "cancelled or refused"),
        ((zs.READ_TIMED_OUT, ""), cf.Step.TIMED_OUT, "not given in time"),
        ((zs.READ_FAILED, "no driver"), cf.Step.FAILED, "could not be read: no driver."),
    ],
)
def test_after_a_reading_that_gave_nothing_it_can_be_tried_again(page, answer, step, says):
    page.zen.read_all.return_value = answer
    page.box.button.click()
    assert page.box.step is step and says in page.box.status.text() and page.box.button.isEnabled()
    page.zen.read_all.return_value = (zs.READ_DONE, STATUS)
    page.box.button.click()
    assert page.box.step is cf.Step.DONE


@pytest.mark.parametrize(
    ("state", "label"),
    [
        (replace(ACCESS, helper_installed=False), "Set up access"),
        (replace(ACCESS, installed_version=8), "Update access"),
    ],
)
def test_without_a_helper_that_can_read_the_button_opens_hardware_access(page, monkeypatch, state, label):
    page.access = state
    page.box.refresh()
    opened = []

    def dialog(parent, reason):
        opened.append(reason)
        page.access = ACCESS  # set up in that window

    monkeypatch.setattr(box.access_dialog, "open_dialog", dialog)
    assert page.box.button.text() == label
    page.box.button.click()
    assert opened == ["read all CPU figures"] and not page.zen.read_all.called
    assert page.box.step is cf.Step.READY and page.box.button.text() == "Read all"


def test_a_helper_that_refuses_after_all_counts_as_old(page):
    page.zen.read_all.return_value = (zs.READ_OLD_HELPER, "")
    page.box.button.click()
    assert page.box.step is cf.Step.OLD_HELPER and page.box.button.text() == "Update access"


def test_a_click_never_asks_for_a_password_that_cannot_help(page):
    page.zen.available.return_value = False  # removed since the page was drawn
    page.box.button.click()
    assert page.box.step is cf.Step.ABSENT and not page.zen.read_all.called


# --- the figures -----------------------------------------------------------------


def _by_title(data):
    return {s.title: s for s in cf.figures(data).sections}


def test_figures_are_grouped_by_what_they_describe():
    got = _by_title(STATUS)
    assert dict(got["Limits (now / limit)"].rows) == {
        "PPT": "101.3 / 162 W",
        "TDC": "50.0 / 120 A",
        "EDC": "? / 180 A",
        "Tctl": "70.5 / 95 C",
    }
    assert dict(got["Boost"].rows)["Fastest cores first"] == "5, 3, 0"
    assert dict(got["Factory limits"].rows)["Slow PPT"] == cf.MISSING
    cores = got["Curve Optimizer"].rows
    assert cores[0] == ("Core 0", "-10") and cores[15] == ("Core 15", "-25") and cores[16] == ("iGPU", cf.MISSING)
    assert got["Curve Shaper"].table[2][0] == ("0", "-5", "5")
    assert dict(got["ZenSMU at boot"].rows)["Crash guard"] == "clear"


def test_what_zensmu_could_not_read_says_so():
    parts = {"telemetry": None, "telemetry_error": "no table", "co": None, "co_error": "requires root"}
    got = _by_title({**STATUS, **parts, "curve_shaper": None, "pbo": None, "pbo_error": "SMU rejected."})
    assert got["Limits (now / limit)"].note == "Not available: no table"
    assert got["Curve Optimizer"].note == "Not available: requires root"
    assert got["Curve Shaper"].note == "Not available"
    assert got["Boost"].note == got["Factory limits"].note == "Not available: SMU rejected"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"telemetry": [], "co": "x", "pbo": 3, "curve_shaper": [1], "guard_tripped": "no"},
        {
            "telemetry": {"ppt_limit_w": "162", "ccd_temps_c": [1], "tctl_value_c": float("nan"), "fclk_mhz": True},
            "co": {"cores": [None, {"core_index": "0"}, {"core_index": 1, "margin": None}], "igpu": "x"},
            "pbo": {"fused": 1, "flags": [], "scalar": "1", "core_perf_scores": [[1], ["a", 2], None]},
            "curve_shaper": {"min": 1, "low": {"low": "x"}},
        },
    ],
)
def test_a_strange_answer_shows_nothing_it_did_not_say(app, data):
    sections = cf.figures(data).sections
    assert len(sections) == 9
    for sec in sections:
        box._section(sec)
        values = [v for _, v in sec.rows] + [v for line in (sec.table or ((), (), ()))[2] for v in line]
        assert set(values) <= {cf.MISSING}


# --- the rest of the tab ----------------------------------------------------------


def test_the_reading_fills_the_profile_editor_but_records_nothing(app, monkeypatch):
    from corecycler.gui import zensmu_tab as zt

    monkeypatch.setattr(zt.threading, "Thread", MagicMock())
    record = MagicMock(side_effect=AssertionError("recorded"))
    monkeypatch.setattr(zt.board_defaults, "record_if_clean", record)
    zen = MagicMock(spec=ZenSmu)
    zen.available.return_value = True
    tab = zt.ZenSmuTab(zen, capabilities=CAPS, igpu_clock=MagicMock(), igpu_boot=MagicMock())
    tab._last_reading = zs.PowerReading(stapm_w=1)
    tab._figures._on_ended(zs.READ_DONE, STATUS)
    now = tab._workload_panel._now
    assert now["ppt"].text() == "now 162 W" and now["fmax"].text() == "now 5750 MHz"
    assert now["scalar"].text() == "now 1x"
    assert tab._last_pbo is None and not zen.run_write.called
    # A later refresh that cannot read them no longer calls them "now".
    tab._igpu_boot.status.return_value = zt.BootStatus(False, None, 5)
    tab._on_slow({"pbo": None})
    assert now["ppt"].text() == "now ?"
    tab.deleteLater()
