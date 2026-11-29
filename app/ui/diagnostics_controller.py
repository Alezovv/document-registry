from __future__ import annotations

import inspect
import logging
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QMessageBox
from shiboken6 import isValid

from app import __version__
from app.diagnostics_service import DiagnosticResult, DiagnosticsService, IntegrityCheckCancelled
from app.parser_cache import ParserCache
from app.update_service import UpdateService
from app.ui.diagnostics_dialog import DiagnosticsDialog

logger = logging.getLogger(__name__)


class _IntegrityCheckWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, runner: Callable[..., DiagnosticResult], parent=None):
        super().__init__(parent)
        self._runner = runner

    def run(self) -> None:
        try:
            try:
                params = inspect.signature(self._runner).parameters
            except (TypeError, ValueError):
                params = {}
            if "should_cancel" in params:
                result = self._runner(should_cancel=self.isInterruptionRequested)
            else:
                result = self._runner()
        except IntegrityCheckCancelled:
            self.cancelled.emit()
            return
        except Exception as error:
            if self.isInterruptionRequested():
                self.cancelled.emit()
                return
            self.failed.emit(str(error))
            return
        if self.isInterruptionRequested():
            self.cancelled.emit()
            return
        self.completed.emit(result)


class DiagnosticsController:
    """UI actions for diagnostics, kept out of the MainWindow application shell."""

    def __init__(
        self,
        service: DiagnosticsService,
        logs_dir: str | Path,
        toast: Callable[[str, str, str], None],
        settings_page_provider: Callable[[], object | None],
        ocr_busy_checker: Callable[[], bool] | None = None,
    ) -> None:
        self.service = service
        self.logs_dir = Path(logs_dir)
        self.toast = toast
        self.settings_page_provider = settings_page_provider
        self.ocr_busy_checker = ocr_busy_checker
        self._integrity_worker: _IntegrityCheckWorker | None = None
        self._stale_integrity_workers: list[_IntegrityCheckWorker] = []

    def _set_message(self, message: str, ok: bool) -> None:
        page = self.settings_page_provider()
        if page is not None:
            page.set_diagnostics_message(message, ok)


    def open_center(self) -> None:
        page = self.settings_page_provider()
        dialog = DiagnosticsDialog(self.service, parent=page)
        dialog.check_requested.connect(self.check_state)
        dialog.check_requested.connect(dialog.refresh)
        dialog.integrity_check_requested.connect(lambda: self.verify_data_integrity(dialog))
        dialog.package_requested.connect(self.create_package)
        dialog.open_logs_requested.connect(self.open_logs_folder)
        dialog.open_data_requested.connect(self.open_data_folder)
        dialog.copy_requested.connect(self.copy_info)
        dialog.install_ui_test_requested.connect(self.test_install_window)
        dialog.rebuild_search_requested.connect(self.rebuild_search_index)
        dialog.duplicate_scan_requested.connect(self.scan_duplicates)
        dialog.finished.connect(self._cancel_integrity_worker)
        try:
            dialog.exec()
        finally:
            self._stop_integrity_worker()
            dialog.deleteLater()

    def _cancel_integrity_worker(self, *_args) -> None:
        worker = self._integrity_worker
        if worker is not None:
            try:
                worker.requestInterruption()
            except RuntimeError:
                pass

    def _stop_integrity_worker(self) -> None:
        worker = self._integrity_worker
        if worker is not None:
            try:
                worker.requestInterruption()
                if worker.isRunning():
                    worker.wait(5000)
                if worker.isRunning():
                    # Do not drop or deleteLater() a still-running QThread;
                    # its finished signal handler will clean it up safely.
                    if worker not in self._stale_integrity_workers:
                        self._stale_integrity_workers.append(worker)
                    return
            except RuntimeError:
                pass
            if self._integrity_worker is worker:
                self._integrity_worker = None

    def verify_data_integrity(self, dialog: DiagnosticsDialog | None = None) -> None:
        if self._integrity_worker is not None:
            try:
                if self._integrity_worker.isRunning():
                    return
            except RuntimeError:
                self._integrity_worker = None
        if dialog is not None and isValid(dialog) and hasattr(dialog, "set_integrity_busy"):
            dialog.set_integrity_busy(True)

        # Keep QThread parent detached from the modal dialog so closing the dialog
        # cannot destroy a running QThread C++ object underneath Python/Qt.
        worker = _IntegrityCheckWorker(self.service.verify_data_integrity, parent=None)
        self._integrity_worker = worker

        def _reset_dialog_busy() -> None:
            if dialog is not None and isValid(dialog) and hasattr(dialog, "set_integrity_busy"):
                try:
                    dialog.set_integrity_busy(False)
                except RuntimeError:
                    pass

        def _on_finished() -> None:
            if self._integrity_worker is worker:
                self._integrity_worker = None
            if worker in self._stale_integrity_workers:
                self._stale_integrity_workers.remove(worker)
            _reset_dialog_busy()
            try:
                worker.deleteLater()
            except RuntimeError:
                pass

        def _on_cancelled() -> None:
            _reset_dialog_busy()

        def _on_completed(result: DiagnosticResult) -> None:
            _reset_dialog_busy()
            self._set_message(result.summary, result.ok)
            self.toast("Проверка целостности", result.summary, "success" if result.ok else "warning")
            parent_widget = dialog if (dialog is not None and isValid(dialog)) else self.settings_page_provider()
            report_body = result.details or result.summary
            try:
                if result.ok:
                    QMessageBox.information(parent_widget, "Целостность данных", report_body)
                else:
                    QMessageBox.warning(parent_widget, "Целостность данных", report_body)
            except Exception:
                logger.debug("Не удалось показать отчёт целостности", exc_info=True)

        def _on_failed(message: str) -> None:
            _reset_dialog_busy()
            err_msg = f"Не удалось проверить целостность данных: {message}"
            self._set_message(err_msg, False)
            self.toast("Проверка целостности", err_msg, "warning")
            parent_widget = dialog if (dialog is not None and isValid(dialog)) else self.settings_page_provider()
            try:
                QMessageBox.warning(parent_widget, "Целостность данных", err_msg)
            except Exception:
                pass

        worker.completed.connect(_on_completed)
        worker.failed.connect(_on_failed)
        worker.cancelled.connect(_on_cancelled)
        worker.finished.connect(_on_finished)
        worker.start()

    def rebuild_search_index(self) -> None:
        try:
            result = self.service.rebuild_search_index()
            self._set_message(result.summary, result.ok)
            self.toast("Полнотекстовый поиск", result.summary, "success" if result.ok else "warning")
        except Exception as error:
            logger.exception("Не удалось перестроить поисковый индекс")
            self.toast("Полнотекстовый поиск", f"Ошибка: {error}", "warning")

    def scan_duplicates(self) -> None:
        try:
            result = self.service.scan_duplicates()
            self._set_message(result.summary, result.ok)
            self.toast("Дубликаты документов", result.summary, "success" if result.ok else "warning")
        except Exception as error:
            logger.exception("Не удалось проверить дубликаты")
            self.toast("Дубликаты документов", f"Ошибка: {error}", "warning")

    def check_state(self) -> None:
        try:
            result = self.service.check_state()
            self._set_message(result.summary, result.ok)
            self.toast(
                "Проверка состояния",
                result.summary,
                "success" if result.ok else "warning",
            )
        except Exception as error:
            logger.exception("Ошибка проверки состояния")
            message = f"Проверка не выполнена: {error}"
            self._set_message(message, False)
            self.toast("Диагностика", message, "warning")

    def create_package(self) -> None:
        try:
            result = self.service.create_package()
            self._set_message(result.summary, True)
            self.toast("Диагностический пакет", result.summary, "success")
        except Exception as error:
            logger.exception("Ошибка создания диагностического пакета")
            message = f"Не удалось создать пакет: {error}"
            self._set_message(message, False)
            self.toast("Диагностика", message, "warning")

    def open_data_folder(self) -> None:
        data_dir = Path(self.service.paths.data)
        data_dir.mkdir(parents=True, exist_ok=True)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(data_dir))):
            self.toast("Данные", f"Папка данных: {data_dir}", "warning")

    def open_logs_folder(self) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.logs_dir))):
            self.toast("Логи", f"Папка логов: {self.logs_dir}", "warning")


    def test_install_window(self) -> None:
        """Launch the standalone updater UI in a no-installation test mode."""
        try:
            UpdateService(self.service.paths).launch_updater_ui_test(__version__)
            self.toast(
                "Окно установки",
                "Запущен безопасный тест окна установки. Файлы программы не изменяются.",
                "info",
            )
        except Exception as error:
            logger.exception("Не удалось запустить тест окна установки")
            self.toast(
                "Окно установки",
                f"Не удалось запустить тест: {error}",
                "warning",
            )

    def clear_ocr_cache(self) -> None:
        if callable(self.ocr_busy_checker) and self.ocr_busy_checker():
            notice = "Дождитесь завершения распознавания перед очисткой кэша"
            self._set_message(notice, False)
            self.toast("Кэш распознавания", notice, "info")
            return
        page = self.settings_page_provider()
        confirm = QMessageBox.question(
            page,
            "Очистка кэша распознавания",
            "Удалить сохранённый локальный кэш OCR и разбора?\n\n"
            "Документы и записи в реестре не изменятся; при следующем повторном импорте тех же PDF распознавание выполнится заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            cache_dir = Path(self.service.paths.data) / "parser_cache"
            removed = ParserCache(cache_dir).clear()
            message = f"Очищено файлов кэша: {removed}."
            self._set_message(message, True)
            self.toast("Кэш распознавания", message, "success" if removed else "info")
        except Exception as error:
            logger.exception("Не удалось очистить кэш распознавания")
            self.toast("Кэш распознавания", f"Ошибка очистки: {error}", "warning")

    def copy_info(self) -> None:
        try:
            QApplication.clipboard().setText(self.service.copyable_summary())
            message = "Технические сведения скопированы в буфер обмена."
            self._set_message(message, True)
            self.toast("Диагностика", "Технические сведения скопированы.", "success")
        except Exception as error:
            logger.exception("Не удалось скопировать диагностические сведения")
            self.toast(
                "Диагностика",
                f"Не удалось скопировать сведения: {error}",
                "warning",
            )
