from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import threading
from typing import Callable


from app.watch_folder_state import STREAM_HASH_CHUNK_BYTES

logger = logging.getLogger(__name__)
_HASH_CHUNK_SIZE = STREAM_HASH_CHUNK_BYTES  # 64 KB streaming chunks


@dataclass(frozen=True, slots=True)
class WatchPdfEntry:
    """Lightweight stat-only metadata for a top-level PDF in the watch folder."""

    path: Path
    name: str
    size_bytes: int
    mtime_ns: int
    name_lower: str


class WatchFolderService:
    """Scans a top-level watch folder for new PDF files not in DB or ignored."""

    def __init__(self) -> None:
        self._cache_lock = threading.Lock()
        self._hash_cache: dict[tuple[str, int, int], str] = {}

    @staticmethod
    def _cache_path_key(path: str | Path) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._hash_cache.clear()

    def discover_pdfs(self, watch_dir: str | Path | None) -> list[WatchPdfEntry]:
        """Return top-level non-empty PDF entries using scandir + stat only (no file reads)."""
        _ok, entries = self.discover_pdfs_checked(watch_dir)
        return entries

    def discover_pdfs_checked(self, watch_dir: str | Path | None) -> tuple[bool, list[WatchPdfEntry]]:
        """Return ``(ok, entries)`` distinguishing empty folder from inaccessible/error."""
        raw_dir = str(watch_dir or "").strip()
        if not raw_dir:
            return False, []
        folder = Path(raw_dir)
        try:
            if not folder.exists() or not folder.is_dir():
                return False, []
        except OSError:
            return False, []

        entries: list[WatchPdfEntry] = []
        active_keys: set[tuple[str, int, int]] = set()
        try:
            with os.scandir(folder) as scandir_it:
                for entry in scandir_it:
                    if not entry.name.lower().endswith(".pdf"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat_result = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    size_bytes = int(stat_result.st_size)
                    if size_bytes <= 0:
                        continue
                    mtime_ns = int(stat_result.st_mtime_ns)
                    entry_path = Path(entry.path)
                    active_keys.add((self._cache_path_key(entry_path), size_bytes, mtime_ns))
                    entries.append(
                        WatchPdfEntry(
                            path=entry_path,
                            name=entry.name,
                            size_bytes=size_bytes,
                            mtime_ns=mtime_ns,
                            name_lower=entry.name.lower(),
                        )
                    )
        except OSError as exc:
            logger.warning("Не удалось просканировать папку сканера: %s", exc)
            return False, []

        with self._cache_lock:
            stale_keys = [key for key in self._hash_cache if key not in active_keys]
            for key in stale_keys:
                self._hash_cache.pop(key, None)

        entries.sort(key=lambda item: (-item.mtime_ns, item.name_lower))
        return True, entries

    def filter_pending(
        self,
        entries: Iterable[WatchPdfEntry | Path],
        *,
        database,
        ignored_hashes: Iterable[str] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[Path]:
        """Hash discovered entries (using cache) and filter out ignored/already imported PDFs."""
        ignored_set = {
            str(item or "").strip().lower()
            for item in (ignored_hashes or ())
            if str(item or "").strip()
        }

        candidates: list[tuple[int, str, Path, str]] = []
        for raw_entry in entries:
            if should_cancel is not None and should_cancel():
                return []
            if isinstance(raw_entry, WatchPdfEntry):
                entry = raw_entry
            else:
                path_obj = Path(raw_entry)
                try:
                    stat_result = path_obj.stat(follow_symlinks=False)
                except OSError:
                    continue
                size_bytes = int(stat_result.st_size)
                if size_bytes <= 0:
                    continue
                entry = WatchPdfEntry(
                    path=path_obj,
                    name=path_obj.name,
                    size_bytes=size_bytes,
                    mtime_ns=int(stat_result.st_mtime_ns),
                    name_lower=path_obj.name.lower(),
                )

            cache_key = (self._cache_path_key(entry.path), entry.size_bytes, entry.mtime_ns)
            with self._cache_lock:
                sha256 = self._hash_cache.get(cache_key)
            if sha256 is None:
                if should_cancel is not None:
                    sha256 = self._compute_file_sha256(entry.path, should_cancel=should_cancel)
                else:
                    sha256 = self._compute_file_sha256(entry.path)
                if not sha256:
                    if should_cancel is not None and should_cancel():
                        return []
                    continue
                try:
                    after_stat = entry.path.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (
                    int(after_stat.st_size) != entry.size_bytes
                    or int(after_stat.st_mtime_ns) != entry.mtime_ns
                ):
                    continue
                with self._cache_lock:
                    self._hash_cache[cache_key] = sha256

            if sha256 in ignored_set:
                continue

            candidates.append((entry.mtime_ns, entry.name_lower, entry.path, sha256))

        if candidates and database is not None:
            if should_cancel is not None and should_cancel():
                return []
            existing_hashes: set[str] = set()
            batch_fn = getattr(database, "find_existing_fingerprints", None)
            if callable(batch_fn):
                try:
                    existing_hashes = {
                        str(h or "").strip().lower()
                        for h in batch_fn([item[3] for item in candidates])
                    }
                except Exception as exc:
                    logger.warning("Ошибка пакетной проверки дубликатов в watch folder: %s", exc)
                    existing_hashes = set()
                candidates = [item for item in candidates if item[3] not in existing_hashes]
            else:
                filtered: list[tuple[int, str, Path, str]] = []
                for item in candidates:
                    if should_cancel is not None and should_cancel():
                        return []
                    try:
                        existing = database.find_request_by_fingerprint(item[3], 0)
                    except Exception as exc:
                        logger.warning("Ошибка проверки дубликата в watch folder: %s", exc)
                        existing = None
                    if existing is None:
                        filtered.append(item)
                candidates = filtered

        candidates.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in candidates]

    def scan_pending(
        self,
        watch_dir: str | Path | None,
        *,
        database,
        ignored_hashes: Iterable[str] | None = None,
    ) -> list[Path]:
        """Return top-level non-empty PDF paths sorted newest mtime first."""
        discovered = self.discover_pdfs(watch_dir)
        if not discovered:
            return []
        return self.filter_pending(
            discovered,
            database=database,
            ignored_hashes=ignored_hashes,
        )

    def get_file_sha256(self, file_path: str | Path) -> str | None:
        """Return cached or freshly calculated lowercase SHA-256 hex digest."""
        path = Path(file_path)
        try:
            stat_result = path.stat(follow_symlinks=False)
            size_before = int(stat_result.st_size)
            mtime_before = int(stat_result.st_mtime_ns)
            if size_before <= 0:
                return None
            cache_key = (self._cache_path_key(path), size_before, mtime_before)
        except OSError:
            return None

        with self._cache_lock:
            cached = self._hash_cache.get(cache_key)
        if cached:
            return cached
        digest = self._compute_file_sha256(path)
        if not digest:
            return None
        try:
            after_stat = path.stat(follow_symlinks=False)
        except OSError:
            return None
        if int(after_stat.st_size) != size_before or int(after_stat.st_mtime_ns) != mtime_before:
            return None
        with self._cache_lock:
            self._hash_cache[cache_key] = digest
        return digest

    @staticmethod
    def is_file_readable(file_path: str | Path) -> bool:
        """Read-only probe verifying a PDF can be opened without PermissionError/OSError."""
        path = Path(file_path)
        try:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".pdf":
                return False
            with path.open("rb") as handle:
                first_byte = handle.read(1)
            return bool(first_byte)
        except OSError:
            return False

    @staticmethod
    def _compute_file_sha256(
        file_path: Path,
        should_cancel: Callable[[], bool] | None = None,
    ) -> str | None:
        hasher = hashlib.sha256()
        try:
            if file_path.is_symlink() or not file_path.is_file():
                return None
            with file_path.open("rb") as handle:
                while True:
                    if should_cancel is not None and should_cancel():
                        return None
                    chunk = handle.read(_HASH_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
        except OSError:
            return None
        return hasher.hexdigest().lower()
