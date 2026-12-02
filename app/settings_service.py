from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
from pathlib import Path
import tempfile

from app.portable_paths import (
    RUNTIME_TOKEN,
    absolute_without_resolving,
    decode_runtime_path,
    encode_runtime_path,
)
from app.resource_profile import normalize_performance_mode
from app.watch_folder_classifier import (
    DEFAULT_INCOMING_MARKERS,
    DEFAULT_OUTGOING_PREFIXES,
    normalize_rule_list,
)

logger = logging.getLogger(__name__)
VALID_PAGES = {"registry", "documents", "notes", "history", "settings", "shahmatka"}
VALID_AMBIGUOUS_POLICIES = {"manual", "ignore", "incoming"}


@dataclass(slots=True)
class AppSettings:
    documents_dir: str
    confirm_delete: bool = True
    last_page: str = "registry"
    performance_mode: str = "auto"
    update_source_dir: str = ""
    watch_folder_path: str = ""
    watch_folder_ignored_hashes: list[str] = field(default_factory=list)
    watch_folder_outgoing_prefixes: list[str] = field(
        default_factory=lambda: list(DEFAULT_OUTGOING_PREFIXES)
    )
    watch_folder_incoming_markers: list[str] = field(
        default_factory=lambda: list(DEFAULT_INCOMING_MARKERS)
    )
    watch_folder_ambiguous_policy: str = "incoming"
    watch_folder_poll_interval_sec: int = 4
    watch_folder_paused: bool = False


