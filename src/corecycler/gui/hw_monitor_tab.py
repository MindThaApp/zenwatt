"""Hardware tab: the CoreX-based sensor monitor plus the power split, power limits and per-core view.

Sampling runs on a worker thread and only while the tab is shown, or when the user keeps recording,
has alerts set or shows the floating widget. Nothing here reads sensors on the GUI thread.
"""

from __future__ import annotations

import copy
import logging
import sqlite3
import sys
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QEvent, QObject, QTimer, Signal
from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from corecycler.gui.power_panel import PowerPanel
from corecycler.monitor import card_ids, limits
from corecycler.monitor.hw_source import PowerSource
from corecycler.power.zensmu import ZenSmu
from corecycler.vendor.corex.app import alerts, report
from corecycler.vendor.corex.app.poller import History, Poller
from corecycler.vendor.corex.app.recorder import Recorder
from corecycler.vendor.corex.app.settings import Settings
from corecycler.vendor.corex.core.engine import Engine
from corecycler.vendor.corex.core.sysfs import Roots
from corecycler.vendor.corex.ui import pick, theme
from corecycler.vendor.corex.ui.about import AboutDialog
from corecycler.vendor.corex.ui.dashboard import MonitorView
from corecycler.vendor.corex.ui.dialogs import AlertDialog, ReportDialog
from corecycler.vendor.corex.ui.history import HistoryDialog
from corecycler.vendor.corex.ui.overlay import Overlay, normalize_style
from corecycler.vendor.corex.ui.widgeteditor import WidgetEditor

if TYPE_CHECKING:
    from pathlib import Path

    from corecycler.vendor.corex.core.model import Snapshot

log = logging.getLogger(__name__)


