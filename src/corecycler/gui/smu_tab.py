"""SMU / Curve Optimizer tab — read/write per-core CO offsets."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler import access
from corecycler.config.paths import user_home
from corecycler.config.settings import trust_forced_by_env
from corecycler.gui import access_dialog
from corecycler.gui.style import theme
from corecycler.gui.widgets.columns import resizable_columns
from corecycler.gui.widgets.fit import fit_to_contents, page_layout
from corecycler.gui.widgets.folded_table import FoldedTable
from corecycler.profiles.results import find_result, list_results
from corecycler.smu.commands import SMUCommandSet, detect_generation, get_commands
from corecycler.smu.driver import CO_RESETS, RyzenSMU, core_map_blocked
from corecycler.tuner.cores_before import users_choice

if TYPE_CHECKING:
    from corecycler.engine.topology import CPUTopology

DRIVER_CHECK_MS = 2000


DRY_RUN_TIP = "When checked, CO writes are logged but NOT applied to hardware"


class SMUTab(QWidget):
    """Curve Optimizer read/write interface."""

    # (trust CO writes, re-apply minutes) changed by the user
    trust_options_changed = Signal(bool, int)

    def __init__(self, topology: CPUTopology | None = None) -> None:
        super().__init__()
        self._topology = topology
        self._smu: RyzenSMU | None = None
        self._nothing_read = False  # the driver is loaded but gave no value at the last read
        self._commands: SMUCommandSet | None = None
        self._tuner_active = False
        self._driver_lost = False
        self._status_before = ("", "")
        self._driver_timer = QTimer(self)
        self._driver_timer.timeout.connect(self._check_driver)
        self._setup_ui()

        if topology:
            self.set_topology(topology)

    @property
    def smu(self) -> RyzenSMU | None:
        """Expose the SMU driver instance for external use (e.g. history logger)."""
        return self._smu

    def _setup_ui(self) -> None:
        layout = page_layout(self, (9, 9, 9, 9))

        # profile banner (shown when CO offsets are loaded from a tuner session)
        self._profile_banner = QLabel("")
        self._profile_banner.setStyleSheet(
            f"background: {theme.BG_SELECTED}; color: {theme.COLOR_ON_SELECTED}; "
            f"padding: 8px; border-radius: 4px; font: 11px monospace;"
        )
        self._profile_banner.setVisible(False)
        layout.addWidget(self._profile_banner)

        # status bar
        status_group = QGroupBox("SMU Status")
        status_layout = QHBoxLayout(status_group)

        self._status_label = QLabel("Checking ryzen_smu driver...")
        self._status_label.setWordWrap(True)
        self._status_label.setFont(QFont("monospace", 10))
        status_layout.addWidget(self._status_label)

        self._gen_label = QLabel("")
        self._gen_label.setFont(QFont("monospace", 9))
        status_layout.addWidget(self._gen_label)

        self._range_label = QLabel("")
        self._range_label.setFont(QFont("monospace", 9))
        status_layout.addWidget(self._range_label)

        layout.addWidget(status_group)

        # CO table
        co_group = QGroupBox("Per-Core Curve Optimizer Offsets")
        co_layout = QVBoxLayout(co_group)

        self._table = FoldedTable()
        self._table.setColumnCount(5)
        self._table.setHorizontalHeaderLabels(["Core", "CCD", "Current CO", "New CO", "Apply"])
        resizable_columns(self._table)
        self._table.setAlternatingRowColors(True)
        fit_to_contents(self._table, "co.cores")
        co_layout.addWidget(self._table)

        # bulk actions
        bulk_layout = QHBoxLayout()

        self._read_all_btn = QPushButton("Read All CO")
        self._read_all_btn.clicked.connect(self._read_all_co)
        bulk_layout.addWidget(self._read_all_btn)

        self._apply_all_btn = QPushButton("Apply All New Values")
        self._apply_all_btn.clicked.connect(self._apply_all_co)
        bulk_layout.addWidget(self._apply_all_btn)

        self._reset_btn = QPushButton("Reset All to 0")
        self._reset_btn.clicked.connect(self._reset_all_co)
        bulk_layout.addWidget(self._reset_btn)

        co_layout.addLayout(bulk_layout)

        # backup / restore / dry-run row
        safety_layout = QHBoxLayout()

        self._backup_btn = QPushButton("Backup Current CO")
        self._backup_btn.setToolTip("Save current CO values so they can be restored later this session")
        self._backup_btn.clicked.connect(self._backup_co)
        safety_layout.addWidget(self._backup_btn)

        self._restore_btn = QPushButton("Restore Backup")
        self._restore_btn.setToolTip("Restore CO values from the most recent backup")
        self._restore_btn.clicked.connect(self._restore_co)
        self._restore_btn.setEnabled(False)
        safety_layout.addWidget(self._restore_btn)

        self._dry_run_cb = QCheckBox("Dry Run")
        self._dry_run_cb.setToolTip(DRY_RUN_TIP)
        self._dry_run_cb.toggled.connect(self._on_dry_run_toggled)
        safety_layout.addWidget(self._dry_run_cb)

        co_layout.addLayout(safety_layout)

        # trust-writes row (CPUs whose CO read-back is unsupported)
        trust_layout = QHBoxLayout()

        self._trust_cb = QCheckBox("Trust CO writes (read-back unsupported on this CPU)")
        self._trust_cb.setToolTip(
            "Take a Curve Optimizer value that the processor accepts as set, without reading it back.\n"
            "Only for processors that report wrong values (e.g. Strix Halo). The values shown are then\n"
            "the last ones ZenWatt sent since the PC started: assumed, not verified."
        )
        self._trust_tip = self._trust_cb.toolTip()
        self._show_forced_trust()
        trust_layout.addWidget(self._trust_cb)

        trust_layout.addWidget(QLabel("Re-apply every:"))
        self._reapply_spin = QSpinBox()
        self._reapply_spin.setRange(0, 1440)
        self._reapply_spin.setSuffix(" min")
        self._reapply_spin.setSpecialValueText("Off")
        self._reapply_spin.setToolTip(
            "In trust mode, re-send the written CO values every N minutes while ZenWatt is open (Off = never)"
        )
        self._reapply_spin.valueChanged.connect(self._on_reapply_changed)
        trust_layout.addWidget(self._reapply_spin)
        self._trust_cb.toggled.connect(self._on_trust_toggled)
        trust_layout.addStretch()

        co_layout.addLayout(trust_layout)

        # CO Profile save/load row
        profile_layout = QHBoxLayout()

        save_co_btn = QPushButton("Save CO Profile")
        save_co_btn.setToolTip("Save all New CO values to a JSON file")
        save_co_btn.clicked.connect(self._save_co_profile)
        profile_layout.addWidget(save_co_btn)

        load_co_btn = QPushButton("Load CO Profile")
        load_co_btn.setToolTip("Load CO values from a JSON file into the New CO column")
        load_co_btn.clicked.connect(self._load_co_profile)
        profile_layout.addWidget(load_co_btn)

        result_btn = QPushButton("Load tuning result")
        result_btn.setToolTip("Fill the New CO column from a saved tuning result (nothing is written yet)")
        result_btn.clicked.connect(
            lambda: self._build_result_menu().exec(result_btn.mapToGlobal(result_btn.rect().bottomLeft()))
        )
        profile_layout.addWidget(result_btn)

        co_layout.addLayout(profile_layout)

        # warning
        warn = QLabel(
            "\u26a0 CO offsets set via SMU are VOLATILE \u2014 they "
            f"{CO_RESETS}. "
            "Use BIOS for persistent values. Requires ryzen_smu kernel module and root access."
        )
        warn.setWordWrap(True)
        warn.setStyleSheet(f"color: {theme.COLOR_ORANGE}; padding: 8px;")
        co_layout.addWidget(warn)

        self._slept_note = QLabel("Set before the PC slept. Sleep may have reset them: apply them again to be sure.")
        self._slept_note.setWordWrap(True)
        self._slept_note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._slept_note.setStyleSheet(f"color: {theme.COLOR_ORANGE};")
        self._slept_note.hide()
        co_layout.insertWidget(1, self._slept_note)

        layout.addWidget(co_group)
        layout.addStretch(1)

        self._spinboxes: dict[int, QSpinBox] = {}  # core_id -> spinbox

    def set_topology(self, topology: CPUTopology) -> None:
        self._topology = topology

        # detect CPU generation and get commands
        gen = detect_generation(topology.family, topology.model, topology.model_name)
        self._commands = get_commands(gen)

        smu_available = self._commands is not None and RyzenSMU.is_available()
        has_co = self._commands is not None and self._commands.has_co

        if smu_available and has_co:
            self._smu = RyzenSMU(
                self._commands,
                dry_run=self._dry_run_cb.isChecked(),
                trust_writes=self._trust_cb.isChecked(),
            )
            self._smu.set_topology(topology)
            map_err = core_map_blocked(self._smu)
            if map_err is not None:
                self._status_label.setText("ryzen_smu: Connected (per-core CO unavailable)")
                self._status_label.setStyleSheet(f"color: {theme.COLOR_ORANGE};")
                self._status_label.setToolTip(map_err)
                self._gen_label.setText(f"Generation: {gen.name}")
                self._range_label.setText(f"CO disabled: {map_err}")
                self._range_label.setWordWrap(True)
            else:
                self._status_label.setText("ryzen_smu: Connected")
                self._status_label.setStyleSheet(f"color: {theme.COLOR_PASS};")
                self._gen_label.setText(f"Generation: {gen.name}")
                co_min, co_max = self._commands.co_range
                self._range_label.setText(f"CO Range: [{co_min}, {co_max}]")
        elif smu_available and not has_co:
            self._smu = RyzenSMU(
                self._commands,
                dry_run=self._dry_run_cb.isChecked(),
                trust_writes=self._trust_cb.isChecked(),
            )
            self._smu.set_topology(topology)
            self._status_label.setText("ryzen_smu: Connected (no CO support)")
            self._status_label.setStyleSheet(f"color: {theme.COLOR_ORANGE};")
            self._gen_label.setText(f"Generation: {gen.name}")
            self._range_label.setText("CO: Not supported on this generation")
        elif self._commands:
            self._status_label.setText("ryzen_smu: Driver not loaded")
            self._status_label.setStyleSheet(f"color: {theme.COLOR_FAIL};")
            self._gen_label.setText(f"Generation: {gen.name}")
        else:
            self._status_label.setText(f"Unsupported CPU generation: {gen.name}")
            self._status_label.setStyleSheet(f"color: {theme.COLOR_ORANGE};")

        # Disable CO buttons if SMU is not available, the generation lacks CO,
        # or the core map could not be discovered (writes would refuse anyway).
        co_available = smu_available and has_co and core_map_blocked(self._smu) is None
        self._apply_all_btn.setEnabled(co_available)
        self._reset_btn.setEnabled(co_available)
        self._backup_btn.setEnabled(co_available)
        self._restore_btn.setEnabled(False)  # no backup yet

        self._populate_table()

    def _populate_table(self) -> None:
        if not self._topology:
            return

        smu_available = self._smu is not None and core_map_blocked(self._smu) is None

        cores = sorted(self._topology.cores.values(), key=lambda c: c.core_id)
        self._table.setRowCount(len(cores))
        self._spinboxes.clear()

        co_min = self._commands.co_range[0] if self._commands else -30
        co_max = self._commands.co_range[1] if self._commands else 30

        for row, core in enumerate(cores):
            self._table.setItem(row, 0, _item(str(core.core_id)))
            self._table.setItem(row, 1, _item(str(core.ccd) if core.ccd is not None else "-"))
            self._table.setItem(row, 2, _item("--"))  # current CO, read later

            spin = QSpinBox()
            spin.setRange(co_min, co_max)
            spin.setValue(0)
            self._spinboxes[core.core_id] = spin
            self._table.setCellWidget(row, 3, spin)

            apply_btn = QPushButton("Apply")
            apply_btn.setEnabled(smu_available)
            apply_btn.clicked.connect(lambda checked, cid=core.core_id: self._apply_single(cid))
            self._table.setCellWidget(row, 4, apply_btn)

        # auto-read if SMU available
        if self._smu:
            self._read_all_co()

    # ------------------------------------------------------------------
    # Dry-run toggle
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Trust-writes mode
    # ------------------------------------------------------------------

    @property
    def trust_writes(self) -> bool:
        return self._trust_cb.isChecked()

    @property
    def reapply_minutes(self) -> int:
        return self._reapply_spin.value()

    def set_trust_options(self, enabled: bool, minutes: int) -> None:
        """Apply saved trust-mode options without emitting a change."""
        self._trust_cb.blockSignals(True)
        self._reapply_spin.blockSignals(True)
        self._trust_cb.setChecked(enabled)
        self._reapply_spin.setValue(max(0, minutes))
        self._show_forced_trust()
        self._trust_cb.blockSignals(False)
        self._reapply_spin.blockSignals(False)
        self._apply_trust(self._trust_cb.isChecked())

    def _show_forced_trust(self) -> None:
        """The launcher forces trust mode: show it on and locked."""
        forced = trust_forced_by_env()
        if forced:
            self._trust_cb.setChecked(True)
        self._trust_cb.setEnabled(not forced)
        self._trust_cb.setToolTip(
            "Forced on by the launcher (CORECYCLER_TRUST_CO_WRITES)" if forced else self._trust_tip
        )

    def _apply_trust(self, enabled: bool) -> None:
        if self._smu:
            self._smu.trust_writes = enabled

    def _on_trust_toggled(self, checked: bool) -> None:
        self._apply_trust(checked)
        self.trust_options_changed.emit(checked, self._reapply_spin.value())

    def _on_reapply_changed(self, minutes: int) -> None:
        self.trust_options_changed.emit(self._trust_cb.isChecked(), minutes)

    def _on_dry_run_toggled(self, checked: bool) -> None:
        if self._smu:
            self._smu.dry_run = checked

        # visual feedback on write buttons
        dry_style = (
            f"QPushButton {{ border: 2px dashed {theme.COLOR_ORANGE}; color: {theme.COLOR_ORANGE}; }}"
            if checked
            else ""
        )
        self._apply_all_btn.setStyleSheet(dry_style)
        self._reset_btn.setStyleSheet(dry_style)
        self._apply_all_btn.setText("Apply All [DRY]" if checked else "Apply All New Values")
        self._reset_btn.setText("Reset All [DRY]" if checked else "Reset All to 0")

    # ------------------------------------------------------------------
    # Confirmation dialog (shared by all write paths)
    # ------------------------------------------------------------------

    def _confirm_co_write(self, detail: str) -> bool:
        """Show a confirmation dialog before any CO write.

        Returns True if the user confirmed, False otherwise.
        """
        dry_tag = " [DRY RUN — no actual write]" if self._dry_run_cb.isChecked() else ""
        reply = QMessageBox.warning(
            self,
            f"Confirm CO Write{dry_tag}",
            f"{detail}\n\n"
            "This will modify CPU voltage curve settings via the SMU.\n"
            f"  \u2022 Values are VOLATILE. They {CO_RESETS}.\n"
            "  \u2022 Your BIOS PBO settings are NOT affected.\n"
            "  \u2022 Incorrect values may cause instability until next reboot.\n\n"
            "Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------
    # Read / Write actions
    # ------------------------------------------------------------------

    def _driver_loaded(self) -> bool:
        """Whether the driver is still there; the page follows when it goes or comes back."""
        if self._smu is None:
            return False
        loaded = bool(self._smu.is_available(self._smu.sysfs))
        if loaded == self._driver_lost:
            self._driver_lost = not loaded
            if loaded:
                self._status_label.setText(self._status_before[0])
                self._status_label.setStyleSheet(self._status_before[1])
            else:
                self._status_before = (self._status_label.text(), self._status_label.styleSheet())
                self._status_label.setText("ryzen_smu: Driver not loaded")
                self._status_label.setStyleSheet(f"color: {theme.COLOR_FAIL};")
                for row in range(self._table.rowCount()):
                    self._table.setItem(row, 2, _item("--"))
            self._sync_write_buttons()
        return loaded

    def _check_driver(self) -> None:
        was_lost = self._driver_lost
        if self._driver_loaded() and was_lost:
            self._read_all_co()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._check_driver()
        self._driver_timer.start(DRIVER_CHECK_MS)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._driver_timer.stop()

    def _co_usable(self) -> bool:
        return (
            self._smu is not None
            and not self._driver_lost
            and self._commands is not None
            and self._commands.has_co
            and core_map_blocked(self._smu) is None
        )

    def _sync_write_buttons(self) -> None:
        usable = self._co_usable()
        write = usable and not self._tuner_active
        self._apply_all_btn.setEnabled(write)
        self._reset_btn.setEnabled(write)
        self._backup_btn.setEnabled(usable)
        self._restore_btn.setEnabled(write and self._smu.has_backup())
        for row in range(self._table.rowCount()):
            button = self._table.cellWidget(row, 4)
            if button is not None:
                button.setEnabled(write)

    def _driver_or_warn(self) -> bool:
        if self._driver_loaded():
            return True
        QMessageBox.warning(self, "Error", "The ryzen_smu driver is not loaded, so nothing was changed.")
        return False

    def _read_all_co(self) -> None:
        if not self._smu or not self._topology or not self._driver_loaded():
            return
        if core_map_blocked(self._smu) is not None:
            return

        max_retries = 2
        rows = self._core_row_map()
        first = self._smu.get_co_offsets(rows)  # one batch through the helper
        any_read = any(v is not None for v in first.values())
        # Without read-back these are the last values written, not what the chip holds.
        self._slept_note.setVisible(self._smu.trust_writes is True and self._smu.co_from_before_sleep() is True)
        for core_id, row in rows.items():
            val = first.get(core_id)
            # retry individually on failure, unless none could be read at all
            if val is None and any_read:
                for _ in range(max_retries):
                    val = self._smu.get_co_offset(core_id)
                    if val is not None:
                        break
            text = str(val) if val is not None else "ERR"
            self._table.setItem(row, 2, _item(text))
            if val is not None and core_id in self._spinboxes:
                self._spinboxes[core_id].setValue(val)

        if self._commands is not None and self._commands.has_co:
            self._show_reading(any_read or not rows)

    def _show_reading(self, works: bool) -> None:
        """A loaded driver that gives no values is not called connected."""
        if works:
            if self._nothing_read:
                self._status_label.setText("ryzen_smu: Connected")
                self._status_label.setStyleSheet(f"color: {theme.COLOR_PASS};")
                self._status_label.setToolTip("")
            self._nothing_read = False
            return
        self._nothing_read = True
        ok, why = self._smu.check_writable()
        if ok:
            reason = "Loaded, but it gave no Curve Optimizer values"
        else:
            state = access.detect()
            reason = why if state.ready else state.summary
        self._status_label.setText(f"ryzen_smu: {reason}")
        self._status_label.setStyleSheet(f"color: {theme.COLOR_ORANGE};")
        self._status_label.setToolTip(why if not ok else "")

    def _apply_single(self, core_id: int) -> None:
        if not access_dialog.ensure_access(self, "write Curve Optimizer values"):
            return
        if not self._smu:
            QMessageBox.warning(self, "Error", "ryzen_smu driver not available")
            return
        if not self._driver_or_warn():
            return
        if self._tuner_active:
            QMessageBox.warning(
                self,
                "Tuner Running",
                "The auto-tuner owns the SMU right now — CO writes are locked until it stops.",
            )
            return

        spin = self._spinboxes.get(core_id)
        if not spin:
            return

        value = spin.value()

        if not self._confirm_co_write(f"Set core {core_id} CO offset to {value}."):
            return

        success = self._smu.set_co_offset(core_id, value)
        if success:
            users_choice(self._smu, [core_id])  # the user's own choice now
            row = self._core_row_map().get(core_id)
            if row is not None:
                self._table.setItem(row, 2, _item(str(value)))
        else:
            QMessageBox.warning(self, "Error", f"Failed to set CO for core {core_id}")

    def _apply_all_co(self) -> None:
        if not access_dialog.ensure_access(self, "write Curve Optimizer values"):
            return
        if not self._smu:
            QMessageBox.warning(self, "Error", "ryzen_smu driver not available")
            return
        if not self._driver_or_warn():
            return
        if self._tuner_active:
            QMessageBox.warning(
                self,
                "Tuner Running",
                "The auto-tuner owns the SMU right now — CO writes are locked until it stops.",
            )
            return

        summary = ", ".join(f"C{cid}={spin.value()}" for cid, spin in sorted(self._spinboxes.items()))
        if not self._confirm_co_write(f"Apply CO offsets to all cores:\n{summary}"):
            return

        self._apply_all_btn.setEnabled(False)
        self._reset_btn.setEnabled(False)
        try:
            failed = self._smu.set_co_offsets({core_id: spin.value() for core_id, spin in self._spinboxes.items()})
            users_choice(self._smu, set(self._spinboxes) - set(failed))  # the user's own choice now

            if failed:
                QMessageBox.warning(self, "Error", f"Failed to set CO for cores: {failed}")
            else:
                self._read_all_co()
                self._profile_banner.setVisible(False)
        finally:
            self._sync_write_buttons()

    def _reset_all_co(self) -> None:
        if not self._smu:
            return
        if not access_dialog.ensure_access(self, "write Curve Optimizer values") or not self._driver_or_warn():
            return
        if self._tuner_active:
            QMessageBox.warning(
                self,
                "Tuner Running",
                "The auto-tuner owns the SMU right now — CO writes are locked until it stops.",
            )
            return

        if not self._confirm_co_write("Reset all Curve Optimizer offsets to 0."):
            return

        self._apply_all_btn.setEnabled(False)
        self._reset_btn.setEnabled(False)
        try:
            if self._smu.reset_all_co():
                users_choice(self._smu, self._spinboxes)
                self._read_all_co()
            else:
                # manual reset: set each core to 0
                failed = self._smu.set_co_offsets(dict.fromkeys(self._spinboxes, 0))
                users_choice(self._smu, set(self._spinboxes) - set(failed))
                self._read_all_co()
                if failed:
                    QMessageBox.warning(self, "Error", f"Failed to reset CO for cores: {failed}")
        finally:
            self._sync_write_buttons()

    # ------------------------------------------------------------------
    # Backup / Restore
    # ------------------------------------------------------------------

    def _backup_co(self) -> None:
        if not self._smu or not self._topology:
            return

        if not access_dialog.ensure_access(self, "read Curve Optimizer values") or not self._driver_or_warn():
            return

        num_cores = len(self._topology.cores)
        backup = self._smu.backup_co_offsets(num_cores)
        if not backup:
            QMessageBox.warning(self, "Backup Failed", "No CO offset could be read, so nothing was saved.")
            return
        self._restore_btn.setEnabled(True)
        QMessageBox.information(
            self,
            "Backup Complete",
            f"Saved CO offsets for {len(backup)} cores.\n"
            "Use 'Restore Backup' to revert within this session.\n\n"
            f"Note: CO values {CO_RESETS}.",
        )

    def _restore_co(self) -> None:
        if not self._smu or not self._smu.has_backup():
            QMessageBox.warning(self, "Error", "No backup available to restore.")
            return
        if not access_dialog.ensure_access(self, "write Curve Optimizer values") or not self._driver_or_warn():
            return

        if not self._confirm_co_write("Restore CO offsets from backup."):
            return

        ok, failed = self._smu.restore_co_offsets()
        users_choice(self._smu, set(self._smu.backup_cores) - set(failed))
        if ok:
            self._read_all_co()
            QMessageBox.information(self, "Restored", "CO offsets restored from backup.")
        else:
            QMessageBox.warning(self, "Partial Failure", f"Failed to restore CO for cores: {failed}")
            self._read_all_co()

    def set_tuner_running(self, running: bool) -> None:
        """Disable CO write operations while the auto-tuner controls SMU.

        Reading is still allowed (informational). Writing would conflict
        with the tuner's CO isolation and validation offsets.
        """
        self._tuner_active = running
        self._dry_run_cb.setEnabled(not running)
        self._dry_run_cb.setToolTip("Stop the tuning first." if running else DRY_RUN_TIP)

        # When re-enabling, check that SMU is still available
        smu_ok = self._smu is not None and self._smu.is_available() if hasattr(self, "_smu") else False
        write_enabled = not running and smu_ok

        self._apply_all_btn.setEnabled(write_enabled)
        self._reset_btn.setEnabled(write_enabled)
        self._restore_btn.setEnabled(write_enabled and self._smu is not None and self._smu.has_backup())
        # Per-row Apply buttons
        for row in range(self._table.rowCount()):
            btn = self._table.cellWidget(row, 4)
            if btn is not None:
                btn.setEnabled(write_enabled)
        # Spinboxes
        for spin in self._spinboxes.values():
            spin.setEnabled(not running)  # editing is fine even without SMU

        if running:
            self._apply_all_btn.setToolTip("Disabled while auto-tuner is running")
        else:
            # Tuner stopped — refresh Current CO from hardware
            if smu_ok:
                self._read_all_co()
                self._apply_all_btn.setToolTip("")
            else:
                self._apply_all_btn.setToolTip("SMU not available")

    def update_current_co(self, core_id: int, offset: int) -> None:
        """Update the Current CO display for a core (called by tuner)."""
        row_map = self._core_row_map()
        row = row_map.get(core_id)
        if row is not None:
            self._table.setItem(row, 2, _item(str(offset)))

    # ------------------------------------------------------------------
    # CO Profile save/load
    # ------------------------------------------------------------------

    def _save_co_profile(self) -> None:
        """Save current New CO spinbox values to a JSON file."""
        from corecycler.config.settings import save_co_profile

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save CO Profile",
            str(user_home() / "co-profile.json"),
            "JSON (*.json)",
        )
        if not path:
            return

        offsets = {core_id: spin.value() for core_id, spin in self._spinboxes.items()}
        cpu_model = ""
        if self._topology:
            cpu_model = self._topology.model_name

        try:
            save_co_profile(offsets, Path(path), cpu_model=cpu_model, source="manual")
            QMessageBox.information(self, "Saved", f"CO profile saved to {path}")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to save CO profile: {e}")

    def _load_co_profile(self) -> None:
        """Load CO values from a JSON file into the spinboxes."""
        from corecycler.config.settings import load_co_profile

        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load CO Profile",
            str(user_home()),
            "JSON (*.json)",
        )
        if not path:
            return

        try:
            profile = load_co_profile(Path(path))
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to load CO profile: {e}")
            return

        if not profile:
            QMessageBox.warning(self, "Empty", "No CO offsets found in file")
            return

        self.set_co_profile(profile)
        filename = Path(path).name
        self._profile_banner.setText(f"Loaded from {filename} \u2014 click 'Apply All New Values' to write to SMU")

    def _build_result_menu(self) -> QMenu:
        """Saved CPU tuning results, read fresh each time the menu opens."""
        menu = QMenu(self)
        cpu = [r for r in list_results() if r.kind == "cpu" and not r.stock and not r.hidden and r.offsets]
        for r in cpu:
            clock = f" ({int(r.proven_fmax_mhz)} MHz)" if r.proven_fmax_mhz else ""
            act = menu.addAction(f"{r.name}{clock}")
            act.setToolTip(r.tests)
            act.triggered.connect(lambda _=False, rid=r.id: self._load_result(rid))
        if not cpu:
            menu.addAction("No saved tuning results").setEnabled(False)
        return menu

    def _load_result(self, rid: str) -> None:
        r = find_result(list_results(), rid)
        if r is None:
            return
        self.set_co_profile({int(k): v for k, v in r.offsets.items()}, source=f"tuning result '{r.name}'")

    def set_co_profile(self, profile: dict[int, int], source: str = "tuner session") -> None:
        """Populate CO spinboxes from a profile without applying to hardware."""
        altered: list[str] = []
        for core_id, offset in profile.items():
            spin = self._spinboxes.get(core_id)
            if spin is None:
                altered.append(f"core {core_id}: not present on this CPU")
                continue
            spin.setValue(offset)
            if spin.value() != offset:
                altered.append(f"core {core_id}: {offset} clamped to {spin.value()}")
        count = len(profile)
        self._profile_banner.setText(
            f"Loaded {count} core(s) from {source} \u2014 click 'Apply All New Values' to write to SMU"
        )
        self._profile_banner.setVisible(True)
        if altered:
            QMessageBox.warning(
                self,
                "Profile Adjusted",
                "Some loaded values could not be taken as-is:\n" + "\n".join(altered),
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _core_row_map(self) -> dict[int, int]:
        if not self._topology:
            return {}
        cores = sorted(self._topology.cores.keys())
        return {cid: row for row, cid in enumerate(cores)}


def _item(text: str) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return item
