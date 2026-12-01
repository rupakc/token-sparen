"""Task 1 of the E4 proxy server: the strict HTTP/1.1 wire reader (``bench/proxy_wire.py``).

Socket pairs and loopback listeners only. TLS tests mint an in-memory CA with ``trustme``.
Every wait is on an event or a short per-test deadline, never a fixed sleep.
"""

from __future__ import annotations

import random
import socket
import ssl
import threading
import time
from collections.abc import Callable

import pytest
import trustme

from bench import proxy_wire as pw
from bench.proxy_wire import (
    MAX_HEAD,
    MAX_INTERIM,
    Conn,
    Gone,
    Head,
    ResponseBody,
    ResponseHead,
    Timeouts,
    WireError,
    body_length,
)

# Generous limits for the parsing tests; the timing tests pass their own short ones.
CALM = Timeouts(head=5.0, idle=5.0, body=5.0, write=5.0)
TICK = Timeouts(head=0.4, idle=0.4, body=0.4, write=0.4)
DEADLINE = 10.0  # per-test wall-clock ceiling for any blocking helper


# --- helpers ----------------------------------------------------------------------------------


def _pair(timeouts: Timeouts = CALM) -> tuple[Conn, socket.socket]:
    """A connected pair: a ``Conn`` on one end, the raw peer socket on the other."""
    a, b = socket.socketpair()
    return Conn(a, timeouts), b


def _small_buffers(sock: socket.socket) -> None:
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        with _ignore():
            sock.setsockopt(socket.SOL_SOCKET, opt, 2048)


class _ignore:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


def _reset(sock: socket.socket) -> None:
    """Close ``sock`` with a RST rather than a clean FIN."""
    import struct

    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()


def _run(target: Callable[[], object]) -> list[object]:
    out: list[object] = []

    def wrap() -> None:
        try:
            out.append(target())
        except Exception as exc:  # surface it to the caller as a value
            out.append(exc)

    t = threading.Thread(target=wrap)
    t.start()
    t.join(DEADLINE)
    assert not t.is_alive(), "helper thread did not finish within the deadline"
    return out


def _send_quiet(sock: socket.socket, data: bytes) -> None:
    with _ignore():
        sock.sendall(data)


@pytest.fixture(scope="module")
def tls() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    ca = trustme.CA()
    leaf = ca.issue_cert("127.0.0.1")
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    leaf.configure_cert(server)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client)
    return client, server


def _tls_pair(
    tls: tuple[ssl.SSLContext, ssl.SSLContext], timeouts: Timeouts = CALM
) -> tuple[Conn, ssl.SSLSocket]:
    cctx, sctx = tls
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    host, port = lsock.getsockname()
    box: dict[str, ssl.SSLSocket] = {}

    def serve() -> None:
        raw, _ = lsock.accept()
        box["server"] = sctx.wrap_socket(raw, server_side=True)

    t = threading.Thread(target=serve)
    t.start()
    raw = socket.create_connection((host, port))
    client = cctx.wrap_socket(raw, server_hostname="127.0.0.1")
    t.join(DEADLINE)
    lsock.close()
    assert "server" in box
    return Conn(client, timeouts), box["server"]


# --- heads ------------------------------------------------------------------------------------


def test_a_normal_head() -> None:
    conn, peer = _pair()
    raw = (
        b"POST /path?q=1 HTTP/1.1\r\n"
        b"Host: example\r\n"
        b"X-Order: first\r\n"
        b"x-order: second\r\n"
        b"Spaces:   trimmed \t\r\n"
        b"Empty:\r\n"
        b"Latin: caf\xe9\r\n"
        b"\r\n"
    )
    peer.sendall(raw)
    head = conn.read_head()
    assert head is not None
    assert head.method == "POST" and head.target == "/path?q=1"
    assert head.headers == (
        ("Host", "example"),
        ("X-Order", "first"),
        ("x-order", "second"),
        ("Spaces", "trimmed"),
        ("Empty", ""),
        ("Latin", "caf\xe9"),
    )
    assert head.values("x-ORDER") == ["first", "second"]
    assert head.values("empty") == [""]
    assert head.values("absent") == []


def _valid_request() -> bytes:
    return b"GET /x HTTP/1.1\r\nHost: h\r\nAccept: */*\r\nContent-Length: 0\r\n\r\n"