class MonitorController(QObject):
    """Owns the engine, poller, history, recorder, alerts and floating widget (what CoreX's app class did)."""

    snapshot = Signal(object)  # every new Snapshot, on the GUI thread

    def __init__(
        self,
        parent=None,
        settings_path: Path | None = None,
        db_path: Path | None = None,
        engine: Engine | None = None,
        telemetry: limits.TelemetryPoller | None = None,
        roots: Roots | None = None,
    ):
        super().__init__(parent)
        self._settings_path, self._db_path = settings_path, db_path
        self.settings = Settings.load(settings_path)
        try:
            card_ids.move(self.settings, settings_path, db_path, roots or Roots())
        except (OSError, sqlite3.Error) as e:  # tried again at the next start; the values themselves are kept
            log.warning("readings of the graphics cards not moved to their new names: %s", e)
        self.history = History()
        self.alerts = alerts.AlertWatcher()
        self.telemetry = telemetry if telemetry is not None else limits.TelemetryPoller(ZenSmu().binary())
        self._engine = engine
        self.poller: Poller | None = None
        self.recorder: Recorder | None = None
        self.view: MonitorView | None = None
        self.editor: WidgetEditor | None = None
        self.tab_visible = False
        self._style_save = QTimer(self, singleShot=True, interval=400)  # sliders fire many times a second
        self._style_save.timeout.connect(lambda: self._save(widget_style=copy.deepcopy(self.overlay.art.style)))
        self.overlay = Overlay(normalize_style(self.settings.widget_style, self.settings.widget_opacity))
        if self.settings.widget_readings is not None:
            self.overlay.set_readings(self.settings.widget_readings)
        if self.settings.widget_pos:
            self.overlay.move(*self.settings.widget_pos)
        o = self.overlay
        o.hide_requested.connect(lambda: self.set_widget_visible(False))
        o.edit_requested.connect(self.edit_widget)
        o.choose_values.connect(self._choose_values)
        o.style_changed.connect(self._style_save.start)
        o.moved.connect(lambda x, y: self._save(widget_pos=[x, y]))
        self.open_requested = o.open_dashboard  # the tab connects this to "bring the tab forward"

    # -- view ------------------------------------------------------------
    def attach_view(self, view: MonitorView) -> None:
        self.view = view
        view.widget_ids = set(self.settings.widget_readings or [])
        view.interval_changed.connect(self._set_interval)
        view.reset_minmax.connect(self._reset_minmax)
        view.toggle_widget.connect(self.toggle_widget)
        view.renamed.connect(self._rename)
        view.widget_toggled.connect(self._widget_toggled)
        view.view_changed.connect(lambda m: self._save(view_mode=m))
        view.prefs_changed.connect(self._after_prefs)
        view.about_requested.connect(lambda: AboutDialog(view).exec())
        view.history_requested.connect(self.show_history)
        view.alert_requested.connect(self.edit_alert)
        view.report_requested.connect(self.show_report)
        view.edit_widget_requested.connect(self.edit_widget)
        view.widget_btn.setChecked(self.overlay.isVisible())
        if self.history.latest:
            view.on_snapshot(self.history.latest)

    # -- activity ----------------------------------------------------------
    def wants_polling(self) -> bool:
        s = self.settings
        overlay_shown = shiboken6.isValid(self.overlay) and self.overlay.isVisible()
        return self.tab_visible or s.record or bool(s.alerts) or overlay_shown

    def set_tab_visible(self, visible: bool) -> None:
        self.tab_visible = visible
        self.update_activity()

    def update_activity(self) -> None:
        if self.wants_polling():
            self._ensure_started()
            self.poller.set_paused(False)
        elif self.poller is not None:
            self.poller.set_paused(True)
        if self.tab_visible:
            self.telemetry.start()
        else:
            self.telemetry.stop()

    def _ensure_started(self) -> None:
        if self.poller is not None:
            return
        if self._engine is None:
            self._engine = Engine(labels=self.settings.labels, extras=[PowerSource(poller=self.telemetry)])
        try:
            self.recorder = Recorder(self._db_path, keep_days=self.settings.history_days)
        except Exception as e:  # read-only home, broken database: run without history
            print(f"monitor: history disabled ({e})", file=sys.stderr)
            self.recorder = None
        self.poller = Poller(self._engine, self.settings.interval_s, self)
        self.poller.snapshot.connect(self._on_snapshot)
        self.poller.failed.connect(lambda msg: print("monitor: sensor read failed\n" + msg, file=sys.stderr))
        self.poller.start()

    def shutdown(self) -> None:
        self.telemetry.stop()
        if self.editor is not None:
            self.editor.close()
        if shiboken6.isValid(self.overlay):
            self.overlay.close()
        if self.poller is not None:
            self.poller.stop()
            self.poller = None
        if self.recorder is not None:
            self.recorder.close()
            self.recorder = None

    # -- data --------------------------------------------------------------
    def _on_snapshot(self, snap: Snapshot) -> None:
        self.history.add(snap)
        if self.recorder is not None:
            try:
                self.recorder.add(snap)
            except Exception as e:  # disk full, database locked: keep monitoring
                print(f"monitor: history write failed ({e})", file=sys.stderr)
        theme.alerting = set()
        if self.settings.alerts:
            self._check_alerts(snap)
        if self.settings.widget_readings is None:  # first run: sensible defaults
            self.settings.widget_readings = pick.default_widget(snap)
            self.overlay.set_readings(self.settings.widget_readings)
            if self.view:
                self.view.widget_ids = set(self.settings.widget_readings)
            self._save()
        if self.view is not None and self.tab_visible:
            self.view.on_snapshot(snap)
        if self.overlay.isVisible():
            self.overlay.on_snapshot(snap)
        self.snapshot.emit(snap)

    def _check_alerts(self, snap: Snapshot) -> None:
        over, tell = self.alerts.check(snap, self.settings.alerts)
        theme.alerting = over
        for title, body in tell:
            alerts.notify(title, body)

    def _save(self, **changes) -> None:
        for k, v in changes.items():
            setattr(self.settings, k, v)
        self.settings.save(self._settings_path)

    def _after_prefs(self) -> None:
        self._save()
        self.update_activity()  # alerts or "keep recording" may have changed

    def _set_interval(self, seconds: float) -> None:
        if self.poller is not None:
            self.poller.set_interval(seconds)
        self._save(interval_s=seconds)

    def _reset_minmax(self) -> None:
        if self._engine is not None:
            self._engine.reset_minmax()

    def _rename(self, reading_id: str, label: str) -> None:
        labels = dict(self.settings.labels)
        if label:
            labels[reading_id] = label
        else:
            labels.pop(reading_id, None)
        if self._engine is not None:
            self._engine.labels = labels
        self._save(labels=labels)

    # -- widget ------------------------------------------------------------
    def _widget_toggled(self, reading_id: str, on: bool) -> None:
        ids = list(self.settings.widget_readings or [])
        if on and reading_id not in ids:
            ids.append(reading_id)
        elif not on and reading_id in ids:
            ids.remove(reading_id)
        if self.view:
            self.view.widget_ids = set(ids)
        self.overlay.set_readings(ids)
        if self.history.latest:
            self.overlay.on_snapshot(self.history.latest)
        self._save(widget_readings=ids)
        if on:
            self.set_widget_visible(True)

    def _choose_values(self) -> None:
        self.open_requested.emit()
        if self.view:
            self.view.show_message(
                "Tick the Widget column next to the values you want."
                if self.view.mode == "list"
                else "Open a device on the left and tick the Widget column next to the values you want.",
                8000,
            )

    def set_widget_visible(self, visible: bool) -> None:
        self.overlay.setVisible(visible)
        if visible and self.history.latest:
            self.overlay.on_snapshot(self.history.latest)
        if self.view:
            self.view.widget_btn.setChecked(visible)
        if self.settings.widget_visible != visible:
            self._save(widget_visible=visible)
        self.update_activity()

    def toggle_widget(self) -> None:
        self.set_widget_visible(not self.overlay.isVisible())

    def edit_widget(self) -> None:
        self.set_widget_visible(True)
        if self.editor is None:
            self.editor = WidgetEditor(self.overlay)
            self.editor.setStyleSheet(theme.STYLESHEET)
            self.editor.changed.connect(self._style_save.start)
            self.editor.finished.connect(lambda _: setattr(self, "editor", None))
        self.editor.show()
        self.editor.raise_()
        self.editor.activateWindow()

    # -- dialogs -----------------------------------------------------------
    def show_history(self, reading_id: str = "") -> None:
        if self.recorder is None:
            if self.view:
                self.view.show_message(
                    "History is not available yet: open this tab until sensors are read, or "
                    "the history file cannot be written.",
                    10000,
                )
            return
        try:
            self.recorder.flush()
        except sqlite3.Error as e:  # locked or damaged: what is there can still be looked at
            log.warning("the sensor history could not be saved: %s", e)
            if self.view:
                self.view.show_message(f"The last minute is not in the history yet: {e}", 10000)
        dlg = HistoryDialog(self.recorder, reading_id or None, self.settings.history_days, self.view)
        dlg.exec()
        if dlg.keep_days != self.settings.history_days:
            self._save(history_days=dlg.keep_days)

    def edit_alert(self, reading_id: str) -> None:
        snap = self.history.latest
        dev = next((d for d in snap.devices if d.reading(reading_id)), None) if snap else None
        if dev is None:
            return
        dlg = AlertDialog(dev.name, dev.reading(reading_id), self.settings.alerts.get(reading_id), self.view)
        if dlg.exec() and dlg.result_rule is not None:
            rules = dict(self.settings.alerts)
            if dlg.result_rule:
                rules[reading_id] = dlg.result_rule
            else:
                rules.pop(reading_id, None)
            self._save(alerts=rules)
            self.update_activity()
            self._check_alerts(snap)
            if self.view:
                self.view.on_snapshot(snap)

    def show_report(self) -> None:
        if self.history.latest:
            ReportDialog(report.build(self.history.latest), self.view).exec()


