"""Slow uploads and draft generation must leave a database connection free.

A confirmed account can upload references and examples, search sources, and
ask for an outline, a draft, or an interrogation answer. Each of those
requests checks out a pooled connection and is still holding it while a file
is extracted, text is embedded, or the chat provider is called. The pool for one API
process is ``DB_POOL_SIZE`` plus ``DB_MAX_OVERFLOW``. Filling every slot
makes another account's sign-in wait until the pool timeout and then fail.

These tests fail while that connection stays checked out for the slow work.
They pass when a second account can sign in during that work, including
when the slow calls are still in progress. Refusing the extra work before
it checks out a connection for the slow part also passes.

Run:

    pytest tests/security/test_pool_held_during_slow_work.py -o addopts= -m security

Requires Postgres with the pgvector extension. The suite uses Testcontainers
when Docker is available, and otherwise ``DATABASE_URL``.
"""

from __future__ import annotations

import os
import shutil
import threading
import uuid
from collections.abc import Callable, Iterator
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.security

# Placeholder only. Chat is replaced before any provider call.
PLACEHOLDER_XAI_KEY = "xai-placeholder-not-a-real-key"
PASSWORD = "correct-horse"
SAMPLE = (
    "Introduction\n\n"
    "We found that the treatment was associated with better outcomes in the sample. "
    "These findings showed that the difference was large enough to matter.\n"
)
POOL_WAIT_SECONDS = 1.0
SETTLE_SECONDS = 20.0


