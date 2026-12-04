"""Request bodies larger than the API's cap must be refused before they are buffered.

The cap is ``settings.MAX_UPLOAD_BODY_BYTES``. A body of that size is still
accepted for parsing. One byte over that size, including a chunked body with
no Content-Length, must get 413 before the client finishes sending it.

Routes with no body parameter are not part of this bug. FastAPI does not read
their body, and the HTTP server pauses the socket after its flow-control
buffer: POST /api/auth/logout, POST /api/papers/{paper_id}/regenerate, the
DELETE routes, and every GET route.
"""

from __future__ import annotations

import os
import select
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.config import settings

pytestmark = [pytest.mark.unit]

_LIMIT = settings.MAX_UPLOAD_BODY_BYTES
_EXTRA = 256 * 1024
_CHUNK = 32 * 1024
_PAPER = "00000000-0000-0000-0000-000000000001"
_FILE = "00000000-0000-0000-0000-000000000002"
_RESPONSE_TIMEOUT = 3.0

# Every route that reads a request body. JSON routes go through request.body();
# multipart routes go through request.form() and then UploadFile.read().
_BODY_ROUTES = [
    ("POST", "/api/auth/register", "json"),
    ("POST", "/api/auth/login", "json"),
    ("POST", "/api/auth/resend-confirmation", "json"),
    ("POST", "/api/auth/forgot-password", "json"),
    ("POST", "/api/auth/reset-password", "json"),
    ("PATCH", "/api/auth/me", "json"),
    ("PUT", "/api/settings/llm", "json"),
    ("POST", "/api/papers", "json"),
    ("PATCH", f"/api/papers/{_PAPER}", "json"),
    ("POST", f"/api/papers/{_PAPER}/retrieve", "json"),
    ("POST", f"/api/papers/{_PAPER}/pins", "json"),
    ("POST", f"/api/papers/{_PAPER}/interrogation", "json"),
    ("POST", f"/api/papers/{_PAPER}/outline", "json"),
    ("POST", f"/api/papers/{_PAPER}/generate", "json"),
    ("PATCH", f"/api/references/{_FILE}", "json"),
    ("POST", "/api/citations/lookup", "json"),
    ("POST", "/api/references", "multipart"),
    ("POST", "/api/examples", "multipart"),
]


