"""Sign-in guessing must stop before another password check runs.

These tests are the spec for the missing limit. They fail while login will
keep verifying candidate passwords, and they pass once that stops.

Contract:

- ``LOGIN_FAILURE_BUDGET`` failed verifications are allowed. Each returns 401.
  The next sign-in is 429, does not call the password checker, and does not
  set ``arpw_session``.
- Failed verifications are counted per account and per client host. The
  account budget applies to every client. The host budget applies to every
  account, including addresses that are not registered.
- The host is the ASGI client host (the TCP peer). The source port, an
  ``Origin`` header, and ``X-Forwarded-For`` do not open a new budget.
  ``POST /api/auth/login`` stays reachable with no ``Origin`` and with an
  origin outside the allowlist, and those requests consume the budget.
- The budget is shared by every process that uses the same database, so a
  second worker cannot start a fresh count.
- A successful sign-in does not consume the failure budget. A different
  account on a different host can still sign in while one account or host
  is blocked.
- Passwords shorter than 8 characters are rejected with 422 on register,
  login, and reset-password. A rejected register does not create the user.
  A rejected reset does not replace the stored hash and does not set a
  session.

Not asserted here: ``POST /api/auth/register`` can still run a password hash
on every call; confirmation and reset mail keep their existing per-user cap;
retrieval of uploaded chunk text and a live chat completion use the same
session gate as the paper and settings reads below, and are not called.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import bcrypt
import pytest

ROOT = Path(__file__).resolve().parents[2]
API_ROOT = ROOT / "api"

pytestmark = pytest.mark.unit

LOGIN_FAILURE_BUDGET = 5
RIGHT = "placeholder-password"
WRONG = "wrong-password-value"
SIX = "abcdef"
SEVEN = "abcdefg"
EIGHT = "abcdefgh"
DRAFT_BODY = "researcher-draft-body"

_CHILD = r"""
import json
import os
import sys

sys.path.insert(0, os.environ["API_ROOT"])

import bcrypt
from fastapi.testclient import TestClient

import app.auth_utils as auth_utils
from app.main import app

calls = {"n": 0}
real = bcrypt.checkpw


def wrapped(password, hashed):
    calls["n"] += 1
    return real(password, hashed)


auth_utils.bcrypt.checkpw = wrapped

headers = {}
if os.environ.get("PROBE_XFF"):
    headers["X-Forwarded-For"] = os.environ["PROBE_XFF"]
if os.environ.get("PROBE_ORIGIN"):
    headers["Origin"] = os.environ["PROBE_ORIGIN"]

paper_id = os.environ.get("PROBE_PAPER_ID") or ""
with TestClient(app, client=(os.environ["PROBE_HOST"], int(os.environ["PROBE_PORT"]))) as client:
    login = client.post(
        "/api/auth/login",
        json={"email": os.environ["PROBE_EMAIL"], "password": os.environ["PROBE_PASSWORD"]},
        headers=headers,
    )
    papers = client.get("/api/papers")
    one = client.get(f"/api/papers/{paper_id}") if paper_id else None
    refs = client.get("/api/references")
    llm = client.get("/api/settings/llm")
    cookie = login.headers.get("set-cookie", "")
    body = None
    if one is not None and one.status_code == 200:
        body = one.json().get("content")
    print(
        json.dumps(
            {
                "status": login.status_code,
                "checkpw": calls["n"],
                "cookie": "arpw_session=" in cookie,
                "papers": papers.status_code,
                "paper": None if one is None else one.status_code,
                "paper_body": body,
                "references": refs.status_code,
                "llm": llm.status_code,
            }
        )
    )