class _Gate:
    """Counts requests inside the slow call until the probe has finished."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.in_slow = 0
        self.finished = 0
        self.release = threading.Event()
        self.changed = threading.Condition(self._lock)

    def enter(self) -> None:
        with self.changed:
            self.in_slow += 1
            self.changed.notify_all()
        self.release.wait(SETTLE_SECONDS + 15)
        with self.changed:
            self.in_slow -= 1

    def mark_finished(self) -> None:
        with self.changed:
            self.finished += 1
            self.changed.notify_all()

    def wait_settled(self, total: int) -> tuple[bool, int, int]:
        with self.changed:
            ok = self.changed.wait_for(
                lambda: self.in_slow + self.finished >= total,
                SETTLE_SECONDS,
            )
            return ok, self.in_slow, self.finished


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    from tests.conftest import _alembic_upgrade, _psycopg_url

    configured = os.environ.get("DATABASE_URL", "")
    if configured:
        url = _psycopg_url(configured)
        try:
            probe = create_engine(url, pool_size=1, max_overflow=0)
            with probe.connect() as conn:
                conn.execute(text("SELECT 1"))
            probe.dispose()
        except Exception:
            url = ""
        else:
            os.environ["DATABASE_URL"] = url
            _alembic_upgrade(url)
            yield url
            return

    if not shutil.which("docker"):
        pytest.skip("PostgreSQL is not reachable and docker is not available")

    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16") as postgres:
        url = _psycopg_url(postgres.get_connection_url())
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url


@pytest.fixture
def bound_engine(postgres_url: str):
    """The application pool, with a short wait so a blocked checkout fails quickly."""
    from app import db

    db.configure_engine(postgres_url)
    # The product waits the QueuePool default. Shorten only this process so a
    # checkout that cannot proceed is visible while the slow calls are still
    # blocked, without changing how many connections the pool allows.
    db.engine.pool._timeout = POOL_WAIT_SECONDS
    try:
        yield db.engine
    finally:
        db.engine.dispose()


def _capacity(engine) -> int:
    overflow = getattr(engine.pool, "_max_overflow", 0)
    if overflow < 0:
        overflow = 0
    return engine.pool.size() + overflow


def _client(cookie: str | None = None):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    if cookie:
        client.cookies.set(settings.COOKIE_NAME, cookie)
    return client


def _close(client) -> None:
    client.__exit__(None, None, None)


def _confirm(client, email: str) -> str:
    from app.config import settings

    captured: dict[str, str] = {}

    def fake_send(to: str, subject: str, body: str) -> None:
        captured["body"] = body

    # Mail is patched per call so registration does not need a real mailbox.
    import app.mailer as mailer

    original = mailer.send_mail
    mailer.send_mail = fake_send
    try:
        created = client.post(
            "/api/auth/register",
            json={"email": email, "password": PASSWORD, "full_name": "Ada Lovelace"},
        )
        assert created.status_code == 201, created.text
        token = None
        for part in captured["body"].split():
            if "token=" in part:
                token = parse_qs(urlparse(part.strip()).query)["token"][0]
                break
        assert token
        confirmed = client.get(f"/api/auth/confirm?token={token}", follow_redirects=False)
        assert confirmed.status_code in (302, 307)
        login = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert login.status_code == 200, login.text
        cookie = client.cookies.get(settings.COOKIE_NAME)
        assert cookie
        return cookie
    finally:
        mailer.send_mail = original


def _paper(client) -> str:
    created = client.post(
        "/api/papers",
        json={"title": "Draft", "paper_type": "Empirical Study"},
    )
    assert created.status_code == 201, created.text
    return created.json()["paper_id"]


def _save_placeholder_key(client) -> None:
    saved = client.put(
        "/api/settings/llm",
        json={"xai_api_key": PLACEHOLDER_XAI_KEY, "chat_provider": "xai"},
    )
    assert saved.status_code == 200, saved.text


def _upload(client, path: str):
    return client.post(
        path,
        files={"file": ("study.txt", SAMPLE.encode(), "text/plain")},
    )


def _vectors(texts: list[str]) -> list[list[float]]:
    from app.config import settings

    return [[0.01] * settings.EMBEDDING_DIM for _ in texts]


def _saturate(
    cookie: str,
    victim,
    launch: Callable,
    total: int,
    gate: _Gate,
) -> None:
    codes: list[object] = []
    threads: list[threading.Thread] = []

    def run() -> None:
        client = _client(cookie)
        try:
            response = launch(client)
            codes.append(response.status_code)
        except Exception as exc:  # noqa: BLE001
            codes.append(exc)
        finally:
            _close(client)
            gate.mark_finished()

    for _ in range(total):
        thread = threading.Thread(target=run)
        thread.start()
        threads.append(thread)
    try:
        settled, in_slow, finished = gate.wait_settled(total)
        assert settled, (in_slow, finished, total)
        login = victim.post(
            "/api/auth/login",
            json={"email": victim.email, "password": PASSWORD},
        )
        # The sign-in is attempted while every saturated request is still
        # inside the slow call, or has already been refused.
        assert in_slow > 0 or all(isinstance(code, int) and 400 <= code < 500 for code in codes)
        assert login.status_code == 200, (login.status_code, login.text, in_slow, finished, codes)
    finally:
        gate.release.set()
        for thread in threads:
            thread.join(SETTLE_SECONDS)
        alive = [thread for thread in threads if thread.is_alive()]
        assert not alive


def test_reference_upload_does_not_pin_the_pool_during_extract(bound_engine, monkeypatch) -> None:
    from app.services import extract as extract_service

    gate = _Gate()

    def extract_pages(data: bytes, kind: str) -> list[str]:
        gate.enter()
        return [SAMPLE]

    monkeypatch.setattr(extract_service, "extract_pages", extract_pages)
    _assert_uploads(bound_engine, "/api/references", gate)


def test_reference_upload_does_not_pin_the_pool_during_embed(bound_engine, monkeypatch) -> None:
    from app.services import embeddings as embeddings_service

    gate = _Gate()

    def embed_texts(texts: list[str]) -> list[list[float]]:
        gate.enter()
        return _vectors(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed_texts)
    _assert_uploads(bound_engine, "/api/references", gate)


def test_example_upload_does_not_pin_the_pool_during_extract(bound_engine, monkeypatch) -> None:
    from app.services import extract as extract_service

    gate = _Gate()

    def extract_pages(data: bytes, kind: str) -> list[str]:
        gate.enter()
        return [SAMPLE]

    monkeypatch.setattr(extract_service, "extract_pages", extract_pages)
    _assert_uploads(bound_engine, "/api/examples", gate)


def test_example_upload_does_not_pin_the_pool_during_embed(bound_engine, monkeypatch) -> None:
    from app.services import embeddings as embeddings_service

    gate = _Gate()

    def embed_texts(texts: list[str]) -> list[list[float]]:
        gate.enter()
        return _vectors(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed_texts)
    _assert_uploads(bound_engine, "/api/examples", gate)


def test_draft_generation_does_not_pin_the_pool_during_chat(bound_engine, monkeypatch) -> None:
    from app.services import chat as chat_service

    gate = _Gate()

    def complete(prompt: str, user, llm) -> str:
        gate.enter()
        return "Draft with no citations."

    monkeypatch.setattr(chat_service, "complete", complete)
    _assert_papers(bound_engine, "generate", gate)


def test_draft_generation_does_not_pin_the_pool_during_embed(bound_engine, monkeypatch) -> None:
    from app.services import chat as chat_service
    from app.services import embeddings as embeddings_service

    gate = _Gate()

    def embed_texts(texts: list[str]) -> list[list[float]]:
        gate.enter()
        return _vectors(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed_texts)
    monkeypatch.setattr(chat_service, "complete", lambda prompt, user, llm: "Draft with no citations.")
    _assert_papers(bound_engine, "generate", gate)


def test_source_search_does_not_pin_the_pool_during_embed(bound_engine, monkeypatch) -> None:
    from app.services import embeddings as embeddings_service

    gate = _Gate()

    def embed_texts(texts: list[str]) -> list[list[float]]:
        gate.enter()
        return _vectors(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed_texts)
    attacker, victim, cookie = _pair()
    try:
        paper_ids = [_paper(attacker) for _ in range(_capacity(bound_engine))]
        lock = threading.Lock()

        def launch(client):
            with lock:
                paper_id = paper_ids.pop()
            return client.post(
                f"/api/papers/{paper_id}/retrieve",
                json={
                    "paper_type": "Empirical Study",
                    "sections": ["Introduction"],
                    "research_prompt": "gap in prior work about sleep",
                },
            )

        _saturate(cookie, victim, launch, len(paper_ids), gate)
    finally:
        _close(attacker)
        _close(victim)


def test_outline_does_not_pin_the_pool_during_embed(bound_engine, monkeypatch) -> None:
    from app.services import chat as chat_service
    from app.services import embeddings as embeddings_service

    gate = _Gate()

    def embed_texts(texts: list[str]) -> list[list[float]]:
        gate.enter()
        return _vectors(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed_texts)
    monkeypatch.setattr(
        chat_service, "complete", lambda prompt, user, llm: "## Introduction\n- one bullet"
    )
    _assert_papers(bound_engine, "outline", gate)


def test_outline_does_not_pin_the_pool_during_chat(bound_engine, monkeypatch) -> None:
    from app.services import chat as chat_service

    gate = _Gate()

    def complete(prompt: str, user, llm) -> str:
        gate.enter()
        return "## Introduction\n- one bullet"

    monkeypatch.setattr(chat_service, "complete", complete)
    _assert_papers(bound_engine, "outline", gate)


def test_interrogation_does_not_pin_the_pool_during_chat(bound_engine, monkeypatch) -> None:
    from app.services import chat as chat_service

    gate = _Gate()
    attacker, victim, cookie = _pair()
    try:
        _save_placeholder_key(attacker)
        uploaded = _upload(attacker, "/api/references")
        assert uploaded.status_code == 201, uploaded.text
        paper_id = _paper(attacker)

        def complete(prompt: str, user, llm) -> str:
            gate.enter()
            return "The study reported an association."

        monkeypatch.setattr(chat_service, "complete", complete)

        def launch(client):
            return client.post(
                f"/api/papers/{paper_id}/interrogation",
                json={"question": "What did the study find?", "sources": ["literature"]},
            )

        _saturate(cookie, victim, launch, _capacity(bound_engine), gate)
    finally:
        _close(attacker)
        _close(victim)


def _pair():
    attacker = _client()
    victim = _client()
    attacker_email = f"hold-{uuid.uuid4().hex[:12]}@example.com"
    victim_email = f"other-{uuid.uuid4().hex[:12]}@example.com"
    cookie = _confirm(attacker, attacker_email)
    _confirm(victim, victim_email)
    victim.email = victim_email
    return attacker, victim, cookie


def _assert_uploads(engine, path: str, gate: _Gate) -> None:
    attacker, victim, cookie = _pair()
    try:
        _saturate(cookie, victim, lambda client: _upload(client, path), _capacity(engine), gate)
    finally:
        _close(attacker)
        _close(victim)


def _assert_papers(engine, action: str, gate: _Gate) -> None:
    attacker, victim, cookie = _pair()
    try:
        _save_placeholder_key(attacker)
        # One paper per request so the slow calls are not serialized on one row.
        paper_ids = [_paper(attacker) for _ in range(_capacity(engine))]
        lock = threading.Lock()

        def launch(client):
            with lock:
                paper_id = paper_ids.pop()
            return client.post(
                f"/api/papers/{paper_id}/{action}",
                json={
                    "paper_type": "Empirical Study",
                    "sections": ["Introduction"],
                    "research_prompt": "gap in prior work about sleep",
                },
            )

        _saturate(cookie, victim, launch, len(paper_ids), gate)
    finally:
        _close(attacker)
        _close(victim)
