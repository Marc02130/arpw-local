from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import release_connection
from app.models import InterrogationTurn, User
from app.services import chat as chat_service
from app.services import citations as citations_service
from app.services import llm_keys
from app.services import retrieve as retrieve_service
from app.services.chat import MissingLlmKey

NO_LITERATURE_MATCH = (
    "No passages matched. Upload and index research papers (literature) on the Upload tab."
)
NO_SELECTED_MATCH = "No passages matched in the sources you included."
ALLOWED_SOURCES = ("literature", "primary", "examples")
PENDING_ANSWER = "Answer pending."
PAPER_HISTORY_FULL = (
    "This draft's chat history is full. Clear its history to ask more questions."
)
USER_HISTORY_FULL = (
    "Your chat history is full. Clear the history on a draft to ask more questions."
)


class HistoryFull(Exception):
    code = "interrogation_history_full"


def parse_sources(body: dict) -> list[str]:
    raw = body.get("sources")
    leftover = body.get("filter_role")
    if leftover in ("literature", "primary", "both") and not raw:
        if leftover == "both":
            raw = ["literature", "primary"]
        else:
            raw = [leftover]
    if not isinstance(raw, list) or not raw:
        return ["literature"]
    out: list[str] = []
    for item in raw:
        if item in ALLOWED_SOURCES and item not in out:
            out.append(item)
    return out or ["literature"]


def build_prompt(question: str, source_block: str) -> str:
    return (
        "You are helping a researcher inspect their own uploaded corpus. "
        "Answer the question using only the retrieved sources. Cite with [S#] ids "
        "exactly as given. Do not invent ids. If the sources do not support an answer, "
        "say so and include no [S#] citations.\n\n"
        f"Question:\n{question}\n\n"
        f"Retrieved sources (cite only these ids, like [S1]):\n{source_block}"
    )


def empty_message(sources: list[str]) -> str:
    if "literature" in sources:
        return NO_LITERATURE_MATCH
    return NO_SELECTED_MATCH


def interrogate(
    session: Session,
    user: User,
    paper_id: UUID,
    question: str,
    sources: list[str],
) -> dict:
    question = question.strip()
    if not question:
        raise ValueError("Enter a question")
    if len(question) > 8000:
        raise ValueError("Question is too long")
    row = llm_keys.get_or_create_settings(session, user)
    key = llm_keys.resolve_key(row, row.chat_provider)
    if not key:
        raise MissingLlmKey(row.chat_provider)
    user_id = user.id
    turn_ids = _reserve_turns(session, user_id, paper_id, question, sources)
    try:
        passages = retrieve_service.retrieve_for_interrogate(
            session, user_id, question, sources
        )
        numbered = citations_service.number_sources(passages)
        if not numbered:
            answer = empty_message(sources)
        else:
            prompt = build_prompt(
                question, citations_service.format_sources_for_prompt(numbered)
            )
            # _reserve_turns committed and expired the row; load it before releasing.
            session.refresh(row)
            release_connection(session)
            raw = chat_service.complete(prompt, user, row)
            answer = citations_service.strip_unknown_citations(
                raw, citations_service.allowed_sid_set(numbered)
            )
        payload = [
            {
                "vector_id": str(p.vector_id),
                "file_id": str(p.file_id),
                "chunk_text": p.chunk_text,
                "section": p.section,
                "source_role": p.source_role,
                "score": p.score,
                "page": p.page,
                "chunk_role": p.chunk_role,
                "sid": f"S{i + 1}",
            }
            for i, p in enumerate(passages)
        ]
        session.execute(
            update(InterrogationTurn)
            .where(InterrogationTurn.turn_id == turn_ids[1])
            .values(content=answer, passages=payload)
            .execution_options(synchronize_session=False)
        )
        session.commit()
    except BaseException:
        _release_turns(session, turn_ids)
        raise
    return {"answer": answer, "passages": payload, "sources": sources}


def _reserve_turns(
    session: Session,
    user_id: UUID,
    paper_id: UUID,
    question: str,
    sources: list[str],
) -> tuple[UUID, UUID]:
    """Insert the user turn and a pending assistant turn, or raise HistoryFull.

    The user row lock is held from the count to the commit, so concurrent
    questions from one account are counted one at a time and cannot pass
    either cap. The provider call happens after the commit, on these rows.
    """
    session.execute(select(User.id).where(User.id == user_id).with_for_update())
    user_turns, paper_turns = session.execute(
        select(
            func.count(),
            func.count().filter(InterrogationTurn.paper_id == paper_id),
        ).where(InterrogationTurn.user_id == user_id)
    ).one()
    if paper_turns + 2 > settings.INTERROGATION_TURNS_PER_PAPER:
        session.rollback()
        raise HistoryFull(PAPER_HISTORY_FULL)
    if user_turns + 2 > settings.INTERROGATION_TURNS_PER_USER:
        session.rollback()
        raise HistoryFull(USER_HISTORY_FULL)
    asked_id, answer_id = uuid4(), uuid4()
    for turn_id, role, content in (
        (asked_id, "user", question),
        (answer_id, "assistant", PENDING_ANSWER),
    ):
        session.add(
            InterrogationTurn(
                turn_id=turn_id,
                user_id=user_id,
                paper_id=paper_id,
                role=role,
                content=content,
                sources=sources,
                filter_role=_legacy_filter(sources),
                passages=[],
            )
        )
    session.commit()
    return asked_id, answer_id


def _release_turns(session: Session, turn_ids: Iterable[UUID]) -> None:
    try:
        session.rollback()
        session.execute(
            delete(InterrogationTurn)
            .where(InterrogationTurn.turn_id.in_(list(turn_ids)))
            .execution_options(synchronize_session=False)
        )
        session.commit()
    except SQLAlchemyError:
        session.rollback()


def _legacy_filter(sources: list[str]) -> str | None:
    has_l = "literature" in sources
    has_p = "primary" in sources
    if has_l and has_p:
        return "both"
    if has_l:
        return "literature"
    if has_p:
        return "primary"
    return None


def list_turns(
    session: Session,
    paper_id: UUID,
    user_id,
    limit: int | None = None,
    offset: int = 0,
) -> list[InterrogationTurn]:
    """One page of turns, oldest-first; offset counts back from the newest turn."""
    page_size = settings.INTERROGATION_PAGE_SIZE
    limit = page_size if limit is None else max(1, min(limit, page_size))
    newest_first = list(
        session.scalars(
            select(InterrogationTurn)
            .where(
                InterrogationTurn.paper_id == paper_id,
                InterrogationTurn.user_id == user_id,
            )
            .order_by(
                InterrogationTurn.created_at.desc(),
                InterrogationTurn.role.asc(),
                InterrogationTurn.turn_id.desc(),
            )
            .offset(max(0, offset))
            .limit(limit)
        )
    )
    newest_first.reverse()
    return newest_first


def clear_turns(session: Session, paper_id: UUID, user_id) -> None:
    session.execute(
        delete(InterrogationTurn)
        .where(
            InterrogationTurn.paper_id == paper_id,
            InterrogationTurn.user_id == user_id,
        )
        .execution_options(synchronize_session=False)
    )
    session.commit()
