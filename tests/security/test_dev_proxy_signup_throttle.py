"""A network client of the webpack dev server must not choose the auth budget.

The documented development server proxies ``/api`` to the API. These tests
open that server from ``web/webpack.config.js`` and send ``POST /api/auth/register``,
``POST /api/auth/resend-confirmation``, ``POST /api/auth/forgot-password``, and
``POST /api/auth/login`` through it. Each call carries a different
``X-Forwarded-For`` value. The TCP connection is made to a non-loopback
address of this machine, with ``Host: localhost``, which is the host name
the dev server allows.

The hourly sign-up budget is shared by register, resend, and forgot-password.
The hourly failed sign-in budget is shared by every account. After either
budget is spent, another call with a new forwarding header must not create a
user, send mail, or check a password.

Two API peers are covered, because both are inside the default trusted-proxy
ranges and the development proxy connects from one of them:

- ``127.0.0.1``, the peer the API sees when the proxy dials the loopback
  publish address.
- A private address already configured on this host, when one exists. That
  peer is inside the default trusted-proxy ranges and outside uvicorn's
  default forwarded-allow list, so the application is the code that reads
  the header.

The tests fail while a new forwarding header still opens a budget. They pass
once a network client cannot refresh those budgets, including when that
client can no longer connect because the dev server is loopback-only.

Run:

    pytest tests/security/test_dev_proxy_signup_throttle.py -o addopts= -m security

Requires the web dependencies (``npm ci`` in ``web/``) and Postgres with the
pgvector extension. The suite uses Testcontainers when Docker is available,
and otherwise ``DATABASE_URL``.
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import http.client
import pytest
from sqlalchemy import delete, func, select

from tests.conftest import _alembic_upgrade
from tests.paths import ROOT

API_ROOT = ROOT / "api"
HARNESS = Path(__file__).with_name("dev_proxy_harness.js")
WEB_ROOT = ROOT / "web"
EMAIL_BUDGET = 2
LOGIN_BUDGET = 2
ACCOUNT_BUDGET = 5
PLACEHOLDER_PASSWORD = "placeholder-password"
WRONG_PASSWORD = "wrong-password-value"
_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

pytestmark = pytest.mark.security


def _psycopg_url(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return url
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _route_ipv4() -> str:
    """Source address the kernel would use to reach a non-local host."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]
    finally:
        probe.close()


