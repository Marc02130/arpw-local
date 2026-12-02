"""Sign-up must apply the hourly mail cap before it hashes, inserts, or sends.

POST /api/auth/register currently hashes a password, inserts a user, and sends
confirmation mail with no per-source limit. Resend and reset already stop at
settings.AUTH_EMAIL_RATE_PER_HOUR. These tests fail until register enforces
that same cap for one source before any of those side effects.

The cap is whatever settings.AUTH_EMAIL_RATE_PER_HOUR is when the request is
handled (default 30). The test lowers it so a burst can pass the cap without
thirty bcrypt hashes. A limiter that copies the value only at import, keys
only on the new email address, or only on the client-supplied first
X-Forwarded-For hop still fails.

Not covered here: POST /api/auth/login still runs bcrypt for every attempt.
POST /api/auth/reset-password hashes only after a one-time reset token.
Resend and forgot already call _under_email_rate.
"""

from __future__ import annotations

import asyncio
import email
import os
import shutil
import socket
import threading
import uuid
from collections.abc import Iterator

import httpx
import pytest
from sqlalchemy import delete, event, select

pytestmark = [pytest.mark.unit]

# Six characters: the register schema minimum. Not a credential.
_PLACEHOLDER_PASSWORD = "pass12"
_FULL_NAME = "Ada Lovelace"
# ASGI peer is the proxy that published port 8082, not the browser.
_PROXY_CLIENT = ("10.0.0.8", 40000)
# Address nginx appends from the connection it accepted. Constant per source.
_APPENDED_CLIENT = "198.51.100.20"
_CAP_FOR_TEST = 3
_CONCURRENT = 8


class _MailSink:
    """Minimal SMTP sink matching smtplib.SMTP.send_message (Python 3.12)."""

    def __init__(self) -> None:
        self.messages: list[bytes] = []
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(50)
        self._sock.settimeout(0.5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30)
            conn.sendall(b"220 sink ready\r\n")
            reader = conn.makefile("rb")
            while True:
                line = reader.readline()
                if not line:
                    break
                verb = line.split(None, 1)[0].upper()
                if verb in (b"EHLO", b"HELO", b"MAIL", b"RCPT", b"RSET", b"NOOP"):
                    conn.sendall(b"250 OK\r\n")
                elif verb == b"DATA":
                    conn.sendall(b"354 send data\r\n")
                    chunks: list[bytes] = []
                    while True:
                        data_line = reader.readline()
                        if data_line in (b".\r\n", b".\n", b""):
                            break
                        chunks.append(data_line)
                    with self._lock:
                        self.messages.append(b"".join(chunks))
                    conn.sendall(b"250 queued\r\n")
                elif verb == b"QUIT":
                    conn.sendall(b"221 bye\r\n")
                    break
                else:
                    conn.sendall(b"250 OK\r\n")
        except OSError:
            return
        finally:
            conn.close()


def _reachable(url: str) -> bool:
    raw = url.replace("postgresql+psycopg://", "postgresql://", 1)
    try:
        import psycopg

        with psycopg.connect(raw, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


@pytest.fixture(scope="module")
def signup_database() -> Iterator[str]:
    from tests.conftest import _alembic_upgrade, _psycopg_url

    env_url = os.environ.get("DATABASE_URL", "")
    if env_url and _reachable(_psycopg_url(env_url)):
        url = _psycopg_url(env_url)
        _alembic_upgrade(url)
        yield url
        return

    if not shutil.which("docker"):
        pytest.skip("PostgreSQL is not reachable and docker is not available")

    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16") as postgres:
        url = _psycopg_url(postgres.get_connection_url())
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url


def _forwarded_for(spoof_host: str) -> str:
    """Header value nginx 1.27 writes for proxy_set_header X-Forwarded-For.

    ngx_http_proxy_add_x_forwarded_for_variable copies every incoming
    X-Forwarded-For value, then appends the address of the connection nginx
    accepted. A client-supplied first hop must not become a new budget.
    """
    return f"{spoof_host}, {_APPENDED_CLIENT}"


async def _post_registers(app, payloads: list[dict[str, str]]) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=app, client=_PROXY_CLIENT)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def one(index: int, payload: dict[str, str]) -> httpx.Response:
            return await client.post(
                "/api/auth/register",
                json=payload,
                headers={"X-Forwarded-For": _forwarded_for(f"203.0.113.{index + 1}")},
            )

        return list(await asyncio.gather(*(one(i, payload) for i, payload in enumerate(payloads))))