@pytest.mark.parametrize(
    "bad",
    [
        b"GET /x HTTP/1.1\rHost: h\r\n\r\n",  # lone CR
        b"GET /x HTTP/1.1\nHost: h\r\n\r\n",  # lone LF
        b"GET /x HTTP/1.1\r\n Host: h\r\n\r\n",  # line starts with a space
        b"GET /x HTTP/1.1\r\n\tHost: h\r\n\r\n",  # line starts with a tab
        b"GET /x HTTP/1.1\r\nHost : h\r\n\r\n",  # space before the colon
        b"\r\nGET /x HTTP/1.1\r\nHost: h\r\n\r\n",  # empty line before the request line
        b"GET /x HTTP/1.0\r\nHost: h\r\n\r\n",  # not HTTP/1.1
        b"GET  /x HTTP/1.1\r\nHost: h\r\n\r\n",  # two spaces in the request line
        b"GET /a b HTTP/1.1\r\nHost: h\r\n\r\n",  # a space in the target
        b"GET /x HTTP/1.1\r\nHost\r\n\r\n",  # a header with no colon
        b"GET /x HTTP/1.1\r\nX: a\x00b\r\n\r\n",  # a control byte in a value
        b"GE\tT /x HTTP/1.1\r\nHost: h\r\n\r\n",  # a non-token byte in the method
    ],
    ids=[
        "lone-cr",
        "lone-lf",
        "fold-space",
        "fold-tab",
        "space-before-colon",
        "empty-first-line",
        "wrong-version",
        "double-space",
        "space-in-target",
        "no-colon",
        "control-in-value",
        "bad-method",
    ],
)
def test_malformed_heads(bad: bytes) -> None:
    conn, peer = _pair()
    peer.sendall(bad)
    peer.close()
    with pytest.raises(WireError) as err:
        conn.read_head()
    assert err.value.status == 400
    assert str(err.value) == "400"
    assert bad not in str(err.value).encode()


def test_a_corrected_malformed_head_is_read() -> None:
    conn, peer = _pair()
    peer.sendall(b"GET /x HTTP/1.1\r\nHost: h\r\n\r\n")
    head = conn.read_head()
    assert head is not None and head.target == "/x"


def test_every_cut_gives_the_same_head() -> None:
    raw = b"PUT /r HTTP/1.1\r\nHost: h\r\nContent-Length: 4\r\n\r\nBODY"
    whole = _run_read_head_body(raw, chunks=[raw])[0]
    # byte by byte
    byte_wise = _run_read_head_body(raw, chunks=[raw[i : i + 1] for i in range(len(raw))])[0]
    assert whole == byte_wise
    # cut at every single boundary
    for cut in range(1, len(raw)):
        got = _run_read_head_body(raw, chunks=[raw[:cut], raw[cut:]])[0]
        assert got == whole


def _run_read_head_body(raw: bytes, chunks: list[bytes]) -> list[tuple[Head, bytes]]:
    conn, peer = _pair()
    stop = threading.Event()

    def feed() -> None:
        for chunk in chunks:
            if stop.wait(0.001):
                return
            peer.sendall(chunk)

    feeder = threading.Thread(target=feed)
    feeder.start()
    try:
        out: list[tuple[Head, bytes]] = []

        def read() -> object:
            head = conn.read_head()
            assert head is not None
            length = body_length(head, 1 << 20)
            body = conn.read_body(length)
            out.append((head, body))
            return None

        _run(read)
        return out
    finally:
        stop.set()
        feeder.join(DEADLINE)


def test_the_head_limit() -> None:
    pad = MAX_HEAD - len(b"GET / HTTP/1.1\r\n\r\n") - len(b"X: \r\n")
    exact = b"GET / HTTP/1.1\r\nX: " + b"a" * pad + b"\r\n\r\n"
    assert len(exact) == MAX_HEAD
    conn, peer = _pair()
    pusher = threading.Thread(target=_send_quiet, args=(peer, exact))
    pusher.start()
    head = conn.read_head()
    assert head is not None and head.values("x")[0] == "a" * pad
    pusher.join(DEADLINE)
    peer.close()

    # more than MAX_HEAD bytes and the terminator never comes: 400 without waiting
    conn2, peer2 = _pair(TICK)
    big = b"GET / HTTP/1.1\r\nX: " + b"a" * (MAX_HEAD + 16)
    pusher = threading.Thread(target=_send_quiet, args=(peer2, big))
    pusher.start()
    with pytest.raises(WireError) as err:
        conn2.read_head()
    assert err.value.status == 400
    conn2.close()
    pusher.join(DEADLINE)
    peer2.close()


