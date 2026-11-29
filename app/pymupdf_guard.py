from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import threading

PYMUPDF_LOCK = threading.RLock()
_ACTIVE_DOCUMENTS = 0


def shrink_pymupdf_store() -> bool:
    """Release MuPDF's global native store cache when no documents remain open."""
    with PYMUPDF_LOCK:
        try:
            import pymupdf

            tools = getattr(pymupdf, "TOOLS", None)
            shrink = getattr(tools, "store_shrink", None)
            if callable(shrink):
                shrink(100)
                return True
        except Exception:
            pass
        return False


@contextmanager
def pymupdf_call():
    """Serialize direct PyMuPDF C calls across worker and GUI threads."""
    with PYMUPDF_LOCK:
        yield


@contextmanager
def open_pymupdf_document(path: str | Path):
    """Open a PyMuPDF document safely and shrink global store when last doc closes."""
    global _ACTIVE_DOCUMENTS
    import pymupdf

    with PYMUPDF_LOCK:
        document = pymupdf.open(str(path))
        _ACTIVE_DOCUMENTS += 1
    try:
        yield document
    finally:
        with PYMUPDF_LOCK:
            try:
                document.close()
            finally:
                _ACTIVE_DOCUMENTS = max(0, _ACTIVE_DOCUMENTS - 1)
                if _ACTIVE_DOCUMENTS == 0:
                    shrink_pymupdf_store()