class HardwareMonitorTab(QWidget):
    """The tab: "Power & cores" (CoreCycler's own view) and "All sensors" (the CoreX-based monitor)."""

    def __init__(self, topology=None, parent=None, controller: MonitorController | None = None):
        super().__init__(parent)
        self.controller = controller or MonitorController(self)
        self._rebuilding = False
        self.pages = QTabWidget()
        self.pages.setDocumentMode(True)
        self._lead_page: QWidget | None = None
        self.panel = PowerPanel(topology)
        self.pages.addTab(self.panel, "Power && cores")
        self._sensors_host = QWidget()
        QVBoxLayout(self._sensors_host).setContentsMargins(0, 0, 0, 0)
        self.view: MonitorView | None = None
        self.pages.addTab(self._sensors_host, "All sensors")
        self.pages.currentChanged.connect(lambda _i: self._sync_visible())
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.pages)
        self._build_view()
        self.controller.snapshot.connect(self._on_snapshot)
        self.controller.open_requested.connect(self._bring_forward)
        s = self.controller.settings
        if s.widget_visible:  # asked to keep working without the tab open
            self.controller.set_widget_visible(True)
        elif s.record or s.alerts:
            self.controller.update_activity()

    def add_lead_page(self, page: QWidget, title: str) -> None:
        """Put a page in front of the sensor pages. While it is showing, the sensor engine counts as hidden."""
        self._lead_page = page
        self.pages.insertTab(0, page, title)
        self.pages.setCurrentWidget(self._sensors_host)

    def _sensors_showing(self) -> bool:
        return self.isVisible() and self.pages.currentWidget() is not self._lead_page

    def _sync_visible(self) -> None:
        self.controller.set_tab_visible(self._sensors_showing())
        if self._sensors_showing() and self.controller.history.latest:
            self.panel.refresh(self.controller.history.latest)

    def _build_view(self) -> None:
        theme.apply(self.palette())
        old = self.view
        self.view = MonitorView(self.controller.history, self.controller.settings)
        lay = self._sensors_host.layout()
        lay.addWidget(self.view)
        self.controller.attach_view(self.view)
        if old is not None:
            lay.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
        self.panel.restyle()
        self.controller.overlay.restyle()

    def _on_snapshot(self, snap: Snapshot) -> None:
        if self._sensors_showing():
            self.panel.refresh(snap)

    def _bring_forward(self) -> None:
        w = self.window()
        w.show()
        w.raise_()
        w.activateWindow()
        tabs = self.parentWidget()
        while tabs is not None and not isinstance(tabs, QTabWidget):
            tabs = tabs.parentWidget()
        if tabs is not None:
            tabs.setCurrentWidget(self)
        if self.pages.currentWidget() is self._lead_page:
            self.pages.setCurrentWidget(self.panel)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._sync_visible()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self.controller.set_tab_visible(False)

    def changeEvent(self, e) -> None:
        super().changeEvent(e)
        if e.type() == QEvent.Type.PaletteChange and not self._rebuilding and self.view is not None:
            self._rebuilding = True  # rebuilt once the palette has settled
            QTimer.singleShot(0, self._palette_changed)

    def _palette_changed(self) -> None:
        try:
            self._build_view()
        finally:
            self._rebuilding = False

    def shutdown(self) -> None:
        self.controller.shutdown()