# --- body length ------------------------------------------------------------------------------


def _head_with(headers: list[tuple[str, str]]) -> Head:
    return Head(method="POST", target="/", headers=tuple(headers))


@pytest.mark.parametrize(
    ("headers", "limit", "expect"),
    [
        ([("Content-Length", "5")], 10, 5),
        ([("Content-Length", "0")], 10, 0),
        ([("Content-Length", "0007")], 10, 7),  # leading zeros
        ([("Content-Length", "9" * 15)], 10**20, int("9" * 15)),  # 15 digits
        ([("content-length", "3")], 10, 3),  # any case
        ([], 10, 411),  # none
        ([("Content-Length", "5"), ("Content-Length", "5")], 10, 400),  # two equal values
        ([("Content-Length", "5"), ("Content-Length", "6")], 10, 400),  # two different
        ([("Content-Length", "1, 1")], 10, 400),
        ([("Content-Length", "")], 10, 400),  # empty value
        ([("Content-Length", "1_0")], 10, 400),
        ([("Content-Length", "١")], 10, 400),  # arabic-indic digit one
        ([("Content-Length", "+1")], 10, 400),
        ([("Content-Length", "9" * 16)], 10**20, 400),  # 16 digits
        ([("Content-Length", "11")], 10, 413),  # above the limit
        ([("Content-Length", "10")], 10, 10),  # exactly the limit
        ([("Transfer-Encoding", "chunked")], 10, 400),
        ([("Content-Length", "5"), ("Transfer-Encoding", "chunked")], 10, 400),
        ([("Content-Length", "5"), ("Expect", "100-continue")], 10, 400),
    ],
)
def test_body_length(headers: list[tuple[str, str]], limit: int, expect: int) -> None:
    head = _head_with(headers)
    if expect in (400, 411, 413):
        with pytest.raises(WireError) as err:
            body_length(head, limit)
        assert err.value.status == expect
    else:
        assert body_length(head, limit) == expect


def test_pipelined_requests() -> None:
    conn, peer = _pair()
    one = b"POST /a HTTP/1.1\r\nContent-Length: 3\r\n\r\nAAA"
    two = b"POST /b HTTP/1.1\r\nContent-Length: 2\r\n\r\nBB"
    peer.sendall(one + two)
    peer.shutdown(socket.SHUT_WR)
    h1 = conn.read_head()
    assert h1 is not None and h1.target == "/a"
    assert conn.read_body(body_length(h1, 1 << 20)) == b"AAA"
    h2 = conn.read_head()
    assert h2 is not None and h2.target == "/b"
    assert conn.read_body(body_length(h2, 1 << 20)) == b"BB"
    assert conn.read_head() is None  # a clean end after the last body


# --- timing -----------------------------------------------------------------------------------


def test_deadlines_cover_the_whole_part() -> None:
    # A drip of one byte at a time cannot outlast the single `head` deadline.
    conn, peer = _pair(Timeouts(head=0.3, idle=2.0, body=0.3, write=2.0))
    raw = b"GET /slow HTTP/1.1\r\nHost: h\r\n\r\n"
    stop = threading.Event()

    def drip() -> None:
        for i in range(len(raw)):
            if stop.wait(0.05):
                return
            with _ignore():
                peer.sendall(raw[i : i + 1])

    feeder = threading.Thread(target=drip)
    feeder.start()
    try:
        started = time.monotonic()
        out = _run(conn.read_head)
        elapsed = time.monotonic() - started
        assert out and isinstance(out[0], Gone)
        assert elapsed < 1.5  # the `head` budget, not the longer `idle`, cut it off
    finally:
        stop.set()
        feeder.join(DEADLINE)
        peer.close()


def test_body_deadline_is_one_budget() -> None:
    conn, peer = _pair(Timeouts(head=5.0, idle=5.0, body=0.3, write=5.0))
    peer.sendall(b"POST / HTTP/1.1\r\nContent-Length: 20\r\n\r\n")
    head = conn.read_head()
    assert head is not None
    stop = threading.Event()

    def drip() -> None:
        for _ in range(20):
            if stop.wait(0.05):
                return
            with _ignore():
                peer.sendall(b"x")

    feeder = threading.Thread(target=drip)
    feeder.start()
    try:
        out: list[object] = []

        def read() -> object:
            try:
                return conn.read_body(20)
            except Gone as g:
                out.append(g)
                return g

        _run(read)
        assert out and isinstance(out[0], Gone) and out[0].timeout is True
    finally:
        stop.set()
        feeder.join(DEADLINE)


