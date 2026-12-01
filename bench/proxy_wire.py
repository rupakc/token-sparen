"""Strict HTTP/1.1 wire reader for the E4 proxy (plan 2026-11-30-e4-proxy-server.md, Task 1).

Standard library only; this module imports nothing from ``bench``. It reads requests and
responses from a socket (plain or TLS) under single deadlines, and never keeps request or
response text in an exception: a ``WireError`` carries only a status, a ``Gone`` only a
timeout flag. ``http.client`` is not used because it accepts some cut-off bodies as complete.

Threading contract: the thread that owns a connection may read, send, ``finish`` or ``close``
it; any thread may call ``abort``, more than once. ``abort`` shuts the socket down with the
base ``socket.socket.shutdown`` (never an ``SSLSocket`` method, which would turn encryption
off first) and never closes, under a small per-connection lock that ``close`` also takes, so
``abort`` never meets a closed or reused descriptor. Every blocking wait is cut into steps of
at most one second that re-check the abort flag, so ``abort`` works on every platform.
"""

from __future__ import annotations

import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass

MAX_HEAD = 64 * 1024
MAX_INTERIM = 8  # interim 1xx responses read and dropped before a final status

_PIECE = 64 * 1024  # recv/send/read granularity
_DRAIN_LIMIT = 1024 * 1024  # bytes dropped by `finish`
_DRAIN_SECONDS = 1.0
_STEP = 1.0  # the longest a single blocking wait may run before re-checking the flag

_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_REQUEST_LINE = re.compile(rb"(" + _TOKEN + rb") ([\x21-\x7e]+) HTTP/1\.1")
_STATUS_LINE = re.compile(rb"HTTP/1\.1 ([0-9]{3})(?: (.*))?")
_TOKEN_ONLY = re.compile(_TOKEN)
_DIGITS = re.compile(r"[0-9]{1,15}")
_CHUNK_SIZE = re.compile(rb"[0-9a-fA-F]{1,8}")


