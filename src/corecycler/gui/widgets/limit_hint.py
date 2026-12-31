"""Red box and "max N W" beside a power box above the board's known ceiling,
and the same for an Fmax box below the firmware's Fmax floor.

Ceilings come from corecycler.power.board_limits (learned from zensmu clamp
reports), the floor from corecycler.power.fmax_floor; a box with nothing
known stays plain.
"""

from __future__ import annotations

import logging
import weakref

import shiboken6
from PySide6.QtWidgets import QAbstractSpinBox, QFrame, QHBoxLayout, QLabel, QWidget

from corecycler.gui.style import theme
from corecycler.power import board_limits, fmax_floor

log = logging.getLogger(__name__)

_ROWS: weakref.WeakSet[HintRow] = weakref.WeakSet()


class HintRow(QWidget):
    """The spin box with its hint label; use it where the box would go."""

    TIP = "This board caps the limit here; a higher value is clamped to it."

    def __init__(self, spin: QAbstractSpinBox, field: str) -> None:
        super().__init__()
        self.spin = spin
        self.field = field
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        # The red border sits on a frame around the box: a style sheet on the
        # spin box itself replaces its native arrows and breaks them.
        self.frame = QFrame()
        self.frame.setObjectName("limitFrame")
        inner = QHBoxLayout(self.frame)
        inner.setContentsMargins(2, 2, 2, 2)
        inner.addWidget(spin)
        lay.addWidget(self.frame, 1)
        self.hint = QLabel()
        self.hint.setStyleSheet(f"color: {theme.COLOR_FAIL}; font-weight: bold;")
        self.hint.setWordWrap(True)  # a long note wraps instead of widening the form
        self.hint.setToolTip(self.TIP)
        self.hint.hide()
        lay.addWidget(self.hint)
        spin.valueChanged.connect(self.update_hint)
        _ROWS.add(self)
        self.update_hint()

    def text(self) -> str | None:
        cap = board_limits.over(self.field, self.spin.value())
        return None if cap is None else f"max {cap} W"

    def note(self) -> tuple[str, bool] | None:
        """(hint, True for a red warning; False for plain information), or None."""
        text = self.text()
        return None if text is None else (text, True)

    def update_hint(self, *_args) -> None:
        # A box showing "Not set" (a profile field left alone) has no value to judge.
        note = None if getattr(self.spin, "unset", False) else self.note()
        if note is None:
            self.frame.setStyleSheet("")
            self.hint.hide()
            return
        text, severe = note
        if severe:
            self.frame.setStyleSheet(f"#limitFrame {{ border: 2px solid {theme.COLOR_FAIL}; border-radius: 3px; }}")
            self.hint.setStyleSheet(f"color: {theme.COLOR_FAIL}; font-weight: bold;")
        else:
            self.frame.setStyleSheet("")
            self.hint.setStyleSheet(f"color: {theme.COLOR_MUTED};")
        self.hint.setText(text)
        self.hint.show()

    def is_warning(self) -> bool:
        """The hint shows as a red warning (for tests and callers)."""
        return not self.hint.isHidden() and "font-weight: bold" in self.hint.styleSheet()


class FmaxHintRow(HintRow):
    """An Fmax box: below the firmware floor the SMU takes the floor, and the
    app holds the requested clock with a Linux clock limit on every CPU."""

    TIP = (
        "The processor does not take a lower maximum clock (Fmax) than this. For a lower value ZenWatt sets Fmax to "
        "this minimum and lets Linux keep every core at or below the clock you asked for. That limit ends when you "
        "raise Fmax to the minimum or above, on a reset, and after a restart."
    )

    def __init__(self, spin: QAbstractSpinBox, linux_limit: bool = True) -> None:
        self.linux_limit = linux_limit
        super().__init__(spin, fmax_floor.FLOOR_KEY)

    def text(self) -> str | None:
        value = self.spin.value()
        if not value:
            return None
        if self.linux_limit:
            return fmax_floor.hint(value)
        floor = fmax_floor.floor_mhz()
        if floor is None or value >= floor:
            return None
        return f"Firmware floor {floor} MHz; runs at {floor}"


def with_hint(spin: QAbstractSpinBox, field: str) -> HintRow:
    return HintRow(spin, field)


def with_fmax_hint(spin: QAbstractSpinBox, linux_limit: bool = True) -> FmaxHintRow:
    """``linux_limit`` False: the box only sets the SMU Fmax (no Linux limit)."""
    return FmaxHintRow(spin, linux_limit)


def refresh_all() -> None:
    """Re-check every box, e.g. after a write taught a new ceiling."""
    for row in list(_ROWS):
        if not shiboken6.isValid(row) or not shiboken6.isValid(row.spin):
            _ROWS.discard(row)
            continue
        row.update_hint()


# --- iGPU startup cap -------------------------------------------------------

_IGPU_BOOT: list = [None]  # the startup cap status last read (BootStatus or None)


def _read_igpu_boot():
    from corecycler.power.igpu_boot import IgpuBoot

    return IgpuBoot().status()


def set_igpu_boot(boot) -> None:
    """Remember the startup cap status and re-check every box."""
    _IGPU_BOOT[0] = boot
    refresh_all()


def load_igpu_boot() -> None:
    """Read the startup cap status (a file and one systemctl call)."""
    try:
        boot = _read_igpu_boot()
    except Exception as e:  # a hint only: never let it break a tab
        log.info("iGPU startup cap status unreadable: %s", e)
        return
    set_igpu_boot(boot)


class IgpuCapHintRow(HintRow):
    """An iGPU clock box: red while the re-check would set a different value
    back (the corecycler-igpu-clock-check timer); plain text when the re-check
    is off or paused (the value holds until the next sleep or reboot)."""

    TIP = (
        "The enforced iGPU cap is the boot profile's at boot (Power & Clocks > Profiles > Use at boot), then "
        "the cap of each profile applied. systemd applies it after sleep and on its check timer, which sets "
        "any other iGPU max clock back to it."
    )

    def __init__(self, spin: QAbstractSpinBox) -> None:
        super().__init__(spin, "igpu_startup_cap")

    def note(self) -> tuple[str, bool] | None:
        from corecycler.power.igpu_boot import enforced_note

        if not self.spin.isEnabled():  # "Automatic": no value of its own
            return None
        return enforced_note(_IGPU_BOOT[0], int(self.spin.value()))

    def text(self) -> str | None:
        note = self.note()
        return note[0] if note else None


def with_igpu_hint(spin: QAbstractSpinBox) -> IgpuCapHintRow:
    return IgpuCapHintRow(spin)
