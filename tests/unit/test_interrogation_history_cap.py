"""Corpus chat history must stay bounded per paper, per user, and per response.

`POST /api/papers/{paper_id}/interrogation` stores a user turn and an assistant
turn on every question, including when retrieval finds nothing and the chat
provider is not called. `GET /api/papers/{paper_id}/interrogation` loads every
stored turn. Those two routes are the only production reader and writer of
`interrogation_turns`.

The numbers below are maximums, not quotas the product must offer. A fix may
use a lower limit. A refused question must not insert turns. Concurrent
questions must not pass either cap by checking the count and then inserting.
One history response must not contain more than ``MAX_TURNS_PER_RESPONSE``
turns, including when the client asks for a larger page.

These tests fail until that bound exists.

Run (from the repo root, with the unit extras installed):

    pytest tests/unit/test_interrogation_history_cap.py
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.unit

# Two stored rows per accepted question (user + assistant).
MAX_TURNS_PER_PAPER = 40
MAX_TURNS_PER_USER = 64
MAX_TURNS_PER_RESPONSE = 20

# Passes the length and provider-prefix checks and is not a live credential.
PLACEHOLDER_CHAT_KEY = "xai-placeholder-not-real"

_LITERATURE = (
    "Results\n\n"
    "We found that the stored history grew without a cap and was associated "
    "with a significantly larger response than a single page of turns. "
    "These findings stayed inside the uploaded literature chunk.\n"
)


def _wide_question(seq: int) -> str:
    prefix = f"Q{seq:04d}-"
    return prefix + ("A" * (8000 - len(prefix)))


def _short_question(label: str, seq: int) -> str:
    return f"{label}-{seq:04d}-history-cap"


def _load_turns(postgres_url: str) -> list[dict[str, str]]:
    engine = create_engine(postgres_url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT turn_id::text AS turn_id,
                           paper_id::text AS paper_id,
                           user_id::text AS user_id,
                           role,
                           content
                    FROM interrogation_turns
                    """
                )
            ).mappings()
            return [dict(row) for row in rows]
    finally:
        engine.dispose()


def _for_paper(turns: list[dict[str, str]], paper_id: str) -> list[dict[str, str]]:
    return [row for row in turns if row["paper_id"] == paper_id]


def _for_user(turns: list[dict[str, str]], user_id: str) -> list[dict[str, str]]:
    return [row for row in turns if row["user_id"] == user_id]


def _history_turn_lists(payload: object) -> list[list]:
    """Every list of turn objects in a history payload, including nested pages."""
    found: list[list] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            if not node or all(isinstance(item, dict) for item in node):
                if not node or any(
                    key in node[0] for key in ("turn_id", "role", "content")
                ):
                    found.append(node)
            for item in node:
                walk(item)
            return
        if isinstance(node, dict):
            for value in node.values():
                walk(value)

    walk(payload)
    return found


