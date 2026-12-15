from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import RedirectResponse
from sqlalchemy import DateTime, Text, and_, false, func, insert, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import rate_limit
from app.auth_utils import (
    encode_token,
    hash_email_token,
    hash_password,
    new_email_token,
    revoke_sessions,
    set_session_cookie,
    clear_session_cookie,
    verify_password,
)
from app.config import settings
from app.db import get_db
from app.deps import get_confirmed_user, get_current_user, session_user
from app.mailer import send_confirm_email, send_reset_email
from app.models import EmailToken, User
from app.schemas import (
    AuthCredentials,
    EmailBody,
    FullNameBody,
    RegisterBody,
    RegisterOut,
    ResetPasswordBody,
    UserOut,
)

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_GENERIC_FORGOT = "If an account exists for that address, a reset link is on its way."
_GENERIC_RESEND = "If an account needs confirmation, a new email is on its way."
_GENERIC_REGISTER = "Check your email for a link to confirm your account."
_RESET_INVALID = "This reset link is invalid or has expired"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _valid_email(email: str) -> str:
    lowered = email.strip().lower()
    if not _EMAIL_RE.match(lowered):
        raise HTTPException(status_code=422, detail="Please enter a valid email address")
    return lowered


def _under_email_rate(session: Session, user_id) -> bool:
    cutoff = _now() - timedelta(hours=1)
    count = session.scalar(
        select(func.count())
        .select_from(EmailToken)
        .where(EmailToken.user_id == user_id, EmailToken.created_at >= cutoff)
    )
    return (count or 0) < settings.AUTH_EMAIL_RATE_PER_HOUR


def _reserve_email(session: Session, request: Request) -> int | None:
    return rate_limit.reserve(
        session, "email", rate_limit.client_source(request), settings.AUTH_EMAIL_RATE_PER_HOUR
    )


def _reserve_login(session: Session, request: Request, email: str) -> list[int] | None:
    """Claim a failed-sign-in slot for both the client source and the account, or None.

    ``email`` must be the exact value the user lookup uses, so every spelling
    that reaches one account spends one budget, registered or not.
    """
    budgets = (
        ("login", rate_limit.client_source(request), settings.AUTH_LOGIN_FAILURES_PER_HOUR),
        (
            "login_account",
            rate_limit.account_source(email),
            settings.AUTH_LOGIN_ACCOUNT_FAILURES_PER_HOUR,
        ),
    )
    attempts: list[int] = []
    for kind, source, limit in budgets:
        attempt = rate_limit.reserve(session, kind, source, limit)
        if attempt is None:
            for taken in attempts:
                rate_limit.release(session, taken)
            session.commit()
            return None
        attempts.append(attempt)
    return attempts


def _too_many() -> HTTPException:
    return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=rate_limit.TOO_MANY)


def _issue_token(session: Session, user_id, purpose: str) -> str:
    session.execute(
        update(EmailToken)
        .where(
            EmailToken.user_id == user_id,
            EmailToken.purpose == purpose,
            EmailToken.used_at.is_(None),
        )
        .values(used_at=_now())
    )
    raw = new_email_token()
    session.add(
        EmailToken(
            user_id=user_id,
            purpose=purpose,
            token_hash=hash_email_token(raw),
            expires_at=_now() + timedelta(seconds=settings.EMAIL_TOKEN_TTL_SECONDS),
        )
    )
    return raw


def _issue_recovery_token(
    session: Session, request: Request, email: str, purpose: str, *, confirmed: bool
) -> tuple[str, str] | None:
    """Issue a ``purpose`` token for ``email`` if its account's confirmation matches.

    Returns ``(address, raw_token)`` to mail, or None. Unknown addresses and
    accounts in the other state run the same statements and commits as the
    matching account, so neither the response nor the database round trips
    behind it depend on which one the address is. The insert itself checks the account state, and its result
    alone decides whether older tokens are retired and mail is sent.
    """
    user = session.scalar(select(User).where(User.email == email))
    user_id, address = (user.id, user.email) if user is not None else (None, email)
    under_rate = _under_email_rate(session, user_id)
    attempt = _reserve_email(session, request)
    if attempt is None:
        return None
    raw = new_email_token()
    state = User.email_confirmed_at.is_not(None) if confirmed else User.email_confirmed_at.is_(None)
    eligible = and_(User.id == user_id, state) if under_rate else false()
    token_id = session.scalar(
        insert(EmailToken)
        .from_select(
            ["user_id", "purpose", "token_hash", "expires_at"],
            select(
                User.id,
                literal(purpose, Text),
                literal(hash_email_token(raw), Text),
                literal(
                    _now() + timedelta(seconds=settings.EMAIL_TOKEN_TTL_SECONDS),
                    DateTime(timezone=True),
                ),
            ).where(eligible),
        )
        .returning(EmailToken.id)
    )
    session.execute(
        update(EmailToken)
        .where(
            EmailToken.user_id == user_id,
            EmailToken.purpose == purpose,
            EmailToken.used_at.is_(None),
            EmailToken.id != token_id if token_id is not None else false(),
        )
        .values(used_at=_now())
    )
    rate_limit.attach_user(session, attempt, user_id if token_id is not None else None)
    session.commit()
    if token_id is None:
        return None
    return address, raw


