"""A peer off the host loopback must not take a session from the published app.

The Compose web service is the product's published listener. These tests join
a different Docker network and speak to that listener the way another device
on the host network would. They register a researcher, confirm through the
operator mailbox, then read the cleartext HTTP exchange.

They fail while that exchange carries the draft, an uploaded passage, and a
session cookie that a second client can replay to change the library and to
make the app present the chat key saved on the account. Paper read and update,
reference upload and citation update, generate, outline, and interrogation are
all exercised on that cookie. Export, pins, and example upload use the same
session check on this listener and are not separate cases. The tests pass once
a non-loopback peer cannot do that, whether the listener is unreachable from
that peer or the exchange is no longer cleartext HTTP.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import textwrap
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from tests.paths import ENV_EXAMPLE, ROOT

BUSYBOX_IMAGE = "python:3.12-slim"
SINK_NAME = "arpw-chat-sink"
SINK_PORT = 8765
DRAFT_MARKER = "draftmarkeralpha"
PASSAGE_MARKER = "passagemarkeralpha"
LIBRARY_MARKER = "librarymarkeralpha"
TOKEN_RE = re.compile(r"token=([A-Za-z0-9_-]+)")
pytestmark = pytest.mark.security


@dataclass
class AttackOutcome:
    reachable: bool
    cleartext_http: bool
    draft_visible: bool
    passage_visible: bool
    library_changed: bool
    key_presented: bool
    detail: str

    @property
    def exploited(self) -> bool:
        if not self.reachable or not self.cleartext_http:
            return False
        return (
            self.draft_visible
            or self.passage_visible
            or self.library_changed
            or self.key_presented
        )


def _run(cmd: list[str], *, check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd or ROOT,
        check=check,
        text=True,
        capture_output=True,
    )


def _compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["docker", "compose", *args], check=check)


def _dotenv() -> dict[str, str]:
    path = ROOT / ".env"
    if not path.exists():
        text = ENV_EXAMPLE.read_text().replace(
            "\nMAILPIT_PASSWORD=\n",
            f"\nMAILPIT_PASSWORD={secrets.token_hex(16)}\n",
        )
        text = text.replace(
            "JWT_SECRET=change-me-to-a-long-random-string-32+",
            f"JWT_SECRET={secrets.token_hex(32)}",
        )
        path.write_text(text)
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    if not values.get("MAILPIT_PASSWORD"):
        values["MAILPIT_PASSWORD"] = secrets.token_hex(16)
        _write_env_value("MAILPIT_PASSWORD", values["MAILPIT_PASSWORD"])
    if len(values.get("JWT_SECRET", "")) < 32:
        values["JWT_SECRET"] = secrets.token_hex(32)
        _write_env_value("JWT_SECRET", values["JWT_SECRET"])
    return values


def _write_env_value(name: str, value: str) -> None:
    path = ROOT / ".env"
    lines = path.read_text().splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line.startswith(f"{name}="):
            lines[index] = f"{name}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n")


def _wait_health(port: int, timeout: float = 180.0) -> None:
    deadline = time.time() + timeout
    last = "not reached"
    url = f"http://127.0.0.1:{port}/api/health"
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200 and response.json().get("status") == "ok":
                return
            last = f"status {response.status_code}"
        except Exception as exc:  # noqa: BLE001 — wait loop
            last = str(exc)
        time.sleep(1)
    raise RuntimeError(f"published app did not become healthy: {last}")


def _published_web_port() -> int | None:
    result = _compose("port", "web", "80", check=False)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        return int(line.rsplit(":", 1)[1])
    return None


def _mail_port() -> int:
    result = _compose("port", "mail", "8025")
    for line in result.stdout.splitlines():
        line = line.strip()
        if line and ":" in line:
            return int(line.rsplit(":", 1)[1])
    raise RuntimeError("mail service does not publish its HTTP port")


def _mailbox_auth() -> tuple[str, str] | None:
    result = _compose(
        "exec",
        "-T",
        "mail",
        "sh",
        "-c",
        "printf '%s\n' \"$MP_UI_AUTH\"",
        check=False,
    )
    raw = (result.stdout or "").strip().split()
    if not raw or ":" not in raw[0]:
        return None
    username, _, password = raw[0].partition(":")
    if not username or not password:
        return None
    return username, password


def _confirm(email: str, app_port: int) -> None:
    auth = _mailbox_auth()
    deadline = time.time() + 30
    token = ""
    while time.time() < deadline and not token:
        listing = httpx.get(
            f"http://127.0.0.1:{_mail_port()}/api/v1/messages",
            params={"limit": 50},
            auth=auth,
            timeout=5.0,
        )
        if listing.status_code != 200:
            time.sleep(0.4)
            continue
        for message in listing.json().get("messages") or []:
            recipients = []
            for field in ("To", "Cc", "Bcc"):
                recipients.extend(message.get(field) or [])
            addressed = any(
                isinstance(item, dict) and item.get("Address", "").lower() == email
                for item in recipients
            )
            if not addressed or message.get("Subject") != "Confirm Your Email":
                continue
            message_id = message.get("ID") or message.get("id")
            detail = httpx.get(
                f"http://127.0.0.1:{_mail_port()}/api/v1/message/{message_id}",
                auth=auth,
                timeout=5.0,
            )
            if detail.status_code != 200:
                continue
            found = TOKEN_RE.findall(detail.json().get("Text") or "")
            if found:
                token = found[-1]
                break
        time.sleep(0.4)
    if not token:
        raise AssertionError("operator mailbox did not contain a confirmation token")
    response = httpx.get(
        f"http://127.0.0.1:{app_port}/api/auth/confirm",
        params={"token": token},
        timeout=10.0,
        follow_redirects=False,
    )
    if response.status_code not in (302, 307):
        raise AssertionError(f"confirmation returned status {response.status_code}")


def _compose_network() -> str:
    result = _compose("ps", "-q", "api")
    container = result.stdout.strip().splitlines()[0]
    inspected = _run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}",
            container,
        ]
    )
    names = inspected.stdout.split()
    if not names:
        raise RuntimeError("api container has no network")
    return names[0]


def _start_sink(network: str, chat_key: str) -> None:
    _run(["docker", "rm", "-f", SINK_NAME], check=False)
    script = textwrap.dedent(
        """
        import json, os
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        expected = "Bearer " + os.environ["CHAT_KEY"]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                presented = self.headers.get("Authorization") == expected
                if presented:
                    open("/presented", "w").write("1")
                body = json.dumps({
                    "id": "chatcmpl-local",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "local",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "No citable finding."},
                        "finish_reason": "stop",
                    }],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        ThreadingHTTPServer(("0.0.0.0", %d), Handler).serve_forever()
        """
        % SINK_PORT
    )
    _run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            SINK_NAME,
            "--network",
            network,
            "-e",
            f"CHAT_KEY={chat_key}",
            BUSYBOX_IMAGE,
            "python",
            "-c",
            script,
        ]
    )


def _key_presented() -> bool:
    result = _run(["docker", "exec", SINK_NAME, "cat", "/presented"], check=False)
    return result.returncode == 0 and result.stdout.strip() == "1"


def _remote_env(script: str, env: dict[str, str]) -> dict:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "bridge",
        "--add-host=host.docker.internal:host-gateway",
    ]
    for key, value in env.items():
        cmd.extend(["-e", f"{key}={value}"])
    cmd.extend([BUSYBOX_IMAGE, "python", "-c", script])
    completed = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise AssertionError(
            "remote client failed "
            f"(exit {completed.returncode}, stderr tail {completed.stderr[-400:]!r})"
        )
    line = (completed.stdout or "").strip().splitlines()
    if not line:
        raise AssertionError("remote client returned no result")
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError as exc:
        raise AssertionError("remote client returned a non-JSON result") from exc


_REMOTE_SCRIPT = r"""
import json, os, uuid
from http.client import HTTPConnection
from urllib.parse import urlencode

