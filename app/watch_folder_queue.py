from __future__ import annotations

from collections.abc import Callable, Iterable
import logging
from pathlib import Path
import threading
from typing import Any

from PySide6.QtCore import QThread, Signal

from app.background_task_coordinator import COORDINATOR
from app.memory_governor import MemoryGovernor
from app.memory_metrics import process_memory_info, system_memory_status
from app.parser_cache import ParserCache
from app.resource_profile import resource_profile_from_environment
from app.watch_folder_service import WatchFolderService
from app.watch_folder_state import (
    DocumentsHashCache,
    STATUS_DRAFT_READY,
    STATUS_ERROR,
    STATUS_IMPORTED,
    STATUS_IGNORED,
    STATUS_NEEDS_REVIEW,
    STATUS_OUTGOING,
    STATUS_QUEUED,
    WatchFolderStateStore,
)

logger = logging.getLogger(__name__)

WATCH_COORDINATOR_TASK = "ocr_watch_folder"
ECONOMY_MIN_AVAIL_RAM_BYTES = 450 * 1024 * 1024
ECONOMY_MAX_PROCESS_RAM_BYTES = 650 * 1024 * 1024


def _stat_pair(path: Path) -> tuple[int, int] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st = path.stat(follow_symlinks=False)
        return int(st.st_size), int(st.st_mtime_ns)
    except OSError:
        return None


def _can_run_heavy_watch_ocr() -> tuple[bool, str]:
    profile = resource_profile_from_environment()
    decision = MemoryGovernor(profile).sample()
    if not decision.allow_heavy_task:
        return False, "Недостаточно памяти для фонового OCR"
    if profile.economy_memory_policy:
        _total, avail = system_memory_status()
        if avail > 0 and avail < ECONOMY_MIN_AVAIL_RAM_BYTES:
            return False, "Мало доступной ОЗУ в экономном режиме"
        proc = process_memory_info()
        proc_bytes = int(
            getattr(proc, "private_bytes", 0)
            or getattr(proc, "working_set_bytes", 0)
            or getattr(proc, "current_bytes", 0)
            or 0
        )
        if proc_bytes > ECONOMY_MAX_PROCESS_RAM_BYTES:
            return False, "Достигнут лимит памяти процесса в экономном режиме"
    return True, ""


class WatchFolderBaselineWorker(QThread):
    """One-shot background analysis when connecting or switching Watch Folder (no OCR)."""

    progress = Signal(int, int, str)
    completed = Signal(int, object)
    failed = Signal(int, str)
    cancelled = Signal(int)

    def __init__(
        self,
        generation: int,
        watch_dir: str | Path,
        documents_dir: str | Path | None,
        database,
        state_store: WatchFolderStateStore,
        docs_hash_cache: DocumentsHashCache,
        service: WatchFolderService,
        *,
        ignored_hashes: Iterable[str] | None = None,
        outgoing_prefixes: Iterable[str] | None = None,
        incoming_markers: Iterable[str] | None = None,
        ambiguous_policy: str = "incoming",
    ) -> None:
        super().__init__(None)  # Detached parent for safe shutdown
        self.generation = int(generation)
        self.watch_dir = str(watch_dir or "").strip()
        self.documents_dir = Path(documents_dir) if documents_dir else None
        self.database = database
        self.state_store = state_store
        self.docs_hash_cache = docs_hash_cache
        self.service = service
        self.ignored_hashes = list(ignored_hashes or ())
        self.outgoing_prefixes = list(outgoing_prefixes) if outgoing_prefixes is not None else None
        self.incoming_markers = list(incoming_markers) if incoming_markers is not None else None
        self.ambiguous_policy = str(ambiguous_policy or "incoming")
        self._cancel_event = threading.Event()

    def requestInterruption(self) -> None:
        self._cancel_event.set()
        super().requestInterruption()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        try:
            if self.is_cancelled():
                self.cancelled.emit(self.generation)
                return

            self.progress.emit(0, 0, "Индексируем существующие документы реестра...")
            known_hashes = self.docs_hash_cache.collect_known_hashes(
                self.documents_dir,
                database=self.database,
                should_cancel=self.is_cancelled,
            )
            if self.is_cancelled():
                self.cancelled.emit(self.generation)
                return

            self.state_store.set_watch_dir(self.watch_dir)
            if self.ignored_hashes:
                self.state_store.migrate_ignored_hashes(self.ignored_hashes)

            entries = self.service.discover_pdfs(self.watch_dir)
            total = len(entries)
            self.progress.emit(0, total, f"Проверяем файлы в папке (0/{total})...")
            if self.is_cancelled():
                self.cancelled.emit(self.generation)
                return

            self.state_store.sync_entries(
                entries,
                known_imported_hashes=known_hashes,
                outgoing_prefixes=self.outgoing_prefixes,
                incoming_markers=self.incoming_markers,
                ambiguous_policy=self.ambiguous_policy,
                should_cancel=self.is_cancelled,
            )
            if self.is_cancelled():
                self.cancelled.emit(self.generation)
                return

            counts = self.state_store.counts()
            summary = {
                "watch_dir": self.watch_dir,
                "total": total,
                "imported": counts.get(STATUS_IMPORTED, 0),
                "ignored": counts.get(STATUS_IGNORED, 0),
                "outgoing": counts.get(STATUS_OUTGOING, 0),
                "incoming": counts.get(STATUS_QUEUED, 0),
                "needs_review": counts.get(STATUS_NEEDS_REVIEW, 0),
                "unprocessed": counts.get(STATUS_QUEUED, 0) + counts.get(STATUS_NEEDS_REVIEW, 0),
            }
            self.progress.emit(total, total, "Анализ папки завершён.")
            self.completed.emit(self.generation, summary)
        except Exception as exc:
            if self.isInterruptionRequested():
                self.cancelled.emit(self.generation)
                return
            logger.exception("Ошибка анализа папки наблюдения")
            self.failed.emit(self.generation, str(exc))


