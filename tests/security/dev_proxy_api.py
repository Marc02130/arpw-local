"""ASGI entry used only by the dev-proxy throttle tests.

Uvicorn loads this module the same way the Compose command loads ``app.main:app``:
proxy headers stay at uvicorn's default, and this process does not set
``FORWARDED_ALLOW_IPS``. The wrappers record password hashing and mail so the
test can see work that happened before a refusal. They do not decide whether
a request is allowed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import bcrypt
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

import app.mailer as mailer
from app import rate_limit

_LOG = Path(os.environ["PROBE_LOG"])


def _record(event: dict[str, str]) -> None:
    with _LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, separators=(",", ":")) + "\n")
        handle.flush()


_hashpw = bcrypt.hashpw
_checkpw = bcrypt.checkpw


def _hashpw_recorded(password: bytes, salt: bytes) -> bytes:
    _record({"kind": "hashpw"})
    return _hashpw(password, salt)


def _checkpw_recorded(password: bytes, hashed: bytes) -> bool:
    _record({"kind": "checkpw"})
    return _checkpw(password, hashed)


bcrypt.hashpw = _hashpw_recorded
bcrypt.checkpw = _checkpw_recorded


def _send_mail(to: str, subject: str, body: str) -> None:
    _record({"kind": "mail", "to": to, "subject": subject, "body": body})


mailer.send_mail = _send_mail

from app.main import app as _app  # noqa: E402


class _Trace:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            peer = request.client.host if request.client else ""
            _record(
                {
                    "kind": "trace",
                    "method": request.method,
                    "path": request.url.path,
                    "peer": peer,
                    "xff": request.headers.get("x-forwarded-for", ""),
                    "source": rate_limit.client_source(request),
                }
            )
        await self.app(scope, receive, send)


app = _Trace(_app)