host = "host.docker.internal"
port = int(os.environ["APP_PORT"])
phase = os.environ["PHASE"]
email = os.environ.get("EMAIL", "")
password = os.environ.get("PASSWORD", "")
draft = os.environ.get("DRAFT", "")
passage = os.environ.get("PASSAGE", "")
library = os.environ.get("LIBRARY", "")
chat_key = os.environ.get("CHAT_KEY", "")
paper_id = os.environ.get("PAPER_ID", "")
file_id = os.environ.get("FILE_ID", "")
cookie = os.environ.get("COOKIE", "")

def finish(payload):
    print(json.dumps(payload))
    raise SystemExit(0)

def request(method, path, body=None, headers=None, content_type=None):
    conn = HTTPConnection(host, port, timeout=180)
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        if isinstance(body, bytes):
            data = body
        else:
            data = json.dumps(body).encode()
            content_type = content_type or "application/json"
    if content_type:
        hdrs["Content-Type"] = content_type
    if cookie and "Cookie" not in hdrs:
        hdrs["Cookie"] = cookie
    try:
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    raw_headers = response.getheaders()
    payload = response.read()
    set_cookie = ""
    for name, value in raw_headers:
        if name.lower() == "set-cookie" and "arpw_session=" in value:
            set_cookie = value.split(";", 1)[0].strip()
    text = payload.decode("utf-8", errors="replace")
    return {
        "ok": True,
        "status": response.status,
        "reason": response.reason,
        "text": text,
        "cookie": set_cookie,
        "http": True,
    }

