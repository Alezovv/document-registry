from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QTimer

from app.search_index_worker import SearchIndexBackfillWorker

logger = logging.getLogger(__name__)


class SearchIndexController(QObject):
    """Start a low-priority OCR-index backfill after UI startup."""

    def __init__(self, request_service, cache_dir: str | Path, parent=None):
        super().__init__(parent)
        self.request_service = request_service
        self.cache_dir = Path(cache_dir)
        self.worker: SearchIndexBackfillWorker | None = None
        self._stopped = False
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(9000)
        self._startup_timer.timeout.connect(self.start)
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(60000)
        self._retry_timer.timeout.connect(self.start)
        self._startup_timer.start()

    def start(self):
        if self._stopped or self.worker is not None:
            return
        worker = SearchIndexBackfillWorker(self.request_service, self.cache_dir, parent=self)
        self.worker = worker
        worker.completed.connect(self._finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _finished(self, indexed: int, inspected: int):
        if indexed:
            logger.info(
                "Полнотекстовый поиск дополнен из OCR-cache: %s из %s документов",
                indexed,
                inspected,
            )
        self.worker = None
        if not self._stopped and inspected < 0:
            # Economy mode postpones maintenance while OCR/backup is active.
            self._retry_timer.start()

    def shutdown(self):
        self._stopped = True
        for timer in (self._startup_timer, self._retry_timer):
            try:
                timer.stop()
            except Exception:
                pass
        worker = self.worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            worker.wait(1500)
