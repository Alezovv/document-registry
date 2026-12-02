from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile

from app import __version__ as UPDATER_VERSION
from app.archive_safety import (
    MAX_ARCHIVE_FILES,
    MAX_ARCHIVE_SINGLE_FILE_BYTES,
    MAX_ARCHIVE_TOTAL_BYTES,
    validate_archive_member_paths,
)
from app.db_migrations import CURRENT_SCHEMA_VERSION, capture_invariants, downgrade_database
from app.text_encoding import loads_json_with_fallback
from app.updater_status import UpdaterDisplay, UpdaterStatusReporter

FORMAT_VERSION = 1
MAIN_EXE = "DocumentRegistry.exe"
INTERNAL_DIR = "_internal"
VERSION_FILE = "version.json"
UPDATER_DIR = "updater"
UPDATER_FILE = "DocumentRegistryUpdater.exe"
REPAIR_CMD_FILE = "Восстановить_программу.cmd"
ROLLBACK_MANIFEST_FILE = "rollback_manifest.json"
DATABASE_RELATIVE = Path("data") / "requests.db"
DEFAULT_DOCUMENTS_RELATIVE = Path("data") / "documents"
_VERSION_RE = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?\s*$")
_AV_BLOCK_MESSAGE = (
    "Антивирус Windows заблокировал запуск или замену файла программы. "
    "Данные сохранены, прежняя версия будет восстановлена. "
    "Проверьте «Журнал защиты Windows» или добавьте папку программы в исключения."
)

logger = logging.getLogger("DocumentRegistryUpdater")


class InstallError(RuntimeError):
    pass


def _is_av_block_error(error: BaseException) -> bool:
    return getattr(error, "winerror", None) in (225, 5)


def _to_extended_path(path: Path | str) -> str:
    """Return a Windows extended-length path (\\\\?\\...) to bypass MAX_PATH (260 chars)."""
    if not path:
        return ""
    path_str = str(path).replace("/", "\\")
    if sys.platform == "win32" and not path_str.startswith("\\\\?\\"):
        path_str = os.path.abspath(path_str)
        if path_str.startswith("\\\\"):
            return "\\\\?\\UNC\\" + path_str[2:]
        return "\\\\?\\" + path_str
    return path_str


