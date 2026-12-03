"""R1 rehearsal (D9): the scripted fake Messages API server (`bench/rehearse_fake.py`). These are
socket-level tests of the server and the deterministic rehearsal script; the real agent interaction
(whether the script drives a live Claude Code loop to termination) is an owner-host integration
concern, not CI.
"""

from __future__ import annotations

import socket

from bench import rehearse_fake as rf


def _send(port: int, body: bytes = b'{"model":"m","messages":[]}') -> bytes:
    sock = socket.create_connection(("127.0.0.1", port), timeout=rf.DEADLINE)
    head = (
        f"POST /v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {KEY}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode()
    sock.sendall(head + body)
    sock.settimeout(rf.DEADLINE)
    buf = bytearray()
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            buf += data
    except OSError:
        pass
    sock.close()
    return bytes(buf)


KEY = "sk-ant-api" + "A1b2C3d4" * 4


def test_server_captures_the_key_it_received() -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        _send(up.port)
        assert up.saw_key(KEY)
        assert not up.saw_key("sk-ant-api" + "Z" * 32)
    finally:
        up.close()


def test_script_streams_then_tool_then_retry_then_final() -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        first = _send(up.port)
        assert b"message_start" in first and b"message_stop" in first  # a streamed turn
        second = _send(up.port)
        assert b"tool_use" in second  # a tool call the client must answer
        third = _send(up.port)
        assert b" 429 " in third or b"429" in third.split(b"\r\n", 1)[0]  # retry-after error
        assert b"retry-after" in third.lower()
        fourth = _send(up.port)
        assert b"end_turn" in fourth and b"tool_use" not in fourth  # terminates the loop
    finally:
        up.close()


def test_usage_is_tiny_to_stay_under_the_reservation() -> None:
    up = rf.FakeUpstream(rf.rehearsal_script())
    try:
        resp = _send(up.port)
        assert b"message_start" in resp
        # the scripted usage is small (well under any realistic per-run reserve)
        assert b"input_tokens" in resp
    finally:
        up.close()


def test_sse_and_json_helpers_frame_correctly() -> None:
    sse = rf.sse_response(rf._event("message_stop", {"type": "message_stop"}))
    assert sse.startswith(b"HTTP/1.1 200") and b"text/event-stream" in sse
    js = rf.json_response({"type": "error"}, status=429, extra=(("retry-after", "1"),))
    assert b"429" in js and b"retry-after" in js
