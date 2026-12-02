from dataclasses import asdict
import inspect
import logging
from pathlib import Path
import threading

from app.background_task_coordinator import COORDINATOR
from app.memory_governor import MemoryGovernor
from app.resource_profile import resource_profile_from_environment

from PySide6.QtCore import QThread, Signal

logger = logging.getLogger(__name__)
_WARMUP_LOCK = threading.Lock()


def create_ocr_worker(
    worker_cls,
    pdf_path: str,
    *,
    cache_dir: str | Path | None = None,
    sha256: str | None = None,
    expected_stat: tuple[int, int] | None = None,
):
    """Instantiate OCRWorker (or a test double) passing expected_stat when supported."""
    kwargs: dict[str, object] = {"cache_dir": cache_dir, "sha256": sha256}
    if expected_stat is not None:
        side_effect = getattr(worker_cls, "side_effect", None)
        inspect_target = side_effect if callable(side_effect) else worker_cls
        try:
            sig = inspect.signature(inspect_target)
            if "expected_stat" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                kwargs["expected_stat"] = expected_stat
        except (TypeError, ValueError):
            kwargs["expected_stat"] = expected_stat
    return worker_cls(pdf_path, **kwargs)


def _pdf_stat_signature(path: str | Path) -> tuple[int, int] | None:
    try:
        st = Path(path).stat()
        return int(st.st_size), int(st.st_mtime_ns)
    except OSError:
        return None


def _lower_worker_priority() -> None:
    try:
        QThread.currentThread().setPriority(QThread.Priority.LowPriority)
    except Exception:
        pass


def release_shared_ocr_engine() -> bool:
    """Release the process-wide OCR engine without coupling UI code to OCR internals.

    Importing the heavy OCR module stays inside the worker/service layer.  Besides
    preserving the UI architecture boundary, this makes the memory-release action
    safe when OCR dependencies are unavailable during lightweight diagnostics/tests.
    """
    try:
        from app.ocr import OCR

        return bool(OCR.reset_shared_engine())
    except Exception:
        return False


def apply_post_document_memory_policy():
    """Release transient memory after one document without slowing normal mode."""
    governor = MemoryGovernor(resource_profile_from_environment())
    return governor.after_document(release_shared_ocr_engine)


def _release_all_inference_engines() -> bool:
    ocr_released = release_shared_ocr_engine()
    ner_released = False
    try:
        from app.ner_runtime import release_default_ner_engine

        ner_released = bool(release_default_ner_engine())
    except Exception:
        pass
    return ocr_released or ner_released


def _can_run_heavy_warmup() -> bool:
    profile = resource_profile_from_environment()
    if profile.economy_memory_policy:
        return False
    return MemoryGovernor(profile).sample().allow_heavy_task


def warmup_ocr_engine_async() -> None:
    """Pre-warm the shared ONNX OCR session and NER in the background when dialog opens."""
    profile = resource_profile_from_environment()
    if profile.economy_memory_policy or COORDINATOR.is_busy():
        return

    def _task() -> None:
        if not _WARMUP_LOCK.acquire(blocking=False):
            return
        try:
            with COORDINATOR.task("warmup") as started:
                if not started:
                    return
                if not _can_run_heavy_warmup():
                    return
                from app.ocr import OCR

                if OCR._shared_ocr is None:
                    OCR()._get_engine()
                if not _can_run_heavy_warmup():
                    return
                try:
                    from app.ner_runtime import get_default_ner_engine

                    ner = get_default_ner_engine()
                    target = getattr(ner, "primary", ner)
                    ensure_loaded = getattr(target, "_ensure_loaded", None)
                    if callable(ensure_loaded):
                        ensure_loaded()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            _WARMUP_LOCK.release()

    threading.Thread(target=_task, name="ocr-warmup", daemon=True).start()


OCR_IDLE_UNLOAD_SECONDS = 240


def finalize_ocr_batch_memory(*, force_release: bool = False, async_trim: bool = True):
    """Return the process to a stable idle footprint after a queue or idle timeout."""
    governor = MemoryGovernor(resource_profile_from_environment())
    return governor.finalize_batch(
        _release_all_inference_engines,
        force_release=force_release,
        async_trim=async_trim,
    )


def prepare_ocr_memory_budget():
    """Create headroom before loading/running OCR in the strict economy profile."""
    governor = MemoryGovernor(resource_profile_from_environment())
    return governor.prepare_heavy_task(release_shared_ocr_engine)