class WatchFolderOcrWorker(QThread):
    """Quiet background OCR worker handling strictly ONE queued PDF via COORDINATOR."""

    draft_ready = Signal(str, str)
    deferred = Signal(str, str)
    item_error = Signal(str, str)
    cancelled = Signal(str)

    def __init__(
        self,
        rel_path: str,
        pdf_path: str | Path,
        *,
        sha256: str,
        expected_stat: tuple[int, int],
        cache_dir: str | Path,
        state_store: WatchFolderStateStore,
        ocr_runner: Callable[[Path, Callable[[], bool]], dict[str, Any]] | None = None,
        parse_runner: Callable[[dict[str, Any], str], Any] | None = None,
    ) -> None:
        super().__init__(None)  # Detached parent for safe shutdown
        self.rel_path = str(rel_path)
        self.pdf_path = Path(pdf_path)
        self.sha256 = str(sha256 or "").strip().lower()
        self.expected_stat = (int(expected_stat[0]), int(expected_stat[1]))
        self.cache_dir = Path(cache_dir)
        self.state_store = state_store
        self._ocr_runner = ocr_runner
        self._parse_runner = parse_runner
        self._cancel_event = threading.Event()
        self.was_deferred = False

    def requestInterruption(self) -> None:
        self._cancel_event.set()
        super().requestInterruption()

    def _is_explicitly_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def is_cancelled(self) -> bool:
        return self._is_explicitly_cancelled() or COORDINATOR.is_preempt_requested(
            WATCH_COORDINATOR_TASK
        )

    def _emit_deferred(self, reason: str) -> None:
        self.was_deferred = True
        self.deferred.emit(self.rel_path, reason)

    def _emit_cancelled_or_preempted(self) -> None:
        if not self._is_explicitly_cancelled() and COORDINATOR.is_preempt_requested(WATCH_COORDINATOR_TASK):
            self._emit_deferred("Уступил слот ручному OCR")
        else:
            self.cancelled.emit(self.rel_path)

    def run(self) -> None:
        if self.is_cancelled():
            self._emit_cancelled_or_preempted()
            return

        if not WatchFolderService.is_file_readable(self.pdf_path):
            self._emit_deferred("Файл пока недоступен для чтения")
            return

        mem_ok, mem_reason = _can_run_heavy_watch_ocr()
        if not mem_ok:
            self._emit_deferred(mem_reason)
            return

        acquired = COORDINATOR.try_start(WATCH_COORDINATOR_TASK)
        if not acquired:
            self._emit_deferred("Слот OCR занят задачей пользователя")
            return

        before_stat = None
        try:
            if self.is_cancelled():
                self._emit_cancelled_or_preempted()
                return

            before_stat = _stat_pair(self.pdf_path)
            if before_stat != self.expected_stat:
                self._emit_deferred("Файл изменился перед началом распознавания")
                return

            cache = ParserCache(self.cache_dir)
            cache_key = self.sha256
            ocr_data: dict[str, Any] | None = None
            try:
                loaded_key, cached_ocr = cache.load_ocr(self.pdf_path, cache_key=cache_key or None)
                if loaded_key:
                    cache_key = loaded_key
                ocr_data = cached_ocr
            except (OSError, ValueError):
                ocr_data = None

            if ocr_data is None:
                if self.is_cancelled():
                    self.cancelled.emit(self.rel_path)
                    return
                if self._ocr_runner is not None:
                    ocr_data = self._ocr_runner(self.pdf_path, self.is_cancelled)
                else:
                    ocr_data = self._default_recognize_pdf(self.pdf_path, self.is_cancelled)

            if self.is_cancelled():
                if not self._is_explicitly_cancelled() and COORDINATOR.is_preempt_requested(WATCH_COORDINATOR_TASK):
                    self._emit_deferred("Уступил слот ручному OCR")
                else:
                    self.cancelled.emit(self.rel_path)
                return

            if not isinstance(ocr_data, dict) or not str(ocr_data.get("text") or "").strip():
                msg = "Не удалось извлечь текст из PDF."
                self.state_store.mark_error(
                    self.rel_path,
                    msg,
                    size=before_stat[0],
                    mtime_ns=before_stat[1],
                )
                self.item_error.emit(self.rel_path, msg)
                return

            after_stat = _stat_pair(self.pdf_path)
            if after_stat != before_stat:
                self._emit_deferred("Файл изменился во время распознавания")
                return

            try:
                saved_key = cache.save_ocr(self.pdf_path, ocr_data, cache_key=cache_key or None)
                if saved_key:
                    cache_key = saved_key
            except (OSError, ValueError):
                pass

            if self.is_cancelled():
                self.cancelled.emit(self.rel_path)
                return

            if self._parse_runner is not None:
                parsed = self._parse_runner(ocr_data, self.pdf_path.name)
                diagnostics = getattr(parsed, "_parser_diagnostics", None) or {}
                if cache_key and parsed is not None:
                    try:
                        cache.save_parse(
                            self.pdf_path,
                            parsed,
                            diagnostics if isinstance(diagnostics, dict) else {},
                            parser_version=self._parser_cache_version(cache_dir=self.cache_dir),
                            cache_key=cache_key,
                            file_name=self.pdf_path.name,
                        )
                    except (OSError, ValueError):
                        pass
            else:
                parsed = self._default_parse_ocr(ocr_data, self.pdf_path, cache, cache_key)

            if self.is_cancelled():
                self.cancelled.emit(self.rel_path)
                return

            summary = self._extract_summary(parsed)
            self.state_store.mark_draft_ready(
                self.rel_path,
                sha256=self.sha256,
                size=before_stat[0],
                mtime_ns=before_stat[1],
                cache_key=cache_key,
                summary=summary,
            )
            self.draft_ready.emit(self.rel_path, cache_key)
        except InterruptedError:
            if not self._is_explicitly_cancelled() and COORDINATOR.is_preempt_requested(WATCH_COORDINATOR_TASK):
                self._emit_deferred("Уступил слот ручному OCR")
            else:
                self.cancelled.emit(self.rel_path)
        except Exception as exc:
            if self.is_cancelled():
                self.cancelled.emit(self.rel_path)
                return
            msg = str(exc) or "Ошибка чтения/распознавания PDF"
            logger.info("Watch folder OCR error for %s: %s", self.rel_path, msg)
            err_size = before_stat[0] if before_stat is not None else self.expected_stat[0]
            err_mtime = before_stat[1] if before_stat is not None else self.expected_stat[1]
            self.state_store.mark_error(
                self.rel_path,
                msg,
                size=err_size,
                mtime_ns=err_mtime,
            )
            self.item_error.emit(self.rel_path, msg)
        finally:
            if acquired:
                COORDINATOR.finish(WATCH_COORDINATOR_TASK)

    @staticmethod
    def _default_recognize_pdf(pdf_path: Path, should_cancel: Callable[[], bool]) -> dict[str, Any]:
        from app.document_parser import DocumentParser
        from app.ocr import OCR

        ocr = OCR()
        return ocr.recognize_pdf(
            str(pdf_path),
            sufficiency_check=DocumentParser.is_extraction_sufficient,
            should_cancel=should_cancel,
        )

    @staticmethod
    def _parser_cache_version(cache_dir: Path | None = None) -> str:
        from app.document_parser import get_parser_cache_version
        from app.parser_correction_memory import ParserCorrectionMemory

        correction_memory = (
            ParserCorrectionMemory.for_data_dir(cache_dir.parent)
            if cache_dir is not None
            else None
        )
        return get_parser_cache_version(
            correction_memory.cache_key() if correction_memory else None
        )

    @staticmethod
    def _default_parse_ocr(
        ocr_data: dict[str, Any],
        pdf_path: Path,
        cache: ParserCache,
        cache_key: str,
    ):
        from dataclasses import asdict
        from app.document_parser import DocumentParser, get_parser_cache_version
        from app.parser_correction_memory import ParserCorrectionMemory
        from app.parser_review import compact_parser_diagnostics

        correction_memory = ParserCorrectionMemory.for_data_dir(cache.cache_dir.parent)
        parser_ver = get_parser_cache_version(
            correction_memory.cache_key() if correction_memory else None
        )
        if cache_key:
            try:
                cached = cache.load_parse(
                    pdf_path,
                    parser_version=parser_ver,
                    cache_key=cache_key,
                    file_name=pdf_path.name,
                )
                if cached is not None:
                    req, diag = cached
                    req._parser_diagnostics = diag
                    return req
            except (OSError, ValueError):
                pass
        parser = DocumentParser(correction_memory=correction_memory)
        parsed_req = parser.parse(ocr_data, file_name=pdf_path.name)
        diagnostics = compact_parser_diagnostics(asdict(parser.last_diagnostics))
        parsed_req._parser_diagnostics = diagnostics
        if cache_key:
            try:
                cache.save_parse(
                    pdf_path,
                    parsed_req,
                    diagnostics,
                    parser_version=parser_ver,
                    cache_key=cache_key,
                    file_name=pdf_path.name,
                )
            except (OSError, ValueError):
                pass
        return parsed_req

    @staticmethod
    def _extract_summary(parsed_req) -> dict[str, str]:
        if isinstance(parsed_req, dict):
            return {
                "from_person": str(parsed_req.get("from_person") or ""),
                "from_department": str(parsed_req.get("from_department") or ""),
                "received_date": str(parsed_req.get("received_date") or ""),
                "due_date": str(parsed_req.get("due_date") or ""),
                "request_subject": str(parsed_req.get("request_subject") or ""),
            }
        return {
            "from_person": str(getattr(parsed_req, "from_person", "") or ""),
            "from_department": str(getattr(parsed_req, "from_department", "") or ""),
            "received_date": str(getattr(parsed_req, "received_date", "") or ""),
            "due_date": str(getattr(parsed_req, "due_date", "") or ""),
            "request_subject": str(getattr(parsed_req, "request_subject", "") or ""),
        }