def test_idle_ends_with_the_first_byte() -> None:
    # `idle` applies only to the first byte; afterwards `head` governs.
    conn, peer = _pair(Timeouts(head=5.0, idle=0.2, body=5.0, write=5.0))

    def read() -> object:
        try:
            return conn.read_head()
        except Gone as g:
            return g

    out = _run(read)
    assert isinstance(out[0], Gone) and out[0].timeout is True
    peer.close()


# --- ends, resets and never-reading clients ---------------------------------------------------


def test_ends_and_resets() -> None:
    # clean end before a head -> None
    conn, peer = _pair()
    peer.shutdown(socket.SHUT_WR)
    peer.close()
    assert conn.read_head() is None

    # end in the middle of a head -> Gone
    conn, peer = _pair()
    peer.sendall(b"GET / HTTP/1.1\r\nHost: h")
    peer.shutdown(socket.SHUT_WR)
    peer.close()
    with pytest.raises(Gone):
        conn.read_head()

    # end in the middle of a body -> Gone
    conn, peer = _pair()
    peer.sendall(b"POST / HTTP/1.1\r\nContent-Length: 10\r\n\r\nAB")
    peer.shutdown(socket.SHUT_WR)
    peer.close()
    head = conn.read_head()
    assert head is not None
    with pytest.raises(Gone):
        conn.read_body(10)

    # a reset while sending -> Gone
    conn, peer = _pair()
    _small_buffers(peer)
    _reset(peer)
    with pytest.raises(Gone):
        conn.send(b"z" * (1 << 20))


def test_a_client_that_never_reads() -> None:
    conn, peer = _pair(Timeouts(head=5.0, idle=5.0, body=5.0, write=0.3))
    _small_buffers(conn._sock)
    _small_buffers(peer)

    def send() -> object:
        try:
            conn.send(b"y" * (1 << 20))
            return "sent"
        except Gone as g:
            return g

    out = _run(send)
    assert isinstance(out[0], Gone) and out[0].timeout is True
    peer.close()


def test_finish_lets_the_client_read_the_answer() -> None:
    answer = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi"

    # a client with 512 KiB of unread bytes still reads the whole answer
    conn, peer = _pair()
    pusher = threading.Thread(target=_send_quiet, args=(peer, b"Z" * (512 * 1024)))
    pusher.start()
    conn.send(answer)
    _run(conn.finish)  # drains the unread bytes so the client is not reset
    got = bytearray()

    def drain() -> object:
        peer.settimeout(DEADLINE)
        while True:
            try:
                chunk = peer.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            got.extend(chunk)
        return None

    _run(drain)
    pusher.join(DEADLINE)
    assert got == answer
    peer.close()

    # a client that sends forever is closed within the limits
    conn2, peer2 = _pair()
    _small_buffers(conn2._sock)
    _small_buffers(peer2)
    stop = threading.Event()

    def flood() -> None:
        peer2.settimeout(0.05)
        while not stop.is_set():
            try:
                peer2.sendall(b"q" * 4096)
            except OSError:
                return

    flooder = threading.Thread(target=flood)
    flooder.start()
    try:
        conn2.send(answer)
        started = time.monotonic()
        _run(conn2.finish)
        assert time.monotonic() - started < DEADLINE
    finally:
        stop.set()
        flooder.join(DEADLINE)
        peer2.close()


# --- alive and abort --------------------------------------------------------------------------


def test_alive_and_abort() -> None:
    conn, peer = _pair()
    assert conn.alive() is True  # open, no data

    peer.sendall(b"hello")
    time.sleep(0)  # let the bytes land; alive still peeks, never blocks
    deadline = time.monotonic() + DEADLINE
    while not conn.alive() and time.monotonic() < deadline:
        pass
    assert conn.alive() is True  # unread bytes
    assert conn.read_some(5) == b"hello"  # peek did not consume

    conn, peer = _pair()
    peer.shutdown(socket.SHUT_WR)
    peer.close()
    deadline = time.monotonic() + DEADLINE
    while conn.alive() and time.monotonic() < deadline:
        pass
    assert conn.alive() is False  # a clean end

    conn, peer = _pair()
    _reset(peer)
    deadline = time.monotonic() + DEADLINE
    while conn.alive() and time.monotonic() < deadline:
        pass
    assert conn.alive() is False  # a reset


