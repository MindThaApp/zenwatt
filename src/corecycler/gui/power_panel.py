"""Power & cores page of the Hardware tab: where the package power goes, what limits it, and every core."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler.gui.widgets.fit import fit_to_contents
from corecycler.monitor import hw_view, limits
from corecycler.power import core_limits
from corecycler.vendor.corex.core.model import Kind, Snapshot
from corecycler.vendor.corex.ui import theme as mt


def _w(value: float) -> str:
    return f"{value:.1f} W" if value < 100 else f"{value:.0f} W"


MEMORY_SOC_TIP = (
    "Memory & SoC: everything outside the CPU and GPU cores: memory controller and RAM interface, "
    "internal fabric, caches, display, media and I/O. High while the GPU streams data from RAM, "
    "for example a local language model."
)


class SplitBar(QWidget):
    """Package power as one bar: CPU cores, built-in GPU and the rest, each with its watts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(34)
        self._parts: list[tuple[str, float]] = []

    def set_values(self, split: hw_view.SplitView) -> None:
        self._parts = [("CPU cores", split.cpu_w), ("Built-in GPU", split.gpu_w), ("Memory & SoC", split.rest_w)]
        self.update()

    @staticmethod
    def colors() -> list[str]:
        return [mt.KIND_COLORS[Kind.RATE], mt.KIND_COLORS[Kind.LOAD], mt.KIND_COLORS[Kind.DATA]]

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(mt.PANEL_HI))
        p.drawRoundedRect(rect, 6, 6)
        total = sum(v for _, v in self._parts)
        if total <= 0:
            return
        p.setClipRect(rect)
        x = rect.left()
        for (name, value), color in zip(self._parts, self.colors(), strict=True):
            width = rect.width() * value / total
            seg = QRectF(x, rect.top(), width, rect.height())
            p.setBrush(QColor(color))
            p.drawRect(seg)
            if width > 70:
                p.setPen(Qt.GlobalColor.black if QColor(color).lightness() > 140 else Qt.GlobalColor.white)
                p.drawText(seg, Qt.AlignmentFlag.AlignCenter, f"{name} {_w(value)}")
                p.setPen(Qt.PenStyle.NoPen)
            x += width


