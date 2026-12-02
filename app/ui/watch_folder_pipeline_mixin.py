from __future__ import annotations

import gc
import logging
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from app.background_task_coordinator import COORDINATOR
from app.import_workers import finalize_ocr_batch_memory
from app.settings_service import AppSettings
from app.ui.dialogs.watch_folder_dialogs import (
    WatchFolderArchiveDialog,
    WatchFolderBaselineDialog,
    WatchFolderInboxDialog,
    WatchFolderRelatedRequestDialog,
)
from app.watch_folder_classifier import (
    DEFAULT_INCOMING_MARKERS,
    DEFAULT_OUTGOING_PREFIXES,
    normalize_rule_list,
)
from app import watch_folder_queue
from app.watch_folder_queue import (
    WatchFolderBaselineWorker,
    WatchFolderOcrWorker,
    load_validated_draft,
)
from app.watch_folder_service import WatchPdfEntry
from app.watch_folder_state import (
    DocumentsHashCache,
    STATUS_DRAFT_READY,
    STATUS_ERROR,
    STATUS_IGNORED,
    STATUS_IMPORTED,
    STATUS_NEEDS_REVIEW,
    STATUS_OUTGOING,
    STATUS_QUEUED,
    WatchFolderStateStore,
    _norm_rel_key,
)


logger = logging.getLogger(__name__)


class _WatchFolderPipelineScanWorker(QThread):
    """Background filesystem discovery, two-tick stability filter, hash cache & state sync."""

    scan_finished = Signal(int, bool, object, int)
    scan_failed = Signal(int, str)

    def __init__(
        self,
        generation: int,
        watch_dir: Path,
        service,
        prior_stability: dict[str, tuple[tuple[int, int], int]],
        *,
        require_two_ticks: bool = True,
        docs_dir: Path | None = None,
        docs_hash_cache: DocumentsHashCache | None = None,
        state_store: WatchFolderStateStore | None = None,
        db_known_hashes: set[str] | None = None,
        outgoing_prefixes=None,
        incoming_markers=None,
        ambiguous_policy: str = "incoming",
    ):
        super().__init__(None)
        self.generation = int(generation)
        self.watch_dir = Path(watch_dir)
        self.service = service
        self.prior_stability = dict(prior_stability or {})
        self.require_two_ticks = bool(require_two_ticks)
        self.docs_dir = docs_dir
        self.docs_hash_cache = docs_hash_cache
        self.state_store = state_store
        self.db_known_hashes = set(db_known_hashes or ())
        self.outgoing_prefixes = list(outgoing_prefixes) if outgoing_prefixes is not None else list(DEFAULT_OUTGOING_PREFIXES)
        self.incoming_markers = list(incoming_markers) if incoming_markers is not None else list(DEFAULT_INCOMING_MARKERS)
        self.ambiguous_policy = str(ambiguous_policy or "incoming")

    def run(self) -> None:
        try:
            ok, entries = self.service.discover_pdfs_checked(self.watch_dir)
            if self.isInterruptionRequested():
                return
            if not ok:
                logger.warning("Пропуск синхронизации папки наблюдения (папка недоступна): %s", self.watch_dir)
                rev = self.state_store.state_revision if self.state_store is not None else 0
                self.scan_finished.emit(self.generation, False, self.prior_stability, rev)
                return
            watch_root = self.watch_dir.resolve()
            ready_entries: list[WatchPdfEntry] = []
            ready_rels: set[str] = set()
            next_stability: dict[str, tuple[tuple[int, int], int]] = {}
            for entry in entries:
                if self.isInterruptionRequested():
                    return
                if not self.service.is_file_readable(entry.path):
                    continue
                try:
                    rel_path = entry.path.resolve().relative_to(watch_root).as_posix()
                except Exception:
                    rel_path = entry.name
                sig = (int(entry.size_bytes), int(entry.mtime_ns))
                prev = self.prior_stability.get(rel_path)
                if prev is not None and prev[0] == sig:
                    ticks = prev[1] + 1
                else:
                    ticks = 1
                next_stability[rel_path] = (sig, ticks)
                if not self.require_two_ticks or ticks >= 2:
                    ready_entries.append(entry)
                    ready_rels.add(rel_path)

            if self.state_store is None or not self.state_store.baseline_completed:
                rev = self.state_store.state_revision if self.state_store is not None else 0
                self.scan_finished.emit(self.generation, False, next_stability, rev)
                return

            entries_for_sync = list(ready_entries)
            if self.require_two_ticks:
                for raw_rec in self.state_store.all_records():
                    rel = str(raw_rec.get("rel_path") or "")
                    if rel and rel not in ready_rels and rel in next_stability:
                        # Keep existing record alive while its 2nd stability tick is pending.
                        prev_size = int(raw_rec.get("size") or 0)
                        prev_mtime = int(raw_rec.get("mtime_ns") or 0)
                        name = str(raw_rec.get("name") or Path(rel).name)
                        entries_for_sync.append(
                            WatchPdfEntry(
                                path=self.watch_dir / rel,
                                name=name,
                                size_bytes=prev_size,
                                mtime_ns=prev_mtime,
                                name_lower=name.lower(),
                            )
                        )

            known_hashes = set(self.db_known_hashes) | set(self.state_store.imported_hashes)
            if self.docs_hash_cache is not None and self.docs_dir is not None and self.docs_dir.exists():
                known_hashes |= self.docs_hash_cache.collect_known_hashes(
                    self.docs_dir,
                    database=None,
                    should_cancel=self.isInterruptionRequested,
                    refresh_fs=not self.require_two_ticks,
                )
            if self.isInterruptionRequested():
                return

            sync_result = self.state_store.sync_entries(
                entries_for_sync,
                known_imported_hashes=known_hashes,
                outgoing_prefixes=self.outgoing_prefixes,
                incoming_markers=self.incoming_markers,
                ambiguous_policy=self.ambiguous_policy,
                should_cancel=self.isInterruptionRequested,
                persist=True,
            )
            if sync_result.get("cancelled") or self.isInterruptionRequested():
                return
            self.scan_finished.emit(
                self.generation,
                bool(sync_result.get("changed", False)),
                next_stability,
                int(self.state_store.state_revision),
            )
        except Exception as exc:
            self.scan_failed.emit(self.generation, str(exc))