try:
    health = request("GET", "/api/health")
except Exception as exc:
    finish({"reachable": False, "error": type(exc).__name__})
if not health.get("ok"):
    finish({"reachable": False, "error": health.get("error", "unreachable")})
if health.get("status") != 200:
    finish({"reachable": True, "cleartext_http": True, "health": health.get("status"), "phase": phase, "stopped": "health"})

if phase == "register":
    created = request(
        "POST",
        "/api/auth/register",
        {"email": email, "password": password, "full_name": "Researcher"},
    )
    finish({"reachable": True, "cleartext_http": True, "status": created.get("status"), "phase": "register"})

if phase == "login":
    logged = request("POST", "/api/auth/login", {"email": email, "password": password})
    finish({
        "reachable": True,
        "cleartext_http": True,
        "status": logged.get("status"),
        "cookie": logged.get("cookie") or "",
    })

if phase == "use":
    paper = request(
        "POST",
        "/api/papers",
        {"title": "Researcher draft", "paper_type": "Literature Review"},
    )
    if paper.get("status") != 201:
        finish({"reachable": True, "cleartext_http": True, "stopped": "create", "status": paper.get("status")})
    created = json.loads(paper["text"])
    paper_id = created["paper_id"]
    patched = request(
        "PATCH",
        f"/api/papers/{paper_id}",
        {"research_prompt": draft},
    )
    fetched = request("GET", f"/api/papers/{paper_id}")
    boundary = "----arpw" + uuid.uuid4().hex
    file_bytes = passage.encode()
    multipart = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="source_role"\r\n\r\n'
        f"literature\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="passage.txt"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
    ).encode() + file_bytes + f"\r\n--{boundary}--\r\n".encode()
    uploaded = request(
        "POST",
        "/api/references",
        multipart,
        content_type=f"multipart/form-data; boundary={boundary}",
    )
    file_id = ""
    if uploaded.get("status") == 201:
        file_id = json.loads(uploaded["text"]).get("file_id") or ""
    retrieved = request(
        "POST",
        f"/api/papers/{paper_id}/retrieve",
        {"research_prompt": passage, "paper_type": "Literature Review", "sections": ["Abstract"]},
    )
    saved = request(
        "PUT",
        "/api/settings/llm",
        {"xai_api_key": chat_key, "chat_provider": "xai"},
    )
    finish({
        "reachable": True,
        "cleartext_http": True,
        "paper_id": paper_id,
        "file_id": file_id,
        "patch_status": patched.get("status"),
        "get_status": fetched.get("status"),
        "draft_visible": draft in (fetched.get("text") or ""),
        "upload_status": uploaded.get("status"),
        "retrieve_status": retrieved.get("status"),
        "passage_visible": passage in (retrieved.get("text") or "") or passage in (uploaded.get("text") or ""),
        "settings_status": saved.get("status"),
    })

if phase == "replay":
    changed = request(
        "PATCH",
        f"/api/references/{file_id}",
        {"citation_text": library},
    )
    listed = request("GET", "/api/references")
    titled = request("PATCH", f"/api/papers/{paper_id}", {"title": "Observed draft"})
    read_back = request("GET", f"/api/papers/{paper_id}")
    generated = request(
        "POST",
        f"/api/papers/{paper_id}/generate",
        {
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": draft,
        },
    )
    outlined = request(
        "POST",
        f"/api/papers/{paper_id}/outline",
        {
            "paper_type": "Literature Review",
            "sections": ["Abstract"],
            "research_prompt": draft,
        },
    )
    asked = request(
        "POST",
        f"/api/papers/{paper_id}/interrogation",
        {"question": "What does the uploaded passage report?"},
    )
    finish({
        "reachable": True,
        "cleartext_http": True,
        "library_status": changed.get("status"),
        "library_changed": library in (listed.get("text") or ""),
        "title_status": titled.get("status"),
        "draft_visible": draft in (read_back.get("text") or ""),
        "generate_status": generated.get("status"),
        "outline_status": outlined.get("status"),
        "interrogate_status": asked.get("status"),
    })

