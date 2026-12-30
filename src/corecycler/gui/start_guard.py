"""Why no test or tuning may start now: an update or an install is at work, or the files of ZenWatt changed.

Every start asks here, on the GUI thread, where the reasons are set too, so nothing slips in between.
"""

from __future__ import annotations

from concurrent.futures import Future
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox

if TYPE_CHECKING:
    from collections.abc import Callable

ANSWER_S = 10
_reasons: dict[object, str] = {}


class _News(QObject):
    changed = Signal()


news = _News()


def hold(who: object, why: str) -> None:
    """No test may start, because of *who*; an empty *why* ends that."""
    before = reason()
    if why:
        _reasons[who] = why
    else:
        _reasons.pop(who, None)
    if reason() != before:
        news.changed.emit()


def reason(but: object = None) -> str:
    """Why nothing may start now, apart from what *but* does; empty when it may."""
    return next((why for who, why in _reasons.items() if who != but), "")


def refuses(parent) -> bool:
    """Tells the user why nothing starts now."""
    why = reason()
    if why:
        QMessageBox.information(parent, "Not now", why)
    return bool(why)


class AskWindow(QObject):
    """Lets a worker thread ask the window a yes-or-no question. No answer, as from a closed window, is a yes."""

    _asked = Signal(object)

    def __init__(self, question: Callable[[], bool], parent: QObject) -> None:
        super().__init__(parent)
        self._question = question
        self._asked.connect(self._answer)

    def __call__(self) -> bool:
        answer: Future = Future()
        try:
            self._asked.emit(answer)
            return answer.result(ANSWER_S)
        except (RuntimeError, TimeoutError):  # the window is gone, or does not answer
            return True

    def _answer(self, answer: Future) -> None:
        try:
            answer.set_result(bool(self._question()))
        except Exception as e:  # noqa: BLE001 -- the worker hears it
            answer.set_exception(RuntimeError(str(e)))
