from __future__ import annotations

from dataclasses import dataclass
import ctypes
import json
import os
import platform
from pathlib import Path

_GIB = 1024 ** 3
VALID_PERFORMANCE_MODES = {"economy", "auto", "performance"}
PERFORMANCE_MODE_LABELS = {
    "economy": "Экономный",
    "auto": "Авто",
    "performance": "Производительный",
}


def normalize_performance_mode(value: str | None) -> str:
    value = str(value or "auto").strip().lower()
    return value if value in VALID_PERFORMANCE_MODES else "auto"


@dataclass(frozen=True, slots=True)
class ResourceProfile:
    name: str
    logical_cpus: int
    total_ram_gb: float
    worker_threads: int
    ocr_dpi: int
    retry_dpi: int
    max_image_width: int
    max_image_height: int
    performance_mode: str = "auto"
    _memory_efficient_override: bool | None = None

    @property
    def performance_mode_label(self) -> str:
        return PERFORMANCE_MODE_LABELS.get(self.performance_mode, "Авто")

    @property
    def memory_efficient_ocr(self) -> bool:
        """Whether ONNX should avoid retaining large transient memory arenas.

        A nominal 16 GB machine often reports 15.x GiB to Windows, so the
        threshold intentionally sits well below 16. The OCR model itself always
        stays warm; only allocator caches are affected.
        """
        if self._memory_efficient_override is not None:
            return self._memory_efficient_override
        return self.total_ram_gb <= 0 or self.total_ram_gb < 12

    @property
    def economy_memory_policy(self) -> bool:
        """Use the strict <=1 GB memory policy for Economy or very small PCs."""
        nominal = _nominal_ram_gb(self.total_ram_gb)
        return self.performance_mode == "economy" or (
            self.performance_mode == "auto" and nominal > 0 and nominal <= 4
        )

    @property
    def memory_budget_mb(self) -> int:
        return 1024 if self.economy_memory_policy else 0

    @property
    def summary(self) -> str:
        memory_mode = "оптимизированная память" if self.memory_efficient_ocr else "быстрый кэш RAM"
        budget = " · бюджет RAM ~1 ГБ" if self.economy_memory_policy else ""
        return (
            f"{self.performance_mode_label} · {self.name}: CPU {self.logical_cpus} потоков, "
            f"RAM {self.total_ram_gb:.1f} ГБ, OCR {self.worker_threads} поток(а), "
            f"{self.ocr_dpi}/{self.retry_dpi} DPI · {memory_mode}{budget}"
        )


def detect_physical_cpu_count(logical_cpus: int | None = None) -> int:
    """Return physical CPU core count without requiring psutil."""
    fallback = max(1, int(logical_cpus or os.cpu_count() or 1))
    try:
        if platform.system() == "Windows":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            func = getattr(kernel32, "GetLogicalProcessorInformationEx", None)
            if func is not None:
                from ctypes import wintypes

                length = wintypes.DWORD(0)
                func.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
                func.restype = wintypes.BOOL
                func(0, None, ctypes.byref(length))
                if length.value > 0:
                    buf = (ctypes.c_ubyte * int(length.value))()
                    if func(0, ctypes.byref(buf), ctypes.byref(length)):
                        cores = 0
                        offset = 0
                        limit = int(length.value)
                        while offset + 8 <= limit:
                            relationship = ctypes.c_uint32.from_buffer(buf, offset).value
                            size = ctypes.c_uint32.from_buffer(buf, offset + 4).value
                            if size <= 0 or offset + size > limit:
                                break
                            if relationship == 0:
                                cores += 1
                            offset += size
                        if cores > 0:
                            return cores
    except Exception:
        pass
    return fallback


def resolve_direct_onnx_workers(available_cores: int, mode: str) -> tuple[int, int]:
    """Return default (intra_op_threads, rec_workers) for DirectOnnxOcrEngine."""
    cores = max(1, int(available_cores or 1))
    norm_mode = normalize_performance_mode(mode)
    if norm_mode == "economy" or cores <= 2:
        return 1, 1
    if norm_mode == "performance":
        if cores >= 6:
            return 2, 2
        if cores >= 4:
            return 1, 2
        return 1, 1
    if cores >= 4:
        return 1, 2
    return 1, 1


def effective_rec_workers(available_cores: int, mode: str) -> int:
    """Return runtime rec_workers honoring DOCUMENT_REGISTRY_DIRECT_ONNX_REC_WORKERS."""
    raw = os.environ.get("DOCUMENT_REGISTRY_DIRECT_ONNX_REC_WORKERS", "").strip()
    if raw:
        try:
            return max(1, min(4, int(raw)))
        except ValueError:
            pass
    _cpu_threads, rec_workers = resolve_direct_onnx_workers(available_cores, mode)
    return rec_workers


def detect_total_memory_bytes() -> int:
    """Return total physical memory without requiring psutil."""
    try:
        if platform.system() == "Windows":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            state = MEMORYSTATUSEX()
            state.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
                return int(state.ullTotalPhys)
        elif hasattr(os, "sysconf"):
            pages = int(os.sysconf("SC_PHYS_PAGES"))
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            return pages * page_size
    except (AttributeError, OSError, ValueError):
        pass
    return 0


def _nominal_ram_gb(actual_gib: float) -> float:
    """Map OS-reported RAM to common nominal capacities for profile thresholds."""
    if actual_gib <= 0:
        return 0.0
    for tier in (4, 8, 16, 32, 64, 128):
        if tier * 0.90 <= actual_gib <= tier * 1.10:
            return float(tier)
    return actual_gib