class OCRWorker(QThread):
    text_ready = Signal(object)
    error = Signal(str)
    progress = Signal(int, str)

    def __init__(
        self,
        pdf_path: str,
        cache_dir: str | Path | None = None,
        sha256: str | None = None,
        expected_stat: tuple[int, int] | None = None,
    ):
        super().__init__()
        self.pdf_path = pdf_path
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.sha256 = str(sha256).strip() if sha256 else None
        self.expected_stat = (
            (int(expected_stat[0]), int(expected_stat[1]))
            if expected_stat is not None
            else None
        )
        self._completed: bool = False
        self._result_payload = None
        self._error_message: str | None = None

    def _emit_success(self, payload) -> None:
        self._result_payload = payload
        self._error_message = None
        self._completed = True
        self.text_ready.emit(payload)

    def _emit_error(self, message: str) -> None:
        self._result_payload = None
        self._error_message = str(message)
        self._completed = True
        self.error.emit(self._error_message)

    def run(self):
        _lower_worker_priority()
        profile = resource_profile_from_environment()
        task_started = False
        try:
            self.progress.emit(1, "Ожидание свободного тяжёлого слота...")
            COORDINATOR.request_preempt("ocr_watch_folder")
            task_started = COORDINATOR.wait_start("ocr", timeout=30.0, poll=0.2, should_cancel=self.isInterruptionRequested)
            if not task_started:
                if self.isInterruptionRequested():
                    self._completed = True
                    return
                err_msg = (
                    "Экономный режим: другая тяжёлая операция выполняется слишком долго. "
                    "Повторите импорт после её завершения."
                    if profile.economy_memory_policy
                    else "Другая OCR-операция выполняется слишком долго. Повторите импорт после её завершения."
                )
                self._emit_error(err_msg)
                return
            if profile.economy_memory_policy:
                self.progress.emit(2, "Проверка запаса памяти...")
                decision = prepare_ocr_memory_budget()
                if not decision.allow_heavy_task:
                    current_mb = decision.current_bytes / (1024 * 1024)
                    self._emit_error(
                        f"Недостаточно свободной памяти для безопасного OCR: приложение использует {current_mb:.0f} МБ. "
                        "Закройте лишние окна/программы и повторите импорт."
                    )
                    return

            from app.ocr import OCR, OCRError
            from app.parser_cache import ParserCache

            if self.isInterruptionRequested():
                self._completed = True
                return

            before_stat = _pdf_stat_signature(self.pdf_path)
            lookup_sha256 = self.sha256
            if self.expected_stat is not None and before_stat != self.expected_stat:
                logger.warning(
                    "PDF изменился после preflight, устаревший SHA-256 отброшен: %s",
                    Path(self.pdf_path).name,
                )
                lookup_sha256 = None

            cache = ParserCache(self.cache_dir) if self.cache_dir else None
            cache_key = lookup_sha256 or ""
            if cache is not None:
                self.progress.emit(2, "Проверка кэша распознавания...")
                try:
                    cache_key, cached_ocr = cache.load_ocr(
                        self.pdf_path, cache_key=lookup_sha256
                    )
                except (OSError, ValueError):
                    cache_key, cached_ocr = lookup_sha256 or "", None
                if cached_ocr is not None:
                    self.progress.emit(55, "OCR взят из локального кэша.")
                    self._emit_success(cached_ocr)
                    return
            else:
                cache_key = lookup_sha256 or ""

            from app.document_parser import DocumentParser

            self.progress.emit(2, "Подготовка OCR...")
            ocr = OCR()
            if self.isInterruptionRequested():
                self._completed = True
                return

            def _progress_callback(val: int, msg: str) -> None:
                if self.isInterruptionRequested():
                    raise InterruptedError("OCR interrupted")
                self.progress.emit(val, msg)

            rec_kwargs = {
                "progress_callback": _progress_callback,
                "sufficiency_check": DocumentParser.is_extraction_sufficient,
            }
            try:
                sig = inspect.signature(ocr.recognize_pdf)
                if "should_cancel" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                ):
                    rec_kwargs["should_cancel"] = self.isInterruptionRequested
            except (TypeError, ValueError):
                rec_kwargs["should_cancel"] = self.isInterruptionRequested

            ocr_data = ocr.recognize_pdf(self.pdf_path, **rec_kwargs)
            if self.isInterruptionRequested():
                self._completed = True
                return
            if not ocr_data.get("text", "").strip():
                raise OCRError("Не удалось распознать текст документа.")

            after_stat = _pdf_stat_signature(self.pdf_path)
            file_changed = (
                before_stat is None
                or after_stat is None
                or after_stat != before_stat
            )
            if file_changed:
                logger.warning(
                    "PDF изменился во время OCR, запись в ParserCache пропущена: %s",
                    Path(self.pdf_path).name,
                )
                ocr_data = dict(ocr_data)
                ocr_data["_skip_cache_save"] = True
            elif cache is not None:
                try:
                    cache_key = cache.save_ocr(
                        self.pdf_path,
                        ocr_data,
                        cache_key=cache_key or lookup_sha256 or None,
                    )
                    ocr_data = dict(ocr_data)
                    ocr_data["_cache_key"] = cache_key
                except (OSError, ValueError):
                    pass

            self.progress.emit(55, "OCR завершён.")
            self._emit_success(ocr_data)
        except (InterruptedError, Exception) as error:
            if not self.isInterruptionRequested():
                self._emit_error(str(error))
            else:
                self._completed = True
        finally:
            if task_started:
                COORDINATOR.finish("ocr")


