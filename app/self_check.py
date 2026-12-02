from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib
import json
from pathlib import Path
import tempfile
from typing import Iterable

from app.app_paths import AppPaths, ensure_runtime_directories, get_app_paths


@dataclass(slots=True)
class CheckItem:
    name: str
    ok: bool
    details: str


@dataclass(slots=True)
class SelfCheckResult:
    ok: bool
    items: list[CheckItem]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "items": [asdict(item) for item in self.items],
        }


REQUIRED_IMPORTS: tuple[tuple[str, str], ...] = (
    ("PySide6", "GUI"),
    ("PySide6.QtSvg", "Qt SVG"),
    ("PySide6.QtPdf", "Qt PDF"),
    ("PySide6.QtPdfWidgets", "Qt PDF Widgets"),
    ("numpy", "NumPy"),
    ("cv2", "OpenCV"),
    ("pymupdf", "PyMuPDF"),
    ("onnxruntime", "ONNX Runtime"),
    ("pyclipper", "PyClipper"),
    ("yaml", "PyYAML"),
    ("openpyxl", "Excel export"),
)


def _check_svg_render() -> CheckItem:
    try:
        from PySide6.QtCore import QByteArray, QRectF
        from PySide6.QtGui import QImage, QPainter
        from PySide6.QtSvg import QSvgRenderer

        svg_data = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
            b'<rect x="2" y="2" width="12" height="12" fill="#2563EB"/>'
            b"</svg>"
        )
        renderer = QSvgRenderer(QByteArray(svg_data))
        if not renderer.isValid():
            return CheckItem("qt:svg_render", False, "QSvgRenderer invalid")
        image = QImage(16, 16, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        renderer.render(painter, QRectF(0, 0, 16, 16))
        painter.end()
        has_pixels = any(image.pixelColor(8, 8).getRgb()[:3])
        return CheckItem(
            "qt:svg_render",
            bool(has_pixels),
            "QtSvg rasterization OK" if has_pixels else "QtSvg produced empty image",
        )
    except Exception as error:
        return CheckItem("qt:svg_render", False, f"QtSvg render failed: {error}")


def _check_imports(imports: Iterable[tuple[str, str]]) -> list[CheckItem]:
    items: list[CheckItem] = []
    for module_name, label in imports:
        try:
            module = importlib.import_module(module_name)
            version = getattr(module, "__version__", "")
            details = f"{label} доступен" + (f" ({version})" if version else "")
            items.append(CheckItem(f"import:{module_name}", True, details))
        except Exception as error:
            items.append(CheckItem(f"import:{module_name}", False, f"{label}: {error}"))
    return items


_LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
_MIN_ONNX_BYTES = 10 * 1024


def _validate_model_file(model_file: Path) -> tuple[bool, str]:
    """Validate existence and (for .onnx weights) non-LFS / minimum byte size."""
    if not model_file.is_file():
        return False, str(model_file)
    if model_file.suffix.lower() == ".onnx":
        try:
            size = model_file.stat().st_size
            with model_file.open("rb") as handle:
                header = handle.read(len(_LFS_POINTER_PREFIX))
        except OSError as error:
            return False, f"{model_file}: {error}"
        if header.startswith(_LFS_POINTER_PREFIX):
            return False, f"{model_file}: Git LFS pointer instead of model weights ({size} bytes)"
        if size <= _MIN_ONNX_BYTES:
            return False, f"{model_file}: ONNX file too small ({size} <= {_MIN_ONNX_BYTES} bytes)"
    return True, str(model_file)


def perform_self_check(
    paths: AppPaths | None = None,
    *,
    check_imports: bool = True,
) -> SelfCheckResult:
    """Validate a frozen/portable installation without starting the GUI or OCR model.

    The check is intentionally read/lightweight: it imports packaged dependencies
    and verifies local model files, but it never initializes PaddleOCR inference.
    """
    paths = ensure_runtime_directories(paths or get_app_paths())
    items: list[CheckItem] = []

    try:
        with tempfile.NamedTemporaryFile(
            dir=paths.runtime,
            prefix=".registry_selfcheck_",
            delete=True,
        ):
            pass
        items.append(CheckItem("runtime:writable", True, str(paths.runtime)))
    except OSError as error:
        items.append(CheckItem("runtime:writable", False, f"{paths.runtime}: {error}"))

    icon = paths.assets / "app_icon.png"
    items.append(CheckItem("asset:icon", icon.is_file(), str(icon)))

    models_root = paths.models / "paddle" / "official_models"
    required_models = (
        models_root / "PP-OCRv5_mobile_det_onnx" / "inference.onnx",
        models_root / "PP-OCRv5_mobile_det_onnx" / "inference.yml",
        models_root / "eslav_PP-OCRv5_mobile_rec_onnx" / "inference.onnx",
        models_root / "eslav_PP-OCRv5_mobile_rec_onnx" / "inference.yml",
    )
    for model_file in required_models:
        model_ok, model_details = _validate_model_file(model_file)
        items.append(
            CheckItem(
                f"model:{model_file.parent.name}:{model_file.name}",
                model_ok,
                model_details,
            )
        )

    if check_imports:
        items.extend(_check_imports(REQUIRED_IMPORTS))
        items.append(_check_svg_render())

    return SelfCheckResult(ok=all(item.ok for item in items), items=items)



def perform_ocr_runtime_self_check(paths: AppPaths | None = None) -> SelfCheckResult:
    """Initialize the real OCR engine without processing a document.

    This is intentionally separate from the lightweight self-check because it
    loads ONNX OCR models and verifies PyMuPDF store shrinkage before a
    release ZIP is created.
    """
    paths = ensure_runtime_directories(paths or get_app_paths())
    items: list[CheckItem] = []
    try:
        import numpy as np
        from app.ocr import OCR

        engine = OCR()._get_engine()
        engine_name = type(engine).__name__ if engine is not None else "None"
        items.append(
            CheckItem(
                "ocr:runtime",
                engine is not None,
                f"OCR runtime initialized ({engine_name})",
            )
        )
        if engine is not None:
            smoke_image = np.full((64, 160, 3), 255, dtype=np.uint8)
            smoke_result = engine.predict(smoke_image)
            items.append(
                CheckItem(
                    "ocr:smoke_predict",
                    smoke_result is not None,
                    "OCR smoke predict succeeded",
                )
            )
    except Exception as error:
        items.append(CheckItem("ocr:runtime", False, str(error)))
        return SelfCheckResult(ok=False, items=items)

    try:
        import pymupdf

        tools = getattr(pymupdf, "TOOLS", None)
        shrink = getattr(tools, "store_shrink", None)
        shrink_ok = callable(shrink)
        items.append(
            CheckItem(
                "pymupdf:store_shrink",
                shrink_ok,
                "pymupdf.TOOLS.store_shrink available" if shrink_ok else "pymupdf.TOOLS.store_shrink missing",
            )
        )
    except Exception as error:
        items.append(CheckItem("pymupdf:store_shrink", False, str(error)))

    return SelfCheckResult(ok=all(item.ok for item in items), items=items)



def perform_ner_runtime_self_check(paths: AppPaths | None = None) -> SelfCheckResult:
    """Force-load the optional ONNX NER model when it is installed.

    A missing model is not an application failure because heuristic NER is a
    supported fallback. When model files are present, however, this check runs
    a real ONNX inference so frozen-build dependency problems are caught before
    publishing.
    """
    paths = ensure_runtime_directories(paths or get_app_paths())
    items: list[CheckItem] = []
    try:
        from app.ner_onnx import OnnxRussianNerEngine
        from app.ner_runtime import default_ner_model_dir

        model_dir = default_ner_model_dir(paths.models)
        if not OnnxRussianNerEngine.required_files_present(model_dir):
            items.append(CheckItem(
                "ner:runtime",
                True,
                f"ML NER model is not installed; heuristic fallback will be used ({model_dir})",
            ))
            return SelfCheckResult(ok=True, items=items)

        for onnx_candidate in sorted(model_dir.glob("*.onnx")):
            onnx_ok, onnx_details = _validate_model_file(onnx_candidate)
            if not onnx_ok:
                items.append(CheckItem("ner:runtime", False, onnx_details))
                return SelfCheckResult(ok=False, items=items)

        engine = OnnxRussianNerEngine(model_dir)
        sample = "Иванов Иван Иванович находится в Москве."
        entities = engine.extract(sample, [{
            "text": sample,
            "x1": 10, "y1": 10, "x2": 900, "y2": 40,
            "page_width": 1000, "page_height": 1400,
            "confidence": 0.99, "page_index": 0,
        }])
        metrics = engine.last_metrics
        items.append(CheckItem(
            "ner:runtime",
            True,
            "ONNX NER initialized and inference completed "
            f"({metrics.get('model', '')}, {metrics.get('inference_ms', 0)} ms, entities={len(entities)})",
        ))
    except Exception as error:
        items.append(CheckItem("ner:runtime", False, str(error)))
    return SelfCheckResult(ok=all(item.ok for item in items), items=items)

def write_self_check_report(result: SelfCheckResult, output: str | Path) -> Path:
    target = Path(output).expanduser().resolve(strict=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target