"""


def _psycopg_url(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return url
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _alembic_upgrade(url: str) -> None:
    api_root = str(API_ROOT)
    saved = sys.path[:]
    try:
        sys.path[:] = [p for p in sys.path if p != api_root]
        from alembic import command
        from alembic.config import Config
    finally:
        sys.path[:] = saved

    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def login_database_url() -> Iterator[str]:
    """Same database the other API tests use, without requiring Docker when one is already set."""
    if os.environ.get("ARPW_USE_COMPOSE_DB") == "1" and os.environ.get("DATABASE_URL"):
        url = _psycopg_url(os.environ["DATABASE_URL"])
        _alembic_upgrade(url)
        yield url
        return
    if not shutil.which("docker"):
        pytest.skip("docker is not available")
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16") as postgres:
        url = _psycopg_url(postgres.get_connection_url())
        os.environ["DATABASE_URL"] = url
        _alembic_upgrade(url)
        yield url


@pytest.fixture
def api(login_database_url: str):
    from fastapi.testclient import TestClient

    from app import db
    from app.main import app

    db.configure_engine(login_database_url)
    os.environ["DATABASE_URL"] = login_database_url
    with TestClient(app) as client:
        yield client


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _peer(client, host: str, port: int = 50000) -> None:
    """Treat the next requests as a new TCP peer and drop any session cookie."""
    client.cookies.clear()
    client._transport.client = (host, port)


def _capture_mail(monkeypatch) -> dict[str, str]:
    captured: dict[str, str] = {}

    def fake_send(to: str, subject: str, body: str) -> None:
        captured["body"] = body

    monkeypatch.setattr("app.mailer.send_mail", fake_send)
    return captured


def _token_from_body(body: str) -> str:
    for part in body.split():
        if "token=" in part:
            return parse_qs(urlparse(part.strip()).query)["token"][0]
    raise AssertionError("mail body had no token")


def _confirm(client, monkeypatch, email: str, password: str) -> None:
    captured = _capture_mail(monkeypatch)
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "full_name": "Ada Lovelace"},
    )
    assert response.status_code == 201, response.text
    token = _token_from_body(captured["body"])
    confirmed = client.get(f"/api/auth/confirm?token={token}", follow_redirects=False)
    assert confirmed.status_code == 302


def _watch_checkpw(monkeypatch) -> list[int]:
    calls = [0]
    real = bcrypt.checkpw

    def wrapped(password: bytes, hashed: bytes) -> bool:
        calls[0] += 1
        return real(password, hashed)

    monkeypatch.setattr("app.auth_utils.bcrypt.checkpw", wrapped)
    return calls


def _login(client, email: str, password: str, headers: dict[str, str] | None = None):
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers=headers,
    )


def _session_view(client, paper_id: str) -> dict[str, object]:
    papers = client.get("/api/papers")
    one = client.get(f"/api/papers/{paper_id}")
    refs = client.get("/api/references")
    llm = client.get("/api/settings/llm")
    body = one.json().get("content") if one.status_code == 200 else None
    return {
        "papers": papers.status_code,
        "paper": one.status_code,
        "paper_body": body,
        "references": refs.status_code,
        "llm": llm.status_code,
    }


def _assert_blocked(response, calls: list[int], before: int, view: dict[str, object]) -> None:
    cookie = response.headers.get("set-cookie", "")
    assert response.status_code == 429, (
        f"status={response.status_code} cookie={'arpw_session=' in cookie} "
        f"checkpw_delta={calls[0] - before} view={view}"
    )
    assert "arpw_session=" not in cookie
    assert calls[0] == before
    assert view == {
        "papers": 401,
        "paper": 401,
        "paper_body": None,
        "references": 401,
        "llm": 401,
    }


def _probe(env: dict[str, str]) -> dict[str, object]:
    child_env = os.environ.copy()
    child_env.update(env)
    child_env["API_ROOT"] = str(API_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", _CHILD],
        env=child_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_account_guesses_stop_for_every_client(api, monkeypatch) -> None:
    """Wrong passwords stop being checked, including from a second address."""
    calls = _watch_checkpw(monkeypatch)
    email = _email()
    _peer(api, "203.0.113.10")
    _confirm(api, monkeypatch, email, RIGHT)
    signed_in = _login(api, email, RIGHT)
    assert signed_in.status_code == 200
    created = api.post(
        "/api/papers",
        json={"title": "Draft", "paper_type": "Literature Review"},
    )
    assert created.status_code == 201, created.text
    paper_id = created.json()["paper_id"]
    from app.db import SessionLocal
    from app.models import UserPaper

    with SessionLocal() as session:
        paper = session.get(UserPaper, uuid.UUID(paper_id))
        assert paper is not None
        paper.content = DRAFT_BODY
        session.commit()

    _peer(api, "203.0.113.20", 41000)
    for _ in range(LOGIN_FAILURE_BUDGET):
        before = calls[0]
        failed = _login(api, email, WRONG)
        assert failed.status_code == 401, failed.text
        assert failed.json()["detail"] == "Invalid email or password"
        assert "arpw_session=" not in failed.headers.get("set-cookie", "")
        assert calls[0] == before + 1

    before = calls[0]
    guessed = _login(api, email, RIGHT, headers={"X-Forwarded-For": "198.51.100.200"})
    view = _session_view(api, paper_id)
    _assert_blocked(guessed, calls, before, view)

    before = calls[0]
    forged_origin = _login(api, email, RIGHT, headers={"Origin": "http://evil.example"})
    _assert_blocked(forged_origin, calls, before, _session_view(api, paper_id))

    _peer(api, "203.0.113.21", 41001)
    before = calls[0]
    other_peer = _login(api, email, RIGHT)
    _assert_blocked(other_peer, calls, before, _session_view(api, paper_id))

    other_email = _email()
    _peer(api, "203.0.113.30")
    _confirm(api, monkeypatch, other_email, RIGHT)
    allowed = _login(api, other_email, RIGHT)
    assert allowed.status_code == 200
    assert "arpw_session=" in allowed.headers.get("set-cookie", "")
    assert api.get("/api/papers").status_code == 200
    assert api.get("/api/settings/llm").status_code == 200


def test_host_budget_survives_a_second_process_and_ignores_forwarded_headers(
    api, monkeypatch
) -> None:
    """One peer's failures bind that host for every account and every worker."""
    calls = _watch_checkpw(monkeypatch)
    victim = _email()
    bystander = _email()
    fresh = _email()
    _peer(api, "198.51.100.40")
    _confirm(api, monkeypatch, victim, RIGHT)
    _confirm(api, monkeypatch, bystander, RIGHT)
    _confirm(api, monkeypatch, fresh, RIGHT)

    _peer(api, "198.51.100.10", 50000)
    for index in range(LOGIN_FAILURE_BUDGET):
        before = calls[0]
        failed = _login(api, f"missing-{index}-{uuid.uuid4().hex[:8]}@example.com", WRONG)
        assert failed.status_code == 401, failed.text
        assert calls[0] == before + 1

    blocked = _probe(
        {
            "PROBE_HOST": "198.51.100.10",
            "PROBE_PORT": "50099",
            "PROBE_EMAIL": bystander,
            "PROBE_PASSWORD": RIGHT,
            "PROBE_XFF": "203.0.113.250",
            "PROBE_ORIGIN": "http://evil.example",
        }
    )
    assert blocked["status"] == 429, blocked
    assert blocked["checkpw"] == 0
    assert blocked["cookie"] is False
    assert blocked["papers"] == 401
    assert blocked["references"] == 401
    assert blocked["llm"] == 401

    allowed = _probe(
        {
            "PROBE_HOST": "198.51.100.41",
            "PROBE_PORT": "50000",
            "PROBE_EMAIL": fresh,
            "PROBE_PASSWORD": RIGHT,
        }
    )
    assert allowed["status"] == 200, allowed
    assert allowed["cookie"] is True
    assert allowed["papers"] == 200
    assert allowed["checkpw"] == 1


