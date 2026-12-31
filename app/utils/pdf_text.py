"""Extract plain text from PDF uploads / source files.

PDF is normalized to UTF-8 text at import time so the rest of the pipeline
(indexer + adaptive reading) only has to deal with text.
"""

from __future__ import annotations

from io import BytesIO


class PdfTextError(ValueError):
    """The PDF could not be parsed or contains no extractable text."""


def extract_pdf_text(data: bytes, *, allow_ocr: bool = True) -> str:
    """Return the text layer of a PDF, falling back to CPU OCR for scans.

    Text-based PDFs are parsed by pypdf exactly as before.  When there is no
    extractable text layer, PyMuPDF renders the pages and the bundled
    PP-OCRv6 CPU engine recognizes them (unless ``allow_ocr=False``).
    """

    if not data.startswith(b"%PDF-"):
        raise PdfTextError("上传文件不是有效的 PDF（缺少 PDF 文件头）")

    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - deployment guard
        raise PdfTextError("缺少 PDF 解析依赖 pypdf，请安装后再导入 PDF") from exc

    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise PdfTextError("PDF 已加密，无法读取文本") from exc
            if not decrypted:
                raise PdfTextError("PDF 已加密，需要密码才能读取文本")
        pages: list[str] = []
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception as exc:  # noqa: BLE001
                raise PdfTextError(f"PDF 页面文本解析失败：{exc}") from exc
            if text.strip():
                pages.append(text)
    except PdfTextError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PdfTextError(f"PDF 解析失败：{exc}") from exc

    text = "\n\n".join(pages).replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if text.strip():
        return text
    if not allow_ocr:
        raise PdfTextError("PDF 未包含可提取文本（可能是扫描件/图片版）")
    try:
        from app.utils.ocr import ocr_pdf_bytes

        text = ocr_pdf_bytes(data).strip()
    except Exception as exc:  # noqa: BLE001 - surface a clear import error to uploader
        raise PdfTextError(f"PDF 未包含可提取文本，OCR 回退不可用：{exc}") from exc
    if not text:
        raise PdfTextError("PDF 未包含可提取文本（OCR 后仍未识别到文字）")
    return text
