from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.deps import get_confirmed_user, get_owned_paper, slow_request_slot
from app.models import PaperReference, User, UserPaper
from app.services import pins as pins_service
from app.services import retrieve as retrieve_service
from app.services.pins import PinError
from app.services.templates import (
    CITATION_STYLES,
    DEFAULT_PAPER_SECTIONS,
    OUTPUT_FORMATS,
    PAPER_SECTIONS,
    PAPER_TYPES,
    is_known_paper_type,
    unique_sections,
)

router = APIRouter(prefix="/papers", tags=["papers"])

PAPER_CAP_DETAIL = "Paper cap of 100 papers reached"

# Prompts are embedded synchronously in an API worker; cap them before handlers run.
MAX_PROMPT_CHARS = 8000
# Retrieval embeds once per listed section, duplicates included.
MAX_SECTIONS = len(PAPER_SECTIONS)
SectionList = Annotated[list[str], Field(max_length=MAX_SECTIONS)]


class PaperCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=500)
    paper_type: str


class PaperPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=500)
    paper_type: str | None = None
    sections: SectionList | None = None
    citation_style: str | None = None
    output_format: str | None = None
    research_prompt: str | None = Field(default=None, max_length=MAX_PROMPT_CHARS)
    outline: str | None = Field(default=None, max_length=MAX_PROMPT_CHARS)


class RetrieveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    research_prompt: str = Field(default="", max_length=MAX_PROMPT_CHARS)
    paper_type: str
    sections: SectionList | None = None

    @field_validator("paper_type")
    @classmethod
    def _type(cls, value: str) -> str:
        if not is_known_paper_type(value):
            raise ValueError("Unknown paper type")
        return value


class PaperOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    paper_id: UUID
    title: str
    content: str
    sections: list[str] | None
    paper_type: str
    citation_style: str
    output_format: str
    version: int
    status: str
    research_prompt: str
    outline: str
    attribution: Any
    created_at: datetime
    reference_count: int = 0


class PaperSummaryOut(BaseModel):
    paper_id: UUID
    title: str
    sections: list[str] | None
    paper_type: str
    citation_style: str
    output_format: str
    version: int
    status: str
    created_at: datetime
    reference_count: int = 0


_SUMMARY_COLUMNS = (
    UserPaper.paper_id,
    UserPaper.title,
    UserPaper.sections,
    UserPaper.paper_type,
    UserPaper.citation_style,
    UserPaper.output_format,
    UserPaper.version,
    UserPaper.status,
    UserPaper.created_at,
)


class PassageOut(BaseModel):
    vector_id: UUID
    file_id: UUID
    chunk_text: str
    section: str | None
    source_role: str
    score: float
    page: int | None
    chunk_role: str | None
    pinned: bool = False


class PinCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vector_id: UUID
    file_id: UUID
    target_section: str | None = None


class PinOut(BaseModel):
    pin_id: UUID
    paper_id: UUID
    file_id: UUID
    vector_id: UUID
    target_section: str | None
    created_at: datetime
    file_name: str
    source_role: str
    chunk_text: str
    section: str | None
    page: int | None
    chunk_role: str | None


def _draft_title(raw: str) -> str:
    title = raw.strip()
    return title if title else "Untitled paper"


def _with_count(session: Session, paper: UserPaper) -> PaperOut:
    count = session.scalar(
        select(func.count())
        .select_from(PaperReference)
        .where(PaperReference.paper_id == paper.paper_id)
    ) or 0
    out = PaperOut.model_validate(paper)
    return out.model_copy(update={"reference_count": int(count)})


def _lock_owner_below_cap(session: Session, user_id: UUID) -> None:
    """Hold the owner's row lock (the same one the cap trigger takes) through the insert."""
    session.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    count = session.scalar(
        select(func.count()).select_from(UserPaper).where(UserPaper.user_id == user_id)
    ) or 0
    if count >= settings.PAPER_CAP:
        session.rollback()
        raise HTTPException(status_code=413, detail=PAPER_CAP_DETAIL)


def _commit_new_paper(session: Session, paper: UserPaper) -> None:
    session.add(paper)
    try:
        session.commit()
    except DBAPIError as exc:
        session.rollback()
        if PAPER_CAP_DETAIL in str(getattr(exc, "orig", exc)):
            raise HTTPException(status_code=413, detail=PAPER_CAP_DETAIL) from None
        raise
    session.refresh(paper)


