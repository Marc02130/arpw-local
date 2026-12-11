"""Repeated paper sections must not multiply retrieval or chat work.

A confirmed user can POST the same real section name many times on source
search, outline, and draft generation. That list has to be handled once per
name. Doing the embed, the chunk query, or the chat call once per copy keeps
the request's pooled database connection checked out for the whole repeat, so
other work on a small pool waits or times out.

These tests fail while that repeat is still honored. They pass when each known
section is processed at most once, or when the request is refused before any
of that work. Refusing after an embed or a chat call still fails.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import TimeoutError as SATimeout
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.unit

SECTION = "Introduction"
OTHER = "Conclusion"
REPEAT = 30
EMBED_PAUSE_SECONDS = 0.05
POOL_TIMEOUT_SECONDS = 0.8
# Placeholder only. The chat client is replaced before any provider call.
PLACEHOLDER_XAI_KEY = "xai-placeholder-not-a-real-key"


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """Schema against a local Postgres when one is already up, else Testcontainers."""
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


def _use_tiny_pool(postgres_url: str):
    from app import db

    engine = create_engine(
        postgres_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_pre_ping=True,
    )
    db.engine = engine
    db.SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine


def _run_while_pool_is_watched(engine, started: threading.Event, work) -> str:
    """Return 'ok' when a second checkout finishes, or 'timeout' when the pool blocks it."""
    outcome: list[str] = []

    def waiter() -> None:
        if not started.wait(5):
            outcome.append("not-started")
            return
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SATimeout:
            outcome.append("timeout")
        else:
            outcome.append("ok")

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        work()
    finally:
        started.set()
        thread.join(timeout=POOL_TIMEOUT_SECONDS + 5)
    assert outcome, "pool watcher did not finish"
    return outcome[0]


def test_repeated_source_search_does_not_pin_the_connection_pool(
    confirmed_client, postgres_url, monkeypatch
) -> None:
    from app.services import embeddings as embeddings_service

    paper_id = _paper(confirmed_client)
    engine = _use_tiny_pool(postgres_url)
    calls: list[int] = []
    held: list[int] = []
    started = threading.Event()
    real_embed = embeddings_service.embed_texts

    def embed(texts: list[str]) -> list[list[float]]:
        calls.append(1)
        held.append(engine.pool.checkedout())
        if len(calls) == 1:
            started.set()
        result = real_embed(texts)
        time.sleep(EMBED_PAUSE_SECONDS)
        return result

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)

    response_box: list = []

    def work() -> None:
        response_box.append(
            confirmed_client.post(
                f"/api/papers/{paper_id}/retrieve",
                json={
                    "research_prompt": "gap in prior work",
                    "paper_type": "Empirical Study",
                    "sections": [SECTION] * REPEAT,
                },
            )
        )

    try:
        checkout = _run_while_pool_is_watched(engine, started, work)
    finally:
        engine.dispose()

    response = response_box[0]
    if response.status_code >= 400:
        assert len(calls) == 0, (response.status_code, len(calls), checkout, held)
        return
    assert len(calls) <= 1, (response.status_code, len(calls), checkout, held)
    assert checkout == "ok", (checkout, len(calls), held)
    assert held and min(held) >= 1, held


def test_distinct_sections_still_search(confirmed_client, monkeypatch) -> None:
    from app.services import embeddings as embeddings_service

    paper_id = _paper(confirmed_client)
    calls: list[int] = []
    real_embed = embeddings_service.embed_texts

    def embed(texts: list[str]) -> list[list[float]]:
        calls.append(1)
        return real_embed(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/retrieve",
        json={
            "research_prompt": "gap in prior work",
            "paper_type": "Empirical Study",
            "sections": [SECTION, OTHER],
        },
    )
    assert response.status_code == 200, response.text
    # Introduction is one literature match. Conclusion prefers both roles and
    # is one match. An empty library does not add the primary-source fallback.
    assert len(calls) == 2, len(calls)


def test_repeated_generate_does_not_pin_the_connection_pool(
    confirmed_client, postgres_url, monkeypatch
) -> None:
    from app.services import chat as chat_service
    from app.services import embeddings as embeddings_service

    _save_placeholder_key(confirmed_client)
    paper_id = _paper(confirmed_client)
    engine = _use_tiny_pool(postgres_url)
    embeds: list[int] = []
    chats: list[int] = []
    held_during_chat: list[int] = []
    started = threading.Event()
    real_embed = embeddings_service.embed_texts

    def embed(texts: list[str]) -> list[list[float]]:
        embeds.append(1)
        return real_embed(texts)

    def complete(prompt: str, user, llm) -> str:
        chats.append(1)
        held_during_chat.append(engine.pool.checkedout())
        if len(chats) == 1:
            started.set()
        time.sleep(EMBED_PAUSE_SECONDS)
        return "Draft with no citations."

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)
    monkeypatch.setattr(chat_service, "complete", complete)

    response_box: list = []

    def work() -> None:
        response_box.append(
            confirmed_client.post(
                f"/api/papers/{paper_id}/generate",
                json={
                    "paper_type": "Empirical Study",
                    "sections": [SECTION] * REPEAT,
                    "research_prompt": "gap in prior work",
                },
            )
        )

    try:
        checkout = _run_while_pool_is_watched(engine, started, work)
    finally:
        engine.dispose()

    response = response_box[0]
    # One section may repair once, and retrieval plus style examples embed.
    detail = (response.status_code, len(chats), len(embeds), checkout, held_during_chat[:3])
    if response.status_code >= 400:
        assert len(chats) == 0 and len(embeds) == 0, detail
        return
    assert len(chats) <= 2, detail
    assert len(embeds) <= 4, detail
    assert checkout == "ok", detail
    assert held_during_chat and min(held_during_chat) >= 1, held_during_chat


def test_distinct_sections_still_generate(confirmed_client, monkeypatch) -> None:
    from app.services import chat as chat_service
    from app.services import retrieve as retrieve_service

    _save_placeholder_key(confirmed_client)
    paper_id = _paper(confirmed_client)
    seen: list[str] = []
    real_retrieve = retrieve_service.retrieve_for_section

    def retrieve(*args, **kwargs):
        section = kwargs.get("section", args[3] if len(args) > 3 else None)
        seen.append(section)
        return real_retrieve(*args, **kwargs)

    monkeypatch.setattr(retrieve_service, "retrieve_for_section", retrieve)
    monkeypatch.setattr(
        chat_service, "complete", lambda prompt, user, llm: "Draft with no citations."
    )
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/generate",
        json={
            "paper_type": "Empirical Study",
            "sections": [SECTION, OTHER],
            "research_prompt": "gap in prior work",
        },
    )
    assert response.status_code == 200, response.text
    assert seen == [SECTION, OTHER]


def test_repeated_outline_sends_each_heading_once(confirmed_client, monkeypatch) -> None:
    from app.services import chat as chat_service
    from app.services import embeddings as embeddings_service

    _save_placeholder_key(confirmed_client)
    paper_id = _paper(confirmed_client)
    embeds: list[int] = []
    prompts: list[str] = []
    real_embed = embeddings_service.embed_texts

    def embed(texts: list[str]) -> list[list[float]]:
        embeds.append(1)
        return real_embed(texts)

    def complete(prompt: str, user, llm) -> str:
        prompts.append(prompt)
        return "## Introduction\n- one bullet"

    monkeypatch.setattr(embeddings_service, "embed_texts", embed)
    monkeypatch.setattr(chat_service, "complete", complete)
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/outline",
        json={
            "paper_type": "Empirical Study",
            "sections": [SECTION] * REPEAT,
            "research_prompt": "gap in prior work",
        },
    )
    if response.status_code >= 400:
        assert embeds == []
        assert prompts == []
        return
    assert response.status_code == 200, response.text
    assert len(prompts) == 1
    assert embeds and len(embeds) <= 2
    assert prompts[0].count(f"## {SECTION}") == 1
