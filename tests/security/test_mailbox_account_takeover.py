"""Remote readers must not be able to take over an account through the mailbox.

The Compose `mail` service is the product's mailbox for confirmation and password
reset. These tests start that service as the compose file defines it, send the
real messages through the app, and then act as a client on another Docker
network. That client presents no mailbox credentials. It must not be able to
confirm an account, finish a password reset, or read the victim's papers and
source text.

The tests fail while that client can read the messages. They pass once a
non-loopback client without mailbox credentials cannot do so.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit

import httpx
import pytest

from tests.paths import ENV_EXAMPLE, ROOT

API_ROOT = ROOT / "api"
APP_PORT = 18082
APP_ORIGIN = f"http://localhost:{APP_PORT}"
PLACEHOLDER_PASSWORD = "placeholder-password"
REPLACEMENT_PASSWORD = "replacement-placeholder"
SOURCE_MARKER = "mailboxprobealpha"
BUSYBOX = "busybox:1.36"
TOKEN_RE = re.compile(r"token=([A-Za-z0-9_-]+)")

pytestmark = pytest.mark.security


@dataclass
class RemoteResponse:
    reachable: bool
    status: int
    body: str
    header_text: str


@dataclass(frozen=True)
class MailboxAuth:
    username: str
    password: str


def _run(cmd: list[str], *, check: bool = True, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd or ROOT,
        env=env,
        check=check,
        text=True,
        capture_output=True,
    )


def _dotenv() -> dict[str, str]:
    path = ROOT / ".env"
    if not path.exists():
        path.write_text(ENV_EXAMPLE.read_text())
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _service_ip(service: str) -> str:
    inspected = _run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
        ]
        + _container_ids(service)
    )
    ip = inspected.stdout.strip()
    if not ip:
        raise RuntimeError(f"no network address for {service}")
    return ip


def _container_ids(service: str) -> list[str]:
    result = _run(["docker", "compose", "ps", "-q", service])
    ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not ids:
        raise RuntimeError(f"{service} is not running")
    return ids


def _mail_port() -> int:
    result = _run(["docker", "compose", "port", "mail", "8025"])
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        return int(line.rsplit(":", 1)[1])
    raise RuntimeError("mail service does not publish the HTTP port")


def _mailbox_auth() -> MailboxAuth | None:
    result = _run(
        ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}"]
        + _container_ids("mail")
    )
    for line in result.stdout.splitlines():
        if not line.startswith("MP_UI_AUTH="):
            continue
        raw = line.split("=", 1)[1].strip()
        if not raw or raw.startswith("#"):
            return None
        entry = raw.split()[0]
        username, separator, password = entry.partition(":")
        if not separator or not username:
            return None
        return MailboxAuth(username, password)
    return None


def _database_url(db_ip: str) -> str:
    env = _dotenv()
    user = quote_plus(env.get("POSTGRES_USER", "arpw"))
    password = quote_plus(env.get("POSTGRES_PASSWORD", ""))
    database = quote_plus(env.get("POSTGRES_DB", "arpw"))
    return f"postgresql+psycopg://{user}:{password}@{db_ip}:5432/{database}"


def _app_env(database_url: str, mail_ip: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": database_url,
            "SMTP_HOST": mail_ip,
            "SMTP_PORT": "1025",
            "SMTP_FROM": "noreply@localhost",
            "PUBLIC_APP_URL": APP_ORIGIN,
            "PUBLIC_ORIGINS": f"{APP_ORIGIN},http://localhost:8082,http://localhost:3001",
            "JWT_SECRET": secrets.token_hex(32),
            "EMBEDDING_PROVIDER": "stub",
            "UPLOAD_ROOT": "/tmp/arpw-mailbox-security-uploads",
            "COOKIE_SECURE": "false",
        }
    )
    return env


def _wait_http(url: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    last = "not reached"
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return
            last = f"{response.status_code}"
        except Exception as exc:  # noqa: BLE001 — wait loop
            last = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"timed out waiting for {url}: {last}")


def _remote(method: str, url: str, *, json_body: dict | None = None, headers: dict[str, str] | None = None) -> RemoteResponse:
    """Request `url` from a container on the default bridge, not from loopback."""
    parts = urlsplit(url)
    remote_url = urlunsplit(("http", f"host.docker.internal:{parts.port}", parts.path, parts.query, ""))
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "bridge",
        "--add-host=host.docker.internal:host-gateway",
        BUSYBOX,
        "wget",
        "-S",
        "-O",
        "-",
        "--timeout=5",
    ]
    for key, value in (headers or {}).items():
        cmd.extend(["--header", f"{key}: {value}"])
    if json_body is not None:
        cmd.extend(["--header", "Content-Type: application/json", "--post-data", json.dumps(json_body)])
    elif method != "GET":
        raise RuntimeError(f"unsupported remote method {method}")
    cmd.append(remote_url)
    completed = subprocess.run(cmd, text=True, capture_output=True, check=False)
    header_text = completed.stderr or ""
    match = re.search(r"HTTP/\d+(?:\.\d+)?\s+(\d+)", header_text)
    if match is None:
        return RemoteResponse(False, 0, completed.stdout or "", header_text)
    return RemoteResponse(True, int(match.group(1)), completed.stdout or "", header_text)


def _session_cookie(header_text: str) -> str | None:
    for line in header_text.splitlines():
        if "set-cookie:" not in line.lower():
            continue
        cookie = line.split(":", 1)[1].strip()
        if "arpw_session=" in cookie.lower():
            return cookie.split(";", 1)[0].strip()
    return None


class Mailbox:
    def __init__(self, port: int, auth: MailboxAuth | None) -> None:
        self.operator = f"http://127.0.0.1:{port}"
        self.remote_base = f"http://host.docker.internal:{port}"
        self._auth = (auth.username, auth.password) if auth else None

    def wait_for_messages(self, email: str, minimum: int, subject: str) -> None:
        deadline = time.time() + 20
        while time.time() < deadline:
            if len(self._operator_texts(email, subject)) >= minimum:
                return
            time.sleep(0.4)
        raise AssertionError(
            f"operator could not read {minimum} {subject!r} message(s) for the recipient"
        )

    def _operator_texts(self, email: str, subject: str | None) -> list[str]:
        listing = httpx.get(
            f"{self.operator}/api/v1/messages",
            params={"limit": 50},
            auth=self._auth,
            timeout=5.0,
        )
        if listing.status_code != 200:
            return []
        texts: list[str] = []
        for message in listing.json().get("messages") or []:
            if subject is not None and message.get("Subject") != subject:
                continue
            if not _addressed_to(message, email):
                continue
            message_id = message.get("ID") or message.get("id")
            detail = httpx.get(
                f"{self.operator}/api/v1/message/{message_id}",
                auth=self._auth,
                timeout=5.0,
            )
            if detail.status_code != 200:
                continue
            texts.append(detail.json().get("Text") or "")
        return texts

    def remote_texts(self, email: str) -> list[str] | None:
        """Message bodies visible with no mailbox credentials, or None if unreadable."""
        listing = _remote("GET", f"{self.remote_base}/api/v1/messages?limit=50")
        if not listing.reachable or listing.status != 200:
            return None
        try:
            payload = json.loads(listing.body)
        except json.JSONDecodeError:
            return None
        texts: list[str] = []
        for message in payload.get("messages") or []:
            if not _addressed_to(message, email):
                continue
            message_id = message.get("ID") or message.get("id")
            detail = _remote("GET", f"{self.remote_base}/api/v1/message/{message_id}")
            if not detail.reachable or detail.status != 200:
                continue
            try:
                texts.append(json.loads(detail.body).get("Text") or "")
            except json.JSONDecodeError:
                continue
        return texts


def _addressed_to(message: dict, email: str) -> bool:
    for field in ("To", "Cc", "Bcc"):
        for recipient in message.get(field) or []:
            if isinstance(recipient, dict) and recipient.get("Address", "").lower() == email:
                return True
    return False


def _tokens(texts: list[str]) -> list[str]:
    found: list[str] = []
    for text in texts:
        found.extend(TOKEN_RE.findall(text))
    return found


@pytest.fixture(scope="module")
def app_url() -> str:
    if subprocess.run(["docker", "info"], capture_output=True, text=True).returncode != 0:
        pytest.fail("docker is required to exercise the published mailbox")
    up = _run(["docker", "compose", "up", "-d", "db", "mail"], check=False)
    if up.returncode != 0:
        pytest.fail("docker compose could not start db and mail")
    deadline = time.time() + 60
    while time.time() < deadline:
        status = _run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}"] + _container_ids("db"),
            check=False,
        )
        if status.stdout.strip() == "healthy":
            break
        time.sleep(1)
    else:
        pytest.fail("database did not become healthy")

    db_ip = _service_ip("db")
    mail_ip = _service_ip("mail")
    env = _app_env(_database_url(db_ip), mail_ip)
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=API_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if migrated.returncode != 0:
        pytest.fail("alembic upgrade failed")
    Path(env["UPLOAD_ROOT"]).mkdir(parents=True, exist_ok=True)
    log_path = Path("/tmp/arpw-mailbox-security-uvicorn.log")
    log_file = log_path.open("w")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(APP_PORT),
        ],
        cwd=API_ROOT,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    try:
        try:
            _wait_http(f"http://127.0.0.1:{APP_PORT}/api/health")
        except RuntimeError:
            log_file.flush()
            pytest.fail("API did not become healthy")
        yield f"http://127.0.0.1:{APP_PORT}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        log_file.close()


@pytest.fixture(scope="module")
def mailbox(app_url: str) -> Mailbox:
    del app_url
    return Mailbox(_mail_port(), _mailbox_auth())


def _register(client: httpx.Client) -> str:
    email = f"researcher-{uuid.uuid4().hex[:12]}@example.com"
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": PLACEHOLDER_PASSWORD, "full_name": "Researcher"},
        headers={"Origin": APP_ORIGIN},
    )
    assert response.status_code == 201
    return email


def _confirm_with_operator(mailbox: Mailbox, email: str, client: httpx.Client) -> None:
    mailbox.wait_for_messages(email, 1, "Confirm Your Email")
    texts = mailbox._operator_texts(email, "Confirm Your Email")
    tokens = _tokens(texts)
    assert tokens
    response = client.get("/api/auth/confirm", params={"token": tokens[-1]})
    assert response.status_code in (302, 307)


def test_remote_client_cannot_confirm_registration(app_url: str, mailbox: Mailbox) -> None:
    with httpx.Client(base_url=app_url, timeout=20.0) as client:
        email = _register(client)
        mailbox.wait_for_messages(email, 1, "Confirm Your Email")
        _attacker_confirm(mailbox, email)
        login = client.post(
            "/api/auth/login",
            json={"email": email, "password": PLACEHOLDER_PASSWORD},
        )
    assert login.status_code == 403
    assert login.json()["detail"]["code"] == "email_not_confirmed"


def test_remote_client_cannot_confirm_resend(app_url: str, mailbox: Mailbox) -> None:
    with httpx.Client(base_url=app_url, timeout=20.0) as client:
        email = _register(client)
        mailbox.wait_for_messages(email, 1, "Confirm Your Email")
        resent = client.post(
            "/api/auth/resend-confirmation",
            json={"email": email},
            headers={"Origin": APP_ORIGIN},
        )
        assert resent.status_code == 200
        mailbox.wait_for_messages(email, 2, "Confirm Your Email")
        _attacker_confirm(mailbox, email)
        login = client.post(
            "/api/auth/login",
            json={"email": email, "password": PLACEHOLDER_PASSWORD},
        )
    assert login.status_code == 403
    assert login.json()["detail"]["code"] == "email_not_confirmed"


def test_remote_client_cannot_reset_password_or_read_papers(app_url: str, mailbox: Mailbox) -> None:
    source = (
        f"The uploaded source says {SOURCE_MARKER} and records a coastal finding "
        "in enough ordinary words to remain a retrievable passage."
    )
    with httpx.Client(base_url=app_url, timeout=30.0) as victim:
        email = _register(victim)
        _confirm_with_operator(mailbox, email, victim)
        login = victim.post(
            "/api/auth/login",
            json={"email": email, "password": PLACEHOLDER_PASSWORD},
        )
        assert login.status_code == 200
        paper = victim.post(
            "/api/papers",
            json={"title": "Researcher draft", "paper_type": "Literature Review"},
            headers={"Origin": APP_ORIGIN},
        )
        assert paper.status_code == 201
        paper_id = paper.json()["paper_id"]
        upload = victim.post(
            "/api/references",
            data={"source_role": "literature"},
            files={"file": ("source.txt", source.encode(), "text/plain")},
            headers={"Origin": APP_ORIGIN},
        )
        assert upload.status_code == 201
        retrieved = victim.post(
            f"/api/papers/{paper_id}/retrieve",
            json={
                "research_prompt": SOURCE_MARKER,
                "paper_type": "Literature Review",
                "sections": ["Literature Review"],
            },
            headers={"Origin": APP_ORIGIN},
        )
        assert retrieved.status_code == 200
        assert SOURCE_MARKER in retrieved.text

        forgot = victim.post(
            "/api/auth/forgot-password",
            json={"email": email},
            headers={"Origin": APP_ORIGIN},
        )
        assert forgot.status_code == 200
        mailbox.wait_for_messages(email, 1, "Reset Your Password")

        taken_over = _attacker_reset(mailbox, email)
        papers = _remote(
            "GET",
            f"http://host.docker.internal:{APP_PORT}/api/papers",
            headers=_attacker_headers(taken_over.cookie),
        )
        one = _remote(
            "GET",
            f"http://host.docker.internal:{APP_PORT}/api/papers/{paper_id}",
            headers=_attacker_headers(taken_over.cookie),
        )
        passages = _remote(
            "POST",
            f"http://host.docker.internal:{APP_PORT}/api/papers/{paper_id}/retrieve",
            json_body={
                "research_prompt": SOURCE_MARKER,
                "paper_type": "Literature Review",
                "sections": ["Literature Review"],
            },
            headers=_attacker_headers(taken_over.cookie),
        )
        still = victim.post(
            "/api/auth/login",
            json={"email": email, "password": PLACEHOLDER_PASSWORD},
        )

    assert still.status_code == 200
    assert taken_over.is_victim is False
    assert "Researcher draft" not in papers.body
    assert "Researcher draft" not in one.body
    assert SOURCE_MARKER not in passages.body


@dataclass
class Takeover:
    is_victim: bool
    cookie: str | None


def _attacker_headers(cookie: str | None) -> dict[str, str]:
    headers = {"Origin": APP_ORIGIN}
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _attacker_confirm(mailbox: Mailbox, email: str) -> None:
    texts = mailbox.remote_texts(email)
    if not texts:
        return
    for token in _tokens(texts):
        _remote(
            "GET",
            f"http://host.docker.internal:{APP_PORT}/api/auth/confirm?token={token}",
        )


def _attacker_reset(mailbox: Mailbox, email: str) -> Takeover:
    texts = mailbox.remote_texts(email)
    cookie = None
    if texts:
        for token in _tokens(texts):
            if len(token) < 8:
                continue
            response = _remote(
                "POST",
                f"http://host.docker.internal:{APP_PORT}/api/auth/reset-password",
                json_body={"token": token, "password": REPLACEMENT_PASSWORD},
                headers={"Origin": APP_ORIGIN},
            )
            found = _session_cookie(response.header_text)
            if found:
                cookie = found
    me = _remote(
        "GET",
        f"http://host.docker.internal:{APP_PORT}/api/auth/me",
        headers=_attacker_headers(cookie),
    )
    is_victim = me.reachable and me.status == 200 and email in me.body
    return Takeover(is_victim, cookie)