class SettingsService:
    """Loads and atomically saves application settings.

    Paths inside the application runtime root are serialized as ``@runtime/...``
    instead of an absolute ``C:\\...`` path.  Therefore moving the whole app
    folder to another Desktop/disk/computer does not invalidate settings.json.
    """

    def __init__(
        self,
        settings_file: str | Path,
        default_documents_dir: str | Path,
        runtime_root: str | Path | None = None,
    ):
        self.settings_file = Path(settings_file)
        # Do not use Path.resolve() for user/runtime paths here. On Windows it may
        # expand an 8.3 component (for example C:\\Users\\ABCDEF~1) into the long
        # Unicode profile name. Both paths point to the same location, but changing
        # their spelling breaks deterministic portable settings and path equality.
        self.default_documents_dir = self._absolute_path(default_documents_dir)
        self.runtime_root = (
            self._absolute_path(runtime_root)
            if runtime_root is not None
            else self.default_documents_dir.parent.parent
        )

    @staticmethod
    def _absolute_path(value: str | Path) -> Path:
        """Return an absolute path without resolving aliases/symlinks/8.3 names."""
        return absolute_without_resolving(value)

    def defaults(self) -> AppSettings:
        return AppSettings(documents_dir=str(self.default_documents_dir))

    def _decode_path(self, raw_value: object) -> Path:
        decoded = decode_runtime_path(raw_value, self.runtime_root)
        return decoded if decoded is not None else self.default_documents_dir

    def _encode_path(self, value: str | Path) -> str:
        return encode_runtime_path(value, self.runtime_root)

    def _repair_legacy_documents_path(self, path: Path) -> Path:
        if path.exists():
            return path
        # A missing absolute folder usually means the app/database was moved to
        # another PC or disk.  Do not recreate a stale C:\old-machine\... path;
        # continue with the current portable documents folder instead.
        return self.default_documents_dir

    def load(self) -> AppSettings:
        defaults = self.defaults()
        if not self.settings_file.exists():
            self.save(defaults)
            return defaults

        try:
            with self.settings_file.open("r", encoding="utf-8-sig") as file:
                raw = json.load(file)
        except (OSError, json.JSONDecodeError) as error:
            logger.warning("Не удалось прочитать настройки, используются значения по умолчанию: %s", error)
            return defaults

        if not isinstance(raw, dict):
            logger.warning("Некорректный формат settings.json, используются значения по умолчанию")
            return defaults

        decoded_documents_path = self._decode_path(raw.get("documents_dir"))
        documents_path = self._repair_legacy_documents_path(decoded_documents_path)
        confirm_delete = bool(raw.get("confirm_delete", defaults.confirm_delete))
        last_page = str(raw.get("last_page") or defaults.last_page)
        if last_page not in VALID_PAGES:
            last_page = defaults.last_page
        performance_mode = normalize_performance_mode(raw.get("performance_mode"))
        update_source_dir = str(raw.get("update_source_dir") or "").strip()
        raw_watch = str(raw.get("watch_folder_path") or "").strip()
        decoded_watch = decode_runtime_path(raw_watch, self.runtime_root) if raw_watch else None
        watch_folder_path = str(decoded_watch) if decoded_watch is not None else ""
        watch_folder_ignored_hashes = self._normalize_hash_list(
            raw.get("watch_folder_ignored_hashes")
        )
        watch_folder_outgoing_prefixes = normalize_rule_list(
            raw.get("watch_folder_outgoing_prefixes") if isinstance(raw.get("watch_folder_outgoing_prefixes"), list) else None,
            DEFAULT_OUTGOING_PREFIXES,
        )
        watch_folder_incoming_markers = normalize_rule_list(
            raw.get("watch_folder_incoming_markers") if isinstance(raw.get("watch_folder_incoming_markers"), list) else None,
            DEFAULT_INCOMING_MARKERS,
        )
        ambiguous_policy = str(raw.get("watch_folder_ambiguous_policy") or "incoming").strip().lower()
        if ambiguous_policy not in VALID_AMBIGUOUS_POLICIES:
            ambiguous_policy = "incoming"
        try:
            poll_interval = max(1, min(60, int(raw.get("watch_folder_poll_interval_sec") or 4)))
        except (TypeError, ValueError):
            poll_interval = 4
        watch_paused = bool(raw.get("watch_folder_paused", False))
        settings = AppSettings(
            documents_dir=str(documents_path),
            confirm_delete=confirm_delete,
            last_page=last_page,
            performance_mode=performance_mode,
            update_source_dir=update_source_dir,
            watch_folder_path=watch_folder_path,
            watch_folder_ignored_hashes=watch_folder_ignored_hashes,
            watch_folder_outgoing_prefixes=watch_folder_outgoing_prefixes,
            watch_folder_incoming_markers=watch_folder_incoming_markers,
            watch_folder_ambiguous_policy=ambiguous_policy,
            watch_folder_poll_interval_sec=poll_interval,
            watch_folder_paused=watch_paused,
        )

        # Rewrite legacy absolute default paths into their portable form once,
        # only when the configured path itself actually exists (do not clobber
        # a temporarily disconnected network/USB custom documents_dir).
        if (
            decoded_documents_path == documents_path
            and documents_path.exists()
            and str(raw.get("documents_dir") or "") != self._encode_path(documents_path)
        ):
            try:
                self.save(settings)
            except OSError:
                logger.warning("Не удалось обновить переносимый путь documents_dir")
        return settings

    @staticmethod
    def _normalize_hash_list(raw_value: object) -> list[str]:
        if not isinstance(raw_value, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for item in raw_value:
            digest = str(item or "").strip().lower()
            if not digest or digest in seen:
                continue
            seen.add(digest)
            result.append(digest)
        return result

    def save(self, settings: AppSettings) -> None:
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(settings)
        payload["documents_dir"] = self._encode_path(payload.get("documents_dir") or self.default_documents_dir)
        payload["performance_mode"] = normalize_performance_mode(payload.get("performance_mode"))
        payload["update_source_dir"] = str(payload.get("update_source_dir") or "").strip()
        watch_val = str(payload.get("watch_folder_path") or "").strip()
        payload["watch_folder_path"] = self._encode_path(watch_val) if watch_val else ""
        payload["watch_folder_ignored_hashes"] = self._normalize_hash_list(
            payload.get("watch_folder_ignored_hashes")
        )
        raw_out = payload.get("watch_folder_outgoing_prefixes")
        payload["watch_folder_outgoing_prefixes"] = normalize_rule_list(
            raw_out if isinstance(raw_out, list) else None,
            DEFAULT_OUTGOING_PREFIXES,
        )
        raw_in = payload.get("watch_folder_incoming_markers")
        payload["watch_folder_incoming_markers"] = normalize_rule_list(
            raw_in if isinstance(raw_in, list) else None,
            DEFAULT_INCOMING_MARKERS,
        )
        policy = str(payload.get("watch_folder_ambiguous_policy") or "incoming").strip().lower()
        payload["watch_folder_ambiguous_policy"] = (
            policy if policy in VALID_AMBIGUOUS_POLICIES else "incoming"
        )
        try:
            payload["watch_folder_poll_interval_sec"] = max(
                1, min(60, int(payload.get("watch_folder_poll_interval_sec") or 4))
            )
        except (TypeError, ValueError):
            payload["watch_folder_poll_interval_sec"] = 4
        payload["watch_folder_paused"] = bool(payload.get("watch_folder_paused", False))

        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                dir=self.settings_file.parent,
                prefix=f".{self.settings_file.name}.",
                suffix=".tmp",
            ) as temp_file:
                json.dump(payload, temp_file, ensure_ascii=False, indent=4)
                temp_file.flush()
                temp_path = Path(temp_file.name)
            temp_path.replace(self.settings_file)
        except OSError:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