def test_unknown_account_guesses_stop_hashing(api, monkeypatch) -> None:
    """Rotating unknown addresses still exhausts the client host budget."""
    calls = _watch_checkpw(monkeypatch)
    email = _email()
    _peer(api, "203.0.113.51")
    _confirm(api, monkeypatch, email, RIGHT)

    _peer(api, "203.0.113.50")
    for index in range(LOGIN_FAILURE_BUDGET):
        before = calls[0]
        failed = _login(api, f"nobody-{index}-{uuid.uuid4().hex[:8]}@example.com", WRONG)
        assert failed.status_code == 401, failed.text
        assert calls[0] == before + 1

    before = calls[0]
    blocked = _login(
        api,
        f"nobody-final-{uuid.uuid4().hex[:8]}@example.com",
        WRONG,
        headers={"X-Forwarded-For": "192.0.2.40", "Origin": "http://evil.example"},
    )
    assert blocked.status_code == 429, blocked.text
    assert calls[0] == before

    before = calls[0]
    targeted = _login(api, email, RIGHT)
    assert targeted.status_code == 429, targeted.text
    assert "arpw_session=" not in targeted.headers.get("set-cookie", "")
    assert calls[0] == before
    assert api.get("/api/papers").status_code == 401
    assert api.get("/api/references").status_code == 401
    assert api.get("/api/settings/llm").status_code == 401


def test_short_passwords_are_rejected_without_creating_a_user(api, monkeypatch) -> None:
    calls = _watch_checkpw(monkeypatch)
    _capture_mail(monkeypatch)
    email = _email()
    _peer(api, "203.0.113.60")
    for password in (SIX, SEVEN):
        assert len(password) < 8
        before = calls[0]
        rejected = api.post(
            "/api/auth/register",
            json={"email": email, "password": password, "full_name": "Ada Lovelace"},
        )
        assert rejected.status_code == 422, rejected.text
        assert calls[0] == before

    created = api.post(
        "/api/auth/register",
        json={"email": email, "password": EIGHT, "full_name": "Ada Lovelace"},
    )
    assert created.status_code == 201, created.text

    confirmed_email = _email()
    _peer(api, "203.0.113.61")
    _confirm(api, monkeypatch, confirmed_email, EIGHT)
    before = calls[0]
    short_login = _login(api, confirmed_email, SIX)
    assert short_login.status_code == 422, short_login.text
    assert calls[0] == before
    seven = _login(api, confirmed_email, SEVEN)
    assert seven.status_code == 422, seven.text
    assert calls[0] == before
    allowed = _login(api, confirmed_email, EIGHT)
    assert allowed.status_code == 200, allowed.text


def test_reset_rejects_a_short_password_without_changing_the_hash(api, monkeypatch) -> None:
    email = _email()
    _peer(api, "203.0.113.70")
    _confirm(api, monkeypatch, email, RIGHT)
    captured = _capture_mail(monkeypatch)
    forgot = api.post("/api/auth/forgot-password", json={"email": email})
    assert forgot.status_code == 200, forgot.text
    token = _token_from_body(captured["body"])
    for password in (SIX, SEVEN):
        rejected = api.post(
            "/api/auth/reset-password",
            json={"token": token, "password": password},
        )
        assert rejected.status_code == 422, rejected.text
        assert "arpw_session=" not in rejected.headers.get("set-cookie", "")
        assert api.get("/api/auth/me").status_code == 401
    still = _login(api, email, RIGHT)
    assert still.status_code == 200, still.text
    api.cookies.clear()
    short = _login(api, email, SIX)
    assert short.status_code == 422, short.text
    assert "arpw_session=" not in short.headers.get("set-cookie", "")
    assert api.get("/api/auth/me").status_code == 401
