"""Runs blocking work (API calls, Wake-on-LAN) off the window's thread and hands the answer back to it.

    runner.run(lambda: pve.guests(), on_done)      # on_done(result, error) runs on the GUI thread

The callbacks stay on the GUI thread (the worker only carries a number): a widget must never lose its last reference
on a worker thread, because Qt would then destroy it there — that crashed the app (measured with the console).
Nor may Python's cyclic garbage collector free one there: collect_on_this_thread.
"""

from __future__ import annotations

import gc
import itertools
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal

Done = Callable[[Any, Exception | None], None]
_ALIVE: list["Runner"] = []  # runners are never destroyed by a worker thread finishing its last job

GC_TICK_MS = 1000  # how often the window's thread looks whether a collection is due
GC_FULL_EVERY = 30  # ticks: everything, old objects too (11–19 ms with the demo open, measured 02/12)


def collect_on_this_thread(parent: QObject) -> QTimer:
    """Python's cyclic garbage collector, run only on this thread — the window's. Left to itself it runs in whichever
    thread happens to allocate when its count is reached, a worker's too, and a window without a parent that sits in
    a reference cycle is then destroyed there, outside Qt's thread: memory corrupted, a crash later, anywhere (the
    Windows test run, 02/12: an access violation; measured: collections in pve_ threads, dialog parts freed there).
    So the automatic collector is off, and a timer here does its work: the youngest objects once as many were made
    as would have started it, and everything every GC_FULL_EVERY ticks. Call it once, after the QApplication."""
    gc.disable()  # (for every thread: collect() still works, here)
    young = gc.get_threshold()[0] or 700
    ticks = itertools.count(1)

    def tick() -> None:
        if next(ticks) % GC_FULL_EVERY == 0:
            gc.collect()
        elif gc.get_count()[0] >= young:
            gc.collect(0)

    timer = QTimer(parent)
    timer.setObjectName("collect_on_this_thread")
    timer.timeout.connect(tick)
    timer.start(GC_TICK_MS)
    return timer


class Runner(QObject):
    _finished = Signal(int, object, object)  # job number, result, error — delivered on the GUI thread

    def __init__(self, workers: int = 4):
        super().__init__()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pve")
        self._finished.connect(self._deliver)
        self._callbacks: dict[int, Done] = {}
        self._next = 0
        self.closed = False
        _ALIVE.append(self)

    def run(self, fn: Callable[[], Any], done: Done | None = None) -> None:
        if self.closed:
            return
        self._next += 1
        number = self._next
        if done is not None:
            self._callbacks[number] = done
        finished = self._finished

        def job():
            try:
                result, error = fn(), None
            except Exception as e:  # handed to the window, which shows it
                result, error = None, e
            if not self.closed:
                finished.emit(number, result, error)

        self._pool.submit(job)

    def _deliver(self, number: int, result, error) -> None:
        done = self._callbacks.pop(number, None)
        if done is not None and not self.closed:
            done(result, error)

    def close(self) -> None:
        self.closed = True
        self._callbacks.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
