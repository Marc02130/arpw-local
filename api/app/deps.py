from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth_utils import decode_token
from app.config import settings
from app.db import get_db
from app.models import User, UserPaper


def session_user(request: Request, session: Session) -> User | None:
    """Return the user whose current session cookie is on ``request``, or None.

    A cookie is current only while its session version matches the user row,
    so cookies issued before a password reset or sign-out are refused.
    """
    token = request.cookies.get(settings.COOKIE_NAME)
    if not token:
        return None
    try:
        user_id, version = decode_token(token)
    except (jwt.PyJWTError, ValueError, KeyError, TypeError):
        return None
    user = session.get(User, user_id)
    if user is None or user.session_version != version:
        return None
    return user


def get_current_user(request: Request, session: Session = Depends(get_db)) -> User:
    user = session_user(request, session)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def get_confirmed_user(user: User = Depends(get_current_user)) -> User:
    if user.email_confirmed_at is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "email_not_confirmed",
                "detail": "Confirm your email before using the app.",
            },
        )
    return user


_slow_slots = threading.BoundedSemaphore(settings.SLOW_REQUEST_CONCURRENCY)


def slow_request_slot() -> Iterator[None]:
    """Refuse instead of queueing when too many slow requests are already running."""
    if not _slow_slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Server is busy. Try again shortly.")
    try:
        yield
    finally:
        _slow_slots.release()


def get_owned_paper(
    paper_id: uuid.UUID,
    user: User = Depends(get_confirmed_user),
    session: Session = Depends(get_db),
) -> UserPaper:
    paper = session.get(UserPaper, paper_id)
    if paper is None or paper.user_id != user.id:
        raise HTTPException(status_code=404, detail="Paper not found")
    return paper
