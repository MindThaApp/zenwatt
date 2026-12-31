"""iGPU tuning tab: settings, a caution step before Start, and the live status.

The search itself lives in tuner/igpu_tuner.py. It runs in a worker thread
here, or in the background service when "Continue automatically after a
crash" is on. Either way the state file is the one source of truth, so the
status shown is read from it once a second.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from corecycler import service as svc
from corecycler.engine.backends import gpu_load as gl
from corecycler.engine.backends import llama_model
from corecycler.gui import access_dialog, start_guard
from corecycler.gui import tuner_tab as tt
from corecycler.gui.style import button_qss, font_mono, theme
from corecycler.gui.widgets import limit_hint
from corecycler.gui.widgets.fit import fit_to_contents, page_layout
from corecycler.power.limits_ranges import IGPU_MAX_MHZ, IGPU_MIN_MHZ, WATTS_MAX, WATTS_MIN
from corecycler.tuner import igpu_guard
from corecycler.tuner import igpu_tuner as igt
from corecycler.tuner.cores_before import CoresBefore
from corecycler.tuner.session_limits import LimitsBefore

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

_IGPU_WARNING = "An iGPU undervolt can freeze the GPU and end your desktop session."
CAUTION_TEXT = (
    "An iGPU failure freezes the graphics chip. The screen can hang, the desktop can restart, "
    "and open apps may close without saving.\n\n"
    "The search stops at -15 by default (-17 hung the GPU on the developer's machine) and moves in steps of 2. "
    "Each value is tested under GPU load; the best one is then confirmed for longer. Outside a "
    "test the iGPU is always back at 0.\n\n"
    "The expected gain is small: about -5 to -10.\n\n"
    'Save your work and close other apps first. Turning on "Continue automatically after a crash" '
    "(Auto-Tuner tab) is recommended: a crash is then counted and the search backs off on its own."
)
STOP_WAIT_MS = 15_000

_LOAD_LABELS = (
    (gl.AUTO, "Automatic (vkmark, else glmark2)"),
    (gl.VKMARK, "vkmark (Vulkan)"),
    (gl.GLMARK2, "glmark2 (OpenGL)"),
    (gl.LLAMA, "llama-bench (AI-like load)"),
)
_INSTALLABLE = (gl.NOT_INSTALLED, gl.NEEDS_VULKAN)
_PROBLEM_TIPS = {
    gl.NOT_INSTALLED: "Not installed. Install adds it from your distribution's packages (asks first).",
    gl.NEEDS_VULKAN: (
        "llama-bench is installed without graphics (Vulkan) support, so it would run on the CPU.\n"
        "Install adds that support (asks first)."
    ),
    gl.NEEDS_MODEL: "Needs a GGUF model file: Browse for one, or Download model.",
    gl.NEEDS_HEADLESS: (
        "This vkmark cannot run without a window: it would cover the desktop during the whole test.\n"
        "Use glmark2, or a vkmark package that has the headless part."
    ),
    gl.NEEDS_MEMORY: "The model does not fit in the free memory. Close programs, or choose a smaller model.",
}


class CautionDialog(QDialog):
    """Start stays disabled until "I understand" is ticked."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Before iGPU tuning")
        v = QVBoxLayout(self)
        text = QLabel(f"{igt.DESKTOP_WARNING}\n\n{CAUTION_TEXT}" if igt.draws_desktop() else CAUTION_TEXT)
        text.setWordWrap(True)
        text.setMinimumWidth(460)
        v.addWidget(text)
        self.understand = QCheckBox("I understand")
        v.addWidget(self.understand)
        self.buttons = QDialogButtonBox()
        self.start_btn = self.buttons.addButton("Start", QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.start_btn.setEnabled(False)
        self.understand.toggled.connect(self.start_btn.setEnabled)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        v.addWidget(self.buttons)


class IgpuWorker(QThread):
    log_line = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.tuner: igt.IgpuTuner | None = None
        self.status = ""

    def run(self) -> None:
        try:
            self.status = self.tuner.run()
        except Exception as e:  # run() already wrote 0; never let the thread die silently
            log.exception("iGPU tuning worker failed")
            self.log_line.emit(f"iGPU tuning stopped by an error: {e}")


class IgpuTab(QWidget):
    running_changed = Signal(bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        zen=None,
        preflight: Callable | None = None,
        factories: Callable | None = None,
        confirm: Callable[[QWidget], bool] | None = None,
        ask: Callable[[str, str], bool] | None = None,
        use_service: Callable[[], bool] | None = None,
        tuner_kw: dict | None = None,
    ) -> None:
        super().__init__(parent)
        self._zen = zen
        self._preflight = preflight or igt.preflight
        self._factories = factories or igt.default_factories
        self._confirm = confirm or (lambda w: CautionDialog(w).exec() == QDialog.DialogCode.Accepted)
        self._ask = ask or self._ask_box
        self._use_service = use_service or _service_wanted
        self._tuner_kw = tuner_kw or {}
        self._worker: IgpuWorker | None = None
        self._lock = None
        self.last_igpu_co: int | None = None
        self._build()
        self.start_notes: list[str] = []
        self._clear_leftover()
        st = igt.load_state()
        for line in st.log[-50:] if st is not None else []:
            self._append(line)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def shutdown(self) -> None:
        """Stop the periodic status refresh timer."""
        self._timer.stop()

    # --- layout ---

    def _build(self) -> None:
        root = page_layout(self, (9, 9, 9, 9))
        self.desktop_label = QLabel(f"\u26a0 {igt.DESKTOP_WARNING}")
        self.desktop_label.setWordWrap(True)
        self.desktop_label.setStyleSheet(f"color: {theme.COLOR_WARN};")
        self.desktop_label.hide()
        root.addWidget(self.desktop_label)
        box = QGroupBox("Search settings")
        form = QFormLayout(box)
        self.start_spin = _spin(igt.HARD_FLOOR, 0, 0, "Value tested first (0 = stock).")
        self.step_spin = _spin(1, 5, 2, "How far each step moves toward the floor.")
        self.floor_spin = _spin(igt.HARD_FLOOR, -1, igt.HARD_FLOOR, "The search never goes below this (-15 at most).")
        self.allow_below_check = QCheckBox(f"Allow below {igt.HARD_FLOOR} (risky)")
        self.allow_below_check.setToolTip(
            f"Lets the start, floor, manual and resume values go down to {igt.ABSOLUTE_FLOOR}.\n"
            "Every chip differs; values below -15 can hang the GPU and the desktop.\n"
            "Outside a test the iGPU still goes back to 0."
        )
        self.allow_below_check.toggled.connect(self._on_allow_below_toggled)
        self.soak_spin = _dspin(0.5, 240, 5, " min", "GPU load time for each value in the search.")
        self.confirm_spin = _dspin(
            1, 600, 20, " min", "Mixed-load time for the final value (heavy bursts and idle gaps)."
        )
        self.temp_spin = _dspin(50, 105, 95, " °C", "A test stops and the session pauses at this GPU temperature.")
        self.load_combo = QComboBox()
        for key, label in _LOAD_LABELS:
            self.load_combo.addItem(label, key)
        self.load_combo.setToolTip("The GPU load each test runs. Tools are used as installed.")
        self.model_edit = QLineEdit()
        self.model_edit.setPlaceholderText("model file for llama-bench")
        self.model_edit.setToolTip("A GGUF model file; only used by the llama-bench load.")
        self.model_edit.editingFinished.connect(self._refresh_load_choices)
        for label, w in (
            ("Start", self.start_spin),
            ("Step", self.step_spin),
            ("Floor", self.floor_spin),
            ("", self.allow_below_check),
            ("Soak per value", self.soak_spin),
            ("Confirm", self.confirm_spin),
            ("Temperature limit", self.temp_spin),
            ("Load", self._load_row()),
            ("llama-bench model", self._model_row()),
        ):
            form.addRow(label, w)
        boxes = QHBoxLayout()
        boxes.addWidget(box, 3)
        boxes.addWidget(self._build_session_box(), 2)
        root.addLayout(boxes)

        row = QHBoxLayout()
        self.start_btn = _button("Start", "Start a new iGPU search (asks first).", row)
        self.start_btn.setStyleSheet(button_qss(theme.BTN_GREEN))
        self.pause_btn = _button("Pause", "Stop the test in progress, set the iGPU to 0 and pause.", row)
        self.stop_btn = _button("Stop", "Stop now and set the iGPU to 0.", row)
        self.resume_btn = _button(
            "Resume testing",
            "Continue the unfinished session from its last proven value. A value that failed counts as\n"
            "failed and the search backs off from it, then confirms.",
            row,
        )
        self.restore_btn = _button(
            "Restore last known good",
            "Set the iGPU to the session's last proven value (0 when nothing is proven). Shows the value first.",
            row,
        )
        self.apply_btn = _button("Apply result", "Set the iGPU to the confirmed value (asks first).", row)
        row.addStretch()
        root.addLayout(row)
        self.start_btn.clicked.connect(self.start)
        self.pause_btn.clicked.connect(self.pause)
        self.stop_btn.clicked.connect(self.stop)
        self.resume_btn.clicked.connect(self.resume)
        self.restore_btn.clicked.connect(self.restore_good)
        self.apply_btn.clicked.connect(self.apply_result)

        manual = QGroupBox("Manual iGPU Curve Optimizer")
        mrow = QHBoxLayout(manual)
        mrow.addWidget(QLabel("iGPU CO"))
        self.manual_spin = _spin(igt.HARD_FLOOR, 0, 0, _IGPU_WARNING)
        mrow.addWidget(self.manual_spin)
        self.manual_apply_btn = _button("Apply", _IGPU_WARNING, mrow)
        self.manual_zero_btn = _button("Set to 0", "Set the iGPU Curve Optimizer back to 0 (stock).", mrow)
        mrow.addStretch()
        root.addWidget(manual)
        self.manual_apply_btn.clicked.connect(lambda: self.apply_manual(self.manual_spin.value()))
        self.manual_zero_btn.clicked.connect(lambda: self.apply_manual(0))

        status = QGroupBox("Status")
        sv = QVBoxLayout(status)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        self.live_label = QLabel()
        self.live_label.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM};")
        sv.addWidget(self.status_label)
        sv.addWidget(self.summary_label)
        sv.addWidget(self.live_label)
        edit = QHBoxLayout()
        edit.addWidget(QLabel("Resume from"))
        self.resume_from_spin = _spin(
            igt.HARD_FLOOR,
            0,
            0,
            "Closer to 0 than the proven value: taken as known good, the search continues deeper from there.\n"
            "More negative: untested, so it is confirmed first. A failure backs off as usual.",
        )
        edit.addWidget(self.resume_from_spin)
        self.resume_from_btn = _button("Set", "Store the Resume from value; Resume testing continues from it.", edit)
        self.resume_from_btn.clicked.connect(self.set_resume_from)
        edit.addStretch()
        sv.addLayout(edit)
        root.addWidget(status)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(font_mono())
        self.log_view.setMaximumBlockCount(2000)
        fit_to_contents(self.log_view, "igpu.log")
        root.addWidget(self.log_view)
        root.addStretch(1)

    # --- state ---

    def _build_session_box(self) -> QGroupBox:
        """Session clock and limits, as in the Auto-Tuner: a box you have not
        changed shows the value in force now, and that value is kept."""
        box = QGroupBox("Session clock and limits (applied when the session starts)")
        box.setToolTip(
            "Set when the session starts and kept for all of it; the iGPU clock and power limits from\n"
            "before go back when a run ends, pauses or stops, and after a crash when ZenWatt starts."
        )
        form = QFormLayout(box)
        self._filling_session = False
        self.session_profile_combo = tt._PopupRefreshCombo(self._reload_session_profiles)
        self.session_profile_combo.setToolTip(
            "Fill the power limits and iGPU clock from a workload profile.\n"
            "Changing a value by hand switches back to (manual)."
        )
        self.session_profile_combo.addItem(tt.MANUAL_LIMITS, None)
        self.session_profile_combo.activated.connect(self._on_session_profile_chosen)
        form.addRow("Use profile", self.session_profile_combo)
        self.session_clock_spin = tt._LeaveSpin(IGPU_MIN_MHZ, IGPU_MAX_MHZ, " MHz", 50)
        self.session_clock_spin.setToolTip(
            "iGPU maximum clock for the whole session, recorded as the clock the result is proven at.\n"
            "Automatic/Leave keeps the clock in force at the start."
        )
        # Red while the persistent iGPU startup cap would set this clock back mid-session.
        form.addRow("iGPU max clock", limit_hint.with_igpu_hint(self.session_clock_spin))
        self.clock_steps_edit = QLineEdit("100")
        self.clock_steps_edit.setToolTip(
            "Percentages of the session clock, e.g. 100, 80, 60. Each test's load time is split\n"
            "across them, so a value is proven at lower clocks too (undervolt failures often\n"
            "appear there). 100 = the session clock only."
        )
        form.addRow("Clock steps (%)", self.clock_steps_edit)
        power_row = QHBoxLayout()
        self.session_power_spins: list[tt._LeaveSpin] = []
        for label, key in (("STAPM", "stapm"), ("Slow", "slow"), ("Fast", "fast")):
            spin = tt._LeaveSpin(WATTS_MIN, WATTS_MAX, " W", 1)
            spin.setToolTip(f"{label} power limit for this session (all three or none); needs ZenSMU.")
            power_row.addWidget(limit_hint.with_hint(spin, key))
            self.session_power_spins.append(spin)
        form.addRow("Power", power_row)
        for spin in (self.session_clock_spin, *self.session_power_spins):
            spin.valueChanged.connect(self._on_session_value_edited)
        return box

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        QTimer.singleShot(0, self._refresh_session_current)  # zensmu takes a moment

    def _refresh_session_current(self) -> None:
        """Fill each session box the user has not changed with the value in force now."""
        limit_hint.load_igpu_boot()
        read = tt._read_current_limits()
        cur, card_max = read if read else (None, None)
        self._filling_session = True  # not a hand edit: keep the profile choice
        try:
            limits = cur.limits if cur and cur.limits else (None, None, None)
            for spin, watts in zip(self.session_power_spins, limits, strict=True):
                spin.show_current(watts)
            cap = cur.igpu_max_mhz if cur else None
            if cap is not None and card_max is not None and cap >= card_max:
                # No cap set: filling in the card maximum would turn automatic into a fixed cap.
                self.session_clock_spin.show_current(None, "Automatic")
            else:
                self.session_clock_spin.show_current(cap)
        finally:
            self._filling_session = False

    def _reload_session_profiles(self) -> None:
        from corecycler.profiles import workload as wl

        combo = self.session_profile_combo
        current = combo.currentData()
        try:
            names = [p.name for p in wl.list_profiles()]
        except OSError as e:
            log.info("Workload profiles not readable: %s", e)
            names = []
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(tt.MANUAL_LIMITS, None)
        for name in names:
            combo.addItem(name, name)
        idx = combo.findData(current) if current else 0
        combo.setCurrentIndex(max(idx, 0))
        combo.blockSignals(False)

    def _on_session_profile_chosen(self, index: int) -> None:
        from corecycler.profiles import workload as wl

        name = self.session_profile_combo.itemData(index)
        prof = wl.get_profile(name) if name else None
        if prof is None:
            self.session_profile_combo.setCurrentIndex(0)
            return
        self._filling_session = True
        try:
            for spin, watts in zip(self.session_power_spins, prof.limits(), strict=True):
                if watts is not None:  # not set by the profile: keep the box
                    spin.setValue(int(watts))
            self.session_clock_spin.setValue(int(prof.igpu_max_mhz or 0))
        finally:
            self._filling_session = False

    def _on_session_value_edited(self, *_args) -> None:
        if not self._filling_session and self.session_profile_combo.currentIndex() != 0:
            self.session_profile_combo.setCurrentIndex(0)

    def config(self) -> igt.IgpuTuneConfig:
        return igt.IgpuTuneConfig(
            start=self.start_spin.value(),
            step=self.step_spin.value(),
            floor=self.floor_spin.value(),
            soak_min=self.soak_spin.value(),
            confirm_min=self.confirm_spin.value(),
            temp_limit_c=self.temp_spin.value(),
            load=self.load_combo.currentData(),
            llama_model=self.model_edit.text().strip(),
            allow_below_hard_floor=self.allow_below_check.isChecked(),
            session_igpu_mhz=self.session_clock_spin.value(),
            clock_steps=tt.parse_clock_steps(self.clock_steps_edit.text()),
            session_power_w=tt.chosen_watts(self.session_power_spins),
        )

    def _on_allow_below_toggled(self, on: bool) -> None:
        if on and not self._ask(
            "Allow below -15",
            f"Let the iGPU values go down to {igt.ABSOLUTE_FLOOR}?\n\n{_IGPU_WARNING} "
            "Values below -15 are more likely to hang it. Save your work first.",
        ):
            self.allow_below_check.blockSignals(True)
            self.allow_below_check.setChecked(False)
            self.allow_below_check.blockSignals(False)
            return
        lowest = igt.ABSOLUTE_FLOOR if on else igt.HARD_FLOOR
        for spin in (self.start_spin, self.floor_spin, self.manual_spin, self.resume_from_spin):
            spin.setMinimum(lowest)  # Qt raises a value below the new minimum to it
        self.floor_spin.setToolTip(f"The search never goes below this ({lowest} at most).")

    @property
    def runs_here(self) -> bool:
        """Tuning runs in this window's worker (not in the background service)."""
        return self._worker is not None and self._worker.isRunning()

    @property
    def is_running(self) -> bool:
        return self.runs_here or self._service_tuning()

    @staticmethod
    def _service_tuning() -> bool:
        """The background service runs the iGPU session (it may have been started before this window)."""
        if not svc.service_running():
            return False
        st = igt.load_state()
        return st is not None and st.status == igt.RUNNING

    def refresh(self) -> None:
        st = igt.load_state()
        running = self.is_running
        if st is None:
            self.status_label.setText("No iGPU session yet.")
            self.summary_label.setText("")
        else:
            text = f"Session: {st.status}" + (f". {st.note}" if st.note else "")
            self.status_label.setText(text)
            self.summary_label.setText("\n".join(igt.describe(st)))
        prog = self._worker.tuner.progress if self._worker is not None and self._worker.tuner is not None else {}
        if running and prog:
            temp = prog.get("temp_c")
            self.live_label.setText(
                f"Testing {prog['value']} ({prog['kind']}), {prog['left_s'] / 60:.1f} min left"
                + (f", iGPU {temp:.0f} °C" if temp is not None else "")
            )
        elif running and st is not None and st.inflight:  # the background service: only what it saved is known
            self.live_label.setText(_since(st.inflight))
        else:
            self.live_label.setText("")
        idle = not running
        resumable = st is not None and st.status in igt.RESUMABLE
        for w in (
            self.start_spin,
            self.step_spin,
            self.floor_spin,
            self.soak_spin,
            self.confirm_spin,
            self.session_profile_combo,
            self.session_clock_spin,
            self.clock_steps_edit,
            *self.session_power_spins,
        ):
            w.setEnabled(idle)
        self.start_btn.setEnabled(idle and not start_guard.reason())
        self.pause_btn.setEnabled(running)
        self.stop_btn.setEnabled(running)
        self.resume_btn.setEnabled(idle and resumable and not start_guard.reason())
        self.restore_btn.setEnabled(idle and st is not None)
        self.apply_btn.setEnabled(
            idle and st is not None and st.status == igt.COMPLETED and st.result_value is not None
        )
        self.resume_from_btn.setEnabled(idle and st is not None and not st.inflight)
        self.resume_from_spin.setEnabled(idle and st is not None)

    # --- actions ---

    def start(self) -> None:
        if self.is_running or start_guard.refuses(self):
            return
        if any(sp.filled_in for sp in self.session_power_spins) and tt.some_chosen(self.session_power_spins):
            self._refresh_session_current()  # the others may have been filled in a while ago
        cfg = self.config()
        service = self._use_service()
        problems = self._problems(cfg, service)
        if tt.some_chosen(self.session_power_spins) and not cfg.session_power_w:
            problems = [*problems, tt.LIMIT_MISSING]
        if problems:
            QMessageBox.warning(self, "iGPU tuning", "iGPU tuning cannot start:\n\n" + "\n".join(problems))
            return
        if not self._confirm(self):
            return
        st = igt.load_state()
        if (
            st is not None
            and st.status in igt.RESUMABLE
            and not self._ask(
                "New iGPU search",
                "An unfinished iGPU session exists. Start a new search anyway? (The old one is kept as a file.)",
            )
        ):
            return
        if service:
            self._via_service(svc.IGPU_START, config=cfg.to_json())
            return
        if not self._take_lock():
            return
        try:
            state = igt.new_session(cfg)
        except (OSError, ValueError) as e:
            self._release_lock()
            QMessageBox.warning(self, "iGPU tuning", f"Could not start: {e}")
            return
        self._run(state)

    def resume(self) -> None:
        st = igt.load_state()
        if self.is_running or st is None or st.status not in igt.RESUMABLE or start_guard.refuses(self):
            return
        service = self._use_service()
        line = igt.load_without_window(st)  # the background service does the same for itself
        problems = self._problems(st.config, service)
        if problems:
            QMessageBox.warning(self, "iGPU tuning", "iGPU tuning cannot resume:\n\n" + "\n".join(problems))
            return
        if service:
            self._via_service(svc.IGPU_RESUME)
            return
        if not self._take_lock():
            return
        if line:
            self._append(line)
        self._run(st)

    def pause(self) -> None:
        if self._worker is not None and self._worker.tuner is not None:
            self._worker.tuner.request_pause()
        elif self._service_tuning():
            svc.request_pause()

    def stop(self) -> None:
        if self._worker is not None and self._worker.tuner is not None:
            self._worker.tuner.request_stop()
        elif self._service_tuning():
            from corecycler.service_install import TunerService

            ok, msg = TunerService().stop()
            if not ok:
                QMessageBox.warning(self, "iGPU tuning", msg)

    def force_stop(self, *, panic: bool = False) -> None:
        """Panic and window close: stop and wait until the iGPU is back at 0."""
        if self._worker is not None and self._worker.isRunning():
            if self._worker.tuner is not None:
                if panic:
                    self._worker.tuner.leave_clock_to_panic()
                self._worker.tuner.request_stop(ask=False)
            self._worker.wait(STOP_WAIT_MS)

    def set_resume_from(self) -> None:
        st = igt.load_state()
        if st is None or self.is_running:
            return
        try:
            line = igt.edit_resume(st, self.resume_from_spin.value())
        except ValueError as e:
            QMessageBox.warning(self, "Resume from", str(e))
            return
        if not line:
            QMessageBox.information(self, "Resume from", "That is the proven value already; nothing changed.")
            return
        igt.save_state(st)
        self._append(line)
        self.refresh()

    def restore_good(self) -> None:
        st = igt.load_state()
        if st is None or self.is_running:
            return
        value, source = igt.proven_value(st)
        if not self._ask(
            "Restore last known good",
            f"Set the iGPU Curve Optimizer to {value} ({source})?\n\n"
            "This is the last proven value; a value that was under test is never used.",
        ):
            return
        got = self._locked("Restore last known good", lambda: igt.restore_session_value(st, self._zen_obj()), value)
        if got is None:
            return
        ok, text = got
        if ok:
            self.last_igpu_co = value
        self._append(text)
        if not ok:
            QMessageBox.warning(self, "Restore last known good", text)
        self.refresh()

    def apply_manual(self, value: int) -> bool:
        """Set the iGPU Curve Optimizer by hand. Refuses while any tuner runs."""
        if not access_dialog.ensure_access(self, "set the iGPU Curve Optimizer"):
            return False
        if self.is_running:
            QMessageBox.warning(self, "iGPU Curve Optimizer", "A tuner is running; stop it first.")
            return False
        if value != 0 and not self._ask(
            "Apply iGPU Curve Optimizer",
            f"Set the iGPU Curve Optimizer to {value}?\n\n{_IGPU_WARNING} It resets when the PC sleeps or restarts.",
        ):
            return False
        got = self._locked("iGPU Curve Optimizer", lambda: self._zen_obj().run_write(igt.co_args(value)), value)
        if got is None:
            return False
        ok, msg = got
        self._append(f"Manual iGPU CO {value}: {'done' if ok else msg}")
        if ok:
            self.last_igpu_co = value
        else:
            QMessageBox.warning(self, "iGPU Curve Optimizer", msg)
        return ok

    def apply_result(self) -> None:
        if not access_dialog.ensure_access(self, "apply the iGPU result"):
            return
        st = igt.load_state()
        if st is None or st.result_value is None or self.is_running:
            return
        if not self._ask(
            "Apply result",
            f"Set the iGPU Curve Optimizer to the confirmed value {st.result_value} now?\n\n"
            "It stays until the PC sleeps or restarts; it is not applied at boot.",
        ):
            return
        got = self._locked("Apply result", lambda: igt.apply_result(st, self._zen_obj()), st.result_value)
        if got is None:
            return
        ok, msg = got
        self._append(f"Apply result: iGPU CO {st.result_value}: {'done' if ok else msg}")
        if ok:
            self.last_igpu_co = st.result_value
        else:
            QMessageBox.warning(self, "Apply result", msg)

    # --- helpers ---

    def _locked(self, title: str, write: Callable[[], tuple[bool, str]], value: int) -> tuple[bool, str] | None:
        """``write`` sets the iGPU to ``value`` while no tuner can start; None when one is running."""
        lock, why = svc.lock_for_a_write()
        if why:
            QMessageBox.warning(self, title, why)
            return None
        try:
            ok, text = write()
            if ok:  # still locked: the helper of a killed run may be waiting to set 0
                igt.left_dealt_with(value)
            return ok, text
        finally:
            if lock is not None:
                lock.unlock()

    def showEvent(self, event) -> None:
        self.desktop_label.setVisible(igt.draws_desktop())  # a cable or the BIOS setting can change it
        self._refresh_load_choices()  # a tool was installed, or memory came free
        super().showEvent(event)

    def _clear_leftover(self) -> None:
        """A test of this boot ended without cleaning up (the app or the desktop
        crashed, nothing rebooted): its value may still be applied. Set 0 now;
        Resume testing counts the value as failed later."""
        boot = igt.boot_id()
        limits = LimitsBefore("igpu")

        def look():
            st, rec = igt.load_state(), limits.load()
            left = igt.left_off_zero(st, boot)
            testing = left and bool(st.inflight) and not st.not_at_zero
            clocked = st is not None and bool(st.clock_before) and st.clock_before.get("boot_id") == boot
            to_zero = left or (rec is not None and rec.get("igpu_at_zero") is False)
            # None: the user set another value since, so the limits stay with it.
            power = rec is not None and rec.get("igpu_at_zero", True) is not None
            return st, testing, clocked, power, to_zero

        if not any(look()[1:]):
            return
        lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if lock is None:  # someone is tuning right now: theirs to handle
            return
        try:
            st, testing, clocked, power, to_zero = look()  # again: a run may have ended during the wait
            ok, msg = self._zen_obj().run_write(igt.co_args(0)) if to_zero else (True, "")
            if to_zero and ok:
                igt.left_dealt_with(0)
                st = igt.load_state() or st
            # No password prompt while the window opens.
            # Not while a CPU run's tested values may be set: the bar over the pages comes first.
            free = ok and not CoresBefore().pending()
            if power and free:
                back, lines = limits.put_back(ask=False)
                for line in lines:  # what is left has its own bar, with Put back
                    (self._note if back else self._append)(line)
            clock = igt.put_clock_back(st, boot) if clocked else ""
            if clock:
                self._note(clock)
                if st.clock_before is None:
                    try:
                        igt.save_state(st)
                    except OSError as e:
                        self._note(f"Could not save the iGPU tuning state: {e}")
        finally:
            lock.unlock()
        if not testing:
            if to_zero:
                self._note(
                    "The last run could not set the iGPU back to 0: it is at 0 now"
                    if ok
                    else f"The iGPU could not be set to 0 ({msg}); use Panic."
                    + (" The last run's power limits stay set." if power else "")
                )
            return
        self._note(
            f"An iGPU test at {st.inflight.get('value')} ended without cleaning up: "
            + ("the iGPU is set back to 0" if ok else f"setting it to 0 failed ({msg}); use Panic")
        )

    def _note(self, line: str) -> None:
        """For the log here, and for the bar over the pages: nobody has this page open at start."""
        self.start_notes.append(line)
        self._append(line)

    def _problems(self, cfg: igt.IgpuTuneConfig, service: bool) -> list[str]:
        problems = self._preflight(cfg, zen=self._zen_obj())
        if service:  # the service runs as root and reads the kernel log itself
            problems = [p for p in problems if "kernel log" not in p]
        return problems

    def _zen_obj(self):
        if self._zen is None:
            from corecycler.power.zensmu import ZenSmu

            self._zen = ZenSmu()
        return self._zen

    def _run(self, state: igt.IgpuState) -> None:
        try:
            load_factory, monitor_factory = self._factories(state.config)
        except RuntimeError as e:
            self._release_lock()
            QMessageBox.warning(self, "iGPU tuning", str(e))
            return
        worker = IgpuWorker(self)
        worker.tuner = igt.IgpuTuner(
            state,
            zen=self._zen_obj(),
            load_factory=load_factory,
            monitor_factory=monitor_factory,
            on_log=worker.log_line.emit,
            guard=igpu_guard.start,
            **self._tuner_kw,
        )
        worker.log_line.connect(self._append)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        worker.start()
        self.running_changed.emit(True)
        self.refresh()

    def _on_finished(self) -> None:
        self._release_lock()
        self._worker = None
        self.running_changed.emit(False)
        self.refresh()

    def _via_service(self, action: str, **fields) -> None:
        from corecycler.service_install import HELPER_TOO_OLD, TunerService, current_spec

        if svc.service_running():
            QMessageBox.warning(self, "iGPU tuning", "The background service is already tuning.")
            return
        try:
            svc.write_request(action, **fields)
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "iGPU tuning", f"Could not hand the session to the service: {e}")
            return
        ok, msg = TunerService().start(current_spec())
        if not ok:
            svc.clear_request()
            text = f"The background service did not start: {msg}"
            if msg == HELPER_TOO_OLD:
                access_dialog.offer_update(self, "iGPU tuning", text, "tune in the background")
            else:
                QMessageBox.warning(self, "iGPU tuning", text)
            return
        self._append("Handed to the background service")
        self.running_changed.emit(True)

    def _take_lock(self) -> bool:
        if self._lock is not None:
            return True
        self._lock = svc.acquire_tuner_lock(svc.START_LOCK_WAIT_MS)
        if self._lock is None:
            QMessageBox.warning(
                self,
                "Session Active",
                "Another tuner is running (CPU tuning, the background service or a headless run). "
                "Pause or stop it first.",
            )
            return False
        return True

    def _release_lock(self) -> None:
        if self._lock is not None:
            self._lock.unlock()
            self._lock = None

    def _append(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    # --- GPU load tool: choices, install, llama model ---------------------------------

    install_done = Signal(bool, str)
    download_progress = Signal(int)
    download_done = Signal(bool, str, str)

    def _load_row(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.load_combo, 1)
        self.install_btn = QPushButton("Install")
        self.install_btn.setToolTip("Install the selected load tool from your distribution's packages (asks first).")
        self.install_btn.clicked.connect(lambda: self._install_gpu_tool())
        lay.addWidget(self.install_btn)
        self._install_run = _run_install
        self._tool_problems = lambda model: gl.tool_problems(llama_model=model)
        self.install_done.connect(self._on_install_done)
        self.load_combo.currentIndexChanged.connect(lambda _i: self._refresh_install_btn())
        return w

    def _model_row(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.model_edit, 1)
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.setToolTip("Choose a GGUF model file for llama-bench.")
        self.browse_btn.clicked.connect(self.browse_model)
        lay.addWidget(self.browse_btn)
        self.download_btn = QPushButton("Download model")
        self.download_btn.setToolTip(
            f"Download {llama_model.TITLE} ({llama_model.SIZE / 1e9:.1f} GB) from Hugging Face to\n"
            "the models folder in your home folder (asks first). An existing file is never replaced."
        )
        self.download_btn.clicked.connect(lambda: self.download_model())
        lay.addWidget(self.download_btn)
        self._pick_file = self._pick_file_dialog
        self._download = llama_model.download
        self.download_progress.connect(self._on_download_progress)
        self.download_done.connect(self._on_download_done)
        self._refresh_load_choices()
        return w

    def _problems_now(self) -> dict[str, str]:
        try:
            return self._tool_problems(self.model_edit.text().strip())
        except Exception as e:  # an unreadable folder must not break the tab
            log.info("GPU load tools not checked: %s", e)
            return {}

    def _refresh_load_choices(self) -> None:
        """Mark each load choice that cannot run, with the reason in its tooltip."""
        problems = self._problems_now()
        for i, (key, label) in enumerate(_LOAD_LABELS):
            why = problems.get(key, "")
            if key == gl.AUTO and why == gl.NEEDS_HEADLESS:
                text, tip = f"{label} (needs glmark2)", _PROBLEM_TIPS[why] + "\nInstall adds glmark2."
            elif key == gl.AUTO and why:
                text, tip = f"{label} (no tool installed)", "No GPU load tool is installed. Install adds vkmark."
            elif why:
                pkgs = " ".join(gl.INSTALL_PACKAGES.get(key, ()))
                text = f"{label} ({why})"
                tip = _PROBLEM_TIPS.get(why, why) + (f"\nPackages: {pkgs}" if why in _INSTALLABLE else "")
            else:
                text, tip = label, "Installed and ready."
            self.load_combo.setItemText(i, text)
            self.load_combo.setItemData(i, tip, Qt.ItemDataRole.ToolTipRole)
        self._problems_cache = problems
        self._refresh_install_btn()

    def _install_key(self) -> str | None:
        """The tool Install would add for the selected choice, or None."""
        problems = getattr(self, "_problems_cache", None)
        if problems is None:
            problems = self._problems_now()
        key = self.load_combo.currentData()
        if key == gl.AUTO:
            why = problems.get(gl.AUTO)
            return (gl.GLMARK2 if why == gl.NEEDS_HEADLESS else gl.VKMARK) if why else None
        return key if problems.get(key) in _INSTALLABLE else None

    def _refresh_install_btn(self) -> None:
        key = self._install_key()
        self.install_btn.setVisible(key is not None)
        if key is not None:
            pkgs = " ".join(gl.INSTALL_PACKAGES[key])
            tip = f"Install {key} for this load from your distribution's packages ({pkgs}); asks first."
            self.install_btn.setToolTip(tip)
            self.install_btn.setAccessibleDescription(tip)

    def _install_gpu_tool(self, wait: bool = False) -> None:
        key = self._install_key() or gl.VKMARK
        pkgs = list(gl.INSTALL_PACKAGES[key])
        apt = shutil.which("apt-get")
        if not apt:
            QMessageBox.information(
                self, f"Install {key}", f"Install {key} ({' '.join(pkgs)}) with your distribution's package manager."
            )
            return
        argv = [apt, "install", "-y", *pkgs]
        if os.geteuid() != 0:
            argv = ["pkexec", *argv]
        if not self._ask(f"Install {key}", f"Download and install {' '.join(pkgs)} from your distribution's packages?"):
            return
        self._installing = key
        self.install_btn.setEnabled(False)
        self.install_btn.setText("Installing…")

        def work() -> None:
            ok, msg = self._install_run(argv)
            self.install_done.emit(ok, msg)

        if wait:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()

    def _on_install_done(self, ok: bool, msg: str) -> None:
        key = getattr(self, "_installing", "the load tool")
        self.install_btn.setEnabled(True)
        self.install_btn.setText("Install")
        self._refresh_load_choices()
        if ok:
            self._append(f"{key} installed.")
        else:
            QMessageBox.warning(self, f"Install {key}", f"Install failed:\n\n{msg}")

    def _pick_file_dialog(self) -> str:
        start = self.model_edit.text().strip() or str(llama_model.model_dir())
        path, _ = QFileDialog.getOpenFileName(self, "Choose a GGUF model", start, "GGUF models (*.gguf)")
        return path

    def browse_model(self) -> None:
        path = self._pick_file()
        if path:
            self.model_edit.setText(path)
            self._refresh_load_choices()

    def download_model(self, wait: bool = False) -> None:
        dest = llama_model.default_path()
        if llama_model.is_valid(dest):
            self._use_model(dest, f"Using the model already in {dest}")
            return
        if dest.exists():
            QMessageBox.warning(
                self,
                "Download model",
                f"{dest} exists but is not the expected model, so it was left as it is. Choose a model with Browse.",
            )
            return
        size = llama_model.SIZE
        if not self._ask(
            "Download model",
            f"Download {llama_model.NAME} ({llama_model.TITLE}, {size / 1e9:.2f} GB, {size:,} bytes)\n"
            f"from Hugging Face:\n{llama_model.URL}\n\nto {dest}?",
        ):
            return
        self.download_btn.setEnabled(False)
        self.download_btn.setText("Downloading 0%")
        self._append(f"Downloading {llama_model.NAME} to {dest}")
        last = {"pct": -1}

        def progress(got: int, total: int) -> None:
            pct = int(got * 100 / total) if total else 0
            if pct != last["pct"]:
                last["pct"] = pct
                self.download_progress.emit(pct)

        def work() -> None:
            try:
                ok, msg = self._download(dest, progress=progress)
            except Exception as e:  # the button must come back whatever happens
                ok, msg = False, str(e)
            self.download_done.emit(ok, msg, str(dest))

        if wait:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()

    def _on_download_progress(self, pct: int) -> None:
        self.download_btn.setText(f"Downloading {pct}%")

    def _on_download_done(self, ok: bool, msg: str, dest: str) -> None:
        self.download_btn.setEnabled(True)
        self.download_btn.setText("Download model")
        if ok:
            from pathlib import Path

            self._use_model(Path(dest), msg)
        else:
            self._append(msg)
            QMessageBox.warning(self, "Download model", msg)

    def _use_model(self, path, line: str) -> None:
        self.model_edit.setText(str(path))
        self._append(line)
        self._refresh_load_choices()

    def _ask_box(self, title: str, text: str) -> bool:
        reply = QMessageBox.question(
            self,
            title,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes


def _run_install(argv: list[str]) -> tuple[bool, str]:
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-6:])
    return proc.returncode == 0, tail


def _since(inflight: dict) -> str:
    text = f"Testing {inflight.get('value')} ({inflight.get('kind')})"
    started = inflight.get("started")
    minutes = (time.time() - started) / 60 if isinstance(started, (int, float)) else -1
    return f"{text} for {minutes:.0f} min" if minutes >= 0 else text


def _service_wanted() -> bool:
    from corecycler.config.settings import load_settings

    return load_settings().auto_resume_service


def _spin(lo: int, hi: int, value: int, tip: str) -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    s.setToolTip(tip)
    return s


def _dspin(lo: float, hi: float, value: float, suffix: str, tip: str) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(1)
    s.setValue(value)
    s.setSuffix(suffix)
    s.setToolTip(tip)
    return s


def _button(text: str, tip: str, row: QHBoxLayout) -> QPushButton:
    b = QPushButton(text)
    b.setToolTip(tip)
    b.setAccessibleDescription(tip)
    row.addWidget(b)
    return b
