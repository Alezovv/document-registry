from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from app.background_task_coordinator import COORDINATOR
from app.resource_profile import resource_profile_from_environment


class _HealthCheckWorker(QThread):
    checked = Signal(str)

    def __init__(self, collect_fn, parent=None):
        super().__init__(parent)
        self._collect_fn = collect_fn

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        try:
            warnings = self._collect_fn()
        except Exception:
            warnings = []
        if self.isInterruptionRequested():
            return
        self.checked.emit(" | ".join(warnings))


class DataHealthMonitor(QObject):
    """Very lightweight periodic storage/database health checks.

    The monitor never scans documents and never opens OCR models. It performs a
    SQLite quick_check and disk-space/backup-age metadata checks every six hours.
    """

    warning = Signal(str, str, str)

    def __init__(self, database, backup_service, parent=None, *, interval_hours: int = 6):
        super().__init__(parent)
        self.database = database
        self.backup_service = backup_service
        self._last_warning = ""
        self._worker: _HealthCheckWorker | None = None
        self._stopped = False
        self.timer = QTimer(self)
        self.timer.setInterval(max(1, int(interval_hours)) * 60 * 60 * 1000)
        self.timer.timeout.connect(self.check_async)
        self.timer.start()
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(5000)
        self._startup_timer.timeout.connect(self.check_async)
        self._startup_timer.start()

    def _collect_warnings(self) -> list[str]:
        warnings: list[str] = []
        try:
            result = str(self.database.quick_check() or "unknown")
            if result.lower() != "ok":
                warnings.append(f"SQLite quick_check: {result}")
        except Exception as error:
            warnings.append(f"Не удалось проверить БД: {error}")

        try:
            root = Path(self.database.db_path).parent
            free = int(shutil.disk_usage(root).free)
            if free < 512 * 1024 * 1024:
                warnings.append(f"Мало свободного места: {free / (1024 ** 2):.0f} МБ")
        except OSError:
            pass

        try:
            health = self.backup_service.verification_info()
            stamp = str(health.get("verified_at", "")) if health.get("ok") else ""
            if stamp:
                verified = datetime.fromisoformat(stamp)
                age_days = (
                    (datetime.now(verified.tzinfo) - verified).days
                    if verified.tzinfo
                    else (datetime.now() - verified).days
                )
                if age_days > 8:
                    warnings.append(f"Последний проверенный backup старше {age_days} дн.")
            else:
                try:
                    counts = self.database.get_registry_status_counts()
                    total_records = int((counts or {}).get("total", 0) or 0)
                except Exception:
                    total_records = 0
                if total_records > 0:
                    warnings.append("Резервная копия ещё не создавалась")
        except (ValueError, TypeError):
            pass

        try:
            doc_service = getattr(self.backup_service, "documents", None)
            requests_with_docs = self.database.get_requests_with_documents()
            missing_pdfs = 0
            for req in requests_with_docs:
                raw_doc = getattr(req, "source_document", "") or ""
                if not raw_doc:
                    continue
                if doc_service is not None and hasattr(doc_service, "resolve_document_reference"):
                    resolved = doc_service.resolve_document_reference(raw_doc)
                    exists = resolved is not None and resolved.is_file()
                else:
                    exists = Path(raw_doc).is_file()
                if not exists:
                    missing_pdfs += 1
            if missing_pdfs:
                warnings.append(f"Отсутствуют прикреплённые PDF: {missing_pdfs}")
        except Exception:
            pass

        return warnings

    def _handle_signature(self, signature: str) -> None:
        if self._stopped:
            return
        if signature and signature != self._last_warning:
            self.warning.emit("Состояние данных", signature, "warning")
        self._last_warning = signature

    def _on_worker_finished(self) -> None:
        worker = self.sender()
        if worker is None:
            return
        if self._worker is worker:
            self._worker = None
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def check_async(self) -> None:
        if self._stopped:
            return
        if self._worker is not None:
            try:
                if self._worker.isRunning():
                    return
            except RuntimeError:
                self._worker = None
        if resource_profile_from_environment().economy_memory_policy and COORDINATOR.is_busy():
            return

        worker = _HealthCheckWorker(self._collect_warnings, self)
        self._worker = worker
        worker.checked.connect(self._handle_signature)
        worker.finished.connect(self._on_worker_finished)
        worker.start(QThread.Priority.LowPriority)

    def check_now(self) -> None:
        if resource_profile_from_environment().economy_memory_policy and COORDINATOR.is_busy():
            return
        signature = " | ".join(self._collect_warnings())
        self._handle_signature(signature)

    def stop(self) -> None:
        self._stopped = True
        try:
            self._startup_timer.stop()
            self.timer.stop()
        except Exception:
            pass
        worker = self._worker
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.wait(2000)
            except RuntimeError:
                pass
            finally:
                try:
                    if not worker.isRunning():
                        self._worker = None
                except RuntimeError:
                    self._worker = None
