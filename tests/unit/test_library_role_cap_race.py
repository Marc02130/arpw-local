"""Role changes must not pass a library cap that was stale when they were counted.

A confirmed account can move a source between supporting papers (literature,
cap 500) and original research (primary, cap 100). ``PATCH /api/references/{id}``
counts the destination, then assigns ``source_role`` and commits. The
``references_file_cap`` trigger counts the same way on ``UPDATE OF source_role``.
Neither takes the owner-row lock that ``POST /api/references`` holds from the
count through commit. Two transactions that both read the old count can both
commit, so the account keeps more files than the caps allow.

These tests fail until every role change holds that lock from before the count
until commit, and the trigger takes the same ``users`` row lock before its
count. Counting again without holding a lock across the update still fails
them: the second transaction is started only after the first update has been
sent and before that transaction commits, so it still sees the pre-commit count.

Example uploads and paper inserts are not covered. Those paths already lock
the owner row, and examples have no role to change.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.unit

PRIMARY_CAP = 100
LITERATURE_CAP = 500
PRIMARY_DETAIL = "Original research cap of 100 files reached"
LITERATURE_DETAIL = "Literature cap of 500 files reached"
_OTHER = {"primary": "literature", "literature": "primary"}


def _user_id(client) -> uuid.UUID:
    response = client.get("/api/auth/me")
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"])


def _engine(postgres_url: str, **connect_args: str):
    return create_engine(postgres_url, poolclass=NullPool, connect_args=connect_args or {})


def _assert_still(postgres_url: str, user_id: uuid.UUID, source_role: str, expected: int) -> None:
    assert _role_count(postgres_url, user_id, source_role) == expected


def _role_count(postgres_url: str, user_id: uuid.UUID, source_role: str) -> int:
    engine = _engine(postgres_url)
    try:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM "references"
                        WHERE user_id = :user_id AND source_role = :source_role
                        """
                    ),
                    {"user_id": user_id, "source_role": source_role},
                ).scalar_one()
            )
    finally:
        engine.dispose()


def _stored_role(postgres_url: str, file_id: uuid.UUID) -> str:
    engine = _engine(postgres_url)
    try:
        with engine.connect() as conn:
            return str(
                conn.execute(
                    text('SELECT source_role FROM "references" WHERE file_id = :file_id'),
                    {"file_id": file_id},
                ).scalar_one()
            )
    finally:
        engine.dispose()


