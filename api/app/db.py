from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

engine: Engine
SessionLocal: sessionmaker[Session]


def configure_engine(url: str | None = None) -> None:
    global engine, SessionLocal
    engine = create_engine(
        url or settings.DATABASE_URL,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


configure_engine()


def release_connection(session: Session) -> None:
    """Commit and return the pooled connection before slow work.

    Call before extraction, embedding, chat, or other outbound calls so a slow
    request does not hold one of the pool's few connections. Loaded objects are
    not expired, so reading them afterwards does not check a connection out again.
    """
    if not session.in_transaction():
        return
    expire = session.expire_on_commit
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = expire


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