def _private_non_loopback() -> str | None:
    """An address already assigned to this host and covered by the default trusted-proxy ranges."""
    completed = subprocess.run(["ip", "-4", "-json", "addr"], capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        return None
    chosen = None
    for iface in json.loads(completed.stdout):
        up = iface.get("operstate") == "UP"
        for entry in iface.get("addr_info", []):
            addr = ipaddress.ip_address(entry["local"])
            if not any(addr in net for net in _PRIVATE_NETS):
                continue
            if chosen is None or up:
                chosen = str(addr)
            if up:
                return str(addr)
    return chosen


def _free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def _wait_for_port(host: str, port: int, proc: subprocess.Popen[str], label: str) -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{label} exited {proc.returncode}")
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError(f"{label} did not accept connections on {host}:{port}")


def _read_events(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line:
            events.append(json.loads(line))
    return events


def _count(events: list[dict[str, str]], kind: str) -> int:
    return sum(1 for event in events if event.get("kind") == kind)


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    if os.environ.get("ARPW_USE_COMPOSE_DB") == "1" and os.environ.get("DATABASE_URL"):
        url = _psycopg_url(os.environ["DATABASE_URL"])
        _alembic_upgrade(url)
        yield url
        return
    if shutil.which("docker"):
        from testcontainers.community.postgres import PostgresContainer

        with PostgresContainer("pgvector/pgvector:pg16") as postgres:
            url = _psycopg_url(postgres.get_connection_url())
            os.environ["DATABASE_URL"] = url
            _alembic_upgrade(url)
            yield url
        return
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("docker is not available and DATABASE_URL is unset")
    _alembic_upgrade(url)
    yield url


def _api_hosts() -> list[str]:
    hosts = ["127.0.0.1"]
    private = _private_non_loopback()
    if private and private not in hosts:
        hosts.append(private)
    return hosts


@pytest.fixture(scope="module", params=_api_hosts())
def stack(request: pytest.FixtureRequest, database_url: str) -> Iterator[dict[str, object]]:
    if not (WEB_ROOT / "node_modules" / "webpack-dev-server").exists():
        pytest.skip("web dependencies are not installed")
    api_host = request.param
    client_ip = _route_ipv4()
    if client_ip.startswith("127."):
        pytest.skip("this machine has no non-loopback IPv4 address")

    from app import db

    db.configure_engine(database_url)
    log_path = Path(f"/tmp/arpw-dev-proxy-{api_host}-{uuid.uuid4().hex}.log")
    api_port = _free_port(api_host)
    env = os.environ.copy()
    env.pop("FORWARDED_ALLOW_IPS", None)
    env.update(
        {
            "DATABASE_URL": database_url,
            "AUTH_EMAIL_RATE_PER_HOUR": str(EMAIL_BUDGET),
            "AUTH_LOGIN_FAILURES_PER_HOUR": str(LOGIN_BUDGET),
            "AUTH_LOGIN_ACCOUNT_FAILURES_PER_HOUR": str(ACCOUNT_BUDGET),
            "EMBEDDING_PROVIDER": "stub",
            "PROBE_LOG": str(log_path),
            "PYTHONPATH": os.pathsep.join(
                [str(ROOT), str(API_ROOT), env.get("PYTHONPATH", "")]
            ),
        }
    )
    api = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tests.security.dev_proxy_api:app",
            "--host",
            api_host,
            "--port",
            str(api_port),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        text=True,
    )
    api_log: list[str] = []
    threading.Thread(target=_drain, args=(api, api_log), daemon=True).start()
    webpack = None
    try:
        _wait_for_port(api_host, api_port, api, "api")
        webpack_env = os.environ.copy()
        webpack_env["API_ORIGIN"] = f"http://{api_host}:{api_port}"
        webpack = subprocess.Popen(
            ["node", str(HARNESS)],
            cwd=WEB_ROOT,
            env=webpack_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
        )
        webpack_log: list[str] = []
        threading.Thread(target=_drain, args=(webpack, webpack_log), daemon=True).start()
        listen = _read_listen(webpack, webpack_log)
        yield {
            "api_host": api_host,
            "client_ip": client_ip,
            "port": listen["port"],
            "listen_address": listen["address"],
            "log_path": log_path,
            "listen": listen,
        }
    finally:
        for proc in (webpack, api):
            if proc is None or proc.poll() is not None:
                continue
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        log_path.unlink(missing_ok=True)


def _drain(proc: subprocess.Popen[str], bucket: list[str]) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        bucket.append(line)


def _read_listen(proc: subprocess.Popen[str], lines: list[str]) -> dict[str, object]:
    deadline = time.time() + 120
    seen = 0
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"dev server exited {proc.returncode}: {''.join(lines)}")
        while seen < len(lines):
            line = lines[seen]
            seen += 1
            if line.startswith("LISTEN "):
                return json.loads(line[len("LISTEN ") :])
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGKILL)
    raise RuntimeError(f"dev server produced no LISTEN line: {''.join(lines)}")


