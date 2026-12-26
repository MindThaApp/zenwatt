"""Visual per-core grid widget — CCD-aware vertical layout showing test status."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.style import duration_str, font_mono, phase_label, scheduler_phase_label, state_label, theme

if TYPE_CHECKING:
    from corecycler.engine.scheduler import CoreTestStatus
    from corecycler.engine.topology import CPUTopology

CELL_HEIGHT_NORMAL = 22
CELL_HEIGHT_ACTIVE = 38

_STATUS_WIDTH = 92
_TIME_WIDTH = 48
_HEADER_WIDTH = 32
BASE_WIDTH = 200  # the list width these sizes are made for; a wider list shows larger text
MAX_SCALE = 1.6


class CoreCell(QWidget):
    """Single core display cell — fixed slots so text never shifts or clips."""

    def __init__(self, core_id: int, ccd: int | None = None, has_vcache: bool = False) -> None:
        super().__init__()
        self.core_id = core_id
        self.ccd = ccd
        self.has_vcache = has_vcache
        self._state = "pending"
        self._scheduler_phase = ""
        self._tuner_phase: str | None = None
        self._co_offset: int | None = None
        self._errors: int = 0
        self._elapsed: float = 0
        self._scale = 1.0

        self.setFixedHeight(CELL_HEIGHT_NORMAL)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 1, 4, 1)
        outer.setSpacing(0)

        row1 = QHBoxLayout()
        row1.setSpacing(0)

        header = f"C{core_id}"
        if has_vcache:
            header += "V"

        self._header_label = QLabel(header)
        self._header_label.setFont(font_mono(8, bold=True))
        self._header_label.setFixedWidth(_HEADER_WIDTH)
        self._header_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._header_label)

        self._status_label = QLabel(state_label("pending"))
        self._status_label.setFont(font_mono(7))
        self._status_label.setFixedWidth(_STATUS_WIDTH)
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._status_label)

        self._detail_label = QLabel("")
        self._detail_label.setFont(font_mono(7))
        self._detail_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._detail_label, 1)

        self._time_label = QLabel("")
        self._time_label.setFont(font_mono(7))
        self._time_label.setFixedWidth(_TIME_WIDTH)
        self._time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._time_label)

        outer.addLayout(row1)

        self._telemetry_label = QLabel("")
        self._telemetry_label.setFont(font_mono(7))
        self._telemetry_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._telemetry_label.setVisible(False)
        outer.addWidget(self._telemetry_label)

        self._apply_state_style()

    def set_scale(self, scale: float) -> None:
        """Text and row height for a wider list."""
        if scale == self._scale:
            return
        self._scale = scale
        self._header_label.setFont(font_mono(round(8 * scale), bold=True))
        for label in (self._status_label, self._detail_label, self._time_label, self._telemetry_label):
            label.setFont(font_mono(round(7 * scale)))
        self._header_label.setFixedWidth(round(_HEADER_WIDTH * scale))
        self._status_label.setFixedWidth(round(_STATUS_WIDTH * scale))
        self._time_label.setFixedWidth(round(_TIME_WIDTH * scale))
        height = CELL_HEIGHT_ACTIVE if self._state == "testing" else CELL_HEIGHT_NORMAL
        self.setFixedHeight(round(height * scale))

    def _refresh_labels(self) -> None:
        if self._tuner_phase:
            text = phase_label(self._tuner_phase)
        elif self._state == "testing" and self._scheduler_phase:
            text = scheduler_phase_label(self._scheduler_phase)
        else:
            text = state_label(self._state)
        if self._errors > 0:
            text += f" ({self._errors}e)"
        self._status_label.setText(text)
        self._time_label.setText(duration_str(self._elapsed) if self._elapsed > 0 else "")
        self._detail_label.setText(f"CO:{self._co_offset}" if self._co_offset is not None else "")

    def update_status(self, status: CoreTestStatus) -> None:
        self._errors = status.errors
        self._elapsed = status.elapsed_seconds
        self._scheduler_phase = status.current_phase or ""

        prev_state = self._state
        if status.state == "passed" and status.errors > 0:
            self._state = "warned"
        else:
            self._state = status.state

        self._refresh_labels()

        if self._state == "testing" and prev_state != "testing":
            self.setFixedHeight(round(CELL_HEIGHT_ACTIVE * self._scale))
            self._telemetry_label.setVisible(True)
        elif self._state != "testing" and prev_state == "testing":
            self.setFixedHeight(round(CELL_HEIGHT_NORMAL * self._scale))
            self._telemetry_label.setVisible(False)
            self._telemetry_label.setText("")

        self._apply_state_style()

    def update_telemetry(
        self,
        freq_mhz: float = 0,
        temp_c: float = 0,
        vcore_v: float | None = None,
        stretch_pct: float | None = None,
        co_offset: int | None = None,
        tuner_phase: str | None = None,
        watts: float | None = None,
    ) -> None:
        # Live readings must not wipe the tuner's CO/phase shown in the cell.
        if co_offset is not None:
            self._co_offset = co_offset
        if tuner_phase is not None:
            self._tuner_phase = tuner_phase
        self._refresh_labels()

        if self._state in ("testing", "queued", "backoff"):
            parts = []
            if freq_mhz > 0:
                parts.append(f"{freq_mhz:.0f}MHz")
            if stretch_pct is not None:
                parts.append(f"S:{stretch_pct:.1f}%")
            if temp_c > 0:
                parts.append(f"{temp_c:.0f}C")
            if watts is not None and watts > 0:
                parts.append(f"{watts:.1f}W")
            if vcore_v is not None:
                parts.append(f"{vcore_v:.4f}V")
            self._telemetry_label.setText("  ".join(parts))

    def _apply_state_style(self) -> None:
        bg, fg, border = theme.STATE_COLORS.get(self._state, theme.STATE_COLORS["pending"])
        border_width = "2px" if self._state in ("testing", "failed", "warned") else "1px"
        testing = self._state == "testing"
        left_bar = f" border-left: 5px solid {theme.COLOR_ACTIVE};" if testing else ""
        weight = "bold" if testing else "normal"
        self.setStyleSheet(
            f"CoreCell {{ background-color: {bg}; border: {border_width} solid {border};{left_bar} "
            f"border-radius: 3px; }}"
            f" QLabel {{ color: {fg}; background: transparent; font-weight: {weight}; }}"
        )


class CoreGridWidget(QWidget):
    """Vertical list of CoreCells grouped by CCD."""

    tested_only_changed = Signal(bool)
    status_changed = Signal()

    def __init__(self, topology: CPUTopology | None = None, tested_only: bool = False) -> None:
        super().__init__()
        self._cells: dict[int, CoreCell] = {}
        self._ccd_headers: dict[int, QLabel] = {}
        self._tested_only = tested_only

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)

        bar = QHBoxLayout()
        bar.setSpacing(2)
        self._all_btn = self._mode_button(
            "All cores", QStyle.StandardPixmap.SP_FileDialogListView, "Show every core in the list"
        )
        self._tested_btn = self._mode_button(
            "Tested core", QStyle.StandardPixmap.SP_ArrowRight, "Show only the core being tested (all cores when idle)"
        )
        group = QButtonGroup(self)
        group.setExclusive(True)
        for btn in (self._all_btn, self._tested_btn):
            group.addButton(btn)
            bar.addWidget(btn)
        (self._tested_btn if tested_only else self._all_btn).setChecked(True)
        self._tested_btn.toggled.connect(self.set_tested_only)
        outer.addLayout(bar)

        body = QWidget()
        outer.addWidget(body)
        self._layout = QVBoxLayout(body)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(1)

        if topology:
            self.set_topology(topology)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_scale()

    def _apply_scale(self) -> None:
        scale = max(1.0, min(MAX_SCALE, self.width() / BASE_WIDTH))
        for cell in self._cells.values():
            cell.set_scale(scale)

    def _mode_button(self, text: str, icon: QStyle.StandardPixmap, tip: str) -> QPushButton:
        btn = QPushButton(self.style().standardIcon(icon), text)
        btn.setCheckable(True)
        btn.setToolTip(tip)
        btn.setAccessibleDescription(tip)
        btn.setFont(font_mono(7))
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return btn

    @property
    def tested_only(self) -> bool:
        return self._tested_only

    def set_tested_only(self, enabled: bool) -> None:
        enabled = bool(enabled)
        (self._tested_btn if enabled else self._all_btn).setChecked(True)
        if enabled == self._tested_only:
            return
        self._tested_only = enabled
        self._apply_filter()
        self.tested_only_changed.emit(enabled)

    def _apply_filter(self) -> None:
        """In tested-only mode show just the testing core and its CCD header."""
        testing = next((c for c in self._cells.values() if c._state == "testing"), None)
        focus = self._tested_only and testing is not None
        for cell in self._cells.values():
            cell.setVisible(not focus or cell is testing)
        for ccd, header in self._ccd_headers.items():
            header.setVisible(not focus or ccd == testing.ccd)

    def set_topology(self, topology: CPUTopology) -> None:
        """Rebuild the vertical list from CPU topology."""
        for cell in self._cells.values():
            cell.deleteLater()
        self._cells.clear()
        self._ccd_headers.clear()

        while self._layout.count():
            item = self._layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())

        ccd_groups: dict[int, list[int]] = {}
        for core in sorted(topology.cores.values(), key=lambda c: c.core_id):
            ccd = core.ccd if core.ccd is not None else 0
            ccd_groups.setdefault(ccd, []).append(core.core_id)

        for ccd_idx in sorted(ccd_groups.keys()):
            core_ids = ccd_groups[ccd_idx]

            has_vcache = any(topology.cores[cid].has_vcache for cid in core_ids if cid in topology.cores)
            vcache_str = " (V-Cache)" if has_vcache else ""
            ccd_label = QLabel(f"CCD {ccd_idx}{vcache_str}")
            ccd_label.setFont(font_mono(8, bold=True))
            ccd_label.setStyleSheet(f"color: {theme.COLOR_TEXT_DIM}; padding: 1px 4px;")
            ccd_label.setFixedHeight(18)
            self._ccd_headers[ccd_idx] = ccd_label
            self._layout.addWidget(ccd_label)

            for core_id in core_ids:
                core_info = topology.cores.get(core_id)
                cell = CoreCell(
                    core_id=core_id,
                    ccd=ccd_idx,
                    has_vcache=core_info.has_vcache if core_info else False,
                )
                self._cells[core_id] = cell
                self._layout.addWidget(cell)

        self._layout.addStretch()
        self._apply_scale()
        self._apply_filter()

    def update_core_status(self, core_id: int, status: CoreTestStatus) -> None:
        cell = self._cells.get(core_id)
        if cell:
            cell.update_status(status)
            self._apply_filter()
            self.status_changed.emit()

    def has_results(self) -> bool:
        """True when any core is past 'pending' (running, passed, failed ...)."""
        return any(cell._state != "pending" for cell in self._cells.values())

    def update_core_telemetry(
        self,
        core_id: int,
        freq_mhz: float = 0,
        temp_c: float = 0,
        vcore_v: float | None = None,
        stretch_pct: float | None = None,
        co_offset: int | None = None,
        tuner_phase: str | None = None,
        watts: float | None = None,
    ) -> None:
        cell = self._cells.get(core_id)
        if cell:
            cell.update_telemetry(freq_mhz, temp_c, vcore_v, stretch_pct, co_offset, tuner_phase, watts)

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())
