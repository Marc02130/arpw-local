from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from collections.abc import Iterable
from pathlib import Path

from app.config import settings

KIND_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}


class UnsupportedFileType(ValueError):
    pass


class ExtractLimitExceeded(ValueError):
    pass


_API_ROOT = Path(__file__).resolve().parents[2]
_child_slots = threading.BoundedSemaphore(settings.EXTRACT_CONCURRENCY)


def detect_kind(data: bytes) -> str:
    if data.startswith(b"%PDF"):
        return "pdf"
    if data.startswith(b"PK\x03\x04") and _zip_has_word_document(data):
        return "docx"
    if _looks_like_text(data):
        return "txt"
    raise UnsupportedFileType("Unsupported file type")


def extract_pages(data: bytes, kind: str) -> list[str]:
    """One string per page (1-based index = list index + 1). TXT is a single page.

    PDF and DOCX parsers inflate compressed streams inside native code that no
    in-process check can interrupt, so they run in a child process with an
    address-space limit and a timeout.
    """
    if kind == "txt":
        return [_decode_text(data)]
    if kind not in ("pdf", "docx"):
        raise UnsupportedFileType("Unsupported file type")
    return _extract_in_child(data, kind)


def extract_text(data: bytes, kind: str) -> str:
    return "\n".join(extract_pages(data, kind)).strip()


def _extract_in_child(data: bytes, kind: str) -> list[str]:
    with _child_slots:
        try:
            result = subprocess.run(
                [sys.executable, "-m", "app.services.extract", kind],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=_API_ROOT,
                timeout=settings.EXTRACT_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ExtractLimitExceeded("extraction timed out") from None
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        reply = None
    if result.returncode != 0 or not isinstance(reply, dict):
        raise ExtractLimitExceeded("extraction exceeded its resource limits")
    if "error" in reply:
        raise ValueError(str(reply["error"]))
    pages = reply.get("pages")
    if not isinstance(pages, list) or not all(isinstance(p, str) for p in pages):
        raise ValueError("extraction returned no pages")
    return _within_text_cap(pages)


def _run_child(kind: str) -> None:
    import resource

    limit = settings.EXTRACT_MEMORY_LIMIT_BYTES
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    reply_fd = os.dup(sys.stdout.fileno())
    # Parsers print warnings to stdout; keep that channel for the reply only.
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    data = sys.stdin.buffer.read()
    try:
        if kind == "pdf":
            reply = {"pages": _extract_pdf_pages(data)}
        elif kind == "docx":
            reply = {"pages": [_extract_docx(data)]}
        else:
            raise UnsupportedFileType("Unsupported file type")
    except MemoryError:
        reply = {"error": "extraction exceeded its memory limit"}
    except Exception as exc:  # noqa: BLE001
        reply = {"error": str(exc) or type(exc).__name__}
    with os.fdopen(reply_fd, "w") as out:
        json.dump(reply, out)


def _within_text_cap(pages: Iterable[str]) -> list[str]:
    kept: list[str] = []
    total = 0
    for page in pages:
        total += len(page)
        if total > settings.MAX_CONTENT_CHARS:
            raise ExtractLimitExceeded("extracted text too large")
        kept.append(page)
    return kept


def _check_page_count(count: int) -> None:
    if count > settings.MAX_PDF_PAGES:
        raise ExtractLimitExceeded("too many pages")


def _zip_has_word_document(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return "word/document.xml" in zf.namelist()
    except zipfile.BadZipFile:
        return False


def _looks_like_text(data: bytes) -> bool:
    if not data:
        return False
    if data.count(b"\x00") / len(data) > 0.01:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        try:
            data.decode("cp1252")
            return True
        except UnicodeDecodeError:
            return False


def _decode_text(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def _extract_pdf_pages(data: bytes) -> list[str]:
    try:
        import pymupdf

        doc = pymupdf.open(stream=data, filetype="pdf")
        try:
            _check_page_count(doc.page_count)
            pages = _within_text_cap(page.get_text("text") or "" for page in doc)
        finally:
            doc.close()
        if any(p.strip() for p in pages):
            return pages
    except (ExtractLimitExceeded, MemoryError):
        raise
    except Exception:
        pass
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    _check_page_count(len(reader.pages))
    return _within_text_cap((page.extract_text() or "") for page in reader.pages)


def _extract_docx(data: bytes) -> str:
    from docx import Document

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        inflated = sum(info.file_size for info in zf.infolist())
    if inflated > settings.MAX_DOCX_UNCOMPRESSED_BYTES:
        raise ExtractLimitExceeded("document too large when uncompressed")
    document = Document(io.BytesIO(data))
    lines: list[str] = []
    total = 0
    for paragraph in document.paragraphs:
        style = (paragraph.style.name or "") if paragraph.style else ""
        text = paragraph.text.strip()
        if not text:
            continue
        total += len(text) + (1 if lines else 0)
        if total > settings.MAX_CONTENT_CHARS:
            raise ExtractLimitExceeded("extracted text too large")
        if style.lower().startswith("heading"):
            lines.append(text)
        else:
            lines.append(text)
    return "\n".join(lines).strip()


if __name__ == "__main__":
    _run_child(sys.argv[1])