@router.post("/register", response_model=RegisterOut, status_code=status.HTTP_201_CREATED)
def register(
    body: RegisterBody,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_db),
) -> RegisterOut:
    email = _valid_email(body.email)
    attempt = _reserve_email(session, request)
    if attempt is None:
        raise _too_many()
    # The response must be identical whether or not the address already has an
    # account, so the single atomic insert is the only thing that decides it.
    user_id = session.scalar(
        pg_insert(User)
        .values(
            email=email,
            password_hash=hash_password(body.password),
            full_name=body.full_name.strip(),
        )
        .on_conflict_do_nothing(index_elements=[User.email])
        .returning(User.id)
    )
    if user_id is not None:
        rate_limit.attach_user(session, attempt, user_id)
        raw = _issue_token(session, user_id, "confirm")
        session.commit()
        background.add_task(send_confirm_email, email, raw)
    else:
        session.rollback()
    return RegisterOut(detail=_GENERIC_REGISTER)


@router.post("/login", response_model=UserOut)
def login(
    body: AuthCredentials,
    request: Request,
    response: Response,
    session: Session = Depends(get_db),
) -> User:
    email = body.email.strip().lower()
    attempts = _reserve_login(session, request, email)
    if attempts is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=rate_limit.TOO_MANY_SIGN_IN
        )
    user = session.scalar(select(User).where(User.email == email))
    if not verify_password(body.password, user.password_hash if user else None) or user is None:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    for attempt in attempts:
        rate_limit.release(session, attempt)
    session.commit()
    if user.email_confirmed_at is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "email_not_confirmed",
                "detail": "Confirm your email before signing in.",
            },
        )
    set_session_cookie(response, encode_token(user))
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response, session: Session = Depends(get_db)) -> None:
    user = session_user(request, session)
    if user is not None:
        revoke_sessions(session, user)
        session.commit()
    clear_session_cookie(response)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> User:
    return user


@router.patch("/me", response_model=UserOut)
def patch_me(
    body: FullNameBody,
    user: User = Depends(get_confirmed_user),
    session: Session = Depends(get_db),
) -> User:
    user.full_name = body.full_name.strip()
    user.updated_at = _now()
    session.commit()
    session.refresh(user)
    return user


@router.post("/resend-confirmation")
def resend_confirmation(
    body: EmailBody,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_db),
) -> dict[str, str]:
    email = body.email.strip().lower()
    issued = _issue_recovery_token(session, request, email, "confirm", confirmed=False)
    if issued is not None:
        background.add_task(send_confirm_email, *issued)
    return {"detail": _GENERIC_RESEND}


@router.get("/confirm")
def confirm(token: str = Query(...), session: Session = Depends(get_db)) -> RedirectResponse:
    invalid = RedirectResponse("/verify-email?error=invalid", status_code=302)
    hashed = hash_email_token(token)
    row = session.scalar(
        select(EmailToken).where(
            EmailToken.token_hash == hashed,
            EmailToken.purpose == "confirm",
        )
    )
    if row is None or row.used_at is not None or row.expires_at < _now():
        return invalid
    user = session.get(User, row.user_id)
    if user is None:
        return invalid
    row.used_at = _now()
    user.email_confirmed_at = _now()
    session.commit()
    return RedirectResponse("/login?confirmed=1", status_code=302)


@router.post("/forgot-password")
def forgot_password(
    body: EmailBody,
    request: Request,
    background: BackgroundTasks,
    session: Session = Depends(get_db),
) -> dict[str, str]:
    email = body.email.strip().lower()
    issued = _issue_recovery_token(session, request, email, "reset", confirmed=True)
    if issued is not None:
        background.add_task(send_reset_email, *issued)
    return {"detail": _GENERIC_FORGOT}


@router.post("/reset-password", response_model=UserOut)
def reset_password(
    body: ResetPasswordBody, response: Response, session: Session = Depends(get_db)
) -> User:
    hashed = hash_email_token(body.token)
    row = session.scalar(
        select(EmailToken).where(
            EmailToken.token_hash == hashed,
            EmailToken.purpose == "reset",
        )
    )
    if row is None or row.used_at is not None or row.expires_at < _now():
        raise HTTPException(status_code=400, detail=_RESET_INVALID)
    user = session.get(User, row.user_id)
    if user is None:
        raise HTTPException(status_code=400, detail=_RESET_INVALID)
    row.used_at = _now()
    user.password_hash = hash_password(body.password)
    user.updated_at = _now()
    revoke_sessions(session, user)
    token = encode_token(user)
    session.commit()
    session.refresh(user)
    set_session_cookie(response, token)
    return user
