"""History window: one sensor over the last hour / day / week / month, from the recorder on disk."""

from __future__ import annotations

import math
import os
import sqlite3
import time

from pathlib import Path

from corecycler.config.paths import unique_file, user_home
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
)

from corecycler.vendor.corex.app.recorder import GAP_S, KEEP_DAYS, Recorder
from corecycler.vendor.corex.core.model import Kind, UNITS
from corecycler.vendor.corex.core.units import format_value, human_bytes
from corecycler.vendor.corex.ui import theme
from corecycler.vendor.corex.ui.plot import TimePlot

RANGES = (("Last hour", 3600), ("24 hours", 86400), ("7 days", 7 * 86400), ("30 days", 30 * 86400))


def _scale(kind: str, top: float) -> tuple[float, str]:
    """Divisor and unit for the value axis."""
    if kind in (Kind.RATE, Kind.DATA):
        steps = ("B", "KB", "MB", "GB", "TB")
        i = 0
        while top >= 1024 and i < len(steps) - 1:
            top /= 1024
            i += 1
        return 1024.0 ** i, steps[i] + ("/s" if kind == Kind.RATE else "")
    return 1.0, UNITS.get(kind, "")


class HistoryDialog(QDialog):
    def __init__(self, recorder: Recorder, reading_id: str | None, keep_days: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("History")
        self.resize(1000, 620)
        self.recorder = recorder
        self.keep_days = keep_days
        self._range = RANGES[1][1]
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)

        top = QHBoxLayout()
        self.sensor = QComboBox()
        self.sensor.setMinimumWidth(380)
        self.sensor.setMaxVisibleItems(25)
        items = sorted(recorder.sensors.items(), key=lambda kv: (kv[1][3], kv[1][1]))
        for rid, (_, label, kind, device) in items:
            self.sensor.addItem(f"{device} · {label}", rid)
        if reading_id is not None and self.sensor.findData(reading_id) >= 0:
            self.sensor.setCurrentIndex(self.sensor.findData(reading_id))
        self.sensor.currentIndexChanged.connect(self.redraw)
        top.addWidget(self.sensor)
        top.addStretch(1)
        group = QButtonGroup(self)
        for text, seconds in RANGES:
            b = QToolButton()
            b.setText(text)
            b.setCheckable(True)
            b.setChecked(seconds == self._range)
            b.clicked.connect(lambda _=False, s=seconds: self._set_range(s))
            group.addButton(b)
            top.addWidget(b)
        lay.addLayout(top)

        self.summary = QLabel()
        self.summary.setObjectName("h2")
        lay.addWidget(self.summary)
        self.plot = TimePlot()
        lay.addWidget(self.plot, 1)
        self.empty = QLabel("No history for this range yet. The monitor records while it is sampling: "
                            "while the Monitor tab is shown, or always with \"Keep recording\" ticked.")
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.empty)

        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("Keep history for"))
        self.keep = QComboBox()
        for d in sorted({*KEEP_DAYS, keep_days}):         # the time in force is always in the list
            self.keep.addItem("1 year" if d == 365 else f"{d} days", d)
        self.keep.setCurrentIndex(max(0, self.keep.findData(keep_days)))
        self.keep.currentIndexChanged.connect(self._set_keep)
        bottom.addWidget(self.keep)
        self.disk = QLabel()
        self.disk.setObjectName("muted")
        bottom.addWidget(self.disk, 1)
        export = QPushButton("Export CSV…")
        menu = QMenu(export)
        menu.addAction("This sensor", lambda: self._export(all_sensors=False))
        menu.addAction("All sensors", lambda: self._export(all_sensors=True))
        export.setMenu(menu)
        bottom.addWidget(export)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        lay.addLayout(bottom)
        self.redraw()

    # ------------------------------------------------------------------
    def _set_range(self, seconds: int) -> None:
        self._range = seconds
        self.redraw()

    def _set_keep(self) -> None:
        days = self.keep.currentData()
        try:
            minutes, first = self.recorder.older_than(days)
            agreed = not minutes or self._may_delete(minutes, first)
            if agreed:
                self.recorder.set_keep_days(days)
        except sqlite3.Error as e:                        # locked by another program, read-only, damaged
            agreed = False
            QMessageBox.warning(self, "History", f"The history file could not be changed: {e}.\n\n"
                                                 "Nothing was deleted, and the time to keep it stays as it was.")
        if not agreed:
            with QSignalBlocker(self.keep):
                self.keep.setCurrentIndex(max(0, self.keep.findData(self.keep_days)))
            return
        self.keep_days = days
        self._show_disk()

    def _may_delete(self, minutes: int, first: float) -> bool:
        amount = f"{minutes} minute{'s' * (minutes != 1)}" if minutes < 120 else f"{minutes // 60:,} hours"
        since = time.strftime("%Y-%m-%d", time.localtime(first))
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(
            self, "Delete history",
            f"Delete the sensor history older than {self.keep.currentText()}?\n\n"
            f"That is {amount} of readings of all sensors, the oldest from {since}. This cannot be undone.",
            yes | no, no) == yes

    def _show_disk(self) -> None:
        self.disk.setText(f"   {human_bytes(self.recorder.disk_bytes())} on disk")

    def redraw(self) -> None:
        self._show_disk()
        self.plot.clear()
        rid = self.sensor.currentData()
        meta = self.recorder.sensors.get(rid) if rid else None
        ts, avg, top = self.recorder.series(rid, time.time() - self._range) if meta else ([], [], [])
        self.empty.setVisible(not ts)
        self.plot.setVisible(bool(ts))
        if not ts:
            self.summary.setText(self.sensor.currentText())
            return
        kind = meta[2]
        div, unit = _scale(kind, max(top))
        # break the lines where the monitor was not sampling
        xs, ya, yt = [], [], []
        for i, t in enumerate(ts):
            if i and t - ts[i - 1] > GAP_S:
                xs.append(t - 1)
                ya.append(math.nan)
                yt.append(math.nan)
            xs.append(t)
            ya.append(avg[i] / div)
            yt.append(top[i] / div)
        color = theme.KIND_COLORS.get(kind, theme.ACCENT)
        self.plot.add_line(xs, yt, theme.qcolor(color, 110).name(QColor.NameFormat.HexArgb), 1, "Highest each minute")
        self.plot.add_line(xs, ya, color, 2, "Average")
        self.plot.set_unit(unit)
        now = time.time()
        self.plot.set_x_range(now - self._range * 1.01, now)
        hi = max(range(len(top)), key=top.__getitem__)
        mean = sum(avg) / len(avg)
        when = time.strftime("%a %H:%M", time.localtime(ts[hi]))
        self.summary.setText(f"{self.sensor.currentText()}   ·   average {format_value(kind, mean)}   ·   "
                             f"highest {format_value(kind, top[hi])} on {when}")

    def _export(self, all_sensors: bool) -> None:
        rid = self.sensor.currentData()
        ids = list(self.recorder.sensors) if all_sensors else ([rid] if rid else [])
        if not ids:
            return
        name = "corecycler-monitor-history.csv" if all_sensors else "corecycler-monitor-" + self.sensor.currentText().replace(" · ", "-") \
            .replace(" ", "-").replace("/", "-").lower() + ".csv"
        path, _ = QFileDialog.getSaveFileName(self, "Export history", os.path.join(user_home(), name),
                                              "CSV (*.csv)")
        if path:
            path = str(unique_file(Path(path)))          # never overwrite an existing file
            rows = self.recorder.export_csv(path, time.time() - self._range, ids)
            self.disk.setText(f"   Exported {rows} minutes to {path}")