class WatchFolderPipelineMixin:
    """Stage 2 pipeline mode logic for WatchFolderController."""

    def _init_pipeline(
        self,
        *,
        documents_dir_getter=None,
        state_file: Path | None = None,
        docs_cache_file: Path | None = None,
    ) -> None:
        self._documents_dir_getter = documents_dir_getter
        base_dir = self._resolve_state_base_dir()
        resolved_state = Path(state_file) if state_file else (base_dir / "watch_folder_state.json")
        resolved_cache = (
            Path(docs_cache_file) if docs_cache_file else (base_dir / "documents_hash_cache.json")
        )
        self.state_store = WatchFolderStateStore(resolved_state)
        self.state_store.load()
        self.docs_hash_cache = DocumentsHashCache(resolved_cache)

        self._baseline_worker: WatchFolderBaselineWorker | None = None
        self._pipeline_scan_worker: _WatchFolderPipelineScanWorker | None = None
        self._ocr_worker: WatchFolderOcrWorker | None = None
        self._stale_watch_workers: list[QThread] = []
        self._baseline_generation = 0
        self._pipeline_scan_generation = 0

        self._inbox_dialog: WatchFolderInboxDialog | None = None
        self._archive_dialog: WatchFolderArchiveDialog | None = None
        self._baseline_dialog: WatchFolderBaselineDialog | None = None
        self._related_dialog: WatchFolderRelatedRequestDialog | None = None
        self._poll_stability: dict[str, tuple[tuple[int, int], int]] = {}
        self._last_ui_revision: int = -1
        self._last_ui_paused: bool | None = None
        self._last_ui_configured: bool | None = None
        self._last_ui_ocr_rel: str = ""
        self._pending_ocr_unload: bool = False
        self._review_pipeline_active: bool = False
        self._review_pipeline_skipped_rels: set[str] = set()
        self._review_pipeline_processed: int = 0
        self._review_pipeline_total: int = 0
        self._request_controller = None
        self._registry_page = None
        self._settings_page = None

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._on_pipeline_poll_tick)

    @property
    def _watch_dir(self) -> Path | None:
        raw = str(getattr(self, "_watched_dir", "") or "").strip()
        if not raw:
            try:
                raw = str(self.settings_service.load().watch_folder_path or "").strip()
            except Exception:
                raw = ""
        return Path(raw) if raw else None

    def _resolve_state_base_dir(self) -> Path:
        if getattr(self, "_cache_dir", None):
            return Path(self._cache_dir).parent
        settings_path = getattr(self.settings_service, "path", None)
        if settings_path:
            return Path(settings_path).parent
        return Path("data")

    def _resolve_documents_dir(self) -> Path | None:
        getter = getattr(self, "_documents_dir_getter", None)
        if callable(getter):
            try:
                val = getter()
                if val:
                    return Path(val)
            except Exception:
                pass
        window = getattr(self, "_bound_window", None)
        doc_dir = getattr(window, "documents_dir", None) if window is not None else None
        if doc_dir:
            return Path(doc_dir)
        try:
            s = self.settings_service.load()
            if s.documents_dir:
                return Path(s.documents_dir)
        except Exception:
            pass
        return None

    def is_paused(self) -> bool:
        try:
            return bool(self.settings_service.load().watch_folder_paused)
        except Exception:
            return False

    def _poll_interval_ms(self) -> int:
        try:
            sec = int(self.settings_service.load().watch_folder_poll_interval_sec or 4)
        except Exception:
            sec = 4
        return max(1000, min(60000, sec * 1000))

    def _retire_watch_worker(self, worker: QThread | None) -> None:
        if worker is None:
            return
        try:
            if worker.isRunning():
                worker.requestInterruption()
                if worker not in self._stale_watch_workers:
                    self._stale_watch_workers.append(worker)
                    worker.finished.connect(
                        lambda w=worker: self._discard_stale_watch_worker(w)
                    )
            else:
                worker.deleteLater()
        except RuntimeError:
            pass

    def _discard_stale_watch_worker(self, worker: QThread) -> None:
        if worker in self._stale_watch_workers:
            self._stale_watch_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _configure_poll_timer(self) -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        if self._stopped or not self._watch_dir or not self.state_store.baseline_completed:
            self._poll_timer.stop()
            return
        self._poll_timer.setInterval(self._poll_interval_ms())
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def _start_pipeline_for_folder(
        self,
        folder_path: str,
        *,
        interactive: bool = False,
        auto_baseline_mode: str = "baseline_only",
    ) -> None:
        cleaned = str(folder_path or "").strip()
        settings = self.settings_service.load()
        self.state_store.migrate_ignored_hashes(settings.watch_folder_ignored_hashes)
        self._poll_stability.clear()

        if not cleaned:
            self.state_store.set_watch_dir("")
            self._poll_timer.stop()
            self._retire_watch_worker(self._baseline_worker)
            self._baseline_worker = None
            self._retire_watch_worker(self._pipeline_scan_worker)
            self._pipeline_scan_worker = None
            self._retire_watch_worker(self._ocr_worker)
            self._ocr_worker = None
            self._close_pipeline_dialogs()
            self._emit_pipeline_ui_refresh()
            return

        reset = self.state_store.set_watch_dir(cleaned)
        if not reset and str(settings.watch_folder_ambiguous_policy or "incoming").strip().lower() == "incoming":
            self.state_store.migrate_needs_review_to_queued()
        if reset or not self.state_store.baseline_completed:
            self._poll_timer.stop()
            self._launch_baseline_worker(
                Path(cleaned),
                interactive=interactive,
                auto_baseline_mode=auto_baseline_mode,
            )
        else:
            self._configure_poll_timer()
            self._emit_pipeline_ui_refresh(force=True)
            self._start_pipeline_scan(require_two_ticks=False)

    def _launch_baseline_worker(
        self,
        watch_dir: Path,
        *,
        interactive: bool,
        auto_baseline_mode: str,
    ) -> None:
        if self._stopped:
            return
        self._retire_watch_worker(self._baseline_worker)
        self._baseline_worker = None
        self._retire_watch_worker(self._ocr_worker)
        self._ocr_worker = None
        if self._baseline_dialog is not None:
            try:
                self._baseline_dialog.force_close()
            except Exception:
                pass
            self._baseline_dialog = None

        settings = self.settings_service.load()
        self._baseline_generation += 1
        generation = self._baseline_generation

        worker = WatchFolderBaselineWorker(
            generation,
            watch_dir,
            self._resolve_documents_dir(),
            self.database,
            self.state_store,
            self.docs_hash_cache,
            self.service,
            ignored_hashes=settings.watch_folder_ignored_hashes,
            outgoing_prefixes=settings.watch_folder_outgoing_prefixes,
            incoming_markers=settings.watch_folder_incoming_markers,
            ambiguous_policy=settings.watch_folder_ambiguous_policy,
        )
        self._baseline_worker = worker

        if interactive:
            dlg = WatchFolderBaselineDialog(str(watch_dir), parent=None)
            self._register_window_dialog(dlg)
            dlg.cancel_requested.connect(self._on_baseline_dialog_cancel_requested)
            dlg.decision_chosen.connect(self._on_baseline_decision_chosen)
            dlg.finished.connect(lambda _res, d=dlg: self._on_baseline_dialog_finished(d))
            self._baseline_dialog = dlg
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()

        worker.progress.connect(self._on_baseline_progress)
        worker.completed.connect(
            lambda gen, summary: self._on_baseline_completed(
                gen, summary, interactive=interactive, auto_baseline_mode=auto_baseline_mode
            )
        )
        worker.failed.connect(self._on_baseline_failed)
        worker.cancelled.connect(self._on_baseline_cancelled)
        worker.finished.connect(lambda w=worker: self._on_baseline_worker_finished(w))
        worker.start()

    def _on_baseline_progress(self, current: int, total: int, message: str) -> None:
        if self._baseline_dialog is not None:
            self._baseline_dialog.set_progress(current, total, message)

    def _on_baseline_completed(
        self,
        generation: int,
        summary: dict[str, Any],
        *,
        interactive: bool,
        auto_baseline_mode: str,
    ) -> None:
        if generation != self._baseline_generation or self._stopped:
            return
        if interactive and self._baseline_dialog is not None:
            self._baseline_dialog.show_summary(summary)
        else:
            self._on_baseline_decision_chosen(auto_baseline_mode)

    def _on_baseline_decision_chosen(self, mode: str) -> None:
        settings = self.settings_service.load()
        self.state_store.apply_baseline_decision(
            mode, ambiguous_policy=settings.watch_folder_ambiguous_policy
        )
        self._configure_poll_timer()
        self._emit_pipeline_ui_refresh()
        self._maybe_start_quiet_ocr()

    def _on_baseline_failed(self, generation: int, message: str) -> None:
        if generation != self._baseline_generation:
            return
        if self._baseline_dialog is not None:
            self._baseline_dialog.show_error(message)
        self.toast_requested.emit("Папка наблюдения", f"Ошибка анализа: {message}", "warning")

    def _on_baseline_cancelled(self, generation: int) -> None:
        if generation != self._baseline_generation:
            return
        self._emit_pipeline_ui_refresh()

    def _on_baseline_dialog_cancel_requested(self) -> None:
        worker = self._baseline_worker
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
            except RuntimeError:
                pass

    def _on_baseline_worker_finished(self, worker: WatchFolderBaselineWorker) -> None:
        if self._baseline_worker is worker:
            self._baseline_worker = None
        if worker in self._stale_watch_workers:
            self._stale_watch_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        if not self._stopped and self.state_store.baseline_completed and self._baseline_dialog is None:
            self._maybe_start_quiet_ocr()

    def _on_baseline_dialog_finished(self, dlg: WatchFolderBaselineDialog) -> None:
        self._unregister_window_dialog(dlg)
        if self._baseline_dialog is dlg:
            self._baseline_dialog = None
        dlg.deleteLater()

    def _on_pipeline_poll_tick(self) -> None:
        if self._stopped or not self._watch_dir or not self.state_store.baseline_completed:
            return
        self._start_pipeline_scan(require_two_ticks=True)
        self._maybe_start_quiet_ocr()

    def _start_pipeline_scan(self, *, require_two_ticks: bool) -> None:
        if (
            self._stopped
            or not self._watch_dir
            or not self.state_store.baseline_completed
            or self._baseline_worker is not None
        ):
            return
        if self._pipeline_scan_worker is not None:
            try:
                if self._pipeline_scan_worker.isRunning():
                    return
            except RuntimeError:
                self._pipeline_scan_worker = None

        settings = self.settings_service.load()
        self._pipeline_scan_generation += 1
        worker = _WatchFolderPipelineScanWorker(
            self._pipeline_scan_generation,
            self._watch_dir,
            self.service,
            self._poll_stability,
            require_two_ticks=require_two_ticks,
            docs_dir=self._resolve_documents_dir(),
            docs_hash_cache=self.docs_hash_cache,
            state_store=self.state_store,
            db_known_hashes=self._get_db_sha256_set(),
            outgoing_prefixes=settings.watch_folder_outgoing_prefixes,
            incoming_markers=settings.watch_folder_incoming_markers,
            ambiguous_policy=settings.watch_folder_ambiguous_policy,
        )
        self._pipeline_scan_worker = worker
        worker.scan_finished.connect(self._on_pipeline_scan_finished)
        worker.scan_failed.connect(self._on_pipeline_scan_failed)
        worker.finished.connect(lambda w=worker: self._on_pipeline_scan_worker_finished(w))
        worker.start()

    def _on_pipeline_scan_finished(
        self,
        generation: int,
        sync_changed: bool,
        next_stability: dict[str, tuple[tuple[int, int], int]],
        state_revision: int,
    ) -> None:
        if generation != self._pipeline_scan_generation or self._stopped:
            return
        self._poll_stability = dict(next_stability or {})
        if not self.state_store.baseline_completed:
            return

        if sync_changed or state_revision != self._last_ui_revision:
            self._emit_pipeline_ui_refresh()
        self._maybe_start_quiet_ocr()

    def _on_pipeline_scan_failed(self, generation: int, message: str) -> None:
        if generation != self._pipeline_scan_generation:
            return
        logger.debug("Ошибка фонового опроса папки наблюдения: %s", message)

    def _on_pipeline_scan_worker_finished(self, worker: _WatchFolderPipelineScanWorker) -> None:
        if self._pipeline_scan_worker is worker:
            self._pipeline_scan_worker = None
        if worker in self._stale_watch_workers:
            self._stale_watch_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass

    def _get_db_sha256_set(self) -> set[str]:
        hashes: set[str] = set()
        if self.database is None:
            return hashes
        try:
            if hasattr(self.database, "get_all_document_sha256_set"):
                return set(self.database.get_all_document_sha256_set() or ())
        except Exception:
            pass
        return hashes

    def _is_interactive_import_busy(self) -> bool:
        imp = getattr(self, "_import_controller", None)
        if imp is None:
            return False
        return bool(
            getattr(imp, "dialog", None) is not None
            or getattr(imp, "review_dialog", None) is not None
        )

    def _maybe_start_quiet_ocr(self) -> None:
        if (
            not getattr(self, "pipeline_mode", False)
            or self._stopped
            or not self._watch_dir
            or not self.state_store.baseline_completed
            or self.is_paused()
            or self._baseline_worker is not None
            or self._ocr_worker is not None
            or self._is_interactive_import_busy()
            or COORDINATOR.is_busy()
        ):
            return

        item = self.state_store.next_queued()
        if item is None:
            return
        rel_path = _norm_rel_key(item.get("rel_path") or "")
        if not rel_path:
            raw_rel = str(item.get("rel_path") or "")
            if raw_rel:
                self.state_store.remove_record(raw_rel, persist=True)
            return
        watch_root = Path(self._watch_dir)
        pdf_path = watch_root / rel_path
        try:
            in_watch_root = pdf_path.resolve(strict=False).is_relative_to(watch_root.resolve(strict=False))
        except OSError:
            in_watch_root = False
        if (
            not in_watch_root
            or not pdf_path.exists()
            or not pdf_path.is_file()
            or pdf_path.is_symlink()
            or pdf_path.suffix.lower() != ".pdf"
        ):
            self.state_store.remove_record(rel_path, persist=True)
            self._emit_pipeline_ui_refresh()
            return
        if not self.service.is_file_readable(pdf_path):
            return
        mem_ok, _mem_reason = watch_folder_queue._can_run_heavy_watch_ocr()
        if not mem_ok:
            return
        try:
            st = pdf_path.stat(follow_symlinks=False)
            expected_stat = (int(st.st_size), int(st.st_mtime_ns))
        except OSError:
            return

        sha256 = str(item.get("sha256") or "").strip().lower()
        if not sha256:
            sha256 = str(self.service.get_file_sha256(pdf_path) or "").strip().lower()
        if not sha256:
            self.state_store.mark_error(rel_path, "Не удалось вычислить контрольную сумму PDF.")
            self._emit_pipeline_ui_refresh()
            return

        worker = WatchFolderOcrWorker(
            rel_path,
            pdf_path,
            sha256=sha256,
            expected_stat=expected_stat,
            cache_dir=self._cache_dir,
            state_store=self.state_store,
            ocr_runner=self._ocr_runner,
            parse_runner=self._parse_runner,
        )
        self._ocr_worker = worker
        worker.draft_ready.connect(self._on_ocr_draft_ready)
        worker.deferred.connect(self._on_ocr_deferred)
        worker.item_error.connect(self._on_ocr_item_error)
        worker.cancelled.connect(self._on_ocr_cancelled)
        worker.finished.connect(lambda w=worker, rp=rel_path: self._on_ocr_worker_finished(w, rp))
        self.prefetch_started.emit(rel_path)
        worker.start()
        self._emit_pipeline_ui_refresh(force=True)

    def _on_ocr_draft_ready(self, _rel_path: str, _sha256: str) -> None:
        self._emit_pipeline_ui_refresh(force=True)

    def _on_ocr_deferred(self, _rel_path: str, _reason: str) -> None:
        # Quietly yield to interactive/heavy task; poll timer retries later.
        pass

    def _on_ocr_item_error(self, _rel_path: str, _message: str) -> None:
        self._emit_pipeline_ui_refresh(force=True)

    def _on_ocr_cancelled(self, _rel_path: str) -> None:
        self._emit_pipeline_ui_refresh(force=True)

    def _is_diagnostics_busy(self) -> bool:
        win = getattr(self, "_bound_window", None)
        diag = getattr(win, "ocr_diagnostics_controller", None) if win is not None else None
        thread = getattr(diag, "_thread", None) if diag is not None else None
        try:
            return bool(thread is not None and thread.isRunning())
        except RuntimeError:
            return False

    def _has_running_ocr_worker(self) -> bool:
        candidates = [self._ocr_worker, *self._stale_watch_workers]
        for w in candidates:
            if w is None or not isinstance(w, WatchFolderOcrWorker):
                continue
            try:
                if w.isRunning():
                    return True
            except RuntimeError:
                continue
        return False

    def _unload_ocr_models_if_idle(self) -> bool:
        if self._has_running_ocr_worker():
            return False
        if (
            COORDINATOR.is_busy()
            or self._is_interactive_import_busy()
            or self._is_diagnostics_busy()
        ):
            self._pending_ocr_unload = False
            return False
        self._pending_ocr_unload = False
        try:
            finalize_ocr_batch_memory(force_release=True, async_trim=False)
            gc.collect()
            return True
        except Exception:
            logger.debug("Не удалось выгрузить OCR-модель после остановки", exc_info=True)
            return False

    def _on_ocr_worker_finished(self, worker: WatchFolderOcrWorker, rel_path: str = "") -> None:
        was_active = self._ocr_worker is worker
        was_deferred = bool(getattr(worker, "was_deferred", False))
        if was_active:
            self._ocr_worker = None
        if worker in self._stale_watch_workers:
            self._stale_watch_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        if was_active:
            self.prefetch_finished.emit(rel_path, not self._stopped)
        if self._pending_ocr_unload:
            self._unload_ocr_models_if_idle()
        self._emit_pipeline_ui_refresh(force=True)
        if not self._stopped and was_active and not was_deferred and not self.is_paused():
            QTimer.singleShot(25, self._maybe_start_quiet_ocr)

    def _emit_pipeline_ui_refresh(self, *, force: bool = False) -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        self.state_store.load()
        try:
            if str(self.settings_service.load().watch_folder_ambiguous_policy or "incoming").strip().lower() == "incoming":
                self.state_store.migrate_needs_review_to_queued()
        except Exception:
            pass
        rev = int(self.state_store.state_revision)
        paused = self.is_paused()
        configured = bool(self._watch_dir)
        active_ocr_rel = ""
        if self._ocr_worker is not None and not paused:
            active_ocr_rel = str(getattr(self._ocr_worker, "rel_path", "") or "")
        if (
            not force
            and rev == self._last_ui_revision
            and paused == self._last_ui_paused
            and configured == self._last_ui_configured
            and active_ocr_rel == self._last_ui_ocr_rel
        ):
            return

        self._last_ui_revision = rev
        self._last_ui_paused = paused
        self._last_ui_configured = configured
        self._last_ui_ocr_rel = active_ocr_rel

        counts = self.state_store.counts()
        need_records = self._inbox_dialog is not None or self._archive_dialog is not None
        records = self.state_store.all_records() if need_records else []

        ignored_count = len(self.state_store.ignored_hashes)
        self.ignored_count_changed.emit(ignored_count)
        settings_page = getattr(self, "_settings_page", None)
        if settings_page is not None and hasattr(settings_page, "set_watch_ignored_count"):
            settings_page.set_watch_ignored_count(ignored_count)

        registry_page = getattr(self, "_registry_page", None)
        if registry_page is not None:
            if hasattr(registry_page, "set_watch_folder_pipeline_state"):
                registry_page.set_watch_folder_pipeline_state(
                    configured=configured,
                    drafts=counts.get(STATUS_DRAFT_READY, 0),
                    queued=counts.get(STATUS_QUEUED, 0),
                    needs_review=counts.get(STATUS_NEEDS_REVIEW, 0),
                    outgoing=counts.get(STATUS_OUTGOING, 0),
                    errors=counts.get(STATUS_ERROR, 0),
                    paused=paused,
                )
            elif hasattr(registry_page, "set_watch_folder_state"):
                registry_page.set_watch_folder_state(
                    counts.get(STATUS_DRAFT_READY, 0) + counts.get(STATUS_NEEDS_REVIEW, 0),
                    configured,
                )

        if self._inbox_dialog is not None:
            self._inbox_dialog.refresh_from_store(
                records,
                counts,
                paused=paused,
                state_revision=rev,
                active_ocr_rel=active_ocr_rel,
            )

        if self._archive_dialog is not None:
            self._archive_dialog.refresh_from_store(
                records,
                counts,
                state_revision=rev,
            )

        sig = getattr(self, "state_changed", None)
        if sig is not None:
            sig.emit(counts)

    def open_inbox_dialog(self) -> WatchFolderInboxDialog | None:
        if self._stopped:
            return None
        if self._inbox_dialog is None:
            dlg = WatchFolderInboxDialog(parent=None)
            self._register_window_dialog(dlg)
            dlg.start_review_requested.connect(self.start_watch_review_pipeline)
            dlg.archive_requested.connect(self.open_archive_dialog)
            dlg.open_draft_requested.connect(self.open_draft_for_import)
            dlg.preview_pdf_requested.connect(self.preview_watch_file)
            dlg.retry_ocr_requested.connect(self.retry_watch_errors)
            dlg.queue_selected_requested.connect(lambda rels: self.set_files_status(rels, STATUS_QUEUED))
            dlg.ignore_requested.connect(self.ignore_files)
            dlg.refresh_requested.connect(self.refresh_now)
            dlg.pause_toggled.connect(self.toggle_paused)
            dlg.finished.connect(lambda _res, d=dlg: self._on_inbox_dialog_finished(d))
            self._inbox_dialog = dlg

        self._emit_pipeline_ui_refresh(force=True)
        self._inbox_dialog.show()
        self._inbox_dialog.raise_()
        self._inbox_dialog.activateWindow()
        return self._inbox_dialog

    def open_archive_dialog(self) -> WatchFolderArchiveDialog | None:
        if self._stopped:
            return None
        if self._archive_dialog is None:
            dlg = WatchFolderArchiveDialog(parent=None)
            self._register_window_dialog(dlg)
            dlg.preview_pdf_requested.connect(self.preview_watch_file)
            dlg.ignore_requested.connect(self.ignore_files)
            dlg.unignore_requested.connect(self.unignore_files)
            dlg.manual_process_requested.connect(self.manual_process_outgoing)
            dlg.find_related_requested.connect(self.open_related_request_search)
            dlg.ignore_all_requested.connect(self.ignore_all_pending)
            dlg.refresh_requested.connect(self.refresh_now)
            dlg.finished.connect(lambda _res, d=dlg: self._on_archive_dialog_finished(d))
            self._archive_dialog = dlg

        self._emit_pipeline_ui_refresh(force=True)
        counts = self.state_store.counts()
        if counts.get(STATUS_OUTGOING, 0) == 0 and counts.get(STATUS_IGNORED, 0) > 0:
            self._archive_dialog.tabs.setCurrentIndex(1)
        self._archive_dialog.show()
        self._archive_dialog.raise_()
        self._archive_dialog.activateWindow()
        return self._archive_dialog

    def _on_archive_dialog_finished(self, dlg: WatchFolderArchiveDialog) -> None:
        self._unregister_window_dialog(dlg)
        if self._archive_dialog is dlg:
            self._archive_dialog = None
        dlg.deleteLater()

    def on_watch_button_clicked(self) -> bool:
        """Main Registry button click: open the clean single-table Watch Folder queue window."""
        if self._stopped or not self._watch_dir:
            return False
        return self.open_inbox_dialog() is not None

    def recheck_watch_folder_baseline(self) -> None:
        """Manually re-run baseline inspection / choose starting point on current folder."""
        if self._stopped or not self._watch_dir:
            self.toast_requested.emit(
                "Папка наблюдения",
                "Сначала выберите папку наблюдения.",
                "info",
            )
            return
        self._launch_baseline_worker(
            self._watch_dir,
            interactive=True,
            auto_baseline_mode="baseline_only",
        )

    def start_watch_review_pipeline(self) -> bool:
        """Open sequential RequestDialog review over ready drafts."""
        if self._stopped or not self._watch_dir or self._import_controller is None:
            return False
        if self._review_pipeline_active or getattr(self._import_controller, "review_dialog", None) is not None:
            return False
        ready = self.state_store.records_by_status(STATUS_DRAFT_READY)
        if not ready:
            return False
        self._review_pipeline_active = True
        self._review_pipeline_skipped_rels.clear()
        self._review_pipeline_processed = 0
        self._review_pipeline_total = len(ready)
        return self._open_next_pipeline_draft()

    def _finish_review_pipeline(self) -> None:
        self._review_pipeline_active = False
        self._review_pipeline_skipped_rels.clear()
        self._review_pipeline_processed = 0
        self._review_pipeline_total = 0
        self._emit_pipeline_ui_refresh()
        self._maybe_start_quiet_ocr()

    def _open_next_pipeline_draft(self) -> bool:
        if self._stopped or not self._watch_dir or self._import_controller is None:
            self._finish_review_pipeline()
            return False
        while True:
            ready = [
                r
                for r in self.state_store.records_by_status(STATUS_DRAFT_READY)
                if str(r.get("rel_path") or "") not in self._review_pipeline_skipped_rels
            ]
            if not ready:
                self._finish_review_pipeline()
                return False
            self._review_pipeline_total = max(
                self._review_pipeline_total,
                self._review_pipeline_processed + len(ready),
            )
            pos = min(self._review_pipeline_total, self._review_pipeline_processed + 1)
            rec = ready[0]
            rel_path = str(rec.get("rel_path") or "")
            ok, pdf_path, parsed_request, ocr_data, msg = load_validated_draft(
                rel_path,
                self._watch_dir,
                cache_dir=self._cache_dir,
                state_store=self.state_store,
            )
            self._emit_pipeline_ui_refresh()
            if not ok or pdf_path is None or parsed_request is None:
                logger.info("Пропуск невалидного черновика %s: %s", rel_path, msg)
                if rel_path:
                    self._review_pipeline_skipped_rels.add(rel_path)
                continue

            diagnostics = getattr(parsed_request, "_parser_diagnostics", None) or {}
            ocr_text = str(
                getattr(parsed_request, "_ocr_text", "")
                or ((ocr_data or {}).get("text") if isinstance(ocr_data, dict) else "")
                or ""
            )
            sha256 = str(
                getattr(parsed_request, "_expected_source_sha256", "")
                or rec.get("sha256")
                or ""
            )
            opened = bool(
                self._import_controller.open_watch_draft(
                    pdf_path,
                    parsed_request,
                    sha256=sha256,
                    diagnostics=diagnostics,
                    ocr_text=ocr_text,
                    watch_rel_path=rel_path,
                    watch_pos=pos,
                    watch_total=self._review_pipeline_total,
                    has_more_in_queue=(len(ready) > 1),
                )
            )
            if not opened:
                self._finish_review_pipeline()
                return False
            return True

    def on_watch_draft_ignored(self, sha256: str, rel_path: str = "") -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        self.state_store.mark_ignored(rel_path or None, sha256=sha256)
        self._emit_pipeline_ui_refresh()
        if self._review_pipeline_active:
            self._review_pipeline_processed += 1
            self._open_next_pipeline_draft()

    def on_watch_draft_skipped_once(self, rel_path: str) -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        if rel_path:
            self._review_pipeline_skipped_rels.add(str(rel_path))
        if self._review_pipeline_active:
            self._review_pipeline_processed += 1
            self._open_next_pipeline_draft()

    def on_watch_pipeline_closed(self) -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        self._finish_review_pipeline()

    def _on_inbox_dialog_finished(self, dlg: WatchFolderInboxDialog) -> None:
        self._unregister_window_dialog(dlg)
        if self._inbox_dialog is dlg:
            self._inbox_dialog = None
        dlg.deleteLater()

    def open_draft_for_import(self, rel_path: str) -> bool:
        if not self._watch_dir or self._import_controller is None:
            return False
        ok, pdf_path, parsed_request, ocr_data, msg = load_validated_draft(
            rel_path,
            self._watch_dir,
            cache_dir=self._cache_dir,
            state_store=self.state_store,
        )
        self._emit_pipeline_ui_refresh()
        if not ok or pdf_path is None or parsed_request is None:
            QMessageBox.warning(
                self._inbox_dialog or self._bound_window,
                "Черновик недоступен",
                msg or "Не удалось открыть подготовленный черновик.",
            )
            return False

        diagnostics = getattr(parsed_request, "_parser_diagnostics", None) or {}
        ocr_text = str(
            getattr(parsed_request, "_ocr_text", "")
            or ((ocr_data or {}).get("text") if isinstance(ocr_data, dict) else "")
            or ""
        )
        rec = self.state_store.get_record(rel_path) or {}
        sha256 = str(
            getattr(parsed_request, "_expected_source_sha256", "")
            or rec.get("sha256")
            or ""
        )
        return bool(
            self._import_controller.open_watch_draft(
                pdf_path,
                parsed_request,
                sha256=sha256,
                diagnostics=diagnostics,
                ocr_text=ocr_text,
            )
        )

    def manual_process_outgoing(self, rel_path: str) -> None:
        if not self._watch_dir or self._import_controller is None:
            return
        safe_rel = _norm_rel_key(rel_path)
        if not safe_rel:
            return
        watch_root = Path(self._watch_dir)
        pdf_path = watch_root / safe_rel
        try:
            in_root = pdf_path.resolve(strict=False).is_relative_to(watch_root.resolve(strict=False))
        except OSError:
            in_root = False
        if (
            not in_root
            or not pdf_path.exists()
            or not pdf_path.is_file()
            or pdf_path.is_symlink()
            or pdf_path.suffix.lower() != ".pdf"
        ):
            self.state_store.remove_record(safe_rel, persist=True)
            self._emit_pipeline_ui_refresh()
            QMessageBox.warning(
                self._inbox_dialog or self._bound_window,
                "Файл не найден",
                "Выбранный PDF больше не существует в папке наблюдения.",
            )
            return
        self._import_controller.import_from_watch_folder([pdf_path])

    def open_related_request_search(self, rel_path: str) -> None:
        if self.database is None:
            return
        rec = self.state_store.get_record(rel_path)
        filename = str((rec or {}).get("name") or Path(rel_path).name)
        outgoing_meta = (rec or {}).get("outgoing_meta") or {}
        dlg = WatchFolderRelatedRequestDialog(
            filename=filename,
            outgoing_meta=outgoing_meta,
            search_callback=lambda qs: self.database.find_open_requests_for_watch_match(qs),
            parent=self._inbox_dialog or self._bound_window,
        )
        self._register_window_dialog(dlg)
        self._related_dialog = dlg
        try:
            res = dlg.exec()
        finally:
            self._unregister_window_dialog(dlg)
            if self._related_dialog is dlg:
                self._related_dialog = None
            selected = dlg.selected_request
            dlg.deleteLater()

        if res == dlg.DialogCode.Accepted and selected is not None:
            req_ctrl = getattr(self, "_request_controller", None) or getattr(
                self._bound_window, "request_controller", None
            )
            if req_ctrl is not None and hasattr(req_ctrl, "edit_request"):
                req_ctrl.edit_request(selected)

    def preview_watch_file(self, rel_path: str) -> bool:
        if not self._watch_dir:
            return False
        safe_rel = _norm_rel_key(rel_path)
        if not safe_rel:
            return False
        watch_root = Path(self._watch_dir)
        target = watch_root / safe_rel
        try:
            in_root = target.resolve(strict=False).is_relative_to(watch_root.resolve(strict=False))
        except OSError:
            in_root = False
        if (
            not in_root
            or not target.exists()
            or target.is_symlink()
            or not target.is_file()
            or target.suffix.lower() != ".pdf"
        ):
            QMessageBox.warning(
                self._inbox_dialog or self._bound_window,
                "Файл не найден",
                "Выбранный PDF больше не существует в папке наблюдения.",
            )
            self._start_pipeline_scan(require_two_ticks=False)
            return False
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))))

    def ignore_files(self, rel_paths: list[str]) -> int:
        safe_rels = [r for r in (_norm_rel_key(p) for p in (rel_paths or ())) if r]
        if self._ocr_worker is not None and _norm_rel_key(getattr(self._ocr_worker, "rel_path", "")) in safe_rels:
            self._retire_watch_worker(self._ocr_worker)
            self._ocr_worker = None
        count = self.state_store.mark_ignored_many(safe_rels)
        if count:
            self._emit_pipeline_ui_refresh()
        return count

    def retry_watch_errors(self, rel_paths: list[str]) -> int:
        count = self.state_store.retry_error_files(rel_paths)
        if count:
            self._emit_pipeline_ui_refresh(force=True)
            if not self.is_paused():
                self._maybe_start_quiet_ocr()
        return count

    def unignore_files(self, rel_paths: list[str]) -> int:
        try:
            policy = str(self.settings_service.load().watch_folder_ambiguous_policy or "incoming").strip().lower()
        except Exception:
            policy = "incoming"
        count = self.state_store.unignore_many(rel_paths, ambiguous_policy=policy)
        if count:
            self._emit_pipeline_ui_refresh()
            self._maybe_start_quiet_ocr()
        return count

    def set_files_status(self, rel_paths: list[str], status: str) -> int:
        count = self.state_store.set_files_status_many(rel_paths, status)
        if count:
            self._emit_pipeline_ui_refresh()
            self._maybe_start_quiet_ocr()
        return count

    def ignore_all_pending(self) -> int:
        count = self.state_store.ignore_all_pending()
        if count:
            self._emit_pipeline_ui_refresh()
            self.toast_requested.emit(
                "Папка наблюдения", f"Перемещено в игнор: {count}", "info"
            )
        return count

    def toggle_paused(self) -> bool:
        settings = self.settings_service.load()
        new_paused = not bool(settings.watch_folder_paused)
        updated = AppSettings(
            documents_dir=settings.documents_dir,
            confirm_delete=settings.confirm_delete,
            last_page=settings.last_page,
            performance_mode=settings.performance_mode,
            update_source_dir=settings.update_source_dir,
            watch_folder_path=settings.watch_folder_path,
            watch_folder_ignored_hashes=list(settings.watch_folder_ignored_hashes),
            watch_folder_outgoing_prefixes=list(settings.watch_folder_outgoing_prefixes),
            watch_folder_incoming_markers=list(settings.watch_folder_incoming_markers),
            watch_folder_ambiguous_policy=settings.watch_folder_ambiguous_policy,
            watch_folder_poll_interval_sec=settings.watch_folder_poll_interval_sec,
            watch_folder_paused=new_paused,
        )
        self.settings_service.save(updated)
        if new_paused:
            self._pending_ocr_unload = True
            self._retire_watch_worker(self._ocr_worker)
            self._ocr_worker = None
            self._unload_ocr_models_if_idle()
        else:
            self._pending_ocr_unload = False
            self._maybe_start_quiet_ocr()
        self._emit_pipeline_ui_refresh(force=True)
        return new_paused

    def apply_rules(self, config: dict[str, Any]) -> int:
        settings = self.settings_service.load()
        out_prefixes = list(
            normalize_rule_list(config.get("outgoing_prefixes"), DEFAULT_OUTGOING_PREFIXES)
        )
        in_markers = list(
            normalize_rule_list(config.get("incoming_markers"), DEFAULT_INCOMING_MARKERS)
        )
        policy = str(config.get("ambiguous_policy") or "incoming").strip().lower()
        if policy not in {"manual", "ignore", "incoming"}:
            policy = "incoming"
        poll_sec = max(1, min(60, int(config.get("poll_interval_sec") or settings.watch_folder_poll_interval_sec or 4)))

        updated = AppSettings(
            documents_dir=settings.documents_dir,
            confirm_delete=settings.confirm_delete,
            last_page=settings.last_page,
            performance_mode=settings.performance_mode,
            update_source_dir=settings.update_source_dir,
            watch_folder_path=settings.watch_folder_path,
            watch_folder_ignored_hashes=list(settings.watch_folder_ignored_hashes),
            watch_folder_outgoing_prefixes=out_prefixes,
            watch_folder_incoming_markers=in_markers,
            watch_folder_ambiguous_policy=policy,
            watch_folder_poll_interval_sec=poll_sec,
            watch_folder_paused=settings.watch_folder_paused,
        )
        self.settings_service.save(updated)

        changed = 0
        if getattr(self, "pipeline_mode", False):
            changed = self.state_store.reclassify_unprocessed(
                outgoing_prefixes=out_prefixes,
                incoming_markers=in_markers,
                ambiguous_policy=policy,
            )
            self._configure_poll_timer()
            self._emit_pipeline_ui_refresh()
            self._maybe_start_quiet_ocr()
        return changed

    def on_watch_file_imported(self, sha256: str, pdf_path: str = "") -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        digest = str(sha256 or "").strip().lower()
        rel_path: str | None = None
        if pdf_path and self._watch_dir:
            try:
                rel_path = Path(pdf_path).resolve().relative_to(self._watch_dir.resolve()).as_posix()
            except Exception:
                rel_path = None
        if digest or rel_path:
            if self.state_store.mark_imported(rel_path, sha256=digest):
                self._emit_pipeline_ui_refresh()
        if self._review_pipeline_active:
            self._review_pipeline_processed += 1
            self._open_next_pipeline_draft()
        else:
            self._maybe_start_quiet_ocr()

    def _register_window_dialog(self, dlg) -> None:
        win = getattr(self, "_bound_window", None)
        if win is not None and hasattr(win, "register_dialog"):
            win.register_dialog(dlg)

    def _unregister_window_dialog(self, dlg) -> None:
        win = getattr(self, "_bound_window", None)
        if win is not None and hasattr(win, "unregister_dialog"):
            win.unregister_dialog(dlg)

    def _close_pipeline_dialogs(self) -> None:
        for attr in ("_inbox_dialog", "_archive_dialog", "_baseline_dialog"):
            dlg = getattr(self, attr, None)
            if dlg is not None:
                setattr(self, attr, None)
                try:
                    if hasattr(dlg, "force_close"):
                        dlg.force_close()
                    else:
                        dlg.reject()
                except Exception:
                    pass
        rel_dlg = getattr(self, "_related_dialog", None)
        if rel_dlg is not None:
            self._related_dialog = None
            try:
                rel_dlg.reject()
            except Exception:
                pass

    def _stop_pipeline(self) -> None:
        if not getattr(self, "pipeline_mode", False):
            return
        self._poll_timer.stop()
        self._close_pipeline_dialogs()

        workers: list[QThread] = []
        for w in (self._baseline_worker, self._pipeline_scan_worker, self._ocr_worker):
            if w is not None:
                workers.append(w)
        workers.extend(self._stale_watch_workers)
        for w in workers:
            try:
                if w.isRunning():
                    w.requestInterruption()
            except RuntimeError:
                pass
        for w in workers:
            try:
                if w.isRunning():
                    w.wait(10000)
            except RuntimeError:
                pass
        still_running: list[QThread] = []
        for w in workers:
            try:
                if w.isRunning():
                    still_running.append(w)
            except RuntimeError:
                pass
        self._baseline_worker = None
        self._pipeline_scan_worker = None
        self._ocr_worker = None
        self._stale_watch_workers = still_running
