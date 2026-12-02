from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import threading
import time


class BackgroundTaskCoordinator:
    """Serialize heavyweight maintenance/OCR work in economy mode.

    The coordinator does not prevent lightweight UI/database reads. It only
    protects tasks that may scan many files, compress backups or load OCR models.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active: set[str] = set()
        self._preempt_requested: set[str] = set()

    def is_busy(self, *, exclude: str | None = None) -> bool:
        with self._lock:
            return any(name != exclude for name in self._active)

    def request_preempt(self, name: str) -> bool:
        """Ask an active background task to yield cooperatively."""
        with self._lock:
            if name in self._active:
                self._preempt_requested.add(name)
                return True
            return False

    def is_preempt_requested(self, name: str) -> bool:
        with self._lock:
            return name in self._preempt_requested

    def clear_preempt(self, name: str) -> None:
        with self._lock:
            self._preempt_requested.discard(name)

    def try_start(self, name: str) -> bool:
        with self._lock:
            if self._active:
                return False
            self._preempt_requested.discard(name)
            self._active.add(name)
            return True

    def finish(self, name: str) -> None:
        with self._lock:
            self._active.discard(name)
            self._preempt_requested.discard(name)

    def wait_start(
        self,
        name: str,
        *,
        timeout: float = 30.0,
        poll: float = 0.2,
        should_cancel: Callable[[], bool] | None = None,
    ) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if should_cancel is not None and should_cancel():
                return False
            if self.try_start(name):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(max(0.05, float(poll)))
            if should_cancel is not None and should_cancel():
                return False

    @contextmanager
    def task(self, name: str):
        if not self.try_start(name):
            yield False
            return
        try:
            yield True
        finally:
            self.finish(name)


COORDINATOR = BackgroundTaskCoordinator()
