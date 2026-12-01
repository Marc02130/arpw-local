"""Sign-up must not tell a caller whether an email already has an account.

These tests fail while POST /api/auth/register returns a different status or
body for an address that already exists. They pass when every registration
response is the same generic result, a new row and confirmation mail are
created only for an address that was not already registered, and a unique
conflict that appears only at insert time (a lookup that ran earlier would
have missed it) is still indistinguishable from a new address.

Resend and forgot-password already return one generic body and are not part
of this oracle. Login's unconfirmed response is only returned after the
password check matches, so it is not this unauthenticated sign-up oracle.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.auth_utils import hash_password, verify_password
from app.models import EmailToken, User

pytestmark = pytest.mark.unit

_ORIGINAL_PASSWORD = "placeholder-original"
_INTRUDER_PASSWORD = "placeholder-intruder"
_ORIGINAL_NAME = "Ada Lovelace"
_INTRUDER_NAME = "Grace Hopper"


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _capture_mail(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    def fake_send(to: str, subject: str, body: str) -> None:
        sent.append({"to": to, "subject": subject, "body": body})

    monkeypatch.setattr("app.mailer.send_mail", fake_send)
    return sent


def _register(client: TestClient, email: str, password: str, full_name: str):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "full_name": full_name},
    )


def _canon(response, submitted_email: str) -> tuple[int, str | None, str]:
    variants = {
        submitted_email,
        submitted_email.strip(),
        submitted_email.strip().lower(),
        submitted_email.strip().upper(),
    }
    body = response.text
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        body = body.replace(variant, "<email>")
    return response.status_code, response.headers.get("set-cookie"), body


def _account(email: str) -> dict[str, object]:
    from app import db

    lowered = email.strip().lower()
    with Session(db.engine) as session:
        user = session.scalar(select(User).where(User.email == lowered))
        if user is None:
            return {"exists": False, "token_count": 0}
        token_count = session.scalar(
            select(func.count())
            .select_from(EmailToken)
            .where(EmailToken.user_id == user.id, EmailToken.purpose == "confirm")
        )
        return {
            "exists": True,
            "id": str(user.id),
            "full_name": user.full_name,
            "confirmed": user.email_confirmed_at is not None,
            "original_password_ok": verify_password(_ORIGINAL_PASSWORD, user.password_hash),
            "intruder_password_ok": verify_password(_INTRUDER_PASSWORD, user.password_hash),
            "token_count": int(token_count or 0),
        }


def _assert_same_public_result(existing_response, fresh_response, existing_email: str, fresh_email: str) -> None:
    existing = _canon(existing_response, existing_email)
    fresh = _canon(fresh_response, fresh_email)
    assert existing == fresh, (
        "registration responses distinguish an address that already has an account "
        f"from a new one:\nexisting={existing}\nfresh={fresh}"
    )
    account = _account(existing_email)
    assert account["exists"]
    assert account["id"] not in existing_response.text


def test_register_existing_address_matches_unknown_address(client, monkeypatch) -> None:
    sent = _capture_mail(monkeypatch)
    email = _email()
    created = _register(client, email, _ORIGINAL_PASSWORD, _ORIGINAL_NAME)
    assert created.status_code < 500
    created_account = _account(email)
    assert created_account["exists"]
    assert created_account["original_password_ok"]
    assert created_account["token_count"] == 1
    assert [mail["to"] for mail in sent] == [email]
    assert sent[0]["subject"] == "Confirm Your Email"

    raw = sent[0]["body"].split("token=", 1)[1].split()[0]
    confirmed = client.get(f"/api/auth/confirm?token={raw}", follow_redirects=False)
    assert confirmed.status_code == 302

    fresh_email = _email()
    fresh = _register(client, fresh_email, _INTRUDER_PASSWORD, _INTRUDER_NAME)
    probes = (email, email.upper(), f"  {email.upper()}  ")
    probe_responses = [
        (probe, _register(client, probe, _INTRUDER_PASSWORD, _INTRUDER_NAME)) for probe in probes
    ]

    account = _account(email)
    assert account["full_name"] == _ORIGINAL_NAME
    assert account["confirmed"] is True
    assert account["original_password_ok"] is True
    assert account["intruder_password_ok"] is False
    assert account["token_count"] == 1
    assert [mail["to"] for mail in sent] == [email, fresh_email]
    fresh_account = _account(fresh_email)
    assert fresh_account["exists"]
    assert fresh_account["intruder_password_ok"] is True
    assert fresh_account["token_count"] == 1

    mismatches: list[str] = []
    fresh_view = _canon(fresh, fresh_email)
    for probe, again in probe_responses:
        existing = _canon(again, probe)
        if existing != fresh_view or account["id"] in again.text:
            mismatches.append(f"probe={probe!r} existing={existing} fresh={fresh_view}")
    assert not mismatches, (
        "registration responses distinguish an address that already has an account "
        "from a new one:\n" + "\n".join(mismatches)
    )


def test_register_insert_conflict_matches_unknown_address(client, monkeypatch) -> None:
    """Commit a conflicting row only once the signup INSERT is about to run.

    A lookup performed before that INSERT cannot see the row. The response
    still has to match a signup for an address that was free.
    """
    sent = _capture_mail(monkeypatch)
    from app import db

    email = _email()
    holder = Session(db.engine)
    committed = {"inserts": 0}

    def release_conflict_before_insert(
        conn, cursor, statement, parameters, context, executemany
    ) -> None:
        normalized = " ".join(statement.split()).lower()
        if "insert into users" not in normalized or committed["inserts"]:
            return
        committed["inserts"] += 1
        holder.commit()

    holder.add(
        User(
            email=email,
            password_hash=hash_password(_ORIGINAL_PASSWORD),
            full_name=_ORIGINAL_NAME,
        )
    )
    holder.flush()
    event.listen(db.engine, "before_cursor_execute", release_conflict_before_insert)
    try:
        conflict = _register(client, email, _INTRUDER_PASSWORD, _INTRUDER_NAME)
    finally:
        event.remove(db.engine, "before_cursor_execute", release_conflict_before_insert)
        if holder.in_transaction():
            holder.rollback()
        holder.close()

    assert committed["inserts"] == 1
    fresh_email = _email()
    fresh = _register(client, fresh_email, _INTRUDER_PASSWORD, _INTRUDER_NAME)

    account = _account(email)
    assert account["full_name"] == _ORIGINAL_NAME
    assert account["confirmed"] is False
    assert account["original_password_ok"] is True
    assert account["intruder_password_ok"] is False
    assert account["token_count"] == 0
    assert [mail["to"] for mail in sent] == [fresh_email]
    _assert_same_public_result(conflict, fresh, email, fresh_email)

