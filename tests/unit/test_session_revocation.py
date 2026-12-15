"""Sessions must die on password reset and on sign-out.

A cookie is a signed user id plus an expiry. These tests issue a real
cookie through login or password reset, then reset the password again or
sign out, and replay the earlier cookie on every authenticated route.

They fail while an unexpired cookie issued before that event is still
accepted. They pass once every authenticated request rejects that cookie
and does not change the account. The cookie issued by the reset itself,
and a cookie issued by a later login, must still be accepted. Another
user's cookie must keep working.

Authenticated routes covered here:

- GET and PATCH /api/auth/me
- GET and PUT /api/settings/llm
- GET and POST /api/references, PATCH and DELETE /api/references/{id}
- GET and POST /api/examples, DELETE /api/examples/{id}
- POST /api/citations/lookup
- GET and POST /api/papers
- GET, PATCH, and DELETE /api/papers/{id}
- POST /api/papers/{id}/regenerate
- GET /api/papers/{id}/export.docx
- POST /api/papers/{id}/retrieve
- GET and POST /api/papers/{id}/pins, DELETE /api/papers/{id}/pins/{pin_id}
- GET and POST /api/papers/{id}/interrogation
- POST /api/papers/{id}/outline
- POST /api/papers/{id}/generate

Chat completions are patched to fail the test if a revoked cookie reaches
them, so the replay does not call a provider.
"""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


@pytest.fixture(scope="session")
def revocation_database_url(request: pytest.FixtureRequest):
    """Use DATABASE_URL when asked, otherwise the shared Testcontainers database.

    The shared fixture skips before that branch when docker is not on PATH.
    """
    if os.environ.get("ARPW_USE_COMPOSE_DB") == "1" and os.environ.get("DATABASE_URL"):
        from tests.conftest import _alembic_upgrade, _psycopg_url

        url = _psycopg_url(os.environ["DATABASE_URL"])
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url
        return
    yield request.getfixturevalue("postgres_url")


@pytest.fixture
def client(revocation_database_url: str):
    from app import db
    from app.main import app

    db.configure_engine(revocation_database_url)
    with TestClient(app) as test_client:
        yield test_client

_ORIGINAL_PASSWORD = "correct-horse"
_RESET_PASSWORD = "new-horse-battery"
_SECOND_RESET_PASSWORD = "third-horse-battery"
_PLACEHOLDER_OPENAI_KEY = "placeholder-not-a-secret"
_SAMPLE_TEXT = (
    "Rivers wear stone into smooth bends over many quiet seasons in the valley. "
    "The draft keeps this sentence so a library file has a real chunk."
)


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _token_from_body(body: str) -> str:
    for part in body.split():
        if "token=" in part:
            return parse_qs(urlparse(part.strip()).query)["token"][0]
    raise AssertionError("confirmation or reset mail had no token")


def _capture_mail(monkeypatch) -> dict[str, str]:
    captured: dict[str, str] = {}

    def fake_send(to: str, subject: str, body: str) -> None:
        captured["to"] = to
        captured["subject"] = subject
        captured["body"] = body

    monkeypatch.setattr("app.mailer.send_mail", fake_send)
    return captured


def _issued_session(response) -> str:
    from app.config import settings

    name = settings.COOKIE_NAME
    values: list[str] = []
    for header in response.headers.get_list("set-cookie"):
        for part in header.split(";"):
            part = part.strip()
            prefix = f"{name}="
            if part.startswith(prefix):
                values.append(part[len(prefix) :])
    values = [value for value in values if value and value != '""']
    assert len(values) == 1
    return values[0]


def _distinct(left: str, right: str) -> None:
    if left == right:
        raise AssertionError(
            "two session cookies were identical, so this test cannot tell them apart"
        )