def _seed(postgres_url: str, user_id: uuid.UUID, source_role: str, count: int) -> list[uuid.UUID]:
    ids = [uuid.uuid4() for _ in range(count)]
    engine = _engine(postgres_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO "references" (
                      file_id, user_id, file_name, file_size, file_path, file_type,
                      source_role, status
                    ) VALUES (
                      :file_id, :user_id, :file_name, 4, :file_path, 'text/plain',
                      :source_role, 'ready'
                    )
                    """
                ),
                [
                    {
                        "file_id": file_id,
                        "user_id": user_id,
                        "file_name": f"seed-{file_id}.txt",
                        "file_path": f"{user_id}/{file_id}.txt",
                        "source_role": source_role,
                    }
                    for file_id in ids
                ],
            )
    finally:
        engine.dispose()
    return ids


def _clients_for(cookie: str):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    first = TestClient(app, raise_server_exceptions=False)
    second = TestClient(app, raise_server_exceptions=False)
    first.__enter__()
    second.__enter__()
    first.cookies.set(settings.COOKIE_NAME, cookie)
    second.cookies.set(settings.COOKIE_NAME, cookie)
    return first, second


def _close_clients(*clients) -> None:
    for client in clients:
        client.__exit__(None, None, None)


class _Call:
    def __init__(self) -> None:
        self.status: int | None = None
        self.body: str = ""
        self.error: str = ""

    def run(self, fn: Callable[[], object]) -> None:
        try:
            response = fn()
            self.status = response.status_code
            self.body = response.text
        except Exception as exc:  # noqa: BLE001 - the request outcome is the assertion
            self.error = f"{type(exc).__name__}: {exc}"


def _overlap(
    postgres_url: str,
    first: Callable[[], object],
    second: Callable[[], object],
    *,
    while_open: Callable[[], None] | None = None,
) -> tuple[_Call, _Call]:
    """Run ``first`` up to its uncommitted write, then run ``second`` against that snapshot.

    ``second`` overlaps that write only when its own update has been sent, or
    when it is waiting on a row lock. An idle connection (``ClientRead``) is
    the open transaction between statements, and releasing there lets the
    first request commit before the second update runs.
    """
    release_first = threading.Event()
    first_flushed = threading.Event()
    second_wrote = threading.Event()
    second_finished = threading.Event()
    state = {"hold": True, "mark_second": False, "second_marked": False}
    calls = (_Call(), _Call())

    def after_flush(session: Session, _flush_context: object) -> None:
        if session.info.get("role_cap") == "b":
            second_wrote.set()
            return
        if not state["hold"]:
            return
        state["hold"] = False
        first_flushed.set()
        if not release_first.wait(20):
            raise TimeoutError("overlapped request did not finish while the first write was open")

    def after_begin(session: Session, _transaction: object, connection) -> None:
        if session.info.get("role_cap"):
            return
        if state["mark_second"] and not state["second_marked"]:
            state["second_marked"] = True
            session.info["role_cap"] = "b"
            connection.exec_driver_sql("SET application_name = 'role-cap-b'")
            connection.exec_driver_sql("SET statement_timeout = '8000'")
            return
        session.info["role_cap"] = "a"
        connection.exec_driver_sql("SET application_name = 'role-cap-a'")

    def run_second() -> None:
        try:
            calls[1].run(second)
        finally:
            second_finished.set()

    worker_a = threading.Thread(target=lambda: calls[0].run(first), name="role-cap-a")
    worker_b = threading.Thread(target=run_second, name="role-cap-b")
    event.listen(Session, "after_flush", after_flush)
    event.listen(Session, "after_begin", after_begin)
    started_b = False
    try:
        worker_a.start()
        assert first_flushed.wait(15), f"first request never reached its write: {calls[0].__dict__}"
        if while_open is not None:
            while_open()
        state["mark_second"] = True
        worker_b.start()
        started_b = True
        reason = _second_overlapped(postgres_url, second_finished, second_wrote)
        assert reason in {"wrote", "locked"}, (
            "second request did not update or wait on a lock while the first write was open: "
            f"{reason} {calls[1].__dict__}"
        )
    finally:
        release_first.set()
        worker_a.join(20)
        if started_b:
            worker_b.join(20)
        event.remove(Session, "after_flush", after_flush)
        event.remove(Session, "after_begin", after_begin)
    assert not worker_a.is_alive() and not worker_b.is_alive()
    return calls


def _second_overlapped(
    postgres_url: str,
    second_finished: threading.Event,
    second_wrote: threading.Event,
) -> str:
    observer = _engine(postgres_url)
    try:
        deadline = datetime.now(timezone.utc) + timedelta(seconds=8)
        while datetime.now(timezone.utc) < deadline:
            if second_wrote.is_set():
                return "wrote"
            with observer.connect() as conn:
                waiting = conn.execute(
                    text(
                        """
                        SELECT wait_event_type, wait_event, state
                        FROM pg_stat_activity
                        WHERE application_name = 'role-cap-b'
                          AND pid <> pg_backend_pid()
                        """
                    )
                ).first()
            if waiting is not None and waiting.wait_event_type == "Lock":
                return "locked"
            if second_finished.is_set():
                return "finished"
            threading.Event().wait(0.05)
        return "timeout"
    finally:
        observer.dispose()


def _assert_one_role_change(
    postgres_url: str,
    user_id: uuid.UUID,
    destination: str,
    cap: int,
    detail: str,
    mover_ids: list[uuid.UUID],
    calls: tuple[_Call, _Call],
) -> None:
    count = _role_count(postgres_url, user_id, destination)
    summary = [(call.status, call.error, call.body[:160]) for call in calls]
    assert count == cap, (count, summary)
    statuses = [call.status for call in calls]
    assert statuses.count(200) == 1, [(call.status, call.body, call.error) for call in calls]
    loser = next(call for call in calls if call.status != 200)
    assert loser.error == ""
    assert loser.status == 413, (loser.status, loser.body)
    assert detail in loser.body
    stored = {_stored_role(postgres_url, file_id) for file_id in mover_ids}
    assert stored == {destination, _OTHER[destination]}


def test_overlapping_role_changes_cannot_exceed_primary_cap(
    confirmed_client, postgres_url: str
) -> None:
    from app.config import settings

    user_id = _user_id(confirmed_client)
    _seed(postgres_url, user_id, "primary", PRIMARY_CAP - 1)
    movers = _seed(postgres_url, user_id, "literature", 2)
    cookie = confirmed_client.cookies.get(settings.COOKIE_NAME)
    assert cookie
    first, second = _clients_for(cookie)
    try:
        calls = _overlap(
            postgres_url,
            lambda: first.patch(f"/api/references/{movers[0]}", json={"source_role": "primary"}),
            lambda: second.patch(f"/api/references/{movers[1]}", json={"source_role": "primary"}),
            while_open=lambda: _assert_still(postgres_url, user_id, "primary", PRIMARY_CAP - 1),
        )
    finally:
        _close_clients(first, second)
    _assert_one_role_change(
        postgres_url, user_id, "primary", PRIMARY_CAP, PRIMARY_DETAIL, movers, calls
    )


def test_overlapping_role_changes_cannot_exceed_literature_cap(
    confirmed_client, postgres_url: str
) -> None:
    user_id = _user_id(confirmed_client)
    _seed(postgres_url, user_id, "literature", LITERATURE_CAP - 1)
    movers = _seed(postgres_url, user_id, "primary", 2)
    from app.config import settings

    cookie = confirmed_client.cookies.get(settings.COOKIE_NAME)
    assert cookie
    first, second = _clients_for(cookie)
    try:
        calls = _overlap(
            postgres_url,
            lambda: first.patch(f"/api/references/{movers[0]}", json={"source_role": "literature"}),
            lambda: second.patch(f"/api/references/{movers[1]}", json={"source_role": "literature"}),
            while_open=lambda: _assert_still(
                postgres_url, user_id, "literature", LITERATURE_CAP - 1
            ),
        )
    finally:
        _close_clients(first, second)
    _assert_one_role_change(
        postgres_url,
        user_id,
        "literature",
        LITERATURE_CAP,
        LITERATURE_DETAIL,
        movers,
        calls,
    )


def test_overlapping_upload_and_role_change_cannot_exceed_primary_cap(
    confirmed_client, postgres_url: str, monkeypatch
) -> None:
    """The last original-research slot cannot be taken by both a role change and an upload.

    The upload locks the account, but the role change does not, so the upload's
    lock does not keep the role change from committing the same slot. A refusal
    must happen before any new file is written.
    """
    from app.config import settings
    from app.services import files as files_service

    user_id = _user_id(confirmed_client)
    _seed(postgres_url, user_id, "primary", PRIMARY_CAP - 1)
    mover = _seed(postgres_url, user_id, "literature", 1)[0]
    written: list[str] = []
    real_write = files_service.write_bytes

    def spy(relative: str, data: bytes):
        written.append(relative)
        return real_write(relative, data)

    monkeypatch.setattr(files_service, "write_bytes", spy)
    root = Path(settings.UPLOAD_ROOT) / str(user_id)
    before = {path for path in root.rglob("*") if path.is_file()} if root.exists() else set()
    cookie = confirmed_client.cookies.get(settings.COOKIE_NAME)
    assert cookie
    first, second = _clients_for(cookie)
    body = b"A short original research note about the method and the result of the study.\n"
    try:
        calls = _overlap(
            postgres_url,
            lambda: first.patch(f"/api/references/{mover}", json={"source_role": "primary"}),
            lambda: second.post(
                "/api/references",
                files={"file": ("study.txt", body, "text/plain")},
                data={"source_role": "primary"},
            ),
            while_open=lambda: _assert_still(postgres_url, user_id, "primary", PRIMARY_CAP - 1),
        )
    finally:
        _close_clients(first, second)

    assert _role_count(postgres_url, user_id, "primary") == PRIMARY_CAP
    patch_call, upload_call = calls
    assert patch_call.status == 200, (patch_call.status, patch_call.body, patch_call.error)
    assert upload_call.error == ""
    assert upload_call.status == 413, (upload_call.status, upload_call.body)
    assert PRIMARY_DETAIL in upload_call.body
    assert _stored_role(postgres_url, mover) == "primary"
    assert written == []
    after = {path for path in root.rglob("*") if path.is_file()} if root.exists() else set()
    assert after == before


def test_reference_cap_trigger_serializes_overlapping_primary_updates(
    confirmed_client, postgres_url: str
) -> None:
    """The cap trigger itself must lock the owner before counting.

    Two updates each move one file into a role that has a single slot left.
    The first stays uncommitted until the second has entered its update.
    A trigger that counts without locking the owner lets both commits stand.
    """
    _assert_trigger_overlap(
        postgres_url,
        _user_id(confirmed_client),
        destination="primary",
        cap=PRIMARY_CAP,
        detail=PRIMARY_DETAIL,
    )


def test_reference_cap_trigger_serializes_overlapping_literature_updates(
    confirmed_client, postgres_url: str
) -> None:
    _assert_trigger_overlap(
        postgres_url,
        _user_id(confirmed_client),
        destination="literature",
        cap=LITERATURE_CAP,
        detail=LITERATURE_DETAIL,
    )


def _assert_trigger_overlap(
    postgres_url: str,
    user_id: uuid.UUID,
    *,
    destination: str,
    cap: int,
    detail: str,
) -> None:
    origin = _OTHER[destination]
    _seed(postgres_url, user_id, destination, cap - 1 - _role_count(postgres_url, user_id, destination))
    movers = _seed(postgres_url, user_id, origin, 2)
    release_first = threading.Event()
    first_updated = threading.Event()
    second_entered = threading.Event()
    second_finished = threading.Event()
    first_errors: list[BaseException] = []
    second_result: list[str] = []
    update_sql = text(
        'UPDATE "references" SET source_role = :destination WHERE file_id = :file_id'
    )

    def first() -> None:
        engine = _engine(postgres_url, application_name="role-trigger-a")
        connection = engine.connect()
        transaction = connection.begin()
        try:
            connection.execute(update_sql, {"destination": destination, "file_id": movers[0]})
            first_updated.set()
            if not release_first.wait(15):
                raise TimeoutError("second update did not overlap the open transaction")
            transaction.commit()
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            first_errors.append(exc)
            transaction.rollback()
            first_updated.set()
        finally:
            connection.close()
            engine.dispose()

    def second() -> None:
        engine = _engine(
            postgres_url,
            application_name="role-trigger-b",
            options="-c statement_timeout=8000",
        )
        connection = engine.connect()
        transaction = connection.begin()
        second_entered.set()
        try:
            connection.execute(update_sql, {"destination": destination, "file_id": movers[1]})
            transaction.commit()
            second_result.append("committed")
        except Exception as exc:  # noqa: BLE001 - the refusal is the expected outcome
            second_result.append(str(exc))
            transaction.rollback()
        finally:
            second_finished.set()
            connection.close()
            engine.dispose()

    worker_a = threading.Thread(target=first)
    worker_b = threading.Thread(target=second)
    worker_a.start()
    assert first_updated.wait(10), first_errors
    assert not first_errors, first_errors
    worker_b.start()
    assert second_entered.wait(10)

    observer = _engine(postgres_url)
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
                        SELECT wait_event_type, wait_event
                        FROM pg_stat_activity
                        WHERE application_name = 'role-trigger-b'
                          AND pid <> pg_backend_pid()
                        """
                    )
                ).first()
            if waiting is not None and waiting.wait_event_type == "Lock":
                overlapped = True
                break
            threading.Event().wait(0.05)
    finally:
        observer.dispose()

    assert overlapped, "second update never ran while the first transaction was open"
    release_first.set()
    worker_a.join(15)
    worker_b.join(15)
    assert not first_errors, first_errors
    assert second_result, "second update produced no result"
    assert second_result != ["committed"]
    assert detail in second_result[0]
    assert _role_count(postgres_url, user_id, destination) == cap
    assert _stored_role(postgres_url, movers[1]) == origin
