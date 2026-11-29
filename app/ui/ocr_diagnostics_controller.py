from __future__ import annotations

import logging

from PySide6.QtCore import QObject, QThread, Signal
from PySide6.QtWidgets import QMessageBox

from app.background_task_coordinator import COORDINATOR
from app.resource_profile import resource_profile_from_environment
from app.self_check import perform_ocr_runtime_self_check

logger = logging.getLogger(__name__)


class _OcrDiagnosticThread(QThread):
    completed = Signal(bool, str)

    def run(self) -> None:
        task_started = False
        try:
            if self.isInterruptionRequested():
                return
            if resource_profile_from_environment().economy_memory_policy:
                task_started = COORDINATOR.try_start("ocr_diagnostics")
                if not task_started:
                    self.completed.emit(
                        False,
                        "Не удалось запустить проверку OCR: выполняется другая тяжёлая операция (OCR/backup).",
                    )
                    return
            if self.isInterruptionRequested():
                return
            result = perform_ocr_runtime_self_check()
            if self.isInterruptionRequested():
                return
            details = "\n".join(
                ("OK: " if item.ok else "ERROR: ") + item.details
                for item in result.items
            )
            self.completed.emit(result.ok, details)
        except Exception as error:
            if self.isInterruptionRequested():
                return
            logger.exception("OCR diagnostic failed")
            self.completed.emit(False, str(error) or "Не удалось проверить OCR.")
        finally:
            if task_started:
                COORDINATOR.finish("ocr_diagnostics")


class OcrDiagnosticsController(QObject):
    """Run the real OCR initialization check without blocking the UI."""

    def __init__(self, toast, parent=None):
        super().__init__(parent)
        self.toast = toast
        self._thread: _OcrDiagnosticThread | None = None

    def _is_ocr_active_on_parent(self) -> bool:
        parent = self.parent()
        if parent is None:
            return False
        import_ctrl = getattr(parent, "import_controller", None)
        if import_ctrl is not None:
            for method in ("is_ocr_busy", "is_import_active"):
                fn = getattr(import_ctrl, method, None)
                if callable(fn) and fn():
                    return True
        watch_ctrl = getattr(parent, "watch_folder_controller", None)
        if watch_ctrl is not None:
            fn = getattr(watch_ctrl, "is_prefetch_active", None)
            if callable(fn) and fn():
                return True
        return False

    def run(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            self.toast("OCR", "Проверка OCR уже выполняется.", "info")
            return
        if self._is_ocr_active_on_parent():
            self.toast(
                "OCR",
                "Дождитесь завершения текущего распознавания.",
                "info",
            )
            return
        if resource_profile_from_environment().economy_memory_policy and COORDINATOR.is_busy():
            self.toast(
                "OCR",
                "Дождитесь завершения текущей тяжёлой операции OCR/backup.",
                "info",
            )
            return

        self.toast(
            "OCR",
            "Проверяем модели и запуск локального OCR (ONNX). Программой можно продолжать пользоваться.",
            "info",
        )
        thread = _OcrDiagnosticThread(self)
        thread.completed.connect(self._on_completed)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._clear_thread)
        self._thread = thread
        thread.start()

    def _on_completed(self, ok: bool, details: str) -> None:
        parent = self.parent()
        if parent is None or getattr(parent, "_is_closing", False):
            return
        if ok:
            self.toast("OCR", "OCR работает: локальный OCR (ONNX) и модели успешно инициализированы.", "success")
            QMessageBox.information(
                parent,
                "Проверка OCR",
                "OCR работает корректно.\n\n" + details,
            )
        else:
            self.toast("OCR", "Проверка OCR выявила ошибку.", "error")
            QMessageBox.critical(
                parent,
                "Ошибка OCR",
                "Не удалось инициализировать OCR.\n\n" + details,
            )

    def _clear_thread(self) -> None:
        self._thread = None
