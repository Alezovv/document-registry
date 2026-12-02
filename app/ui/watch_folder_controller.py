from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import time

from PySide6.QtCore import QEvent, QFileSystemWatcher, QObject, QThread, QTimer, Signal

from app.background_task_coordinator import COORDINATOR
from app.import_workers import (
    OCRWorker,
    create_ocr_worker,
    finalize_ocr_batch_memory,
)
from app.memory_governor import MemoryGovernor
from app.memory_metrics import process_memory_info, system_memory_status
from app.parser_cache import ParserCache
from app.resource_profile import resource_profile_from_environment
from app.settings_service import SettingsService
from app.ui.watch_folder_pipeline_mixin import WatchFolderPipelineMixin
from app.watch_folder_service import WatchFolderService, WatchPdfEntry

logger = logging.getLogger(__name__)

PREFETCH_STABILIZE_MS = 1700
PREFETCH_ECONOMY_MIN_AVAIL_RAM_BYTES = 450 * 1024 * 1024
PREFETCH_ECONOMY_MAX_PROCESS_RAM_BYTES = 650 * 1024 * 1024


class _WatchFolderScanWorker(QThread):
    """Lightweight background scanner hashing stabilized PDFs and checking DB duplicates."""

    scan_ready = Signal(int, list, bool, object, object)

    def __init__(
        self,
        generation: int,
        service: WatchFolderService,
        entries: list[WatchPdfEntry],
        database,
        ignored_hashes: list[str],
        configured: bool,
        settings,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.generation = int(generation)
        self.service = service
        self.entries = list(entries)
        self.database = database
        self.ignored_hashes = list(ignored_hashes)
        self.configured = bool(configured)
        self.settings = settings

    def run(self) -> None:
        if self.isInterruptionRequested():
            return
        entry_stats = {
            str(entry.path): (int(entry.size_bytes), int(entry.mtime_ns))
            for entry in self.entries
        }
        pending = self.service.filter_pending(
            self.entries,
            database=self.database,
            ignored_hashes=self.ignored_hashes,
            should_cancel=self.isInterruptionRequested,
        )
        if self.isInterruptionRequested():
            return
        pending_stats = {
            str(path): entry_stats[str(path)]
            for path in pending
            if str(path) in entry_stats
        }
        self.scan_ready.emit(self.generation, pending, self.configured, self.settings, pending_stats)


class WatchFolderController(WatchFolderPipelineMixin, QObject):
    """Coordinates watch-folder scanning, debounced filesystem notifications, and ignored hashes."""

    pending_changed = Signal(int, bool)
    ignored_count_changed = Signal(int)
    settings_updated = Signal(object)
    toast_requested = Signal(str, str, str)
    prefetch_started = Signal(str)
    prefetch_finished = Signal(str, bool)
    state_changed = Signal(object)

    def __init__(
        self,
        settings_service: SettingsService,
        database,
        watch_service: WatchFolderService | None = None,
        debounce_ms: int = 1500,
        cache_dir: str | Path | None = None,
        prefetch_stabilize_ms: int = PREFETCH_STABILIZE_MS,
        parent=None,
        *,
        pipeline_mode: bool = False,
        documents_dir_getter=None,
        state_file: Path | None = None,
        docs_cache_file: Path | None = None,
        ocr_runner=None,
        parse_runner=None,
    ):
        super().__init__(parent)
        self.settings_service = settings_service
        self.database = database
        self.service = watch_service or WatchFolderService()
        self.pipeline_mode = bool(pipeline_mode)
        self._ocr_runner = ocr_runner
        self._parse_runner = parse_runner
        self._pending_paths: list[Path] = []
        self._pending_stats: dict[str, tuple[int, int]] = {}
        self._watched_dir: str = ""
        self._stopped = False
        self._last_refresh_monotonic: float = 0.0
        self._bound_window = None
        self._import_controller = None
        self._cache_dir: Path | None = Path(cache_dir) if cache_dir else None
        self._prefetch_stabilize_ms = max(0, int(prefetch_stabilize_ms))

        self._observed_file_stats: dict[str, tuple[int, int]] = {}
        self._first_seen_monotonic: dict[str, float] = {}
        self._stabilized_paths: set[str] = set()
        self._scan_generation: int = 0
        self._scan_worker: _WatchFolderScanWorker | None = None
        self._stale_scan_workers: list[_WatchFolderScanWorker] = []
        self._rescan_pending: bool = False
        self._prefetch_worker: OCRWorker | None = None
        self._prefetch_path: str = ""
        self._prefetch_cancelled: bool = False
        self._prefetch_suppressed_until: float = 0.0

        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_directory_changed)

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(max(100, int(debounce_ms)))
        self._debounce_timer.timeout.connect(self._on_debounce_timeout)

        self._stabilize_timer = QTimer(self)
        self._stabilize_timer.setSingleShot(True)
        self._stabilize_timer.timeout.connect(self.refresh_now)

        if self.pipeline_mode:
            self._init_pipeline(
                documents_dir_getter=documents_dir_getter,
                state_file=state_file,
                docs_cache_file=docs_cache_file,
            )

    def _on_debounce_timeout(self) -> None:
        if self.pipeline_mode:
            self._sync_watcher(self.settings_service.load().watch_folder_path)
            self._on_pipeline_poll_tick()
            return
        self.refresh_now()

    def _on_directory_changed(self, _path: str):
        self.schedule_refresh()

    def schedule_refresh(self):
        if self._stopped:
            return
        self._debounce_timer.start()

    def _sync_watcher(self, folder_path: str):
        normalized = str(folder_path or "").strip()
        target_dir = ""
        if normalized:
            candidate = Path(normalized)
            try:
                if candidate.exists() and candidate.is_dir():
                    target_dir = str(candidate)
            except OSError:
                target_dir = ""

        current = set(self._watcher.directories())
        if self._watched_dir and self._watched_dir != target_dir and self._watched_dir in current:
            self._watcher.removePath(self._watched_dir)
            current.discard(self._watched_dir)
        for existing in list(current):
            if existing != target_dir:
                self._watcher.removePath(existing)

        if target_dir and target_dir not in self._watcher.directories():
            self._watcher.addPath(target_dir)
        self._watched_dir = target_dir

    def refresh_now(self) -> list[Path]:
        if self._debounce_timer.isActive():
            self._debounce_timer.stop()

        settings = self.settings_service.load()
        configured = bool(str(settings.watch_folder_path or "").strip())
        self._sync_watcher(settings.watch_folder_path)
        self._last_refresh_monotonic = time.monotonic()
        self.settings_updated.emit(settings)

        if self.pipeline_mode:
            if self._stopped:
                return []
            if not configured:
                self._start_pipeline_for_folder("", interactive=False)
                return []
            target_key = os.path.normcase(os.path.abspath(str(settings.watch_folder_path)))
            store_dir = str(self.state_store.watch_dir or "").strip()
            store_key = os.path.normcase(os.path.abspath(store_dir)) if store_dir else ""
            if not self.state_store.baseline_completed or store_key != target_key:
                self._start_pipeline_for_folder(settings.watch_folder_path, interactive=False)
                return []
            self._configure_poll_timer()
            self._start_pipeline_scan(require_two_ticks=False)
            self._emit_pipeline_ui_refresh()
            return []

        self.ignored_count_changed.emit(len(settings.watch_folder_ignored_hashes))

        if not configured or self._stopped:
            self._update_stabilization([])
            self._rescan_pending = False
            self._cancel_active_scan()
            self._pending_paths = []
            self._pending_stats = {}
            self.pending_changed.emit(0, configured)
            return []

        discovered = self.service.discover_pdfs(settings.watch_folder_path)
        stabilized_entries = self._update_stabilization(discovered)
        if not stabilized_entries:
            self._rescan_pending = False
            self._cancel_active_scan()
            self._pending_paths = []
            self._pending_stats = {}
            self.pending_changed.emit(0, True)
            return []

        self._start_background_scan(
            stabilized_entries,
            configured=configured,
            settings=settings,
        )
        return list(self._pending_paths)

    def _cancel_active_scan(self) -> None:
        self._scan_generation += 1
        worker = self._scan_worker
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    if worker not in self._stale_scan_workers:
                        self._stale_scan_workers.append(worker)
                elif isinstance(worker, QThread):
                    worker.wait(50)
            except RuntimeError:
                pass
            self._scan_worker = None

    def _start_background_scan(
        self,
        entries: list[WatchPdfEntry],
        *,
        configured: bool,
        settings,
    ) -> None:
        if self._scan_worker is not None or self._has_running_scan_worker():
            self._scan_generation += 1
            self._rescan_pending = True
            for active in [self._scan_worker, *self._stale_scan_workers]:
                if active is None:
                    continue
                try:
                    if active.isRunning():
                        active.requestInterruption()
                except RuntimeError:
                    pass
            return
        self._rescan_pending = False
        self._scan_generation += 1
        gen = self._scan_generation
        worker = _WatchFolderScanWorker(
            gen,
            self.service,
            entries,
            self.database,
            list(getattr(settings, "watch_folder_ignored_hashes", ()) or ()),
            configured,
            settings,
            parent=self,
        )
        self._scan_worker = worker
        worker.scan_ready.connect(self._on_scan_ready)
        worker.finished.connect(self._on_scan_worker_finished)
        worker.start()

    def _on_scan_ready(
        self,
        generation: int,
        pending_paths: list[Path],
        configured: bool,
        settings,
        stats_by_path: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        if (
            self._stopped
            or generation != self._scan_generation
            or getattr(self._bound_window, "_is_closing", False)
        ):
            return
        self._pending_paths = list(pending_paths)
        if isinstance(stats_by_path, dict):
            self._pending_stats = {
                str(k): (int(v[0]), int(v[1]))
                for k, v in stats_by_path.items()
            }
        else:
            rebuilt_stats: dict[str, tuple[int, int]] = {}
            for path in self._pending_paths:
                try:
                    st = path.stat(follow_symlinks=False)
                    rebuilt_stats[str(path)] = (int(st.st_size), int(st.st_mtime_ns))
                except OSError:
                    continue
            self._pending_stats = rebuilt_stats
        self.pending_changed.emit(len(self._pending_paths), configured)
        if configured and self._pending_paths:
            self._maybe_start_prefetch(self._pending_paths, settings)

    def _on_scan_worker_finished(self, worker: _WatchFolderScanWorker | None = None) -> None:
        if worker is None:
            worker = self.sender()
        if worker is None:
            return
        if isinstance(worker, QThread):
            try:
                worker.wait(500 if worker.isRunning() else 50)
            except RuntimeError:
                pass
        if self._scan_worker is worker:
            self._scan_worker = None
        if worker in self._stale_scan_workers:
            self._stale_scan_workers.remove(worker)
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        if (
            self._rescan_pending
            and not self._stopped
            and not getattr(self._bound_window, "_is_closing", False)
            and self._scan_worker is None
            and not self._has_running_scan_worker()
        ):
            self._rescan_pending = False
            self.refresh_now()

    def _has_running_scan_worker(self) -> bool:
        for worker in [self._scan_worker, *self._stale_scan_workers]:
            if worker is None:
                continue
            try:
                if worker.isRunning():
                    return True
            except RuntimeError:
                continue
        return False

    def is_scan_active(self) -> bool:
        if self.pipeline_mode:
            for worker in [
                getattr(self, "_baseline_worker", None),
                getattr(self, "_pipeline_scan_worker", None),
                *(getattr(self, "_stale_watch_workers", ()) or ()),
            ]:
                if worker is None:
                    continue
                try:
                    if worker.isRunning():
                        return True
                except RuntimeError:
                    continue
        if not self._stopped and (self._rescan_pending or self._scan_worker is not None):
            return True
        return self._has_running_scan_worker()

    def get_pending_for_import(self) -> list[Path]:
        """Return validated stabilized watch-folder PDFs from the background snapshot."""
        settings = self.settings_service.load()
        configured = bool(str(settings.watch_folder_path or "").strip())
        if not configured or self._stopped:
            self._pending_paths = []
            self._pending_stats = {}
            self.pending_changed.emit(0, configured)
            return []

        valid_paths: list[Path] = []
        valid_stats: dict[str, tuple[int, int]] = {}
        stale = not self._pending_paths
        for path in self._pending_paths:
            try:
                if not path.is_file():
                    stale = True
                    continue
                st = path.stat(follow_symlinks=False)
                current_stat = (int(st.st_size), int(st.st_mtime_ns))
            except OSError:
                stale = True
                continue
            if current_stat[0] <= 0:
                stale = True
                continue
            expected_stat = self._pending_stats.get(str(path))
            if expected_stat is not None and current_stat != expected_stat:
                stale = True
                continue
            valid_paths.append(path)
            valid_stats[str(path)] = current_stat

        if len(valid_paths) != len(self._pending_paths):
            self._pending_paths = valid_paths
            self._pending_stats = valid_stats
            self.pending_changed.emit(len(valid_paths), True)

        if stale or not valid_paths:
            self.schedule_refresh()

        return list(valid_paths)

    def _update_stabilization(self, entries: list[WatchPdfEntry]) -> list[WatchPdfEntry]:
        """Require two matching (size_bytes, mtime_ns) scans spaced ~1.5-2s apart before hashing."""
        if self._stopped or not entries:
            self._observed_file_stats.clear()
            self._first_seen_monotonic.clear()
            self._stabilized_paths.clear()
            self._stabilize_timer.stop()
            return []

        now = time.monotonic()
        stabilize_sec = self._prefetch_stabilize_ms / 1000.0
        required_sec = stabilize_sec * 0.85
        active_keys: set[str] = set()
        stabilized: list[WatchPdfEntry] = []
        needs_recheck_ms: int | None = None

        for entry in entries:
            if entry.size_bytes <= 0:
                continue
            key = str(entry.path)
            active_keys.add(key)
            cur_stat = (int(entry.size_bytes), int(entry.mtime_ns))
            prev_stat = self._observed_file_stats.get(key)
            if prev_stat != cur_stat:
                self._observed_file_stats[key] = cur_stat
                self._first_seen_monotonic[key] = now
                self._stabilized_paths.discard(key)
                if self._prefetch_stabilize_ms > 0:
                    needs_recheck_ms = (
                        self._prefetch_stabilize_ms
                        if needs_recheck_ms is None
                        else min(needs_recheck_ms, self._prefetch_stabilize_ms)
                    )
                continue

            elapsed = now - self._first_seen_monotonic.get(key, now)
            if elapsed >= required_sec:
                self._stabilized_paths.add(key)
                stabilized.append(entry)
            else:
                rem_ms = max(50, int(math.ceil((stabilize_sec - elapsed) * 1000.0)) + 20)
                needs_recheck_ms = rem_ms if needs_recheck_ms is None else min(needs_recheck_ms, rem_ms)

        for stale_key in list(self._observed_file_stats):
            if stale_key not in active_keys:
                self._observed_file_stats.pop(stale_key, None)
                self._first_seen_monotonic.pop(stale_key, None)
                self._stabilized_paths.discard(stale_key)

        if needs_recheck_ms is not None and not self._stopped:
            self._stabilize_timer.start(needs_recheck_ms)
        else:
            self._stabilize_timer.stop()

        return stabilized

    def is_prefetch_active(self) -> bool:
        if self.pipeline_mode:
            ocr_w = getattr(self, "_ocr_worker", None)
            if ocr_w is not None:
                try:
                    if ocr_w.isRunning():
                        return True
                except RuntimeError:
                    pass
        worker = self._prefetch_worker
        if worker is None:
            return False
        try:
            return bool(worker.isRunning())
        except RuntimeError:
            return False

    def _can_start_prefetch(self) -> bool:
        if self._stopped or self._cache_dir is None:
            return False
        if getattr(self._bound_window, "_is_closing", False):
            return False
        if time.monotonic() < self._prefetch_suppressed_until:
            return False
        if self.is_prefetch_active():
            return False
        if self._import_controller is not None:
            try:
                if self._import_controller.is_import_active():
                    return False
            except Exception:
                return False
        if COORDINATOR.is_busy():
            return False

        profile = resource_profile_from_environment()
        decision = MemoryGovernor(profile).sample()
        if not decision.allow_heavy_task:
            return False
        if profile.economy_memory_policy:
            _total_bytes, avail_bytes = system_memory_status()
            if avail_bytes > 0 and avail_bytes < PREFETCH_ECONOMY_MIN_AVAIL_RAM_BYTES:
                return False
            proc_info = process_memory_info()
            proc_bytes = int(
                getattr(proc_info, "private_bytes", 0)
                or getattr(proc_info, "working_set_bytes", 0)
                or getattr(proc_info, "current_bytes", 0)
                or 0
            )
            if proc_bytes > PREFETCH_ECONOMY_MAX_PROCESS_RAM_BYTES:
                return False
        return True

    def _maybe_start_prefetch(self, stabilized_paths: list[Path], settings) -> Path | None:
        if not self._can_start_prefetch():
            return None
        assert self._cache_dir is not None

        ignored_set = {
            str(item or "").strip().lower()
            for item in (getattr(settings, "watch_folder_ignored_hashes", ()) or ())
            if str(item or "").strip()
        }
        cache = ParserCache(self._cache_dir)

        for candidate in stabilized_paths:
            try:
                if not candidate.is_file():
                    continue
                st = candidate.stat(follow_symlinks=False)
                current_stat = (int(st.st_size), int(st.st_mtime_ns))
            except OSError:
                continue
            if current_stat[0] <= 0:
                continue
            saved_stat = self._pending_stats.get(str(candidate))
            if saved_stat is not None and current_stat != saved_stat:
                continue

            digest = self.service.get_file_sha256(candidate)
            if not digest or digest in ignored_set:
                continue
            try:
                _, cached_ocr = cache.load_ocr(candidate, cache_key=digest)
            except OSError:
                cached_ocr = None
            if cached_ocr is not None:
                continue

            worker = create_ocr_worker(
                OCRWorker,
                str(candidate),
                cache_dir=self._cache_dir,
                sha256=digest,
                expected_stat=current_stat,
            )
            self._prefetch_worker = worker
            self._prefetch_path = str(candidate)
            self._prefetch_cancelled = False
            worker.text_ready.connect(self._on_prefetch_ocr_ready_slot)
            worker.error.connect(self._on_prefetch_ocr_error_slot)
            worker.finished.connect(self._on_prefetch_thread_finished_slot)
            self.prefetch_started.emit(str(candidate))
            worker.start()
            return candidate
        return None

    def _on_prefetch_ocr_ready_slot(self, _payload=None) -> None:
        worker = self.sender()
        path_str = getattr(worker, "pdf_path", "") or self._prefetch_path
        self._on_prefetch_ocr_ready(str(path_str))

    def _on_prefetch_ocr_error_slot(self, message: str = "") -> None:
        worker = self.sender()
        path_str = getattr(worker, "pdf_path", "") or self._prefetch_path
        self._on_prefetch_ocr_error(str(path_str), str(message))

    def _on_prefetch_thread_finished_slot(self) -> None:
        worker = self.sender()
        if worker is None:
            worker = self._prefetch_worker
        if worker is None:
            return
        path_str = getattr(worker, "pdf_path", "") or self._prefetch_path
        self._on_prefetch_thread_finished(worker, str(path_str))

    def _on_prefetch_ocr_ready(self, path_str: str) -> None:
        logger.debug("Watch folder prefetch cached OCR for %s", Path(path_str).name)

    def _on_prefetch_ocr_error(self, path_str: str, message: str) -> None:
        logger.debug("Watch folder prefetch skipped/failed for %s: %s", Path(path_str).name, message)

    def _on_prefetch_thread_finished(self, worker, path_str: str) -> None:
        was_cancelled = self._prefetch_cancelled
        if self._prefetch_worker is worker:
            self._prefetch_worker = None
            self._prefetch_path = ""
        try:
            worker.deleteLater()
        except RuntimeError:
            pass
        import_active = False
        if self._import_controller is not None:
            try:
                import_active = bool(self._import_controller.is_import_active())
            except Exception:
                import_active = False
        if not self._stopped and not getattr(self._bound_window, "_is_closing", False):
            if not was_cancelled and not import_active:
                try:
                    finalize_ocr_batch_memory(force_release=False)
                except Exception:
                    logger.debug("Watch folder prefetch memory finalize failed", exc_info=True)
            self.prefetch_finished.emit(path_str, not was_cancelled)

    def suppress_prefetch(self, seconds: float = 20.0) -> None:
        self._prefetch_suppressed_until = max(
            self._prefetch_suppressed_until,
            time.monotonic() + max(0.0, float(seconds)),
        )
        self.cancel_prefetch(wait_ms=0)

    def cancel_prefetch(self, *, wait_ms: int = 0) -> None:
        if self.pipeline_mode:
            ocr_w = getattr(self, "_ocr_worker", None)
            if ocr_w is not None:
                try:
                    if ocr_w.isRunning():
                        ocr_w.requestInterruption()
                        if wait_ms > 0:
                            ocr_w.wait(int(wait_ms))
                except RuntimeError:
                    self._ocr_worker = None
        worker = self._prefetch_worker
        if worker is None:
            return
        self._prefetch_cancelled = True
        try:
            if worker.isRunning():
                worker.requestInterruption()
                if wait_ms > 0:
                    worker.wait(int(wait_ms))
        except RuntimeError:
            self._prefetch_worker = None
            self._prefetch_path = ""

    def pending_paths(self) -> list[Path]:
        return list(self._pending_paths)

    def set_watch_folder(
        self,
        folder_path: str | Path,
        *,
        interactive: bool = False,
        auto_baseline_mode: str = "baseline_only",
    ) -> list[Path]:
        settings = self.settings_service.load()
        cleaned = str(folder_path or "").strip()
        settings.watch_folder_path = cleaned
        self.settings_service.save(settings)
        self.service.clear_cache()
        if self.pipeline_mode:
            self._sync_watcher(cleaned)
            self._start_pipeline_for_folder(
                cleaned,
                interactive=interactive,
                auto_baseline_mode=auto_baseline_mode,
            )
            return []
        return self.refresh_now()

    def ignore_sha256(self, sha256: str) -> None:
        digest = str(sha256 or "").strip().lower()
        if not digest:
            return
        if self.pipeline_mode:
            self.state_store.mark_ignored(sha256=digest)
            self._emit_pipeline_ui_refresh()
            return
        settings = self.settings_service.load()
        if digest not in settings.watch_folder_ignored_hashes:
            settings.watch_folder_ignored_hashes.append(digest)
            self.settings_service.save(settings)
        self.refresh_now()

    def ignore_file(self, file_path: str | Path) -> str | None:
        digest = self.service.get_file_sha256(file_path)
        if not digest:
            return None
        self.ignore_sha256(digest)
        return digest

    def reset_ignored(self) -> list[Path]:
        settings = self.settings_service.load()
        if settings.watch_folder_ignored_hashes:
            settings.watch_folder_ignored_hashes = []
            self.settings_service.save(settings)
        if self.pipeline_mode:
            self.state_store.reset_ignored()
            self._emit_pipeline_ui_refresh()
            self._maybe_start_quiet_ocr()
            return []
        return self.refresh_now()

    def bind_window(self, window, import_controller, request_controller=None) -> None:
        self._bound_window = window
        self._import_controller = import_controller
        if self.pipeline_mode:
            self._request_controller = request_controller
        if self._cache_dir is None:
            paths = getattr(window, "paths", None)
            data_dir = getattr(paths, "data", None)
            if data_dir is not None:
                self._cache_dir = Path(data_dir) / "parser_cache"
                if self.pipeline_mode and not self.state_store.state_file.exists():
                    self.state_store = self.state_store.__class__(Path(data_dir) / "watch_folder_state.json")
                    self.state_store.load()
                    self.docs_hash_cache = self.docs_hash_cache.__class__(Path(data_dir) / "documents_hash_cache.json")
        window.installEventFilter(self)
        import_controller.finished.connect(self.refresh_now)
        import_controller.watch_folder_file_skipped.connect(self.ignore_sha256)
        if self.pipeline_mode and hasattr(import_controller, "watch_folder_file_imported"):
            import_controller.watch_folder_file_imported.connect(self.on_watch_file_imported)
        if self.pipeline_mode and hasattr(import_controller, "watch_folder_draft_ignored"):
            import_controller.watch_folder_draft_ignored.connect(self.on_watch_draft_ignored)
        if self.pipeline_mode and hasattr(import_controller, "watch_folder_draft_skipped_once"):
            import_controller.watch_folder_draft_skipped_once.connect(self.on_watch_draft_skipped_once)
        if self.pipeline_mode and hasattr(import_controller, "watch_folder_pipeline_closed"):
            import_controller.watch_folder_pipeline_closed.connect(self.on_watch_pipeline_closed)
        if self.pipeline_mode and hasattr(import_controller, "request_saved"):
            import_controller.request_saved.connect(self._maybe_start_quiet_ocr)
        if request_controller is not None:
            request_controller.changed.connect(self.schedule_refresh)
        if hasattr(window, "settings"):
            self.settings_updated.connect(lambda s: setattr(window, "settings", s))
        if hasattr(window, "show_toast"):
            self.toast_requested.connect(window.show_toast)

    def bind_registry_page(self, page, import_controller) -> None:
        if self._import_controller is None:
            self._import_controller = import_controller
        if self.pipeline_mode:
            self._registry_page = page
            page.watch_import_requested.connect(self.on_watch_button_clicked)
            self._emit_pipeline_ui_refresh(force=True)
            return
        page.watch_import_requested.connect(
            lambda: import_controller.import_from_watch_folder(self.get_pending_for_import())
        )
        self.pending_changed.connect(page.set_watch_folder_state)
        settings = self.settings_service.load()
        page.set_watch_folder_state(
            len(self._pending_paths),
            bool(str(settings.watch_folder_path or "").strip()),
        )

    def bind_settings_page(self, page, on_reloaded=None) -> None:
        if self.pipeline_mode:
            self._settings_page = page
            cur = self.settings_service.load()
            if hasattr(page, "set_watch_rules"):
                page.set_watch_rules(
                    outgoing_prefixes=cur.watch_folder_outgoing_prefixes,
                    incoming_markers=cur.watch_folder_incoming_markers,
                    ambiguous_policy=cur.watch_folder_ambiguous_policy,
                    poll_interval_sec=cur.watch_folder_poll_interval_sec,
                )

        def _on_folder_changed(folder_path: str):
            self.set_watch_folder(folder_path, interactive=self.pipeline_mode)
            if callable(on_reloaded):
                on_reloaded(self.settings_service.load())
            self.toast_requested.emit(
                "Папка сканера обновлена",
                "Отслеживание папки включено." if str(folder_path or "").strip() else "Папка сканера очищена.",
                "info",
            )

        def _on_reset():
            self.reset_ignored()
            if callable(on_reloaded):
                on_reloaded(self.settings_service.load())
            self.toast_requested.emit("Папка сканера", "Список скрытых файлов сброшен.", "info")

        def _on_rules_changed(cfg: dict):
            changed = self.apply_rules(cfg)
            if callable(on_reloaded):
                on_reloaded(self.settings_service.load())
            if changed:
                self.toast_requested.emit(
                    "Правила папки применены",
                    f"Переклассифицировано файлов: {changed}.",
                    "info",
                )

        page.watch_folder_changed.connect(_on_folder_changed)
        page.watch_ignored_reset_requested.connect(_on_reset)
        if hasattr(page, "watch_rules_changed"):
            page.watch_rules_changed.connect(_on_rules_changed)
        if self.pipeline_mode and hasattr(page, "watch_baseline_requested"):
            page.watch_baseline_requested.connect(self.recheck_watch_folder_baseline)
        self.ignored_count_changed.connect(page.set_watch_ignored_count)

    def eventFilter(self, watched, event):
        if (
            event.type() == QEvent.Type.WindowActivate
            and not self._stopped
            and not getattr(watched, "_is_closing", False)
        ):
            if (time.monotonic() - self._last_refresh_monotonic) >= 2.0:
                self.schedule_refresh()
        return super().eventFilter(watched, event)

    def stop(self) -> None:
        self._stopped = True
        self._rescan_pending = False
        self._debounce_timer.stop()
        self._stabilize_timer.stop()
        self._stop_pipeline()
        self._cancel_active_scan()
        remaining_workers: list[_WatchFolderScanWorker] = []
        for worker in list(self._stale_scan_workers):
            try:
                if worker.isRunning():
                    worker.requestInterruption()
                    worker.wait(2000)
                if worker.isRunning():
                    remaining_workers.append(worker)
            except RuntimeError:
                pass
        self._stale_scan_workers = remaining_workers
        self.cancel_prefetch(wait_ms=2500)
        dirs = self._watcher.directories()
        if dirs:
            self._watcher.removePaths(dirs)
        self._watched_dir = ""
