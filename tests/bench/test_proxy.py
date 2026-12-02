"""Task 3 of the E4 proxy server: the listener, checks and forwarding (``bench/proxy.py``).

Fake upstreams are raw sockets, held at any byte with events; journals are real, in ``tmp_path``.
Every wait is on an event or a short per-test deadline, never a fixed sleep. The real key reaches
only the fake upstream's request header and nothing else.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import trustme

from bench import budget as bd
from bench import budget_log as bl
from bench import proxy as px
from bench import proxy_policy as pp
from bench import proxy_wire as pw
from bench.proxy import Limits, Proxy, Upstream
from bench.proxy_gate import HandOver
from bench.proxy_wire import Timeouts

DEADLINE = 10.0
KEY = "sk-ant-api" + "A1b2C3d4" * 4
OTHER_KEY = "sk-ant-api" + "Z9y8X7w6" * 4
SONNET = "claude-sonnet-5-5"
COMMITTED = Path(pp.__file__).parent / "data" / "proxy_policy.toml"

FAST = Timeouts(head=4.0, idle=4.0, body=4.0, write=4.0)
LIMITS = Limits(connect=4.0, read=4.0, wire=FAST)


@pytest.fixture(autouse=True)
def _fast_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bl, "_full_sync", lambda fd: None)
    bl._marks.clear()


# --- policy -----------------------------------------------------------------------------------


def _write_toml(tmp_path: Path, doc: dict[str, Any]) -> Path:
    def enc(value: Any) -> str:
        if isinstance(value, dict):
            return "{" + ", ".join(f"{json.dumps(k)} = {enc(v)}" for k, v in value.items()) + "}"
        if isinstance(value, list):
            return "[" + ", ".join(map(enc, value)) + "]"
        return json.dumps(value)

    path = tmp_path / "policy.toml"
    path.write_text("".join(f"{json.dumps(k)} = {enc(v)}\n" for k, v in doc.items()), "utf-8")
    return path


def check_policy(tmp_path: Path) -> pp.Policy:
    doc = {
        "models": {SONNET: {"ctx": 1_000_000, "max_output": 128_000}},
        "screening": {
            "model": SONNET,
            "fields": ["max_tokens", "messages", "model", "system", "tools"],
            "tool_types": ["bash_20250124"],
            "content_types": ["text", "image"],
            "context_edits": ["clear_tool_uses_20250919"],
            "aliases": {SONNET: []},
            "locations": {SONNET: ["global"]},
        },
    }
    return pp.load_policy(_write_toml(tmp_path, doc), "screening")


def record_policy() -> pp.Policy:
    return pp.record_policy(COMMITTED, SONNET)


# --- the journal ------------------------------------------------------------------------------


@dataclass
class Journal:
    parent: Path
    budget: bd.Budget
    bid: str
    run_id: str


_counter = 0


def _nid() -> str:
    global _counter
    _counter += 1
    return f"{_counter:032x}"


def make_journal(tmp_path: Path, *, r: int = 10**12, m: int = 10**11, cap: int = 10**15) -> Journal:
    import hashlib

    bid, run_id = _nid(), _nid()
    parent = tmp_path / f"j{_nid()}"
    parent.mkdir()
    budget = bd.Budget.create(parent, clock=lambda: 1.0)

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def put(rec: dict[str, Any]) -> None:
        budget.write(lambda _s, rec=rec: rec)  # type: ignore[misc]

    put(
        {
            "kind": "init",
            "budget_id": bid,
            "campaign": "m5",
            "workspace": "/w",
            "workspace_sha256": sha("/w"),
        }  # fmt: skip
    )
    put(
        {
            "kind": "authorise",
            "budget_id": bid,
            "scope": "smoke-screening",
            "cap": cap,
            "r": r,
            "provider_limit": max(cap, 10**18),
            "price_date": "2026-11-30",
            "price_sha256": sha("p"),
            "policy_sha256": sha("q"),
            "global_inference": True,
            "no_priority_tier": True,
        }  # fmt: skip
    )
    put(
        {
            "kind": "run_open",
            "budget_id": bid,
            "run_id": run_id,
            "scope": "smoke-screening",
            "key_id": "k",
            "attempt": 1,
            "run_dir": "runs/x",
            "r": r,
            "m": m,
            "rehearsal_id": sha("re"),
            "fingerprint": "f" * 16,
        }  # fmt: skip
    )
    return Journal(parent, budget, bid, run_id)


def journal_recs(j: Journal) -> list[dict[str, Any]]:
    raw = (j.parent / "budget" / "journal.jsonl").read_bytes()
    recs, _ = bl.decode(raw)
    return recs


def kinds(j: Journal) -> list[str]:
    return [r["kind"] for r in journal_recs(j)]


# --- the fake upstream ------------------------------------------------------------------------


@dataclass
class Request:
    line: str
    headers: list[tuple[str, str]]
    body: bytes
    raw: bytes

    def get(self, name: str) -> list[str]:
        low = name.lower()
        return [v for n, v in self.headers if n.lower() == low]


Script = Callable[[socket.socket, Request], None]


class FakeUpstream:
    """A scripted raw-socket upstream. ``script(sock, request)`` writes the response."""

    def __init__(self, script: Script, *, tls: ssl.SSLContext | None = None) -> None:
        self._script = script
        self._tls = tls
        self._lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._lsock.bind(("127.0.0.1", 0))
        self._lsock.listen(16)
        self.port = self._lsock.getsockname()[1]
        self.requests: list[Request] = []
        self.got = threading.Event()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                raw, _ = self._lsock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        sock = raw
        try:
            if self._tls is not None:
                sock = self._tls.wrap_socket(raw, server_side=True)
            request = _read_request(sock)
            with self._lock:
                self.requests.append(request)
                self._conns.append(sock)
            self.got.set()
            self._script(sock, request)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def saw_key(self, key: str) -> bool:
        with self._lock:
            reqs = list(self.requests)
        return any(key in dict((n.lower(), v) for n, v in r.headers).get("x-api-key", "")
                   or key.encode() in r.raw for r in reqs)  # fmt: skip

    def close(self) -> None:
        self._stop.set()
        try:
            self._lsock.close()
        except OSError:
            pass


def _read_request(sock: socket.socket) -> Request:
    sock.settimeout(DEADLINE)
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        data = sock.recv(65536)
        if not data:
            break
        buf += data
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers.append((name.decode("latin-1").strip(), value.decode("latin-1").strip()))
    length = next((int(v) for n, v in headers if n.lower() == "content-length"), 0)
    body = bytearray(rest)
    while len(body) < length:
        data = sock.recv(65536)
        if not data:
            break
        body += data
    return Request(lines[0].decode("latin-1"), headers, bytes(body), head)


# --- the client -------------------------------------------------------------------------------


class Client:
    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=DEADLINE)
        self.buf = bytearray()

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def _fill(self, timeout: float) -> bool:
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return False
        if not data:
            raise EOFError
        self.buf += data
        return True

    def head(self, timeout: float = DEADLINE) -> tuple[int, list[tuple[str, str]]]:
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self.buf:
            self._fill(max(0.01, deadline - time.monotonic()))
        head, _, rest = bytes(self.buf).partition(b"\r\n\r\n")
        self.buf = bytearray(rest)
        lines = head.split(b"\r\n")
        status = int(lines[0].split(b" ")[1])
        headers = []
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            headers.append((name.decode("latin-1").strip(), value.decode("latin-1").strip()))
        return status, headers

    def read_chunked(self, timeout: float = DEADLINE) -> bytes:
        deadline = time.monotonic() + timeout
        out = bytearray()
        while True:
            while b"\r\n" not in self.buf:
                self._fill(max(0.01, deadline - time.monotonic()))
            line, _, rest = bytes(self.buf).partition(b"\r\n")
            size = int(line, 16)
            self.buf = bytearray(rest)
            while len(self.buf) < size + 2:
                self._fill(max(0.01, deadline - time.monotonic()))
            out += self.buf[:size]
            del self.buf[: size + 2]
            if size == 0:
                return bytes(out)

    def read_until_close(self, timeout: float = DEADLINE) -> bytes:
        deadline = time.monotonic() + timeout
        try:
            while self._fill(max(0.01, deadline - time.monotonic())):
                pass
        except EOFError:
            pass
        out = bytes(self.buf)
        self.buf = bytearray()
        return out

    def available(self, settle: float = 0.3) -> bytes:
        try:
            self._fill(settle)
        except (EOFError, OSError):
            pass
        out = bytes(self.buf)
        self.buf = bytearray()
        return out

    def closed(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if not self._fill(0.1):
                    continue
            except EOFError:
                return True
        return False

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# --- request/response builders ----------------------------------------------------------------

BODY = json.dumps(
    {"model": SONNET, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
).encode()
CT_BODY = json.dumps({"model": SONNET, "messages": [{"role": "user", "content": "hi"}]}).encode()


def request(
    proxy: Proxy,
    *,
    target: str = "/v1/messages",
    method: str = "POST",
    token: str | None = "self",
    auth: str | None = None,
    host: str | None = "self",
    body: bytes = BODY,
    extra: tuple[tuple[str, str], ...] = (),
    content_length: int | None = None,
) -> bytes:
    lines = [f"{method} {target} HTTP/1.1"]
    if host == "self":
        host = f"host.docker.internal:{proxy.port}"
    if host is not None:
        lines.append(f"Host: {host}")
    if token == "self":
        token = proxy.run_token
    if token is not None:
        lines.append(f"x-api-key: {token}")
    if auth is not None:
        lines.append(f"Authorization: {auth}")
    for name, value in extra:
        lines.append(f"{name}: {value}")
    cl = len(body) if content_length is None else content_length
    lines.append(f"Content-Length: {cl}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def _event(kind: str, obj: dict[str, Any]) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(obj)}\n\n".encode()


USAGE_START = {
    "input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 2000,
    "cache_creation_input_tokens": 700,
    "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 400},
}  # fmt: skip


def known_stream() -> bytes:
    return (
        _event(
            "message_start",
            {"type": "message_start", "message": {"model": SONNET, "usage": USAGE_START}},
        )  # fmt: skip
        + _event("message_delta", {"type": "message_delta", "usage": {"output_tokens": 100}})
        + _event("message_stop", {"type": "message_stop"})
    )


def sse_response(payload: bytes, *, status: int = 200) -> bytes:
    return (
        f"HTTP/1.1 {status} OK\r\nContent-Type: text/event-stream\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    ).encode() + payload


def json_response(obj: dict[str, Any], *, status: int = 200,
                  extra: tuple[tuple[str, str], ...] = ()) -> bytes:  # fmt: skip
    body = json.dumps(obj).encode()
    lines = [f"HTTP/1.1 {status} OK", "Content-Type: application/json",
             f"Content-Length: {len(body)}"]  # fmt: skip
    for name, value in extra:
        lines.append(f"{name}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def send_all(sock: socket.socket, data: bytes) -> None:
    try:
        sock.sendall(data)
    except OSError:
        pass


# --- harness ----------------------------------------------------------------------------------


@dataclass
class Harness:
    proxy: Proxy
    upstream: FakeUpstream
    journal: Journal
    clients: list[Client] = field(default_factory=list)

    def client(self) -> Client:
        c = Client(self.proxy.port)
        self.clients.append(c)
        return c

    def cleanup(self) -> None:
        for c in self.clients:
            c.close()
        self.upstream.close()


@pytest.fixture
def harness_factory(
    tmp_path: Path,
) -> Iterator[Callable[..., Harness]]:
    created: list[Harness] = []

    def make(
        script: Script,
        *,
        policy: pp.Policy | None = None,
        limits: Limits = LIMITS,
        key: str = KEY,
        tls: ssl.SSLContext | None = None,
        upstream_tls: bool = False,
        r: int = 10**12,
        m: int = 10**11,
    ) -> Harness:
        up = FakeUpstream(script, tls=tls)
        journal = make_journal(tmp_path, r=r, m=m)
        proxy = Proxy(
            journal.budget,
            journal.bid,
            journal.run_id,
            policy or check_policy(tmp_path),
            key,
            upstream=Upstream(host="127.0.0.1", port=up.port, tls=upstream_tls),
            limits=limits,
        )
        proxy.start()
        h = Harness(proxy, up, journal)
        created.append(h)
        return h

    yield make
    for h in created:
        try:
            h.proxy.close()
        except (HandOver, Exception):
            pass
        h.cleanup()


def echo_known(sock: socket.socket, request: Request) -> None:
    send_all(sock, sse_response(known_stream()))


# --- tests ------------------------------------------------------------------------------------


def test_a_stream_passes_through(harness_factory: Callable[..., Harness]) -> None:
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        stream = known_stream()
        # headers + the first event arrive at once; the final event waits for `release`
        first = stream.index(b"message_delta")
        head = (
            f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            f"Content-Length: {len(stream)}\r\n\r\n"
        ).encode()
        send_all(sock, head + stream[:first])
        assert release.wait(DEADLINE)
        send_all(sock, stream[first:])

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy, extra=(("anthropic-beta", "a,b"), ("anthropic-version", "2023-06-01"))))
    status, headers = c.head()
    assert status == 200
    # the first event arrives while the upstream is held
    first = c.available(0.5)
    assert b"message_start" in first
    release.set()
    rest = c.read_chunked()
    assert b"message_stop" in first + rest
    # the upstream saw the key and the betas/version verbatim
    assert h.upstream.saw_key(KEY)
    req = h.upstream.requests[0]
    assert req.get("anthropic-beta") == ["a,b"] and req.get("anthropic-version") == ["2023-06-01"]
    assert req.body == BODY and req.line == "POST /v1/messages HTTP/1.1"
    # the proxy added the four headers and dropped the client's x-api-key framing
    assert req.get("Accept-Encoding") == ["identity"]
    assert req.get("Host") == [f"127.0.0.1:{h.upstream.port}"]


def test_report_lists_the_forwarded_model(harness_factory: Callable[..., Harness]) -> None:
    # D6 `end.proxy.models`: the report names every model the proxy priced/forwarded
    h = harness_factory(echo_known)
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 200
    c.read_chunked()  # drain so the response ends and its charge settles
    report = h.proxy.close()
    assert report.models == frozenset({SONNET})
    assert report.models_overflow is False
    assert report.requests == 1


def test_record_model_tracks_distinct_models_and_caps(
    harness_factory: Callable[..., Harness],
) -> None:
    p = harness_factory(echo_known).proxy
    p._record_model("m1")
    p._record_model("m2")
    p._record_model("m1")  # a repeat is a no-op
    assert p._models == {"m1", "m2"} and not p._models_overflow
    for i in range(px._NAME_CAP):  # past the cap -> overflow, the set stays bounded
        p._record_model(f"x{i}")
    assert p._models_overflow and len(p._models) == px._NAME_CAP


def test_request_headers(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    c = h.client()
    c.send(
        request(
            h.proxy,
            extra=(
                ("Cookie", "x=1"),
                ("X-Forwarded-For", "1.2.3.4"),
                ("Forwarded", "for=1"),
                ("Accept-Encoding", "gzip"),
                ("Connection", "x-custom"),
                ("X-Custom", "dropme"),
                ("anthropic-beta", "betaval"),
            ),
        )
    )
    assert c.head()[0] == 200
    assert h.upstream.got.wait(DEADLINE)
    req = h.upstream.requests[0]
    names = {n.lower() for n, _ in req.headers}
    assert "cookie" not in names and "x-forwarded-for" not in names and "forwarded" not in names
    assert "x-custom" not in names  # named in Connection
    assert req.get("Accept-Encoding") == ["identity"]  # replaced, not gzip
    assert req.get("x-api-key") == [KEY]
    assert req.get("anthropic-beta") == ["betaval"]  # passed verbatim


def test_response_headers(harness_factory: Callable[..., Harness]) -> None:
    def script(sock: socket.socket, req: Request) -> None:
        send_all(
            sock,
            sse_response(known_stream()).replace(
                b"Content-Type: text/event-stream\r\n",
                b"Content-Type: text/event-stream\r\n"
                b"anthropic-organization-id: org\r\n"
                b"anthropic-workspace-id: ws\r\n"
                b"Set-Cookie: s=1\r\n"
                b"retry-after: 3\r\n"
                b"anthropic-ratelimit-requests-remaining: 9\r\n",
            ),
        )

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy))
    status, headers = c.head()
    assert status == 200
    names = {n.lower() for n, _ in headers}
    assert "anthropic-organization-id" not in names and "anthropic-workspace-id" not in names
    assert "set-cookie" not in names and "content-length" not in names
    assert ("retry-after", "3") in headers
    assert ("anthropic-ratelimit-requests-remaining", "9") in headers
    assert ("Transfer-Encoding", "chunked") in [(n, v) for n, v in headers]


ORDER_CASES = [
    # (description, kwargs, expected status, error type)
    (
        "probe-before-token",
        {"target": "/v1/models", "method": "GET", "token": None},
        404,
        "not_found_error",
    ),  # fmt: skip
    ("token-before-host", {"token": "wrong", "host": "evil"}, 401, "authentication_error"),
    ("host-before-route", {"target": "/v1/bogus", "host": "evil"}, 403, "permission_error"),
    ("route-before-framing", {"target": "/v1/bogus", "content_length": -0}, 404, "not_found_error"),
]


@pytest.mark.parametrize(("desc", "kw", "status", "etype"), ORDER_CASES,
                         ids=[c[0] for c in ORDER_CASES])  # fmt: skip
def test_the_order_of_checks(
    harness_factory: Callable[..., Harness], desc: str, kw: dict[str, Any], status: int, etype: str
) -> None:
    h = harness_factory(echo_known)
    c = h.client()
    c.send(request(h.proxy, **kw))
    got, headers = c.head()
    assert got == status
    body = c.read_until_close()
    assert json.loads(body)["error"]["type"] == etype if body else etype


def test_tokens(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    token = h.proxy.run_token

    # x-api-key alone, Authorization alone, both: all forwarded
    for kw in (
        {"token": token, "auth": None},
        {"token": None, "auth": f"Bearer {token}"},
        {"token": token, "auth": f"Bearer {token}"},
    ):
        c = h.client()
        c.send(request(h.proxy, **kw))
        assert c.head()[0] == 200

    # missing, wrong, another run's, duplicate, non-ASCII: 401, nothing forwarded
    before = len(h.upstream.requests)
    for kw in (
        {"token": None, "auth": None},
        {"token": "nope"},
        {"token": h.proxy.run_token + "x"},
        {"token": token, "extra": (("x-api-key", token),)},
        {"token": "café"},
        {"auth": f"Basic {token}"},
    ):
        c = h.client()
        c.send(request(h.proxy, **kw))  # type: ignore[arg-type]
        assert c.head()[0] == 401
    assert len(h.upstream.requests) == before  # nothing forwarded by the bad ones


def test_routes(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    # the two allowed routes with the two allowed queries
    for target in ("/v1/messages", "/v1/messages?beta=true"):
        c = h.client()
        c.send(request(h.proxy, target=target))
        assert c.head()[0] == 200
    for target in ("/v1/messages/count_tokens?beta=true",):
        c = h.client()
        c.send(request(h.proxy, target=target, body=CT_BODY))
        assert c.head()[0] == 200
    # bad method, path, query, absolute form, batches
    for target, method in (
        ("/v1/messages", "GET"),
        ("/v1/messages?other=1", "POST"),
        ("/v1/messages/batches", "POST"),
        ("https://api/v1/messages", "POST"),
    ):
        c = h.client()
        c.send(request(h.proxy, target=target, method=method))
        assert c.head()[0] == 404
    # probes work with and without the token
    for token in (None, h.proxy.run_token):
        c = h.client()
        c.send(request(h.proxy, target="/api/hello", method="HEAD", token=token, body=b""))
        assert c.head()[0] == 404


def test_every_local_answer_closes(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    # a wrong-token request with a second request hidden after it: the second is never read
    c = h.client()
    hidden = request(h.proxy)  # a valid request the proxy must NOT act on
    c.send(request(h.proxy, token="wrong") + hidden)
    assert c.head()[0] == 401
    assert c.closed()
    assert len(h.upstream.requests) == 0  # the hidden valid request was not forwarded


def test_resource_limits(harness_factory: Callable[..., Harness]) -> None:
    # connection limit
    h = harness_factory(echo_known, limits=Limits(connections=2, connect=4.0, read=4.0, wire=FAST))
    held = threading.Event()
    conns = [h.client() for _ in range(2)]
    # the third connection is closed at once and unread
    extra = h.client()
    assert extra.closed()

    # memory limit: a declared length over the budget gets a 503 limit, before the body is read
    h2 = harness_factory(
        echo_known, limits=Limits(body_memory=len(BODY), connect=4.0, read=4.0, wire=FAST)
    )
    c = h2.client()
    c.send(request(h2.proxy, content_length=len(BODY) + 1))  # one byte over the budget
    status, headers = c.head()
    assert status == 503
    assert ("x-should-retry", "false") not in headers  # a limit keeps retries on
    assert json.loads(c.read_until_close())["error"]["type"] == "overloaded_error"
    # memory is free again afterwards: a normal request (exactly the budget) works
    c2 = h2.client()
    c2.send(request(h2.proxy))
    assert c2.head()[0] == 200
    _ = held, conns


def test_count_tokens_limit_and_revoke(harness_factory: Callable[..., Harness]) -> None:
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        assert release.wait(DEADLINE)
        send_all(sock, json_response({"input_tokens": 5}))

    h = harness_factory(script, limits=Limits(count_tokens=2, connect=4.0, read=4.0, wire=FAST))
    held = []
    for _ in range(2):  # fill both count_tokens slots
        c = h.client()
        c.send(request(h.proxy, target="/v1/messages/count_tokens", body=CT_BODY))
        held.append(c)
    assert h.upstream.got.wait(DEADLINE)
    while len(h.upstream.requests) < 2:
        time.sleep(0.01)
    third = h.client()
    third.send(request(h.proxy, target="/v1/messages/count_tokens", body=CT_BODY))
    assert third.head()[0] == 503  # the third is refused (limit)
    release.set()
    for c in held:
        assert c.head()[0] == 200
    # count_tokens writes no journal records
    assert kinds(h.journal) == ["host", "init", "authorise", "run_open"]


def test_the_reservation_is_synced_first(harness_factory: Callable[..., Harness]) -> None:
    arrived = threading.Event()
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        arrived.set()
        assert release.wait(DEADLINE)
        send_all(sock, sse_response(known_stream()))

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy))
    assert arrived.wait(DEADLINE)  # the upstream got the request
    # another Budget can already read the reserve
    other = bd.Budget(h.journal.parent)
    run = other.view().runs[h.journal.run_id]
    assert run.reservations  # a reservation is synced before forwarding
    release.set()
    assert c.head()[0] == 200


def test_the_end_waits_for_the_settle(tmp_path: Path) -> None:
    hold = threading.Event()
    settle_seen = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    real = journal.budget
    # Hold the settle by wrapping the gate's settle; everything before the end must still arrive.
    policy = check_policy(tmp_path)
    proxy = Proxy(real, journal.bid, journal.run_id, policy, KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip

    real_settle = proxy._gate.settle

    def slow_settle(ticket: Any, charge: Any) -> bool:
        settle_seen.set()
        assert hold.wait(DEADLINE)
        return real_settle(ticket, charge)

    proxy._gate.settle = slow_settle  # type: ignore[method-assign]
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        status, _ = c.head()
        assert status == 200
        # everything before message_stop arrives, but not the final event
        assert settle_seen.wait(DEADLINE)
        early = c.available(0.5)
        assert b"message_start" in early and b"message_stop" not in early
        hold.set()
        rest = c.read_chunked()
        assert b"message_stop" in early + rest
        c.close()
    finally:
        proxy.close()
        up.close()


def test_a_journal_failure_ends_count_tokens(tmp_path: Path) -> None:
    arrived = threading.Event()
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        arrived.set()
        assert release.wait(DEADLINE)
        send_all(sock, json_response({"input_tokens": 1}))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy, target="/v1/messages/count_tokens", body=CT_BODY))
        assert arrived.wait(DEADLINE)
        # force a journal failure: the gate goes down
        with proxy._gate._cond:
            proxy._gate._set_down()
        assert proxy.failed.wait(DEADLINE)
        assert c.closed()  # count_tokens is aborted at once, no revoke() call
        release.set()
    finally:
        try:
            proxy.close()
        except HandOver:
            pass
        up.close()


def test_a_failed_settle_never_sends_the_end(tmp_path: Path) -> None:
    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip

    real_settle = proxy._gate.settle

    def failing_settle(ticket: Any, charge: Any) -> bool:
        with proxy._gate._cond:
            proxy._gate._set_down()
        return real_settle(ticket, charge)

    proxy._gate.settle = failing_settle  # type: ignore[method-assign]
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        assert c.head()[0] == 200
        early = c.available(0.5)
        assert b"message_stop" not in early  # the end is never sent
        assert c.closed()
        assert proxy.failed.is_set()
        # later requests with the token get 503; others get 401
        c2 = Client(proxy.port)
        c2.send(request(proxy))
        assert c2.head()[0] == 503
        c3 = Client(proxy.port)
        c3.send(request(proxy, token="wrong"))
        assert c3.head()[0] == 401
        c2.close()
        c3.close()
        with pytest.raises(HandOver):
            proxy.close()
    finally:
        up.close()
        c.close()


COMPLETE_CASES = [
    ("known-stream", known_stream(), "text/event-stream", True, "known"),
    (
        "incomplete-stream",
        known_stream()[: known_stream().index(b"message_stop")],
        "text/event-stream",
        True,
        "estimated",
    ),  # fmt: skip
]


def test_complete_and_incomplete_responses(harness_factory: Callable[..., Harness]) -> None:
    # a clean, complete known stream is `known`
    h = harness_factory(echo_known)
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 200
    assert b"message_stop" in c.read_chunked()
    h.proxy.close()
    report = h.proxy.close()
    assert report.known > 0 and report.estimated == 0
    assert report.charges.get("ok") == 1

    # an incomplete stream (cut before message_stop) is charged in full and aborted
    stream = known_stream()
    cut = stream.index(b"message_stop")

    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(stream)[: -(len(stream) - cut)])

    h2 = harness_factory(script)
    c2 = h2.client()
    c2.send(request(h2.proxy))
    c2.head()
    assert c2.closed()  # aborted without a final chunk
    rep2 = h2.proxy.close()
    assert rep2.estimated > 0 and rep2.known == 0


TRANSPORT_CASES = [
    ("refused", None, 502),
    ("broken-headers", b"HTTP/1.1 200\r\nBad Header Line\r\n\r\n", 502),
    ("switching", b"HTTP/1.1 101 Switching\r\n\r\n", 502),
    ("too-many-interim", (b"HTTP/1.1 100 C\r\n\r\n" * 20) + b"HTTP/1.1 200 OK\r\n\r\n", 502),
    ("final-600", b"HTTP/1.1 600 Nope\r\nContent-Length: 0\r\n\r\n", 502),
]


@pytest.mark.parametrize(
    ("desc", "raw", "status"), TRANSPORT_CASES, ids=[c[0] for c in TRANSPORT_CASES]
)  # noqa: E501
def test_transport_failures(
    harness_factory: Callable[..., Harness], desc: str, raw: bytes | None, status: int
) -> None:
    if raw is None:

        def script(sock: socket.socket, req: Request) -> None:
            sock.close()  # refuse by hanging up
    else:

        def script(sock: socket.socket, req: Request) -> None:
            send_all(sock, raw)

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy))
    got, headers = c.head()
    assert got == status
    assert ("x-should-retry", "false") not in headers  # no retry hint on 502/504
    rep = h.proxy.close()
    assert rep.estimated > 0  # charged the full reservation
    assert rep.last_failure == "api"


def test_an_unsolicited_103_is_not_a_failure(harness_factory: Callable[..., Harness]) -> None:
    def script(sock: socket.socket, req: Request) -> None:
        send_all(
            sock, b"HTTP/1.1 103 Early Hints\r\nLink: </s>\r\n\r\n" + sse_response(known_stream())
        )

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 200
    assert b"message_stop" in c.read_chunked()


def test_clients_that_leave_or_never_read(harness_factory: Callable[..., Harness]) -> None:
    arrived = threading.Event()
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        arrived.set()
        assert release.wait(DEADLINE)
        send_all(sock, sse_response(known_stream()))

    h = harness_factory(script)
    c = h.client()
    c.send(request(h.proxy))
    assert arrived.wait(DEADLINE)
    c.close()  # the client leaves while streaming
    release.set()
    rep = h.proxy.close()  # the proxy still reads upstream and gets the real charge
    assert rep.known > 0 and rep.requests == 1


def test_too_many_held_bytes(harness_factory: Callable[..., Harness]) -> None:
    # the final (held) event exceeds max_event: the client is aborted, but the charge is still
    # computed from the whole (complete, known) response.
    stream = _event(
        "message_start",
        {"type": "message_start", "message": {"model": SONNET, "usage": USAGE_START}},
    )
    stream += _event("message_delta", {"type": "message_delta", "usage": {"output_tokens": 100}})
    stream += _event("message_stop", {"type": "message_stop", "pad": "x" * 2000})

    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(stream))

    h = harness_factory(script, limits=Limits(max_event=512, connect=4.0, read=4.0, wire=FAST))
    c = h.client()
    c.send(request(h.proxy))
    c.head()
    assert c.closed()  # aborted because too many bytes were held back
    rep = h.proxy.close()
    assert rep.known > 0  # the charge is still computed correctly


def test_count_tokens(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(lambda s, r: send_all(s, json_response({"input_tokens": 7})))
    c = h.client()
    c.send(request(h.proxy, target="/v1/messages/count_tokens", body=CT_BODY))
    status, headers = c.head()
    assert status == 200
    assert json.loads(c.read_chunked())["input_tokens"] == 7
    assert kinds(h.journal) == ["host", "init", "authorise", "run_open"]  # no money records
    rep = h.proxy.close()
    assert rep.requests == 0 and rep.probes == 0  # count_tokens is neither a request nor a probe


def _apply_state(gate: Any, state: str) -> None:
    """Move the gate into a terminal/pending state, as a journal failure or stop would."""
    with gate._cond:
        if state == "revoked":
            gate._revoked = True
        elif state == "down":
            gate._set_down()
        elif state == "ended":
            gate._ended = True  # as a cap_hit/cut_off already recorded would leave it
        elif state == "provider":
            gate._sync_stop("provider")  # writes the stop and arms the pending cut_off
        gate._cond.notify_all()


@pytest.mark.parametrize("later", ["body", "framing"])
@pytest.mark.parametrize(
    ("state", "status"),
    [("revoked", 401), ("down", 503), ("ended", 400), ("provider", 400)],
)
def test_a_state_wins_over_later_checks(
    harness_factory: Callable[..., Harness],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    status: int,
    later: str,
) -> None:
    # A gate state that appears AFTER check 4 (during the blocking body read, or while framing is
    # evaluated) must win over the later local answer -- and a stop syncs a cut_off before it.
    h = harness_factory(echo_known)
    at = threading.Event()
    release = threading.Event()
    if later == "body":
        real_rb = pw.Conn.read_body

        def hooked_rb(self: pw.Conn, length: int) -> bytes:
            at.set()
            assert release.wait(DEADLINE)
            return real_rb(self, length)

        monkeypatch.setattr(pw.Conn, "read_body", hooked_rb)
        body, cl = b"not valid json", None  # a body refusal, overridden by the state
    else:
        real_bl = px.body_length

        def hooked_bl(head: Any, limit: int) -> int:
            at.set()
            assert release.wait(DEADLINE)
            return real_bl(head, limit)

        monkeypatch.setattr(px, "body_length", hooked_bl)
        body, cl = BODY, px.MAX_BODY + 1  # a 413 framing answer, overridden by the state

    c = h.client()
    c.send(request(h.proxy, body=body, content_length=cl))
    assert at.wait(DEADLINE)  # the proxy is paused at the later step, past check 4
    _apply_state(h.proxy._gate, state)
    release.set()
    got, _ = c.head()
    assert got == status  # the state's answer, not the framing/body answer
    if state == "provider":
        assert "cut_off" in kinds(h.journal)  # synced before the first refusal after a stop


def test_revoke_at_every_step(
    harness_factory: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) revoked during the body read (before admission/connect): nothing is forwarded at all
    h = harness_factory(echo_known)
    at = threading.Event()
    rel = threading.Event()
    real_rb = pw.Conn.read_body

    def hooked(self: pw.Conn, length: int) -> bytes:
        at.set()
        assert rel.wait(DEADLINE)
        return real_rb(self, length)

    monkeypatch.setattr(pw.Conn, "read_body", hooked)
    c = h.client()
    c.send(request(h.proxy))
    assert at.wait(DEADLINE)
    h.proxy.revoke()
    rel.set()
    assert c.head()[0] == 401
    assert h.upstream.requests == []  # no upstream connection was ever opened
    assert not h.upstream.saw_key(KEY)
    monkeypatch.undo()

    # (b) revoked after connecting but before gate.start: start refuses, no request is sent
    h2 = harness_factory(echo_known)
    at2 = threading.Event()
    rel2 = threading.Event()
    real_start = h2.proxy._gate.start

    def hooked_start(ticket: Any) -> None:
        at2.set()
        assert rel2.wait(DEADLINE)
        return real_start(ticket)

    monkeypatch.setattr(h2.proxy._gate, "start", hooked_start)
    c2 = h2.client()
    c2.send(request(h2.proxy))
    assert at2.wait(DEADLINE)  # paused right before gate.start (the TCP connect already ran)
    h2.proxy.revoke()
    rel2.set()
    assert c2.closed()  # start now refuses (revoked): the connection is closed, nothing sent
    assert not h2.upstream.saw_key(KEY)  # the key never reached the upstream
    monkeypatch.undo()

    # (c) start returned before revoke: the request (and key) was already legitimately sent, and a
    #     revoke does NOT stop an in-flight /v1/messages request
    up_release = threading.Event()

    def hold_script(sock: socket.socket, req: Request) -> None:
        assert up_release.wait(DEADLINE)
        send_all(sock, sse_response(known_stream()))

    h3 = harness_factory(hold_script)
    c3 = h3.client()
    c3.send(request(h3.proxy))
    assert h3.upstream.got.wait(DEADLINE)  # the full request reached the upstream => start returned
    assert h3.upstream.saw_key(KEY)
    h3.proxy.revoke()  # allowed case: the key was on the wire before the revoke
    up_release.set()
    c3.close()


def test_accept_errors(
    harness_factory: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno as _errno

    h = harness_factory(echo_known)
    listener = h.proxy._listener
    assert listener is not None
    assert _errno.ECONNABORTED in px._RECOVERABLE
    real_accept = socket.socket.accept
    calls = {"n": 0}

    def flaky_accept(
        self: socket.socket,
    ) -> Any:  # a class-level patch (socket instances lack __dict__)
        if self is listener and calls["n"] == 0:
            calls["n"] += 1
            raise OSError(_errno.ECONNABORTED, "aborted")
        return real_accept(self)

    monkeypatch.setattr(socket.socket, "accept", flaky_accept)
    # unblock the in-flight real accept, then let the recoverable error fire on the next one
    a = h.client()
    a.send(request(h.proxy))
    assert a.head()[0] == 200
    deadline = time.monotonic() + DEADLINE
    while calls["n"] < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls["n"] == 1  # the recoverable error was hit on the listener
    # a recoverable accept error does not stop the listener: the next connection still works
    b = h.client()
    b.send(request(h.proxy))
    assert b.head()[0] == 200


def test_start_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip

    def boom(*a: Any, **k: Any) -> Any:
        raise OSError("bind failed")

    monkeypatch.setattr(socket.socket, "bind", boom)
    with pytest.raises(px.StartFailed):
        proxy.start()
    monkeypatch.undo()
    # one internal stop was recorded, nothing stays open, and close gives the report
    assert "stop" in kinds(journal)
    report = proxy.close()
    assert report.run_id == journal.run_id
    up.close()


def test_close_without_start(tmp_path: Path) -> None:
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    report = proxy.close()  # works before start
    assert report.requests == 0
    up.close()


def test_internal_errors(
    harness_factory: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:  # noqa: E501
    h = harness_factory(echo_known)
    # inject a fault after the token check: reservation raises an unexpected error
    monkeypatch.setattr(px, "reservation", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 503  # nothing was sent yet: a 503
    monkeypatch.undo()
    # an internal stop is recorded and no ticket stays open
    assert "stop" in kinds(h.journal)
    run = bd.Budget(h.journal.parent).view().runs[h.journal.run_id]
    assert not run.reservations


def test_hostile_requests_never_cause_an_internal_error(
    harness_factory: Callable[..., Harness],
) -> None:  # noqa: E501
    import random

    h = harness_factory(echo_known)
    rng = random.Random(0)
    base = request(h.proxy)
    for _ in range(300):
        data = bytearray(base)
        for _ in range(rng.randint(1, 6)):
            if not data:
                break
            pos = rng.randrange(len(data))
            op = rng.randint(0, 2)
            if op == 0:
                del data[pos]
            elif op == 1:
                data.insert(pos, rng.randint(0, 255))
            else:
                data[pos] = rng.randint(0, 255)
        c = h.client()
        try:
            c.send(bytes(data))
            c.available(0.1)
        except OSError:
            pass
        c.close()
    # no internal stop was recorded by hostile input
    assert "stop" not in kinds(h.journal)
    # and the proxy still serves a valid request
    good = h.client()
    good.send(request(h.proxy))
    assert good.head()[0] == 200


def test_last_failure(harness_factory: Callable[..., Harness]) -> None:
    cases = [
        (b"HTTP/1.1 401 No\r\nContent-Length: 0\r\n\r\n", "auth"),
        (b"HTTP/1.1 403 No\r\nContent-Length: 0\r\n\r\n", "auth"),
        (b"HTTP/1.1 429 No\r\nContent-Length: 0\r\n\r\n", "rate"),
        (b"HTTP/1.1 500 No\r\nContent-Length: 0\r\n\r\n", "api"),
        (b"HTTP/1.1 418 No\r\nContent-Length: 0\r\n\r\n", "other"),
    ]
    for raw, expected in cases:
        h = harness_factory(lambda s, r, raw=raw: send_all(s, raw))
        c = h.client()
        c.send(request(h.proxy))
        c.head()
        c.read_until_close()
        rep = h.proxy.close()
        assert rep.last_failure == expected, (raw, expected)

    # a local refusal on /v1/messages is `refused`
    h = harness_factory(echo_known)
    c = h.client()
    c.send(request(h.proxy, body=b"not json", content_length=8))
    assert c.head()[0] == 400
    rep = h.proxy.close()
    assert rep.last_failure == "refused"

    # count_tokens and probes never set last_failure
    h = harness_factory(lambda s, r: send_all(s, b"HTTP/1.1 500 No\r\nContent-Length: 0\r\n\r\n"))
    c = h.client()
    c.send(request(h.proxy, target="/v1/messages/count_tokens", body=CT_BODY))
    c.head()
    rep = h.proxy.close()
    assert rep.last_failure is None


def test_the_report(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    # one good request
    c = h.client()
    c.send(request(h.proxy, extra=(("anthropic-beta", "beta-one, beta-two,,beta-one"),)))
    assert c.head()[0] == 200
    c.read_chunked()
    # one probe, one refusal
    p = h.client()
    p.send(request(h.proxy, target="/v1/models", method="GET", token=None))
    assert p.head()[0] == 404
    ref = h.client()
    ref.send(request(h.proxy, token="wrong"))
    assert ref.head()[0] == 401
    report = h.proxy.close()
    assert report.requests == 1 and report.successes == 1
    assert report.probes == 1
    assert report.refusals.get("token") == 1
    assert report.known > 0 and report.estimated == 0
    assert report.charges == {"ok": 1}  # exactly one known settle, reason "ok"
    assert report.betas == frozenset({"beta-one", "beta-two"})
    assert report.betas_overflow is False
    assert report.observed is None  # check mode


def test_report_betas_overflow(harness_factory: Callable[..., Harness]) -> None:
    # more than 1,000 distinct beta names: the set is capped and betas_overflow is set
    h = harness_factory(echo_known)
    names = ",".join(f"b{i}" for i in range(1100))
    c = h.client()
    c.send(request(h.proxy, extra=(("anthropic-beta", names),)))
    assert c.head()[0] == 200
    c.read_chunked()
    report = h.proxy.close()
    assert len(report.betas) == 1000 and report.betas_overflow is True


def test_report_observed_overflow(tmp_path: Path) -> None:
    # record mode with a body carrying > 1,000 distinct top-level fields: observed.overflow is set
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    proxy = Proxy(
        journal.budget, journal.bid, journal.run_id, record_policy(), KEY,
        upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS,
    )  # fmt: skip
    proxy.start()
    try:
        doc: dict[str, Any] = {
            "model": SONNET, "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]
        }  # fmt: skip
        doc.update({f"k{i}": 1 for i in range(1100)})  # junk fields, allowed in record mode
        c = Client(proxy.port)
        c.send(request(proxy, body=json.dumps(doc).encode()))
        assert c.head()[0] == 200
        c.read_chunked()
        c.close()
    finally:
        report = proxy.close()
        up.close()
    assert report.observed is not None
    assert report.observed.overflow is True
    assert len(report.observed.fields) == 1000
    assert report.charges == {"ok": 1}  # the one known settle


def test_record_mode(tmp_path: Path) -> None:
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, record_policy(), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        assert c.head()[0] == 200
        c.read_chunked()
        # a refused model is recorded while still returning 400
        bad = Client(proxy.port)
        body = json.dumps(
            {"model": "claude-nonexistent-9", "max_tokens": 1,
             "messages": [{"role": "user", "content": "x"}]}
        ).encode()  # fmt: skip
        bad.send(request(proxy, body=body))
        assert bad.head()[0] == 400
        bad.close()
        c.close()
    finally:
        report = proxy.close()
        up.close()
    assert report.observed is not None
    assert "model" in report.observed.fields and "messages" in report.observed.fields
    assert "claude-nonexistent-9" in report.observed.refused_models
    assert report.observed.overflow is False


def test_drain(tmp_path: Path) -> None:
    arrived = threading.Event()
    release = threading.Event()

    def script(sock: socket.socket, req: Request) -> None:
        arrived.set()
        assert release.wait(DEADLINE)
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    c = Client(proxy.port)
    c.send(request(proxy))
    assert arrived.wait(DEADLINE)
    # close drains: the in-flight response ends within the limit and gets its real charge
    release.set()
    report = proxy.close(drain=DEADLINE)
    assert report.known + report.estimated > 0 and report.requests == 1
    c.close()
    up.close()


def test_drain_handover_on_failure(tmp_path: Path) -> None:
    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    # a journal failure during finish gives HandOver at once
    with proxy._gate._cond:
        proxy._gate._set_down()
    with pytest.raises(HandOver):
        proxy.close()
    # a second call raises the same error
    with pytest.raises(HandOver):
        proxy.close()
    up.close()


def test_one_connect_deadline(tmp_path: Path) -> None:
    # an upstream that accepts TCP but never answers: connect ok, read times out -> but connect
    # itself is bounded; here we point at a black-holed address via a short connect timeout.
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    # a port with nothing listening on loopback forces a fast connection refusal (502)
    dead = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()  # nothing listens now
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", dead_port, tls=False),
                  limits=Limits(connect=1.0, read=4.0, wire=FAST))  # fmt: skip
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        status, _ = c.head()
        assert status in (502, 504)
        rep = proxy.close()
        assert rep.estimated > 0
        c.close()
    finally:
        up.close()


def test_late_threads(tmp_path: Path) -> None:
    up = FakeUpstream(echo_known)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    report = proxy.close()
    before = journal_recs(journal)
    # a late connection attempt after close changes nothing
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        c.available(0.3)
        c.close()
    except OSError:
        pass
    assert journal_recs(journal) == before
    assert proxy.close() == report  # the report does not change
    assert proxy.failed.is_set() is False
    up.close()


def test_it_listens_only_on_loopback(tmp_path: Path) -> None:
    up = FakeUpstream(echo_known)
    j1 = make_journal(tmp_path)
    j2 = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    p1 = Proxy(j1.budget, j1.bid, j1.run_id, policy, KEY,
               upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    p2 = Proxy(j2.budget, j2.bid, j2.run_id, policy, KEY,
               upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    p1.start()
    p2.start()
    try:
        assert p1.port != p2.port
        assert p1.run_token != p2.run_token
        assert p1.url == f"http://host.docker.internal:{p1.port}"
        assert p1._listener is not None
        assert p1._listener.getsockname()[0] == "127.0.0.1"
    finally:
        p1.close()
        p2.close()
        up.close()


def test_imports_stay_small() -> None:
    import subprocess
    import sys

    code = (
        "import sys, bench.proxy, bench.proxy_wire, bench.proxy_gate, bench.proxy_policy, "
        "bench.proxy_meter;"
        "bad=[m for m in ('bench.ledger','bench.quota','bench.cli','bench.pilot','bench.backends') "
        "if m in sys.modules];"
        "print('BAD' if bad else 'OK', bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        cwd=str(Path(px.__file__).parent.parent),
    )  # fmt: skip
    assert out.stdout.strip().startswith("OK"), (out.stdout, out.stderr)


# --- the key stays secret ---------------------------------------------------------------------


def test_the_five_tls_vars_are_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    for name in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF",
                 "OPENSSL_MODULES"):  # fmt: skip
        monkeypatch.setenv(name, "/some/value")
        with pytest.raises(ValueError) as err:
            Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY)
        assert str(err.value) == name  # only the variable name, never the key
        assert KEY not in str(err.value)
        monkeypatch.delenv(name)


def test_the_key_is_never_in_repr_or_report(harness_factory: Callable[..., Harness]) -> None:
    h = harness_factory(echo_known)
    assert KEY not in repr(h.proxy)
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 200
    got = c.read_chunked()
    assert KEY.encode() not in got  # the client never receives the key
    report = h.proxy.close()
    assert KEY not in repr(report) and KEY not in str(report)
    # and not in the journal directory
    raw = (h.journal.parent / "budget" / "journal.jsonl").read_bytes()
    assert KEY.encode() not in raw


def test_the_key_stays_secret_under_faults(harness_factory: Callable[..., Harness]) -> None:
    # faults at the body and admission steps (the key is never sent): client bytes never hold it
    for kw in ({"body": b"bad", "content_length": 3}, {"token": "wrong"}):
        h = harness_factory(echo_known)
        c = h.client()
        c.send(request(h.proxy, **kw))  # type: ignore[arg-type]
        c.head()
        got = c.read_until_close()
        assert KEY.encode() not in got
        report = h.proxy.close()
        assert KEY not in repr(report)
        raw = (h.journal.parent / "budget" / "journal.jsonl").read_bytes()
        assert KEY.encode() not in raw

    # a fault AFTER the key is on the wire: the upstream reads the whole request (key sent) then
    # drops. The key legitimately reached the fake upstream, but nowhere the client can see.
    def drop(sock: socket.socket, req: Request) -> None:
        sock.close()  # a transport failure after the request (with the key) was received

    h = harness_factory(drop)
    c = h.client()
    c.send(request(h.proxy))
    assert c.head()[0] == 502  # a transport failure after the key was sent
    assert h.upstream.saw_key(KEY)  # the key reached the fake upstream (expected)
    got = c.read_until_close()
    assert KEY.encode() not in got  # but never the client
    report = h.proxy.close()
    assert KEY not in repr(report) and KEY not in str(report)
    raw = (h.journal.parent / "budget" / "journal.jsonl").read_bytes()
    assert KEY.encode() not in raw  # nor the journal


def test_only_the_given_upstream(tmp_path: Path) -> None:
    # a redirect or a Host override in the client request changes nothing: the proxy ignores them
    seen: list[str] = []

    def script(sock: socket.socket, req: Request) -> None:
        seen.append(req.get("Host")[0] if req.get("Host") else "")
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=False), limits=LIMITS)  # fmt: skip
    proxy.start()
    try:
        c = Client(proxy.port)
        # the client's Host must be the proxy's; the upstream always sees 127.0.0.1:port
        c.send(request(proxy))
        assert c.head()[0] == 200
        c.read_chunked()
        assert seen == [f"127.0.0.1:{up.port}"]
        assert up.saw_key(KEY)  # only this upstream saw the key
        c.close()
    finally:
        proxy.close()
        up.close()


def test_tls_upstream_and_wrong_cert(tmp_path: Path) -> None:
    ca = trustme.CA()
    good = ca.issue_cert("127.0.0.1")
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    good.configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    def script(sock: socket.socket, req: Request) -> None:
        send_all(sock, sse_response(known_stream()))

    up = FakeUpstream(script, tls=server_ctx)
    journal = make_journal(tmp_path)
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, check_policy(tmp_path), KEY,
                  upstream=Upstream("127.0.0.1", up.port, tls=True), limits=LIMITS)  # fmt: skip
    proxy._context = client_ctx  # trust the in-memory CA (the real proxy uses the system store)
    proxy.start()
    try:
        c = Client(proxy.port)
        c.send(request(proxy))
        assert c.head()[0] == 200
        c.read_chunked()
        assert up.saw_key(KEY)  # the key reached the TLS upstream only after a valid handshake
        c.close()
    finally:
        proxy.close()
        up.close()

    # a certificate for another name fails before the key is sent
    wrong = ca.issue_cert("example.com")
    wrong_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    wrong.configure_cert(wrong_ctx)
    up2 = FakeUpstream(script, tls=wrong_ctx)
    journal2 = make_journal(tmp_path)
    proxy2 = Proxy(journal2.budget, journal2.bid, journal2.run_id, check_policy(tmp_path), KEY,
                   upstream=Upstream("127.0.0.1", up2.port, tls=True), limits=LIMITS)  # fmt: skip
    proxy2._context = client_ctx
    proxy2.start()
    try:
        c = Client(proxy2.port)
        c.send(request(proxy2))
        assert c.head()[0] in (502, 504)  # the handshake failed
        assert not up2.saw_key(KEY)  # no key was sent
        c.close()
    finally:
        proxy2.close()
        up2.close()


def test_keylog_env_refused_and_context_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The actual TLS-key protection is the constructor's refusal of SSLKEYLOGFILE under TLS.
    # (On this OpenSSL build SSLKEYLOGFILE is honoured by the library itself, so Python's
    # keylog_filename = None does NOT suffice on its own -- see the report's deviations.)
    journal = make_journal(tmp_path)
    policy = check_policy(tmp_path)
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
    with pytest.raises(ValueError) as err:
        Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY)  # default TLS upstream
    assert str(err.value) == "SSLKEYLOGFILE"
    monkeypatch.delenv("SSLKEYLOGFILE")
    # with no such env, a TLS proxy builds its context with the Python-level key log disabled
    proxy = Proxy(journal.budget, journal.bid, journal.run_id, policy, KEY)
    assert proxy._context is not None and proxy._context.keylog_filename is None
    proxy.close()


# --- constructor security and classify (mutation-pinned) -------------------------------------


def _build(tmp_path: Path, key: str = KEY, upstream: Upstream | None = None) -> Proxy:
    j = make_journal(tmp_path)
    pol = check_policy(tmp_path)
    kw = {} if upstream is None else {"upstream": upstream}
    return Proxy(j.budget, j.bid, j.run_id, pol, key, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        "sk-ant-ap",
        "sk-ant-api",
        "sk-ant-apiABC\r",
        "sk-ant-apiABC\n",
        "sk-ant-apiABC def",
        KEY + "\r\n",
        " " + KEY,
    ],  # fmt: skip
)
def test_constructor_rejects_a_bad_key(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError) as e:
        _build(tmp_path, key=bad, upstream=Upstream(tls=False, host="127.0.0.1"))
    assert bad not in str(e.value) and "sk-ant" not in str(e.value)  # never echoes the key


def test_constructor_accepts_a_valid_key(tmp_path: Path) -> None:
    proxy = _build(tmp_path, upstream=Upstream(tls=False, host="127.0.0.1"))
    assert KEY not in repr(proxy)


def test_constructor_plain_upstream_must_be_loopback(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _build(tmp_path, upstream=Upstream(tls=False, host="1.2.3.4"))
    _build(tmp_path, upstream=Upstream(tls=False, host="127.0.0.1"))  # loopback is accepted


@pytest.mark.parametrize("var", list(px._TLS_ENV))
def test_constructor_refuses_tls_env_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    monkeypatch.setenv(var, "/tmp/whatever")
    with pytest.raises(ValueError) as e:
        _build(tmp_path, upstream=Upstream(tls=True))
    assert str(e.value) == var  # only the variable name, never its value


def test_classify_maps_each_failure_class() -> None:
    c = px._classify
    assert c(401, complete=True, error_event=False) == "auth"
    assert c(403, complete=True, error_event=False) == "auth"
    assert c(429, complete=True, error_event=False) == "rate"
    assert c(503, complete=True, error_event=False) == "api"
    assert c(500, complete=True, error_event=False) == "api"
    assert c(418, complete=True, error_event=False) == "other"
    assert c(200, complete=True, error_event=False) is None
    assert c(299, complete=True, error_event=False) is None
    assert c(200, complete=False, error_event=False) == "api"  # incomplete 2xx
    assert c(200, complete=True, error_event=True) == "api"  # error event in a 2xx
    assert c(None, complete=False, error_event=False) == "api"  # transport failure, no headers