class WireError(Exception):
    """A malformed head. ``str()`` is only the status (400, 411 or 413; 400 for a response)."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(str(status))


class Gone(Exception):
    """The peer closed or reset, or a time limit passed. No text."""

    def __init__(self, timeout: bool = False) -> None:
        self.timeout = timeout
        super().__init__()


@dataclass(frozen=True)
class Timeouts:
    head: float = 10.0
    idle: float = 600.0
    body: float = 60.0
    write: float = 60.0


@dataclass(frozen=True)
class Head:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]  # in order, names as sent

    def values(self, name: str) -> list[str]:
        low = name.lower()
        return [value for header, value in self.headers if header.lower() == low]


@dataclass(frozen=True)
class ResponseHead:
    status: int  # 200 to 599
    reason: str  # printable ASCII or empty
    headers: tuple[tuple[str, str], ...]

    def values(self, name: str) -> list[str]:
        low = name.lower()
        return [value for header, value in self.headers if header.lower() == low]


def _raw_shutdown(sock: socket.socket, how: int = socket.SHUT_RDWR) -> None:
    """Shut the socket down with the base method, keeping any TLS encryption on."""
    socket.socket.shutdown(sock, how)


def _printable_ascii(data: bytes) -> bool:
    return all(0x20 <= byte <= 0x7E for byte in data)


def _parse_header_lines(lines: list[bytes]) -> tuple[tuple[str, str], ...]:
    headers: list[tuple[str, str]] = []
    for line in lines:
        if not line:
            raise WireError(400)
        if line[0] in (0x20, 0x09):  # a line that starts with a space or tab
            raise WireError(400)
        colon = line.find(b":")
        if colon <= 0:  # no colon, or an empty name
            raise WireError(400)
        name = line[:colon]
        if _TOKEN_ONLY.fullmatch(name) is None:  # a space before the colon lands here too
            raise WireError(400)
        value = line[colon + 1 :].strip(b" \t")
        for byte in value:
            if byte == 0x09 or 0x20 <= byte <= 0x7E or byte >= 0x80:
                continue
            raise WireError(400)
        headers.append((name.decode("ascii"), value.decode("latin-1")))
    return tuple(headers)


def _split_head(raw: bytes) -> list[bytes]:
    """Reject any lone CR or LF, then return the start line and header lines in order."""
    length = len(raw)
    for i in range(length):
        byte = raw[i]
        if byte == 0x0D:
            if i + 1 >= length or raw[i + 1] != 0x0A:
                raise WireError(400)
        elif byte == 0x0A:
            if i == 0 or raw[i - 1] != 0x0D:
                raise WireError(400)
    return raw[:-4].split(b"\r\n")  # drop the terminating CRLF CRLF


def _parse_request(raw: bytes) -> Head:
    segments = _split_head(raw)
    match = _REQUEST_LINE.fullmatch(segments[0])
    if match is None:
        raise WireError(400)
    return Head(
        method=match.group(1).decode("ascii"),
        target=match.group(2).decode("ascii"),
        headers=_parse_header_lines(segments[1:]),
    )


def _parse_response(raw: bytes) -> ResponseHead:
    segments = _split_head(raw)
    match = _STATUS_LINE.fullmatch(segments[0])
    if match is None:
        raise WireError(400)
    reason_bytes = match.group(2)
    reason = (
        reason_bytes.decode("ascii")
        if reason_bytes is not None and _printable_ascii(reason_bytes)
        else ""
    )
    return ResponseHead(
        status=int(match.group(1)),
        reason=reason,
        headers=_parse_header_lines(segments[1:]),
    )


def body_length(head: Head, limit: int) -> int:
    if head.values("transfer-encoding") or head.values("expect"):
        raise WireError(400)
    lengths = head.values("content-length")
    if not lengths:
        raise WireError(411)
    if len(lengths) > 1:
        raise WireError(400)
    value = lengths[0]
    if _DIGITS.fullmatch(value) is None:  # not 1 to 15 ASCII digits
        raise WireError(400)
    size = int(value)
    if size > limit:
        raise WireError(413)
    return size


class Conn:
    def __init__(self, sock: socket.socket, timeouts: Timeouts) -> None:
        self._sock = sock
        self.timeouts = timeouts
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._aborted = False
        self._closed = False

    # --- low-level socket I/O ---------------------------------------------------------------

    def _recv(self, timeout: float) -> bytes:
        """Return received bytes (``b""`` on EOF), raising ``Gone`` on timeout, abort or error."""
        deadline = time.monotonic() + timeout
        while True:
            if self._aborted:
                raise Gone(False)
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise Gone(True)
            try:
                self._sock.settimeout(min(_STEP, remaining))
                data = self._sock.recv(_PIECE)
            except TimeoutError:
                continue
            except ssl.SSLWantReadError:
                continue
            except ssl.SSLError:
                if self._aborted:
                    raise Gone(False) from None
                return b""  # e.g. a TLS close with no close_notify: treat as EOF
            except OSError:
                raise Gone(False) from None
            if self._aborted:
                raise Gone(False)
            return data

    def send(self, data: bytes) -> None:
        view = memoryview(data)
        total = len(view)
        start = 0
        while start < total:
            end = min(start + _PIECE, total)
            self._send_piece(view[start:end])
            start = end

    def _send_piece(self, piece: memoryview) -> None:
        deadline = time.monotonic() + self.timeouts.write
        sent = 0
        length = len(piece)
        while sent < length:
            if self._aborted:  # after abort, no piece emits bytes
                raise Gone(False)
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise Gone(True)
            try:
                self._sock.settimeout(min(_STEP, remaining))
                sent += self._sock.send(piece[sent:])
            except TimeoutError:
                continue
            except ssl.SSLWantWriteError:
                continue
            except (ssl.SSLError, OSError):
                raise Gone(False) from None

    # --- heads ------------------------------------------------------------------------------

    def _read_head_raw(self, response: bool) -> bytes | None:
        timeouts = self.timeouts
        got_first = len(self._buf) > 0
        deadline = time.monotonic() + timeouts.head if (got_first and not response) else None
        while True:
            idx = self._buf.find(b"\r\n\r\n")
            if idx != -1:
                end = idx + 4
                if end > MAX_HEAD:
                    raise WireError(400)
                raw = bytes(self._buf[:end])
                del self._buf[:end]
                return raw
            if len(self._buf) > MAX_HEAD:  # more than MAX_HEAD bytes, terminator or not
                raise WireError(400)
            if not got_first or response:
                data = self._recv(timeouts.idle)
            else:
                assert deadline is not None
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise Gone(True)
                data = self._recv(remaining)
            if not data:  # EOF
                if not got_first and not self._buf:
                    if response:
                        raise Gone(False)
                    return None  # a clean end before the first byte
                raise Gone(False)
            if not got_first:
                got_first = True
                if not response:
                    deadline = time.monotonic() + timeouts.head
            self._buf += data

    def read_head(self) -> Head | None:
        raw = self._read_head_raw(response=False)
        if raw is None:
            return None
        return _parse_request(raw)

    def read_response(self) -> ResponseHead:
        interim = 0
        while True:
            raw = self._read_head_raw(response=True)
            assert raw is not None  # response mode raises Gone rather than returning None
            head = _parse_response(raw)
            status = head.status
            if 100 <= status <= 199 and status != 101:
                interim += 1
                if interim > MAX_INTERIM:
                    raise WireError(400)
                continue  # an interim 1xx has no body: drop it and read the next status
            if 200 <= status <= 599:
                return head
            raise WireError(400)  # a 101, or any other non-final status

    # --- bodies -----------------------------------------------------------------------------

    def read_some(self, limit: int) -> bytes:
        if limit <= 0:
            return b""
        if self._buf:
            take = min(limit, len(self._buf))
            data = bytes(self._buf[:take])
            del self._buf[:take]
            return data
        data = self._recv(self.timeouts.idle)
        if not data:
            raise Gone(False)
        if len(data) > limit:
            self._buf += data[limit:]
            return data[:limit]
        return data

    def read_body(self, length: int) -> bytes:
        if length <= 0:
            return b""
        deadline = time.monotonic() + self.timeouts.body
        out = bytearray()
        if self._buf:
            take = min(length, len(self._buf))
            out += self._buf[:take]
            del self._buf[:take]
        while len(out) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise Gone(True)
            data = self._recv(remaining)
            if not data:
                raise Gone(False)  # an end in the middle of a body
            need = length - len(out)
            if len(data) > need:  # keep the overflow for the next head
                out += data[:need]
                self._buf += data[need:]
            else:
                out += data
        return bytes(out)

    # --- liveness and teardown --------------------------------------------------------------

    def alive(self) -> bool:
        if self._buf:  # unread bytes count as alive
            return True
        if self._aborted or self._closed:
            return False
        try:
            self._sock.settimeout(0.0)
            data = self._sock.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, TimeoutError, ssl.SSLWantReadError):
            return True  # open, no data waiting
        except ValueError:
            return True  # cannot peek (e.g. a TLS socket); assume open
        except (ssl.SSLError, OSError):
            return False
        return len(data) > 0  # an end or a reset reads as empty

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            if not self._closed:
                try:
                    _raw_shutdown(self._sock)
                except Exception:  # a shutdown of an already-dead socket is harmless
                    pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.close()
            except Exception:
                pass

    def finish(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                _raw_shutdown(self._sock, socket.SHUT_WR)  # end the writing side
            except Exception:
                pass
        deadline = time.monotonic() + _DRAIN_SECONDS
        dropped = 0
        while dropped < _DRAIN_LIMIT:
            if self._aborted:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            try:
                self._sock.settimeout(min(_STEP, remaining))
                data = self._sock.recv(_PIECE)
            except (TimeoutError, ssl.SSLError, OSError):
                break
            if not data:
                break
            dropped += len(data)
        self.close()


def _is_length(value: str) -> bool:
    return _DIGITS.fullmatch(value) is not None


def _valid_trailer(line: bytes) -> bool:
    try:
        _parse_header_lines([line])
    except WireError:
        return False
    return True


class ResponseBody:
    complete: bool  # its exact end was read

    def __init__(self, conn: Conn, head: ResponseHead) -> None:
        self._conn = conn
        self.complete = False
        self._buf = bytearray()
        self._done = False
        self._broken = False
        self._remaining = 0
        self._trailer = 0
        self._state = "size"
        lengths = head.values("content-length")
        encodings = head.values("transfer-encoding")
        if head.status in (204, 304):
            self._mode = "empty"
            self.complete = True
            self._done = True
        elif len(encodings) == 1 and encodings[0].lower() == "chunked" and not lengths:
            self._mode = "chunked"
        elif len(lengths) == 1 and not encodings and _is_length(lengths[0]):
            self._mode = "length"
            self._remaining = int(lengths[0])
            if self._remaining == 0:
                self.complete = True
                self._done = True
        else:
            self._mode = "until"  # any other rule: read until the connection ends

    def read(self) -> bytes:
        if self._done or self._broken:
            return b""
        if self._mode == "length":
            return self._read_length()
        if self._mode == "chunked":
            return self._read_chunked()
        return self._read_until()

    def _pull(self) -> bool:
        try:
            self._buf += self._conn.read_some(_PIECE)
        except Gone:
            return False
        return True

    def _break(self) -> bytes:
        self._broken = True
        return b""

    def _read_length(self) -> bytes:
        try:
            data = self._conn.read_some(min(self._remaining, _PIECE))
        except Gone:
            self._done = True  # a cut body is never complete
            return b""
        self._remaining -= len(data)
        if self._remaining == 0:
            self.complete = True
            self._done = True
        return data

    def _read_until(self) -> bytes:
        try:
            return self._conn.read_some(_PIECE)
        except Gone:
            self._done = True
            return b""

    def _read_chunked(self) -> bytes:
        while True:
            if self._state == "size":
                nl = self._buf.find(b"\r\n")
                if nl == -1:
                    if len(self._buf) > 10:  # 8 hex digits plus CRLF at most
                        return self._break()
                    if not self._pull():
                        return self._break()
                    continue
                line = bytes(self._buf[:nl])
                del self._buf[: nl + 2]
                if _CHUNK_SIZE.fullmatch(line) is None:  # a sign, _, space or extension
                    return self._break()
                size = int(line, 16)
                if size == 0:
                    self._state = "trailer"
                    self._trailer = 0
                else:
                    self._remaining = size
                    self._state = "data"
                continue
            if self._state == "data":
                if not self._buf and not self._pull():
                    return self._break()
                take = min(self._remaining, len(self._buf), _PIECE)
                data = bytes(self._buf[:take])
                del self._buf[:take]
                self._remaining -= take
                if self._remaining == 0:
                    self._state = "data_crlf"
                return data
            if self._state == "data_crlf":
                while len(self._buf) < 2:
                    if not self._pull():
                        return self._break()
                if bytes(self._buf[:2]) != b"\r\n":  # a wrong or missing line end
                    return self._break()
                del self._buf[:2]
                self._state = "size"
                continue
            # trailer: lines by the header rules, at most MAX_HEAD together, then an empty line
            nl = self._buf.find(b"\r\n")
            if nl == -1:
                if len(self._buf) > MAX_HEAD:
                    return self._break()
                if not self._pull():
                    return self._break()
                continue
            line = bytes(self._buf[:nl])
            del self._buf[: nl + 2]
            self._trailer += nl + 2
            if self._trailer > MAX_HEAD:
                return self._break()
            if not line:
                self.complete = True
                self._done = True
                return b""
            if not _valid_trailer(line):
                return self._break()
