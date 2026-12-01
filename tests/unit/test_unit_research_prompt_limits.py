"""Oversized research prompts and outlines must be refused before embedding or saving.

A research prompt of a few thousand characters is a normal request. Anything longer
than the cap already used for interrogation questions (8000 characters) has to be
rejected on every body that accepts the field, before retrieval embeds it and before
a paper row is updated. These tests fail while that cap is missing.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = [pytest.mark.unit]

# Same ceiling as InterrogateBody.question. A few thousand characters is enough
# for a research prompt; 8000 matches the cap the product already enforces.
MAX_PROMPT_CHARS = 8000
PLACEHOLDER_LLM_KEY = "xai-placeholder-not-a-secret"


def _text(n: int, mark: str) -> str:
    assert 0 < len(mark) <= n
    return mark + ("a" * (n - len(mark)))


def _paper(client) -> str:
    created = client.post(
        "/api/papers",
        json={"title": "Prompt cap", "paper_type": "Literature Review"},
    )
    assert created.status_code == 201, created.text
    return created.json()["paper_id"]


def _install_embed_spy(monkeypatch):
    import app.services.embeddings as embeddings_service

    real = embeddings_service.embed_texts
    calls: list[list[str]] = []

    def wrapped(texts: list[str]) -> list[list[float]]:
        calls.append(list(texts))
        return real(texts)

    monkeypatch.setattr(embeddings_service, "embed_texts", wrapped)
    return calls


def _reject_chat(monkeypatch) -> list[str]:
    prompts: list[str] = []

    def complete(prompt: str, *_args, **_kwargs) -> str:
        prompts.append(prompt)
        return "should-not-be-saved"

    monkeypatch.setattr("app.services.chat.complete", complete)
    return prompts


def _allow_chat(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.chat.complete",
        lambda *_args, **_kwargs: "## Abstract\n- bounded prompt",
    )


def _arm_llm(client) -> None:
    response = client.put(
        "/api/settings/llm",
        json={"xai_api_key": PLACEHOLDER_LLM_KEY, "chat_provider": "xai"},
    )
    assert response.status_code == 200, response.text


def _assert_rejected(response, field: str) -> None:
    assert response.status_code == 422, response.text[:400]
    locs = []
    detail = response.json().get("detail")
    if isinstance(detail, list):
        locs = [item.get("loc", ()) for item in detail]
    assert any(field in loc for loc in locs), response.text[:400]


def _assert_not_embedded(calls: list[list[str]], payload: str) -> None:
    flat = [text for batch in calls for text in batch]
    assert not flat, f"embed ran {len(flat)} time(s); first length {len(flat[0]) if flat else 0}"
    assert all(payload not in text for text in flat)


def _set_stored_prompt(paper_id: str, value: str) -> None:
    from app.db import SessionLocal
    from app.models import UserPaper

    with SessionLocal() as session:
        paper = session.get(UserPaper, uuid.UUID(paper_id))
        assert paper is not None
        paper.research_prompt = value
        session.commit()


def test_retrieve_rejects_oversize_prompt_before_embed(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS + 1, "OVERSIZE")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/retrieve",
        json={
            "research_prompt": payload,
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
        },
    )
    _assert_rejected(response, "research_prompt")
    _assert_not_embedded(calls, payload)


def test_retrieve_keeps_request_prompt_when_stored_prompt_is_oversize(
    confirmed_client, monkeypatch
) -> None:
    """The string that was length-checked is the string that is embedded.

    A stored research_prompt that never passed the request check must not be
    substituted in after the body is accepted.
    """
    calls = _install_embed_spy(monkeypatch)
    paper_id = _paper(confirmed_client)
    stored = _text(MAX_PROMPT_CHARS + 5000, "STORED")
    _set_stored_prompt(paper_id, stored)
    payload = _text(120, "REQUEST")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/retrieve",
        json={
            "research_prompt": payload,
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
        },
    )
    assert response.status_code == 200, response.text[:400]
    flat = [text for batch in calls for text in batch]
    assert flat, "retrieval must embed the accepted request prompt"
    assert any(payload in text for text in flat)
    assert all(stored not in text for text in flat)
    assert all(len(text) <= MAX_PROMPT_CHARS + 500 for text in flat)


def test_retrieve_accepts_prompt_at_cap(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS, "ATCAP")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/retrieve",
        json={
            "research_prompt": payload,
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
        },
    )
    assert response.status_code == 200, response.text[:400]
    flat = [text for batch in calls for text in batch]
    assert any(payload in text for text in flat)


def test_patch_rejects_oversize_prompt_and_outline_without_saving(confirmed_client) -> None:
    paper_id = _paper(confirmed_client)
    original = confirmed_client.patch(
        f"/api/papers/{paper_id}",
        json={"research_prompt": "kept prompt", "outline": "kept outline"},
    )
    assert original.status_code == 200, original.text
    response = confirmed_client.patch(
        f"/api/papers/{paper_id}",
        json={
            "research_prompt": _text(MAX_PROMPT_CHARS + 1, "BIGPROMPT"),
            "outline": _text(MAX_PROMPT_CHARS + 1, "BIGOUTLINE"),
        },
    )
    _assert_rejected(response, "research_prompt")
    assert any(
        "outline" in loc
        for loc in (
            item.get("loc", ())
            for item in response.json().get("detail", [])
            if isinstance(item, dict)
        )
    )
    got = confirmed_client.get(f"/api/papers/{paper_id}")
    assert got.status_code == 200
    assert got.json()["research_prompt"] == "kept prompt"
    assert got.json()["outline"] == "kept outline"


def test_patch_accepts_prompt_and_outline_at_cap(confirmed_client) -> None:
    paper_id = _paper(confirmed_client)
    prompt = _text(MAX_PROMPT_CHARS, "PROMPTCAP")
    outline = _text(MAX_PROMPT_CHARS, "OUTLINECAP")
    response = confirmed_client.patch(
        f"/api/papers/{paper_id}",
        json={"research_prompt": prompt, "outline": outline},
    )
    assert response.status_code == 200, response.text[:400]
    assert response.json()["research_prompt"] == prompt
    assert response.json()["outline"] == outline


def test_outline_rejects_oversize_prompt_before_embed(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    chat_prompts = _reject_chat(monkeypatch)
    _arm_llm(confirmed_client)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS + 1, "OUTLINEPROMPT")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/outline",
        json={
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": payload,
        },
    )
    _assert_rejected(response, "research_prompt")
    _assert_not_embedded(calls, payload)
    assert chat_prompts == []
    got = confirmed_client.get(f"/api/papers/{paper_id}")
    assert got.json()["outline"] == ""
    assert got.json()["research_prompt"] == ""


def test_outline_accepts_prompt_at_cap(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    _allow_chat(monkeypatch)
    _arm_llm(confirmed_client)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS, "OUTLINEOK")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/outline",
        json={
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": payload,
        },
    )
    assert response.status_code == 200, response.text[:400]
    flat = [text for batch in calls for text in batch]
    assert any(payload in text for text in flat)


def test_generate_rejects_oversize_prompt_before_embed(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    chat_prompts = _reject_chat(monkeypatch)
    _arm_llm(confirmed_client)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS + 1, "GENERATEPROMPT")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/generate",
        json={
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": payload,
        },
    )
    _assert_rejected(response, "research_prompt")
    _assert_not_embedded(calls, payload)
    assert chat_prompts == []
    got = confirmed_client.get(f"/api/papers/{paper_id}")
    assert got.json()["research_prompt"] == ""
    assert got.json()["content"] == ""
    assert got.json()["status"] == "draft"


def test_generate_accepts_prompt_at_cap(confirmed_client, monkeypatch) -> None:
    calls = _install_embed_spy(monkeypatch)
    _allow_chat(monkeypatch)
    _arm_llm(confirmed_client)
    paper_id = _paper(confirmed_client)
    payload = _text(MAX_PROMPT_CHARS, "GENERATEOK")
    response = confirmed_client.post(
        f"/api/papers/{paper_id}/generate",
        json={
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": payload,
            "citation_style": "APA",
            "output_format": "markdown",
        },
    )
    assert response.status_code == 200, response.text[:400]
    flat = [text for batch in calls for text in batch]
    assert any(payload in text for text in flat)
    got = confirmed_client.get(f"/api/papers/{paper_id}")
    assert got.json()["research_prompt"] == payload


def test_local_embed_passes_the_full_prompt_to_the_model(monkeypatch) -> None:
    """The non-stub embedding path hands the query to the model unchanged."""
    from app.config import settings
    from app.services import embeddings as embeddings_service

    captured: dict[str, list[str]] = {}

    class _Model:
        def embed(self, batch):
            captured["batch"] = list(batch)
            return [[0.01] * settings.EMBEDDING_DIM for _ in batch]

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(embeddings_service, "_get_model", lambda: _Model())
    payload = _text(MAX_PROMPT_CHARS + 1, "MODEL")
    vectors = embeddings_service.embed_texts([payload])
    assert vectors and len(vectors[0]) == settings.EMBEDDING_DIM
    assert captured["batch"] == [payload]