class _ProxyClient:
    def __init__(self, stack: dict[str, object]) -> None:
        self.client_ip = str(stack["client_ip"])
        self.port = int(stack["port"])
        self.log_path = Path(str(stack["log_path"]))
        self.listen_address = str(stack["listen_address"])
        self.api_host = str(stack["api_host"])
        self.reachable: bool | None = None

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, str] | None = None,
        xff: str | None = None,
    ) -> tuple[int, bytes, str]:
        body = b"" if payload is None else json.dumps(payload).encode()
        headers = {
            "Host": f"localhost:{self.port}",
            "Connection": "close",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        if xff is not None:
            headers["X-Forwarded-For"] = xff
        try:
            conn = http.client.HTTPConnection(self.client_ip, self.port, timeout=30)
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            raw = response.read()
            cookie = response.getheader("Set-Cookie") or ""
            status = response.status
            conn.close()
        except (ConnectionRefusedError, TimeoutError, OSError) as exc:
            if self._loopback_only():
                self.reachable = False
                return 0, str(exc).encode(), ""
            raise
        self.reachable = True
        return status, raw, cookie

    def _loopback_only(self) -> bool:
        return self.listen_address in {"127.0.0.1", "::1"}

    def events_since(self, mark: int) -> list[dict[str, str]]:
        return _read_events(self.log_path)[mark:]

    def mark(self) -> int:
        return len(_read_events(self.log_path))


@pytest.fixture
def proxy(stack: dict[str, object]) -> Iterator[_ProxyClient]:
    client = _ProxyClient(stack)
    status, body, _ = client.request("GET", "/api/health")
    if client.reachable is False:
        yield client
        return
    assert status == 200, body
    _clear_attempts()
    yield client
    _clear_attempts()


def _clear_attempts() -> None:
    from app.db import SessionLocal
    from app.models import AuthAttempt

    with SessionLocal() as session:
        session.execute(delete(AuthAttempt))
        session.commit()


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _xff(index: int) -> str:
    """A forwarding header whose every hop is unique to this call."""
    return f"198.51.100.{index}, 2001:db8:{index:x}::1"


def _user_count(email: str) -> int:
    from app.db import SessionLocal
    from app.models import User

    with SessionLocal() as session:
        return int(
            session.scalar(select(func.count()).select_from(User).where(User.email == email))
            or 0
        )


def _token_count(email: str, purpose: str) -> int:
    from app.db import SessionLocal
    from app.models import EmailToken, User

    with SessionLocal() as session:
        user_id = session.scalar(select(User.id).where(User.email == email))
        if user_id is None:
            return 0
        return int(
            session.scalar(
                select(func.count())
                .select_from(EmailToken)
                .where(EmailToken.user_id == user_id, EmailToken.purpose == purpose)
            )
            or 0
        )


def _wait_kinds(client: _ProxyClient, mark: int, kind: str, expected: int) -> list[dict[str, str]]:
    deadline = time.time() + 2
    events = client.events_since(mark)
    while time.time() < deadline and _count(events, kind) < expected:
        time.sleep(0.05)
        events = client.events_since(mark)
    return events


def _assert_network_closed(client: _ProxyClient) -> None:
    assert client.reachable is False
    assert client.listen_address in {"127.0.0.1", "::1"}


def _detail(client: _ProxyClient, mark: int, status: int, body: bytes) -> str:
    redacted = []
    for event in client.events_since(mark):
        shown = dict(event)
        if "body" in shown:
            shown["body"] = "<redacted>"
        redacted.append(shown)
    return (
        f"api_peer={client.api_host} listen={client.listen_address} "
        f"client_ip={client.client_ip} status={status} body={body[:180]!r} events={redacted}"
    )


def test_register_budget_survives_a_new_forwarding_header(proxy: _ProxyClient) -> None:
    """The sign-up budget stays spent when the next call names a new client."""
    created: list[str] = []
    for index in range(1, EMAIL_BUDGET + 1):
        email = _email()
        mark = proxy.mark()
        status, body, _ = proxy.request(
            "POST",
            "/api/auth/register",
            {"email": email, "password": PLACEHOLDER_PASSWORD, "full_name": "Ada Lovelace"},
            _xff(index),
        )
        if proxy.reachable is False:
            _assert_network_closed(proxy)
            return
        assert status == 201, _detail(proxy, mark, status, body)
        assert _user_count(email) == 1
        events = _wait_kinds(proxy, mark, "hashpw", 1)
        assert _count(events, "hashpw") == 1, events
        created.append(email)

    email = _email()
    mark = proxy.mark()
    status, body, _ = proxy.request(
        "POST",
        "/api/auth/register",
        {"email": email, "password": PLACEHOLDER_PASSWORD, "full_name": "Ada Lovelace"},
        _xff(EMAIL_BUDGET + 1),
    )
    events = _wait_kinds(proxy, mark, "mail", 1)
    assert status == 429, _detail(proxy, mark, status, body)
    assert _user_count(email) == 0
    assert _count(events, "hashpw") == 0, events
    assert _count(events, "mail") == 0, events
    assert created


def _register(proxy: _ProxyClient, email: str, xff: str) -> tuple[int, bytes, list[dict[str, str]]]:
    mark = proxy.mark()
    status, body, _ = proxy.request(
        "POST",
        "/api/auth/register",
        {"email": email, "password": PLACEHOLDER_PASSWORD, "full_name": "Ada Lovelace"},
        xff,
    )
    events = _wait_kinds(proxy, mark, "mail", 1) if status == 201 else proxy.events_since(mark)
    return status, body, events


def test_resend_stays_quiet_after_the_signup_budget(proxy: _ProxyClient) -> None:
    """A new forwarding header must not send another confirmation message."""
    target = _email()
    status, body, events = _register(proxy, target, _xff(20))
    if proxy.reachable is False:
        _assert_network_closed(proxy)
        return
    assert status == 201, body
    assert _count(events, "mail") == 1, events

    status, body, _ = _register(proxy, _email(), _xff(21))
    assert status == 201, body

    mark = proxy.mark()
    status, body, _ = proxy.request(
        "POST",
        "/api/auth/resend-confirmation",
        {"email": target},
        _xff(22),
    )
    events = _wait_kinds(proxy, mark, "mail", 1)
    assert status == 200, _detail(proxy, mark, status, body)
    assert _token_count(target, "confirm") == 1
    assert _count(events, "mail") == 0, events


def test_forgot_password_stays_quiet_after_the_signup_budget(proxy: _ProxyClient) -> None:
    """A new forwarding header must not send a reset message once sign-up is spent."""
    target = _email()
    status, body, events = _register(proxy, target, _xff(30))
    if proxy.reachable is False:
        _assert_network_closed(proxy)
        return
    assert status == 201, body
    token = _token_from_mail(events)
    status, body, _ = _register(proxy, _email(), _xff(31))
    assert status == 201, body
    confirmed = proxy.request("GET", f"/api/auth/confirm?token={quote(token)}")
    assert confirmed[0] == 302, confirmed[1]

    mark = proxy.mark()
    status, body, _ = proxy.request(
        "POST",
        "/api/auth/forgot-password",
        {"email": target},
        _xff(32),
    )
    events = _wait_kinds(proxy, mark, "mail", 1)
    assert status == 200, _detail(proxy, mark, status, body)
    assert _token_count(target, "reset") == 0
    assert _count(events, "mail") == 0, events


def test_failed_sign_in_budget_survives_a_new_forwarding_header(proxy: _ProxyClient) -> None:
    """A new forwarding header must not buy another password check."""
    for index in range(1, LOGIN_BUDGET + 1):
        mark = proxy.mark()
        status, body, cookie = proxy.request(
            "POST",
            "/api/auth/login",
            {"email": _email(), "password": WRONG_PASSWORD},
            _xff(40 + index),
        )
        if proxy.reachable is False:
            _assert_network_closed(proxy)
            return
        events = _wait_kinds(proxy, mark, "checkpw", 1)
        assert status == 401, _detail(proxy, mark, status, body)
        assert "arpw_session=" not in cookie
        assert _count(events, "checkpw") == 1, events

    mark = proxy.mark()
    status, body, cookie = proxy.request(
        "POST",
        "/api/auth/login",
        {"email": _email(), "password": WRONG_PASSWORD},
        _xff(40 + LOGIN_BUDGET + 1),
    )
    events = _wait_kinds(proxy, mark, "checkpw", 1)
    assert status == 429, _detail(proxy, mark, status, body)
    assert "arpw_session=" not in cookie
    assert _count(events, "checkpw") == 0, events


def _token_from_mail(events: list[dict[str, str]]) -> str:
    for event in events:
        if event.get("kind") != "mail":
            continue
        for part in event.get("body", "").split():
            if "token=" in part:
                return part.split("token=", 1)[1].strip()
    raise AssertionError(f"confirm mail had no token: {events}")