@router.get("", response_model=list[PaperSummaryOut])
def list_papers(
    limit: int = Query(default=settings.PAPER_LIST_LIMIT, ge=1),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_confirmed_user),
    session: Session = Depends(get_db),
) -> list[PaperSummaryOut]:
    rows = session.execute(
        select(*_SUMMARY_COLUMNS)
        .where(UserPaper.user_id == user.id)
        .order_by(UserPaper.created_at.desc(), UserPaper.paper_id.desc())
        .limit(min(limit, settings.PAPER_LIST_LIMIT))
        .offset(offset)
    ).all()
    counts: dict[UUID, int] = {}
    if rows:
        counts = {
            paper_id: int(count)
            for paper_id, count in session.execute(
                select(PaperReference.paper_id, func.count())
                .where(PaperReference.paper_id.in_([row.paper_id for row in rows]))
                .group_by(PaperReference.paper_id)
            )
        }
    return [
        PaperSummaryOut(**row._mapping, reference_count=counts.get(row.paper_id, 0))
        for row in rows
    ]


@router.post("", response_model=PaperOut, status_code=status.HTTP_201_CREATED)
def create_paper(
    body: PaperCreate,
    user: User = Depends(get_confirmed_user),
    session: Session = Depends(get_db),
) -> PaperOut:
    if not is_known_paper_type(body.paper_type):
        raise HTTPException(status_code=422, detail="Unknown paper type")
    _lock_owner_below_cap(session, user.id)
    paper = UserPaper(
        user_id=user.id,
        title=_draft_title(body.title),
        paper_type=body.paper_type,
        citation_style="APA",
        output_format="markdown",
        sections=list(DEFAULT_PAPER_SECTIONS),
        status="draft",
    )
    _commit_new_paper(session, paper)
    return _with_count(session, paper)


@router.get("/{paper_id}", response_model=PaperOut)
def get_paper(
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
) -> PaperOut:
    return _with_count(session, paper)


@router.patch("/{paper_id}", response_model=PaperOut)
def patch_paper(
    body: PaperPatch,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
) -> PaperOut:
    if body.title is not None:
        paper.title = _draft_title(body.title)
    if body.paper_type is not None:
        if not is_known_paper_type(body.paper_type):
            raise HTTPException(status_code=422, detail="Unknown paper type")
        paper.paper_type = body.paper_type
    if body.sections is not None:
        try:
            paper.sections = unique_sections(body.sections)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.citation_style is not None:
        if body.citation_style not in CITATION_STYLES:
            raise HTTPException(status_code=422, detail="Unknown citation style")
        paper.citation_style = body.citation_style
    if body.output_format is not None:
        if body.output_format not in OUTPUT_FORMATS:
            raise HTTPException(status_code=422, detail="Unknown output format")
        paper.output_format = body.output_format
    if body.research_prompt is not None:
        paper.research_prompt = body.research_prompt
    if body.outline is not None:
        paper.outline = body.outline
    session.commit()
    session.refresh(paper)
    return _with_count(session, paper)


@router.delete("/{paper_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_paper(
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
) -> None:
    session.delete(paper)
    session.commit()


@router.post("/{paper_id}/regenerate", response_model=PaperOut, status_code=status.HTTP_201_CREATED)
def regenerate_paper(
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
) -> PaperOut:
    _lock_owner_below_cap(session, paper.user_id)
    nxt = UserPaper(
        user_id=paper.user_id,
        title=paper.title,
        paper_type=paper.paper_type,
        citation_style=paper.citation_style,
        output_format=paper.output_format,
        sections=list(paper.sections or DEFAULT_PAPER_SECTIONS),
        research_prompt=paper.research_prompt,
        version=paper.version + 1,
        status="draft",
    )
    _commit_new_paper(session, nxt)
    return _with_count(session, nxt)


@router.get("/{paper_id}/export.docx")
def export_docx(
    paper: UserPaper = Depends(get_owned_paper),
):
    from io import BytesIO

    from docx import Document
    from fastapi.responses import StreamingResponse

    from app.services.generate import DRAFT_DISCLAIMER

    doc = Document()
    doc.add_heading(paper.title or "Untitled paper", level=1)
    for raw in (paper.content or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        else:
            doc.add_paragraph(line)
    doc.add_paragraph(DRAFT_DISCLAIMER)
    buf = BytesIO()
    doc.save(buf)
    buf.seek(0)
    filename = f"{paper.title or 'paper'}-v{paper.version}.docx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{paper_id}/retrieve", dependencies=[Depends(slow_request_slot)])