@dataclass
class _Server:
    port: int
    upload_root: Path
    process: subprocess.Popen[bytes]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until_listening(port: int, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"uvicorn exited {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), 0.2) as sock:
                sock.settimeout(1)
                sock.sendall(b"GET /api/health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                data = b""
                while b"\r\n" not in data:
                    piece = sock.recv(4096)
                    if not piece:
                        break
                    data += piece
                if data.startswith(b"HTTP/1.1 200"):
                    return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("API did not become ready")


@pytest.fixture(scope="module")
def api_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Server]:
    upload_root = tmp_path_factory.mktemp("uploads")
    port = _free_port()
    env = os.environ.copy()
    env["UPLOAD_ROOT"] = str(upload_root)
    env["EMBEDDING_PROVIDER"] = "stub"
    log_path = upload_root / "uvicorn.log"
    log = log_path.open("wb")
    process = subprocess.Popen(
        [
            "python3",
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "2",
        ],
        cwd=str(Path(__file__).resolve().parents[2] / "api"),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_until_listening(port, process)
    except Exception:
        process.kill()
        log.close()
        raise
    server = _Server(port=port, upload_root=upload_root, process=process)
    yield server
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
    log.close()


def _json_chunks(total: int) -> Iterator[bytes]:
    # Not valid JSON. request.body() still buffers every byte before parsing.
    remaining = total
    while remaining:
        size = min(_CHUNK, remaining)
        yield b"{" + (b"A" * (size - 1)) if size > 1 else b"{"
        remaining -= size


def _multipart_chunks(total: int) -> Iterator[bytes]:
    prefix = (
        b"--arpwbound\r\n"
        b'Content-Disposition: form-data; name="file"; filename="notes.txt"\r\n'
        b"Content-Type: text/plain\r\n"
        b"\r\n"
    )
    assert len(prefix) < total
    yield prefix
    remaining = total - len(prefix)
    while remaining:
        size = min(_CHUNK, remaining)
        yield b"a" * size
        remaining -= size


def _frames(parts: Iterator[bytes]) -> Iterator[tuple[int, bytes]]:
    for part in parts:
        yield len(part), f"{len(part):X}\r\n".encode() + part + b"\r\n"


def _open(port: int, method: str, path: str, content_type: str, length: int | None) -> tuple[socket.socket, bytearray]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.setblocking(False)
    header = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Connection: close\r\n"
    )
    if length is None:
        header += "Transfer-Encoding: chunked\r\n"
    else:
        header += f"Content-Length: {length}\r\n"
    header += "\r\n"
    return sock, bytearray(header.encode())


def _pump(
    sock: socket.socket,
    outgoing: bytearray,
    *,
    timeout: float,
    terminator: bytes | None = None,
) -> tuple[str, bool]:
    """Send ``outgoing`` and optional chunked terminator. Return status line and whether the terminator was sent."""
    terminator_sent = False
    pending_terminator = terminator
    received = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if b"\r\n" in received:
            break
        wait = max(0.0, deadline - time.monotonic())
        want_write = bool(outgoing) or pending_terminator is not None
        readable, writable, _ = select.select([sock], [sock] if want_write else [], [], min(wait, 0.25))
        if writable:
            if outgoing:
                try:
                    sent = sock.send(outgoing)
                except BlockingIOError:
                    sent = 0
                if sent:
                    del outgoing[:sent]
            elif pending_terminator is not None:
                try:
                    sent = sock.send(pending_terminator)
                except BlockingIOError:
                    sent = 0
                if sent:
                    pending_terminator = pending_terminator[sent:]
                    if not pending_terminator:
                        terminator_sent = True
                        pending_terminator = None
        if readable:
            try:
                piece = sock.recv(65536)
            except BlockingIOError:
                piece = b""
            if piece:
                received += piece
            elif piece == b"":
                break
    status = received.split(b"\r\n", 1)[0].decode("iso-8859-1") if received else ""
    return status, terminator_sent


def _content_type(kind: str) -> str:
    if kind == "multipart":
        return "multipart/form-data; boundary=arpwbound"
    return "application/json"


def _post_chunked(server: _Server, method: str, path: str, kind: str, total: int, *, finish: bool) -> tuple[str, bool]:
    parts = _multipart_chunks(total) if kind == "multipart" else _json_chunks(total)
    sock, outgoing = _open(server.port, method, path, _content_type(kind), None)
    for _size, frame in _frames(parts):
        outgoing.extend(frame)
    try:
        return _pump(
            sock,
            outgoing,
            timeout=_RESPONSE_TIMEOUT,
            terminator=b"0\r\n\r\n" if finish else None,
        )
    finally:
        sock.close()


def _post_declared_length(
    server: _Server,
    method: str,
    path: str,
    kind: str,
    declared: int,
    prefix: bytes,
) -> str:
    sock, outgoing = _open(server.port, method, path, _content_type(kind), declared)
    outgoing.extend(prefix)
    try:
        status, _terminator = _pump(sock, outgoing, timeout=_RESPONSE_TIMEOUT)
        return status
    finally:
        sock.close()


def _upload_files(server: _Server) -> list[Path]:
    return [path for path in server.upload_root.rglob("*") if path.is_file() and path.name != "uvicorn.log"]


@pytest.mark.parametrize(("method", "path", "kind"), _BODY_ROUTES)
def test_chunked_body_over_cap_is_refused_before_it_is_finished(
    api_server: _Server, method: str, path: str, kind: str
) -> None:
    before = _upload_files(api_server)
    status, terminator_sent = _post_chunked(
        api_server,
        method,
        path,
        kind,
        _LIMIT + _EXTRA,
        finish=False,
    )
    assert terminator_sent is False
    assert status.startswith("HTTP/1.1 413"), (
        f"{method} {path} did not refuse a chunked body of {_LIMIT + _EXTRA} bytes "
        f"before the client finished it (status {status!r})"
    )
    assert _upload_files(api_server) == before


def test_chunked_body_at_cap_is_not_refused_for_size(api_server: _Server) -> None:
    status, terminator_sent = _post_chunked(
        api_server,
        "POST",
        "/api/auth/register",
        "json",
        _LIMIT,
        finish=True,
    )
    assert terminator_sent is True
    assert status.startswith("HTTP/1.1 "), status
    assert not status.startswith("HTTP/1.1 413"), status


@pytest.mark.parametrize(
    ("method", "path", "kind"),
    [
        ("POST", "/api/auth/register", "json"),
        ("POST", "/api/auth/login", "json"),
        ("POST", "/api/references", "multipart"),
        ("POST", "/api/examples", "multipart"),
        ("POST", "/api/papers", "json"),
        ("POST", f"/api/papers/{_PAPER}/generate", "json"),
    ],
)
def test_content_length_over_cap_is_refused_before_the_body_arrives(
    api_server: _Server, method: str, path: str, kind: str
) -> None:
    before = _upload_files(api_server)
    prefix = (
        b"--arpwbound\r\n"
        b'Content-Disposition: form-data; name="file"; filename="notes.txt"\r\n'
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"hello"
        if kind == "multipart"
        else b'{"email":"a@b.c"}'
    )
    status = _post_declared_length(api_server, method, path, kind, _LIMIT + _EXTRA, prefix)
    assert status.startswith("HTTP/1.1 413"), (
        f"{method} {path} did not refuse Content-Length {_LIMIT + _EXTRA} "
        f"before the declared body was sent (status {status!r})"
    )
    assert _upload_files(api_server) == before
