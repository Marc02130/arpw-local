"""Citation text must be capped before it is stored.

A confirmed user can PATCH /api/references/{file_id} with citation_text.
The cap is 4000 characters (a few thousand). Longer values are rejected and
must not replace the citation already stored. The references.citation_text
column must also reject longer values, so Crossref fill and lookup cannot
persist them either.

These tests fail while citation_text is an unbounded string.

Run from the repository root (Docker required for the Postgres fixture):

    pytest tests/unit/test_citation_text_bounds.py
"""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy.exc import DataError, IntegrityError

pytestmark = [pytest.mark.unit]

# A few thousand characters: long enough for a real reference, far below the
# proxy body limit that otherwise bounds a single request.
CITATION_TEXT_MAX = 4000

_NOTE = (
    "Introduction\n\n"
    "A methods note long enough to chunk for the citation bounds test. "
    "Local results are summarized here and nowhere else.\n"
)


def _upload(client, body: str = _NOTE, name: str = "bounds.txt"):
    return client.post(
        "/api/references",
        files={"file": (name, body.encode(), "text/plain")},
        data={"source_role": "literature"},
    )


def _stored_citation(file_id: str) -> str | None:
    from app.db import SessionLocal
    from app.models import Reference

    session = SessionLocal()
    try:
        row = session.get(Reference, UUID(file_id))
        assert row is not None
        return row.citation_text
    finally:
        session.close()


def _listed_citation(client, file_id: str) -> str | None:
    listed = client.get("/api/references")
    assert listed.status_code == 200
    match = [row for row in listed.json() if row["file_id"] == file_id]
    assert len(match) == 1
    return match[0]["citation_text"]


class _CrossrefResponse:
    def __init__(self, title: str) -> None:
        self.status_code = 200
        self._title = title

    def json(self) -> dict:
        # Shape read by app.services.bibliographic.lookup_crossref.
        return {
            "message": {
                "title": [self._title],
                "author": [{"family": "Doe", "given": "Ada"}],
                "issued": {"date-parts": [[2020]]},
                "container-title": ["Journal of Testing"],
            }
        }


def _crossref_client(title: str):
    class Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def get(self, url, headers=None):
            assert str(url).startswith("https://api.crossref.org/works/")
            return _CrossrefResponse(title)

    return Client


def test_patch_accepts_citation_at_cap_and_list_returns_it(confirmed_client) -> None:
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    citation = "S" * CITATION_TEXT_MAX

    patched = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": citation},
    )
    assert patched.status_code == 200
    assert patched.json()["citation_text"] == citation

    assert _listed_citation(confirmed_client, file_id) == citation
    assert _stored_citation(file_id) == citation


def test_patch_rejects_over_cap_citation_without_replacing_stored_text(
    confirmed_client,
) -> None:
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    kept = "Doe, A. (2020). A short title. Journal of Testing."
    saved = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": kept},
    )
    assert saved.status_code == 200

    over = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": "D" * (CITATION_TEXT_MAX + 1)},
    )
    stored = _stored_citation(file_id)
    stored_len = 0 if stored is None else len(stored)
    listed = _listed_citation(confirmed_client, file_id)
    listed_len = 0 if listed is None else len(listed)
    assert stored_len == len(kept)
    assert listed_len == len(kept)
    assert stored == kept
    assert listed == kept
    assert over.status_code in {413, 422}


def test_patch_rejects_multimegabyte_citation_without_storing(confirmed_client) -> None:
    """A citation of 2_000_000 characters is under the 55m proxy limit."""
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    kept = "Kept before huge citation."
    saved = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": kept},
    )
    assert saved.status_code == 200

    huge = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": "H" * 2_000_000},
    )
    stored = _stored_citation(file_id)
    stored_len = 0 if stored is None else len(stored)
    listed = _listed_citation(confirmed_client, file_id)
    listed_len = 0 if listed is None else len(listed)
    assert stored_len == len(kept)
    assert listed_len == len(kept)
    assert huge.status_code in {413, 422}


def test_database_column_rejects_citation_over_cap(confirmed_client) -> None:
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    kept = "Kept citation."
    saved = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": kept},
    )
    assert saved.status_code == 200

    from app.db import SessionLocal
    from app.models import Reference

    session = SessionLocal()
    try:
        row = session.get(Reference, UUID(file_id))
        assert row is not None
        row.citation_text = "E" * (CITATION_TEXT_MAX + 1)
        with pytest.raises((IntegrityError, DataError)):
            session.commit()
        session.rollback()
    finally:
        session.close()

    assert _stored_citation(file_id) == kept


def test_lookup_stores_short_crossref_citation(confirmed_client, monkeypatch) -> None:
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    monkeypatch.setattr(
        "app.services.bibliographic.httpx.Client",
        _crossref_client("Bounded title"),
    )
    response = confirmed_client.post(
        "/api/citations/lookup",
        json={"file_id": file_id, "doi": "10.1000/bounds"},
    )
    assert response.status_code == 200
    text = response.json()["citation_text"]
    assert text is not None
    assert len(text) <= CITATION_TEXT_MAX
    assert "Bounded title" in text
    assert _stored_citation(file_id) == text


def test_lookup_does_not_store_over_cap_crossref_citation(
    confirmed_client, monkeypatch
) -> None:
    uploaded = _upload(confirmed_client)
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    kept = "Kept before lookup."
    saved = confirmed_client.patch(
        f"/api/references/{file_id}",
        json={"citation_text": kept},
    )
    assert saved.status_code == 200
    monkeypatch.setattr(
        "app.services.bibliographic.httpx.Client",
        _crossref_client("T" * 20_000),
    )
    response = confirmed_client.post(
        "/api/citations/lookup",
        json={"file_id": file_id, "doi": "10.1000/bounds"},
    )
    stored = _stored_citation(file_id)
    stored_len = 0 if stored is None else len(stored)
    listed = _listed_citation(confirmed_client, file_id)
    listed_len = 0 if listed is None else len(listed)
    assert stored_len == len(kept)
    assert listed_len == len(kept)
    assert response.status_code in {400, 413, 422}


def test_ingest_fill_does_not_store_over_cap_crossref_citation(
    confirmed_client, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.services.bibliographic.httpx.Client",
        _crossref_client("T" * 20_000),
    )
    body = (
        "Introduction\n\n"
        "A methods note long enough to chunk for the citation bounds test. "
        "See https://doi.org/10.1000/bounds for the record.\n"
    )
    uploaded = _upload(confirmed_client, body=body, name="doi-bounds.txt")
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    stored = _stored_citation(file_id)
    stored_len = 0 if stored is None else len(stored)
    listed = _listed_citation(confirmed_client, file_id)
    listed_len = 0 if listed is None else len(listed)
    assert stored_len <= CITATION_TEXT_MAX
    assert listed_len <= CITATION_TEXT_MAX
