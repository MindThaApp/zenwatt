"""The iGPU Tuning tab: caution gating, start/resume, resume-from and restore (all hardware faked)."""

from __future__ import annotations

import sys as _sys
import threading

import pytest

if not hasattr(_sys.modules.get("PySide6", None), "__path__"):
    pytest.skip("GUI tests require real PySide6", allow_module_level=True)

from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from corecycler import service as svc
from corecycler.engine.backends import gpu_load as gl
from corecycler.gui import igpu_tab as it
from corecycler.tuner import igpu_tuner as igt
from tests import sample_profiles
from tests.test_igpu_tuning import Monitor, Zen


@pytest.fixture(autouse=True, scope="module")
def _qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    import corecycler.config.paths as paths

    monkeypatch.setattr(paths, "user_home", lambda: tmp_path / "home")
    monkeypatch.setattr(igt, "LOAD_EXIT_GRACE_S", 0.0)
    monkeypatch.setattr(igt, "_read_cap", lambda: None)  # never the real sysfs
    monkeypatch.setattr(it.tt, "_read_current_limits", lambda: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warnings.append(a[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    warnings.clear()


warnings: list[str] = []


class QuickLoad:
    """Ends at once with no error: the slot then passes."""

    def __init__(self):
        self.done = threading.Event()

    def start(self):
        self.done.set()

    def stop(self, wait=True):
        pass

    def result(self):
        return gl.LoadResult(1.0, None, 1)


def _tab(zen=None, *, confirm=True, problems=(), answers=True, service=False):
    zen = zen or Zen()
    calls = {"confirm": 0}

    def confirm_fn(_w):
        calls["confirm"] += 1
        return confirm

    tab = it.IgpuTab(
        zen=zen,
        preflight=lambda cfg, zen=None: list(problems),
        factories=lambda cfg: (lambda mixed: QuickLoad(), Monitor),
        confirm=confirm_fn,
        ask=lambda _t, _q: answers,
        use_service=lambda: service,
        tuner_kw={
            "sleep": lambda _s: None,
            "scan": lambda _s, after=None: None,
            "mark": lambda: 1.0,
            "boot_id": lambda: "b",
            "read_cap": lambda: None,
            "set_cap": lambda mhz: (True, "ok"),
            "reset_cap": lambda: (True, "ok"),
            "card_max": lambda: 2900,
        },
    )
    return tab, zen, calls


def _wait(tab):
    if tab._worker is not None:
        assert tab._worker.wait(10_000)
    QApplication.processEvents()
    if tab._worker is not None:  # the queued finished signal not delivered yet
        tab._on_finished()


def test_caution_dialog_needs_i_understand():
    d = it.CautionDialog()
    assert not d.start_btn.isEnabled()
    d.understand.setChecked(True)
    assert d.start_btn.isEnabled()
    d.understand.setChecked(False)
    assert not d.start_btn.isEnabled()
    text = it.CAUTION_TEXT
    for words in ("freezes the graphics chip", "-17", "-15", "steps of 2", "-5 to -10", "Save your work"):
        assert words in text
    assert "Continue automatically after a crash" in text


def test_start_without_confirming_does_nothing():
    tab, zen, calls = _tab(confirm=False)
    tab.start()
    assert calls["confirm"] == 1 and igt.load_state() is None and zen.values == []
    lock = svc.acquire_tuner_lock()
    assert lock is not None  # the tab took no lock
    lock.unlock()


def test_problems_stop_start_before_the_caution():
    tab, zen, calls = _tab(problems=["no GPU load tool found (install vkmark or glmark2)"])
    tab.start()
    assert calls["confirm"] == 0 and "vkmark" in warnings[0] and zen.values == []


def test_start_runs_the_search_in_a_worker_and_ends_at_zero():
    tab, zen, _ = _tab()
    tab.floor_spin.setValue(-4)
    tab.soak_spin.setValue(0.5)
    tab.confirm_spin.setValue(1)
    tab.start()
    _wait(tab)
    st = igt.load_state()
    assert st.status == igt.COMPLETED and st.result_value == -4
    assert zen.values[-1] == 0
    tab.refresh()
    assert tab.apply_btn.isEnabled() and not tab.resume_btn.isEnabled()
    assert "Proven: -4 (confirmed)" in tab.summary_label.text()
    lock = svc.acquire_tuner_lock()
    assert lock is not None  # released when the worker finished
    lock.unlock()


def test_start_is_refused_while_another_tuner_holds_the_lock():
    lock = svc.acquire_tuner_lock()
    try:
        tab, zen, _ = _tab()
        tab.start()
        assert tab._worker is None and zen.values == []
    finally:
        lock.unlock()


def _paused_session(value=-8):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.status, st.phase, st.next_value, st.fail_bound = igt.PAUSED, igt.CONFIRM, value, value - 2
    st.tests = [
        {"value": value, "kind": igt.SOAK, "verdict": igt.PASS},
        {"value": value - 2, "kind": igt.SOAK, "verdict": igt.FAIL, "reason": "ring timeout"},
    ]
    igt.save_state(st)


def test_status_shows_proven_failed_and_next():
    _paused_session()
    tab, _, _ = _tab()
    text = tab.summary_label.text()
    assert "Proven: -8" in text and "Failed: -10" in text and "Next: confirm -8" in text
    assert tab.resume_btn.isEnabled() and tab.restore_btn.isEnabled() and not tab.apply_btn.isEnabled()
    assert not tab.pause_btn.isEnabled()


def test_resume_testing_completes_the_confirm():
    _paused_session()
    tab, zen, _ = _tab()
    tab.resume()
    _wait(tab)
    st = igt.load_state()
    assert st.status == igt.COMPLETED and st.result_value == -8 and zen.values[-1] == 0


def test_resume_from_edit():
    _paused_session()
    tab, _, _ = _tab()
    tab.resume_from_spin.setValue(-12)
    tab.set_resume_from()
    st = igt.load_state()
    assert st.next_value == -12 and st.phase == igt.CONFIRM
    assert "untested" in tab.log_view.toPlainText()


def test_restore_last_known_good_asks_and_writes_the_proven_value():
    _paused_session()
    tab, zen, _ = _tab(answers=False)
    tab.restore_good()
    assert zen.values == []
    tab._ask = lambda _t, _q: True
    tab.restore_good()
    assert zen.values == [-8]
    assert "Restore last known good" in igt.load_state().log[-1]


def test_manual_igpu_co_refuses_while_tuning_and_applies_otherwise(monkeypatch):
    tab, zen, _ = _tab()
    monkeypatch.setattr(it.QMessageBox, "warning", lambda *a, **k: None)
    monkeypatch.setattr(it.IgpuTab, "is_running", property(lambda self: True))
    assert tab.apply_manual(-5) is False
    assert zen.values == []
    monkeypatch.setattr(it.IgpuTab, "is_running", property(lambda self: False))
    assert tab.apply_manual(-5) is True
    assert zen.values == [-5] and tab.last_igpu_co == -5


def test_another_helper_version_offers_the_way_out(monkeypatch):
    from corecycler import service_install

    offered = []
    too_old = (False, service_install.HELPER_TOO_OLD)
    monkeypatch.setattr(service_install.TunerService, "start", lambda self, spec=None: too_old)
    monkeypatch.setattr(service_install, "current_spec", lambda: None)
    monkeypatch.setattr(it.access_dialog, "offer_update", lambda parent, title, text, reason: offered.append(text))
    tab, _, _ = _tab(service=True)
    tab.start()
    assert len(offered) == 1 and service_install.HELPER_TOO_OLD in offered[0]
    assert svc.take_request() is None


def test_start_hands_over_to_the_service(monkeypatch):
    from corecycler import service_install

    started = []
    monkeypatch.setattr(service_install.TunerService, "start", lambda self, spec=None: started.append(1) or (True, ""))
    monkeypatch.setattr(service_install, "current_spec", lambda: None)
    tab, zen, _ = _tab(service=True)
    tab.start()
    req = svc.take_request()
    assert started and req["action"] == svc.IGPU_START and zen.values == []


def test_buttons_explain_themselves_in_tooltips():
    tab, _, _ = _tab()
    for b in tab.findChildren(QPushButton):
        assert b.toolTip(), b.text()


def test_a_leftover_value_of_this_boot_is_set_back_to_zero_at_start():
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": igt.boot_id()}
    igt.save_state(st)
    tab, zen, _ = _tab()
    assert zen.values == [0] and "set back to 0" in tab.log_view.toPlainText()
    assert igt.load_state().inflight is not None  # still counted as failed on resume


@pytest.mark.parametrize("at_zero", [True, False])
def test_only_a_run_that_could_not_reset_the_igpu_is_reset_at_start(at_zero):
    from corecycler.tuner.session_limits import POWER, LimitsBefore

    LimitsBefore("igpu").remember(POWER)
    LimitsBefore("igpu").igpu_left(at_zero)
    tab, zen, _ = _tab()
    assert zen.values == ([] if at_zero else [0])  # an applied result is the user's own
    assert ("it is at 0 now" in tab.log_view.toPlainText()) is not at_zero


@pytest.mark.parametrize("this_boot", [True, False])
def test_a_run_that_left_the_igpu_off_zero_is_reset_at_start_once(this_boot):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.status, st.not_at_zero = igt.PAUSED, igt.boot_id() if this_boot else "an-earlier-boot"
    igt.save_state(st)
    tab, zen, _ = _tab()
    assert zen.values == ([0] if this_boot else [])
    assert ("it is at 0 now" in tab.log_view.toPlainText()) is this_boot
    if this_boot:
        assert igt.load_state().not_at_zero == ""
        assert _tab()[1].values == []


def test_a_value_set_on_purpose_is_not_reset_at_the_next_start(monkeypatch):
    tab, _, _ = _tab()
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.status, st.not_at_zero = igt.PAUSED, igt.boot_id()
    igt.save_state(st)
    monkeypatch.setattr(tab, "_ask", lambda *_a: True)
    monkeypatch.setattr("corecycler.gui.igpu_tab.access_dialog.ensure_access", lambda *_a: True)
    assert tab.apply_manual(-5)
    assert _tab()[1].values == []


@pytest.mark.parametrize("left", ["crash", "limits"])
def test_a_value_of_the_users_own_is_not_reset_whatever_the_run_left(monkeypatch, left):
    from corecycler.tuner.session_limits import POWER, LimitsBefore

    tab, _, _ = _tab()
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    if left == "crash":
        st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": igt.boot_id()}
        igt.save_state(st)
    else:
        LimitsBefore("igpu").remember(POWER)
        LimitsBefore("igpu").igpu_left(False)
    monkeypatch.setattr(tab, "_ask", lambda *_a: True)
    monkeypatch.setattr("corecycler.gui.igpu_tab.access_dialog.ensure_access", lambda *_a: True)
    assert tab.apply_manual(-5)
    assert _tab()[1].values == []
    if left == "crash":
        assert igt.load_state().inflight["value"] == -12  # still counted as failed on Resume
    else:
        assert LimitsBefore("igpu").load()["igpu_at_zero"] is None  # and the limits stay


@pytest.mark.parametrize("left", ["zero failed", "crash"])
def test_a_new_session_that_never_runs_does_not_forget_what_was_left(left):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    if left == "crash":
        st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": igt.boot_id()}
    else:
        st.not_at_zero = igt.boot_id()
    igt.save_state(st)
    igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    assert _tab()[1].values == [0]


def test_a_run_that_ends_while_the_start_waits_is_not_overwritten(monkeypatch):
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": igt.boot_id()}
    st.clock_before = {"mhz": None, "boot_id": igt.boot_id()}
    igt.save_state(st)
    from corecycler import service as svc

    real = svc.acquire_tuner_lock

    def ends_meanwhile(*a, **k):
        st.status, st.inflight, st.clock_before, st.result_value = igt.COMPLETED, None, None, -8
        igt.save_state(st)
        return real(*a, **k)

    monkeypatch.setattr(svc, "acquire_tuner_lock", ends_meanwhile)
    _, zen, _ = _tab()
    now = igt.load_state()
    assert now.status == igt.COMPLETED and now.inflight is None and zen.values == []


def test_applying_a_profile_counts_as_the_users_own_value():
    from corecycler.profiles import workload as wl

    class Device:
        def __getattr__(self, _name):
            return lambda *_a, **_k: None

        def available(self):
            return True

        def capabilities(self):
            return frozenset({"igpu_co", "co"})

        def run_write(self, _args, **_kw):
            return True, "Done"

    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.not_at_zero = igt.boot_id()
    igt.save_state(st)
    prof = wl.WorkloadProfile(name="p", gpu_result=None, cpu_result=None, igpu_set=False, co_igpu=-5)
    kw = {"preview": False, "allow_unproven": True, "current": wl.CurrentState(), "card_max_mhz": 2900}
    assert wl.apply(prof, Device(), Device(), [], is_tuning=lambda: False, **kw).ok
    assert igt.load_state().not_at_zero == ""


def test_panic_puts_the_igpu_at_zero_so_nothing_is_left():
    from corecycler import panic

    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.not_at_zero = igt.boot_id()
    igt.save_state(st)
    zen = type("Z", (), {"available": lambda _s: True, "run_write": lambda _s, _a: (True, "Done")})()
    assert panic._reset_co(zen, None)[0]
    assert igt.load_state().not_at_zero == ""


def test_a_leftover_from_an_earlier_boot_needs_nothing():
    st = igt.new_session(igt.IgpuTuneConfig(), read_cap=lambda: None)
    st.inflight = {"value": -12, "kind": igt.SOAK, "started": 1.0, "boot_id": "an-earlier-boot"}
    igt.save_state(st)
    _, zen, _ = _tab()
    assert zen.values == []


# --- advanced: below -15 ---------------------------------------------------------


def test_below_floor_is_off_by_default():
    tab, _, _ = _tab()
    assert not tab.allow_below_check.isChecked()
    assert tab.floor_spin.minimum() == igt.HARD_FLOOR
    assert tab.config().allow_below_hard_floor is False


def test_ticking_below_floor_asks_and_widens_every_box():
    tab, _, _ = _tab(answers=True)
    tab.allow_below_check.setChecked(True)
    for spin in (tab.start_spin, tab.floor_spin, tab.manual_spin, tab.resume_from_spin):
        assert spin.minimum() == igt.ABSOLUTE_FLOOR
    tab.floor_spin.setValue(-25)
    cfg = tab.config()
    assert cfg.allow_below_hard_floor is True and cfg.floor == -25
    assert cfg.validate() == []


def test_declining_the_question_leaves_it_off():
    tab, _, _ = _tab(answers=False)
    tab.allow_below_check.setChecked(True)
    assert not tab.allow_below_check.isChecked()
    assert tab.floor_spin.minimum() == igt.HARD_FLOOR


def test_unticking_brings_values_back_inside_minus_15():
    tab, _, _ = _tab(answers=True)
    tab.allow_below_check.setChecked(True)
    tab.floor_spin.setValue(-25)
    tab.allow_below_check.setChecked(False)
    assert tab.floor_spin.value() == igt.HARD_FLOOR
    assert tab.config().validate() == []


def test_caution_text_names_no_single_machine():
    assert "this PC" not in it.CAUTION_TEXT
    assert "this machine" not in it._IGPU_WARNING


def _problems(**over):
    out = {gl.AUTO: "", gl.VKMARK: "", gl.GLMARK2: gl.NOT_INSTALLED, gl.LLAMA: gl.NOT_INSTALLED}
    out.update(over)
    return out


def _select(tab, key):
    tab.load_combo.setCurrentIndex(tab.load_combo.findData(key))


class TestLoadChoices:
    def test_each_choice_that_cannot_run_is_marked_with_its_reason(self):
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: _problems(**{gl.LLAMA: gl.NEEDS_MODEL})
        tab._refresh_load_choices()
        combo = tab.load_combo
        texts = [combo.itemText(i) for i in range(combo.count())]
        assert texts[1] == "vkmark (Vulkan)"
        assert texts[2] == "glmark2 (OpenGL) (not installed)"
        assert texts[3] == "llama-bench (AI-like load) (needs a model file)"
        tip = combo.itemData(2, it.Qt.ItemDataRole.ToolTipRole)
        assert "Not installed" in tip and "glmark2-x11" in tip
        assert "Browse" in combo.itemData(3, it.Qt.ItemDataRole.ToolTipRole)

    def test_nothing_installed_marks_automatic_and_offers_vkmark(self):
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: _problems(**{gl.AUTO: gl.NOT_INSTALLED, gl.VKMARK: gl.NOT_INSTALLED})
        tab._refresh_load_choices()
        assert "no tool installed" in tab.load_combo.itemText(0)
        assert not tab.install_btn.isHidden() and "vkmark" in tab.install_btn.toolTip()

    def test_a_load_that_would_open_a_window_is_named_and_glmark2_offered(self):
        tab, _, _ = _tab()
        no = {gl.AUTO: gl.NEEDS_HEADLESS, gl.VKMARK: gl.NEEDS_HEADLESS, gl.GLMARK2: gl.NOT_INSTALLED}
        tab._tool_problems = lambda _m: _problems(**no)
        tab._refresh_load_choices()
        assert "no tool installed" not in tab.load_combo.itemText(0)
        assert "window" in tab.load_combo.itemData(0, it.Qt.ItemDataRole.ToolTipRole)
        assert not tab.install_btn.isHidden() and "glmark2" in tab.install_btn.toolTip()

    def test_the_reasons_are_looked_at_again_when_the_page_opens(self):
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: _problems(**{gl.LLAMA: gl.NEEDS_MEMORY})
        tab._refresh_load_choices()
        assert "free memory" in tab.load_combo.itemText(3)
        tab._tool_problems = lambda _m: _problems()
        tab.show()
        tab.hide()
        assert "free memory" not in tab.load_combo.itemText(3)

    def test_install_shows_only_while_the_selected_tool_is_missing(self):
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: _problems(**{gl.LLAMA: gl.NEEDS_VULKAN})
        tab._refresh_load_choices()
        assert tab.install_btn.isHidden()  # automatic: vkmark is there
        _select(tab, gl.GLMARK2)
        assert not tab.install_btn.isHidden() and "glmark2-x11" in tab.install_btn.toolTip()
        _select(tab, gl.LLAMA)
        assert not tab.install_btn.isHidden() and "libggml0-backend-vulkan" in tab.install_btn.toolTip()
        _select(tab, gl.VKMARK)
        assert tab.install_btn.isHidden()

    def test_a_missing_model_is_not_an_install(self):
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: _problems(**{gl.LLAMA: gl.NEEDS_MODEL})
        tab._refresh_load_choices()
        _select(tab, gl.LLAMA)
        assert tab.install_btn.isHidden()

    @pytest.mark.parametrize(
        ("key", "packages"),
        [
            (gl.VKMARK, ["vkmark"]),
            (gl.GLMARK2, ["glmark2-x11"]),
            (gl.LLAMA, ["llama.cpp-tools", "libggml0-backend-vulkan"]),
        ],
    )
    def test_install_asks_then_runs_apt_for_the_selected_tool(self, monkeypatch, key, packages):
        monkeypatch.setattr(it.shutil, "which", lambda n: "/usr/bin/apt-get" if n == "apt-get" else None)
        calls, state = [], {"installed": False}
        tab, _, _ = _tab()
        tab._tool_problems = lambda _m: (
            _problems(**{key: ""}) if state["installed"] else _problems(**{key: gl.NOT_INSTALLED})
        )
        tab._refresh_load_choices()
        _select(tab, key)

        def run(argv):
            calls.append(argv)
            state["installed"] = True
            return True, ""

        tab._install_run = run
        tab._install_gpu_tool(wait=True)
        QApplication.processEvents()
        assert calls and calls[0][-len(packages) :] == packages and "install" in calls[0]
        assert tab.install_btn.isHidden()  # refreshed after the install
        assert "(not installed)" not in tab.load_combo.currentText()

    def test_install_declined_runs_nothing(self):
        calls = []
        tab, _, _ = _tab(answers=False)
        tab._tool_problems = lambda _m: _problems(**{gl.VKMARK: gl.NOT_INSTALLED, gl.AUTO: gl.NOT_INSTALLED})
        tab._refresh_load_choices()
        tab._install_run = lambda argv: (calls.append(argv), (True, ""))[1]
        tab._install_gpu_tool(wait=True)
        assert calls == []

    def test_real_tool_check_uses_find_tools_rules(self, monkeypatch):
        seen = []
        monkeypatch.setattr(it.gl, "tool_problems", lambda **kw: seen.append(kw) or _problems())
        tab, _, _ = _tab()
        tab.model_edit.setText("/m/x.gguf")
        tab._refresh_load_choices()
        assert seen[-1] == {"llama_model": "/m/x.gguf"}


class TestLlamaModel:
    def test_browse_fills_the_model_path(self):
        tab, _, _ = _tab()
        tab._pick_file = lambda: "/models/a.gguf"
        tab.browse_model()
        assert tab.model_edit.text() == "/models/a.gguf"
        tab._pick_file = lambda: ""  # cancelled
        tab.browse_model()
        assert tab.model_edit.text() == "/models/a.gguf"

    def test_download_asks_naming_file_source_and_size_then_fills_the_path(self, tmp_path):
        from corecycler.engine.backends import llama_model as lm

        asked, got = [], []
        tab, _, _ = _tab()
        tab._ask = lambda title, text: asked.append(text) or True

        def fake(dest, progress=None):
            got.append(dest)
            progress(lm.SIZE // 2, lm.SIZE)
            return True, f"Downloaded {dest}"

        tab._download = fake
        tab.download_model(wait=True)
        QApplication.processEvents()
        dest = tmp_path / "home" / "models" / lm.NAME
        assert got == [dest]
        assert lm.NAME in asked[0] and "huggingface.co" in asked[0] and "1,117,320,736 bytes" in asked[0]
        assert tab.model_edit.text() == str(dest)
        assert tab.download_btn.text() == "Download model" and tab.download_btn.isEnabled()

    def test_download_declined_fetches_nothing(self):
        got = []
        tab, _, _ = _tab(answers=False)
        tab._download = lambda dest, progress=None: got.append(dest) or (True, "")
        tab.download_model(wait=True)
        assert got == [] and tab.model_edit.text() == ""

    def test_an_existing_valid_model_is_selected_without_a_download(self, tmp_path, monkeypatch):
        from corecycler.engine.backends import llama_model as lm

        dest = tmp_path / "home" / "models" / lm.NAME
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"GGUF" + b"\0" * 12)
        monkeypatch.setattr(lm, "SIZE", 16)
        got = []
        tab, _, _ = _tab()
        tab._download = lambda dest, progress=None: got.append(dest) or (True, "")
        tab.download_model(wait=True)
        assert got == [] and tab.model_edit.text() == str(dest)

    def test_a_failed_download_says_so_and_keeps_the_path(self):
        tab, _, _ = _tab()
        tab._download = lambda dest, progress=None: (False, "Download failed: timed out")
        tab.download_model(wait=True)
        QApplication.processEvents()
        assert tab.model_edit.text() == "" and any("timed out" in w for w in warnings)
        assert tab.download_btn.isEnabled()


class TestSessionBox:
    def _state(self, cap=2400, card=2900, limits=(40, 45, 50)):
        from corecycler.profiles.workload import CurrentState

        return CurrentState(fmax_mhz=5100.0, igpu_max_mhz=cap, limits=limits), card

    def test_boxes_fill_in_the_values_in_force(self, monkeypatch):
        tab, _, _ = _tab()
        monkeypatch.setattr(it.tt, "_read_current_limits", lambda: self._state())
        tab._refresh_session_current()
        assert tab.session_clock_spin.value() == 2400
        assert [s.value() for s in tab.session_power_spins] == [40, 45, 50]

    def test_automatic_clock_is_not_turned_into_a_cap(self, monkeypatch):
        tab, _, _ = _tab()
        monkeypatch.setattr(it.tt, "_read_current_limits", lambda: self._state(cap=2900))
        tab._refresh_session_current()
        assert tab.session_clock_spin.value() == 0 and tab.session_clock_spin.specialValueText() == "Automatic"
        assert tab.config().session_igpu_mhz == 0

    def test_a_changed_box_is_kept_by_a_refresh(self, monkeypatch):
        tab, _, _ = _tab()
        monkeypatch.setattr(it.tt, "_read_current_limits", lambda: self._state())
        tab._refresh_session_current()
        tab.session_clock_spin.setValue(1800)
        tab._refresh_session_current()
        assert tab.session_clock_spin.value() == 1800

    def test_profile_fills_power_and_clock_and_an_edit_goes_back_to_manual(self):
        from corecycler.profiles import workload as wl

        tab, _, _ = _tab()
        combo = tab.session_profile_combo
        if wl.get_profile("Quiet") is None:
            sample_profiles.write()
        tab._reload_session_profiles()
        idx = combo.findText("Quiet")
        assert idx > 0
        quiet = wl.get_profile("Quiet")
        combo.setCurrentIndex(idx)
        combo.activated.emit(idx)
        assert [s.value() for s in tab.session_power_spins] == list(quiet.limits())
        assert tab.session_clock_spin.value() == (quiet.igpu_max_mhz or 0)
        tab.session_power_spins[0].setValue(33)
        assert combo.currentIndex() == 0

    def test_config_carries_the_session_options(self):
        tab, _, _ = _tab()
        tab.session_clock_spin.setValue(1800)
        tab.clock_steps_edit.setText("100, 80 60")
        for spin, w in zip(tab.session_power_spins, (40, 45, 50), strict=True):
            spin.setValue(w)
        cfg = tab.config()
        assert (cfg.session_igpu_mhz, cfg.clock_steps, cfg.session_power_w) == (1800, [100, 80, 60], [40, 45, 50])
        assert cfg.validate() == []
        tab.clock_steps_edit.setText("100, fast")
        assert tab.config().validate()
        tab.session_power_spins[2].setValue(0)
        tab.clock_steps_edit.setText("100")
        assert tab.config().session_power_w == []  # all three or none

    def test_default_session_options_are_todays_behaviour(self):
        tab, _, _ = _tab()
        cfg = tab.config()
        assert (cfg.session_igpu_mhz, cfg.clock_steps, cfg.session_power_w) == (0, [100], [])

    def test_service_start_carries_the_session_options(self, monkeypatch):
        from corecycler import service_install

        monkeypatch.setattr(service_install.TunerService, "start", lambda self, spec=None: (True, ""))
        monkeypatch.setattr(service_install, "current_spec", lambda: None)
        tab, _, _ = _tab(service=True)
        tab.session_clock_spin.setValue(1800)
        tab.clock_steps_edit.setText("100, 70")
        tab.start()
        cfg = igt.IgpuTuneConfig.from_json(svc.take_request()["config"])
        assert cfg.session_igpu_mhz == 1800 and cfg.clock_steps == [100, 70]
