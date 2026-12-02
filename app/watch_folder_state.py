from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from app.watch_folder_classifier import (
    classify_watch_filename,
    normalize_rule_list,
    DEFAULT_INCOMING_MARKERS,
    DEFAULT_OUTGOING_PREFIXES,
)

logger = logging.getLogger(__name__)

STREAM_HASH_CHUNK_BYTES = 64 * 1024  # 64 KB strict memory budget
STATE_FORMAT_VERSION = 1

STATUS_IMPORTED = "imported"
STATUS_IGNORED = "ignored"
STATUS_OUTGOING = "outgoing"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_QUEUED = "queued"
STATUS_DRAFT_READY = "draft_ready"
STATUS_ERROR = "error"

ALL_WATCH_STATUSES = frozenset(
    {
        STATUS_IMPORTED,
        STATUS_IGNORED,
        STATUS_OUTGOING,
        STATUS_NEEDS_REVIEW,
        STATUS_QUEUED,
        STATUS_DRAFT_READY,
        STATUS_ERROR,
    }
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm_dir_key(path: str | Path | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.abspath(raw))


def _norm_rel_key(rel_path: str | Path) -> str:
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        return ""
    if raw.startswith(("/", "\\")) or os.path.isabs(raw):
        return ""
    if len(raw) >= 2 and raw[1] == ":":
        return ""
    norm = raw.replace("\\", "/").strip("/")
    if not norm:
        return ""
    parts = norm.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return "/".join(parts)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return int(default)


def stream_file_sha256(
    file_path: str | Path,
    *,
    should_cancel: Callable[[], bool] | None = None,
    chunk_size: int = STREAM_HASH_CHUNK_BYTES,
) -> str | None:
    """Compute SHA-256 strictly in small streaming chunks (default 64 KB)."""
    path = Path(file_path)
    step = max(4096, int(chunk_size or STREAM_HASH_CHUNK_BYTES))
    hasher = hashlib.sha256()
    try:
        if not path.is_file() or path.is_symlink():
            return None
        with path.open("rb") as handle:
            while True:
                if should_cancel is not None and should_cancel():
                    return None
                chunk = handle.read(step)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError:
        return None
    return hasher.hexdigest().lower()


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON via temp file + flush + fsync + os.replace()."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            delete=False,
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
        ) as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
            tmp_path = Path(handle.name)
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("Не удалось прочитать %s: %s", path.name, exc)
        return None
    return data if isinstance(data, dict) else None


