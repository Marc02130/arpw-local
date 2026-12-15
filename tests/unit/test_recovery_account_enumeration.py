"""Password reset and confirmation resend must not reveal which addresses exist.

Both handlers answer with one generic message. As written, a confirmed address
on forgot-password, and an unconfirmed address on resend-confirmation, also
spend the shared hourly mail budget and commit a new email token. Any other
address returns after the account lookup. A caller who omits Origin (a missing
Origin is allowed) can tell those cases apart: filling the budget by probing
an address changes whether a later reset for an account the caller controls
is issued, and the database work behind the probe is larger for the matching
account state.

These tests fail while either difference remains. They pass when every address
state produces the same public responses, the same effect on a later reset
from that client, and the same database work.

POST /api/auth/register is not covered. It reserves a mail-budget slot before
the insert, so it does not share this conditional reserve. The extra
confirmation-token write on the new-address path is a separate timing
question and is left untested.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.auth_utils import hash_password
from app.config import settings
from app.models import EmailToken, User

pytestmark = [pytest.mark.unit, pytest.mark.security]

_FORGOT = "/api/auth/forgot-password"
_RESEND = "/api/auth/resend-confirmation"
_PLACEHOLDER_PASSWORD = "placeholder-password"
# Small stand-in for the shipped hourly cap so the probe can fill it.
_MAIL_BUDGET = 2

_hosts = 0


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _host() -> str:
    global _hosts
    _hosts += 1
    return f"198.51.100.{_hosts}"


def _add_user(email: str, *, confirmed: bool) -> None:
    from app import db

    with Session(db.engine) as session:
        session.add(
            User(
                email=email,
                password_hash=hash_password(_PLACEHOLDER_PASSWORD),
                full_name="Casey Research",
                email_confirmed_at=datetime.now(timezone.utc) if confirmed else None,
            )
        )
        session.commit()


def _live_reset_tokens(email: str) -> int:
    from app import db

    with Session(db.engine) as session:
        user_id = session.scalar(select(User.id).where(User.email == email))
        if user_id is None:
            return 0
        count = session.scalar(
            select(func.count())
            .select_from(EmailToken)
            .where(
                EmailToken.user_id == user_id,
                EmailToken.purpose == "reset",
                EmailToken.used_at.is_(None),
            )
        )
        return int(count or 0)


def _public(response) -> tuple[int, str, str | None]:
    return response.status_code, response.text, response.headers.get("set-cookie")


def _capture_recipients(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record who the mailer was asked to deliver to, then run the real mailer.

    Delivery itself fails closed when no mail server is listening. The recipient
    list is the signal a caller would see in their own mailbox.
    """
    from app.mailer import send_mail

    recipients: list[str] = []

    def wrapper(to: str, subject: str, body: str) -> None:
        recipients.append(to)
        send_mail(to, subject, body)

    monkeypatch.setattr("app.mailer.send_mail", wrapper)
    return recipients


def _client(app, host: str) -> TestClient:
    return TestClient(app, client=(host, 50000))


def _probe_effect(
    app, endpoint: str, probe_email: str, observer_email: str, recipients: list[str]
) -> tuple:
    """Fill the mail budget with `probe_email`, then ask to reset `observer_email`."""
    views: list[tuple[int, str, str | None]] = []
    with _client(app, _host()) as http:
        for _ in range(_MAIL_BUDGET):
            views.append(_public(http.post(endpoint, json={"email": probe_email})))
        before = _live_reset_tokens(observer_email)
        del recipients[:]
        follow = http.post(_FORGOT, json={"email": observer_email})
        issued = _live_reset_tokens(observer_email) - before
        observer_mail = recipients.count(observer_email)
    return tuple(views), _public(follow), issued, observer_mail


def test_recovery_probe_does_not_reveal_address_state(client, monkeypatch) -> None:
    """Probing an address must not change whether the caller's own reset is issued.

    The caller has no session and sends no Origin header. Confirmed, unconfirmed,
    and unknown addresses have to leave the same public responses and the same
    number of live reset tokens for an account the caller controls.
    """
    recipients = _capture_recipients(monkeypatch)
    monkeypatch.setattr(settings, "AUTH_EMAIL_RATE_PER_HOUR", _MAIL_BUDGET)
    from app.routers import auth as auth_router

    assert auth_router.settings.AUTH_EMAIL_RATE_PER_HOUR == _MAIL_BUDGET

    confirmed = _email()
    unconfirmed = _email()
    _add_user(confirmed, confirmed=True)
    _add_user(unconfirmed, confirmed=False)
    unknown = _email()
    addresses = {
        "confirmed": confirmed,
        "unconfirmed": unconfirmed,
        "unknown": unknown,
    }

    mismatches: list[str] = []
    for endpoint in (_FORGOT, _RESEND):
        effects = {}
        for kind, probe_email in addresses.items():
            observer = _email()
            _add_user(observer, confirmed=True)
            effects[kind] = _probe_effect(
                client.app, endpoint, probe_email, observer, recipients
            )
        distinct = set(effects.values())
        if len(distinct) != 1:
            mismatches.append(f"{endpoint}: {effects}")
    assert not mismatches, (
        "recovery probes reveal whether an address is confirmed, unconfirmed, "
        "or unknown:\n" + "\n".join(mismatches)
    )


class _Work:
    def __init__(self) -> None:
        self.verbs: list[str] = []
        self.commits = 0
        self.rollbacks = 0

    def counts(self) -> tuple:
        return (tuple(sorted(Counter(self.verbs).items())), self.commits, self.rollbacks)


def _verb(statement: str) -> str:
    text = " ".join(statement.split())
    if not text:
        return "EMPTY"
    return text.split(" ", 1)[0].upper()


def _measure(engine: Engine, call):
    work = _Work()

    def before_cursor(conn, cursor, statement, parameters, context, executemany) -> None:
        work.verbs.append(_verb(statement))

    def on_commit(conn) -> None:
        work.commits += 1

    def on_rollback(conn) -> None:
        work.rollbacks += 1

    event.listen(engine, "before_cursor_execute", before_cursor)
    event.listen(engine, "commit", on_commit)
    event.listen(engine, "rollback", on_rollback)
    try:
        result = call()
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor)
        event.remove(engine, "commit", on_commit)
        event.remove(engine, "rollback", on_rollback)
    return result, work


def test_recovery_database_work_matches_for_every_address_state(client, monkeypatch) -> None:
    """The statements and transaction boundaries must not depend on account state.

    A larger path is the timing signal: the hourly mail-budget check, the
    rate-limit reserve and its commit, and the token-table writes run only for
    one account state today.
    """
    _capture_recipients(monkeypatch)
    from app import db

    confirmed = _email()
    unconfirmed = _email()
    _add_user(confirmed, confirmed=True)
    _add_user(unconfirmed, confirmed=False)
    unknown = _email()
    addresses = (confirmed, unconfirmed, unknown)

    mismatches: list[str] = []
    for endpoint in (_FORGOT, _RESEND):
        measured: list[tuple] = []
        public: list[tuple] = []
        for probe_email in addresses:
            def once(email: str = probe_email, path: str = endpoint):
                with _client(client.app, _host()) as http:
                    return http.post(path, json={"email": email})

            response, work = _measure(db.engine, once)
            public.append(_public(response))
            measured.append(work.counts())
        if len(set(public)) != 1 or len(set(measured)) != 1:
            mismatches.append(
                f"{endpoint}: public={public} work={measured}"
            )
    assert not mismatches, (
        "recovery handlers do different database work depending on whether "
        "the address is confirmed, unconfirmed, or unknown:\n" + "\n".join(mismatches)
    )
