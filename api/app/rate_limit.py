from __future__ import annotations

import hashlib
import socket
import threading
import time
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

from fastapi import Request
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AuthAttempt

WINDOW = timedelta(hours=1)
TOO_MANY = "Too many attempts from this network. Try again later."
TOO_MANY_SIGN_IN = "Too many failed sign-in attempts. Try again later."
_MAX_SOURCE_LEN = 64
_PRUNE_BATCH = 100
_PROXY_TTL_SECONDS = 30.0
_proxy_lock = threading.Lock()
_proxy_cache: tuple[tuple[str, ...], float, frozenset[IPv4Address | IPv6Address]] | None = None


def _parse_ip(host: str) -> IPv4Address | IPv6Address | None:
    try:
        addr = ip_address(host.strip())
    except ValueError:
        return None
    if isinstance(addr, IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _bucket(host: str) -> str:
    addr = _parse_ip(host)
    if addr is None:
        return host.strip()[:_MAX_SOURCE_LEN] or "unknown"
    if isinstance(addr, IPv6Address):
        # One IPv6 subscriber holds a whole /64; per-address keys would be free to rotate.
        return str(ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _resolve(host: str) -> set[IPv4Address | IPv6Address]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return set()
    return {addr for info in infos if (addr := _parse_ip(str(info[4][0]))) is not None}


def _proxy_addresses() -> frozenset[IPv4Address | IPv6Address]:
    """Current addresses of TRUSTED_PROXY_HOSTS, re-resolved so a restarted proxy keeps trust."""
    global _proxy_cache
    hosts = tuple(settings.trusted_proxy_hosts)
    if not hosts:
        return frozenset()
    with _proxy_lock:
        cached = _proxy_cache
        now = time.monotonic()
        if cached is not None and cached[0] == hosts and now - cached[1] < _PROXY_TTL_SECONDS:
            return cached[2]
        resolved = frozenset(addr for host in hosts for addr in _resolve(host))
        _proxy_cache = (hosts, now, resolved)
        return resolved


def _trusted_proxy(host: str) -> bool:
    addr = _parse_ip(host)
    if addr is None:
        return False
    if any(addr in net for net in settings.trusted_proxy_networks):
        return True
    return addr in _proxy_addresses()


def client_source(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if _trusted_proxy(peer):
        hops = [
            hop.strip()
            for value in request.headers.getlist("x-forwarded-for")
            for hop in value.split(",")
            if hop.strip()
        ]
        if hops:
            return _bucket(hops[-1])
    return _bucket(peer)


def account_source(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


def _lock_key(kind: str, source: str) -> int:
    digest = hashlib.blake2b(
        f"auth_attempts\0{kind}\0{source}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def reserve(session: Session, kind: str, source: str, limit: int) -> int | None:
    """Claim one slot of ``source``'s hourly ``kind`` budget, or return None if it is spent.

    The slot is committed before returning, so callers must reserve before they
    hash, insert, or send. The advisory lock serialises count-then-insert for one
    source across threads and worker processes.
    """
    cutoff = func.now() - WINDOW
    try:
        session.execute(select(func.pg_advisory_xact_lock(_lock_key(kind, source))))
        stale = (
            select(AuthAttempt.id)
            .where(AuthAttempt.created_at < cutoff)
            .limit(_PRUNE_BATCH)
            .with_for_update(skip_locked=True)
        )
        session.execute(delete(AuthAttempt).where(AuthAttempt.id.in_(stale)))
        used = session.scalar(
            select(func.count())
            .select_from(AuthAttempt)
            .where(
                AuthAttempt.kind == kind,
                AuthAttempt.source == source,
                AuthAttempt.created_at >= cutoff,
            )
        )
        if (used or 0) >= limit:
            session.rollback()
            return None
        attempt_id = session.scalar(
            insert(AuthAttempt).values(kind=kind, source=source).returning(AuthAttempt.id)
        )
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return attempt_id


def attach_user(session: Session, attempt_id: int, user_id) -> None:
    session.execute(
        update(AuthAttempt).where(AuthAttempt.id == attempt_id).values(user_id=user_id)
    )


def release(session: Session, attempt_id: int) -> None:
    session.execute(delete(AuthAttempt).where(AuthAttempt.id == attempt_id))