class UsageBar(QWidget):
    """A thin bar filled to a fraction (0..1); red when it is at its ceiling."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(12)
        self.setMinimumWidth(120)
        self.fraction = 0.0
        self.hot = False

    def set_fraction(self, fraction: float, hot: bool = False) -> None:
        self.fraction, self.hot = max(0.0, min(1.0, fraction)), hot
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 1.5, -0.5, -1.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(mt.PANEL_HI))
        p.drawRoundedRect(r, 4, 4)
        if self.fraction > 0:
            p.setBrush(QColor(mt.HOT if self.hot else mt.ACCENT))
            p.drawRoundedRect(QRectF(r.left(), r.top(), max(r.width() * self.fraction, 6), r.height()), 4, 4)


class PowerPanel(QScrollArea):
    """Fed with snapshots from the monitor; shows only the parts this machine can provide."""

    COLUMNS = ("Core", "Clock", "Load", "Power")

    def __init__(self, topology=None, parent=None):
        super().__init__(parent)
        self.topology = topology
        self._core_places = core_limits.core_places()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        host.setObjectName("powerHost")
        self.setWidget(host)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        # -- power split
        self.split_card, box = self._card("Where the power goes")
        self.split_bar = SplitBar()
        box.addWidget(self.split_bar)
        self.split_text = QLabel()
        self.split_text.setTextFormat(Qt.TextFormat.RichText)
        box.addWidget(self.split_text)
        lay.addWidget(self.split_card)

        # -- limits
        self.limits_card, box = self._card("Power limits")
        head = QHBoxLayout()
        self.badge = QLabel()
        self.badge.setObjectName("badge")
        head.addWidget(self.badge)
        head.addStretch(1)
        box.addLayout(head)
        self.limit_grid = QGridLayout()
        self.limit_grid.setHorizontalSpacing(12)
        self.limit_grid.setVerticalSpacing(6)
        self.limit_grid.setColumnStretch(1, 1)
        box.addLayout(self.limit_grid)
        self._limit_widgets: dict[str, tuple[QLabel, UsageBar, QLabel]] = {}
        lay.addWidget(self.limits_card)

        # -- cores
        self.cores_card, box = self._card("Cores")
        head = QHBoxLayout()
        self.tctl = QLabel()
        head.addWidget(self.tctl)
        head.addStretch(1)
        box.addLayout(head)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.table.setShowGrid(False)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        fit_to_contents(self.table, "monitor.cores")
        box.addWidget(self.table)
        lay.addWidget(self.cores_card)
        lay.addStretch(1)
        self._load_bars: list[UsageBar] = []
        for card in (self.split_card, self.limits_card):
            card.setVisible(False)
        self.restyle()

    def _card(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 12, 14, 12)
        box.setSpacing(8)
        label = QLabel(title)
        label.setObjectName("cardTitle")
        box.addWidget(label)
        return card, box

    def restyle(self) -> None:
        """Take the monitor's colours again (palette change)."""
        self.setStyleSheet(
            f"QWidget#powerHost {{ background: {mt.BG}; }}"
            f"QFrame#card {{ background: {mt.PANEL}; border: 1px solid {mt.BORDER}; border-radius: 10px; }}"
            f"QFrame#card QLabel {{ background: transparent; color: {mt.TEXT}; }}"
            f"QLabel#cardTitle {{ color: {mt.MUTED}; font-weight: 600; }}"
            f"QLabel#muted {{ color: {mt.MUTED}; }}"
            f"QTableWidget {{ background: {mt.PANEL}; color: {mt.TEXT}; border: none; gridline-color: {mt.BORDER}; "
            f"alternate-background-color: {mt.ALT_ROW}; }}"
            f"QHeaderView::section {{ background: {mt.PANEL}; color: {mt.MUTED}; border: none; "
            f"border-bottom: 1px solid {mt.BORDER}; padding: 4px 8px; font-weight: 600; }}"
        )
        self.table.setAlternatingRowColors(True)
        self._paint_badge(self._badge_kind)
        for bar in (self.split_bar, *self._load_bars):
            bar.update()

    _badge_kind = limits.NONE

    def _paint_badge(self, kind: str) -> None:
        self._badge_kind = kind
        color = {limits.HEAT: mt.HOT, limits.POWER: mt.WARN}.get(kind, mt.ACCENT)
        self.badge.setStyleSheet(
            f"QLabel#badge {{ color: {color}; border: 1px solid {color}; border-radius: 9px; "
            f"padding: 2px 12px; font-weight: 600; background: transparent; }}"
        )

    # ------------------------------------------------------------------
    def refresh(self, snap: Snapshot) -> None:
        self._refresh_split(snap)
        self._refresh_limits(snap)
        self._refresh_cores(snap)

    def _refresh_split(self, snap: Snapshot) -> None:
        split = hw_view.split_view(snap)
        self.split_card.setVisible(split is not None)
        if split is None:
            return
        self.split_bar.set_values(split)
        names = (
            f"CPU cores {_w(split.cpu_w)}",
            f"Built-in GPU {_w(split.gpu_w)}",
            f"Memory &amp; SoC {_w(split.rest_w)}",
        )
        legend = "&nbsp;&nbsp;&nbsp;".join(
            f"<span style='color:{c}'>&#9632;</span> {n}" for c, n in zip(SplitBar.colors(), names, strict=True)
        )
        self.split_text.setText(f"<b>Package {_w(split.package_w)}</b> &nbsp;=&nbsp; {legend}")
        self.split_text.setToolTip(MEMORY_SOC_TIP)
        self.split_bar.setToolTip(MEMORY_SOC_TIP)

    def _refresh_limits(self, snap: Snapshot) -> None:
        rows = hw_view.limit_rows(snap)
        self.limits_card.setVisible(bool(rows))
        if not rows:
            return
        state = limits.limit_state(rows, hw_view.find_tctl(snap))
        self.badge.setText(state.text)
        self.badge.setToolTip(state.detail)
        self._paint_badge(state.kind)
        for i, row in enumerate(rows):
            if row.key not in self._limit_widgets:
                name, bar, text = QLabel(), UsageBar(), QLabel()
                text.setMinimumWidth(130)
                text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.limit_grid.addWidget(name, i, 0)
                self.limit_grid.addWidget(bar, i, 1)
                self.limit_grid.addWidget(text, i, 2)
                self._limit_widgets[row.key] = (name, bar, text)
                self._load_bars.append(bar)
            name, bar, text = self._limit_widgets[row.key]
            name.setText(row.label)
            text.setText(f"{_w(row.value_w)} of {_w(row.limit_w)}")
            bar.set_fraction(row.used, row.at_limit())

    def _refresh_cores(self, snap: Snapshot) -> None:
        rows = hw_view.core_rows(snap, self.topology, self._core_places)
        self.cores_card.setVisible(bool(rows))
        tctl = hw_view.find_tctl(snap)
        self.tctl.setText(f"Tctl  {tctl:.0f} °C" if tctl is not None else "")
        if not rows:
            return
        if self.table.rowCount() != len(rows):
            self.table.setRowCount(len(rows))
            for r in range(len(rows)):
                self.table.setRowHeight(r, 28)
        for r, row in enumerate(rows):
            cells = (
                f"Core {row.core_id}",
                f"{row.clock_mhz / 1000:.2f} GHz" if row.clock_mhz is not None else "-",
                f"{row.load_pct:.0f} %" if row.load_pct is not None else "-",
                _w(row.power_w) if row.power_w is not None else "-",
            )
            for c, text in enumerate(cells):
                item = self.table.item(r, c)
                if item is None:
                    item = QTableWidgetItem()
                    item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                    self.table.setItem(r, c, item)
                item.setText(text)