def load_validated_draft(
    rel_path: str,
    watch_dir: str | Path,
    *,
    cache_dir: str | Path,
    state_store: WatchFolderStateStore,
) -> tuple[bool, Path | None, Any, dict[str, Any] | None, str]:
    """Re-verify draft PDF on disk and load cached OCR + parsed Request without re-running OCR."""
    ok, candidate_path, reason = state_store.validate_draft_ready(rel_path, watch_dir)
    if not ok or candidate_path is None:
        return False, None, None, None, reason

    rec = state_store.get_record(rel_path) or {}
    cache_key = str(rec.get("draft_cache_key") or rec.get("sha256") or "").strip().lower()
    if not cache_key:
        state_store.set_file_status(rel_path, STATUS_QUEUED)
        return False, None, None, None, "Кэш распознавания отсутствует; файл возвращён в очередь."

    cache = ParserCache(cache_dir)
    parser_ver = WatchFolderOcrWorker._parser_cache_version(cache.cache_dir)
    try:
        _k, ocr_data = cache.load_ocr(candidate_path, cache_key=cache_key)
        cached_parse = cache.load_parse(
            candidate_path,
            parser_version=parser_ver,
            cache_key=cache_key,
            file_name=candidate_path.name,
        )
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError):
            state_store.set_file_status(rel_path, STATUS_QUEUED)
            return False, None, None, None, "Ключ кэша черновика повреждён; файл возвращён в очередь."
        return False, None, None, None, f"Не удалось прочитать кэш черновика: {exc}"

    parsed_req = None
    diagnostics: dict[str, Any] = {}
    if cached_parse is not None:
        parsed_req, diagnostics = cached_parse

    if ocr_data is None and parsed_req is None:
        state_store.set_file_status(rel_path, STATUS_QUEUED)
        return False, None, None, None, "Кэш черновика устарел; файл возвращён в очередь."

    if parsed_req is None and ocr_data is not None:
        parsed_req = WatchFolderOcrWorker._default_parse_ocr(
            ocr_data, candidate_path, cache, cache_key
        )
        diagnostics = getattr(parsed_req, "_parser_diagnostics", None) or {}

    if parsed_req is not None:
        if diagnostics:
            parsed_req._parser_diagnostics = diagnostics
        if ocr_data is not None:
            parsed_req._ocr_text = str(ocr_data.get("text") or "")
        parsed_req._expected_source_sha256 = str(rec.get("sha256") or cache_key).strip().lower()

    return True, candidate_path, parsed_req, ocr_data, ""
