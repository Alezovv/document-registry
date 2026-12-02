from __future__ import annotations

import logging
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from shiboken6 import isValid

from app.import_workers import OCR_IDLE_UNLOAD_SECONDS, finalize_ocr_batch_memory

logger = logging.getLogger(__name__)


class WindowLifecycleMixin:
    """Mixin providing child dialog tracking and clean shutdown logic for MainWindow."""

    def _init_lifecycle(self) -> None:
        self._is_closing: bool = False
        self._closing_for_update: bool = False
        self._active_dialogs: set[QDialog] = set()
        self._ocr_idle_timer = QTimer(self)
        self._ocr_idle_timer.setSingleShot(True)
        self._ocr_idle_timer.setInterval(OCR_IDLE_UNLOAD_SECONDS * 1000)
        self._ocr_idle_timer.timeout.connect(self._on_ocr_idle_timeout)

    def _bind_ocr_idle_signals(self) -> None:
        import_ctrl = getattr(self, "import_controller", None)
        if import_ctrl is not None:
            for sig_name in ("batch_finished", "finished"):
                sig = getattr(import_ctrl, sig_name, None)
                if sig is not None:
                    sig.connect(self._schedule_ocr_idle_unload)
            ocr_sig = getattr(import_ctrl, "ocr_started", None)
            if ocr_sig is not None:
                ocr_sig.connect(self._cancel_ocr_idle_unload)
        watch_ctrl = getattr(self, "watch_folder_controller", None)
        if watch_ctrl is not None:
            watch_ctrl.prefetch_started.connect(self._cancel_ocr_idle_unload)
            watch_ctrl.prefetch_finished.connect(self._schedule_ocr_idle_unload)

    def _bind_sidebar_status_signals(self) -> None:
        import_ctrl = getattr(self, "import_controller", None)
        if import_ctrl is not None:
            for sig_name in ("ocr_started", "ocr_finished", "batch_finished", "finished"):
                sig = getattr(import_ctrl, sig_name, None)
                if sig is not None:
                    sig.connect(self._refresh_sidebar_status)
        watch_ctrl = getattr(self, "watch_folder_controller", None)
        if watch_ctrl is not None:
            watch_ctrl.prefetch_started.connect(lambda *_a: self._refresh_sidebar_status())
            watch_ctrl.prefetch_finished.connect(lambda *_a: self._refresh_sidebar_status())
        backup_ctrl = getattr(self, "backup_controller", None)
        if backup_ctrl is not None:
            backup_ctrl.busy_changed.connect(
                lambda busy: self._refresh_sidebar_status(backup_busy=bool(busy))
            )
        self._refresh_sidebar_status()

    def _refresh_sidebar_status(self, *, backup_busy: bool | None = None) -> None:
        sidebar = getattr(self, "sidebar", None)
        if sidebar is None or not hasattr(sidebar, "set_system_status"):
            return
        if backup_busy is None:
            backup_ctrl = getattr(self, "backup_controller", None)
            worker = getattr(backup_ctrl, "worker", None)
            try:
                backup_busy = bool(worker is not None and worker.isRunning())
            except RuntimeError:
                backup_busy = False
        if backup_busy:
            sidebar.set_system_status("Резервное копирование…", "busy")
            return
        import_ctrl = getattr(self, "import_controller", None)
        if import_ctrl is not None and getattr(import_ctrl, "is_ocr_busy", lambda: False)():
            sidebar.set_system_status("Выполняется OCR…", "busy")
            return
        watch_ctrl = getattr(self, "watch_folder_controller", None)
        if watch_ctrl is not None and getattr(watch_ctrl, "is_prefetch_active", lambda: False)():
            sidebar.set_system_status("Фоновая подготовка…", "info")
            return
        sidebar.set_system_status("Готово", "idle")

    def _flush_notes_if_loaded(self) -> bool:
        notes_page = getattr(self, "notes_page", None)
        if notes_page is None:
            return True
        if hasattr(notes_page, "ensure_saved"):
            try:
                return bool(notes_page.ensure_saved())
            except Exception:
                logger.exception("Ошибка при сохранении заметок")
                return False
        if hasattr(notes_page, "flush_pending_save"):
            try:
                if hasattr(notes_page, "_dirty_note_id") and getattr(notes_page, "_dirty_note_id", None) is None:
                    return True
                return bool(notes_page.flush_pending_save())
            except Exception:
                logger.exception("Ошибка при сохранении заметок")
                return False
        return True

    def _reload_notes_after_db_change(self) -> None:
        notes_page = getattr(self, "notes_page", None)
        if notes_page is not None and hasattr(notes_page, "reload_after_db_change"):
            try:
                notes_page.reload_after_db_change()
            except Exception:
                logger.exception("Ошибка при обновлении заметок после изменения БД")

    @staticmethod
    def _is_ocr_busy_for_idle(window) -> bool:
        import_ctrl = getattr(window, "import_controller", None)
        if import_ctrl is not None:
            busy_fn = getattr(import_ctrl, "is_ocr_busy", None) or getattr(
                import_ctrl, "is_import_active", None
            )
            if callable(busy_fn) and busy_fn():
                return True
        watch_ctrl = getattr(window, "watch_folder_controller", None)
        if watch_ctrl is not None and hasattr(watch_ctrl, "is_prefetch_active") and watch_ctrl.is_prefetch_active():
            return True
        return False

    def _cancel_ocr_idle_unload(self, *_args) -> None:
        timer = getattr(self, "_ocr_idle_timer", None)
        if timer is not None:
            timer.stop()

    def _schedule_ocr_idle_unload(self, *_args) -> None:
        if getattr(self, "_is_closing", False) or WindowLifecycleMixin._is_ocr_busy_for_idle(self):
            return
        timer = getattr(self, "_ocr_idle_timer", None)
        if timer is not None:
            timer.start(OCR_IDLE_UNLOAD_SECONDS * 1000)

    def _on_ocr_idle_timeout(self) -> None:
        if getattr(self, "_is_closing", False) or WindowLifecycleMixin._is_ocr_busy_for_idle(self):
            return
        finalize_ocr_batch_memory(force_release=True)

    def register_dialog(self, dialog: QDialog) -> None:
        """Register an active child or top-level dialog with MainWindow."""
        if dialog is not None:
            self._active_dialogs.add(dialog)
            try:
                dialog.finished.connect(lambda *_: self.unregister_dialog(dialog))
            except Exception:
                pass
            try:
                dialog.destroyed.connect(lambda *_: self._active_dialogs.discard(dialog))
            except Exception:
                pass

    def unregister_dialog(self, dialog: QDialog) -> None:
        """Unregister a finished dialog."""
        self._active_dialogs.discard(dialog)

    def get_active_dialogs(self) -> list[QDialog]:
        """Return currently living and visible registered dialogs."""
        valid_dialogs = []
        for d in list(self._active_dialogs):
            try:
                if isValid(d) and d.isVisible():
                    valid_dialogs.append(d)
            except Exception:
                pass
        return valid_dialogs

    def _running_shutdown_tasks(self) -> list[str]:
        """Return names of workers that must finish before MainWindow is destroyed."""
        tasks: list[tuple[str, object | None]] = []

        diagnostics = getattr(self, "ocr_diagnostics_controller", None)
        tasks.append(("диагностика OCR", getattr(diagnostics, "_thread", None)))

        diag_center = getattr(self, "diagnostics_controller", None)
        tasks.append(("проверка целостности данных", getattr(diag_center, "_integrity_worker", None)))
        for stale_worker in getattr(diag_center, "_stale_integrity_workers", ()) or ():
            tasks.append(("проверка целостности данных", stale_worker))

        backup = getattr(self, "backup_controller", None)
        tasks.append(("резервное копирование", getattr(backup, "worker", None)))

        legacy = getattr(self, "legacy_import_controller", None)
        tasks.append(("импорт старой базы", getattr(legacy, "worker", None)))

        search = getattr(self, "search_index_controller", None)
        tasks.append(("обновление поискового индекса", getattr(search, "worker", None)))

        health_monitor = getattr(self, "data_health_monitor", None)
        tasks.append(("проверка состояния данных", getattr(health_monitor, "_worker", None)))

        watch_folder = getattr(self, "watch_folder_controller", None)
        tasks.append(("фоновое сканирование папки сканера", getattr(watch_folder, "_scan_worker", None)))
        for stale_scan in getattr(watch_folder, "_stale_scan_workers", ()) or ():
            tasks.append(("фоновое сканирование папки сканера", stale_scan))
        tasks.append(("фоновый предпрогон папки сканера", getattr(watch_folder, "_prefetch_worker", None)))
        tasks.append(("первичная индексация папки наблюдения", getattr(watch_folder, "_baseline_worker", None)))
        tasks.append(("фоновый опрос папки наблюдения", getattr(watch_folder, "_pipeline_scan_worker", None)))
        tasks.append(("фоновое распознавание папки наблюдения", getattr(watch_folder, "_ocr_worker", None)))
        for stale_watch in getattr(watch_folder, "_stale_watch_workers", ()) or ():
            tasks.append(("фоновая задача папки наблюдения", stale_watch))

        export = getattr(self, "export_controller", None)
        tasks.append(("экспорт Excel", getattr(export, "worker", None)))

        shahmatka = getattr(self, "shahmatka_page", None)
        tasks.append(("генерация шахматки", getattr(shahmatka, "_generation_worker", None)))

        updates = getattr(self, "update_controller", None)
        for attr, label in (
            ("_check_thread", "проверка обновлений"),
            ("_rollback_check_thread", "список версий для отката"),
            ("_prepare_thread", "подготовка пакета обновления"),
            ("_rollback_backup_thread", "резервная копия перед откатом"),
        ):
            tasks.append((label, getattr(updates, attr, None)))

        importer = getattr(self, "import_controller", None)
        dialog = getattr(importer, "dialog", None)
        if dialog is not None:
            tasks.append(("OCR-обработка документов", getattr(dialog, "worker", None)))
            tasks.append(("разбор результата OCR", getattr(dialog, "parser_worker", None)))
            tasks.append(("фоновый предпрогон OCR", getattr(dialog, "_prefetch_worker", None)))
            if hasattr(dialog, "all_workers"):
                for worker in dialog.all_workers():
                    tasks.append(("фоновая задача OCR/импорта", worker))

        # Include Qt workers parented to the main window. Some controllers
        # create their QThreads without a QObject parent, hence the explicit
        # references collected above are still necessary.
        try:
            tasks.extend(("фоновая задача Qt", thread) for thread in self.findChildren(QThread))
        except Exception:
            pass

        running: list[str] = []
        seen: set[int] = set()
        for label, thread in tasks:
            if thread is None or id(thread) in seen:
                continue
            seen.add(id(thread))
            try:
                if thread.isRunning():
                    running.append(label)
            except RuntimeError:
                # The underlying C++ object has already been deleted.
                continue
            except Exception:
                logger.debug("Не удалось проверить состояние потока %s", label, exc_info=True)
        return running

    def _maybe_auto_backup(self):
        if getattr(self, "_is_closing", False):
            return
        import_ctrl = getattr(self, "import_controller", None)
        if import_ctrl is not None and hasattr(import_ctrl, "is_import_active") and import_ctrl.is_import_active():
            logger.info("Еженедельный автобэкап отложен: активен импорт документов")
            if hasattr(self, "_auto_backup_timer"):
                self._auto_backup_timer.setSingleShot(True)
                self._auto_backup_timer.start(150_000)
            return
        try:
            started = self.backup_controller.maybe_create_auto_backup(
                self.auto_backup_path,
                interval_days=7,
            )
            if started:
                logger.info("Запущен еженедельный автобэкап: %s", self.auto_backup_path)
        except Exception:
            logger.exception("Не удалось запустить автоматический backup")
        finally:
            if not getattr(self, "_is_closing", False) and hasattr(self, "_auto_backup_timer"):
                self._auto_backup_timer.setSingleShot(False)
                self._auto_backup_timer.setInterval(6 * 60 * 60 * 1000)
                if not self._auto_backup_timer.isActive():
                    self._auto_backup_timer.start()

    @staticmethod
    def _restore_window_subsystems(window) -> None:
        """Re-enable background timers/controllers after aborted shutdown or update hand-off."""
        window._is_closing = False
        for name in ("import_controller", "request_controller"):
            controller = getattr(window, name, None)
            if controller is not None and hasattr(controller, "_is_closing"):
                controller._is_closing = False
        watch_ctrl = getattr(window, "watch_folder_controller", None)
        if watch_ctrl is not None:
            try:
                watch_ctrl._stopped = False
                if hasattr(watch_ctrl, "refresh_now"):
                    watch_ctrl.refresh_now()
            except Exception:
                pass
        health_monitor = getattr(window, "data_health_monitor", None)
        if health_monitor is not None:
            try:
                health_monitor._stopped = False
                monitor_timer = getattr(health_monitor, "timer", None)
                if monitor_timer is not None:
                    monitor_timer.start()
            except Exception:
                pass
        search_ctrl = getattr(window, "search_index_controller", None)
        if search_ctrl is not None and hasattr(search_ctrl, "_stopped"):
            try:
                search_ctrl._stopped = False
            except Exception:
                pass
        update_timer = getattr(window, "_update_timer", None)
        if update_timer is not None:
            try:
                update_timer.start()
            except Exception:
                pass
        update_ctrl = getattr(window, "update_controller", None)
        if update_ctrl is not None and hasattr(update_ctrl, "_stopped"):
            update_ctrl._stopped = False
        auto_backup_timer = getattr(window, "_auto_backup_timer", None)
        if auto_backup_timer is not None:
            try:
                auto_backup_timer.setSingleShot(True)
                auto_backup_timer.start(120_000)
            except Exception:
                pass

    def _restore_background_subsystems(self) -> None:
        """Re-enable background timers/controllers after aborted shutdown or update hand-off."""
        WindowLifecycleMixin._restore_window_subsystems(self)

    def closeEvent(self, event):
        """Cleanly close all dialogs and terminate/interrupt background tasks."""
        # When the updater hand-off has successfully completed (the updater
        # window is visible and waiting for us to exit), UpdateController sets
        # _closing_for_update=True before calling QApplication.quit(). In that
        # case we must not ignore closeEvent() or block on modal prompts, so the
        # process exits cleanly and the updater can proceed with the file-swap.
        # Any re-entrant close events arriving *before* hand-off (while the
        # rollback backup or updater launch is still running) must still be ignored.
        closing_for_update = bool(getattr(self, "_closing_for_update", False))

        updates = getattr(self, "update_controller", None)
        if not closing_for_update and getattr(updates, "install_in_progress", False):
            # The updater hand-off pumps Qt events. Reject re-entrant close
            # events while a safety backup is running or the updater is taking
            # ownership of the installation directory.
            event.ignore()
            return

        # A few long-running workers do not support safe mid-operation cancellation
        # (database restore/merge, XLSX exports and chessboard generation). Check
        # them before force-closing their parent dialogs/widgets.
        non_cancellable: list[str] = []
        if not closing_for_update:
            try:
                for thread in self.findChildren(QThread):
                    try:
                        if not thread.isRunning():
                            continue
                        worker_name = type(thread).__name__
                        labels = {
                            "_DatabaseOperationWorker": "восстановление/слияние базы данных",
                            "ExportWorker": "экспорт Excel",
                            "ShahmatkaWorker": "генерация шахматки",
                        }
                        if worker_name in labels:
                            non_cancellable.append(labels[worker_name])
                    except RuntimeError:
                        continue
            except Exception:
                logger.debug("Не удалось выполнить предварительную проверку потоков", exc_info=True)

            backup = getattr(self, "backup_controller", None)
            backup_worker = getattr(backup, "worker", None)
            try:
                if (
                    getattr(backup, "_current_operation", None) == "restore"
                    and backup_worker is not None
                    and backup_worker.isRunning()
                ):
                    non_cancellable.append("восстановление из резервной копии")
            except RuntimeError:
                pass

        if non_cancellable:
            event.ignore()
            details = ", ".join(dict.fromkeys(non_cancellable))
            QMessageBox.information(
                self,
                "Операции ещё выполняются",
                "Программа не будет закрыта, пока завершаются операции:\n"
                f"{details}\n\nПовторите закрытие после завершения.",
            )
            return

        if not closing_for_update and not self._flush_notes_if_loaded():
            event.ignore()
            QMessageBox.warning(
                self,
                "Заметки не сохранены",
                "Не удалось сохранить изменения в заметках. Сохраните данные или проверьте доступ к базе данных перед закрытием.",
            )
            return

        self._is_closing = True
        if closing_for_update:
            self._flush_notes_if_loaded()

        # 1. Stop import workers first without tearing down interactive dialogs
        # until we confirm background shutdown tasks have exited.
        import_ctrl = getattr(self, "import_controller", None)
        if import_ctrl is not None:
            try:
                if hasattr(import_ctrl, "stop_workers_only"):
                    import_ctrl.stop_workers_only()
                else:
                    import_ctrl.close_active_dialogs()
            except Exception:
                logger.exception("Ошибка при остановке воркеров import_controller")

        # 2. Stop OCR diagnostics thread and integrity check worker if running
        if hasattr(self, "ocr_diagnostics_controller") and self.ocr_diagnostics_controller is not None:
            try:
                thread = getattr(self.ocr_diagnostics_controller, "_thread", None)
                if thread is not None and thread.isRunning():
                    thread.requestInterruption()
                    thread.wait(2000)
            except Exception:
                pass
        if hasattr(self, "diagnostics_controller") and self.diagnostics_controller is not None:
            try:
                if hasattr(self.diagnostics_controller, "_stop_integrity_worker"):
                    self.diagnostics_controller._stop_integrity_worker()
            except Exception:
                pass

        # 4. Stop backup worker if running
        if hasattr(self, "backup_controller") and self.backup_controller is not None:
            try:
                if hasattr(self.backup_controller, "stop"):
                    self.backup_controller.stop()
                else:
                    worker = getattr(self.backup_controller, "worker", None)
                    if worker is not None and worker.isRunning():
                        worker.requestInterruption()
                        worker.wait(2000)
            except Exception:
                pass

        # 5. Stop legacy import worker if running
        if hasattr(self, "legacy_import_controller") and self.legacy_import_controller is not None:
            try:
                if hasattr(self.legacy_import_controller, "stop"):
                    self.legacy_import_controller.stop()
                else:
                    worker = getattr(self.legacy_import_controller, "worker", None)
                    if worker is not None and worker.isRunning():
                        worker.requestInterruption()
                        worker.wait(2000)
            except Exception:
                pass

        # 6. Stop search index backfill worker and data health monitor if running
        if hasattr(self, "search_index_controller") and self.search_index_controller is not None:
            try:
                self.search_index_controller.shutdown()
            except Exception:
                pass
        if hasattr(self, "data_health_monitor") and self.data_health_monitor is not None:
            try:
                self.data_health_monitor.stop()
            except Exception:
                pass
        if hasattr(self, "watch_folder_controller") and self.watch_folder_controller is not None:
            try:
                self.watch_folder_controller.stop()
            except Exception:
                pass

        # 7. Stop periodic update timers / threads
        if hasattr(self, "_ocr_idle_timer") and self._ocr_idle_timer is not None:
            try:
                self._ocr_idle_timer.stop()
            except Exception:
                pass
        if hasattr(self, "_auto_backup_timer") and self._auto_backup_timer is not None:
            try:
                self._auto_backup_timer.stop()
            except Exception:
                pass
        if hasattr(self, "_update_timer") and self._update_timer is not None:
            try:
                self._update_timer.stop()
            except Exception:
                pass
        for timer in getattr(self, "_startup_update_timers", ()) or ():
            try:
                timer.stop()
            except Exception:
                pass
        if hasattr(self, "update_controller") and self.update_controller is not None:
            try:
                if hasattr(self.update_controller, "stop"):
                    self.update_controller.stop()
                else:
                    for t in (
                        getattr(self.update_controller, "_check_thread", None),
                        getattr(self.update_controller, "_rollback_check_thread", None),
                        getattr(self.update_controller, "_prepare_thread", None),
                    ):
                        if t is not None and t.isRunning():
                            t.requestInterruption()
                            t.wait(1500)
                    if hasattr(self.update_controller, "_close_progress_dialog"):
                        self.update_controller._close_progress_dialog()
            except Exception:
                pass

        still_running = self._running_shutdown_tasks()
        if still_running:
            if closing_for_update:
                updates = getattr(self, "update_controller", None)
                if updates is not None:
                    for attr in (
                        "_check_thread",
                        "_rollback_check_thread",
                        "_prepare_thread",
                        "_rollback_backup_thread",
                    ):
                        t = getattr(updates, attr, None)
                        try:
                            if t is not None and t.isRunning():
                                t.requestInterruption()
                                t.quit()
                                t.wait(1500)
                        except Exception:
                            pass
                try:
                    for thread in list(self.findChildren(QThread)):
                        try:
                            if thread.isRunning():
                                thread.requestInterruption()
                                thread.quit()
                                thread.wait(1500)
                                if thread.isRunning():
                                    thread.setParent(None)
                        except RuntimeError:
                            continue
                except Exception:
                    pass
                still_after_wait = self._running_shutdown_tasks()
                if still_after_wait:
                    logger.warning(
                        "Закрытие для обновления/отката при ещё завершающихся потоках: %s",
                        ", ".join(dict.fromkeys(still_after_wait)),
                    )
            else:
                WindowLifecycleMixin._restore_window_subsystems(self)
                event.ignore()
                details = ", ".join(dict.fromkeys(still_running))
                QMessageBox.information(
                    self,
                    "Завершение операций",
                    "Программа ещё останавливает фоновые операции:\n"
                    f"{details}\n\n"
                    "Данные не будут закрыты принудительно. Подождите завершения остановки и повторите закрытие.",
                )
                return

        # 8. Close interactive controller dialogs only after shutdown is confirmed
        if import_ctrl is not None:
            try:
                import_ctrl.close_active_dialogs()
            except Exception:
                logger.exception("Ошибка при закрытии диалогов import_controller")
        if hasattr(self, "request_controller") and self.request_controller is not None:
            try:
                self.request_controller.close_active_dialog()
            except Exception:
                logger.exception("Ошибка при закрытии диалогов request_controller")

        # 9. Close any remaining registered dialogs
        for dialog in list(self._active_dialogs):
            try:
                if isValid(dialog) and dialog.isVisible():
                    if hasattr(dialog, "force_close"):
                        dialog.force_close()
                    else:
                        dialog.reject()
            except Exception:
                pass
        self._active_dialogs.clear()

        # 10. Also check all top-level QDialogs in the application to ensure clean exit
        app = QApplication.instance()
        if app is not None:
            for widget in app.topLevelWidgets():
                try:
                    if widget is not self and isinstance(widget, QDialog) and isValid(widget) and widget.isVisible():
                        if hasattr(widget, "force_close"):
                            widget.force_close()
                        else:
                            widget.reject()
                except Exception:
                    pass

        event.accept()