def test_abort_ends_a_blocked_read_and_send() -> None:
    conn, peer = _pair()
    reading: list[object] = []
    entered = threading.Event()

    def read() -> None:
        entered.set()
        try:
            conn.read_head()
            reading.append("head")
        except Gone as g:
            reading.append(g)

    t = threading.Thread(target=read)
    t.start()
    assert entered.wait(DEADLINE)
    time.sleep(0.05)
    conn.abort()
    t.join(DEADLINE)
    assert not t.is_alive()
    assert reading and isinstance(reading[0], Gone)

    # a read or send after abort is Gone
    with pytest.raises(Gone):
        conn.read_head()
    with pytest.raises(Gone):
        conn.send(b"data")
    peer.close()

    # a blocked send ends at once
    conn2, peer2 = _pair()
    _small_buffers(conn2._sock)
    _small_buffers(peer2)
    sending: list[object] = []
    in_send = threading.Event()

    def send() -> None:
        in_send.set()
        try:
            conn2.send(b"w" * (1 << 20))
            sending.append("sent")
        except Gone as g:
            sending.append(g)

    s = threading.Thread(target=send)
    s.start()
    assert in_send.wait(DEADLINE)
    time.sleep(0.05)
    conn2.abort()
    s.join(DEADLINE)
    assert not s.is_alive()
    assert sending and isinstance(sending[0], Gone)
    peer2.close()


def test_abort_is_idempotent_and_closes_are_serialised() -> None:
    conn, peer = _pair()
    conn.abort()
    conn.abort()  # more than once is fine
    conn.close()
    peer.close()


# --- responses --------------------------------------------------------------------------------


def _read_response(raw: bytes, timeouts: Timeouts = CALM) -> ResponseHead:
    conn, peer = _pair(timeouts)
    peer.sendall(raw)
    peer.shutdown(socket.SHUT_WR)
    out: list[ResponseHead] = []

    def read() -> object:
        out.append(conn.read_response())
        return None

    _run(read)
    return out[0]