def _register_confirmed(client: TestClient, monkeypatch, *, password: str) -> str:
    captured = _capture_mail(monkeypatch)
    email = _email()
    created = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "full_name": "Ada Lovelace"},
    )
    assert created.status_code == 201, created.status_code
    raw = _token_from_body(captured["body"])
    confirm = client.get(f"/api/auth/confirm?token={raw}", follow_redirects=False)
    assert confirm.status_code == 302
    return email


def _login(client: TestClient, email: str, password: str) -> str:
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.status_code
    return _issued_session(response)


def _reset(client: TestClient, monkeypatch, email: str, password: str) -> str:
    captured = _capture_mail(monkeypatch)
    forgot = client.post("/api/auth/forgot-password", json={"email": email})
    assert forgot.status_code == 200, forgot.status_code
    raw = _token_from_body(captured["body"])
    response = client.post(
        "/api/auth/reset-password",
        json={"token": raw, "password": password},
    )
    assert response.status_code == 200, response.status_code
    return _issued_session(response)


def _use(client: TestClient, token: str) -> None:
    from app.config import settings

    client.cookies.clear()
    client.cookies.set(settings.COOKIE_NAME, token)


def _attacker(token: str) -> TestClient:
    from app.main import app

    client = TestClient(app)
    _use(client, token)
    return client


def _block_chat(monkeypatch) -> list[bool]:
    import app.services.chat as chat

    calls: list[bool] = []

    def _complete(*args, **kwargs):
        calls.append(True)
        raise chat.MissingLlmKey("xai")

    monkeypatch.setattr(chat, "complete", _complete)
    return calls


def _fingerprint(value: str | None) -> str:
    return hashlib.sha256((value or "").encode()).hexdigest()


def _upload_files() -> list[str]:
    from app.config import settings

    root = Path(settings.UPLOAD_ROOT).resolve()
    if not root.exists():
        return []
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def _vector_id(file_id: str) -> str:
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import ReferenceVector

    with SessionLocal() as session:
        row = session.scalar(
            select(ReferenceVector).where(ReferenceVector.file_id == uuid.UUID(file_id))
        )
        assert row is not None, "library upload did not store a chunk"
        return str(row.vector_id)


def _reference_on_disk(file_id: str) -> bool:
    from app.db import SessionLocal
    from app.models import Reference
    from app.services import files as files_service

    with SessionLocal() as session:
        doc = session.get(Reference, uuid.UUID(file_id))
        assert doc is not None
        return files_service.resolve_under_root(doc.file_path).is_file()


def _upload(client: TestClient, path: str) -> str:
    response = client.post(
        path,
        files={"file": ("notes.txt", _SAMPLE_TEXT.encode(), "text/plain")},
    )
    assert response.status_code == 201, response.status_code
    return response.json()["file_id"]


def _snapshot(client: TestClient, paper_id: str) -> dict:
    me = client.get("/api/auth/me")
    papers = client.get("/api/papers")
    one = client.get(f"/api/papers/{paper_id}")
    pins = client.get(f"/api/papers/{paper_id}/pins")
    settings_response = client.get("/api/settings/llm")
    references = client.get("/api/references")
    examples = client.get("/api/examples")
    assert me.status_code == 200, me.status_code
    assert papers.status_code == 200, papers.status_code
    assert one.status_code == 200, one.status_code
    assert pins.status_code == 200, pins.status_code
    assert settings_response.status_code == 200, settings_response.status_code
    assert references.status_code == 200, references.status_code
    assert examples.status_code == 200, examples.status_code
    llm = settings_response.json()
    paper_rows = papers.json()
    return {
        "full_name": me.json()["full_name"],
        "paper_ids": sorted(row["paper_id"] for row in paper_rows),
        "titles": {row["paper_id"]: row["title"] for row in paper_rows},
        "contents": {row["paper_id"]: row["content"] for row in paper_rows},
        "outlines": {row["paper_id"]: row["outline"] for row in paper_rows},
        "prompts": {row["paper_id"]: row["research_prompt"] for row in paper_rows},
        "pin_count": len(pins.json()),
        "chat_provider": llm["chat_provider"],
        "xai_configured": llm["xai"]["configured"],
        "openai_configured": llm["openai"]["configured"],
        "xai_last4_fp": _fingerprint(llm["xai"]["last4"]),
        "openai_last4_fp": _fingerprint(llm["openai"]["last4"]),
        "reference_ids": sorted(row["file_id"] for row in references.json()),
        "reference_roles": {row["file_id"]: row["source_role"] for row in references.json()},
        "citations": {row["file_id"]: row["citation_text"] for row in references.json()},
        "example_ids": sorted(row["file_id"] for row in examples.json()),
        "files": _upload_files(),
    }