class ParserWorker(QThread):
    result_ready = Signal(object)
    error = Signal(str)
    progress = Signal(int, str)

    def __init__(
        self,
        ocr_data,
        file_name: str = "",
        pdf_path: str | Path | None = None,
        cache_dir: str | Path | None = None,
    ):
        super().__init__()
        self.ocr_data = ocr_data
        self.file_name = file_name
        self.pdf_path = str(pdf_path) if pdf_path else ""
        self.cache_dir = Path(cache_dir) if cache_dir else None

    def run(self):
        _lower_worker_priority()
        try:
            from app.document_parser import DocumentParser, PARSER_VERSION, get_parser_cache_version
            from app.parser_cache import ParserCache
            from app.parser_correction_memory import ParserCorrectionMemory
            from app.parser_review import compact_parser_diagnostics

            if self.isInterruptionRequested():
                return

            cache = ParserCache(self.cache_dir) if self.cache_dir and self.pdf_path else None
            correction_memory = None
            if self.cache_dir is not None:
                correction_memory = ParserCorrectionMemory.for_data_dir(self.cache_dir.parent)
            parser_cache_version = get_parser_cache_version(
                correction_memory.cache_key() if correction_memory else None
            )
            cache_key = ""
            skip_cache_save = False
            if isinstance(self.ocr_data, dict):
                cache_key = str(self.ocr_data.get("_cache_key", "") or "")
                skip_cache_save = bool(self.ocr_data.get("_skip_cache_save", False))

            effective_file_name = self.file_name or Path(self.pdf_path).name

            if cache is not None and not skip_cache_save:
                try:
                    cached = cache.load_parse(
                        self.pdf_path,
                        parser_version=parser_cache_version,
                        cache_key=cache_key or None,
                        file_name=effective_file_name,
                    )
                except (OSError, ValueError):
                    cached = None
                if cached is not None:
                    request, diagnostics = cached
                    self.progress.emit(88, "Поля взяты из кэша parser-а.")
                    self.result_ready.emit({
                        "request": request,
                        "diagnostics": diagnostics,
                        "cache_hit": True,
                    })
                    return

            self.progress.emit(60, "Извлечение данных из OCR...")
            parser = DocumentParser(correction_memory=correction_memory)
            request = parser.parse(self.ocr_data, file_name=effective_file_name)
            if self.isInterruptionRequested():
                return
            self.progress.emit(88, "Проверка результата...")
            diagnostics = compact_parser_diagnostics(asdict(parser.last_diagnostics))
            save_parser_cache_version = get_parser_cache_version(
                correction_memory.cache_key() if correction_memory else None
            )

            if cache is not None and not skip_cache_save:
                try:
                    if not cache_key:
                        cache_key = cache.save_ocr(self.pdf_path, self.ocr_data)
                    cache.save_parse(
                        self.pdf_path,
                        request,
                        diagnostics,
                        parser_version=save_parser_cache_version,
                        cache_key=cache_key,
                        file_name=effective_file_name,
                    )
                except (OSError, ValueError):
                    pass

            if self.isInterruptionRequested():
                return
            self.result_ready.emit({
                "request": request,
                "diagnostics": diagnostics,
                "cache_hit": False,
            })
        except Exception as error:
            if not self.isInterruptionRequested():
                self.error.emit(str(error))
        finally:
            # OCR blocks can be large. The UI stores only compact diagnostics and
            # text needed for search, so release the worker's reference immediately.
            self.ocr_data = None
