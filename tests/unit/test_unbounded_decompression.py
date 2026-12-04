"""Bounded document extraction.

These tests fail while upload extraction inflates a small PDF or docx into
more text than MAX_CONTENT_CHARS before it applies that cap. They pass once
extraction stops at the cap: a later check on the already-built string still
fails, and so does reading the whole zip member or flate stream first.

Run:
    python3 -m pytest tests/unit/test_unbounded_decompression.py -m unit
"""

from __future__ import annotations

import io
import threading
import time
import tracemalloc
import zipfile
import zlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import UploadFile
from starlette.requests import Request

from app.config import settings
from app.routers.documents import _read_one_file
from app.services.extract import extract_pages
from app.services.ingest import _prepare_chunks, ingest_example, ingest_reference

pytestmark = pytest.mark.unit

# One copy of a cap-sized extract, plus a second copy and a 1 MB slop.
TRACE_LIMIT = settings.MAX_CONTENT_CHARS * 2 + 1_000_000
# MuPDF's text page for a cap-sized extract stays under this. The fixture does not.
RSS_LIMIT_KB = 350_000

_LINE = b"Hello world sample text for expansion."
# Far enough past the trace ceiling that holding the expanded text fails the
# bound even when the extractor keeps only one copy of the string.
_PDF_LINES = 180_000
_DOCX_CHARS = 7_000_000


def _pdf(lines: int, *, text_x: int) -> bytes:
    content = (
        f"BT /F1 12 Tf {text_x} 700 Td\n".encode()
        + (b"(" + _LINE + b") Tj T*\n") * lines
        + b"ET"
    )
    compressed = zlib.compress(content, 9)
    stream = (
        f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode()
        + compressed
        + b"\nendstream"
    )
    page = (
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        page,
        stream,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _on_page_pdf() -> bytes:
    """Text sits on the page, so PyMuPDF returns it and pypdf is not used."""
    return _pdf(_PDF_LINES, text_x=72)


def _off_page_pdf() -> bytes:
    """Same stream drawn outside the page.

    PyMuPDF then returns blank text and extract_pages falls through to pypdf,
    which still reads every text operator.
    """
    return _pdf(_PDF_LINES, text_x=5000)


def _docx() -> bytes:
    from docx import Document

    seed = io.BytesIO()
    document = Document()
    document.add_paragraph("seed")
    document.save(seed)
    seed.seek(0)
    parts: dict[str, bytes] = {}
    with zipfile.ZipFile(seed) as archive:
        for info in archive.infolist():
            parts[info.filename] = archive.read(info.filename)
    xml = parts["word/document.xml"]
    body = xml.rfind(b"</w:body>")
    assert body != -1
    huge = b"<w:p><w:r><w:t>" + (b"A" * _DOCX_CHARS) + b"</w:t></w:r></w:p>"
    parts["word/document.xml"] = xml[:body] + huge + xml[body:]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in parts.items():
            archive.writestr(name, payload)
    return out.getvalue()


def _request_for(data: bytes) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/references",
        "raw_path": b"/api/references",
        "query_string": b"",
        "headers": [(b"content-length", str(len(data)).encode())],
        "client": ("127.0.0.1", 9),
        "server": ("test", 80),
    }
    return Request(scope)


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name)


