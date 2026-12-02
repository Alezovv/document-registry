from __future__ import annotations

from datetime import datetime
import logging
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QFileDialog, QMessageBox

from app.backup_service import BackupCancelled, BackupError, BackupService
from app.background_task_coordinator import COORDINATOR
from app.resource_profile import resource_profile_from_environment


logger = logging.getLogger(__name__)


class BackupWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, service: BackupService, operation: str, path: str):
        super().__init__()
        self.service = service
        self.operation = operation
        self.path = path

    def run(self):
        try:
            self.setPriority(QThread.Priority.LowPriority)
        except Exception:
            pass
        task_started = False
        try:
            profile = resource_profile_from_environment()
            if profile.economy_memory_policy:
                task_started = COORDINATOR.wait_start(
                    "backup",
                    timeout=30.0,
                    should_cancel=self.isInterruptionRequested,
                )
                if not task_started:
                    if self.isInterruptionRequested():
                        raise BackupCancelled("Операция резервного копирования отменена.")
                    raise BackupError("Экономный режим: дождитесь завершения OCR или другой тяжёлой операции и повторите backup.")
            if self.operation in {"create", "auto"}:
                result = self.service.create_backup(
                    self.path, should_cancel=self.isInterruptionRequested
                )
            elif self.operation == "restore":
                self.service.restore_backup(
                    self.path, should_cancel=self.isInterruptionRequested
                )
                result = Path(self.path)
            else:
                raise BackupError("Неизвестная операция резервного копирования.")
            self.succeeded.emit(result)
        except BackupCancelled:
            logger.info("Операция резервного копирования отменена (%s)", self.operation)
            self.cancelled.emit()
        except Exception as error:
            logger.exception("Ошибка операции backup: %s", self.operation)
            self.failed.emit(str(error))
        finally:
            if task_started:
                COORDINATOR.finish("backup")


