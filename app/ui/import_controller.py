import inspect
import logging
from dataclasses import replace
from pathlib import Path
import warnings

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QDialog, QMessageBox

from app.document_service import DocumentService
from app.import_dialog import ImportDocumentDialog
from app.request_service import RequestService
from app.parser_postprocess import correct_request_with_known_values
from app.ui.dialogs.request_dialog import RequestDialog


logger = logging.getLogger(__name__)


def _filter_supported_kwargs(func, kwargs: dict) -> dict:
    """Return subset of kwargs accepted by func without masking runtime TypeErrors."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return dict(kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


class ImportController(QObject):
    finished = Signal()
    batch_finished = Signal()
    request_saved = Signal()
    ocr_started = Signal()
    ocr_finished = Signal()
    toast_requested = Signal(str, str, str)
    watch_folder_file_skipped = Signal(str)
    watch_folder_file_imported = Signal(str, str)
    watch_folder_draft_ignored = Signal(str, str)
    watch_folder_draft_skipped_once = Signal(str)
    watch_folder_pipeline_closed = Signal()

    def __init__(
        self,
        request_service: RequestService,
        document_service: DocumentService,
        documents_dir_getter,
        parent=None,
        on_import_started=None,
    ):
        super().__init__(parent)
        self.request_service = request_service
        self.document_service = document_service
        self.documents_dir_getter = documents_dir_getter
        self.parent_widget = parent
        self.on_import_started = on_import_started
        self.dialog: ImportDocumentDialog | None = None
        self.review_dialog: RequestDialog | None = None
        self.active_dialog: RequestDialog | None = None
        self._review_context: dict | None = None
        self._watch_folder_paths: set[str] = set()
        self._fingerprint_stats: dict[str, tuple[int, int]] = {}
        self._is_closing: bool = False
        self._saved_in_current_session: int = 0
        self._pending_watch_paths: list[Path] | None = None
        self._pending_watch_ctrl = None
        self._pending_watch_timer = QTimer(self)
        self._pending_watch_timer.setSingleShot(True)
        self._pending_watch_timer.setInterval(3000)
        self._pending_watch_timer.timeout.connect(self._flush_pending_watch_launch)

    def had_saved_in_session(self) -> bool:
        return self._saved_in_current_session > 0

    def _suppress_watch_folder_prefetch(self, seconds: float = 20.0) -> None:
        watch_ctrl = getattr(self.parent_widget, "watch_folder_controller", None) or getattr(
            self, "watch_folder_controller", None
        )
        if watch_ctrl is not None and hasattr(watch_ctrl, "suppress_prefetch"):
            watch_ctrl.suppress_prefetch(seconds)

    def _get_expected_stat(self, pdf_path: str) -> tuple[int, int] | None:
        return self._fingerprint_stats.get(str(pdf_path))

    def is_import_active(self) -> bool:
        return (
            self.dialog is not None
            or self.review_dialog is not None
            or self.active_dialog is not None
        )

    def is_ocr_busy(self) -> bool:
        """True only while an OCR/prefetch worker in ImportDocumentDialog is running."""
        dialog = self.dialog
        if dialog is None:
            return False
        checker = getattr(dialog, "is_ocr_busy", None)
        if callable(checker):
            try:
                return bool(checker())
            except RuntimeError:
                return False
        for attr in ("worker", "_prefetch_worker"):
            worker = getattr(dialog, attr, None)
            try:
                if worker is not None and worker.isRunning():
                    return True
            except RuntimeError:
                pass
        return False

    def _notify_import_started(self) -> None:
        if callable(self.on_import_started):
            try:
                self.on_import_started()
            except Exception:
                logger.exception("on_import_started callback failed")

    def stop_workers_only(self) -> None:
        """Request shutdown of running import workers without destroying dialogs yet."""
        self._is_closing = True
        self._cancel_pending_watch_launch()
        if self.dialog is not None:
            dlg = self.dialog
            if hasattr(dlg, "stop_workers_and_wait"):
                dlg.stop_workers_and_wait(3000)
            else:
                dlg._closing = True
                dlg._cancel_requested = True
                if hasattr(dlg, "_request_stop_and_close"):
                    dlg._request_stop_and_close()

    def close_active_dialogs(self) -> None:
        self._is_closing = True
        self._cancel_pending_watch_launch()
        if self.review_dialog is not None:
            dlg = self.review_dialog
            self.review_dialog = None
            if hasattr(dlg, "force_close"):
                dlg.force_close()
            else:
                dlg.reject()
            if self.parent_widget is not None and hasattr(dlg, "setParent"):
                try:
                    dlg.setParent(self.parent_widget)
                except Exception:
                    pass
        if self.active_dialog is not None:
            dlg = self.active_dialog
            self.active_dialog = None
            if hasattr(dlg, "force_close"):
                dlg.force_close()
            else:
                dlg.reject()
        if self.dialog is not None:
            dlg = self.dialog
            if hasattr(dlg, "stop_workers_and_wait"):
                dlg.stop_workers_and_wait(3000)
            else:
                dlg._closing = True
                dlg._cancel_requested = True
                dlg._request_stop_and_close()
            if hasattr(dlg, "has_running_workers"):
                still_running = bool(dlg.has_running_workers())
            else:
                still_running = False
                for attr in ("worker", "parser_worker", "_prefetch_worker"):
                    worker = getattr(dlg, attr, None)
                    try:
                        if worker is not None and worker.isRunning():
                            still_running = True
                            break
                    except RuntimeError:
                        pass
            if not still_running:
                self.dialog = None
                dlg.reject()

    def open(self):
        if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
            return
        if self.dialog is not None and getattr(self.dialog, "_closing", False):
            self.toast_requested.emit(
                "Импорт документов",
                "Предыдущий импорт ещё останавливается. Подождите пару секунд.",
                "info",
            )
            return
        self._notify_import_started()
        try:
            from app.import_workers import warmup_ocr_engine_async
            warmup_ocr_engine_async()
        except Exception:
            pass

        if self.review_dialog is not None:
            # One parsed document is waiting for an operator decision. Keep the
            # queue paused, but never block navigation in the main window.
            self.review_dialog.showNormal()
            self.review_dialog.raise_()
            self.review_dialog.activateWindow()
            return
        if self.dialog is not None:
            if self.dialog.property("batch_finished") and not self.dialog.processing:
                self._saved_in_current_session = 0
                self.dialog.prepare_for_new_batch()
            self.dialog.restore_from_background()
            return

        self._saved_in_current_session = 0
        from app.app_paths import get_app_paths
        cache_dir = get_app_paths().data / "parser_cache"
        dialog = ImportDocumentDialog(
            self.parent_widget,
            cache_dir=cache_dir,
            preflight_callback=self._preflight_document,
            can_prefetch_callback=self._can_prefetch_document,
            expected_stat_callback=self._get_expected_stat,
        )
        self.dialog = dialog
        if self.parent_widget is not None and hasattr(self.parent_widget, "register_dialog"):
            self.parent_widget.register_dialog(dialog)
        dialog.request_ready.connect(self._review_and_save)
        dialog.notice.connect(self.toast_requested.emit)
        if hasattr(dialog, "batch_finished"):
            dialog.batch_finished.connect(self.batch_finished.emit)
        if hasattr(dialog, "queue_stopped"):
            dialog.queue_stopped.connect(lambda: self._suppress_watch_folder_prefetch(20.0))
        if hasattr(dialog, "ocr_activity_started"):
            dialog.ocr_activity_started.connect(self.ocr_started.emit)
        if hasattr(dialog, "ocr_activity_finished"):
            dialog.ocr_activity_finished.connect(self.ocr_finished.emit)
        dialog.backgrounded.connect(
            lambda: self.toast_requested.emit(
                "OCR работает в фоне",
                "Очередь документов продолжает обрабатываться. Откройте импорт ещё раз, чтобы вернуть окно.",
                "info",
            )
        )
        dialog.finished.connect(self._on_dialog_finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _cancel_pending_watch_launch(self) -> None:
        self._pending_watch_timer.stop()
        ctrl = self._pending_watch_ctrl
        self._pending_watch_ctrl = None
        self._pending_watch_paths = None
        self._pending_watch_wait_attempts = 0
        if ctrl is not None:
            sig = getattr(ctrl, "prefetch_finished", None)
            if sig is not None:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    try:
                        sig.disconnect(self._on_watch_prefetch_finished)
                    except (RuntimeError, TypeError):
                        pass

    def _on_watch_prefetch_finished(self, _path: str = "", _ok: bool = False) -> None:
        self._flush_pending_watch_launch()

    def _flush_pending_watch_launch(self) -> None:
        paths = self._pending_watch_paths
        ctrl = self._pending_watch_ctrl or getattr(
            self.parent_widget, "watch_folder_controller", None
        ) or getattr(self, "watch_folder_controller", None)
        if not paths or self._is_closing:
            self._cancel_pending_watch_launch()
            return
        dialog = self.dialog
        if dialog is None:
            self._cancel_pending_watch_launch()
            return
        if (
            getattr(dialog, "_closing", False)
            or getattr(dialog, "_cancel_requested", False)
            or getattr(dialog, "_stop_requested", False)
        ):
            self._cancel_pending_watch_launch()
            return
        if ctrl is not None and hasattr(ctrl, "is_prefetch_active") and ctrl.is_prefetch_active():
            if hasattr(ctrl, "cancel_prefetch"):
                ctrl.cancel_prefetch(wait_ms=1000)
            if ctrl.is_prefetch_active():
                attempts = int(getattr(self, "_pending_watch_wait_attempts", 0)) + 1
                if attempts < 20:
                    self._pending_watch_wait_attempts = attempts
                    self._pending_watch_timer.start(1000)
                    return
                logger.warning("Фоновая подготовка Watch Folder не завершилась вовремя; отложенный запуск отменён")
                self._cancel_pending_watch_launch()
                if not dialog.processing and hasattr(dialog, "select_button"):
                    dialog.select_button.setEnabled(True)
                self.toast_requested.emit(
                    "Папка сканера",
                    "Фоновый OCR ещё не остановлен. Подождите завершения остановки и повторите запуск.",
                    "info",
                )
                return
        self._cancel_pending_watch_launch()
        if not dialog.processing and hasattr(dialog, "select_button"):
            dialog.select_button.setEnabled(True)
        if dialog.processing:
            dialog.append_files(paths)
        else:
            dialog.start_batch(paths)

    def import_from_watch_folder(self, paths: list[Path]):
        valid_paths = [
            Path(p) for p in (paths or ())
            if Path(p).exists() and Path(p).is_file() and Path(p).suffix.lower() == ".pdf"
        ]
        if not valid_paths:
            self.toast_requested.emit(
                "Папка сканера",
                "Новых PDF в папке сканера нет.",
                "info",
            )
            return

        for p in valid_paths:
            self._watch_folder_paths.add(self.document_service.normalize_path(p))

        watch_ctrl = getattr(self.parent_widget, "watch_folder_controller", None) or getattr(
            self, "watch_folder_controller", None
        )
        prefetch_active = bool(
            watch_ctrl is not None
            and hasattr(watch_ctrl, "is_prefetch_active")
            and watch_ctrl.is_prefetch_active()
        )
        if prefetch_active and hasattr(watch_ctrl, "cancel_prefetch"):
            watch_ctrl.cancel_prefetch(wait_ms=0)

        self.open()
        dialog = self.dialog
        if dialog is None:
            return
        if dialog.processing:
            dialog.append_files(valid_paths)
            return
        if prefetch_active:
            prior = list(self._pending_watch_paths or [])
            combined = list(prior)
            seen = {str(p) for p in combined}
            for p in valid_paths:
                if str(p) not in seen:
                    seen.add(str(p))
                    combined.append(p)
            self._cancel_pending_watch_launch()
            if hasattr(dialog, "status_indicator"):
                dialog.status_indicator.setStyleSheet("color: #F79009; font-size: 14px;")
            if hasattr(dialog, "status_label"):
                dialog.status_label.setText("Останавливаем фоновую подготовку…")
            if hasattr(dialog, "select_button"):
                dialog.select_button.setEnabled(False)
            if hasattr(dialog, "progress"):
                dialog.progress.setRange(0, 0)
                dialog.progress.show()
            self._pending_watch_ctrl = watch_ctrl
            self._pending_watch_paths = combined
            sig = getattr(watch_ctrl, "prefetch_finished", None)
            if sig is not None:
                sig.connect(self._on_watch_prefetch_finished)
            self._pending_watch_timer.start(3000)
            if not watch_ctrl.is_prefetch_active():
                self._flush_pending_watch_launch()
            return
        dialog.start_batch(valid_paths)

    def open_watch_draft(
        self,
        pdf_path: str | Path,
        request,
        *,
        sha256: str = "",
        diagnostics: dict | None = None,
        ocr_text: str = "",
        watch_rel_path: str = "",
        watch_pos: int | None = None,
        watch_total: int | None = None,
        has_more_in_queue: bool = False,
    ) -> bool:
        """Open RequestDialog for a pre-OCR'd watch folder draft without re-running OCR."""
        if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
            return False
        if self.review_dialog is not None:
            try:
                self.review_dialog.show()
                self.review_dialog.raise_()
                self.review_dialog.activateWindow()
            except Exception:
                pass
            self.toast_requested.emit(
                "Проверка уже открыта",
                "Сначала завершите проверку текущего документа.",
                "info",
            )
            return False

        target = Path(pdf_path)
        if not target.exists() or not target.is_file():
            self.toast_requested.emit(
                "Файл недоступен",
                f"Файл больше не найден: {target.name}",
                "warning",
            )
            return False

        if diagnostics:
            request._parser_diagnostics = dict(diagnostics)
        if ocr_text:
            request._ocr_text = str(ocr_text)
        if sha256:
            request._expected_source_sha256 = str(sha256).strip().lower()
        request._watch_draft_origin = True
        request._watch_rel_path = str(watch_rel_path or target.name)
        request._watch_file_name = target.name
        request._watch_pos = int(watch_pos) if watch_pos is not None else 1
        request._watch_total = int(watch_total) if watch_total is not None else 1
        request._watch_has_more = bool(has_more_in_queue)
        self._review_and_save(request, str(target))
        return self.review_dialog is not None

    def _on_dialog_finished(self, _result):
        self._cancel_pending_watch_launch()
        if self.dialog is not None and self.parent_widget is not None and hasattr(self.parent_widget, "unregister_dialog"):
            self.parent_widget.unregister_dialog(self.dialog)
        self.dialog = None
        self._watch_folder_paths.clear()
        review = self.review_dialog
        if review is not None and not getattr(self, "_is_closing", False):
            try:
                visible = bool(review.isVisible()) if hasattr(review, "isVisible") else True
                if visible and hasattr(review, "close"):
                    review.close()
            except RuntimeError:
                pass
        self.finished.emit()

    def _choose_duplicate_action(self, duplicate, *, initial: bool) -> str:
        box = QMessageBox(self.parent_widget)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Документ уже существует")
        box.setText("Этот PDF уже зарегистрирован в реестре.")
        box.setInformativeText(
            f"Запись: #{duplicate.id}\n"
            f"Файл: {Path(duplicate.source_document).name}\n\n"
            "Проверка выполнена по SHA-256 содержимого, поэтому переименование файла не скрывает дубликат."
        )
        open_button = box.addButton("Открыть существующую запись", QMessageBox.ButtonRole.AcceptRole)
        force_button = box.addButton("Импортировать копию", QMessageBox.ButtonRole.ActionRole)
        skip_button = box.addButton("Пропустить", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == open_button:
            self._open_existing_request(duplicate)
            return "open"
        if clicked == force_button:
            return "force"
        if clicked == skip_button:
            return "skip"
        return "skip"

    def _preflight_document(self, pdf_path: str) -> tuple[str, str | None]:
        """Detect duplicates before OCR so repeated PDFs cost almost no RAM/CPU."""
        self._notify_import_started()
        fp = self.request_service.fingerprints.fingerprint(pdf_path)
        sha256 = fp.sha256 if fp is not None else None
        if fp is not None and int(getattr(fp, "mtime_ns", 0) or 0) > 0:
            self._fingerprint_stats[str(pdf_path)] = (int(fp.size_bytes), int(fp.mtime_ns))
        else:
            self._fingerprint_stats.pop(str(pdf_path), None)
        dup_kwargs = _filter_supported_kwargs(
            self.request_service.find_duplicate_document,
            {"fingerprint": fp, "sha256": sha256, "backfill_legacy": False},
        )
        duplicate = self.request_service.find_duplicate_document(pdf_path, **dup_kwargs)
        if duplicate is None:
            return "continue", sha256
        action = self._choose_duplicate_action(duplicate, initial=True)
        return action, sha256

    def _can_prefetch_document(
        self, pdf_path: str, current_sha256: str | None = None
    ) -> tuple[bool, str | None]:
        """Non-interactive duplicate/hash guard for lookahead-1 background OCR."""
        fingerprints = getattr(self.request_service, "fingerprints", None)
        sha256: str | None = None
        if fingerprints is not None:
            fp = fingerprints.fingerprint(pdf_path)
            sha256 = fp.sha256 if fp is not None else None
            if fp is not None and int(getattr(fp, "mtime_ns", 0) or 0) > 0:
                self._fingerprint_stats[str(pdf_path)] = (int(fp.size_bytes), int(fp.mtime_ns))
            else:
                self._fingerprint_stats.pop(str(pdf_path), None)
            if current_sha256 and sha256 and sha256 == current_sha256:
                return False, sha256
            dup_kwargs = _filter_supported_kwargs(
                fingerprints.find_duplicate,
                {"backfill_legacy": False, "fingerprint": fp},
            )
            duplicate = fingerprints.find_duplicate(pdf_path, **dup_kwargs)
            if duplicate is not None:
                return False, sha256
        else:
            duplicate = self.request_service.find_duplicate_document(pdf_path)
            if duplicate is not None:
                return False, None
        return True, sha256

    def _open_existing_request(self, request) -> None:
        request_to_open = request
        force_dirty_on_reopen = False
        while request_to_open is not None:
            if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
                return
            try:
                request_id = int(request_to_open.id)
                diagnostics = self.request_service.get_parser_metadata(request_id) if request_id else {}
                dup_info = self.request_service.get_request_duplicate_info(request_id) if request_id else None
                presented_request = replace(request_to_open)
                dialog = RequestDialog(
                    self.parent_widget,
                    request=request_to_open,
                    documents_dir=self.documents_dir_getter(),
                    suggestions=self.request_service.get_form_suggestions(),
                    parser_diagnostics=diagnostics,
                    duplicate_info=dup_info,
                    request_service=self.request_service,
                )
                if force_dirty_on_reopen:
                    dialog._is_dirty = True
                    force_dirty_on_reopen = False
                self.active_dialog = dialog
                if self.parent_widget is not None and hasattr(self.parent_widget, "register_dialog"):
                    self.parent_widget.register_dialog(dialog)
                try:
                    result = dialog.exec()
                    switch_target_id = dialog.switch_target_request_id
                    switch_save_current = bool(dialog.switch_save_current)
                    dialog_request = None
                    dialog_request_error = None
                    if result == QDialog.DialogCode.Accepted or (
                        result == RequestDialog.SWITCH_REQUEST_RESULT and switch_save_current
                    ):
                        try:
                            dialog_request = dialog.get_request()
                        except Exception as error:
                            dialog_request_error = error
                finally:
                    self.active_dialog = None
                    if self.parent_widget is not None and hasattr(self.parent_widget, "unregister_dialog"):
                        self.parent_widget.unregister_dialog(dialog)
                    dialog.deleteLater()
                if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
                    return
                if result == RequestDialog.DELETE_RESULT:
                    self.request_service.delete_request(request_id)
                    if hasattr(self.parent_widget, "load_requests"):
                        self.parent_widget.load_requests()
                    self.toast_requested.emit("Запрос удалён", "Запрос успешно удалён из реестра.", "warning")
                    return
                if result == RequestDialog.SWITCH_REQUEST_RESULT:
                    target_id = switch_target_id
                    if target_id is None:
                        return
                    if switch_save_current:
                        if dialog_request_error is not None:
                            QMessageBox.critical(
                                self.parent_widget,
                                "Ошибка формы",
                                f"Не удалось прочитать данные запроса:\n\n{dialog_request_error}",
                            )
                            return
                        updated = dialog_request
                        try:
                            self.request_service.update_request(updated)
                            try:
                                self.request_service.learn_parser_corrections(
                                    presented_request, updated, context=diagnostics
                                )
                            except Exception:
                                logger.exception("Не удалось сохранить обучение коррекций parser")
                            if hasattr(self.parent_widget, "load_requests"):
                                self.parent_widget.load_requests()
                        except Exception as error:
                            logger.exception("Не удалось сохранить запрос перед переключением")
                            QMessageBox.critical(
                                self.parent_widget,
                                "Ошибка сохранения",
                                f"Не удалось сохранить запрос #{request_id}. Вы можете повторить сохранение.\n\n{error}",
                            )
                            request_to_open = updated
                            force_dirty_on_reopen = True
                            continue
                    target = self.request_service.get_request(int(target_id))
                    if target is None:
                        QMessageBox.warning(
                            self.parent_widget,
                            "Запрос не найден",
                            f"Связанный запрос #{target_id} больше не существует.",
                        )
                        request_to_open = self.request_service.get_request(request_id)
                        continue
                    request_to_open = target
                    continue
                if result == QDialog.DialogCode.Accepted:
                    if dialog_request_error is not None:
                        QMessageBox.critical(
                            self.parent_widget,
                            "Ошибка формы",
                            f"Не удалось прочитать данные запроса:\n\n{dialog_request_error}",
                        )
                        return
                    try:
                        updated = dialog_request
                        self.request_service.update_request(updated)
                        try:
                            self.request_service.learn_parser_corrections(
                                presented_request, updated, context=diagnostics
                            )
                        except Exception:
                            logger.exception("Не удалось сохранить обучение коррекций parser")
                        if hasattr(self.parent_widget, "load_requests"):
                            self.parent_widget.load_requests()
                        self.toast_requested.emit("Запрос обновлён", f"Запись #{updated.id} сохранена.", "success")
                        return
                    except Exception as error:
                        logger.exception("Ошибка обновления запроса из диалога дубликата")
                        QMessageBox.critical(self.parent_widget, "Ошибка сохранения", f"Не удалось обновить запись:\n\n{error}")
                        request_to_open = updated
                        force_dirty_on_reopen = True
                        continue
                return
            except Exception as error:
                logger.exception("Не удалось открыть существующую запись-дубликат")
                QMessageBox.warning(self.parent_widget, "Дубликат", f"Не удалось открыть запись:\n{error}")
                return

    def _open_document(self, path: str | Path):
        try:
            target = Path(path)
            if (
                not target.exists()
                or target.is_symlink()
                or not target.is_file()
                or target.suffix.lower() != ".pdf"
            ):
                logger.warning("Отказ открытия не-PDF или некорректного файла: %s", path)
                QMessageBox.warning(
                    self.parent_widget,
                    "Ошибка",
                    f"Можно открывать только существующие PDF-файлы:\n{path}",
                )
                return
            url = QUrl.fromLocalFile(str(target))
            if not QDesktopServices.openUrl(url):
                QMessageBox.warning(self.parent_widget, "Ошибка", f"Не удалось открыть документ:\n{path}")
        except Exception as error:
            logger.exception("Ошибка открытия документа %s", path)
            QMessageBox.warning(self.parent_widget, "Ошибка", f"Произошла непредвиденная ошибка:\n{error}")

    def _review_and_save(self, request, pdf_path: str):
        """Open parsed-document review without blocking the main window."""
        if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
            logger.info("Пропуск review: приложение закрывается")
            if self.dialog is not None:
                self.dialog.complete_review("skipped")
            return
        if self.dialog is not None and getattr(self.dialog, "_stop_requested", False) is True:
            return

        if self.review_dialog is not None:
            logger.error("Получен второй запрос на review, пока предыдущий ещё открыт")
            if self.dialog is not None:
                self.dialog.complete_review("error")
            return

        diagnostics = getattr(request, "_parser_diagnostics", {}) or {}
        ocr_text = str(getattr(request, "_ocr_text", "") or "")
        allow_duplicate = bool(getattr(request, "_allow_duplicate", False))
        watch_queue_mode = bool(getattr(request, "_watch_draft_origin", False))
        watch_rel_path = str(getattr(request, "_watch_rel_path", "") or "")
        watch_file_name = str(getattr(request, "_watch_file_name", "") or Path(pdf_path).name)
        watch_pos = getattr(request, "_watch_pos", None)
        watch_total = getattr(request, "_watch_total", None)
        watch_has_more = bool(getattr(request, "_watch_has_more", False))
        expected_source_sha256 = str(
            getattr(request, "_expected_source_sha256", "")
            or (getattr(self.dialog, "_current_sha256", "") if self.dialog is not None else "")
            or ""
        ).strip().lower()
        if not expected_source_sha256 and pdf_path:
            fingerprints = getattr(self.request_service, "fingerprints", None)
            if fingerprints is not None and hasattr(fingerprints, "fingerprint"):
                try:
                    fp = fingerprints.fingerprint(pdf_path)
                    if fp is not None and getattr(fp, "sha256", ""):
                        expected_source_sha256 = str(fp.sha256).strip().lower()
                except Exception:
                    expected_source_sha256 = ""
        already_preflighted = (
            self.dialog is not None
            and getattr(self.dialog, "_preflight_done_index", -1)
            == getattr(self.dialog, "current_index", -2)
            and str(getattr(self.dialog, "pdf_path", "") or "") == str(pdf_path)
        )
        manual_review_started = False
        try:
            if not allow_duplicate and not already_preflighted:
                cached_sha = expected_source_sha256 or (
                    getattr(self.dialog, "_current_sha256", None)
                    if self.dialog is not None
                    else None
                )
                dup_kwargs = _filter_supported_kwargs(
                    self.request_service.find_duplicate_document,
                    {"sha256": cached_sha, "backfill_legacy": False},
                )
                duplicate = self.request_service.find_duplicate_document(pdf_path, **dup_kwargs)
                if duplicate is not None:
                    action = self._choose_duplicate_action(duplicate, initial=True)
                    if action in {"open", "skip"}:
                        if self.dialog is not None:
                            self.dialog.complete_review("skipped")
                        if watch_queue_mode:
                            if action == "skip":
                                self.watch_folder_draft_skipped_once.emit(watch_rel_path)
                            else:
                                self.watch_folder_pipeline_closed.emit()
                        return
                    allow_duplicate = action == "force"

            request.source_document = pdf_path
            if self.dialog is not None:
                self.dialog.begin_manual_review()
                manual_review_started = True

            request = self.request_service.apply_parser_corrections(request, context=diagnostics)
            suggestions = self.request_service.get_form_suggestions()
            request = correct_request_with_known_values(request, suggestions)
            if ocr_text:
                request._ocr_text = ocr_text
            presented_request = replace(request)

            batch_index: int | None = None
            batch_total: int | None = None
            has_more_in_queue = False
            if self.dialog is not None:
                total_files = int(getattr(self.dialog, "total_files", 0) or 0)
                cur_index = int(getattr(self.dialog, "current_index", 0) or 0)
                if total_files > 0:
                    batch_index = cur_index + 1
                    batch_total = total_files
                    has_more_in_queue = (cur_index + 1) < total_files

            if watch_queue_mode:
                has_more_in_queue = watch_has_more

            # This window is deliberately parentless and non-modal. On Windows
            # an owned/modal dialog can minimize or disable its owner. A true
            # top-level review window lets the operator use Registry/Search and
            # other tabs while the import queue waits for this decision.
            review = RequestDialog(
                None,
                request=request,
                documents_dir=self.documents_dir_getter(),
                suggestions=suggestions,
                parser_diagnostics=diagnostics or {},
                request_service=self.request_service,
                batch_index=batch_index,
                batch_total=batch_total,
                has_more_in_queue=has_more_in_queue,
                watch_queue_mode=watch_queue_mode,
                watch_file_name=watch_file_name,
                watch_pos=watch_pos,
                watch_total=watch_total,
                watch_source_path=pdf_path,
            )
            review.setWindowModality(Qt.WindowModality.NonModal)
            review.setModal(False)
            if self.parent_widget is not None:
                review.setWindowIcon(self.parent_widget.windowIcon())
                if hasattr(self.parent_widget, "register_dialog"):
                    self.parent_widget.register_dialog(review)

            self.review_dialog = review
            self._review_context = {
                "pdf_path": str(pdf_path),
                "expected_source_sha256": expected_source_sha256,
                "diagnostics": diagnostics,
                "ocr_text": ocr_text,
                "allow_duplicate": allow_duplicate,
                "presented_request": presented_request,
                "manual_review_started": manual_review_started,
                "watch_draft_origin": watch_queue_mode,
                "watch_rel_path": watch_rel_path,
            }
            review.finished.connect(self._on_review_finished)
            review.show()
            review.raise_()
            review.activateWindow()
        except Exception as error:
            logger.exception("Не удалось открыть проверку импортированного документа")
            QMessageBox.critical(
                self.parent_widget,
                "Ошибка проверки",
                f"Не удалось открыть документ для проверки:\n\n{error}",
            )
            if manual_review_started and self.dialog is not None:
                self.dialog.end_manual_review()
                self.dialog.complete_review("error")

    def _on_review_finished(self, result: int):
        review = self.review_dialog
        context = self._review_context or {}
        stop_queue_requested = (
            getattr(review, "stop_queue_requested", False) is True
            if review is not None
            else False
        )
        self.review_dialog = None
        self._review_context = None
        result_code = "skipped"

        if review is not None and self.parent_widget is not None and hasattr(self.parent_widget, "unregister_dialog"):
            self.parent_widget.unregister_dialog(review)

        if self._is_closing or (self.parent_widget is not None and getattr(self.parent_widget, "_is_closing", False)):
            if review is not None:
                review.deleteLater()
            return

        if stop_queue_requested:
            if review is not None:
                review.deleteLater()
            dialog = self.dialog
            if dialog is not None:
                if hasattr(dialog, "stop_queue"):
                    dialog.stop_queue(close_after_stop=True)
                elif hasattr(dialog, "_request_stop_and_close"):
                    dialog._request_stop_and_close()
            self._suppress_watch_folder_prefetch(20.0)
            watch_ctrl = getattr(self.parent_widget, "watch_folder_controller", None) or getattr(
                self, "watch_folder_controller", None
            )
            if watch_ctrl is not None and hasattr(watch_ctrl, "schedule_refresh"):
                watch_ctrl.schedule_refresh()
            return

        try:
            if review is not None and result == RequestDialog.SWITCH_REQUEST_RESULT:
                if context.get("watch_draft_origin", False):
                    self.watch_folder_pipeline_closed.emit()
                if getattr(review, "switch_save_current", False):
                    saved = self._save_reviewed_request(review, context)
                    result_code = "saved" if saved else "skipped"
                target_id = getattr(review, "switch_target_request_id", None)
                if target_id is not None:
                    orig = self.request_service.get_request(int(target_id))
                    if orig is not None:
                        self._open_existing_request(orig)
                return

            if review is not None and context.get("watch_draft_origin", False):
                sha = str(context.get("expected_source_sha256") or "")
                rel = str(context.get("watch_rel_path") or "")
                if result == RequestDialog.WATCH_IGNORE_RESULT:
                    self.watch_folder_draft_ignored.emit(sha, rel)
                    return
                if result == RequestDialog.WATCH_SKIP_RESULT:
                    self.watch_folder_draft_skipped_once.emit(rel)
                    return
                if result != QDialog.DialogCode.Accepted:
                    self.watch_folder_pipeline_closed.emit()
                    return

            if review is None or result != QDialog.DialogCode.Accepted:
                if (
                    result == QDialog.DialogCode.Rejected
                    and not context.get("duplicate_handled", False)
                    and not context.get("watch_draft_origin", False)
                ):
                    self._emit_watch_folder_skip_if_needed(context.get("pdf_path"))
                return

            saved = self._save_reviewed_request(review, context)
            result_code = "saved" if saved else "skipped"
        except Exception as error:
            result_code = "error"
            logger.exception("Ошибка сохранения импортированного документа")
            QMessageBox.critical(
                self.parent_widget,
                "Ошибка сохранения",
                f"Не удалось сохранить документ:\n\n{error}",
            )
        finally:
            if review is not None:
                review.deleteLater()
            dialog = self.dialog
            if context.get("manual_review_started") and dialog is not None:
                dialog.end_manual_review()
            if dialog is not None:
                dialog.complete_review(result_code)

    def _emit_watch_folder_skip_if_needed(self, pdf_path: str | None) -> None:
        if not pdf_path:
            return
        try:
            normalized = self.document_service.normalize_path(pdf_path)
        except Exception:
            normalized = str(pdf_path)
        if normalized not in self._watch_folder_paths:
            return
        sha256 = ""
        fingerprints = getattr(self.request_service, "fingerprints", None)
        if fingerprints is not None and hasattr(fingerprints, "fingerprint"):
            try:
                fp = fingerprints.fingerprint(pdf_path)
                if fp is not None and getattr(fp, "sha256", ""):
                    sha256 = str(fp.sha256).strip().lower()
            except Exception:
                sha256 = ""
        if sha256:
            self.watch_folder_file_skipped.emit(sha256)

    def _save_reviewed_request(self, review, context: dict) -> bool:
        request = review.get_request()
        diagnostics = context.get("diagnostics") or {}
        ocr_text = str(context.get("ocr_text") or "")
        allow_duplicate = bool(context.get("allow_duplicate", False))
        pdf_path = str(context.get("pdf_path") or "")
        expected_source_sha256 = str(context.get("expected_source_sha256") or "").strip().lower()
        presented_request = context.get("presented_request")

        request._allow_duplicate = allow_duplicate
        source_removed = bool(pdf_path) and not bool(request.source_document)
        source_changed = bool(request.source_document) and (
            self.document_service.normalize_path(request.source_document)
            != self.document_service.normalize_path(pdf_path)
        )
        if source_changed or source_removed:
            request._ocr_text = ""
            request._parser_diagnostics = {}
            request._expected_source_sha256 = ""
        else:
            request._parser_diagnostics = diagnostics
            if ocr_text:
                request._ocr_text = ocr_text
            if expected_source_sha256:
                request._expected_source_sha256 = expected_source_sha256

        if source_changed and not allow_duplicate:
            final_duplicate = self.request_service.find_duplicate_document(
                request.source_document, exclude_request_id=request.id
            )
            if final_duplicate is not None:
                action = self._choose_duplicate_action(final_duplicate, initial=False)
                if action in {"open", "skip"}:
                    return False
                allow_duplicate = action == "force"
                request._allow_duplicate = allow_duplicate

        self.request_service.create_request(request)
        self._saved_in_current_session += 1
        self.request_saved.emit()
        if not source_changed:
            learn_context = dict(diagnostics)
            if ocr_text:
                learn_context["raw_text"] = ocr_text
            learned = 0
            try:
                learned = self.request_service.learn_parser_corrections(
                    presented_request, request, context=learn_context
                )
            except Exception:
                logger.exception("Не удалось сохранить обучение коррекций parser")
            if learned:
                logger.info("Сохранено исправлений parser: %s", learned)

        self.toast_requested.emit(
            "Запрос создан", "Документ успешно добавлен в реестр.", "success"
        )
        if not source_changed and not source_removed:
            resolved_sha = str(
                expected_source_sha256 or getattr(request, "_expected_source_sha256", "") or ""
            ).strip().lower()
            if resolved_sha or pdf_path:
                self.watch_folder_file_imported.emit(resolved_sha, str(pdf_path))
        logger.info("Импортирован документ %s", request.source_document)
        return True