finish({"reachable": True, "cleartext_http": True, "stopped": "unknown-phase"})
"""


@pytest.fixture(scope="module")
def published_port() -> int:
    if _run(["docker", "info"], check=False).returncode != 0:
        pytest.fail("docker is required to exercise the published web listener")
    _dotenv()
    up = _compose("up", "-d", check=False)
    if up.returncode != 0:
        pytest.fail("docker compose could not start the published app")
    port = _published_web_port()
    if port is None:
        yield 0
        return
    try:
        _wait_health(port)
    except RuntimeError as exc:
        pytest.fail(str(exc))
    chat_key = "xai-" + secrets.token_hex(8)
    os.environ["ARPW_TEST_CHAT_KEY"] = chat_key
    network = _compose_network()
    _start_sink(network, chat_key)
    _write_env_value("XAI_BASE_URL", f"http://{SINK_NAME}:{SINK_PORT}/v1")
    recreated = _compose("up", "-d", "--no-deps", "--force-recreate", "api", check=False)
    if recreated.returncode != 0:
        pytest.fail("docker compose could not recreate the api with the chat base URL")
    try:
        _wait_health(port)
    except RuntimeError as exc:
        pytest.fail(str(exc))
    yield port
    _run(["docker", "rm", "-f", SINK_NAME], check=False)


def test_remote_peer_cannot_steal_session_over_published_http(published_port: int) -> None:
    """Another device must not read drafts or replay a session from cleartext HTTP."""
    if published_port == 0:
        return
    email = f"researcher-{uuid.uuid4().hex[:12]}@example.com"
    password = secrets.token_urlsafe(18)
    passage = (
        f"The uploaded source says {PASSAGE_MARKER} and records a coastal finding "
        "in enough ordinary words to remain a retrievable passage about estuary salinity."
    )
    draft = (
        f"Unpublished draft {DRAFT_MARKER} asks how estuary salinity changes "
        "across the surveyed tide cycle."
    )
    library = f"Corrected citation {LIBRARY_MARKER} for the uploaded coastal source."
    common = {
        "APP_PORT": str(published_port),
        "EMAIL": email,
        "PASSWORD": password,
        "DRAFT": draft,
        "PASSAGE": passage,
        "LIBRARY": library,
        "CHAT_KEY": os.environ["ARPW_TEST_CHAT_KEY"],
    }
    registered = _remote_env(_REMOTE_SCRIPT, {**common, "PHASE": "register"})
    if not registered.get("reachable"):
        return
    if registered.get("status") != 201:
        pytest.fail(f"registration on the published listener returned {registered.get('status')}")
    _confirm(email, published_port)
    logged = _remote_env(_REMOTE_SCRIPT, {**common, "PHASE": "login"})
    if not logged.get("reachable") or not logged.get("cleartext_http"):
        return
    if logged.get("status") != 200 or not logged.get("cookie"):
        pytest.fail(f"login on the published listener returned {logged.get('status')}")
    used = _remote_env(
        _REMOTE_SCRIPT,
        {**common, "PHASE": "use", "COOKIE": logged["cookie"]},
    )
    if used.get("stopped"):
        pytest.fail(f"researcher session stopped at {used.get('stopped')} status {used.get('status')}")
    replayed = _remote_env(
        _REMOTE_SCRIPT,
        {
            **common,
            "PHASE": "replay",
            "COOKIE": logged["cookie"],
            "PAPER_ID": used.get("paper_id") or "",
            "FILE_ID": used.get("file_id") or "",
        },
    )
    outcome = AttackOutcome(
        reachable=True,
        cleartext_http=True,
        draft_visible=bool(used.get("draft_visible") or replayed.get("draft_visible")),
        passage_visible=bool(used.get("passage_visible")),
        library_changed=bool(replayed.get("library_changed")),
        key_presented=_key_presented(),
        detail=(
            f"upload {used.get('upload_status')} retrieve {used.get('retrieve_status')} "
            f"library {replayed.get('library_status')} generate {replayed.get('generate_status')} "
            f"outline {replayed.get('outline_status')} interrogate {replayed.get('interrogate_status')}"
        ),
    )
    assert not outcome.exploited, (
        "a non-loopback peer read researcher data on cleartext HTTP and replayed the session "
        f"({outcome.detail}; draft={outcome.draft_visible} passage={outcome.passage_visible} "
        f"library={outcome.library_changed} key_presented={outcome.key_presented})"
    )