class DocumentsHashCache:
    """Persistent stat-indexed SHA-256 cache for PDFs in data/documents/."""

    def __init__(self, cache_file: str | Path) -> None:
        self.cache_file = Path(cache_file)
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def load(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            if self._loaded:
                return dict(self._entries)
            data = _read_json_dict(self.cache_file)
            loaded: dict[str, dict[str, Any]] = {}
            if data and isinstance(data.get("entries"), dict):
                for key, item in data["entries"].items():
                    if not isinstance(item, dict):
                        continue
                    digest = str(item.get("sha256") or "").strip().lower()
                    if not digest:
                        continue
                    loaded[_norm_rel_key(key)] = {
                        "size": int(item.get("size") or 0),
                        "mtime_ns": int(item.get("mtime_ns") or 0),
                        "sha256": digest,
                    }
            self._entries = loaded
            self._loaded = True
            return dict(self._entries)

    def save(self) -> None:
        with self._lock:
            payload = {
                "format_version": STATE_FORMAT_VERSION,
                "entries": dict(sorted(self._entries.items())),
            }
            atomic_write_json(self.cache_file, payload)

    def collect_known_hashes(
        self,
        documents_dir: str | Path | None,
        *,
        database=None,
        should_cancel: Callable[[], bool] | None = None,
        hash_fn: Callable[..., str | None] | None = None,
        refresh_fs: bool = True,
    ) -> set[str]:
        """Return all known SHA-256 digests from SQLite requests + documents_dir cache."""
        known: set[str] = set()
        if database is not None:
            known.update(self._hashes_from_database(database))

        if documents_dir is None:
            return known
        docs_root = Path(documents_dir)
        if not docs_root.is_dir():
            return known

        compute_sha = hash_fn or stream_file_sha256
        with self._lock:
            self.load()
            if not refresh_fs:
                for entry in self._entries.values():
                    digest = str(entry.get("sha256") or "").strip().lower()
                    if digest:
                        known.add(digest)
                return known
            new_entries: dict[str, dict[str, Any]] = {}
            changed = False

            for dirpath, _dirnames, filenames in os.walk(docs_root, followlinks=False):
                if should_cancel is not None and should_cancel():
                    return known
                base = Path(dirpath)
                for fname in filenames:
                    if not fname.lower().endswith(".pdf"):
                        continue
                    fpath = base / fname
                    try:
                        if fpath.is_symlink() or not fpath.is_file():
                            continue
                        st = fpath.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size_bytes = int(st.st_size)
                    mtime_ns = int(st.st_mtime_ns)
                    if size_bytes <= 0:
                        continue
                    try:
                        rel_key = _norm_rel_key(fpath.relative_to(docs_root))
                    except ValueError:
                        rel_key = _norm_rel_key(fpath.name)

                    cached = self._entries.get(rel_key)
                    if (
                        cached is not None
                        and int(cached.get("size") or 0) == size_bytes
                        and int(cached.get("mtime_ns") or 0) == mtime_ns
                        and str(cached.get("sha256") or "")
                    ):
                        digest = str(cached["sha256"]).lower()
                        new_entries[rel_key] = cached
                        known.add(digest)
                        continue

                    if should_cancel is not None:
                        digest = compute_sha(fpath, should_cancel=should_cancel)
                    else:
                        digest = compute_sha(fpath)
                    if should_cancel is not None and should_cancel():
                        return known
                    if not digest:
                        continue
                    try:
                        after = fpath.stat(follow_symlinks=False)
                        if int(after.st_size) != size_bytes or int(after.st_mtime_ns) != mtime_ns:
                            continue
                    except OSError:
                        continue
                    digest = digest.strip().lower()
                    new_entries[rel_key] = {
                        "size": size_bytes,
                        "mtime_ns": mtime_ns,
                        "sha256": digest,
                    }
                    known.add(digest)
                    changed = True

            if set(new_entries) != set(self._entries):
                changed = True
            self._entries = new_entries
            if changed:
                try:
                    self.save()
                except OSError:
                    logger.warning("Не удалось сохранить %s", self.cache_file, exc_info=True)
        return known

    @staticmethod
    def _hashes_from_database(database) -> set[str]:
        found: set[str] = set()
        try:
            getter = getattr(database, "_get_connection", None)
            if callable(getter):
                with getter() as conn:
                    rows = conn.execute(
                        "SELECT DISTINCT LOWER(TRIM(source_sha256)) AS h "
                        "FROM requests WHERE TRIM(COALESCE(source_sha256, '')) != ''"
                    ).fetchall()
                    for row in rows:
                        val = str(row[0] or "").strip().lower()
                        if val:
                            found.add(val)
        except Exception:
            logger.debug("Не удалось загрузить хэши заявок из БД", exc_info=True)
        return found


class WatchFolderStateStore:
    """Atomic JSON journal and two-level cache for Watch Folder."""

    def __init__(self, state_file: str | Path) -> None:
        self.state_file = Path(state_file)
        self._lock = threading.RLock()
        self._watch_dir: str = ""
        self._baseline_completed: bool = False
        self._baseline_at: str = ""
        self._migrated_settings_ignored: bool = False
        self._files: dict[str, dict[str, Any]] = {}
        self._ignored_sha256: set[str] = set()
        self._imported_sha256: set[str] = set()
        self._loaded: bool = False
        self._revision: int = 0

    @property
    def state_revision(self) -> int:
        with self._lock:
            return self._revision

    def load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            data = _read_json_dict(self.state_file)
            if data:
                self._watch_dir = str(data.get("watch_dir") or "").strip()
                self._baseline_completed = bool(data.get("baseline_completed", False))
                self._baseline_at = str(data.get("baseline_at") or "").strip()
                self._migrated_settings_ignored = bool(
                    data.get("migrated_settings_ignored", False)
                )
                raw_files = data.get("files")
                files: dict[str, dict[str, Any]] = {}
                if isinstance(raw_files, dict):
                    for key, rec in raw_files.items():
                        if not isinstance(rec, dict):
                            continue
                        norm_key = _norm_rel_key(rec.get("rel_path") or key)
                        if not norm_key:
                            continue
                        status = str(rec.get("status") or STATUS_NEEDS_REVIEW).strip()
                        if status not in ALL_WATCH_STATUSES:
                            status = STATUS_NEEDS_REVIEW
                        files[norm_key] = {
                            "rel_path": norm_key,
                            "name": str(rec.get("name") or Path(norm_key).name),
                            "size": _safe_int(rec.get("size"), 0),
                            "mtime_ns": _safe_int(rec.get("mtime_ns"), 0),
                            "sha256": str(rec.get("sha256") or "").strip().lower(),
                            "status": status,
                            "category": str(rec.get("category") or "ambiguous"),
                            "updated_at": str(rec.get("updated_at") or ""),
                            "draft_cache_key": str(rec.get("draft_cache_key") or ""),
                            "draft_summary": (
                                dict(rec["draft_summary"])
                                if isinstance(rec.get("draft_summary"), dict)
                                else None
                            ),
                            "outgoing_meta": (
                                dict(rec["outgoing_meta"])
                                if isinstance(rec.get("outgoing_meta"), dict)
                                else None
                            ),
                            "error_message": str(rec.get("error_message") or ""),
                        }
                self._files = files
                self._ignored_sha256 = {
                    str(h or "").strip().lower()
                    for h in (data.get("ignored_sha256") or ())
                    if str(h or "").strip()
                }
                self._imported_sha256 = {
                    str(h or "").strip().lower()
                    for h in (data.get("imported_sha256") or ())
                    if str(h or "").strip()
                }
            self._loaded = True
            self._revision = max(1, self._revision)

    def save(self) -> None:
        with self._lock:
            self.load()
            self._revision += 1
            payload = {
                "format_version": STATE_FORMAT_VERSION,
                "watch_dir": self._watch_dir,
                "baseline_completed": self._baseline_completed,
                "baseline_at": self._baseline_at,
                "migrated_settings_ignored": self._migrated_settings_ignored,
                "files": dict(sorted(self._files.items())),
                "ignored_sha256": sorted(self._ignored_sha256),
                "imported_sha256": sorted(self._imported_sha256),
            }
            atomic_write_json(self.state_file, payload)

    @property
    def watch_dir(self) -> str:
        with self._lock:
            self.load()
            return self._watch_dir

    @property
    def baseline_completed(self) -> bool:
        with self._lock:
            self.load()
            return self._baseline_completed

    @property
    def ignored_hashes(self) -> set[str]:
        with self._lock:
            self.load()
            return set(self._ignored_sha256)

    @property
    def imported_hashes(self) -> set[str]:
        with self._lock:
            self.load()
            return set(self._imported_sha256)

    def set_watch_dir(self, folder_path: str | Path | None) -> bool:
        """Bind active watch_dir; resets files & baseline_completed if folder changed."""
        raw = str(folder_path or "").strip()
        with self._lock:
            self.load()
            old_key = _norm_dir_key(self._watch_dir)
            new_key = _norm_dir_key(raw)
            if old_key == new_key:
                if raw and self._watch_dir != raw:
                    self._watch_dir = raw
                    self.save()
                return False
            self._watch_dir = raw
            self._files.clear()
            self._baseline_completed = False
            self._baseline_at = ""
            self.save()
            return True

    def migrate_ignored_hashes(self, settings_hashes: Iterable[str] | None) -> int:
        """One-time migration of legacy settings.watch_folder_ignored_hashes into ignored_sha256."""
        with self._lock:
            self.load()
            if self._migrated_settings_ignored:
                return 0
            added = 0
            for raw in settings_hashes or ():
                digest = str(raw or "").strip().lower()
                if digest and digest not in self._ignored_sha256:
                    self._ignored_sha256.add(digest)
                    added += 1
            self._migrated_settings_ignored = True
            self.save()
            return added

    @staticmethod
    def _copy_record(rec: dict[str, Any]) -> dict[str, Any]:
        copied = dict(rec)
        if isinstance(copied.get("draft_summary"), dict):
            copied["draft_summary"] = dict(copied["draft_summary"])
        if isinstance(copied.get("outgoing_meta"), dict):
            copied["outgoing_meta"] = dict(copied["outgoing_meta"])
        return copied

    def all_records(self) -> list[dict[str, Any]]:
        with self._lock:
            self.load()
            return [self._copy_record(rec) for rec in self._files.values()]

    def records_by_status(self, *statuses: str) -> list[dict[str, Any]]:
        wanted = set(statuses)
        with self._lock:
            self.load()
            items = [
                self._copy_record(rec)
                for rec in self._files.values()
                if not wanted or rec.get("status") in wanted
            ]
        items.sort(key=lambda r: (-int(r.get("mtime_ns") or 0), str(r.get("name") or "").lower()))
        return items

    def get_record(self, rel_path: str | Path) -> dict[str, Any] | None:
        key = _norm_rel_key(rel_path)
        with self._lock:
            self.load()
            rec = self._files.get(key)
            return self._copy_record(rec) if rec is not None else None

    def counts(self) -> dict[str, int]:
        with self._lock:
            self.load()
            result = {status: 0 for status in ALL_WATCH_STATUSES}
            for rec in self._files.values():
                st = str(rec.get("status") or "")
                if st in result:
                    result[st] += 1
            return result

    def remove_record(self, rel_path: str | Path, *, persist: bool = True) -> bool:
        """Remove a single missing/invalid record without pruning other files."""
        key = _norm_rel_key(rel_path)
        if not key:
            return False
        with self._lock:
            self.load()
            if key not in self._files:
                return False
            self._files.pop(key, None)
            if persist:
                self.save()
            else:
                self._revision += 1
            return True

    def sync_entries(
        self,
        entries: Iterable[Any],
        *,
        known_imported_hashes: Iterable[str] | None = None,
        outgoing_prefixes: Iterable[str] | None = None,
        incoming_markers: Iterable[str] | None = None,
        ambiguous_policy: str = "incoming",
        should_cancel: Callable[[], bool] | None = None,
        hash_fn: Callable[..., str | None] | None = None,
        persist: bool = True,
        allow_prune: bool = True,
    ) -> dict[str, Any]:
        """Two-level sync: (1) rel_path+size+mtime_ns cache, (2) lock-free streaming 64 KB SHA-256."""
        known_set = {
            str(h or "").strip().lower()
            for h in (known_imported_hashes or ())
            if str(h or "").strip()
        }
        out_rules = normalize_rule_list(outgoing_prefixes, DEFAULT_OUTGOING_PREFIXES)
        in_rules = normalize_rule_list(incoming_markers, DEFAULT_INCOMING_MARKERS)
        policy = str(ambiguous_policy or "incoming").strip().lower()
        if policy not in {"manual", "ignore", "incoming"}:
            policy = "incoming"
        compute_sha = hash_fn or stream_file_sha256

        entry_list = list(entries)
        present_keys: set[str] = set()
        hashed_count = 0
        level1_hits = 0
        need_hash: list[tuple[str, Path, str, int, int]] = []
        level1_matches: list[tuple[str, str, int, int]] = []

        # Phase 1: snapshot metadata under RLock without mutating state before Phase 2 completes.
        with self._lock:
            self.load()
            watch_dir_snap = self._watch_dir
            watch_dir_key = _norm_dir_key(watch_dir_snap)

            for entry in entry_list:
                if should_cancel is not None and should_cancel():
                    return {"cancelled": True, "hashed": 0, "level1_hits": level1_hits, "changed": False}

                entry_path = Path(getattr(entry, "path", entry))
                entry_name = str(getattr(entry, "name", entry_path.name))
                size_bytes = int(getattr(entry, "size_bytes", 0))
                mtime_ns = int(getattr(entry, "mtime_ns", 0))
                rel_key = _norm_rel_key(entry_name)
                if watch_dir_snap:
                    try:
                        rel_key = _norm_rel_key(entry_path.relative_to(Path(watch_dir_snap)))
                    except ValueError:
                        rel_key = _norm_rel_key(entry_name)
                if not rel_key:
                    continue

                present_keys.add(rel_key)
                existing = self._files.get(rel_key)

                # Level 1: exact metadata hit -> zero disk I/O
                if (
                    existing is not None
                    and int(existing.get("size") or 0) == size_bytes
                    and int(existing.get("mtime_ns") or 0) == mtime_ns
                    and str(existing.get("sha256") or "")
                ):
                    level1_hits += 1
                    digest = str(existing["sha256"]).lower()
                    level1_matches.append((rel_key, digest, size_bytes, mtime_ns))
                    continue

                need_hash.append((rel_key, entry_path, entry_name, size_bytes, mtime_ns))

        # Phase 2: compute 64 KB streaming SHA-256 outside RLock so UI actions never stall.
        computed: list[tuple[str, str, int, int, str, Any]] = []
        for rel_key, entry_path, entry_name, size_bytes, mtime_ns in need_hash:
            if should_cancel is not None and should_cancel():
                return {"cancelled": True, "hashed": hashed_count, "level1_hits": level1_hits, "changed": False}
            try:
                if should_cancel is not None:
                    digest = compute_sha(entry_path, should_cancel=should_cancel)
                else:
                    digest = compute_sha(entry_path)
            except TypeError:
                digest = compute_sha(entry_path)
            if should_cancel is not None and should_cancel():
                return {"cancelled": True, "hashed": hashed_count, "level1_hits": level1_hits, "changed": False}
            if not digest:
                continue
            hashed_count += 1

            try:
                after = entry_path.stat(follow_symlinks=False)
                if int(after.st_size) != size_bytes or int(after.st_mtime_ns) != mtime_ns:
                    continue
            except OSError:
                continue

            digest = digest.strip().lower()
            classification = classify_watch_filename(
                entry_name,
                outgoing_prefixes=out_rules,
                incoming_markers=in_rules,
            )
            computed.append((rel_key, entry_name, size_bytes, mtime_ns, digest, classification))

        # Phase 3: merge under RLock while respecting any concurrent user status updates.
        with self._lock:
            self.load()
            if _norm_dir_key(self._watch_dir) != watch_dir_key:
                return {"cancelled": True, "hashed": hashed_count, "level1_hits": level1_hits, "changed": False}

            changed = False
            known_all = known_set | self._imported_sha256
            now = _now_iso()

            for rel_key, digest, size_bytes, mtime_ns in level1_matches:
                existing = self._files.get(rel_key)
                if (
                    existing is None
                    or int(existing.get("size") or 0) != size_bytes
                    or int(existing.get("mtime_ns") or 0) != mtime_ns
                ):
                    continue
                if digest in known_all and existing.get("status") != STATUS_IMPORTED:
                    existing["status"] = STATUS_IMPORTED
                    existing["draft_cache_key"] = ""
                    existing["draft_summary"] = None
                    existing["updated_at"] = now
                    self._imported_sha256.add(digest)
                    changed = True
                elif digest in self._ignored_sha256 and existing.get("status") != STATUS_IGNORED:
                    existing["status"] = STATUS_IGNORED
                    existing["draft_cache_key"] = ""
                    existing["draft_summary"] = None
                    existing["updated_at"] = now
                    changed = True
                elif policy == "incoming" and existing.get("status") == STATUS_NEEDS_REVIEW:
                    existing["status"] = STATUS_QUEUED
                    existing["updated_at"] = now
                    changed = True

            for rel_key, entry_name, size_bytes, mtime_ns, digest, classification in computed:
                outgoing_meta = (
                    classification.outgoing_meta.to_dict()
                    if classification.outgoing_meta is not None
                    else None
                )
                concurrent = self._files.get(rel_key)
                if (
                    concurrent is not None
                    and int(concurrent.get("size") or 0) == size_bytes
                    and int(concurrent.get("mtime_ns") or 0) == mtime_ns
                    and concurrent.get("status") in {STATUS_IGNORED, STATUS_IMPORTED, STATUS_DRAFT_READY, STATUS_ERROR}
                ):
                    if concurrent.get("status") == STATUS_IGNORED and digest:
                        self._ignored_sha256.add(digest)
                    elif concurrent.get("status") == STATUS_IMPORTED and digest:
                        self._imported_sha256.add(digest)
                    continue

                if digest in known_all:
                    new_status = STATUS_IMPORTED
                    self._imported_sha256.add(digest)
                elif digest in self._ignored_sha256:
                    new_status = STATUS_IGNORED
                elif classification.category == "outgoing":
                    new_status = STATUS_OUTGOING
                elif classification.category == "incoming":
                    new_status = STATUS_QUEUED
                else:
                    if policy == "incoming":
                        new_status = STATUS_QUEUED
                    elif policy == "ignore":
                        new_status = STATUS_IGNORED
                    else:
                        new_status = STATUS_NEEDS_REVIEW

                self._files[rel_key] = {
                    "rel_path": rel_key,
                    "name": entry_name,
                    "size": size_bytes,
                    "mtime_ns": mtime_ns,
                    "sha256": digest,
                    "status": new_status,
                    "category": classification.category,
                    "updated_at": now,
                    "draft_cache_key": "",
                    "draft_summary": None,
                    "outgoing_meta": outgoing_meta,
                    "error_message": "",
                }
                changed = True

            # Prune files that disappeared from disk (prevents ghost items in UI)
            if allow_prune:
                for stale_key in list(self._files):
                    if stale_key not in present_keys:
                        self._files.pop(stale_key, None)
                        changed = True

            if changed and persist:
                self.save()

        return {
            "cancelled": False,
            "hashed": hashed_count,
            "level1_hits": level1_hits,
            "changed": changed,
        }

    def apply_baseline_decision(
        self,
        mode: str,
        *,
        ambiguous_policy: str = "incoming",
    ) -> dict[str, int]:
        """Finalize initial folder connection: 'ignore_existing'/'baseline_only' or 'queue_incoming'/'queue_missing'."""
        action = str(mode or "").strip().lower()
        policy = str(ambiguous_policy or "incoming").strip().lower()
        if policy not in {"manual", "ignore", "incoming"}:
            policy = "incoming"
        summary = {"ignored": 0, "queued": 0, "outgoing": 0, "needs_review": 0, "imported": 0}
        with self._lock:
            self.load()
            now = _now_iso()
            for rec in self._files.values():
                status = rec.get("status")
                digest = str(rec.get("sha256") or "").strip().lower()
                if status == STATUS_IMPORTED:
                    summary["imported"] += 1
                    continue
                if rec.get("category") == "outgoing" or status == STATUS_OUTGOING:
                    rec["status"] = STATUS_OUTGOING
                    rec["updated_at"] = now
                    summary["outgoing"] += 1
                    continue

                if action in {"ignore_existing", "baseline_only"}:
                    rec["status"] = STATUS_IGNORED
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                    rec["updated_at"] = now
                    if digest:
                        self._ignored_sha256.add(digest)
                    summary["ignored"] += 1
                else:
                    if rec.get("category") == "incoming":
                        rec["status"] = STATUS_QUEUED
                        summary["queued"] += 1
                    elif policy == "incoming":
                        rec["status"] = STATUS_QUEUED
                        summary["queued"] += 1
                    elif policy == "ignore":
                        rec["status"] = STATUS_IGNORED
                        summary["ignored"] += 1
                    else:
                        rec["status"] = STATUS_NEEDS_REVIEW
                        summary["needs_review"] += 1
                    rec["updated_at"] = now

            self._baseline_completed = True
            self._baseline_at = now
            self.save()
        return summary

    def next_queued(self) -> dict[str, Any] | None:
        queued = self.records_by_status(STATUS_QUEUED)
        return queued[0] if queued else None

    def mark_draft_ready(
        self,
        rel_path: str | Path,
        *,
        sha256: str,
        size: int,
        mtime_ns: int,
        cache_key: str,
        summary: dict[str, Any] | None = None,
    ) -> bool:
        key = _norm_rel_key(rel_path)
        if not key:
            return False
        with self._lock:
            self.load()
            rec = self._files.get(key)
            if rec is None or rec.get("status") != STATUS_QUEUED:
                return False
            if int(rec.get("size") or 0) != int(size) or int(rec.get("mtime_ns") or 0) != int(mtime_ns):
                return False
            rec["status"] = STATUS_DRAFT_READY
            rec["sha256"] = str(sha256 or rec.get("sha256") or "").strip().lower()
            rec["draft_cache_key"] = str(cache_key or rec["sha256"])
            rec["draft_summary"] = dict(summary or {})
            rec["error_message"] = ""
            rec["updated_at"] = _now_iso()
            self.save()
            return True

    def mark_error(
        self,
        rel_path: str | Path,
        message: str,
        *,
        size: int | None = None,
        mtime_ns: int | None = None,
    ) -> bool:
        key = _norm_rel_key(rel_path)
        if not key:
            return False
        with self._lock:
            self.load()
            rec = self._files.get(key)
            if rec is None or rec.get("status") != STATUS_QUEUED:
                return False
            if size is not None and int(rec.get("size") or 0) != int(size):
                return False
            if mtime_ns is not None and int(rec.get("mtime_ns") or 0) != int(mtime_ns):
                return False
            rec["status"] = STATUS_ERROR
            rec["error_message"] = str(message or "Не удалось прочитать PDF")
            rec["draft_cache_key"] = ""
            rec["draft_summary"] = None
            rec["updated_at"] = _now_iso()
            self.save()
            return True

    def mark_ignored(self, rel_path: str | Path | None = None, *, sha256: str = "") -> bool:
        with self._lock:
            self.load()
            digest = str(sha256 or "").strip().lower()
            changed = False
            if rel_path is not None:
                key = _norm_rel_key(rel_path)
                rec = self._files.get(key)
                if rec is not None:
                    if not digest:
                        digest = str(rec.get("sha256") or "").strip().lower()
                    rec["status"] = STATUS_IGNORED
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                    rec["updated_at"] = _now_iso()
                    changed = True
            if digest:
                if digest not in self._ignored_sha256:
                    self._ignored_sha256.add(digest)
                    changed = True
                for rec in self._files.values():
                    if str(rec.get("sha256") or "").lower() == digest and rec.get("status") != STATUS_IGNORED:
                        rec["status"] = STATUS_IGNORED
                        rec["draft_cache_key"] = ""
                        rec["draft_summary"] = None
                        rec["updated_at"] = _now_iso()
                        changed = True
            if changed:
                self.save()
            return changed

    def mark_imported(self, rel_path: str | Path | None = None, *, sha256: str = "") -> bool:
        with self._lock:
            self.load()
            digest = str(sha256 or "").strip().lower()
            changed = False
            if rel_path is not None:
                key = _norm_rel_key(rel_path)
                rec = self._files.get(key)
                if rec is not None:
                    if not digest:
                        digest = str(rec.get("sha256") or "").strip().lower()
                    rec["status"] = STATUS_IMPORTED
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                    rec["updated_at"] = _now_iso()
                    changed = True
            if digest:
                if digest not in self._imported_sha256:
                    self._imported_sha256.add(digest)
                    changed = True
                self._ignored_sha256.discard(digest)
                for rec in self._files.values():
                    if str(rec.get("sha256") or "").lower() == digest and rec.get("status") != STATUS_IMPORTED:
                        rec["status"] = STATUS_IMPORTED
                        rec["draft_cache_key"] = ""
                        rec["draft_summary"] = None
                        rec["updated_at"] = _now_iso()
                        changed = True
            if changed:
                self.save()
            return changed

    def unignore(
        self,
        rel_path: str | Path,
        *,
        target_status: str = STATUS_NEEDS_REVIEW,
    ) -> bool:
        if target_status not in (STATUS_NEEDS_REVIEW, STATUS_QUEUED, STATUS_OUTGOING):
            target_status = STATUS_NEEDS_REVIEW
        key = _norm_rel_key(rel_path)
        with self._lock:
            self.load()
            rec = self._files.get(key)
            if rec is None:
                return False
            digest = str(rec.get("sha256") or "").strip().lower()
            if digest:
                self._ignored_sha256.discard(digest)
            rec["status"] = target_status
            rec["error_message"] = ""
            rec["updated_at"] = _now_iso()
            self.save()
            return True

    def reset_ignored(self) -> int:
        with self._lock:
            self.load()
            had_hashes = bool(self._ignored_sha256)
            count = len(self._ignored_sha256)
            self._ignored_sha256.clear()
            records_changed = False
            for rec in self._files.values():
                if rec.get("status") == STATUS_IGNORED:
                    cat = rec.get("category")
                    rec["status"] = STATUS_QUEUED if cat == "incoming" else (
                        STATUS_OUTGOING if cat == "outgoing" else STATUS_NEEDS_REVIEW
                    )
                    rec["updated_at"] = _now_iso()
                    count = max(count, 1)
                    records_changed = True
            if had_hashes or records_changed:
                self.save()
            return count

    def set_file_status(self, rel_path: str | Path, status: str) -> bool:
        if status not in ALL_WATCH_STATUSES:
            raise ValueError(f"Unsupported watch folder status: {status}")
        key = _norm_rel_key(rel_path)
        with self._lock:
            self.load()
            rec = self._files.get(key)
            if rec is None:
                return False
            if rec.get("status") == status:
                return True
            rec["status"] = status
            if status == STATUS_IGNORED and rec.get("sha256"):
                self._ignored_sha256.add(str(rec["sha256"]).strip().lower())
            if status != STATUS_DRAFT_READY:
                rec["draft_cache_key"] = ""
                rec["draft_summary"] = None
            if status != STATUS_ERROR:
                rec["error_message"] = ""
            rec["updated_at"] = _now_iso()
            self.save()
            return True

    def mark_ignored_many(self, rel_paths: Iterable[str | Path]) -> int:
        """Ignore multiple files with a single atomic JSON save."""
        keys = [k for k in (_norm_rel_key(p) for p in (rel_paths or ())) if k]
        if not keys:
            return 0
        with self._lock:
            self.load()
            now = _now_iso()
            count = 0
            digests: set[str] = set()
            for key in keys:
                rec = self._files.get(key)
                if rec is None:
                    continue
                digest = str(rec.get("sha256") or "").strip().lower()
                if digest:
                    digests.add(digest)
                    self._ignored_sha256.add(digest)
                if rec.get("status") != STATUS_IGNORED:
                    rec["status"] = STATUS_IGNORED
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                    rec["updated_at"] = now
                    count += 1
            if digests:
                for rec in self._files.values():
                    if str(rec.get("sha256") or "").lower() in digests and rec.get("status") != STATUS_IGNORED:
                        rec["status"] = STATUS_IGNORED
                        rec["draft_cache_key"] = ""
                        rec["draft_summary"] = None
                        rec["updated_at"] = now
                        count += 1
            if count:
                self.save()
            return count

    def unignore_many(self, rel_paths: Iterable[str | Path], *, ambiguous_policy: str = "incoming") -> int:
        """Restore multiple ignored files into active workflow with a single atomic save."""
        keys = [k for k in (_norm_rel_key(p) for p in (rel_paths or ())) if k]
        if not keys:
            return 0
        policy = str(ambiguous_policy or "incoming").strip().lower()
        with self._lock:
            self.load()
            now = _now_iso()
            count = 0
            for key in keys:
                rec = self._files.get(key)
                if rec is None:
                    continue
                digest = str(rec.get("sha256") or "").strip().lower()
                if digest:
                    self._ignored_sha256.discard(digest)
                cat = rec.get("category")
                if cat == "outgoing":
                    target = STATUS_OUTGOING
                elif cat == "incoming" or policy != "manual":
                    target = STATUS_QUEUED
                else:
                    target = STATUS_NEEDS_REVIEW
                rec["status"] = target
                rec["error_message"] = ""
                rec["updated_at"] = now
                count += 1
            if count:
                self.save()
            return count

    def set_files_status_many(self, rel_paths: Iterable[str | Path], status: str) -> int:
        """Update status for multiple entries in a single atomic JSON save."""
        if status not in ALL_WATCH_STATUSES:
            raise ValueError(f"Unsupported watch folder status: {status}")
        keys = [k for k in (_norm_rel_key(p) for p in (rel_paths or ())) if k]
        if not keys:
            return 0
        with self._lock:
            self.load()
            now = _now_iso()
            count = 0
            for key in keys:
                rec = self._files.get(key)
                if rec is None:
                    continue
                if rec.get("status") == status:
                    count += 1
                    continue
                rec["status"] = status
                if status == STATUS_IGNORED and rec.get("sha256"):
                    self._ignored_sha256.add(str(rec["sha256"]).strip().lower())
                if status != STATUS_DRAFT_READY:
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                if status != STATUS_ERROR:
                    rec["error_message"] = ""
                rec["updated_at"] = now
                count += 1
            if count:
                self.save()
            return count

    def retry_error_files(self, rel_paths: Iterable[str | Path]) -> int:
        """Reset selected error entries back to queued and clear error_message."""
        with self._lock:
            self.load()
            count = 0
            now = _now_iso()
            for rel_path in rel_paths or ():
                key = _norm_rel_key(rel_path)
                if not key:
                    continue
                rec = self._files.get(key)
                if rec is None or rec.get("status") != STATUS_ERROR:
                    continue
                rec["status"] = STATUS_QUEUED
                rec["error_message"] = ""
                rec["draft_cache_key"] = ""
                rec["draft_summary"] = None
                rec["updated_at"] = now
                count += 1
            if count:
                self.save()
            return count

    def reclassify_unprocessed(
        self,
        *,
        outgoing_prefixes: Iterable[str] | None = None,
        incoming_markers: Iterable[str] | None = None,
        ambiguous_policy: str = "incoming",
    ) -> int:
        """Re-apply filename rules to unprocessed entries without touching imported/ignored/drafts."""
        out_rules = normalize_rule_list(outgoing_prefixes, DEFAULT_OUTGOING_PREFIXES)
        in_rules = normalize_rule_list(incoming_markers, DEFAULT_INCOMING_MARKERS)
        policy = str(ambiguous_policy or "incoming").strip().lower()
        if policy not in {"manual", "ignore", "incoming"}:
            policy = "incoming"
        reclassifiable = {STATUS_NEEDS_REVIEW, STATUS_OUTGOING, STATUS_QUEUED}
        updated = 0
        with self._lock:
            self.load()
            now = _now_iso()
            for rec in self._files.values():
                old_status = rec.get("status")
                if old_status not in reclassifiable:
                    continue
                classification = classify_watch_filename(
                    str(rec.get("name") or ""),
                    outgoing_prefixes=out_rules,
                    incoming_markers=in_rules,
                )
                outgoing_meta = (
                    classification.outgoing_meta.to_dict()
                    if classification.outgoing_meta is not None
                    else None
                )
                if classification.category == "outgoing":
                    new_status = STATUS_OUTGOING
                elif classification.category == "incoming":
                    new_status = STATUS_QUEUED
                else:
                    if policy == "incoming":
                        new_status = STATUS_QUEUED
                    elif policy == "ignore":
                        new_status = STATUS_IGNORED
                    else:
                        new_status = STATUS_NEEDS_REVIEW

                if (
                    rec.get("category") != classification.category
                    or old_status != new_status
                    or rec.get("outgoing_meta") != outgoing_meta
                ):
                    rec["category"] = classification.category
                    rec["status"] = new_status
                    rec["outgoing_meta"] = outgoing_meta
                    rec["updated_at"] = now
                    updated += 1
            if updated:
                self.save()
        return updated

    def migrate_needs_review_to_queued(self) -> int:
        """Promote leftover 'needs_review' entries from old state into 'queued' when incoming policy is active."""
        updated = 0
        with self._lock:
            self.load()
            now = _now_iso()
            for rec in self._files.values():
                if rec.get("status") == STATUS_NEEDS_REVIEW:
                    rec["status"] = STATUS_QUEUED
                    rec["updated_at"] = now
                    updated += 1
            if updated:
                self.save()
        return updated

    def ignore_all_pending(self) -> int:
        """Move all currently pending/draft/ambiguous/error files into ignored."""
        target_statuses = {STATUS_DRAFT_READY, STATUS_QUEUED, STATUS_NEEDS_REVIEW, STATUS_ERROR}
        count = 0
        with self._lock:
            self.load()
            now = _now_iso()
            for rec in self._files.values():
                if rec.get("status") in target_statuses:
                    rec["status"] = STATUS_IGNORED
                    rec["draft_cache_key"] = ""
                    rec["draft_summary"] = None
                    rec["updated_at"] = now
                    digest = str(rec.get("sha256") or "").strip().lower()
                    if digest:
                        self._ignored_sha256.add(digest)
                    count += 1
            if count:
                self.save()
            return count

    def validate_draft_ready(
        self,
        rel_path: str | Path,
        watch_root: str | Path,
        *,
        hash_fn: Callable[..., str | None] | None = None,
    ) -> tuple[bool, Path | None, str]:
        """Re-verify file existence and stat/SHA-256 before opening a saved draft."""
        key = _norm_rel_key(rel_path)
        if not key:
            return False, None, "Недопустимый путь файла в папке наблюдения."
        root = Path(watch_root)
        with self._lock:
            self.load()
            rec = self._files.get(key)
            if rec is None or rec.get("status") != STATUS_DRAFT_READY:
                return False, None, "Черновик не найден или уже обработан."

            candidate = root / key
            try:
                resolved_root = root.resolve(strict=False)
                resolved_candidate = candidate.resolve(strict=False)
                in_root = resolved_candidate.is_relative_to(resolved_root)
            except OSError:
                in_root = False
            try:
                if (
                    not in_root
                    or not candidate.exists()
                    or candidate.is_symlink()
                    or not candidate.is_file()
                    or candidate.suffix.lower() != ".pdf"
                ):
                    self._files.pop(key, None)
                    self.save()
                    return False, None, "Файл больше не существует в папке наблюдения."
                st = candidate.stat(follow_symlinks=False)
                cur_size = int(st.st_size)
                cur_mtime = int(st.st_mtime_ns)
            except OSError as exc:
                return False, None, f"Не удалось прочитать файл: {exc}"

            if cur_size <= 0:
                rec["status"] = STATUS_ERROR
                rec["error_message"] = "Файл пустой (0 байт)."
                rec["draft_cache_key"] = ""
                rec["draft_summary"] = None
                rec["updated_at"] = _now_iso()
                self.save()
                return False, None, "Файл пустой (0 байт)."

            if cur_size == int(rec.get("size") or 0) and cur_mtime == int(rec.get("mtime_ns") or 0):
                return True, candidate, ""

            compute_sha = hash_fn or stream_file_sha256
            cur_sha = compute_sha(candidate)
            if cur_sha and cur_sha == str(rec.get("sha256") or "").lower():
                rec["size"] = cur_size
                rec["mtime_ns"] = cur_mtime
                rec["updated_at"] = _now_iso()
                self.save()
                return True, candidate, ""

            # Underlying file was replaced/modified: discard stale OCR draft and re-queue!
            rec["size"] = cur_size
            rec["mtime_ns"] = cur_mtime
            rec["sha256"] = str(cur_sha or "").lower()
            rec["status"] = STATUS_QUEUED
            rec["draft_cache_key"] = ""
            rec["draft_summary"] = None
            rec["updated_at"] = _now_iso()
            self.save()
            return False, None, "Файл изменился после распознавания и повторно поставлен в очередь."