def test_responses() -> None:
    head = _read_response(b"HTTP/1.1 200 OK\r\nServer: x\r\nServer: y\r\n\r\n")
    assert head.status == 200 and head.reason == "OK"
    assert head.values("server") == ["x", "y"]

    # a reason that is not printable ASCII becomes empty
    head = _read_response(b"HTTP/1.1 500 caf\xe9\r\n\r\n")
    assert head.status == 500 and head.reason == ""

    # an empty reason
    head = _read_response(b"HTTP/1.1 204 \r\n\r\n")
    assert head.status == 204 and head.reason == ""
    head = _read_response(b"HTTP/1.1 204\r\n\r\n")
    assert head.status == 204 and head.reason == ""

    # edges of the final range
    assert _read_response(b"HTTP/1.1 200 OK\r\n\r\n").status == 200
    assert _read_response(b"HTTP/1.1 599 X\r\n\r\n").status == 599

    # an interim 100, then the real 200
    head = _read_response(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\n")
    assert head.status == 200

    # an unsolicited 103, then the real 200
    head = _read_response(b"HTTP/1.1 103 Early Hints\r\nLink: </s>\r\n\r\nHTTP/1.1 200 OK\r\n\r\n")
    assert head.status == 200


@pytest.mark.parametrize(
    "raw",
    [
        b"HTTP/1.1 101 Switching\r\n\r\n",  # 101 is rejected
        b"HTTP/1.1 600 Nope\r\n\r\n",  # not a final 2xx-5xx
        b"HTTP/1.1 20 Short\r\n\r\n",  # not three digits
        b"HTTP/1.0 200 OK\r\n\r\n",  # wrong version
        (b"HTTP/1.1 100 C\r\n\r\n" * (MAX_INTERIM + 1)) + b"HTTP/1.1 200 OK\r\n\r\n",
    ],
    ids=["switching", "600", "two-digit", "wrong-version", "too-many-interim"],
)
def test_bad_responses(raw: bytes) -> None:
    conn, peer = _pair()
    peer.sendall(raw)
    peer.shutdown(socket.SHUT_WR)
    out: list[object] = []

    def read() -> object:
        try:
            return conn.read_response()
        except WireError as e:
            out.append(e)
            return e

    _run(read)
    assert out and isinstance(out[0], WireError) and out[0].status == 400


def test_exactly_max_interim_is_allowed() -> None:
    raw = (b"HTTP/1.1 100 C\r\n\r\n" * MAX_INTERIM) + b"HTTP/1.1 201 Created\r\n\r\n"
    assert _read_response(raw).status == 201


# --- response bodies --------------------------------------------------------------------------


def _read_whole_body(raw_head: bytes, body_bytes: bytes, close: bool = True) -> ResponseBody:
    conn, peer = _pair()
    peer.sendall(raw_head + body_bytes)
    if close:
        peer.shutdown(socket.SHUT_WR)
    collected = bytearray()
    out: list[ResponseBody] = []

    def read() -> object:
        head = conn.read_response()
        rb = ResponseBody(conn, head)
        while True:
            chunk = rb.read()
            if not chunk:
                break
            collected.extend(chunk)
        out.append(rb)
        return None

    _run(read)
    rb = out[0]
    rb_collected = bytes(collected)
    setattr(rb, "_collected", rb_collected)  # noqa: B010 - test convenience
    peer.close()
    return rb


def test_response_bodies() -> None:
    # exactly one Content-Length
    rb = _read_whole_body(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n", b"hello")
    assert rb.complete is True and rb._collected == b"hello"  # type: ignore[attr-defined]

    # an empty body by a zero Content-Length
    rb = _read_whole_body(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", b"")
    assert rb.complete is True and rb._collected == b""  # type: ignore[attr-defined]

    # 204 and 304 are complete with an empty body regardless of framing
    for raw in (
        b"HTTP/1.1 204 No Content\r\nContent-Length: 9\r\n\r\n",
        b"HTTP/1.1 304 Not Modified\r\nTransfer-Encoding: chunked\r\n\r\n",
    ):
        rb = _read_whole_body(raw, b"")
        assert rb.complete is True and rb._collected == b""  # type: ignore[attr-defined]

    # a single chunked body with a trailer that is dropped
    chunked = b"5\r\nhello\r\n0a\r\n0123456789\r\n0\r\nX-Trailer: v\r\n\r\n"
    rb = _read_whole_body(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", chunked)
    assert rb.complete is True
    assert rb._collected == b"hello0123456789"  # type: ignore[attr-defined]

    # a chunked body with no trailers
    rb = _read_whole_body(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"3\r\nabc\r\n0\r\n\r\n"
    )
    assert rb.complete is True and rb._collected == b"abc"  # type: ignore[attr-defined]

    # no length rule at all: read until close, never complete
    rb = _read_whole_body(b"HTTP/1.1 200 OK\r\n\r\n", b"freeform-bytes")
    assert rb.complete is False and rb._collected == b"freeform-bytes"  # type: ignore[attr-defined]

    # both Content-Length and Transfer-Encoding: not a clear rule
    rb = _read_whole_body(
        b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"abc",
    )
    assert rb.complete is False  # type: ignore[attr-defined]

    # two Content-Length values: not a clear rule
    rb = _read_whole_body(
        b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nContent-Length: 3\r\n\r\n", b"abc"
    )
    assert rb.complete is False  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "chunked",
    [
        b"+5\r\nhello\r\n0\r\n\r\n",  # a sign
        b"5_0\r\n" + b"x" * 80 + b"\r\n0\r\n\r\n",  # an underscore
        b"5 \r\nhello\r\n0\r\n\r\n",  # a trailing space
        b"5;ext=1\r\nhello\r\n0\r\n\r\n",  # an extension
        b"123456789\r\n" + b"x" * 80 + b"\r\n0\r\n\r\n",  # nine hex digits
        b"5\r\nhelloXX0\r\n\r\n",  # a wrong line end after the data
    ],
    ids=["sign", "underscore", "space", "extension", "nine-digits", "bad-line-end"],
)
def test_broken_chunked_is_never_complete(chunked: bytes) -> None:
    rb = _read_whole_body(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", chunked)
    assert rb.complete is False  # type: ignore[attr-defined]


def test_chunk_size_is_case_insensitive() -> None:
    # upper-case hex and leading zeros are accepted; eight digits is the maximum
    rb = _read_whole_body(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"0A\r\n0123456789\r\n00000003\r\nabc\r\n0\r\n\r\n",
    )
    assert rb.complete is True
    assert rb._collected == b"0123456789abc"  # type: ignore[attr-defined]


# --- a cut body is never complete -------------------------------------------------------------


def _stream_cut_plain(payload: bytes, cut: int) -> tuple[bytes, bool]:
    conn, peer = _pair()
    peer.sendall(payload[:cut])
    peer.shutdown(socket.SHUT_WR)
    peer.close()
    collected = bytearray()
    out: list[bool] = []

    def read() -> object:
        head = conn.read_response()
        rb = ResponseBody(conn, head)
        while True:
            chunk = rb.read()
            if not chunk:
                break
            collected.extend(chunk)
        out.append(rb.complete)
        return None

    _run(read)
    return bytes(collected), out[0]


def test_a_cut_body_is_never_complete_plain() -> None:
    head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    body = b"0A\r\n0123456789\r\n0\r\nX-T: v\r\n\r\n"
    payload = head + body
    full, complete = _stream_cut_plain(payload, len(payload))
    assert complete is True and full == b"0123456789"
    for cut in range(len(head), len(payload)):
        got, complete = _stream_cut_plain(payload, cut)
        assert complete is False
        assert full.startswith(got) or got == b""

    # a plain Content-Length body, cut at every byte
    head2 = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n"
    payload2 = head2 + b"0123456789"
    for cut in range(len(head2), len(payload2)):
        got, complete = _stream_cut_plain(payload2, cut)
        assert complete is False


def _tls_cut(
    tls: tuple[ssl.SSLContext, ssl.SSLContext], payload: bytes, cut: int, clean: bool
) -> tuple[bytes, bool]:
    conn, server = _tls_pair(tls)
    collected = bytearray()
    out: list[bool] = []

    def serve() -> None:
        with _ignore():
            server.sendall(payload[:cut])
            if clean:
                server.close()  # a clean TLS close_notify
            else:
                pw._raw_shutdown(server, socket.SHUT_WR)  # a FIN with no close_notify

    sender = threading.Thread(target=serve)
    sender.start()

    def read() -> object:
        head = conn.read_response()
        rb = ResponseBody(conn, head)
        while True:
            chunk = rb.read()
            if not chunk:
                break
            collected.extend(chunk)
        out.append(rb.complete)
        return None

    _run(read)
    sender.join(DEADLINE)
    with _ignore():
        server.close()
    return bytes(collected), out[0]


def test_a_cut_body_is_never_complete_tls(tls: tuple[ssl.SSLContext, ssl.SSLContext]) -> None:
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n"
    payload = head + b"ABCDEFGHIJKL"
    full, complete = _tls_cut(tls, payload, len(payload), clean=True)
    assert complete is True and full == b"ABCDEFGHIJKL"
    for clean in (True, False):
        for cut in (len(head) + 1, len(head) + 6, len(payload) - 1):
            got, complete = _tls_cut(tls, payload, cut, clean=clean)
            assert complete is False
            assert full.startswith(got)


# --- abort never sends plaintext over TLS -----------------------------------------------------


def _recording_relay(
    target_host: str, target_port: int
) -> tuple[socket.socket, bytearray, threading.Event]:
    """A raw TCP relay that records every byte it forwards to the TLS server."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    recorded = bytearray()
    done = threading.Event()

    def pump() -> None:
        client, _ = listener.accept()
        upstream = socket.create_connection((target_host, target_port))

        def c2u() -> None:
            while True:
                try:
                    data = client.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                recorded.extend(data)
                try:
                    upstream.sendall(data)
                except OSError:
                    break
            with _ignore():
                upstream.shutdown(socket.SHUT_WR)

        def u2c() -> None:
            while True:
                try:
                    data = upstream.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                try:
                    client.sendall(data)
                except OSError:
                    break
            with _ignore():
                client.shutdown(socket.SHUT_WR)

        ta = threading.Thread(target=c2u)
        tb = threading.Thread(target=u2c)
        ta.start()
        tb.start()
        ta.join(DEADLINE)
        tb.join(DEADLINE)
        with _ignore():
            client.close()
        with _ignore():
            upstream.close()
        done.set()

    threading.Thread(target=pump, daemon=True).start()
    return listener, recorded, done


def test_abort_never_sends_plaintext(
    tls: tuple[ssl.SSLContext, ssl.SSLContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    cctx, sctx = tls
    secret = b"SECRET-PLAINTEXT-" + b"Z" * 70000  # bigger than one TLS record

    # a TLS echo server behind a recording relay
    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    shost, sport = lsock.getsockname()
    server_box: dict[str, ssl.SSLSocket] = {}

    def serve() -> None:
        raw, _ = lsock.accept()
        with _ignore():
            server_box["s"] = sctx.wrap_socket(raw, server_side=True)
            while True:
                if not server_box["s"].recv(65536):
                    break

    threading.Thread(target=serve, daemon=True).start()
    relay, recorded, _ = _recording_relay(shost, sport)
    rhost, rport = relay.getsockname()

    raw = socket.create_connection((rhost, rport))
    client = cctx.wrap_socket(raw, server_hostname="127.0.0.1")
    conn = Conn(client, CALM)

    barrier = threading.Barrier(2)
    inside = threading.Event()
    real = pw._raw_shutdown

    def paused(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
        inside.set()  # the abort is now mid-shutdown
        barrier.wait(DEADLINE)
        real(sock, how)

    monkeypatch.setattr(pw, "_raw_shutdown", paused)

    result: list[object] = []

    def send() -> None:
        try:
            conn.send(secret)
            result.append("sent")
        except Gone as g:
            result.append(g)

    sender = threading.Thread(target=send)
    aborter = threading.Thread(target=conn.abort)
    sender.start()
    aborter.start()
    assert inside.wait(DEADLINE)  # the sender is racing a paused shutdown
    barrier.wait(DEADLINE)  # release the shutdown
    aborter.join(DEADLINE)
    sender.join(DEADLINE)
    assert not sender.is_alive() and not aborter.is_alive()
    assert secret not in bytes(recorded)
    assert b"SECRET-PLAINTEXT-" not in bytes(recorded)
    with _ignore():
        conn.close()
        lsock.close()
        relay.close()

    # an abort whose shutdown raises is swallowed, and still sends no plaintext
    conn2, peer2 = _pair()
    monkeypatch.setattr(pw, "_raw_shutdown", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    conn2.abort()  # must not propagate
    peer2.close()


def test_abort_never_touches_a_reused_descriptor(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = socket.socketpair()
    conn = Conn(a, CALM)
    conn.close()  # frees the descriptor

    shut: list[int] = []
    real = pw._raw_shutdown

    def record(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
        shut.append(sock.fileno())
        real(sock, how)

    monkeypatch.setattr(pw, "_raw_shutdown", record)
    conn.abort()  # the conn is closed: it must not shut anything down
    assert shut == []

    # a close racing an abort, with a barrier inside the shutdown, never closes mid-shutdown
    c, d = socket.socketpair()
    conn2 = Conn(c, CALM)
    barrier = threading.Barrier(2)
    inside = threading.Event()

    def paused(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
        inside.set()
        barrier.wait(DEADLINE)
        real(sock, how)

    monkeypatch.setattr(pw, "_raw_shutdown", paused)
    aborter = threading.Thread(target=conn2.abort)
    aborter.start()
    assert inside.wait(DEADLINE)
    closer = threading.Thread(target=conn2.close)
    closer.start()
    closer.join(0.2)
    assert closer.is_alive()  # close is blocked on the lock held by abort
    barrier.wait(DEADLINE)
    aborter.join(DEADLINE)
    closer.join(DEADLINE)
    assert not aborter.is_alive() and not closer.is_alive()
    b.close()
    d.close()


# --- hostile heads ----------------------------------------------------------------------------


def _read_head_catch(conn: Conn) -> object:
    try:
        return conn.read_head()
    except (WireError, Gone) as exc:
        return exc


def test_hostile_heads() -> None:
    rng = random.Random(0)
    base = (
        b"POST /v1/messages?beta=true HTTP/1.1\r\n"
        b"Host: host.docker.internal:8080\r\n"
        b"Content-Length: 4\r\n"
        b"anthropic-beta: a,b\r\n"
        b"\r\nBODY"
    )
    for _ in range(3000):
        data = bytearray(base)
        for _ in range(rng.randint(1, 6)):
            op = rng.randint(0, 2)
            if not data:
                data = bytearray(base)
            pos = rng.randrange(len(data))
            if op == 0:  # delete
                del data[pos]
            elif op == 1:  # insert
                data.insert(pos, rng.randint(0, 255))
            else:  # replace
                data[pos] = rng.randint(0, 255)
        conn, peer = _pair(TICK)
        with _ignore():
            peer.sendall(bytes(data))
        with _ignore():
            peer.shutdown(socket.SHUT_WR)
        peer.close()
        value = _read_head_catch(conn)
        assert value is None or isinstance(value, (Head, WireError, Gone))
        if isinstance(value, WireError):
            assert str(value) == str(value.status)
        conn.close()