def _parse_version_tuple(value: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(str(value or ""))
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _is_rollback_transition(current_version: str, target_version: str) -> bool:
    cur = _parse_version_tuple(current_version)
    tgt = _parse_version_tuple(target_version)
    if cur is None or tgt is None:
        return False
    return tgt < cur


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(_to_extended_path(path), "rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def safe_extract(archive_path: Path, destination: Path) -> None:
    with zipfile.ZipFile(_to_extended_path(archive_path), "r") as archive:
        members = archive.infolist()
        if len(members) > MAX_ARCHIVE_FILES:
            raise InstallError(
                f"В архиве слишком много файлов ({len(members)} > {MAX_ARCHIVE_FILES})."
            )
        member_paths = validate_archive_member_paths(members, destination, InstallError)
        total_size = 0
        for member in members:
            if member.file_size > MAX_ARCHIVE_SINGLE_FILE_BYTES:
                raise InstallError(
                    f"Файл '{member.filename}' в архиве превышает допустимый размер "
                    f"({member.file_size} > {MAX_ARCHIVE_SINGLE_FILE_BYTES} байт)."
                )
            total_size += member.file_size
            if total_size > MAX_ARCHIVE_TOTAL_BYTES:
                raise InstallError(
                    f"Общий распакованный размер архива ({total_size} байт) "
                    f"превышает лимит ({MAX_ARCHIVE_TOTAL_BYTES} байт)."
                )

        total_extracted = 0
        for member, member_path in zip(members, member_paths):
            if member.is_dir():
                member_path.mkdir(parents=True, exist_ok=True)
                continue
            member_path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as src, open(_to_extended_path(member_path), "wb") as dst:
                member_extracted = 0
                while chunk := src.read(65536):
                    member_extracted += len(chunk)
                    total_extracted += len(chunk)
                    if member_extracted > MAX_ARCHIVE_SINGLE_FILE_BYTES:
                        raise InstallError(
                            f"Файл '{member.filename}' в архиве превышает допустимый размер "
                            f"({member_extracted} > {MAX_ARCHIVE_SINGLE_FILE_BYTES} байт)."
                        )
                    if total_extracted > MAX_ARCHIVE_TOTAL_BYTES:
                        raise InstallError(
                            f"Общий распакованный размер архива ({total_extracted} байт) "
                            f"превышает лимит ({MAX_ARCHIVE_TOTAL_BYTES} байт)."
                        )
                    dst.write(chunk)



def read_staged_manifest(staging: Path, expected_version: str) -> dict:
    manifest = staging / "update_manifest.json"
    if not manifest.is_file():
        raise InstallError("В пакете отсутствует update_manifest.json.")
    try:
        raw = loads_json_with_fallback(manifest)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise InstallError(f"Не удалось прочитать внутренний manifest: {error}") from error
    if not isinstance(raw, dict):
        raise InstallError("Внутренний manifest имеет неверный формат.")
    if int(raw.get("format_version", 0) or 0) != FORMAT_VERSION:
        raise InstallError("Формат пакета обновления не поддерживается.")
    if str(raw.get("version") or "").strip() != expected_version:
        raise InstallError("Версия внутри пакета не совпадает с выбранным обновлением.")
    try:
        raw_schema = raw.get("database_schema")
        database_schema = (
            CURRENT_SCHEMA_VERSION
            if raw_schema is None or str(raw_schema).strip() == ""
            else int(raw_schema)
        )
    except (TypeError, ValueError) as error:
        raise InstallError("Некорректная версия схемы БД в пакете обновления.") from error
    if database_schema < 0:
        raise InstallError("Некорректная версия схемы БД в пакете обновления.")
    raw["database_schema"] = database_schema
    return raw


def validate_staged_package(staging: Path, expected_version: str) -> Path:
    payload = staging / "payload"
    if not payload.is_dir():
        raise InstallError("Пакет обновления имеет неверную структуру.")
    read_staged_manifest(staging, expected_version)

    if not (payload / MAIN_EXE).is_file() or not (payload / INTERNAL_DIR).is_dir():
        raise InstallError("В пакете отсутствуют обязательные файлы программы.")
    if not (payload / UPDATER_DIR / UPDATER_FILE).is_file():
        raise InstallError("В пакете отсутствует DocumentRegistryUpdater.exe.")

    protected = {"data", "backups", "logs", "models"}
    present = {item.name.lower() for item in payload.iterdir()}
    forbidden = protected.intersection(present)
    if forbidden:
        raise InstallError(
            "Пакет обновления пытается изменить пользовательские данные: "
            + ", ".join(sorted(forbidden))
        )
    return payload


def _configure_logging(target: Path) -> logging.Handler:
    """Attach a dedicated updater log handler and return it for explicit cleanup.

    On Windows an open FileHandler keeps updater.log locked.  The updater can be
    imported and exercised repeatedly by tests, so relying on interpreter
    shutdown to close the file is not sufficient.
    """
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    try:
        logs = target / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.FileHandler(
            logs / "updater.log",
            encoding="utf-8",
        )
    except Exception:
        handler = logging.StreamHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(formatter)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return handler


def _close_logging(handler: logging.Handler | None) -> None:
    if handler is None:
        return
    try:
        handler.flush()
    except Exception:
        pass
    try:
        logger.removeHandler(handler)
    except Exception:
        pass
    try:
        handler.close()
    except Exception:
        pass


_KERNEL32_CACHE = None


def _get_kernel32():
    """Return an isolated kernel32 WinDLL instance with explicit 64-bit safe types."""
    global _KERNEL32_CACHE
    if _KERNEL32_CACHE is not None:
        return _KERNEL32_CACHE
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    _KERNEL32_CACHE = kernel32
    return kernel32


def wait_for_process_exit(pid: int, timeout_seconds: int = 180) -> None:
    if pid <= 0:
        return
    deadline = time.monotonic() + max(1, timeout_seconds)
    if os.name == "nt":
        synchronize = 0x00100000
        wait_object_0 = 0x00000000
        wait_timeout = 0x00000102
        invalid_handle = ctypes.c_void_p(-1).value
        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(synchronize, False, int(pid))
        if not handle or handle == invalid_handle:
            return
        try:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            result = kernel32.WaitForSingleObject(handle, remaining_ms)
            if result == wait_timeout:
                raise InstallError("Программа не завершилась вовремя. Обновление отменено.")
            if result != wait_object_0:
                raise InstallError("Не удалось дождаться завершения программы.")
            return
        finally:
            kernel32.CloseHandle(handle)

    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.2)
    raise InstallError("Программа не завершилась вовремя. Обновление отменено.")


def _make_writable(path: str | Path) -> None:
    try:
        path_str = str(path)
        if sys.platform == "win32":
            _get_kernel32().SetFileAttributesW(_to_extended_path(path_str), 0x80)  # FILE_ATTRIBUTE_NORMAL
        os.chmod(_to_extended_path(path_str), stat.S_IWRITE)
    except Exception:
        pass


def _normalize_process_path(path: Path | str) -> str:
    """Normalize an executable path for exact, case-safe comparison."""
    text = str(path or "").strip()
    if not text:
        return ""
    if text.startswith("\\\\?\\"):
        text = text[4:]
    try:
        resolved = str(Path(text).resolve(strict=False))
    except OSError:
        resolved = text
    return os.path.normcase(os.path.abspath(resolved))


def _is_target_process_match(
    pid: int,
    process_image_path: str | None,
    target_exe: Path | str,
    *,
    current_pid: int | None = None,
) -> bool:
    """Return True only when pid != current_pid and its image path matches target_exe."""
    if int(pid) <= 0:
        return False
    own_pid = os.getpid() if current_pid is None else int(current_pid)
    if int(pid) == own_pid:
        return False
    if not process_image_path or not str(process_image_path).strip():
        return False
    return _normalize_process_path(process_image_path) == _normalize_process_path(target_exe)


def _terminate_matching_win32_processes(
    target: Path,
    *,
    kernel32=None,
    current_pid: int | None = None,
) -> int:
    """Enumerate processes via Win32 Toolhelp32 and terminate only instances from target."""
    if kernel32 is None and os.name != "nt":
        return 0

    if kernel32 is None:
        global_k32 = getattr(ctypes.windll, "kernel32", None) if hasattr(ctypes, "windll") else None
        if global_k32 is not None and not isinstance(global_k32, ctypes.WinDLL):
            kernel32 = global_k32
        else:
            kernel32 = _get_kernel32()

    th32cs_snapprocess = 0x00000002
    process_terminate = 0x0001
    process_query_limited_information = 0x1000
    invalid_handle = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    target_exe = (target / MAIN_EXE).resolve(strict=False)
    own_pid = os.getpid() if current_pid is None else int(current_pid)
    terminated_count = 0

    try:
        snapshot = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    except Exception:
        return 0
    if not snapshot or snapshot == invalid_handle or snapshot == -1:
        return 0

    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        has_entry = bool(kernel32.Process32FirstW(snapshot, ctypes.byref(entry)))
        while has_entry:
            pid = int(entry.th32ProcessID)
            exe_name = str(entry.szExeFile or "")
            if pid > 0 and pid != own_pid and (not exe_name or exe_name.casefold() == MAIN_EXE.casefold()):
                proc_handle = kernel32.OpenProcess(
                    process_query_limited_information | process_terminate,
                    False,
                    pid,
                )
                if proc_handle and proc_handle != invalid_handle and proc_handle != -1:
                    try:
                        buf = ctypes.create_unicode_buffer(4096)
                        size = ctypes.c_uint32(len(buf))
                        if kernel32.QueryFullProcessImageNameW(proc_handle, 0, buf, ctypes.byref(size)):
                            if _is_target_process_match(
                                pid,
                                buf.value,
                                target_exe,
                                current_pid=own_pid,
                            ):
                                if kernel32.TerminateProcess(proc_handle, 1):
                                    terminated_count += 1
                    finally:
                        kernel32.CloseHandle(proc_handle)
            has_entry = bool(kernel32.Process32NextW(snapshot, ctypes.byref(entry)))
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(snapshot)

    return terminated_count


def _terminate_lingering_instances(target: Path) -> None:
    """Terminate lingering DocumentRegistry.exe instances running from target only."""
    if os.name != "nt":
        return
    try:
        if _terminate_matching_win32_processes(target) > 0:
            time.sleep(0.5)
    except Exception:
        pass


def _check_disk_space(target: Path, required_mb: int = 500) -> None:
    try:
        usage = shutil.disk_usage(str(target))
        free_mb = usage.free / (1024 * 1024)
        if free_mb < required_mb:
            raise InstallError(
                f"Недостаточно свободного места на диске ({free_mb:.0f} МБ свободно, требуется минимум {required_mb} МБ)."
            )
    except OSError:
        pass


def _resolve_runtime_dir(target: Path, runtime_dir: Path | None = None) -> Path:
    if runtime_dir is not None:
        return Path(runtime_dir).resolve(strict=False)
    env_home = str(os.environ.get("DOCUMENT_REGISTRY_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve(strict=False)
    return Path(target).resolve(strict=False)


def _remove_path(
    path: Path,
    retries: int = 4,
    delay: float = 0.3,
    *,
    raise_on_error: bool = False,
) -> None:
    p_ext = _to_extended_path(path)
    if not os.path.exists(p_ext):
        return

    last_error: Exception | None = None

    def _on_rm_error(func, p, excinfo):
        nonlocal last_error
        _make_writable(p)
        try:
            func(p)
        except Exception as err:
            last_error = err

    for attempt in range(max(1, retries)):
        if os.path.isdir(p_ext):
            try:
                shutil.rmtree(p_ext, onerror=_on_rm_error)
            except Exception as err:
                last_error = err
        else:
            _make_writable(p_ext)
            try:
                os.unlink(p_ext)
            except OSError as err:
                last_error = err
        if not os.path.exists(p_ext):
            return
        time.sleep(delay)

    if os.path.exists(p_ext):
        logger.warning("Не удалось удалить %s%s", path, f": {last_error}" if last_error else "")
        if raise_on_error:
            if isinstance(last_error, OSError):
                raise last_error
            raise OSError(f"Не удалось удалить {path}")


def _move_if_exists(source: Path, destination: Path, retries: int = 6, delay: float = 0.5) -> None:
    src_ext = _to_extended_path(source)
    dst_ext = _to_extended_path(destination)
    if not os.path.exists(src_ext):
        return
    os.makedirs(os.path.dirname(dst_ext), exist_ok=True)

    last_error: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            if os.path.exists(dst_ext):
                _remove_path(destination)
            shutil.move(src_ext, dst_ext)
            return
        except (PermissionError, OSError, shutil.Error) as err:
            if getattr(err, "winerror", None) == 225:
                raise InstallError(_AV_BLOCK_MESSAGE) from err
            last_error = err
            logger.warning(
                "Попытка %s/%s перемещения %s -> %s не удалась (%s). Повтор...",
                attempt + 1,
                retries,
                source.name,
                destination.name,
                err,
            )
            if os.path.isdir(src_ext):
                for root, _, files in os.walk(src_ext):
                    for f in files:
                        _make_writable(os.path.join(root, f))
            else:
                _make_writable(src_ext)
            time.sleep(delay)

    if last_error is not None:
        if _is_av_block_error(last_error):
            raise InstallError(_AV_BLOCK_MESSAGE) from last_error
        raise last_error


def _read_rollback_manifest(rollback: Path) -> tuple[str, dict[str, object]]:
    manifest_path = rollback / ROLLBACK_MANIFEST_FILE
    if not os.path.isfile(_to_extended_path(manifest_path)):
        return "", {}
    raw_manifest = loads_json_with_fallback(manifest_path)
    if not isinstance(raw_manifest, dict):
        return "", {}
    state = str(raw_manifest.get("state") or "").strip().lower()
    raw_existed = raw_manifest.get("existed")
    existed = dict(raw_existed) if isinstance(raw_existed, dict) else {}
    return state, existed


def _rollback_program(target: Path, rollback: Path) -> None:
    logger.warning("Выполняется откат файлов программы")
    saved_prog = rollback / "program"
    saved_prog_ext = _to_extended_path(saved_prog)
    manifest_path = rollback / ROLLBACK_MANIFEST_FILE
    has_manifest = os.path.isfile(_to_extended_path(manifest_path))

    existed: dict[str, object] = {}
    if has_manifest:
        try:
            _state, existed = _read_rollback_manifest(rollback)
        except Exception as err:
            logger.error("Не удалось прочитать %s при откате: %s", ROLLBACK_MANIFEST_FILE, err)
            raise InstallError(f"Не удалось прочитать {ROLLBACK_MANIFEST_FILE} при откате: {err}") from err

    if not os.path.exists(saved_prog_ext) and not existed:
        return

    _terminate_lingering_instances(target)
    if has_manifest or existed:
        try:
            _write_rollback_manifest(target, rollback, state="rolling_back", existed=existed)
        except OSError:
            logger.debug("Не удалось обновить состояние отката rolling_back", exc_info=True)

    artifacts = (
        (INTERNAL_DIR, target / INTERNAL_DIR, saved_prog / INTERNAL_DIR, True),
        (VERSION_FILE, target / VERSION_FILE, saved_prog / VERSION_FILE, False),
        (REPAIR_CMD_FILE, target / REPAIR_CMD_FILE, saved_prog / REPAIR_CMD_FILE, False),
        ("updater", target / UPDATER_DIR / UPDATER_FILE, saved_prog / UPDATER_DIR / UPDATER_FILE, False),
        (MAIN_EXE, target / MAIN_EXE, saved_prog / MAIN_EXE, False),
    )
    failed_items: list[str] = []
    for key, target_item, saved_item, is_dir in artifacts:
        saved_ext = _to_extended_path(saved_item)
        target_ext = _to_extended_path(target_item)
        saved_exists = os.path.isdir(saved_ext) if is_dir else os.path.isfile(saved_ext)
        if saved_exists:
            try:
                _remove_path(target_item)
                _move_if_exists(saved_item, target_item)
                now_ok = os.path.isdir(target_ext) if is_dir else os.path.isfile(target_ext)
                if not now_ok or os.path.exists(saved_ext):
                    failed_items.append(key)
            except Exception as err:
                logger.error("Не удалось откатить %s: %s", target_item, err)
                failed_items.append(key)
        elif existed.get(key) is True:
            target_present = os.path.isdir(target_ext) if is_dir else os.path.isfile(target_ext)
            if not target_present:
                logger.error("Отсутствует резервная копия %s для отката в %s", key, saved_item)
                failed_items.append(key)
        elif existed.get(key) is False and os.path.exists(target_ext):
            try:
                _remove_path(target_item)
                if os.path.exists(target_ext):
                    failed_items.append(key)
            except Exception as err:
                logger.error("Не удалось удалить новый компонент %s при откате: %s", target_item, err)
                failed_items.append(key)

    if failed_items:
        raise InstallError(
            "Не удалось выполнить откат компонентов программы: " + ", ".join(failed_items)
        )


def _recover_interrupted_rollback(target: Path, *, runtime_dir: Path | None = None) -> bool:
    """If a previous install was interrupted mid-swap (e.g. power cut), restore program and DB files."""
    runtime = _resolve_runtime_dir(target, runtime_dir)
    rollback = target / ".update_rollback"
    saved_prog = rollback / "program"
    saved_prog_ext = _to_extended_path(saved_prog)
    manifest_path = rollback / ROLLBACK_MANIFEST_FILE
    has_manifest = os.path.isfile(_to_extended_path(manifest_path))
    has_saved_prog = os.path.exists(saved_prog_ext)
    main_missing = not os.path.isfile(_to_extended_path(target / MAIN_EXE))
    internal_missing = not os.path.isdir(_to_extended_path(target / INTERNAL_DIR))

    manifest_state = ""
    existed: dict[str, object] = {}
    if has_manifest:
        try:
            manifest_state, existed = _read_rollback_manifest(rollback)
        except Exception as err:
            logger.warning("Не удалось прочитать %s: %s", ROLLBACK_MANIFEST_FILE, err)

    if manifest_state == "committed":
        logger.info("Обнаружен завершённый откат-манифест (%s), завершаем очистку %s", manifest_state, rollback)
        _remove_path(rollback)
        return False

    recovered = False
    all_restored = True
    full_program_rollback = (
        has_saved_prog and (has_manifest or main_missing or internal_missing)
    ) or (has_manifest and any(v is False for v in existed.values()))

    if full_program_rollback:
        logger.warning("Обнаружена прерванная установка: выполняем полный откат из %s", rollback)
        _terminate_lingering_instances(target)

        artifacts = (
            (INTERNAL_DIR, target / INTERNAL_DIR, saved_prog / INTERNAL_DIR, True),
            (VERSION_FILE, target / VERSION_FILE, saved_prog / VERSION_FILE, False),
            (REPAIR_CMD_FILE, target / REPAIR_CMD_FILE, saved_prog / REPAIR_CMD_FILE, False),
            ("updater", target / UPDATER_DIR / UPDATER_FILE, saved_prog / UPDATER_DIR / UPDATER_FILE, False),
            (MAIN_EXE, target / MAIN_EXE, saved_prog / MAIN_EXE, False),
        )
        missing_backups = [
            key
            for key, target_item, saved_item, is_dir in artifacts
            if existed.get(key) is True
            and not (
                os.path.isdir(_to_extended_path(saved_item))
                if is_dir
                else os.path.isfile(_to_extended_path(saved_item))
            )
            and not (
                manifest_state == "rolling_back"
                and (
                    os.path.isdir(_to_extended_path(target_item))
                    if is_dir
                    else os.path.isfile(_to_extended_path(target_item))
                )
            )
        ]
        if missing_backups:
            logger.error(
                "Неполный набор резервных копий в %s (отсутствуют: %s); откат отложен.",
                saved_prog,
                ", ".join(missing_backups),
            )
            raise InstallError(
                "Не удалось полностью восстановить предыдущую версию после прерванного обновления. "
                "Резервная копия сохранена в .update_rollback."
            )

        if has_manifest:
            try:
                _write_rollback_manifest(target, rollback, state="rolling_back", existed=existed)
            except OSError:
                logger.debug("Не удалось записать rolling_back в rollback_manifest", exc_info=True)

        for key, target_item, saved_item, is_dir in artifacts:
            saved_ext = _to_extended_path(saved_item)
            target_ext = _to_extended_path(target_item)
            saved_exists = os.path.isdir(saved_ext) if is_dir else os.path.isfile(saved_ext)
            if saved_exists:
                try:
                    _remove_path(target_item)
                    _move_if_exists(saved_item, target_item)
                    now_ok = os.path.isdir(target_ext) if is_dir else os.path.isfile(target_ext)
                    if now_ok and not os.path.exists(saved_ext):
                        recovered = True
                    else:
                        all_restored = False
                except Exception as err:
                    all_restored = False
                    logger.error("Не удалось восстановить %s: %s", target_item, err)
            elif existed.get(key) is False and os.path.exists(target_ext):
                try:
                    _remove_path(target_item)
                    if os.path.exists(target_ext):
                        all_restored = False
                    else:
                        recovered = True
                except Exception as err:
                    all_restored = False
                    logger.error("Не удалось удалить частично установленный %s: %s", target_item, err)

        for key, target_item, _saved_item, is_dir in artifacts:
            if existed.get(key) is True:
                target_ext = _to_extended_path(target_item)
                target_present = os.path.isdir(target_ext) if is_dir else os.path.isfile(target_ext)
                if not target_present:
                    all_restored = False

        if os.path.isdir(saved_prog_ext):
            for _root, _dirs, files in os.walk(saved_prog_ext):
                if files:
                    all_restored = False
                    break
        elif os.path.exists(saved_prog_ext):
            all_restored = False

    saved_db = rollback / "database" / "requests.db"
    has_saved_db = os.path.isfile(_to_extended_path(saved_db))
    target_db = runtime / DATABASE_RELATIVE
    should_restore_db = has_saved_db and (
        full_program_rollback or not os.path.isfile(_to_extended_path(target_db))
    )
    if should_restore_db:
        logger.warning("Обнаружена прерванная установка: восстанавливаем БД %s из %s", target_db, saved_db)
        try:
            try:
                _checkpoint_database(target_db)
            except Exception as err:
                logger.warning("Пропускаем checkpoint повреждённой или несовместимой БД перед откатом (%s)", err)
            for suffix in ("-wal", "-shm"):
                stale_sidecar = Path(str(target_db) + suffix)
                if os.path.exists(_to_extended_path(stale_sidecar)):
                    _remove_path(stale_sidecar)
            _remove_path(target_db)
            _move_if_exists(saved_db, target_db)
            for suffix in ("-wal", "-shm"):
                saved_sidecar = Path(str(saved_db) + suffix)
                if os.path.isfile(_to_extended_path(saved_sidecar)):
                    _move_if_exists(saved_sidecar, Path(str(target_db) + suffix))
            if os.path.isfile(_to_extended_path(target_db)) and not os.path.exists(_to_extended_path(saved_db)):
                recovered = True
            else:
                all_restored = False
        except Exception as e:
            all_restored = False
            logger.error("Не удалось восстановить БД из отката: %s", e)

    if should_restore_db and os.path.exists(_to_extended_path(saved_db)):
        all_restored = False

    needs_recovery = bool(full_program_rollback or should_restore_db)
    if needs_recovery and not all_restored:
        raise InstallError(
            "Не удалось полностью восстановить предыдущую версию после прерванного обновления. "
            "Резервная копия сохранена в .update_rollback."
        )

    if recovered and all_restored:
        if has_manifest:
            _remove_path(manifest_path)
        _remove_path(rollback)
        return True

    return False


def _checkpoint_database(database: Path) -> None:
    db_ext = _to_extended_path(database)
    if not os.path.isfile(db_ext):
        sidecars = [Path(str(database) + suffix) for suffix in ("-wal", "-shm")]
        if any(os.path.exists(_to_extended_path(path)) for path in sidecars):
            raise InstallError(
                "Основной файл БД отсутствует, но остались WAL/SHM-файлы. "
                "Обновление остановлено, чтобы не потерять данные."
            )
        return
    try:
        with closing(sqlite3.connect(db_ext, timeout=30.0)) as conn:
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and int(checkpoint[0]) != 0:
                raise InstallError(
                    "Не удалось полностью выполнить checkpoint WAL рабочей базы. "
                    "Обновление остановлено; файлы базы не заменялись."
                )
            # A successful checkpoint alone is not enough if another process can
            # still use the WAL. Switching journal mode must succeed before the
            # activation path removes sidecar files or replaces the main DB.
            mode = conn.execute("PRAGMA journal_mode = DELETE").fetchone()
            if mode and str(mode[0]).lower() != "delete":
                raise InstallError(
                    "Не удалось безопасно переключить рабочую БД из WAL-режима. "
                    "Обновление остановлено; файлы базы не заменялись."
                )
    except InstallError:
        raise
    except sqlite3.Error as error:
        raise InstallError(f"Не удалось подготовить БД к резервному копированию: {error}") from error


def _sqlite_backup(source: Path, destination: Path) -> None:
    src_ext = _to_extended_path(source)
    dst_ext = _to_extended_path(destination)
    os.makedirs(os.path.dirname(dst_ext), exist_ok=True)
    try:
        os.unlink(dst_ext)
    except OSError:
        pass
    source_conn = None
    target_conn = None
    try:
        source_conn = sqlite3.connect(src_ext, timeout=30.0)
        target_conn = sqlite3.connect(dst_ext)
        source_conn.backup(target_conn)
    except sqlite3.Error as error:
        try:
            os.unlink(dst_ext)
        except OSError:
            pass
        raise InstallError(f"Не удалось создать резервную копию БД: {error}") from error
    finally:
        if target_conn is not None:
            target_conn.close()
        if source_conn is not None:
            source_conn.close()


def _validate_sqlite_backup(database: Path) -> None:
    db_ext = _to_extended_path(database)
    if not os.path.isfile(db_ext):
        raise InstallError("Резервная база данных не создана.")
    try:
        with closing(sqlite3.connect(db_ext, timeout=10.0)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or str(row[0]).strip().lower() != "ok":
                raise InstallError("Проверка целостности pre-update backup БД не пройдена.")
    except sqlite3.Error as error:
        raise InstallError(f"Не удалось проверить pre-update backup БД: {error}") from error


def _database_schema(database: Path) -> int:
    db_ext = _to_extended_path(database)
    if not os.path.isfile(db_ext):
        return 0
    try:
        with closing(sqlite3.connect(db_ext, timeout=10.0)) as conn:
            row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0] if row else 0)
    except sqlite3.Error as error:
        raise InstallError(f"Не удалось прочитать версию схемы БД: {error}") from error


def _target_version(target: Path) -> str:
    version_file = Path(_to_extended_path(target / VERSION_FILE))
    if not version_file.is_file():
        return "unknown"
    try:
        raw = loads_json_with_fallback(version_file)
        return str(raw.get("version") or "unknown").strip() or "unknown"
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return "unknown"


def _decode_documents_dir(target: Path) -> Path:
    default = target / DEFAULT_DOCUMENTS_RELATIVE
    settings = Path(_to_extended_path(target / "data" / "settings.json"))
    if not settings.is_file():
        return default
    try:
        raw = loads_json_with_fallback(settings)
        value = str(raw.get("documents_dir") or "").strip()
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return default
    if not value:
        return default
    token = "@runtime/"
    if value.startswith(token):
        parts = [part for part in value[len(token):].replace("\\", "/").split("/") if part not in {"", "."}]
        if not parts or ".." in parts:
            return default
        return target.joinpath(*parts)
    path = Path(value).expanduser()
    return path if os.path.exists(_to_extended_path(path)) else default


def _copy_tree(source: Path, destination: Path) -> None:
    src_ext = _to_extended_path(source)
    dst_ext = _to_extended_path(destination)
    if not os.path.isdir(src_ext):
        os.makedirs(dst_ext, exist_ok=True)
        return
    os.makedirs(dst_ext, exist_ok=True)

    def _safe_copy2(src: str, dst: str, **kwargs) -> str:
        s = _to_extended_path(src)
        d = _to_extended_path(dst)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        try:
            return shutil.copy2(s, d, **kwargs)
        except OSError as err:
            logger.warning("Не удалось скопировать файл в резервную копию: %s -> %s (%s)", src, dst, err)
            return dst

    try:
        shutil.copytree(src_ext, dst_ext, dirs_exist_ok=True, copy_function=_safe_copy2)
    except shutil.Error as err:
        logger.warning("Предупреждения при резервном копировании документов: %s", err)


def _count_files_and_bytes(root: Path) -> tuple[int, int]:
    root_ext = _to_extended_path(root)
    if not os.path.isdir(root_ext):
        return 0, 0
    count = 0
    total = 0
    for dirpath, _, filenames in os.walk(root_ext):
        for fname in filenames:
            count += 1
            fpath = os.path.join(dirpath, fname)
            try:
                total += os.path.getsize(fpath)
            except OSError:
                pass
    return count, total


def _save_dedicated_rollback_db_copy(
    target: Path,
    completed_db: Path | None,
    *,
    current_version: str,
    target_version: str,
    old_schema: int,
    target_schema: int | None = None,
) -> Path | None:
    """Save the source database into backups/rollback/ when rolling back to an older version."""
    if completed_db is None or not completed_db.is_file():
        return None
    rollback_dir = target / "backups" / "rollback"
    try:
        rollback_dir.mkdir(parents=True, exist_ok=True)
        safe_cur = re.sub(r"[^A-Za-z0-9._-]", "_", str(current_version or "current"))
        safe_tgt = re.sub(r"[^A-Za-z0-9._-]", "_", str(target_version or "older"))
        prefix = f"requests_before_rollback_v{safe_cur}_to_v{safe_tgt}_"

        # Avoid creating a duplicate snapshot if the GUI already saved one right before launching updater
        now_ts = time.time()
        for existing_db in sorted(rollback_dir.glob(f"{prefix}*.db"), reverse=True):
            try:
                if existing_db.is_file() and (now_ts - existing_db.stat().st_mtime) < 180.0:
                    return existing_db
            except OSError:
                continue

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"{prefix}{stamp}"
        dest_db = rollback_dir / f"{base}.db"
        suffix = 1
        while os.path.exists(_to_extended_path(dest_db)):
            dest_db = rollback_dir / f"{base}_{suffix}.db"
            suffix += 1
        shutil.copy2(_to_extended_path(completed_db), _to_extended_path(dest_db))

        requests_count = 0
        history_count = 0
        try:
            with closing(sqlite3.connect(_to_extended_path(dest_db), timeout=10.0)) as conn:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "requests" in tables:
                    requests_count = int(conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0])
                if "request_history" in tables:
                    history_count = int(conn.execute("SELECT COUNT(*) FROM request_history").fetchone()[0])
        except sqlite3.Error:
            pass

        meta = {
            "kind": "pre_rollback_database_backup",
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_version": str(current_version),
            "target_version": str(target_version),
            "source_schema": int(old_schema),
            "target_schema": int(target_schema if target_schema is not None else old_schema),
            "database_file": dest_db.name,
            "database_path": str(dest_db),
            "requests_count": requests_count,
            "history_count": history_count,
            "verified": True,
        }
        meta_file = _to_extended_path(dest_db.with_suffix(".json"))
        with open(meta_file, "w", encoding="utf-8") as f:
            f.write(json.dumps(meta, ensure_ascii=False, indent=2))
        return dest_db
    except OSError:
        logger.warning("Не удалось записать дополнительную копию БД в backups/rollback", exc_info=True)
        return None


def create_pre_update_backup(
    target: Path,
    *,
    current_version: str,
    target_version: str,
    target_schema: int | None = None,
    is_rollback: bool = False,
    runtime_dir: Path | None = None,
) -> tuple[Path, Path | None, int]:
    """Create a permanent pre-update/pre-rollback snapshot of the old DB and PDFs.

    The snapshot is completed before any program or database file is replaced.
    A .creating directory is never accepted as a valid backup.
    """
    runtime = _resolve_runtime_dir(target, runtime_dir)
    database = runtime / DATABASE_RELATIVE
    documents = _decode_documents_dir(runtime)
    old_schema = _database_schema(database)

    backup_root = runtime / "backups" / "updates"
    backup_root.mkdir(parents=True, exist_ok=True)
    source_docs_count, source_docs_bytes = _count_files_and_bytes(documents)
    try:
        db_ext = _to_extended_path(database)
        db_bytes = os.path.getsize(db_ext) if os.path.isfile(db_ext) else 0
        free_bytes = shutil.disk_usage(backup_root).free
        required_bytes = db_bytes + source_docs_bytes + max(64 * 1024 * 1024, (db_bytes + source_docs_bytes) // 10)
        if free_bytes < required_bytes:
            raise InstallError(
                f"Недостаточно свободного места для pre-update backup: "
                f"нужно примерно {required_bytes / (1024 ** 2):.0f} МБ, "
                f"доступно {free_bytes / (1024 ** 2):.0f} МБ."
            )
    except OSError:
        pass
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"{stamp}_v{current_version}_to_v{target_version}"
    final = backup_root / base_name
    suffix = 1
    while os.path.exists(_to_extended_path(final)) or os.path.exists(_to_extended_path(final.with_name(final.name + ".creating"))):
        final = backup_root / f"{base_name}_{suffix}"
        suffix += 1
    temporary = final.with_name(final.name + ".creating")
    os.makedirs(_to_extended_path(temporary), exist_ok=False)

    try:
        backup_db: Path | None = None
        if database.is_file():
            _checkpoint_database(database)
            backup_db = temporary / "database" / "requests.db"
            _sqlite_backup(database, backup_db)
            _validate_sqlite_backup(backup_db)

        docs_target = temporary / "documents"
        _copy_tree(documents, docs_target)
        docs_count, docs_bytes = _count_files_and_bytes(docs_target)
        if source_docs_count > 0 and docs_count == 0:
            raise InstallError(
                "Проверка pre-update backup документов не пройдена: "
                "не удалось скопировать документы в резервную копию."
            )
        if docs_count != source_docs_count or docs_bytes != source_docs_bytes:
            logger.warning(
                "Часть документов не была скопирована в бэкап (возможно, файлы заняты внешними программами): "
                f"скопировано {docs_count}/{source_docs_count} файлов ({docs_bytes}/{source_docs_bytes} байт). "
                "Оригинальные документы в рабочей папке сохранены без изменений."
            )

        extras = temporary / "data"
        for name in ("settings.json", "parser_corrections.json"):
            source = target / "data" / name
            if source.is_file():
                os.makedirs(_to_extended_path(extras), exist_ok=True)
                shutil.copy2(_to_extended_path(source), _to_extended_path(extras / name))

        metadata = {
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_version": current_version,
            "target_version": target_version,
            "database_schema": old_schema,
            "target_database_schema": target_schema if target_schema is not None else old_schema,
            "is_rollback": bool(is_rollback),
            "database": "database/requests.db" if backup_db is not None else None,
            "documents_source": str(documents),
            "documents_count": docs_count,
            "documents_bytes": docs_bytes,
            "verified": True,
            "verified_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        manifest_file = _to_extended_path(temporary / "backup_manifest.json")
        with open(manifest_file, "w", encoding="utf-8") as f:
            f.write(json.dumps(metadata, ensure_ascii=False, indent=2))
        os.replace(_to_extended_path(temporary), _to_extended_path(final))
        completed_db = final / "database" / "requests.db"
        if is_rollback or (target_schema is not None and old_schema > target_schema):
            _save_dedicated_rollback_db_copy(
                target,
                completed_db if completed_db.is_file() else None,
                current_version=current_version,
                target_version=target_version,
                old_schema=old_schema,
                target_schema=target_schema,
            )
        try:
            health = {
                "ok": True,
                "path": str(final),
                "name": final.name,
                "verified_at": metadata["verified_at"],
                "size_bytes": 0,
                "document_count": docs_count,
                "trash_count": 0,
                "kind": "pre_rollback" if is_rollback else "pre_update",
            }
            health_path = target / "data" / "backup_health.json"
            os.makedirs(os.path.dirname(_to_extended_path(health_path)), exist_ok=True)
            temp_health = _to_extended_path(health_path.with_suffix(".tmp"))
            with open(temp_health, "w", encoding="utf-8") as f:
                f.write(json.dumps(health, ensure_ascii=False, indent=2))
            os.replace(temp_health, _to_extended_path(health_path))
        except OSError:
            logger.warning("Не удалось записать backup_health.json", exc_info=True)
        return final, completed_db if completed_db.is_file() else None, old_schema
    except Exception:
        _remove_path(temporary)
        raise


def _subprocess_env(target: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["DOCUMENT_REGISTRY_HOME"] = str(target)
    return env


def _run_executable(command: list[str], *, cwd: Path, target: Path, label: str) -> None:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=_subprocess_env(target),
            check=False,
            timeout=240,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        if _is_av_block_error(error):
            raise InstallError(_AV_BLOCK_MESSAGE) from error
        raise InstallError(f"{label}: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise InstallError(f"{label}: {error}") from error
    if completed.returncode != 0:
        raise InstallError(f"{label}: код завершения {completed.returncode}.")


def _run_staged_self_check(payload: Path, target: Path) -> None:
    _run_executable(
        [str(payload / MAIN_EXE), "--self-check"],
        cwd=payload,
        target=target,
        label="Предварительный self-check новой версии не пройден",
    )


def _prepare_migrated_database(
    payload: Path,
    target: Path,
    backup_db: Path | None,
    target_schema: int,
    staging: Path,
) -> Path | None:
    if backup_db is None:
        return None
    migration_dir = staging / "database_migration"
    migration_dir.mkdir(parents=True, exist_ok=True)
    candidate = migration_dir / "requests.db"
    shutil.copy2(_to_extended_path(backup_db), _to_extended_path(candidate))

    # When rolling back to an older version whose database schema is lower than
    # the current database schema, downgrade the candidate DB first while the
    # original database remains safely preserved in the backup.
    candidate_schema = _database_schema(candidate)
    if candidate_schema > target_schema:
        logger.info(
            "Понижение версии схемы копии БД с %s до %s для совместимости со старой версией",
            candidate_schema,
            target_schema,
        )
        try:
            invariants = capture_invariants(candidate, max_schema=target_schema)
            downgrade_database(
                candidate,
                target_schema=target_schema,
                expected_invariants=invariants,
            )
        except Exception as error:
            raise InstallError(
                f"Не удалось адаптировать копию БД к схеме старой версии ({target_schema}): {error}"
            ) from error

    report = migration_dir / "migration_report.json"
    _run_executable(
        [
            str(payload / MAIN_EXE),
            "--migrate-database",
            str(candidate),
            "--target-schema",
            str(target_schema),
            "--migration-report",
            str(report),
        ],
        cwd=payload,
        target=target,
        label="Миграция копии БД не выполнена",
    )
    if not report.is_file():
        raise InstallError("Новая версия не создала отчёт миграции БД.")
    try:
        raw = loads_json_with_fallback(report)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise InstallError(f"Не удалось прочитать отчёт миграции БД: {error}") from error
    if not bool(raw.get("ok")) or int(raw.get("schema_version", -1)) != target_schema:
        raise InstallError("Проверка мигрированной БД не пройдена.")
    return candidate


def _write_rollback_manifest(
    target: Path,
    rollback: Path,
    *,
    state: str = "activating",
    existed: dict[str, object] | None = None,
) -> None:
    os.makedirs(_to_extended_path(rollback), exist_ok=True)
    if existed is None:
        existed = {
            MAIN_EXE: os.path.exists(_to_extended_path(target / MAIN_EXE)),
            INTERNAL_DIR: os.path.exists(_to_extended_path(target / INTERNAL_DIR)),
            VERSION_FILE: os.path.exists(_to_extended_path(target / VERSION_FILE)),
            REPAIR_CMD_FILE: os.path.exists(_to_extended_path(target / REPAIR_CMD_FILE)),
            "updater": os.path.exists(_to_extended_path(target / UPDATER_DIR / UPDATER_FILE)),
        }
    manifest_data = {
        "state": str(state or "activating"),
        "existed": dict(existed),
    }
    manifest_path = rollback / ROLLBACK_MANIFEST_FILE
    temp_path = rollback / f".{ROLLBACK_MANIFEST_FILE}.tmp"
    with open(_to_extended_path(temp_path), "w", encoding="utf-8") as handle:
        json.dump(manifest_data, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(_to_extended_path(temp_path), _to_extended_path(manifest_path))


def _commit_rollback_manifest(target: Path, rollback: Path) -> None:
    existed: dict[str, object] = {}
    try:
        _state, existed = _read_rollback_manifest(rollback)
    except Exception:
        existed = {}
    _write_rollback_manifest(target, rollback, state="committed", existed=existed)


def _activate_program(payload: Path, target: Path, rollback: Path) -> None:
    _terminate_lingering_instances(target)
    _write_rollback_manifest(target, rollback)
    for name in (INTERNAL_DIR, VERSION_FILE):
        _move_if_exists(target / name, rollback / "program" / name)
    current_updater = target / UPDATER_DIR / UPDATER_FILE
    incoming_updater = payload / UPDATER_DIR / UPDATER_FILE
    _move_if_exists(current_updater, rollback / "program" / UPDATER_DIR / UPDATER_FILE)

    _move_if_exists(payload / INTERNAL_DIR, target / INTERNAL_DIR)
    _move_if_exists(payload / VERSION_FILE, target / VERSION_FILE)
    _move_if_exists(incoming_updater, current_updater)
    if (payload / REPAIR_CMD_FILE).is_file():
        _move_if_exists(target / REPAIR_CMD_FILE, rollback / "program" / REPAIR_CMD_FILE)
        _move_if_exists(payload / REPAIR_CMD_FILE, target / REPAIR_CMD_FILE)

    _move_if_exists(target / MAIN_EXE, rollback / "program" / MAIN_EXE)
    _move_if_exists(payload / MAIN_EXE, target / MAIN_EXE)


def _activate_database(
    candidate: Path | None,
    target: Path,
    rollback: Path,
    *,
    runtime_dir: Path | None = None,
) -> bool:
    if candidate is None:
        return False
    runtime = _resolve_runtime_dir(target, runtime_dir)
    database = runtime / DATABASE_RELATIVE
    database.parent.mkdir(parents=True, exist_ok=True)
    _checkpoint_database(database)
    for suffix in ("-wal", "-shm"):
        _remove_path(Path(str(database) + suffix), raise_on_error=True)

    saved_database = rollback / "database" / "requests.db"
    moved_old_database = False
    try:
        if os.path.exists(_to_extended_path(database)):
            _move_if_exists(database, saved_database)
            moved_old_database = saved_database.is_file()
        shutil.move(_to_extended_path(candidate), _to_extended_path(database))
    except Exception:
        # This helper can fail after it has moved the live DB aside but before
        # the caller receives ``True``. Restore it here so the caller's
        # database_swapped flag is not the sole protection against data loss.
        if moved_old_database and saved_database.is_file():
            try:
                # If a failed cross-volume move left a partial destination, remove
                # that incomplete file before returning the saved live DB.
                for suffix in ("", "-wal", "-shm"):
                    _remove_path(Path(str(database) + suffix), raise_on_error=True)
                _move_if_exists(saved_database, database)
            except Exception as rollback_error:
                raise InstallError(
                    "Не удалось установить новую БД и вернуть прежнюю рабочую БД. "
                    f"Прежняя база сохранена в {saved_database}: {rollback_error}"
                ) from rollback_error
        raise
    return True


def _rollback_database(
    target: Path,
    rollback: Path,
    database_was_swapped: bool,
    *,
    runtime_dir: Path | None = None,
) -> None:
    if not database_was_swapped:
        return
    logger.warning("Выполняется откат рабочей БД")
    runtime = _resolve_runtime_dir(target, runtime_dir)
    database = runtime / DATABASE_RELATIVE
    for suffix in ("", "-wal", "-shm"):
        _remove_path(Path(str(database) + suffix), retries=6, delay=0.4, raise_on_error=True)
    saved = rollback / "database" / "requests.db"
    if os.path.isfile(_to_extended_path(saved)):
        database.parent.mkdir(parents=True, exist_ok=True)
        _move_if_exists(saved, database)
    for suffix in ("-wal", "-shm"):
        _remove_path(Path(str(database) + suffix), raise_on_error=True)


def _run_installed_checks(
    target: Path,
    target_schema: int,
    *,
    runtime_dir: Path | None = None,
) -> None:
    runtime = _resolve_runtime_dir(target, runtime_dir)
    executable = target / MAIN_EXE
    _run_executable(
        [str(executable), "--self-check"],
        cwd=target,
        target=runtime,
        label="Self-check установленной версии не пройден",
    )
    database = runtime / DATABASE_RELATIVE
    if database.is_file():
        report = runtime / ".update_database_check.json"
        try:
            _run_executable(
                [
                    str(executable),
                    "--validate-database",
                    str(database),
                    "--expected-schema",
                    str(target_schema),
                    "--database-report",
                    str(report),
                ],
                cwd=target,
                target=runtime,
                label="Проверка рабочей БД новой версией не пройдена",
            )
        finally:
            report.unlink(missing_ok=True)


def _restart_application(target: Path) -> None:
    executable = target / MAIN_EXE
    if not executable.is_file():
        return
    try:
        subprocess.Popen([str(executable)], cwd=target)
    except OSError:
        logger.exception("Не удалось автоматически запустить DocumentRegistry")


def _acquire_named_lock(lock_path: Path) -> Path | None:
    lock_ext = _to_extended_path(lock_path)
    os.makedirs(os.path.dirname(lock_ext), exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "started_at": time.time()}).encode("utf-8")

    for attempt in range(2):
        try:
            fd = os.open(lock_ext, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt == 0 and _is_repair_lock_stale(lock_path):
                try:
                    os.unlink(lock_ext)
                except OSError:
                    return None
                continue
            return None
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return lock_path
    return None


def _acquire_install_lock(runtime: Path) -> Path:
    lock_path = runtime / "data" / "updates" / ".install.lock"
    acquired = _acquire_named_lock(lock_path)
    if acquired is None:
        raise InstallError("Обновление уже выполняется в другом процессе.")
    return acquired


def _install_update_impl(
    package: Path,
    target: Path,
    expected_sha256: str,
    version: str,
    parent_pid: int,
    expected_database_schema: int | None = None,
    status: UpdaterStatusReporter | None = None,
    *,
    rollback: bool = False,
    runtime_dir: Path | None = None,
) -> None:
    target = target.resolve(strict=False)
    runtime = _resolve_runtime_dir(target, runtime_dir)
    package = package.resolve(strict=False)
    current_version = _target_version(target)
    is_rollback = bool(rollback) or _is_rollback_transition(current_version, version)
    if status is not None and is_rollback:
        status.rollback = True
    logger.info(
        "Начало атомарной установки версии %s (текущая: %s, откат: %s)",
        version,
        current_version,
        is_rollback,
    )
    if status:
        status.stage("wait_app", "Ожидаем закрытия DocumentRegistry...", 5)

    wait_for_process_exit(parent_pid)
    _terminate_lingering_instances(target)
    install_lock = _acquire_install_lock(runtime)
    try:
        _check_disk_space(target)
        _recover_interrupted_rollback(target, runtime_dir=runtime)
        if status:
            status.stage("verify_package", "Проверяем пакет обновления...", 12)

        staging = target / ".update_staging"
        rollback_dir = target / ".update_rollback"
        _remove_path(staging)
        _remove_path(rollback_dir)
        os.makedirs(_to_extended_path(staging), exist_ok=True)
        os.makedirs(_to_extended_path(rollback_dir), exist_ok=True)

        program_swapped = False
        database_swapped = False
        backup_dir: Path | None = None

        try:
            if not package.is_file():
                raise InstallError("Локальный пакет обновления не найден.")
            if sha256_file(package).lower() != expected_sha256.lower():
                raise InstallError("SHA-256 локального пакета не совпадает с manifest.json.")

            if status:
                status.stage("extract", "Распаковываем новую версию...", 22)
            safe_extract(package, staging)
            payload = validate_staged_package(staging, version)
            manifest = read_staged_manifest(staging, version)
            target_schema = int(manifest.get("database_schema", 0) or 0)
            if expected_database_schema is not None and int(expected_database_schema) != target_schema:
                raise InstallError("Версия схемы БД во внешнем и внутреннем manifest не совпадает.")

            # The new executable is verified while the old installation is still intact.
            if status:
                status.stage("precheck", "Проверяем новую версию перед установкой...", 34)
            _run_staged_self_check(payload, runtime)

            if status:
                status.stage("backup", "Создаём резервную копию БД и документов...", 45)
            pre_backup_old_schema = _database_schema(runtime / DATABASE_RELATIVE)
            backup_dir, backup_db, old_schema = create_pre_update_backup(
                target,
                current_version=current_version,
                target_version=version,
                target_schema=target_schema,
                is_rollback=is_rollback or pre_backup_old_schema > target_schema,
                runtime_dir=runtime,
            )
            logger.info(
                "Резервная копия данных создана: %s (schema %s)",
                backup_dir,
                old_schema,
            )

            # Migration happens only on the backup-derived candidate DB and is run by
            # the target executable (after downgrading if rolling back to an older schema).
            if status:
                status.stage("migrate", "Подготавливаем и проверяем схему БД...", 58)
            migrated_database = _prepare_migrated_database(
                payload,
                runtime,
                backup_db,
                target_schema,
                staging,
            )

            # Commit phase. From here every changed working file has a temporary
            # rollback copy until all final checks pass. Mark program_swapped
            # before moving any target files so a mid-swap failure never skips
            # rollback or deletes .update_rollback/.
            if status:
                status.stage("activate", "Устанавливаем выбранную версию программы...", 72)
            program_swapped = True
            _activate_program(payload, target, rollback_dir)

            database_swapped = _activate_database(
                migrated_database, target, rollback_dir, runtime_dir=runtime
            )
            if status:
                status.stage("final_check", "Проверяем установленную программу и БД...", 88)
            _run_installed_checks(target, target_schema, runtime_dir=runtime)
            _commit_rollback_manifest(target, rollback_dir)

            _remove_path(rollback_dir)
            logger.info(
                "Версия %s успешно установлена. Backup сохранён: %s",
                version,
                backup_dir,
            )
        except Exception:
            if status:
                status.stage("rollback", "Ошибка установки. Возвращаем предыдущую версию...", 96)
            database_rollback_ok = not database_swapped
            if database_swapped:
                try:
                    _rollback_database(target, rollback_dir, database_swapped, runtime_dir=runtime)
                    database_rollback_ok = not os.path.exists(
                        _to_extended_path(rollback_dir / "database" / "requests.db")
                    )
                except Exception:
                    database_rollback_ok = False
                    logger.exception("Ошибка отката БД")

            program_rollback_ok = not program_swapped
            if program_swapped:
                try:
                    _rollback_program(target, rollback_dir)
                    program_rollback_ok = True
                except Exception:
                    program_rollback_ok = False
                    logger.exception("Ошибка отката файлов программы")

            saved_database = rollback_dir / "database" / "requests.db"
            saved_db_left = os.path.isfile(_to_extended_path(saved_database))
            if database_rollback_ok and program_rollback_ok and not saved_db_left:
                _remove_path(rollback_dir)
                _restart_application(target)
                raise

            logger.critical(
                "Откат после сбоя обновления выполнен не полностью "
                "(database_rollback_ok=%s, program_rollback_ok=%s, saved_db_left=%s). "
                "Резервная копия сохранена в %s.",
                database_rollback_ok,
                program_rollback_ok,
                saved_db_left,
                rollback_dir,
            )
            raise InstallError(
                "Не удалось автоматически восстановить предыдущую версию программы после сбоя обновления. "
                f"Запустите {REPAIR_CMD_FILE} в папке с программой для восстановления."
            )
        finally:
            _remove_path(staging)

        try:
            _remove_path(package)
        except OSError:
            logger.debug("Не удалось удалить локальный пакет обновления", exc_info=True)
    finally:
        _release_repair_lock(install_lock)
        _release_repair_lock(runtime / "data" / "updates" / ".repair.lock")

    if status:
        status.stage("restart", "Установка завершена. Запускаем DocumentRegistry...", 98)
    try:
        subprocess.Popen([str(target / MAIN_EXE)], cwd=target, env=_subprocess_env(runtime))
    except OSError as error:
        # Installation has already passed the staged and installed self-checks.
        # Do not destroy the successful migrated state only because automatic
        # relaunch was blocked by Windows; the user can start the EXE manually.
        raise InstallError(
            f"Обновление установлено, но программу не удалось запустить автоматически: {error}"
        ) from error


def install_update(
    package: Path,
    target: Path,
    expected_sha256: str,
    version: str,
    parent_pid: int,
    expected_database_schema: int | None = None,
    *,
    rollback: bool = False,
    runtime_dir: Path | None = None,
) -> None:
    resolved_target = target.resolve(strict=False)
    resolved_runtime = _resolve_runtime_dir(resolved_target, runtime_dir)
    log_handler = _configure_logging(resolved_runtime)
    current_version = _target_version(resolved_target)
    is_rollback = bool(rollback) or _is_rollback_transition(current_version, version)
    status = UpdaterStatusReporter(
        resolved_target,
        version,
        rollback=is_rollback,
        runtime_dir=resolved_runtime,
    )
    try:
        _install_update_impl(
            package,
            resolved_target,
            expected_sha256,
            version,
            parent_pid,
            expected_database_schema,
            status,
            rollback=is_rollback,
            runtime_dir=resolved_runtime,
        )
        status.success(
            "Откат версии выполнен. Запускаем программу..."
            if status.rollback
            else "Обновление установлено. Запускаем программу..."
        )
        status.close(success=True)
    except Exception as error:
        logger.exception("Обновление завершилось ошибкой")
        status.failed(
            "Обновление не установлено. Предыдущая версия восстановлена. "
            + str(error)
        )
        status.close(success=False)
        raise
    finally:
        # Critical on Windows: release updater.log before callers/tests try to
        # remove or replace the application directory.
        _close_logging(log_handler)


def show_error(message: str) -> None:
    logger.error(message)
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                str(message),
                "DocumentRegistry — ошибка обновления",
                0x10,
            )
            return
        except Exception:
            pass
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


def show_info(message: str) -> None:
    logger.info(message)
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                str(message),
                "DocumentRegistry",
                0x40,
            )
            return
        except Exception:
            pass
    try:
        print(message)
    except Exception:
        pass


def _resolve_repair_target(target_arg: str | None) -> Path:
    if target_arg:
        return Path(target_arg).expanduser().resolve(strict=False)
    exe_dir = Path(sys.executable).resolve(strict=False).parent
    if exe_dir.name.lower() == UPDATER_DIR:
        return exe_dir.parent
    return exe_dir


def _make_repair_app_paths(target: Path):
    from app.app_paths import AppPaths

    return AppPaths(
        executable_dir=target,
        resources=target,
        runtime=target,
        data=target / "data",
        documents=target / "data" / "documents",
        backups=target / "backups",
        logs=target / "logs",
        paddle_cache=target / "data" / "paddle_cache",
        assets=target / "assets",
        models=target / "models",
    )


def _verify_existing_main_exe(target: Path) -> bool:
    main_exe = target / MAIN_EXE
    if not os.path.isfile(_to_extended_path(main_exe)):
        return False
    try:
        _run_executable(
            [str(main_exe), "--self-check"],
            cwd=target,
            target=target,
            label="Проверка целостности DocumentRegistry",
        )
        return True
    except InstallError:
        return False


def _ask_repair_action(target: Path, has_data: bool) -> int:
    data_note = (
        "База данных и документы в папке data сохранены и не пострадали."
        if has_data
        else "Ваши пользовательские папки (data, backups, models) затронуты не будут."
    )
    message = (
        f"Основной файл программы ({MAIN_EXE}) отсутствует или не прошёл проверку.\n\n"
        f"{data_note}\n\n"
        "• «Да» — скачать и переустановить актуальную версию программы с проверкой SHA-256;\n"
        "• «Нет» — открыть «Журнал защиты Windows», чтобы восстановить файл из карантина;\n"
        "• «Отмена» — выйти без изменений."
    )
    if os.name == "nt":
        try:
            return int(
                ctypes.windll.user32.MessageBoxW(
                    None,
                    message,
                    "DocumentRegistry — восстановление программы",
                    0x03 | 0x30,
                )
            )
        except Exception:
            pass
    return 6


def _open_windows_defender_history() -> None:
    if os.name == "nt":
        os.startfile("windowsdefender://threat")  # type: ignore[attr-defined]


_REPAIR_LOCK_TTL_SECONDS = 600.0


def _is_repair_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        synchronize = 0x00100000
        wait_timeout = 0x00000102
        invalid_handle = ctypes.c_void_p(-1).value
        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(synchronize, False, int(pid))
        if not handle or handle == invalid_handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _is_repair_lock_stale(lock_path: Path) -> bool:
    ext = _to_extended_path(lock_path)
    try:
        stat_res = os.stat(ext)
        mtime = float(stat_res.st_mtime)
    except OSError:
        return True

    pid = 0
    started_at = mtime
    try:
        raw = Path(ext).read_text(encoding="utf-8", errors="ignore").strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            pid = int(data.get("pid") or 0)
            started_at = float(data.get("started_at") or mtime)
        elif raw.isdigit():
            pid = int(raw)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass

    if (time.time() - started_at) >= _REPAIR_LOCK_TTL_SECONDS:
        return True
    if pid > 0 and not _is_repair_pid_alive(pid):
        return True
    return False


def _acquire_repair_lock(target: Path) -> Path | None:
    lock_path = target / "data" / "updates" / ".repair.lock"
    lock_ext = _to_extended_path(lock_path)
    os.makedirs(os.path.dirname(lock_ext), exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "started_at": time.time()}).encode("utf-8")

    for attempt in range(2):
        try:
            fd = os.open(lock_ext, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if attempt == 0 and _is_repair_lock_stale(lock_path):
                try:
                    os.unlink(lock_ext)
                except OSError:
                    return None
                continue
            return None
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return lock_path
    return None


def _release_repair_lock(lock_path: Path | None) -> None:
    if lock_path is None:
        return
    try:
        os.unlink(_to_extended_path(lock_path))
    except OSError:
        pass


def _confirm_repair_downgrade(current_version: str, target_version: str) -> bool:
    message = (
        f"На сервере обновлений сейчас доступна версия {target_version}, а у вас установлена "
        f"более новая {current_version}. Продолжить восстановление с откатом на {target_version}?"
    )
    if os.name == "nt":
        try:
            # MB_YESNO (0x04) | MB_ICONWARNING (0x30) | MB_SETFOREGROUND (0x10000) | MB_TOPMOST (0x40000)
            res = int(
                ctypes.windll.user32.MessageBoxW(
                    None,
                    message,
                    "DocumentRegistry — подтверждение отката",
                    0x04 | 0x30 | 0x10000 | 0x40000,
                )
            )
            return res == 6
        except Exception:
            pass
    return True


def run_repair(
    target: Path,
    source_dir: Path | None = None,
    runtime_dir: Path | None = None,
) -> int:
    resolved_target = target.resolve(strict=False)
    resolved_runtime = _resolve_runtime_dir(resolved_target, runtime_dir)
    try:
        if _recover_interrupted_rollback(resolved_target, runtime_dir=resolved_runtime):
            show_info("Восстановлена предыдущая работоспособная версия программы. Запускаем...")
            _restart_application(resolved_target)
            return 0
    except InstallError as error:
        logger.warning("Прерванный откат не удалось завершить автоматически (%s)", error)
    has_data = (
        os.path.isfile(_to_extended_path(resolved_runtime / DATABASE_RELATIVE))
        or os.path.isdir(_to_extended_path(resolved_runtime / "data" / "documents"))
    )
    if _verify_existing_main_exe(resolved_target):
        show_info("Программа DocumentRegistry исправна и готова к работе. Запускаем...")
        _restart_application(resolved_target)
        return 0

    choice = _ask_repair_action(resolved_target, has_data)
    if choice == 7:
        try:
            _open_windows_defender_history()
        except Exception as error:
            show_error(f"Не удалось открыть «Журнал защиты Windows»: {error}")
            return 1
        return 0
    if choice != 6:
        return 0

    lock_path = _acquire_repair_lock(resolved_runtime)
    if lock_path is None:
        show_info("Восстановление уже выполняется. Дождитесь завершения запущенной операции.")
        return 0

    current_version = _target_version(resolved_target)
    version_label = current_version if current_version and current_version != "unknown" else "восстановление"
    display: UpdaterDisplay | None = None
    hand_off_lock = False
    try:
        display = UpdaterDisplay(version_label, allow_cancel=True)
        display.start()
        display.update("Поиск актуальной версии программы...", 10)

        from app.update_service import UpdateDownloadCancelled, UpdateService

        service = UpdateService(_make_repair_app_paths(resolved_target))
        info = service.fetch_latest_release(source_dir)
        if display.is_cancelled():
            logger.info("Восстановление отменено пользователем при поиске версии")
            return 0

        is_rollback = bool(
            current_version
            and current_version != "unknown"
            and _is_rollback_transition(current_version, info.version)
        )
        if is_rollback and not _confirm_repair_downgrade(current_version, info.version):
            return 0

        display.version = info.version
        initial_total_mb = max(0.0, float(info.size_bytes or 0) / (1024 * 1024))
        display.update(
            f"Скачивание v{info.version}: 0.0 / {initial_total_mb:.1f} МБ (0%) — закройте окно для отмены",
            20,
        )

        last_pct = [-1]

        def _on_progress(downloaded: int, total: int) -> None:
            total_bytes = max(1, int(total or info.size_bytes or 1))
            done_bytes = max(0, int(downloaded))
            pct = max(0, min(100, int(round(done_bytes * 100.0 / total_bytes))))
            bar_pct = 20 + int(pct * 0.65)
            if pct != last_pct[0]:
                last_pct[0] = pct
                done_mb = done_bytes / (1024 * 1024)
                total_mb = total_bytes / (1024 * 1024)
                display.update(
                    f"Скачивание v{info.version}: {done_mb:.1f} / {total_mb:.1f} МБ ({pct}%) — закройте окно для отмены",
                    bar_pct,
                )

        try:
            package = service.prepare_update(
                info,
                progress=_on_progress,
                should_cancel=display.is_cancelled,
            )
        except UpdateDownloadCancelled:
            logger.info("Скачивание восстановления отменено пользователем")
            return 0
        if display.is_cancelled():
            logger.info("Восстановление отменено пользователем после загрузки пакета")
            return 0

        display.update("Подготовка модуля установки...", 90)
        bootstrap_updater = service._prepare_bootstrap_updater(package, info, rollback=is_rollback)
        if display.is_cancelled():
            logger.info("Восстановление отменено пользователем перед запуском установки")
            shutil.rmtree(bootstrap_updater.parent, ignore_errors=True)
            return 0
        command = [
            str(bootstrap_updater),
            "--install",
            str(Path(package).resolve(strict=False)),
            "--target",
            str(resolved_target),
            "--expected-sha256",
            info.sha256,
            "--version",
            info.version,
            "--database-schema",
            str(info.database_schema),
            "--pid",
            str(os.getpid()),
        ]
        if is_rollback:
            command.append("--rollback")
        display.update("Запуск модуля установки...", 98)
        try:
            proc = subprocess.Popen(command, cwd=bootstrap_updater.parent)
            child_pid = getattr(proc, "pid", None)
            if isinstance(child_pid, int) and child_pid > 0:
                try:
                    with open(_to_extended_path(lock_path), "w", encoding="utf-8") as lf:
                        json.dump({"pid": child_pid, "started_at": time.time()}, lf)
                    hand_off_lock = True
                except OSError:
                    pass
        except OSError as error:
            if _is_av_block_error(error):
                raise InstallError(_AV_BLOCK_MESSAGE) from error
            raise
        return 0
    finally:
        if display is not None:
            try:
                display.close()
            except Exception:
                pass
        if not hand_off_lock:
            _release_repair_lock(lock_path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--ui-test", action="store_true")
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--install")
    parser.add_argument("--target")
    parser.add_argument("--runtime-dir")
    parser.add_argument("--source-dir")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--version")
    parser.add_argument("--database-schema", type=int)
    parser.add_argument("--pid", type=int, default=0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_check:
        return 0

    if args.ui_test:
        version = str(args.version or "test")
        display = UpdaterDisplay(version)
        if not display.start():
            show_error("Не удалось показать окно установки: " + (display.error or "неизвестная ошибка"))
            return 3
        for message, progress, delay in (
            ("Проверка окна установки...", 12, 0.45),
            ("Проверяем пакет обновления...", 28, 0.45),
            ("Создаём резервную копию...", 48, 0.45),
            ("Устанавливаем новую версию программы...", 72, 0.55),
            ("Проверяем установленную версию...", 90, 0.45),
            ("Тест окна установки завершён.", 100, 0.8),
        ):
            display.update(message, progress)
            time.sleep(delay)
        display.close(delay_seconds=0.4)
        return 0

    if args.repair:
        try:
            source_dir = Path(args.source_dir).expanduser() if args.source_dir else None
            rdir = Path(args.runtime_dir).expanduser() if args.runtime_dir else None
            return run_repair(_resolve_repair_target(args.target), source_dir=source_dir, runtime_dir=rdir)
        except Exception as error:
            show_error(f"Не удалось восстановить программу: {error}")
            return 1

    required = (args.install, args.target, args.expected_sha256, args.version)
    if not all(required):
        # Self-healing: if someone launched updater directly or by double-clicking it
        target_dir = Path(sys.executable).resolve().parent
        if target_dir.name.lower() == "updater":
            target_dir = target_dir.parent
        try:
            if _recover_interrupted_rollback(target_dir):
                show_info("Восстановлена предыдущая работоспособная версия программы. Запускаем...")
                _restart_application(target_dir)
                return 0
        except InstallError as error:
            show_error(str(error))
            return 1
        show_error("Не заданы обязательные параметры установки обновления.")
        return 2

    requested_version = str(args.version or "").strip()
    if requested_version != str(UPDATER_VERSION):
        req_tuple = _parse_version_tuple(requested_version)
        upd_tuple = _parse_version_tuple(str(UPDATER_VERSION))
        is_valid_rollback = bool(
            args.rollback
            and req_tuple is not None
            and (upd_tuple is None or req_tuple <= upd_tuple)
        )
        if not is_valid_rollback:
            show_error(
                "Версия updater не совпадает с версией пакета: "
                f"updater={UPDATER_VERSION}, package={requested_version}. Установка отменена."
            )
            return 4

    try:
        rdir = Path(args.runtime_dir).expanduser() if args.runtime_dir else None
        install_update(
            Path(args.install),
            Path(args.target),
            str(args.expected_sha256),
            str(args.version),
            int(args.pid or 0),
            args.database_schema,
            rollback=bool(args.rollback),
            runtime_dir=rdir,
        )
        return 0
    except Exception as error:
        show_error(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