class BackupController(QObject):
    toast_requested = Signal(str, str, str)
    restored = Signal()
    busy_changed = Signal(bool)

    def __init__(self, service: BackupService, parent=None):
        super().__init__(parent)
        self.service = service
        self.parent_widget = parent
        self.worker: BackupWorker | None = None
        self._current_operation: str | None = None
        self._last_auto_backup_path: str | None = None
        self._last_auto_interval_days: int = 7
        self._auto_retry_timer = QTimer(self)
        self._auto_retry_timer.setSingleShot(True)
        self._auto_retry_timer.timeout.connect(self._retry_cancelled_auto_backup)

    def create_backup(self):
        if self._is_busy():
            return
        default_name = datetime.now().strftime("registry_backup_%Y-%m-%d_%H-%M.zip")
        path, _ = QFileDialog.getSaveFileName(
            self.parent_widget,
            "Создать резервную копию",
            default_name,
            "Резервная копия (*.zip)",
        )
        if path:
            self._start("create", path)

    def _is_import_or_save_active(self) -> bool:
        parent = self.parent_widget
        if parent is None:
            return False
        import_ctrl = getattr(parent, "import_controller", None)
        if import_ctrl is not None:
            if hasattr(import_ctrl, "is_import_active") and import_ctrl.is_import_active():
                return True
            if getattr(import_ctrl, "review_dialog", None) is not None:
                return True
        legacy_ctrl = getattr(parent, "legacy_import_controller", None)
        if legacy_ctrl is not None:
            worker = getattr(legacy_ctrl, "worker", None)
            try:
                if worker is not None and worker.isRunning():
                    return True
            except RuntimeError:
                pass
        req_ctrl = getattr(parent, "request_controller", None)
        if req_ctrl is not None and getattr(req_ctrl, "active_dialog", None) is not None:
            return True
        return False

    def maybe_create_auto_backup(self, path: str | Path, interval_days: int = 7) -> bool:
        """Refresh a single rolling backup when it is older than the interval.

        The existing backup is replaced only after the new archive is fully
        created, because BackupService writes via a temporary file + replace.
        """
        self._last_auto_backup_path = str(path)
        self._last_auto_interval_days = int(interval_days)
        if self._is_busy() or not self.service.is_backup_due(path, interval_days):
            return False
        if self._is_import_or_save_active():
            logger.info("Автобэкап отложен до следующей проверки: активен импорт или сохранение запроса")
            return False
        if resource_profile_from_environment().economy_memory_policy and COORDINATOR.is_busy():
            return False
        self._start("auto", str(path))
        return True

    def cancel_auto_backup(self) -> bool:
        """Cooperatively interrupt an active auto-backup so interactive OCR gets priority."""
        if (
            self._current_operation == "auto"
            and self.worker is not None
            and self.worker.isRunning()
        ):
            self.worker.requestInterruption()
            return True
        return False

    def restore_backup(self):
        if self._is_busy():
            return
        path, _ = QFileDialog.getOpenFileName(
            self.parent_widget,
            "Восстановить резервную копию",
            "",
            "Резервная копия (*.zip)",
        )
        if not path:
            return
        try:
            manifest = self.service.inspect_backup(path)
        except BackupError as error:
            QMessageBox.critical(self.parent_widget, "Некорректная копия", str(error))
            return

        created_at = manifest.get("created_at", "неизвестно")
        documents = manifest.get("document_count", 0)
        answer = QMessageBox.warning(
            self.parent_widget,
            "Восстановление данных",
            "Текущая база данных и документы будут заменены данными из резервной копии.\n\n"
            f"Дата копии: {created_at}\nДокументов: {documents}\n\n"
            "Перед восстановлением рекомендуется создать свежую резервную копию. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._start("restore", path)

    def _is_busy(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    def _start(self, operation: str, path: str):
        self._current_operation = operation
        self.worker = BackupWorker(self.service, operation, path)
        self.worker.succeeded.connect(lambda result: self._success(operation, result))
        self.worker.failed.connect(self._failure)
        self.worker.cancelled.connect(lambda op=operation: self._cancelled(op))
        self.worker.finished.connect(self._finished)
        self.busy_changed.emit(True)
        if operation == "restore" and self.parent_widget is not None:
            self.parent_widget.setEnabled(False)
        self.worker.start(QThread.Priority.LowPriority)

    def stop(self) -> None:
        self._auto_retry_timer.stop()
        if self._current_operation == "restore":
            return
        if self.worker is not None and self.worker.isRunning():
            self.worker.requestInterruption()
            self.worker.wait(2000)

    def _cancelled(self, operation: str) -> None:
        if self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False):
            return
        if operation == "auto" and self._last_auto_backup_path:
            self._auto_retry_timer.start(300_000)

    def _retry_cancelled_auto_backup(self) -> None:
        if self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False):
            return
        maybe_fn = getattr(self.parent_widget, "_maybe_auto_backup", None)
        if callable(maybe_fn):
            maybe_fn()
        elif self._last_auto_backup_path:
            self.maybe_create_auto_backup(
                self._last_auto_backup_path,
                interval_days=self._last_auto_interval_days,
            )

    def _success(self, operation: str, result):
        if self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False):
            return
        verified = bool(getattr(result, "verified", True))
        missing_docs = int(getattr(result, "missing_document_count", 0) or 0)
        error_reason = str(getattr(result, "error", "") or "").strip()
        if operation in {"create", "auto"} and (not verified or missing_docs > 0):
            detail = error_reason or f"В архиве отсутствуют PDF-файлы для {missing_docs} активных записей."
            self.toast_requested.emit(
                "Резервная копия создана с предупреждением",
                f"{Path(result.path).name}: {detail}",
                "warning",
            )
        elif operation == "create":
            self.toast_requested.emit(
                "Резервная копия создана",
                f"Сохранено и проверено: {Path(result.path).name}",
                "success",
            )
        elif operation == "auto":
            self.toast_requested.emit(
                "Автобэкап обновлён",
                "Еженедельная резервная копия успешно заменена и проверена.",
                "success",
            )
        else:
            self.restored.emit()
            self.toast_requested.emit(
                "Данные восстановлены",
                "База и документы восстановлены из резервной копии.",
                "success",
            )

    def _failure(self, message: str):
        if self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False):
            return
        QMessageBox.critical(self.parent_widget, "Ошибка резервной копии", message)

    def _finished(self):
        if self.parent_widget is not None:
            self.parent_widget.setEnabled(True)
        self.busy_changed.emit(False)
        self._current_operation = None
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()
