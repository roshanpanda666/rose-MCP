"""Persistent in-process OCR workers: libtesseract through ctypes, loaded once and reused for every frame.

Spawning the tesseract CLI per call costs a process start, a PNG encode and a reload of the language model
(~100 ms each time). A worker keeps one TessBaseAPI per page-segmentation mode alive and hands it raw 8-bit
grayscale pixels straight from Pillow. psm 11 (sparse text) and psm 3 (page layout) are separate workers, so
both passes over one frame run side by side (ctypes releases the GIL during the C call).

OMP_THREAD_LIMIT=1 is set before the library loads: two passes in parallel with OpenMP's own threads
oversubscribe the CPU badly. If libtesseract can't be loaded, `available()` is False and callers fall back to
the CLI. Nothing is written to disk; tesseract's own debug output goes to /dev/null.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import os
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

_LIB_NAMES = ("libtesseract.so.5", "libtesseract.so", ctypes.util.find_library("tesseract") or "")
_lib = None
_lib_lock = threading.Lock()
_lib_failed = False


def _load():
    global _lib, _lib_failed
    with _lib_lock:
        if _lib is not None or _lib_failed:
            return _lib
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # read by OpenMP when the library initialises
        for name in _LIB_NAMES:
            if not name:
                continue
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue
        else:
            _lib_failed = True
            return None
        vp, cp, ci = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        lib.TessBaseAPICreate.restype = vp
        lib.TessBaseAPIInit3.argtypes = [vp, cp, cp]
        lib.TessBaseAPIInit3.restype = ci
        lib.TessBaseAPISetVariable.argtypes = [vp, cp, cp]
        lib.TessBaseAPISetPageSegMode.argtypes = [vp, ci]
        lib.TessBaseAPISetImage.argtypes = [vp, cp, ci, ci, ci, ci]
        lib.TessBaseAPISetSourceResolution.argtypes = [vp, ci]
        lib.TessBaseAPIGetTsvText.argtypes = [vp, ci]
        lib.TessBaseAPIGetTsvText.restype = vp
        lib.TessDeleteText.argtypes = [vp]
        lib.TessBaseAPIClear.argtypes = [vp]
        lib.TessBaseAPIEnd.argtypes = [vp]
        lib.TessBaseAPIDelete.argtypes = [vp]
        _lib = lib
        return lib


def available() -> bool:
    return _load() is not None


class Worker:
    """One TessBaseAPI for one page-segmentation mode. Thread-safe (one frame at a time)."""

    def __init__(self, psm: int, lang: str = "eng"):
        self.psm, self.lang = psm, lang
        self._api = None
        self._lock = threading.Lock()
        self.runs = 0

    def _ensure(self):
        if self._api is not None:
            return self._api
        lib = _load()
        if lib is None:
            raise RuntimeError("libtesseract is not available")
        api = lib.TessBaseAPICreate()
        if lib.TessBaseAPIInit3(api, None, self.lang.encode()) != 0:
            lib.TessBaseAPIDelete(api)
            raise RuntimeError(f"tesseract has no '{self.lang}' language data")
        lib.TessBaseAPISetVariable(api, b"debug_file", b"/dev/null")
        lib.TessBaseAPISetPageSegMode(api, self.psm)
        self._api = api
        return api

    def tsv(self, gray: PILImage, dpi: int = 96) -> str:
        """Tesseract TSV for an 8-bit grayscale ("L") image."""
        if gray.mode != "L":
            gray = gray.convert("L")
        data = gray.tobytes()
        with self._lock:
            api = self._ensure()
            lib = _lib
            lib.TessBaseAPISetImage(api, data, gray.width, gray.height, 1, gray.width)
            lib.TessBaseAPISetSourceResolution(api, dpi)
            ptr = lib.TessBaseAPIGetTsvText(api, 0)
            try:
                text = ctypes.string_at(ptr).decode(errors="replace") if ptr else ""
            finally:
                if ptr:
                    lib.TessDeleteText(ptr)
                lib.TessBaseAPIClear(api)
            self.runs += 1
        # The C API's TSV has no header row and no level-1 page row on some builds: add the page row so the
        # parser always knows the image size.
        if not text.startswith("1\t"):
            text = f"1\t1\t0\t0\t0\t0\t0\t0\t{gray.width}\t{gray.height}\t-1\t\n" + text
        return text

    def close(self) -> None:
        with self._lock:
            if self._api is not None and _lib is not None:
                _lib.TessBaseAPIEnd(self._api)
                _lib.TessBaseAPIDelete(self._api)
            self._api = None


_workers: dict[int, Worker] = {}
_workers_lock = threading.Lock()


def worker(psm: int) -> Worker:
    with _workers_lock:
        w = _workers.get(psm)
        if w is None:
            w = _workers[psm] = Worker(psm)
        return w


@atexit.register
def _close_all() -> None:
    for w in list(_workers.values()):
        try:
            w.close()
        except Exception:
            pass
