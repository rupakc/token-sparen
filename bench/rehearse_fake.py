"""The scripted fake Anthropic Messages API for R1 rehearsal (D9).

A standalone loopback socket server the proxy forwards to (wired via
``Upstream(host="127.0.0.1", port=<this>, tls=…)``); it serves deterministic responses with no
network and no cost, so the rehearsal is offline and free. It also records the credential it
received, so a check can confirm the fake key reached the upstream (but nothing else).

This is shipped code because the rehearsal id hashes it (D9 941): the responses it gives are part
of what a passing rehearsal certifies, so a change to them must change the id.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEADLINE = 10.0
# a small, fixed model usage: well under any realistic per-run reservation, so the three scripted
# interactions all settle before any cap (D9 check 3 / the rehearsal R = M).
USAGE_START: dict[str, Any] = {
    "input_tokens": 100,
    "output_tokens": 1,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
}
USAGE_DELTA: dict[str, Any] = {"output_tokens": 5}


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
    first = lines[0].decode("latin-1") if lines else ""
    return Request(first, headers, bytes(body), head)


class FakeUpstream:
    """A scripted raw-socket upstream: ``script(sock, request)`` writes each response. Serves on a
    loopback port chosen by the OS; records every request so a check can confirm the key arrived."""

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
        """Whether any request carried ``key`` (in the ``x-api-key`` header or anywhere in its raw
        bytes). Returns a boolean only; the key itself never leaves this object."""
        with self._lock:
            reqs = list(self.requests)
        needle = key.encode()
        for r in reqs:
            if any(key == v for v in r.get("x-api-key")) or needle in r.raw or needle in r.body:
                return True
        return False

    def close(self) -> None:
        self._stop.set()
        try:
            self._lsock.close()
        except OSError:
            pass


def _event(kind: str, obj: dict[str, Any]) -> bytes:
    return f"event: {kind}\ndata: {json.dumps(obj)}\n\n".encode()


def _known_stream(model: str = "claude-sonnet-5-5", *, tool: bool = False) -> bytes:
    """One streamed turn the proxy meter understands: ``message_start`` (with usage), a
    ``message_delta`` (output tokens), and ``message_stop``. With ``tool`` the turn carries a
    ``tool_use`` block and stops for a tool result; otherwise it is a plain ``end_turn``."""
    start: dict[str, Any] = {
        "type": "message_start",
        "message": {"model": model, "usage": USAGE_START},
    }
    events = [_event("message_start", start)]
    if tool:
        events.append(
            _event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
                },
            )
        )
        events.append(_event("content_block_stop", {"type": "content_block_stop", "index": 0}))
        events.append(
            _event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": USAGE_DELTA,
                },
            )
        )
    else:
        events.append(
            _event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": USAGE_DELTA,
                },
            )
        )
    events.append(_event("message_stop", {"type": "message_stop"}))
    return b"".join(events)


def sse_response(payload: bytes, *, status: int = 200) -> bytes:
    return (
        f"HTTP/1.1 {status} OK\r\nContent-Type: text/event-stream\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    ).encode() + payload


def json_response(
    obj: dict[str, Any], *, status: int = 200, extra: tuple[tuple[str, str], ...] = ()
) -> bytes:
    body = json.dumps(obj).encode()
    lines = [
        f"HTTP/1.1 {status} error",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
    ]
    for name, value in extra:
        lines.append(f"{name}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def send_all(sock: socket.socket, data: bytes) -> None:
    try:
        sock.sendall(data)
    except OSError:
        pass


def rehearsal_script(model: str = "claude-sonnet-5-5") -> Script:
    """A deterministic multi-turn script exercising D9 check 3's three behaviours, then a
    terminating turn. The **early** turns must be non-terminal or the agent loop would stop after
    one request: (1) streamed text with a ``tool_use`` block the client must answer; (2) a 429 with
    ``retry-after`` (the client retries); (3+) a plain ``end_turn`` text with no tool calls, which
    ends the loop. Every turn reports tiny usage so all three settle before any cap.

    Note: each SSE turn is sent as one framed response. Asserting "events arrive before the response
    finishes" (check 3's incremental-streaming clause) needs an incremental/chunked send with
    flushes; that is part of the owner-host check-3 layer, not this CI-level fake."""
    turns = {"n": 0}
    lock = threading.Lock()

    def script(sock: socket.socket, _request: Request) -> None:
        with lock:
            turns["n"] += 1
            n = turns["n"]
        if n == 1:  # streamed text + a tool call (non-terminal, so the loop continues)
            send_all(sock, sse_response(_known_stream(model, tool=True)))
        elif n == 2:  # a retry-after error the client must handle
            send_all(
                sock,
                json_response(
                    {
                        "type": "error",
                        "error": {"type": "rate_limit_error", "message": "slow down"},
                    },
                    status=429,
                    extra=(("retry-after", "1"),),
                ),
            )
        else:  # a plain end_turn text: the agent loop terminates
            send_all(sock, sse_response(_known_stream(model)))

    return script
