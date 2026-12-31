from __future__ import annotations

from pathlib import Path

import pytest

from app.utils.pdf_text import PdfTextError, extract_pdf_text
from app.utils.text_encoding import (
    TextEncodingError,
    decode_text_bytes,
    read_text_file,
    transcode_text_file,
)
from tests.fixtures.build_synthetic_pdf import write_synthetic_pdf


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        ("第一章 初见\n\n中文正文。", "utf-8"),
        ("第一章 初见\n\n中文正文。", "utf-8-sig"),
        ("第一章 初见\n\n中文正文。", "gbk"),
        ("第一章 初见\n\n中文正文。", "gb18030"),
        ("第一章 初見\n\n這是一本中文小說。", "big5"),
        ("第一章 初见\n\n中文正文。", "utf-16"),
    ],
)
def test_decode_text_bytes_detects_common_encodings(text, encoding):
    decoded, detected = decode_text_bytes(text.encode(encoding))
    assert decoded == text
    assert detected


def test_transcode_text_file_rewrites_gbk_to_utf8(tmp_path: Path):
    source = tmp_path / "gbk.txt"
    source.write_bytes("第一章\n\n正文。".encode("gbk"))
    encoding = transcode_text_file(source)
    assert encoding == "gb18030"
    assert source.read_text(encoding="utf-8") == "第一章\n\n正文。"


def test_decode_rejects_binary_and_empty():
    with pytest.raises(TextEncodingError):
        decode_text_bytes(b"a\x00b")
    with pytest.raises(TextEncodingError):
        decode_text_bytes(b"\xff\xfe")


def test_read_text_file_extracts_pdf(tmp_path: Path):
    path = write_synthetic_pdf(tmp_path / "book.pdf", "Chapter 1\nHello PDF novel")
    assert read_text_file(path) == "Chapter 1\nHello PDF novel"


def test_extract_pdf_text_rejects_non_pdf():
    with pytest.raises(PdfTextError):
        extract_pdf_text(b"not a pdf")