def _auto_profile(logical_cpus: int, ram_gb: float) -> tuple[str, int, int, int, int, int]:
    nominal = _nominal_ram_gb(ram_gb)
    if logical_cpus <= 2:
        return "Экономный", 1, 125, 160, 1700, 2400
    if nominal and nominal <= 4:
        threads = 2 if logical_cpus >= 4 else 1
        return "Экономный", threads, 125, 160, 1700, 2400
    if logical_cpus <= 4 or (nominal and nominal < 8):
        threads = 2 if logical_cpus >= 4 else 1
        return "Сбалансированный", threads, 140, 180, 2000, 2850
    if logical_cpus <= 8 or (nominal and nominal < 12):
        return "Производительный", 2, 155, 200, 2400, 3400
    # 16 GB laptops deliberately keep two OCR threads in Auto to preserve
    # responsiveness for browsers/office apps. Performance mode can raise it.
    if nominal and nominal < 24:
        return "Производительный", 2, 155, 200, 2400, 3400
    if logical_cpus <= 16 or (nominal and nominal < 32):
        return "Ускоренный", 3, 165, 210, 2800, 3900
    return "Максимальный", 4, 175, 220, 3200, 4400


def choose_profile(
    logical_cpus: int,
    total_ram_bytes: int,
    performance_mode: str = "auto",
) -> ResourceProfile:
    logical_cpus = max(1, int(logical_cpus or 1))
    ram_gb = max(0.0, float(total_ram_bytes or 0) / _GIB)
    mode = normalize_performance_mode(performance_mode)

    name, threads, dpi, retry_dpi, max_width, max_height = _auto_profile(logical_cpus, ram_gb)
    nominal = _nominal_ram_gb(ram_gb)

    if mode == "economy":
        # Economy changes concurrency, allocator/cache behavior and model lifetime,
        # not OCR quality. Keep the same DPI/image limits Auto selected for this
        # hardware; very small PCs already receive a conservative Auto profile.
        threads = 1
        memory_override = True
    elif mode == "performance":
        # Use more concurrency but always leave headroom for the OS and other apps.
        threads = min(4, logical_cpus - 1 if logical_cpus > 1 else 1, max(2, threads + 1))
        memory_override = False if nominal >= 8 else True
    else:
        memory_override = None

    return ResourceProfile(
        name,
        logical_cpus,
        ram_gb,
        max(1, threads),
        dpi,
        retry_dpi,
        max_width,
        max_height,
        mode,
        memory_override,
    )


def detect_resource_profile(performance_mode: str = "auto") -> ResourceProfile:
    return choose_profile(
        os.cpu_count() or 1,
        detect_total_memory_bytes(),
        performance_mode,
    )


def load_performance_mode(settings_file: str | Path) -> str:
    """Read only the lightweight performance-mode setting before heavy imports."""
    try:
        payload = json.loads(Path(settings_file).read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict):
            return normalize_performance_mode(payload.get("performance_mode"))
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return "auto"


def configure_process_environment(profile: ResourceProfile) -> None:
    threads = str(max(1, profile.worker_threads))
    for variable in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ[variable] = threads

    os.environ["DOCUMENT_REGISTRY_PERFORMANCE_MODE"] = profile.performance_mode
    os.environ["DOCUMENT_REGISTRY_RESOURCE_PROFILE"] = profile.name
    os.environ["DOCUMENT_REGISTRY_OCR_THREADS"] = threads
    os.environ["DOCUMENT_REGISTRY_OCR_DPI"] = str(profile.ocr_dpi)
    os.environ["DOCUMENT_REGISTRY_OCR_RETRY_DPI"] = str(profile.retry_dpi)
    os.environ["DOCUMENT_REGISTRY_OCR_MAX_WIDTH"] = str(profile.max_image_width)
    os.environ["DOCUMENT_REGISTRY_OCR_MAX_HEIGHT"] = str(profile.max_image_height)
    os.environ["DOCUMENT_REGISTRY_OCR_MEMORY_EFFICIENT"] = "1" if profile.memory_efficient_ocr else "0"
    os.environ["DOCUMENT_REGISTRY_ECONOMY_MEMORY_POLICY"] = "1" if profile.economy_memory_policy else "0"
    os.environ["DOCUMENT_REGISTRY_MEMORY_BUDGET_MB"] = str(profile.memory_budget_mb)
    os.environ.setdefault("ORT_LOGGING_LEVEL", "3")


def resource_profile_from_environment() -> ResourceProfile:
    mode = normalize_performance_mode(os.environ.get("DOCUMENT_REGISTRY_PERFORMANCE_MODE", "auto"))
    detected = detect_resource_profile(mode)

    def env_int(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, default)))
        except (TypeError, ValueError):
            return default

    memory_env = os.environ.get("DOCUMENT_REGISTRY_OCR_MEMORY_EFFICIENT")
    memory_override = None if memory_env is None else memory_env == "1"
    return ResourceProfile(
        os.environ.get("DOCUMENT_REGISTRY_RESOURCE_PROFILE", detected.name),
        detected.logical_cpus,
        detected.total_ram_gb,
        env_int("DOCUMENT_REGISTRY_OCR_THREADS", detected.worker_threads),
        env_int("DOCUMENT_REGISTRY_OCR_DPI", detected.ocr_dpi),
        env_int("DOCUMENT_REGISTRY_OCR_RETRY_DPI", detected.retry_dpi),
        env_int("DOCUMENT_REGISTRY_OCR_MAX_WIDTH", detected.max_image_width),
        env_int("DOCUMENT_REGISTRY_OCR_MAX_HEIGHT", detected.max_image_height),
        mode,
        memory_override,
    )