def test_register_burst_from_one_source_stops_before_hash_insert_and_mail(
    signup_database: str,
) -> None:
    from app import db
    from app.auth_utils import hash_password as real_hash_password
    from app.config import settings
    from app.main import app
    from app.models import User
    from app.routers import auth as auth_router

    old = {
        "cap": settings.AUTH_EMAIL_RATE_PER_HOUR,
        "pool": settings.DB_POOL_SIZE,
        "overflow": settings.DB_MAX_OVERFLOW,
        "smtp_host": settings.SMTP_HOST,
        "smtp_port": settings.SMTP_PORT,
    }
    sink = _MailSink()
    state = {"hash_calls": 0, "arrived": 0}
    lock = threading.Lock()
    gate = threading.Event()
    inserted: list[str] = []
    inserted_lock = threading.Lock()

    def wrapped_hash(password: str) -> str:
        with lock:
            state["hash_calls"] += 1
            call_n = state["hash_calls"]
            if call_n <= _CONCURRENT:
                state["arrived"] += 1
                if state["arrived"] >= _CONCURRENT:
                    gate.set()
        # Hold every caller that entered during the burst until all of them
        # have entered, so a check-then-hash cannot commit between the check
        # and the hash. Fewer than _CONCURRENT callers means the limiter
        # refused the rest before hashing; those callers fall through on timeout.
        if call_n <= _CONCURRENT:
            gate.wait(5)
        return real_hash_password(password)

    def on_insert(_mapper, _connection, target) -> None:
        if isinstance(target, User):
            with inserted_lock:
                inserted.append(target.email)

    settings.AUTH_EMAIL_RATE_PER_HOUR = _CAP_FOR_TEST
    settings.DB_POOL_SIZE = _CONCURRENT + 4
    settings.DB_MAX_OVERFLOW = _CONCURRENT
    settings.SMTP_HOST = "127.0.0.1"
    settings.SMTP_PORT = sink.port
    db.configure_engine(signup_database)
    with db.SessionLocal() as session:
        session.execute(delete(User).where(User.email.like("%@signup-limit.test")))
        session.commit()
    event.listen(User, "after_insert", on_insert)
    auth_router.hash_password = wrapped_hash

    emails = [f"u{i}-{uuid.uuid4().hex[:10]}@signup-limit.test" for i in range(_CONCURRENT)]
    payloads = [
        {"email": address, "password": _PLACEHOLDER_PASSWORD, "full_name": _FULL_NAME}
        for address in emails
    ]
    try:
        responses = asyncio.run(_post_registers(app, payloads))
        hashes_after_burst = state["hash_calls"]
        follow_email = f"u-follow-{uuid.uuid4().hex[:10]}@signup-limit.test"
        follow = asyncio.run(
            _post_registers(
                app,
                [{"email": follow_email, "password": _PLACEHOLDER_PASSWORD, "full_name": _FULL_NAME}],
            )
        )[0]
        emails.append(follow_email)
        responses.append(follow)
    finally:
        auth_router.hash_password = real_hash_password
        event.remove(User, "after_insert", on_insert)
        settings.AUTH_EMAIL_RATE_PER_HOUR = old["cap"]
        settings.DB_POOL_SIZE = old["pool"]
        settings.DB_MAX_OVERFLOW = old["overflow"]
        settings.SMTP_HOST = old["smtp_host"]
        settings.SMTP_PORT = old["smtp_port"]
        db.configure_engine(signup_database)
        sink.close()

    codes = [response.status_code for response in responses]
    assert set(codes) <= {201, 429}, codes

    from app.db import SessionLocal

    with SessionLocal() as session:
        rows = list(session.scalars(select(User).where(User.email.in_(emails))))
    created_emails = [row.email for row in rows]
    costs = [row.password_hash.split("$")[2] for row in rows]
    created = len(created_emails)
    assert created == codes.count(201)
    for response, address in zip(responses, emails):
        if response.status_code == 201:
            assert address in created_emails
        else:
            assert address not in created_emails
    assert costs == [f"{settings.BCRYPT_ROUNDS:02d}"] * created

    our_inserts = [address for address in inserted if address in set(emails)]
    assert sorted(our_inserts) == sorted(created_emails)

    delivered: list[str] = []
    for raw in sink.messages:
        message = email.message_from_bytes(raw)
        assert message["Subject"] == "Confirm Your Email"
        delivered.append(str(message["To"]).lower())
    mailed = len(delivered)
    assert sorted(delivered) == sorted(created_emails)
    hashed = state["hash_calls"]
    assert hashed == created == mailed
    if follow.status_code == 429:
        assert hashes_after_burst == hashed
    refused = codes.count(429)
    assert 1 <= created <= _CAP_FOR_TEST, (
        f"{created} users inserted, {hashed} bcrypt hashes, "
        f"{mailed} confirmation messages from one source; "
        f"AUTH_EMAIL_RATE_PER_HOUR during the requests was {_CAP_FOR_TEST}"
    )
    assert refused == len(emails) - created
