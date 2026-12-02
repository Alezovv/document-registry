# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import re

from PyInstaller.utils.hooks import collect_dynamic_libs
try:
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VSVersionInfo,
        VarFileInfo,
        VarStruct,
    )
except ImportError:
    from PyInstaller.utils.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VSVersionInfo,
        VarFileInfo,
        VarStruct,
    )

PACKAGING_DIR = Path(SPECPATH)
ROOT = PACKAGING_DIR.parent
ASSETS = ROOT / "assets"
ICON = ASSETS / "app_icon.ico"


def _read_app_version(root_dir: Path) -> tuple[str, tuple[int, int, int, int]]:
    init_file = root_dir / "app" / "__init__.py"
    version_text = "1.0.0"
    if init_file.is_file():
        content = init_file.read_text(encoding="utf-8")
        match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', content)
        if match:
            version_text = match.group(1).strip()
    parts = re.findall(r"\d+", version_text)
    nums = [int(p) for p in parts[:4]]
    while len(nums) < 4:
        nums.append(0)
    return version_text, (nums[0], nums[1], nums[2], nums[3])


APP_VERSION, APP_VERSION_TUPLE = _read_app_version(ROOT)


def _make_version_info(file_description: str, original_filename: str, internal_name: str):
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=APP_VERSION_TUPLE,
            prodvers=APP_VERSION_TUPLE,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "DocumentRegistry"),
                            StringStruct("FileDescription", file_description),
                            StringStruct("FileVersion", APP_VERSION),
                            StringStruct("InternalName", internal_name),
                            StringStruct("OriginalFilename", original_filename),
                            StringStruct("ProductName", "DocumentRegistry"),
                            StringStruct("ProductVersion", APP_VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )


main_version_info = _make_version_info(
    "DocumentRegistry — Реестр входящих запросов",
    "DocumentRegistry.exe",
    "DocumentRegistry",
)
updater_version_info = _make_version_info(
    "DocumentRegistry Updater",
    "DocumentRegistryUpdater.exe",
    "DocumentRegistryUpdater",
)

# Main portable application (onedir). External OCR weights/configs stay outside
# the executable bundle and are copied by build.ps1.
main_datas = []
if ASSETS.is_dir():
    main_datas.append((str(ASSETS), "assets"))

# Direct ONNX Runtime libraries required for PP-OCRv5 inference without PaddleX.
main_binaries = collect_dynamic_libs("onnxruntime")

main_hiddenimports = [
    "onnxruntime",
    "cv2",
    "numpy",
    "pymupdf",
    "fitz",
    "pyclipper",
    "yaml",
    "openpyxl",
    "PySide6.QtSvg",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "app.onnx_ocr_engine",
]
if (ROOT / "app" / "update_config_local.py").is_file():
    main_hiddenimports.append("app.update_config_local")

main_excludes = [
    "paddleocr",
    "paddlex",
    "paddle",
    "paddle.fluid",
    "paddle.inference",
    "paddle.base",
    "paddle.nn",
    "shapely",
    "torch",
    "torchvision",
    "torchaudio",
    "tensorflow",
    "langchain",
    "pytest",
    "benchmarks",
    "tests",
    "tools",
    "gold",
]

main_a = Analysis(
    [str(ROOT / "app" / "main.py")],
    pathex=[str(ROOT)],
    binaries=main_binaries,
    datas=main_datas,
    hiddenimports=main_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=main_excludes,
    noarchive=False,
)
main_pyz = PYZ(main_a.pure)

main_exe = EXE(
    main_pyz,
    main_a.scripts,
    [],
    exclude_binaries=True,
    name="DocumentRegistry",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.is_file() else None,
    version=main_version_info,
)

main_coll = COLLECT(
    main_exe,
    main_a.binaries,
    main_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DocumentRegistry",
)

# Small standalone updater. It uses only the Python standard library and is built
# as onefile so it can keep running after DocumentRegistry.exe and its _internal
# directory are replaced.
updater_hiddenimports = []
if (ROOT / "app" / "update_config_local.py").is_file():
    updater_hiddenimports.append("app.update_config_local")

updater_a = Analysis(
    [str(ROOT / "app" / "updater_main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=updater_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PySide6", "paddleocr", "paddlex", "paddle", "onnxruntime", "numpy", "openpyxl"],
    noarchive=False,
)
updater_pyz = PYZ(updater_a.pure)

updater_exe = EXE(
    updater_pyz,
    updater_a.scripts,
    updater_a.binaries,
    updater_a.datas,
    [],
    name="DocumentRegistryUpdater",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.is_file() else None,
    version=updater_version_info,
)