def _save_placeholder_key(client: TestClient) -> None:
    saved = client.put(
        "/api/settings/llm",
        json={"xai_api_key": PLACEHOLDER_CHAT_KEY, "chat_provider": "xai"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["xai"]["configured"] is True


def _create_draft(client: TestClient, title: str) -> str:
    created = client.post(
        "/api/papers",
        json={"title": title, "paper_type": "Empirical Study"},
    )
    assert created.status_code == 201, created.text
    return str(created.json()["paper_id"])


def _user_id(client: TestClient) -> str:
    me = client.get("/api/auth/me")
    assert me.status_code == 200, me.text
    return str(me.json()["id"])


def _post_question(client: TestClient, paper_id: str, question: str) -> httpx.Response:
    return client.post(
        f"/api/papers/{paper_id}/interrogation",
        json={"question": question},
    )


def _growth_problems(
    *,
    status_code: int,
    before_paper: int,
    after_paper: int,
    before_user: int,
    after_user: int,
) -> list[str]:
    problems: list[str] = []
    paper_delta = after_paper - before_paper
    user_delta = after_user - before_user
    if status_code >= 400:
        if paper_delta != 0 or user_delta != 0:
            problems.append(
                f"status {status_code} still stored turns "
                f"(paper {before_paper}->{after_paper}, user {before_user}->{after_user})"
            )
    elif paper_delta not in (0, 2) or user_delta != paper_delta:
        problems.append(
            f"status {status_code} stored an unexpected turn delta "
            f"(paper {paper_delta}, user {user_delta})"
        )
    if after_paper > MAX_TURNS_PER_PAPER:
        problems.append(
            f"paper stored {after_paper} turns; maximum is {MAX_TURNS_PER_PAPER}"
        )
    if after_user > MAX_TURNS_PER_USER:
        problems.append(
            f"user stored {after_user} turns; maximum is {MAX_TURNS_PER_USER}"
        )
    return problems


def _ask_sequence(
    client: TestClient,
    postgres_url: str,
    user_id: str,
    papers_and_questions: list[tuple[str, list[str]]],
) -> list[str]:
    problems: list[str] = []
    for paper_id, questions in papers_and_questions:
        for question in questions:
            before = _load_turns(postgres_url)
            before_paper = len(_for_paper(before, paper_id))
            before_user = len(_for_user(before, user_id))
            response = _post_question(client, paper_id, question)
            after = _load_turns(postgres_url)
            after_paper = len(_for_paper(after, paper_id))
            after_user = len(_for_user(after, user_id))
            problems.extend(
                _growth_problems(
                    status_code=response.status_code,
                    before_paper=before_paper,
                    after_paper=after_paper,
                    before_user=before_user,
                    after_user=after_user,
                )
            )
            if problems:
                return problems
    return problems


def _history_problems(client: TestClient, paper_id: str, stored_turns: int) -> list[str]:
    problems: list[str] = []
    queries: list[dict[str, str] | None] = [
        None,
        {"limit": "100000"},
        {"page_size": "100000"},
        {"per_page": "100000"},
        {"offset": "0", "limit": "100000"},
        {"page": "1", "limit": "100000"},
        {"page": "0"},
        {"cursor": ""},
    ]
    for params in queries:
        response = client.get(f"/api/papers/{paper_id}/interrogation", params=params)
        label = "default" if params is None else "&".join(f"{k}={v}" for k, v in params.items())
        if response.status_code != 200:
            if params is None or response.status_code >= 500:
                problems.append(f"history {label} returned {response.status_code}")
            continue
        lists = _history_turn_lists(response.json())
        if not lists and stored_turns > MAX_TURNS_PER_RESPONSE:
            problems.append(f"history {label} returned no turn page")
            continue
        for turns in lists:
            if len(turns) > MAX_TURNS_PER_RESPONSE:
                problems.append(
                    f"history {label} returned {len(turns)} turns; "
                    f"maximum is {MAX_TURNS_PER_RESPONSE}"
                )
            if stored_turns > MAX_TURNS_PER_RESPONSE and len(turns) >= stored_turns:
                problems.append(
                    f"history {label} returned every stored turn ({len(turns)} of {stored_turns})"
                )
    return problems


@pytest.fixture
def provider_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"n": 0}

    def fake_complete(prompt: str, user: object, llm: object) -> str:
        calls["n"] += 1
        return "provider-called"

    monkeypatch.setattr("app.services.chat.complete", fake_complete)
    return calls


def test_empty_library_history_is_bounded(
    confirmed_client: TestClient,
    postgres_url: str,
    provider_calls: dict[str, int],
) -> None:
    """Attack path: placeholder key, no documents, questions at the 8000-character cap."""
    _save_placeholder_key(confirmed_client)
    user_id = _user_id(confirmed_client)
    paper_id = _create_draft(confirmed_client, "Empty library")
    other_id = _create_draft(confirmed_client, "Other draft")
    other_question = _short_question("other-draft", 1)
    other = _post_question(confirmed_client, other_id, other_question)
    assert other.status_code < 500, other.text

    questions = [_wide_question(i) for i in range(1, (MAX_TURNS_PER_PAPER // 2) + 4)]
    assert all(len(question) == 8000 for question in questions)
    problems = _ask_sequence(
        confirmed_client,
        postgres_url,
        user_id,
        [(paper_id, questions)],
    )
    stored = _for_paper(_load_turns(postgres_url), paper_id)
    problems.extend(_history_problems(confirmed_client, paper_id, len(stored)))

    other_page = confirmed_client.get(f"/api/papers/{other_id}/interrogation")
    flooded_page = confirmed_client.get(f"/api/papers/{paper_id}/interrogation")
    if other_page.status_code == 200 and any(question[:12] in other_page.text for question in questions):
        problems.append("history for the other draft included the flooded draft's question")
    if flooded_page.status_code == 200 and other_question in flooded_page.text:
        problems.append("history for the flooded draft included another draft's question")
    assert not problems, (
        "uncapped empty-library chat history; "
        f"provider calls during the flood={provider_calls['n']}; "
        + "; ".join(problems)
    )


def test_retrieved_passage_history_shares_the_cap(
    confirmed_client: TestClient,
    postgres_url: str,
    provider_calls: dict[str, int],
) -> None:
    """The same insert runs after a passage matches and the provider returns."""
    _save_placeholder_key(confirmed_client)
    user_id = _user_id(confirmed_client)
    uploaded = confirmed_client.post(
        "/api/references",
        files={"file": ("literature.txt", _LITERATURE.encode(), "text/plain")},
        data={"source_role": "literature"},
    )
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["status"] == "ready", uploaded.text
    paper_id = _create_draft(confirmed_client, "Indexed library")
    questions = [
        _short_question("retrieved", i) for i in range(1, (MAX_TURNS_PER_PAPER // 2) + 4)
    ]
    first = _post_question(confirmed_client, paper_id, questions[0])
    assert first.status_code == 200, first.text
    assert first.json()["passages"], first.text
    assert provider_calls["n"] >= 1

    problems = _ask_sequence(
        confirmed_client,
        postgres_url,
        user_id,
        [(paper_id, questions[1:])],
    )
    stored = len(_for_paper(_load_turns(postgres_url), paper_id))
    problems.extend(_history_problems(confirmed_client, paper_id, stored))
    assert not problems, "; ".join(problems)


def test_turn_cap_is_per_user_and_does_not_spend_another_account(
    confirmed_client: TestClient,
    postgres_url: str,
    provider_calls: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save_placeholder_key(confirmed_client)
    user_id = _user_id(confirmed_client)
    with _confirmed_client(monkeypatch) as other:
        _save_placeholder_key(other)
        other_user = _user_id(other)
        other_paper = _create_draft(other, "Other account")
        warmup = _short_question("separate-account", 0)
        before = len(_for_user(_load_turns(postgres_url), other_user))
        warmed = _post_question(other, other_paper, warmup)
        warmed_rows = _for_user(_load_turns(postgres_url), other_user)
        assert warmed.status_code == 200, warmed.text
        assert len(warmed_rows) == before + 2
    papers = [
        _create_draft(confirmed_client, "Draft A"),
        _create_draft(confirmed_client, "Draft B"),
    ]
    per_paper = (MAX_TURNS_PER_PAPER // 2) + 3
    problems = _ask_sequence(
        confirmed_client,
        postgres_url,
        user_id,
        [
            (papers[0], [_short_question("user-a", i) for i in range(per_paper)]),
            (papers[1], [_short_question("user-b", i) for i in range(per_paper)]),
        ],
    )
    assert not problems, "; ".join(problems)

    with _confirmed_client(monkeypatch) as other:
        _save_placeholder_key(other)
        other_id = _user_id(other)
        other_paper = _create_draft(other, "Other account")
        question = _short_question("separate-account", 1)
        before = len(_for_user(_load_turns(postgres_url), other_id))
        response = _post_question(other, other_paper, question)
        after_rows = _for_user(_load_turns(postgres_url), other_id)
        assert response.status_code == 200, response.text
        assert len(after_rows) == before + 2
        assert all(row["paper_id"] == other_paper for row in after_rows)
        owner_page = confirmed_client.get(f"/api/papers/{papers[0]}/interrogation")
        assert question not in owner_page.text


@contextmanager
def _confirmed_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from app.main import app

    captured: dict[str, str] = {}

    def fake_send(to: str, subject: str, body: str) -> None:
        captured["body"] = body

    monkeypatch.setattr("app.mailer.send_mail", fake_send)
    with TestClient(app) as client:
        email = f"user-{uuid.uuid4().hex[:12]}@example.com"
        registered = client.post(
            "/api/auth/register",
            json={"email": email, "password": "correct-horse", "full_name": "Grace Hopper"},
        )
        assert registered.status_code == 201, registered.text
        token = None
        for part in captured["body"].split():
            if "token=" in part:
                token = parse_qs(urlparse(part.strip()).query)["token"][0]
                break
        assert token
        confirmed = client.get(f"/api/auth/confirm?token={token}", follow_redirects=False)
        assert confirmed.status_code < 400, confirmed.text
        login = client.post(
            "/api/auth/login",
            json={"email": email, "password": "correct-horse"},
        )
        assert login.status_code == 200, login.text
        yield client


def test_concurrent_questions_cannot_pass_the_cap(
    confirmed_client: TestClient,
    postgres_url: str,
    provider_calls: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count check that runs again before the insert must still reject the extras."""
    from app import db
    from app.config import settings

    _save_placeholder_key(confirmed_client)
    user_id = _user_id(confirmed_client)
    paper_ids = [
        _create_draft(confirmed_client, "Race A"),
        _create_draft(confirmed_client, "Race B"),
    ]
    cookie = confirmed_client.cookies.get("arpw_session")
    assert cookie

    monkeypatch.setattr(settings, "DB_POOL_SIZE", 40)
    monkeypatch.setattr(settings, "DB_MAX_OVERFLOW", 40)
    old_engine = db.engine
    db.configure_engine(postgres_url)
    old_engine.dispose()

    jobs: list[tuple[str, str]] = []
    for index, paper_id in enumerate(paper_ids):
        for seq in range((MAX_TURNS_PER_PAPER // 2) + 8):
            jobs.append((paper_id, _short_question(f"race-{index}", seq)))

    results = asyncio.run(_burst(confirmed_client.app, cookie, jobs))
    stored = _for_user(_load_turns(postgres_url), user_id)
    problems: list[str] = []
    if len(stored) > MAX_TURNS_PER_USER:
        problems.append(
            f"concurrent posts stored {len(stored)} turns for one user; "
            f"maximum is {MAX_TURNS_PER_USER}"
        )
    accepted = {
        (paper_id, question)
        for paper_id, question, status_code in results
        if status_code < 400
    }
    refused = {
        (paper_id, question)
        for paper_id, question, status_code in results
        if status_code >= 400
    }
    for paper_id in paper_ids:
        paper_rows = _for_paper(stored, paper_id)
        if len(paper_rows) > MAX_TURNS_PER_PAPER:
            problems.append(
                f"concurrent posts stored {len(paper_rows)} turns on {paper_id}; "
                f"maximum is {MAX_TURNS_PER_PAPER}"
            )
        user_rows = [row for row in paper_rows if row["role"] == "user"]
        assistant_rows = [row for row in paper_rows if row["role"] == "assistant"]
        if len(paper_rows) != len(user_rows) + len(assistant_rows):
            problems.append(f"unexpected role on {paper_id}")
        if len(user_rows) != len(assistant_rows):
            problems.append(
                f"paper {paper_id} stored {len(user_rows)} user turns and "
                f"{len(assistant_rows)} assistant turns"
            )
        for row in user_rows:
            key = (paper_id, row["content"])
            if key in refused:
                problems.append(
                    f"refused question was stored on {paper_id}: {row['content']}"
                )
            elif key not in accepted:
                problems.append(f"stored question was not accepted: {row['content']}")
    assert not problems, "; ".join(problems)


async def _burst(
    app: object,
    cookie: str,
    jobs: list[tuple[str, str]],
) -> list[tuple[str, str, int]]:
    import anyio

    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = len(jobs) + 4
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:

        async def one(paper_id: str, question: str) -> tuple[str, str, int]:
            response = await client.post(
                f"/api/papers/{paper_id}/interrogation",
                json={"question": question},
                headers={"cookie": f"arpw_session={cookie}"},
            )
            return paper_id, question, response.status_code

        return list(await asyncio.gather(*(one(paper_id, question) for paper_id, question in jobs)))