def query_sources(
    body: RetrieveBody,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> dict[str, list[PassageOut]]:
    passages = retrieve_service.retrieve_for_query_sources(
        session,
        user.id,
        body.paper_type,
        body.research_prompt,
        body.sections,
        paper_id=paper.paper_id,
    )
    return {"passages": [PassageOut.model_validate(p, from_attributes=True) for p in passages]}


@router.get("/{paper_id}/pins", response_model=list[PinOut])
def get_pins(
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> list[PinOut]:
    return [
        PinOut.model_validate(row, from_attributes=True)
        for row in pins_service.list_pins(session, paper.paper_id, user.id)
    ]


@router.post("/{paper_id}/pins", response_model=PinOut, status_code=status.HTTP_201_CREATED)
def post_pin(
    body: PinCreate,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> PinOut:
    try:
        row = pins_service.create_pin(
            session,
            user_id=user.id,
            paper_id=paper.paper_id,
            file_id=body.file_id,
            vector_id=body.vector_id,
            target_section=body.target_section,
        )
    except PinError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PinOut.model_validate(row, from_attributes=True)


@router.delete("/{paper_id}/pins/{pin_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_pin(
    pin_id: UUID,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> None:
    try:
        pins_service.delete_pin(session, pin_id, user.id, paper.paper_id)
    except PinError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


class InterrogateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    sources: list[str] | None = None
    filter_role: str | None = None


@router.get("/{paper_id}/interrogation")
def get_interrogation(
    limit: int | None = Query(None, ge=1),
    offset: int = Query(0, ge=0, le=1_000_000),
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> list[dict]:
    from app.services import interrogate as interrogate_service

    turns = interrogate_service.list_turns(
        session, paper.paper_id, user.id, limit=limit, offset=offset
    )
    return [
        {
            "turn_id": str(t.turn_id),
            "role": t.role,
            "content": t.content,
            "sources": t.sources,
            "passages": t.passages,
            "created_at": t.created_at.isoformat(),
        }
        for t in turns
    ]


@router.delete("/{paper_id}/interrogation", status_code=status.HTTP_204_NO_CONTENT)
def clear_interrogation(
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> None:
    from app.services import interrogate as interrogate_service

    interrogate_service.clear_turns(session, paper.paper_id, user.id)


@router.post("/{paper_id}/interrogation", dependencies=[Depends(slow_request_slot)])
def post_interrogation(
    body: InterrogateBody,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> dict:
    from app.services import interrogate as interrogate_service
    from app.services.chat import MissingLlmKey

    sources = interrogate_service.parse_sources(body.model_dump())
    try:
        return interrogate_service.interrogate(
            session, user, paper.paper_id, body.question, sources
        )
    except MissingLlmKey as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "detail": str(exc)}
        ) from exc
    except interrogate_service.HistoryFull as exc:
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "detail": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc


class GenerateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    paper_type: str
    sections: SectionList
    research_prompt: str = Field(default="", max_length=MAX_PROMPT_CHARS)
    citation_style: str | None = None
    output_format: str | None = None
    sourceIds: list | None = None
    source_ids: list | None = None
    systemPrompt: str | None = None
    system_prompt: str | None = None


class OutlineBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    paper_type: str
    sections: SectionList
    research_prompt: str = Field(default="", max_length=MAX_PROMPT_CHARS)


@router.post("/{paper_id}/outline", dependencies=[Depends(slow_request_slot)])
def post_outline(
    body: OutlineBody,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> dict:
    from app.services import outline as outline_service
    from app.services.chat import MissingLlmKey

    try:
        text = outline_service.generate_outline(
            session,
            user,
            paper,
            body.paper_type,
            body.sections,
            body.research_prompt,
        )
    except MissingLlmKey as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "detail": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    session.refresh(paper)
    return {"outline": text, "paper_id": str(paper.paper_id)}


@router.post("/{paper_id}/generate", dependencies=[Depends(slow_request_slot)])
def post_generate(
    body: GenerateBody,
    paper: UserPaper = Depends(get_owned_paper),
    session: Session = Depends(get_db),
    user: User = Depends(get_confirmed_user),
) -> dict:
    from app.services import generate as generate_service
    from app.services.chat import MissingLlmKey

    locked_type = paper.paper_type
    try:
        return generate_service.generate_paper(
            session,
            user,
            paper,
            paper_type=body.paper_type or locked_type,
            sections=body.sections,
            research_prompt=body.research_prompt,
            citation_style=body.citation_style,
            output_format=body.output_format,
        )
    except MissingLlmKey as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "detail": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
