"""OCR bridge (PP-OCRv6 CPU via onnxruntime) for scanned PDFs / images.

The engine lives in ``app.utils.ocr_v6`` and its ONNX models in
``app/models/ocr_v6``.  Imports are lazy so text-only deployments and unit
tests keep running when the OCR extras are not installed.
"""

from __future__ import annotations

import os
import threading
from functools import lru_cache
from typing import Any

_ENGINE_LOCK = threading.Lock()


class OcrError(RuntimeError):
    """OCR engine is unavailable or could not decode/recognize input."""


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        value = default
    return max(1, value)


@lru_cache(maxsize=1)
def _engine() -> Any:
    try:
        from app.utils.ocr_v6 import OCR
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"OCR 引擎不可用：{exc}") from exc
    try:
        return OCR(use_gpu=False, threads=_env_int("NOVELRAG_OCR_THREADS", 4))
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"OCR 引擎初始化失败：{exc}") from exc


def _clean_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in results or []:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        cleaned.append({
            "text": text,
            "box": item.get("box"),
            "core": item.get("core"),
            "score": item.get("score"),
            "rec_score": item.get("rec_score"),
        })
    cleaned.sort(key=lambda item: (
        min((float(p[1]) for p in item.get("box") or []), default=0.0),
        min((float(p[0]) for p in item.get("box") or []), default=0.0),
    ))
    return cleaned


def ocr_image_bytes(data: bytes) -> list[dict[str, Any]]:
    """Recognize one image; returns ordered ``{text, box, score}`` items."""

    if not data:
        raise OcrError("图片内容为空")
    try:
        import cv2
        import numpy as np
    except ImportError as exc:  # pragma: no cover - deployment guard
        raise OcrError("缺少 OCR 依赖 opencv/numpy，请先安装项目依赖") from exc
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise OcrError("无法解码图片")
    try:
        with _ENGINE_LOCK:
            results = _engine().run_img(image)
    except OcrError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"OCR 识别失败：{exc}") from exc
    return _clean_results(results)


def ocr_pdf_bytes(
    data: bytes,
    *,
    dpi: int | None = None,
    max_pages: int | None = None,
) -> str:
    """Rasterize each PDF page and OCR it; returns pages joined by blank lines."""

    if not data.startswith(b"%PDF-"):
        raise OcrError("不是有效的 PDF 文件")
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:  # pragma: no cover - deployment guard
        raise OcrError("缺少 OCR 依赖 pymupdf，请先安装项目依赖") from exc
    render_dpi = int(dpi or _env_int("NOVELRAG_OCR_DPI", 160))
    limit = int(max_pages or _env_int("NOVELRAG_PDF_OCR_MAX_PAGES", 300))
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"PDF 打开失败：{exc}") from exc
    try:
        if getattr(document, "needs_pass", False):
            raise OcrError("PDF 已加密，无法 OCR")
        pages = int(document.page_count)
        if pages > limit:
            raise OcrError(
                f"PDF 共 {pages} 页，超过 OCR 上限 {limit} 页；"
                "可设置环境变量 NOVELRAG_PDF_OCR_MAX_PAGES 后重试"
            )
        texts: list[str] = []
        for index in range(pages):
            page = document.load_page(index)
            pixmap = page.get_pixmap(dpi=render_dpi, alpha=False)
            results = ocr_image_bytes(pixmap.tobytes("png"))
            page_text = "\n".join(str(item["text"]) for item in results).strip()
            if page_text:
                texts.append(page_text)
        return "\n\n".join(texts)
    finally:
        document.close()


def ocr_text_from_image_bytes(data: bytes) -> str:
    return "\n".join(str(item["text"]) for item in ocr_image_bytes(data))