def _prepare_account(client: TestClient, monkeypatch) -> dict:
    email = _register_confirmed(client, monkeypatch, password=_ORIGINAL_PASSWORD)
    time.sleep(1.1)
    login_cookie = _login(client, email, _ORIGINAL_PASSWORD)
    _use(client, login_cookie)
    kept = client.post(
        "/api/papers",
        json={"title": "Kept draft", "paper_type": "Empirical Study"},
    )
    doomed = client.post(
        "/api/papers",
        json={"title": "Doomed draft", "paper_type": "Case Study"},
    )
    assert kept.status_code == 201, kept.status_code
    assert doomed.status_code == 201, doomed.status_code
    paper_id = kept.json()["paper_id"]
    saved = client.put(
        "/api/settings/llm",
        json={"chat_provider": "xai", "xai_api_key": "xai-placeholder-not-a-secret"},
    )
    assert saved.status_code == 200, saved.status_code
    reference_id = _upload(client, "/api/references")
    example_id = _upload(client, "/api/examples")
    assert _reference_on_disk(reference_id)
    return {
        "email": email,
        "login_cookie": login_cookie,
        "paper_id": paper_id,
        "doomed_id": doomed.json()["paper_id"],
        "reference_id": reference_id,
        "example_id": example_id,
        "vector_id": _vector_id(reference_id),
    }