class _Session:
    """Enough of a SQLAlchemy session for the ingest failure path."""

    def add(self, _obj: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def get(self, *_args: object, **_kwargs: object) -> None:
        return None

    def execute(self, *_args: object, **_kwargs: object) -> None:
        return None


def _text_len(result: object) -> int:
    if result is None:
        return 0
    if isinstance(result, str):
        return len(result)
    if isinstance(result, list):
        return sum(len(part) for part in result)
    raise AssertionError(f"unexpected extraction result {type(result)!r}")


def _rss_kb() -> int:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    raise AssertionError("VmRSS missing")


def _run_bounded(fn, *, rss_limit_kb: int | None = None, counter: dict | None = None) -> None:
    tracemalloc.start()
    traced_base = tracemalloc.get_traced_memory()[0]
    rss_base = _rss_kb()
    rss_peak = {"kb": rss_base}
    stop = {"flag": False}

    def sample() -> None:
        while not stop["flag"]:
            rss_peak["kb"] = max(rss_peak["kb"], _rss_kb())
            time.sleep(0.001)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        try:
            result = fn()
        except MemoryError as exc:
            raise AssertionError("extraction exhausted memory") from exc
        except Exception:
            result = None
    finally:
        time.sleep(0.005)
        stop["flag"] = True
        sampler.join()
        _traced_current, traced_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    problems: list[str] = []
    retained = _text_len(result)
    if retained > settings.MAX_CONTENT_CHARS:
        problems.append(
            f"retained {retained} chars after the call "
            f"(MAX_CONTENT_CHARS is {settings.MAX_CONTENT_CHARS})"
        )
    traced = traced_peak - traced_base
    if traced > TRACE_LIMIT:
        problems.append(
            f"traced allocation grew by {traced} bytes (limit {TRACE_LIMIT})"
        )
    rss_growth = rss_peak["kb"] - rss_base
    if rss_limit_kb is not None and rss_growth > rss_limit_kb:
        problems.append(
            f"resident set grew by {rss_growth} KiB (limit {rss_limit_kb} KiB)"
        )
    if counter is not None and counter["n"] > TRACE_LIMIT:
        problems.append(
            f"decompressed {counter['n']} bytes before stopping (limit {TRACE_LIMIT})"
        )
    assert not problems, "; ".join(problems)


def _assert_upload_accepts(name: str, data: bytes, kind: str) -> bytes:
    assert len(data) <= settings.MAX_FILE_SIZE
    assert len(data) <= settings.MAX_UPLOAD_BODY_BYTES
    accepted_name, accepted, accepted_kind = _read_one_file(
        _request_for(data), _upload(name, data)
    )
    assert accepted_name == name
    assert accepted == data
    assert accepted_kind == kind
    return accepted


@pytest.fixture(scope="module", autouse=True)
def _warm_extractors() -> None:
    """Import parsers outside the measured window."""
    tiny = _pdf(2, text_x=72)
    extract_pages(tiny, "pdf")
    extract_pages(_docx_seed(), "docx")


def _docx_seed() -> bytes:
    from docx import Document

    buf = io.BytesIO()
    document = Document()
    document.add_paragraph("seed")
    document.save(buf)
    return buf.getvalue()


def test_fixtures_are_under_the_upload_cap_and_over_the_text_cap() -> None:
    pdf = _on_page_pdf()
    docx = _docx()
    off = _off_page_pdf()
    assert len(pdf) <= settings.MAX_FILE_SIZE
    assert len(docx) <= settings.MAX_FILE_SIZE
    assert len(off) <= settings.MAX_FILE_SIZE
    assert _PDF_LINES * (len(_LINE) + 1) > TRACE_LIMIT
    assert _PDF_LINES * len(_LINE) > TRACE_LIMIT
    assert _DOCX_CHARS > TRACE_LIMIT


def test_pdf_pymupdf_upload_extracts_without_a_text_cap() -> None:
    data = _assert_upload_accepts("paper.pdf", _on_page_pdf(), "pdf")
    _run_bounded(lambda: extract_pages(data, "pdf"), rss_limit_kb=RSS_LIMIT_KB)


def test_pdf_pypdf_fallback_extracts_without_a_text_cap() -> None:
    """Off-page text makes PyMuPDF return blank, then pypdf inflates the stream."""
    data = _off_page_pdf()
    assert len(data) <= settings.MAX_FILE_SIZE
    counter = {"n": 0}
    original = zlib.decompress
    original_obj = zlib.decompressobj

    def counting_decompress(payload, *args, **kwargs):
        output = original(payload, *args, **kwargs)
        counter["n"] += len(output)
        return output

    class CountingObj:
        def __init__(self, *args, **kwargs) -> None:
            self._obj = original_obj(*args, **kwargs)

        def decompress(self, payload, max_length=0):
            output = self._obj.decompress(payload, max_length)
            counter["n"] += len(output)
            return output

        def flush(self, length=None):
            output = self._obj.flush() if length is None else self._obj.flush(length)
            counter["n"] += len(output)
            return output

        def __getattr__(self, name):
            return getattr(self._obj, name)

    zlib.decompress = counting_decompress
    zlib.decompressobj = CountingObj
    try:
        _run_bounded(lambda: extract_pages(data, "pdf"), counter=counter)
    finally:
        zlib.decompress = original
        zlib.decompressobj = original_obj


def test_docx_upload_inflates_document_xml_without_a_cap() -> None:
    data = _assert_upload_accepts("paper.docx", _docx(), "docx")
    counter = {"n": 0}
    original = zipfile.ZipExtFile.read

    def counting_read(self, n=-1):
        output = original(self, n)
        counter["n"] += len(output)
        return output

    zipfile.ZipExtFile.read = counting_read
    try:
        _run_bounded(lambda: extract_pages(data, "docx"), counter=counter)
    finally:
        zipfile.ZipExtFile.read = original


def test_prepare_chunks_checks_pdf_length_only_after_expansion() -> None:
    data = _on_page_pdf()
    _run_bounded(lambda: _prepare_chunks(data, "pdf"), rss_limit_kb=RSS_LIMIT_KB)


def test_prepare_chunks_checks_docx_length_only_after_expansion() -> None:
    data = _docx()
    counter = {"n": 0}
    original = zipfile.ZipExtFile.read

    def counting_read(self, n=-1):
        output = original(self, n)
        counter["n"] += len(output)
        return output

    zipfile.ZipExtFile.read = counting_read
    try:
        _run_bounded(lambda: _prepare_chunks(data, "docx"), counter=counter)
    finally:
        zipfile.ZipExtFile.read = original


def test_ingest_reference_expands_pdf_before_it_can_fail() -> None:
    data = _on_page_pdf()
    doc = SimpleNamespace(file_id=uuid4())
    _run_bounded(
        lambda: ingest_reference(_Session(), doc, data, "pdf"),
        rss_limit_kb=RSS_LIMIT_KB,
    )


def test_ingest_example_expands_docx_before_it_can_fail() -> None:
    data = _docx()
    doc = SimpleNamespace(file_id=uuid4())
    counter = {"n": 0}
    original = zipfile.ZipExtFile.read

    def counting_read(self, n=-1):
        output = original(self, n)
        counter["n"] += len(output)
        return output

    zipfile.ZipExtFile.read = counting_read
    try:
        _run_bounded(
            lambda: ingest_example(_Session(), doc, data, "docx"),
            counter=counter,
        )
    finally:
        zipfile.ZipExtFile.read = original
