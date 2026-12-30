"""Dialog for the "undervolt is applied" check (see power/co_effect.py)."""

from __future__ import annotations

import threading

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from corecycler.gui import start_guard
from corecycler.gui.style import theme
from corecycler.power import co_effect as ce

INTRO = (
    "Briefly loads one core and compares package power and clock at CO 0 and at the test value. "
    "It takes about a minute and refuses while tuning runs."
)
_AUTO = -1


class CoEffectDialog(QDialog):
    _progress = Signal(str)
    _finished = Signal(object)

    def __init__(self, parent=None, runner=ce.measure_effect) -> None:
        super().__init__(parent)
        self.setWindowTitle("Check undervolt is applied")
        self._runner = runner
        self._running = False
        v = QVBoxLayout(self)
        intro = QLabel(INTRO)
        intro.setWordWrap(True)
        v.addWidget(intro)
        form = QFormLayout()
        self._core = QSpinBox()
        self._core.setRange(_AUTO, 255)
        self._core.setSpecialValueText("Auto")
        self._core.setValue(_AUTO)
        self._core.setToolTip("Core to test. Auto picks the first core with a proven value, else core 0.")
        form.addRow("Core", self._core)
        self._offset = QSpinBox()
        self._offset.setRange(ce.MAX_DEPTH, -1)
        self._offset.setValue(ce.MAX_DEPTH)
        self._offset.setToolTip("Test offset. Never deeper than -30, and never deeper than the core's proven value.")
        form.addRow("Test offset", self._offset)
        self._all = QCheckBox("All cores (loads every core)")
        self._all.setToolTip(
            f"Writes the same offset to every core (capped at {ce.MAX_DEPTH_ALL_CORE}) under full load."
        )
        form.addRow(self._all)
        v.addLayout(form)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        v.addWidget(self._status)
        self._table = QTableWidget(3, 4)
        self._table.setHorizontalHeaderLabels(["", "CO 0", "Test", "Change"])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for r, name in enumerate(("Power (W)", "Clock (MHz)", "Temp (C)")):
            self._table.setItem(r, 0, QTableWidgetItem(name))
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.verticalHeader().ensurePolished()
        self._table.horizontalHeader().ensurePolished()
        rows = self._table.verticalHeader().length() + self._table.horizontalHeader().sizeHint().height()
        self._table.setMinimumSize(420, rows + 2 * self._table.frameWidth() + 2)
        v.addWidget(self._table)
        self._verdict = QLabel("")
        self._verdict.setWordWrap(True)
        v.addWidget(self._verdict)
        row = QHBoxLayout()
        self._start = QPushButton("Start")
        self._start.setToolTip("Writes a CO value to the chosen core while it measures, then puts the old value back.")
        self._start.clicked.connect(self._confirm_start)
        self._close = QPushButton("Close")
        self._close.clicked.connect(self.close)
        row.addStretch()
        row.addWidget(self._start)
        row.addWidget(self._close)
        v.addLayout(row)
        self._progress.connect(self._status.setText)
        self._finished.connect(self._show_result)

    def _confirm_start(self) -> None:
        ok = QMessageBox.question(
            self,
            "Check undervolt",
            "This writes a Curve Optimizer value to the test core, runs a short load and then restores the "
            "earlier value. Continue?",
        )
        if ok == QMessageBox.StandardButton.Yes:
            self.start()

    def start(self) -> None:
        if self._running or start_guard.refuses(self):
            return
        self._running = True
        self._start.setEnabled(False)
        self._close.setEnabled(False)
        self._verdict.setText("")
        core = None if self._core.value() == _AUTO else self._core.value()
        kwargs = {"all_core": self._all.isChecked(), "progress": self._progress.emit}
        offset = self._offset.value()
        threading.Thread(target=self._work, args=(core, offset, kwargs), daemon=True).start()

    def _work(self, core, offset, kwargs) -> None:
        try:
            out = self._runner(core, offset, **kwargs)
        except ce.CoEffectError as exc:
            out = str(exc)
        except Exception as exc:
            out = f"Check failed: {exc}"
        self._finished.emit(out)

    def _show_result(self, out) -> None:
        self._running = False
        self._start.setEnabled(True)
        self._close.setEnabled(True)
        if isinstance(out, str):
            self._status.setText("")
            self._verdict.setText(out)
            self._verdict.setStyleSheet(f"color: {theme.COLOR_ORANGE};")
            return
        self._status.setText(f"Core {out.core}, test offset {out.offset}")
        b, t = out.base_mean, out.test_mean
        cells = (
            (b.power_w, t.power_w, ".2f", out.power_change_pct),
            (b.clock_mhz, t.clock_mhz, ".0f", out.clock_change_pct),
            (b.temp_c, t.temp_c, ".1f", None),
        )
        for r, (x, y, fmt, ch) in enumerate(cells):
            vals = ["n/a" if x is None else format(x, fmt), "n/a" if y is None else format(y, fmt)]
            vals.append("n/a" if ch is None else f"{ch:+.1f}%")
            for c, text in enumerate(vals, start=1):
                self._table.setItem(r, c, QTableWidgetItem(text))
        color = {ce.APPLIED: theme.COLOR_PASS, ce.NOT_APPLIED: theme.COLOR_ORANGE}.get(out.verdict, theme.COLOR_MUTED)
        text = f"{out.verdict}. {out.explanation}"
        if out.warnings:
            text += "\n" + "\n".join(out.warnings)
        self._verdict.setText(text)
        self._verdict.setStyleSheet(f"color: {color};")