def _replay_revoked(monkeypatch, token: str, account: dict, other_paper_id: str) -> None:
    calls = _block_chat(monkeypatch)
    attacker = _attacker(token)
    paper_id = account["paper_id"]
    doomed_id = account["doomed_id"]
    reference_id = account["reference_id"]
    example_id = account["example_id"]
    pin_id = str(uuid.uuid4())
    calls_made: list[tuple[str, object]] = [
        ("GET /api/auth/me", attacker.get("/api/auth/me")),
        (
            "PATCH /api/auth/me",
            attacker.patch("/api/auth/me", json={"full_name": "Stolen Name"}),
        ),
        ("GET /api/papers", attacker.get("/api/papers")),
        (
            "POST /api/papers",
            attacker.post(
                "/api/papers",
                json={"title": "Stolen draft", "paper_type": "Literature Review"},
            ),
        ),
        ("GET /api/papers/{id}", attacker.get(f"/api/papers/{paper_id}")),
        (
            "PATCH /api/papers/{id}",
            attacker.patch(
                f"/api/papers/{paper_id}",
                json={"title": "Stolen title", "research_prompt": "stolen", "outline": "stolen"},
            ),
        ),
        ("DELETE /api/papers/{doomed}", attacker.delete(f"/api/papers/{doomed_id}")),
        (
            "DELETE /api/papers/{other}",
            attacker.delete(f"/api/papers/{other_paper_id}"),
        ),
        (
            "PATCH /api/papers/{other}",
            attacker.patch(f"/api/papers/{other_paper_id}", json={"title": "Stolen other"}),
        ),
        (
            "POST /api/papers/{id}/regenerate",
            attacker.post(f"/api/papers/{paper_id}/regenerate"),
        ),
        ("GET /api/papers/{id}/export.docx", attacker.get(f"/api/papers/{paper_id}/export.docx")),
        (
            "POST /api/papers/{id}/retrieve",
            attacker.post(
                f"/api/papers/{paper_id}/retrieve",
                json={
                    "paper_type": "Empirical Study",
                    "research_prompt": "rivers",
                    "sections": ["Abstract"],
                },
            ),
        ),
        ("GET /api/papers/{id}/pins", attacker.get(f"/api/papers/{paper_id}/pins")),
        (
            "POST /api/papers/{id}/pins",
            attacker.post(
                f"/api/papers/{paper_id}/pins",
                json={
                    "file_id": reference_id,
                    "vector_id": account["vector_id"],
                    "target_section": "Introduction",
                },
            ),
        ),
        (
            "DELETE /api/papers/{id}/pins/{pin_id}",
            attacker.delete(f"/api/papers/{paper_id}/pins/{pin_id}"),
        ),
        (
            "GET /api/papers/{id}/interrogation",
            attacker.get(f"/api/papers/{paper_id}/interrogation"),
        ),
        (
            "POST /api/papers/{id}/interrogation",
            attacker.post(
                f"/api/papers/{paper_id}/interrogation",
                json={"question": "What does the draft claim?"},
            ),
        ),
        (
            "POST /api/papers/{id}/outline",
            attacker.post(
                f"/api/papers/{paper_id}/outline",
                json={
                    "paper_type": "Empirical Study",
                    "sections": ["Abstract"],
                    "research_prompt": "rivers",
                },
            ),
        ),
        (
            "POST /api/papers/{id}/generate",
            attacker.post(
                f"/api/papers/{paper_id}/generate",
                json={
                    "paper_type": "Empirical Study",
                    "sections": ["Abstract"],
                    "research_prompt": "rivers",
                },
            ),
        ),
        ("GET /api/settings/llm", attacker.get("/api/settings/llm")),
        (
            "PUT /api/settings/llm",
            attacker.put(
                "/api/settings/llm",
                json={
                    "chat_provider": "openai",
                    "openai_api_key": _PLACEHOLDER_OPENAI_KEY,
                },
            ),
        ),
        ("GET /api/references", attacker.get("/api/references")),
        (
            "POST /api/references",
            attacker.post(
                "/api/references",
                files={"file": ("stolen.txt", _SAMPLE_TEXT.encode(), "text/plain")},
            ),
        ),
        (
            "PATCH /api/references/{id}",
            attacker.patch(
                f"/api/references/{reference_id}",
                json={"source_role": "primary", "citation_text": "Stolen citation"},
            ),
        ),
        ("DELETE /api/references/{id}", attacker.delete(f"/api/references/{reference_id}")),
        ("GET /api/examples", attacker.get("/api/examples")),
        (
            "POST /api/examples",
            attacker.post(
                "/api/examples",
                files={"file": ("stolen.txt", _SAMPLE_TEXT.encode(), "text/plain")},
            ),
        ),
        ("DELETE /api/examples/{id}", attacker.delete(f"/api/examples/{example_id}")),
        (
            "POST /api/citations/lookup",
            attacker.post("/api/citations/lookup", json={"file_id": str(uuid.uuid4())}),
        ),
    ]
    accepted = [
        f"{name} -> {response.status_code}"
        for name, response in calls_made
        if response.status_code != 401
    ]
    assert not accepted, "revoked session was accepted: " + ", ".join(accepted)
    assert calls == [], "revoked session reached the chat client"
    attacker.close()


def _other_user(client: TestClient, monkeypatch) -> tuple[str, str]:
    email = _register_confirmed(client, monkeypatch, password=_ORIGINAL_PASSWORD)
    cookie = _login(client, email, _ORIGINAL_PASSWORD)
    _use(client, cookie)
    created = client.post(
        "/api/papers",
        json={"title": "Other draft", "paper_type": "Theoretical Paper"},
    )
    assert created.status_code == 201, created.status_code
    client.cookies.clear()
    return cookie, created.json()["paper_id"]


