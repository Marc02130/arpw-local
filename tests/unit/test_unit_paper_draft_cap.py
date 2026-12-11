"""Spec for the per-user paper cap and the bounded draft list.

Confirmed accounts share one Postgres database. Uploads stop at a numeric cap
in the request and in a trigger (literature 500, original research 100,
examples 10). ``POST /api/papers`` and ``POST /api/papers/{id}/regenerate``
insert ``user_papers`` rows with no count, and ``GET /api/papers`` loads every
row, including ``content``, ``outline``, ``research_prompt``, and
``attribution``.

These tests fail until all of the following hold:

* Each account can store at most ``PAPER_CAP`` papers of any status. Completed
  rows count. The  ``PAPER_CAP`` + 1st insert is refused with HTTP 413 and
  detail ``CAP_DETAIL``, and the row is not stored.
* The database enforces that ceiling itself. Two concurrent inserts that both
  pass a stale count of ``PAPER_CAP - 1`` cannot both commit. The loser raises
  ``CAP_DETAIL``. A handler that counts again without holding a lock through
  the insert still fails this test.
* ``GET /api/papers`` returns at most ``LIST_LIMIT`` rows (``limit`` and
  ``offset``), and the query that loads those rows does not select the large
  text columns. ``GET /api/papers/{id}`` still returns them.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.unit

# Same numeric ceiling as original-research uploads (PRIMARY_FILE_CAP).
PAPER_CAP = 100
LIST_LIMIT = 25
CAP_DETAIL = "Paper cap of 100 papers reached"
SENTINEL = "HUGE_DRAFT_TEXT_SENTINEL"
_PAPER_TYPE = "Case Study"


def _replace_session_cookie(client, value: str) -> None:
    """Put ``value`` on the cookie the client will actually send.

    Login stores the session cookie on ``testserver.local``. ``cookies.set``
    without a domain adds a second cookie that this host does not prefer, so
    the previous account would stay signed in.
    """
    from app.config import settings

    name = settings.COOKIE_NAME
    jar = client.cookies.jar
    existing = [cookie for cookie in list(jar) if cookie.name == name]
    domain = existing[0].domain if existing else "testserver.local"
    path = existing[0].path if existing else "/"
    for cookie in existing:
        jar.clear(cookie.domain, cookie.path, cookie.name)
    client.cookies.set(name, value, domain=domain, path=path)


def _user_id(client) -> uuid.UUID:
    response = client.get("/api/auth/me")
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"])


def _count(postgres_url: str, user_id: uuid.UUID) -> int:
    engine = create_engine(postgres_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT count(*) FROM user_papers WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).scalar_one()
            )
    finally:
        engine.dispose()


def _seed(
    user_id: uuid.UUID,
    count: int,
    *,
    status: str = "draft",
    title_prefix: str = "seed",
) -> list[uuid.UUID]:
    """Insert ``count`` papers the same way the handlers do: one row each."""
    from app.db import SessionLocal
    from app.models import UserPaper

    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    ids: list[uuid.UUID] = []
    with SessionLocal() as session:
        for index in range(count):
            paper_id = uuid.uuid4()
            ids.append(paper_id)
            session.add(
                UserPaper(
                    paper_id=paper_id,
                    user_id=user_id,
                    title=f"{title_prefix}-{index:03d}",
                    paper_type=_PAPER_TYPE,
                    citation_style="APA",
                    output_format="markdown",
                    status=status,
                    created_at=base + timedelta(seconds=index),
                )
            )
        session.commit()
    return ids


def _create(client, title: str = "Draft"):
    return client.post(
        "/api/papers",
        json={"title": title, "paper_type": _PAPER_TYPE},
    )


def _signup(client, monkeypatch, label: str) -> None:
    captured: dict[str, str] = {}

    def fake_send(to: str, subject: str, body: str) -> None:
        captured["body"] = body

    monkeypatch.setattr("app.mailer.send_mail", fake_send)
    email = f"{label}-{uuid.uuid4().hex[:10]}@example.com"
    registered = client.post(
        "/api/auth/register",
        json={"email": email, "password": "correct-horse", "full_name": "Second User"},
    )
    assert registered.status_code == 201, registered.text
    token = None
    for part in captured["body"].split():
        if "token=" in part:
            token = parse_qs(urlparse(part.strip()).query)["token"][0]
            break
    assert token
    confirmed = client.get(f"/api/auth/confirm?token={token}", follow_redirects=False)
    assert confirmed.status_code == 302
    logged_in = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct-horse"},
    )
    assert logged_in.status_code == 200, logged_in.text


def _paper_load_statements(statements: list[str]) -> list[str]:
    selected: list[str] = []
    for statement in statements:
        compact = " ".join(statement.split())
        lowered = compact.lower()
        if "user_papers" not in lowered or not lowered.startswith("select"):
            continue
        if "count(" in lowered:
            continue
        selected.append(compact)
    return selected


def test_create_stops_at_cap_and_does_not_store_the_extra_row(confirmed_client, postgres_url: str) -> None:
    user_id = _user_id(confirmed_client)
    _seed(user_id, PAPER_CAP - 1)
    allowed = _create(confirmed_client, "last allowed")
    assert allowed.status_code == 201, allowed.text
    assert _count(postgres_url, user_id) == PAPER_CAP

    rejected = _create(confirmed_client, "over cap")
    assert rejected.status_code == 413, rejected.text
    assert rejected.json()["detail"] == CAP_DETAIL
    assert _count(postgres_url, user_id) == PAPER_CAP
    listed = confirmed_client.get("/api/papers")
    assert listed.status_code == 200
    titles = [row["title"] for row in listed.json()]
    assert "over cap" not in titles


def test_completed_rows_count_toward_the_cap(confirmed_client, postgres_url: str) -> None:
    user_id = _user_id(confirmed_client)
    _seed(user_id, PAPER_CAP, status="completed", title_prefix="done")
    rejected = _create(confirmed_client, "one more draft")
    assert rejected.status_code == 413, rejected.text
    assert rejected.json()["detail"] == CAP_DETAIL
    assert _count(postgres_url, user_id) == PAPER_CAP


def test_regenerate_counts_toward_the_cap_and_does_not_insert_when_refused(
    confirmed_client, postgres_url: str
) -> None:
    user_id = _user_id(confirmed_client)
    _seed(user_id, PAPER_CAP - 2)
    created = _create(confirmed_client, "versioned")
    assert created.status_code == 201, created.text
    paper_id = created.json()["paper_id"]
    assert _count(postgres_url, user_id) == PAPER_CAP - 1

    first = confirmed_client.post(f"/api/papers/{paper_id}/regenerate")
    assert first.status_code == 201, first.text
    assert first.json()["version"] == 2
    assert first.json()["paper_id"] != paper_id
    assert _count(postgres_url, user_id) == PAPER_CAP

    second = confirmed_client.post(f"/api/papers/{paper_id}/regenerate")
    assert second.status_code == 413, second.text
    assert second.json()["detail"] == CAP_DETAIL
    assert _count(postgres_url, user_id) == PAPER_CAP
    original = confirmed_client.get(f"/api/papers/{paper_id}")
    assert original.status_code == 200
    assert original.json()["version"] == 1


def test_cap_is_per_account(confirmed_client, postgres_url: str, monkeypatch) -> None:
    owner = _user_id(confirmed_client)
    _seed(owner, PAPER_CAP)
    blocked = _create(confirmed_client, "owner over cap")
    assert blocked.status_code == 413, blocked.text

    from app.config import settings

    owner_cookie = confirmed_client.cookies.get(settings.COOKIE_NAME)
    _signup(confirmed_client, monkeypatch, "other")
    other = _user_id(confirmed_client)
    allowed = _create(confirmed_client, "other account")
    assert allowed.status_code == 201, allowed.text
    assert _count(postgres_url, other) == 1
    assert _count(postgres_url, owner) == PAPER_CAP

    _replace_session_cookie(confirmed_client, owner_cookie)
    still_blocked = _create(confirmed_client, "owner still over cap")
    assert still_blocked.status_code == 413, still_blocked.text
    assert _count(postgres_url, owner) == PAPER_CAP


def test_regenerate_of_another_accounts_paper_creates_nothing(
    confirmed_client, postgres_url: str, monkeypatch
) -> None:
    owner = _user_id(confirmed_client)
    created = _create(confirmed_client, "owned")
    assert created.status_code == 201, created.text
    paper_id = created.json()["paper_id"]

    from app.config import settings

    owner_cookie = confirmed_client.cookies.get(settings.COOKIE_NAME)
    _signup(confirmed_client, monkeypatch, "intruder")
    intruder = _user_id(confirmed_client)
    _seed(intruder, PAPER_CAP, title_prefix="intruder")

    rejected = confirmed_client.post(f"/api/papers/{paper_id}/regenerate")
    assert rejected.status_code == 404, rejected.text
    assert _count(postgres_url, owner) == 1
    assert _count(postgres_url, intruder) == PAPER_CAP

    _replace_session_cookie(confirmed_client, owner_cookie)
    original = confirmed_client.get(f"/api/papers/{paper_id}")
    assert original.status_code == 200
    assert original.json()["version"] == 1
    assert _count(postgres_url, owner) == 1


def test_database_rejects_the_concurrent_insert_past_the_cap(
    confirmed_client, postgres_url: str
) -> None:
    """Two transactions each insert once, starting from ``PAPER_CAP - 1`` committed rows.

    The first insert stays uncommitted until the second has entered its insert.
    Both committing means a count that was read before the insert was not held
    until the row existed.
    """
    user_id = _user_id(confirmed_client)
    _seed(user_id, PAPER_CAP - 1)

    release_first = threading.Event()
    first_inserted = threading.Event()
    second_entered = threading.Event()
    second_finished = threading.Event()
    first_errors: list[BaseException] = []
    second_result: list[str] = []
    insert_sql = text(
        "INSERT INTO user_papers (user_id, title, paper_type) "
        "VALUES (:user_id, :title, :paper_type)"
    )

    def first() -> None:
        engine = create_engine(
            postgres_url,
            poolclass=NullPool,
            connect_args={"application_name": "paper-cap-a"},
        )
        connection = engine.connect()
        transaction = connection.begin()
        try:
            connection.execute(
                insert_sql,
                {"user_id": user_id, "title": "concurrent-a", "paper_type": _PAPER_TYPE},
            )
            first_inserted.set()
            if not release_first.wait(15):
                raise TimeoutError("second insert did not overlap the open transaction")
            transaction.commit()
        except Exception as exc:
            first_errors.append(exc)
            transaction.rollback()
            first_inserted.set()
        finally:
            connection.close()
            engine.dispose()

    def second() -> None:
        engine = create_engine(
            postgres_url,
            poolclass=NullPool,
            connect_args={
                "application_name": "paper-cap-b",
                "options": "-c statement_timeout=8000",
            },
        )
        connection = engine.connect()
        transaction = connection.begin()
        second_entered.set()
        try:
            connection.execute(
                insert_sql,
                {"user_id": user_id, "title": "concurrent-b", "paper_type": _PAPER_TYPE},
            )
            transaction.commit()
            second_result.append("committed")
        except Exception as exc:
            second_result.append(str(exc))
            transaction.rollback()
        finally:
            second_finished.set()
            connection.close()
            engine.dispose()

    worker_a = threading.Thread(target=first)
    worker_b = threading.Thread(target=second)
    worker_a.start()
    assert first_inserted.wait(10), "first insert did not finish"
    assert not first_errors, first_errors
    worker_b.start()
    assert second_entered.wait(10)

    observer = create_engine(postgres_url, poolclass=NullPool)
    overlapped = False
    try:
        deadline = datetime.now(timezone.utc) + timedelta(seconds=5)
        while datetime.now(timezone.utc) < deadline:
            if second_finished.is_set():
                overlapped = True
                break
            with observer.connect() as conn:
                waiting = conn.execute(
                    text(
                        """
                        SELECT wait_event_type, wait_event, state
                        FROM pg_stat_activity
                        WHERE application_name = 'paper-cap-b'
                          AND pid <> pg_backend_pid()
                        """
                    )
                ).first()
            if waiting is not None and waiting.wait_event is not None:
                overlapped = True
                break
            threading.Event().wait(0.05)
    finally:
        observer.dispose()

    assert overlapped, "second insert never ran while the first transaction was open"
    release_first.set()
    worker_a.join(15)
    worker_b.join(15)
    assert not first_errors, first_errors
    assert second_result, "second insert produced no result"
    assert second_result != ["committed"]
    assert CAP_DETAIL in second_result[0]
    assert _count(postgres_url, user_id) == PAPER_CAP


def test_list_pages_without_loading_large_text(confirmed_client, postgres_url: str) -> None:
    user_id = _user_id(confirmed_client)
    paper_ids = _seed(user_id, LIST_LIMIT + 5, title_prefix="listed")
    newest_id = paper_ids[-1]
    oldest_id = paper_ids[0]

    from app.db import SessionLocal
    from app.models import UserPaper

    with SessionLocal() as session:
        paper = session.get(UserPaper, newest_id)
        assert paper is not None
        paper.content = SENTINEL
        paper.outline = SENTINEL
        paper.research_prompt = SENTINEL
        paper.attribution = [SENTINEL]
        session.commit()

    from sqlalchemy import event

    from app.db import engine

    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        first_page = confirmed_client.get("/api/papers")
        limited = confirmed_client.get("/api/papers", params={"limit": 10, "offset": 0})
        oversized = confirmed_client.get("/api/papers", params={"limit": 1000, "offset": 0})
        second_page = confirmed_client.get(
            "/api/papers", params={"limit": LIST_LIMIT, "offset": LIST_LIMIT}
        )
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)

    assert first_page.status_code == 200, first_page.text
    body = first_page.json()
    assert len(body) == LIST_LIMIT
    assert SENTINEL not in first_page.text
    assert body[0]["paper_id"] == str(newest_id)
    for row in body:
        assert "content" not in row
        assert "outline" not in row
        assert "research_prompt" not in row
        assert "attribution" not in row
        assert "paper_id" in row and "title" in row and "status" in row

    assert limited.status_code == 200
    assert len(limited.json()) == 10
    assert SENTINEL not in limited.text

    assert oversized.status_code == 200
    assert len(oversized.json()) == LIST_LIMIT
    assert SENTINEL not in oversized.text

    assert second_page.status_code == 200, second_page.text
    rest = second_page.json()
    assert len(rest) == 5
    assert SENTINEL not in second_page.text
    assert rest[-1]["paper_id"] == str(oldest_id)
    first_ids = {row["paper_id"] for row in body}
    assert first_ids.isdisjoint({row["paper_id"] for row in rest})

    loads = _paper_load_statements(statements)
    assert loads, statements
    for statement in loads:
        lowered = statement.lower()
        assert " limit " in f" {lowered} " or "fetch first" in lowered
        for column in ("content", "outline", "research_prompt", "attribution"):
            assert column not in lowered, statement

    detail = confirmed_client.get(f"/api/papers/{newest_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["content"] == SENTINEL
    assert detail.json()["outline"] == SENTINEL
    assert detail.json()["research_prompt"] == SENTINEL
    assert SENTINEL in json.dumps(detail.json()["attribution"])