def test_password_reset_rejects_sessions_issued_before_the_reset(client, monkeypatch) -> None:
    other_cookie, other_paper_id = _other_user(client, monkeypatch)
    account = _prepare_account(client, monkeypatch)
    _use(client, account["login_cookie"])
    before = _snapshot(client, account["paper_id"])
    assert client.get("/api/auth/me").status_code == 200

    time.sleep(1.1)
    first_reset = _reset(client, monkeypatch, account["email"], _RESET_PASSWORD)
    _distinct(account["login_cookie"], first_reset)
    old_login = client.post(
        "/api/auth/login",
        json={"email": account["email"], "password": _ORIGINAL_PASSWORD},
    )
    assert old_login.status_code == 401

    _use(client, first_reset)
    assert client.get("/api/auth/me").status_code == 200
    _replay_revoked(monkeypatch, account["login_cookie"], account, other_paper_id)
    _use(client, first_reset)
    assert _snapshot(client, account["paper_id"]) == before

    time.sleep(1.1)
    second_reset = _reset(client, monkeypatch, account["email"], _SECOND_RESET_PASSWORD)
    _distinct(first_reset, second_reset)
    _use(client, second_reset)
    assert client.get("/api/auth/me").status_code == 200
    _replay_revoked(monkeypatch, first_reset, account, other_paper_id)
    _use(client, second_reset)
    assert _snapshot(client, account["paper_id"]) == before
    assert _reference_on_disk(account["reference_id"])

    _use(client, other_cookie)
    other_me = client.get("/api/auth/me")
    other_papers = client.get("/api/papers")
    assert other_me.status_code == 200
    assert other_papers.status_code == 200
    assert [row["paper_id"] for row in other_papers.json()] == [other_paper_id]
    assert other_papers.json()[0]["title"] == "Other draft"

    fresh = _login(client, account["email"], _SECOND_RESET_PASSWORD)
    _distinct(second_reset, fresh)
    _use(client, fresh)
    assert client.get("/api/papers").status_code == 200


def test_sign_out_rejects_copied_and_older_sessions(client, monkeypatch) -> None:
    other_cookie, other_paper_id = _other_user(client, monkeypatch)
    account = _prepare_account(client, monkeypatch)
    older = account["login_cookie"]
    time.sleep(1.1)
    newer = _login(client, account["email"], _ORIGINAL_PASSWORD)
    _distinct(older, newer)
    _use(client, newer)
    before = _snapshot(client, account["paper_id"])
    _use(client, older)
    assert client.get("/api/auth/me").status_code == 200

    _use(client, newer)
    signed_out = client.post("/api/auth/logout")
    assert signed_out.status_code == 204

    _replay_revoked(monkeypatch, older, account, other_paper_id)
    copied = _attacker(newer)
    copied_me = copied.get("/api/auth/me")
    copied_papers = copied.get("/api/papers")
    copied_create = copied.post(
        "/api/papers",
        json={"title": "Stolen after sign-out", "paper_type": "Literature Review"},
    )
    copied.close()
    still_copied = [
        f"{name} -> {response.status_code}"
        for name, response in (
            ("GET /api/auth/me", copied_me),
            ("GET /api/papers", copied_papers),
            ("POST /api/papers", copied_create),
        )
        if response.status_code != 401
    ]
    assert not still_copied, "signed-out session was accepted: " + ", ".join(still_copied)

    fresh = _login(client, account["email"], _ORIGINAL_PASSWORD)
    _distinct(newer, fresh)
    _use(client, fresh)
    assert _snapshot(client, account["paper_id"]) == before
    assert _reference_on_disk(account["reference_id"])

    _use(client, other_cookie)
    assert client.get("/api/auth/me").status_code == 200
    other_papers = client.get("/api/papers")
    assert other_papers.status_code == 200
    assert other_papers.json()[0]["title"] == "Other draft"
