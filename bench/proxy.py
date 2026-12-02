"""Listener, checks and forwarding of the E4 proxy (plan ``2026-11-30-e4-proxy-server.md``,
Task 3; spec ``2026-11-30-e4-credential-proxy.md``, D1-D6).

One `Proxy` serves one open run on loopback. It accepts only what the policy allows, syncs a
reservation through the `Gate` before it forwards a request, and syncs the charge before the end
of the response reaches the client. The real key is held only here and in the upstream request's
header; it is never in a ``repr``, exception, log, report or thread name. The proxy is a TLS
*client* only: the hop from Claude Code is plain loopback HTTP.
"""

from __future__ import annotations

import errno
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Literal

from bench.budget import Budget, State
from bench.proxy_gate import Gate, HandOver, Refused, Ticket
from bench.proxy_meter import MAX_EVENT, Charge, Meter
from bench.proxy_policy import (
    MAX_BODY,
    Accepted,
    BodyRefused,
    Policy,
    check_body,
    reservation,
    short_names,
)
from bench.proxy_wire import (
    Conn,
    Gone,
    Head,
    ResponseBody,
    ResponseHead,
    Timeouts,
    WireError,
    body_length,
)

# refused under TLS: key logging, the trust store, and configs/providers that change trust or crypto
_TLS_ENV = ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF", "OPENSSL_MODULES")
_KEY = re.compile(r"sk-ant-api[A-Za-z0-9_-]+", re.ASCII)
_NAME_CAP = 1000  # at most this many distinct names in each observed/betas set

Failure = Literal["auth", "rate", "api", "other", "refused"]

# accept() errors that say nothing about the listener: it goes on (spec D1)
_RECOVERABLE = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in (
            "ECONNABORTED", "ECONNRESET", "EPROTO", "EPERM", "EINTR", "ENETDOWN", "ENOPROTOOPT",
            "EHOSTDOWN", "ENONET", "EHOSTUNREACH", "EOPNOTSUPP", "ENETUNREACH", "ETIMEDOUT",
            "WSAECONNABORTED", "WSAECONNRESET", "WSAENETDOWN", "WSAEHOSTDOWN", "WSAEHOSTUNREACH",
            "WSAENETUNREACH", "WSAETIMEDOUT",
        )
    )
    if code is not None
)  # fmt: skip

# hop-by-hop headers (removed in both directions)
_HOP = frozenset(
    {
        "connection", "keep-alive", "proxy-connection", "proxy-authenticate",
        "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
    }
)  # fmt: skip
# request headers the proxy never forwards (besides hop-by-hop, Connection-named and x-forwarded-*)
_REQ_DROP = _HOP | {"host", "content-length", "cookie", "forwarded", "x-api-key", "authorization",
                    "accept-encoding"}  # fmt: skip
# response headers the proxy never passes on (besides hop-by-hop and Connection-named)
_RESP_DROP = _HOP | {"content-length", "set-cookie", "anthropic-organization-id",
                     "anthropic-workspace-id"}  # fmt: skip

_PHRASE = {
    400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
    411: "Length Required", 413: "Payload Too Large", 502: "Bad Gateway",
    503: "Service Unavailable", 504: "Gateway Timeout",
}  # fmt: skip
_ERRTYPE = {
    400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
    404: "not_found_error", 411: "invalid_request_error", 413: "request_too_large",
    502: "api_error", 503: "api_error", 504: "timeout_error",
}  # fmt: skip
# a fixed message per local-answer case; it never quotes the request
_MESSAGES = {
    "token": "invalid x-api-key",
    "host": "unexpected Host header",
    "route": "unknown route",
    "framing": "invalid request framing",
    "limit": "Overloaded",
    "down": "upstream error",
    "revoked": "invalid x-api-key",
    "ended": "the run has ended",
    "probe": "Not Found",
    "upstream": "upstream error",
    "timeout": "upstream timeout",
}


class StartFailed(Exception):
    """The listener could not start. No text."""


@dataclass(frozen=True)
class Upstream:
    host: str = "api.anthropic.com"
    port: int = 443
    tls: bool = True  # False only for a fake upstream on 127.0.0.1


@dataclass(frozen=True)
class Limits:  # all limits of D3 and D4, with the spec's values as defaults
    connections: int = 32
    waiting: int = 8
    in_flight: int = 4
    count_tokens: int = 2
    body_memory: int = 128 * 1024 * 1024
    max_event: int = MAX_EVENT  # = 16 MiB; more held-back bytes abort the client
    connect: float = 30.0
    read: float = 600.0
    wire: Timeouts = field(default_factory=Timeouts)


@dataclass(frozen=True)
class Observed:  # what record mode saw; at most _NAME_CAP names in each set
    fields: frozenset[str]
    tool_types: frozenset[str]
    content_types: frozenset[str]
    context_edits: frozenset[str]
    refused_models: frozenset[str]
    largest_expanded: int
    overflow: bool  # a set was full


@dataclass(frozen=True)
class ProxyReport:
    run_id: str
    known: int
    estimated: int
    cap_hit: bool
    cut_off: str | None
    stops: tuple[str, ...]  # in the order of the journal
    requests: int  # /v1/messages requests that were sent
    successes: int  # of these, with a 2xx status
    last_failure: Failure | None  # before the revocation, ordered by the end of each response
    refusals: dict[str, int]
    probes: int
    charges: dict[str, int]  # how many settles with each reason
    betas: frozenset[str]  # at most _NAME_CAP
    betas_overflow: bool
    observed: Observed | None  # record mode only
    models: frozenset[str] = frozenset()  # models forwarded (priced); at most _NAME_CAP
    models_overflow: bool = False


class _ConnectFailed(Exception):
    """An upstream connect/handshake failure. No text (holds only a timeout flag)."""

    def __init__(self, *, timeout: bool) -> None:
        super().__init__()
        self.timeout = timeout


class _LocalAnswer(Exception):
    """A client-caused refusal: answer with ``status``/``case`` and close. No text."""

    def __init__(
        self,
        status: int,
        case: str,
        *,
        errtype: str | None = None,
        retry_false: bool = True,
        counts: bool = True,
        path: str | None = None,
    ) -> None:
        super().__init__()
        self.status = status
        self.case = case
        self.errtype = errtype or _ERRTYPE.get(status, "api_error")
        self.retry_false = retry_false
        self.counts = counts  # True: a refusal counted by `case` while the run is live
        self.path = path  # the request path, if known, for last_failure


class _ClosedQuietly(Exception):
    """Close the connection without an answer (gone, revoked state for an in-flight send)."""


@dataclass
class _Live:
    kind: str  # "messages" | "count_tokens"
    client: Conn
    upstream: Conn


@dataclass
class _Req:
    """Mutable per-request bookkeeping, for the internal-error path."""

    token_ok: bool = False
    head: Head | None = None
    ticket: Ticket | None = None
    client_sent: bool = False  # any response byte was sent to the client
    mem: int = 0  # body memory reserved and not yet released
    ct_slot: bool = False  # a count_tokens slot is held


class Proxy:
    url: str  # http://host.docker.internal:<port>
    port: int
    run_token: str
    failed: threading.Event  # the gate's: the journal failed, so the hand-over starts

    def __init__(
        self,
        budget: Budget,
        budget_id: str,
        run_id: str,
        policy: Policy,
        key: str,
        *,
        upstream: Upstream = Upstream(),
        limits: Limits = Limits(),
    ) -> None:
        if _KEY.fullmatch(key) is None:  # full-string match; any other byte, CR or LF included
            raise ValueError("the key is not a well-formed API key")
        if upstream.tls:
            for name in _TLS_ENV:
                if name in os.environ:
                    raise ValueError(name)  # only the variable's name, never a value
        elif upstream.host != "127.0.0.1":
            raise ValueError("a plain upstream must be 127.0.0.1")
        self._key = key
        self._run_id = run_id
        self._policy = policy
        self._upstream = upstream
        self._limits = limits
        self._record = policy.fields is None
        self._context: ssl.SSLContext | None = None
        if upstream.tls:
            ctx = ssl.create_default_context()
            # keylog_filename=None is defence-in-depth only: OpenSSL honours SSLKEYLOGFILE
            # itself (verified), so the real guard is the env refusal above. (stub types it str)
            ctx.keylog_filename = None  # type: ignore[assignment]
            self._context = ctx
        self.run_token = "tsb-run-" + secrets.token_urlsafe(32)  # D2: must not imitate a key
        self._gate = Gate(
            budget, budget_id, run_id, in_flight=limits.in_flight, waiting=limits.waiting
        )
        self.failed = self._gate.failed
        self.port = 0
        self.url = ""
        self._upstream_timeouts = replace(limits.wire, idle=limits.read)

        # --- listener and threads
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._watch_thread: threading.Thread | None = None
        self._shutdown = threading.Event()  # the accept loop and watcher stop
        self._serve_threads: set[threading.Thread] = set()

        # --- the connection registry (one lock)
        self._reg_lock = threading.Lock()
        self._clients: set[Conn] = set()  # every accepted client Conn being served
        self._live: dict[int, _Live] = {}  # id(_Live) -> registered forwarding entry
        self._closing = False  # set by close(): sending step 3 refuses

        # --- resource accounting
        self._mem_lock = threading.Lock()
        self._mem_used = 0
        self._ct_lock = threading.Lock()
        self._ct_in_flight = 0
        self._body_lock = threading.Lock()  # one body is checked at a time (D3)

        # --- counters and charges
        self._stats_lock = threading.Lock()
        self._refusals: dict[str, int] = {}
        self._probes = 0
        self._requests = 0
        self._successes = 0
        self._last_failure: Failure | None = None
        self._betas: set[str] = set()
        self._betas_overflow = False
        self._models: set[str] = set()  # models forwarded (priced); under _stats_lock
        self._models_overflow = False
        self._revoked = threading.Event()  # nothing is counted toward last_failure after it

        self._charge_lock = threading.Lock()  # serialises my settles and gate.finish
        self._charges: dict[str, int] = {}
        self._open_tickets: set[str] = set()  # request_ids admitted and not yet settled by me

        # --- record mode
        self._obs: dict[str, set[str]] = {
            k: set()
            for k in (
                "fields",
                "tool_types",
                "content_types",
                "context_edits",
                "refused_models",
            )  # fmt: skip
        }
        self._obs_overflow = False
        self._largest_expanded = 0

        # --- close bookkeeping
        self._close_lock = threading.Lock()
        self._report: ProxyReport | None = None
        self._close_error: BaseException | None = None

    def __repr__(self) -> str:
        return f"<Proxy run={self._run_id!r} port={self.port}>"  # holds neither secret

    # --- lifecycle ----------------------------------------------------------------------------

    def start(self) -> None:
        """Bind loopback and start accepting. `StartFailed` on any failure (no text, no chain)."""
        listener: socket.socket | None = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(min(self._limits.connections, 128))
            self.port = listener.getsockname()[1]
            self.url = f"http://host.docker.internal:{self.port}"
            self._listener = listener
            self._watch_thread = threading.Thread(target=self._watch, name="tsb-proxy", daemon=True)
            self._watch_thread.start()
            self._accept_thread = threading.Thread(
                target=self._accept_loop, name="tsb-proxy", daemon=True
            )
            self._accept_thread.start()
        except Exception:
            self._shutdown.set()
            if listener is not None:
                _shut(listener)
            self._gate.internal()  # records one internal stop
            raise StartFailed from None

    def revoke(self) -> None:
        """Revoke the run and abort every count_tokens connection. Idempotent."""
        self._revoked.set()
        self._gate.revoke()
        with self._reg_lock:
            self._abort_kind("count_tokens")

    def internal(self) -> None:
        """Record one internal stop for this run (idempotent); used by the backend when it routes
        a listener/secret failure it detected. A no-op once the journal is down or finished."""
        self._gate.internal()

    def close(self, drain: float = 120.0) -> ProxyReport:
        """Revoke, drain the open tickets, settle the rest, close, and return the report.
        `HandOver` if the journal is or goes down."""
        with self._close_lock:
            if self._report is not None:
                return self._report
            if self._close_error is not None:
                raise self._close_error
            try:
                self._report = self._do_close(drain)
                return self._report
            except BaseException as exc:
                self._close_error = exc
                raise

    def _do_close(self, drain: float) -> ProxyReport:
        self.revoke()
        self._gate.drain(drain)  # False at once if down; otherwise waits for the open tickets
        with self._reg_lock:
            self._closing = True
            self._abort_kind(None)  # abort all registered connections
        handover = False
        state: State | None = None
        try:
            with self._charge_lock:
                state = self._gate.finish()
                drained = len(self._open_tickets)
                if drained:
                    self._charges["drain"] = self._charges.get("drain", 0) + drained
                self._open_tickets.clear()
        except HandOver:
            handover = True
        finally:
            self._shutdown.set()
            with self._reg_lock:
                for conn in list(self._clients):
                    conn.abort()
                for live in list(self._live.values()):
                    live.upstream.abort()
            if self._listener is not None:
                _shut(self._listener)
            self._join_threads(5.0)
        if handover or state is None:
            raise HandOver()
        return self._build_report(state)

    def _join_threads(self, budget: float) -> None:
        deadline = time.monotonic() + budget
        threads = [self._accept_thread, self._watch_thread]
        with self._reg_lock:
            threads.extend(self._serve_threads)
        for thread in threads:
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    # --- the watcher (a journal failure) ------------------------------------------------------

    def _watch(self) -> None:
        while not self._shutdown.is_set():
            if self.failed.wait(0.05):
                with self._reg_lock:
                    self._abort_kind("count_tokens")
                return

    # --- the accept loop ----------------------------------------------------------------------

    def _accept_loop(self) -> None:
        listener = self._listener
        assert listener is not None
        while not self._shutdown.is_set():
            try:
                raw, _ = listener.accept()
            except OSError as exc:
                if self._shutdown.is_set():
                    return
                if exc.errno in _RECOVERABLE:
                    continue
                self._gate.internal()  # any other accept error is an internal error
                return
            try:
                self._admit_connection(raw)
            except Exception:
                _shut(raw)
                self._gate.internal()  # a thread that cannot start is an internal error
                return

    def _admit_connection(self, raw: socket.socket) -> None:
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            _shut(raw)  # a set-up error closes only that socket
            return
        conn = Conn(raw, self._limits.wire)
        thread = threading.Thread(target=self._serve, args=(conn,), name="tsb-proxy", daemon=True)
        with self._reg_lock:
            if self._closing or len(self._clients) >= self._limits.connections:
                conn.close()  # above the limit, or closing: closed at once and unread
                return
            self._clients.add(conn)
            self._serve_threads.add(thread)
        try:
            thread.start()
        except Exception:
            # a thread-start failure leaves no lingering registry entry (`_serve` never runs)
            with self._reg_lock:
                self._clients.discard(conn)
                self._serve_threads.discard(thread)
            conn.close()
            raise

    def _serve(self, conn: Conn) -> None:
        try:
            while self._serve_one(conn):
                pass
        except BaseException:
            pass  # a connection thread never ends with a traceback on stderr
        finally:
            conn.close()
            with self._reg_lock:
                self._clients.discard(conn)
                self._serve_threads.discard(threading.current_thread())

    # --- one request --------------------------------------------------------------------------

    def _serve_one(self, conn: Conn) -> bool:
        """Handle one request. Returns True to keep the connection alive for the next one."""
        req = _Req()
        try:
            return self._process(conn, req)
        except _ClosedQuietly:
            return False
        except _LocalAnswer as ans:
            self._deliver(conn, req, ans)
            return False
        except _ConnectFailed as fail:
            self._on_connect_failed(conn, req, fail)
            return False
        except (WireError, Gone):
            return False  # the client caused it: just close
        except MemoryError:
            # reading or sending a body ran out of memory: a limit answer, never internal
            self._settle_internal_ticket(req, transport=True)
            if not req.client_sent:
                self._deliver(conn, req, _LocalAnswer(503, "limit", errtype="overloaded_error",
                                                      retry_false=False, counts=False))  # fmt: skip
            else:
                conn.abort()
            return False
        except Exception:
            self._on_internal_error(conn, req)
            return False
        finally:
            self._release_mem(req)
            self._release_ct(req)

    def _process(self, conn: Conn, req: _Req) -> bool:
        try:
            head = conn.read_head()
        except WireError as exc:
            # a malformed head has no path: it counts for refusals only, if the run is live
            raise _LocalAnswer(exc.status, "framing") from None
        if head is None:
            raise _ClosedQuietly  # a clean end before the first byte
        req.head = head
        path = head.target.split("?", 1)[0]
        query = head.target.split("?", 1)[1] if "?" in head.target else ""

        # 1. probe
        if (head.method == "HEAD" and path == "/api/hello") or (
            head.method == "GET" and path == "/v1/models"
        ):
            with self._stats_lock:
                self._probes += 1
            self._answer(conn, 404, "not_found_error", _MESSAGES["probe"], retry_false=True,
                         head=head.method == "HEAD")  # fmt: skip
            return False

        # 2. token
        if not self._token_ok(head):
            raise _LocalAnswer(401, "token", path=path)
        req.token_ok = True
        state = self._gate.status()
        if state == "down":
            raise _LocalAnswer(503, "down", counts=False)  # valid token after a journal failure
        if state == "revoked":
            raise _LocalAnswer(401, "revoked", counts=False)

        # 3. host
        hosts = head.values("host")
        if hosts != [f"host.docker.internal:{self.port}"]:
            raise _LocalAnswer(403, "host", path=path)

        # 4. route + the gate's state
        count_tokens = path == "/v1/messages/count_tokens"
        if not (head.method == "POST" and path in ("/v1/messages", "/v1/messages/count_tokens")):
            raise _LocalAnswer(404, "route", path=path)
        if query not in ("", "beta=true"):
            raise _LocalAnswer(404, "route", path=path)
        self._check_state(count_tokens)

        # 5. framing
        try:
            length = body_length(head, MAX_BODY)
        except WireError as exc:
            self._check_state(count_tokens)  # a gate state always wins over a later local answer
            raise _LocalAnswer(exc.status, "framing", path=path) from None

        # 6. memory
        if not self._reserve_mem(req, length):
            self._check_state(count_tokens)  # a gate state wins over a memory limit
            raise _LocalAnswer(503, "limit", errtype="overloaded_error", retry_false=False,
                               path=path)  # fmt: skip

        # 7. body
        body = conn.read_body(length)
        self._check_state(count_tokens)  # a state that arrived during the body read wins
        accepted = self._check_body(body, count_tokens=count_tokens, path=path)
        self._record_betas(head)  # recorded only for accepted bodies

        # 8. admission / count_tokens slot, then forwarding
        if count_tokens:
            if not self._take_ct(req):
                self._check_state(count_tokens)  # a gate state wins over the count_tokens limit
                raise _LocalAnswer(503, "limit", errtype="overloaded_error", retry_false=False,
                                   path=path)  # fmt: skip
            return self._forward(conn, req, head, body, model=accepted.model, ticket=None,
                                 count_tokens=True)  # fmt: skip
        amount = reservation(
            self._policy, accepted.model, body_bytes=len(body), expanded=accepted.expanded,
            media=accepted.media, max_tokens=_as_int(accepted.max_tokens),
        )  # fmt: skip
        try:
            ticket = self._gate.admit(accepted.model, amount, conn.alive)
        except Refused as refused:
            raise self._refused_answer(refused.why, path) from None
        req.ticket = ticket
        with self._charge_lock:
            self._open_tickets.add(ticket.request_id)
        return self._forward(conn, req, head, body, model=accepted.model, ticket=ticket,
                             count_tokens=False)  # fmt: skip

    # --- checks -------------------------------------------------------------------------------

    def _token_ok(self, head: Head) -> bool:
        xs = head.values("x-api-key")
        auths = head.values("authorization")
        if len(xs) > 1 or len(auths) > 1:  # each token header at most once
            return False
        presented: list[str] = []
        if xs:
            presented.append(xs[0])
        if auths:
            value = auths[0]
            if not value.startswith("Bearer "):
                return False
            presented.append(value[len("Bearer ") :])
        if not presented:
            return False
        want = self.run_token.encode("ascii")
        return all(hmac.compare_digest(p.encode("latin-1"), want) for p in presented)

    def _check_state(self, count_tokens: bool) -> None:
        if count_tokens:
            state = self._gate.status()
            if state is not None:
                raise self._refused_answer(state, None)
            return
        try:
            self._gate.check()
        except Refused as refused:
            raise self._refused_answer(refused.why, None) from None

    def _refused_answer(self, why: str, path: str | None) -> _LocalAnswer:
        """Map a gate `Refused`/`status` to a local answer. A gate state is never counted and
        never a ``limit`` (so it keeps ``x-should-retry: false``)."""
        if why in ("down", "internal"):
            return _LocalAnswer(503, "down", counts=False)
        if why == "revoked":
            return _LocalAnswer(401, "revoked", counts=False)
        if why == "ended":
            return _LocalAnswer(400, "ended", counts=False)
        if why == "busy":
            return _LocalAnswer(503, "limit", errtype="overloaded_error", retry_false=False,
                                counts=False, path=path)  # fmt: skip
        # "gone": the client disconnected while waiting; just close
        raise _ClosedQuietly

    def _check_body(self, body: bytes, *, count_tokens: bool, path: str) -> Accepted:
        with self._body_lock:
            try:
                accepted = check_body(self._policy, body, count_tokens=count_tokens)
            except BodyRefused as refused:
                if self._record and refused.reason == "model" and refused.model is not None:
                    self._observe_refused_model(refused.model)
                raise _LocalAnswer(400, refused.reason, path=path) from None
            if self._record:
                self._observe(accepted)
            return accepted

    # --- memory and count_tokens accounting ---------------------------------------------------

    def _reserve_mem(self, req: _Req, length: int) -> bool:
        with self._mem_lock:
            if self._mem_used + length > self._limits.body_memory:
                return False
            self._mem_used += length
        req.mem = length
        return True

    def _release_mem(self, req: _Req) -> None:
        if req.mem:
            with self._mem_lock:
                self._mem_used -= req.mem
            req.mem = 0

    def _take_ct(self, req: _Req) -> bool:
        with self._ct_lock:
            if self._ct_in_flight >= self._limits.count_tokens:
                return False
            self._ct_in_flight += 1
        req.ct_slot = True
        return True

    def _release_ct(self, req: _Req) -> None:
        if req.ct_slot:
            with self._ct_lock:
                self._ct_in_flight -= 1
            req.ct_slot = False

    # --- forwarding ---------------------------------------------------------------------------

    def _forward(self, conn: Conn, req: _Req, head: Head, body: bytes, *, model: str,
                 ticket: Ticket | None, count_tokens: bool) -> bool:  # fmt: skip
        upstream = self._connect()  # step 1 (after admission); its own thread owns the socket
        try:
            if ticket is not None:  # step 2
                try:
                    self._gate.start(ticket)
                except Refused:
                    self._settle(ticket, None, "transport")  # transport: estimate >= reservation
                    raise _ClosedQuietly from None
            kind = "count_tokens" if count_tokens else "messages"
            live = _Live(kind, conn, upstream)
            with self._reg_lock:  # step 3
                if self._closing or (count_tokens and self._gate.status() is not None):
                    if ticket is not None:
                        self._settle(ticket, None, "transport")
                    raise _ClosedQuietly
                self._live[id(live)] = live
            try:
                self._release_mem(req)  # the body was accepted and is about to be sent
                try:
                    self._send_request(upstream, head, body)  # step 4 (adds the key)
                except (WireError, Gone) as exc:  # the upstream dropped before we finished sending
                    return self._before_headers_failure(conn, ticket, exc)
                if ticket is not None:
                    with self._stats_lock:
                        self._requests += 1
                    self._record_model(model)
                    return self._relay_messages(conn, req, upstream, ticket, head, model)
                return self._relay_count_tokens(conn, req, upstream, head)
            finally:
                with self._reg_lock:
                    self._live.pop(id(live), None)
        finally:
            upstream.close()

    def _connect(self) -> Conn:
        up = self._upstream
        if self._context is not None and any(name in os.environ for name in _TLS_ENV):
            # a key-logging env that appeared after construction: never hand over the key
            raise _ConnectFailed(timeout=False)
        try:
            infos = socket.getaddrinfo(up.host, up.port, type=socket.SOCK_STREAM)
        except OSError:
            raise _ConnectFailed(timeout=False) from None
        # the OS owns the name-lookup time; the connect budget starts after it (plan D4)
        deadline = time.monotonic() + self._limits.connect
        timed_out = False
        for family, socktype, proto, _canon, sockaddr in infos:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _ConnectFailed(timeout=True)
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(remaining)
                sock.connect(sockaddr)
                if self._context is not None:
                    sock.settimeout(max(0.0, deadline - time.monotonic()))
                    sock = self._context.wrap_socket(sock, server_hostname=up.host)
                return Conn(sock, self._upstream_timeouts)
            except TimeoutError:
                timed_out = True
                _close(sock)
            except OSError:
                _close(sock)
        raise _ConnectFailed(timeout=timed_out)

    def _send_request(self, upstream: Conn, head: Head, body: bytes) -> None:
        up = self._upstream
        if up.tls and up.port == 443:
            host_header = up.host
        else:
            host_header = f"{up.host}:{up.port}"
        named = _connection_named(head.values("connection"))
        lines = [f"{head.method} {head.target} HTTP/1.1"]
        for name, value in head.headers:
            low = name.lower()
            if low in _REQ_DROP or low.startswith("x-forwarded-") or low in named:
                continue
            lines.append(f"{name}: {value}")
        lines.append(f"Host: {host_header}")
        lines.append(f"Content-Length: {len(body)}")
        lines.append(f"x-api-key: {self._key}")
        lines.append("Accept-Encoding: identity")
        lines.append("Connection: close")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
        upstream.send(raw)

    # --- relaying a /v1/messages response -----------------------------------------------------

    def _before_headers_failure(self, conn: Conn, ticket: Ticket | None, exc: Exception) -> bool:
        """A transport failure before any response head (a send or read error). A 502, or a 504
        for a timeout, after settling a messages ticket as a transport charge."""
        timeout = isinstance(exc, Gone) and exc.timeout
        if ticket is not None:
            ok = self._settle(ticket, None, "transport")
            self._record_end(None, complete=False, error_event=False)
            if not ok:
                conn.abort()
                return False
        status, case = (504, "timeout") if timeout else (502, "upstream")
        self._answer(conn, status, _ERRTYPE[status], _MESSAGES[case], retry_false=False)
        return False

    def _relay_messages(self, conn: Conn, req: _Req, upstream: Conn, ticket: Ticket,
                        req_head: Head, model: str) -> bool:  # fmt: skip
        close_after = _wants_close(req_head)
        try:
            head = upstream.read_response()  # step 1
        except (WireError, Gone) as exc:  # a transport failure before the headers
            return self._before_headers_failure(conn, ticket, exc)
        ctypes = head.values("content-type")
        cencs = head.values("content-encoding")
        multiple = len(ctypes) > 1 or len(cencs) > 1
        meter = Meter(
            self._policy.models[model],
            model,
            ticket.amount,
            status=head.status,
            content_type=ctypes[0] if len(ctypes) == 1 else None,
            content_encoding="multiple" if multiple else (cencs[0] if cencs else None),
        )
        body = ResponseBody(upstream, head)
        has_body = head.status not in (204, 304)
        resp_head = self._response_head(head, has_body=has_body, close=close_after)
        sent = 0
        read_total = 0
        head_sent = False
        pending = bytearray()
        client_dead = False
        while True:
            chunk = body.read()
            if not chunk:
                break
            read_total += len(chunk)
            allowed = meter.feed(chunk)
            if client_dead:
                continue
            pending += chunk
            if not head_sent:
                head_sent = self._send_client(conn, req, resp_head)
                client_dead = not head_sent
                if client_dead:
                    continue
            can = allowed - sent
            if can > 0:
                piece = bytes(pending[:can])
                del pending[:can]
                sent += can
                if not self._send_client(conn, req, _chunk(piece)):
                    client_dead = True
                    continue
            if read_total - sent > self._limits.max_event:
                conn.abort()
                client_dead = True
                pending = bytearray()
        charge = meter.finish(complete=body.complete)
        ok = self._settle(ticket, charge, None)
        self._record_end(head.status, complete=body.complete, error_event=charge.error_event)
        if ok and body.complete and not client_dead:
            if not head_sent:
                client_dead = not self._send_client(conn, req, resp_head)
            if has_body and not client_dead:
                if pending:
                    self._send_client(conn, req, _chunk(bytes(pending)))
                self._send_client(conn, req, b"0\r\n\r\n")
            return not close_after and not client_dead
        if not client_dead:
            conn.abort()
        return False

    def _relay_count_tokens(self, conn: Conn, req: _Req, upstream: Conn, req_head: Head) -> bool:
        close_after = _wants_close(req_head)
        try:
            head = upstream.read_response()
        except (WireError, Gone) as exc:
            return self._before_headers_failure(conn, None, exc)
        body = ResponseBody(upstream, head)
        has_body = head.status not in (204, 304)
        resp_head = self._response_head(head, has_body=has_body, close=close_after)
        head_sent = False
        client_dead = False
        while True:
            chunk = body.read()
            if not chunk:
                break
            if client_dead:
                continue
            if not head_sent:
                head_sent = self._send_client(conn, req, resp_head)
                client_dead = not head_sent
                if client_dead:
                    continue
            if not self._send_client(conn, req, _chunk(chunk)):
                client_dead = True
        if body.complete and not client_dead:
            if not head_sent:
                client_dead = not self._send_client(conn, req, resp_head)
            if has_body and not client_dead:
                self._send_client(conn, req, b"0\r\n\r\n")
            return not close_after and not client_dead
        if not client_dead:
            conn.abort()
        return False

    # --- response head and client sends -------------------------------------------------------

    def _response_head(self, head: ResponseHead, *, has_body: bool, close: bool) -> bytes:
        named = _connection_named(head.values("connection"))
        reason = head.reason  # the upstream's reason (blank if unprintable); never a canned one
        lines = [f"HTTP/1.1 {head.status} {reason}".rstrip()]
        for name, value in head.headers:
            low = name.lower()
            if low in _RESP_DROP or low in named:
                continue
            lines.append(f"{name}: {value}")
        if has_body:
            lines.append("Transfer-Encoding: chunked")
        if close:
            lines.append("Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    def _send_client(self, conn: Conn, req: _Req, data: bytes) -> bool:
        """Send ``data`` to the client; return False if the client is gone."""
        try:
            conn.send(data)
        except Gone:
            return False
        req.client_sent = True
        return True

    # --- settles, counters and the report -----------------------------------------------------

    def _settle(self, ticket: Ticket, charge: Charge | None, reason: str | None) -> bool:
        with self._charge_lock:
            key: str
            if charge is not None:
                ok = self._gate.settle(ticket, charge)
                key = charge.reason
            else:
                assert reason is not None
                ok = self._gate.settle_unknown(
                    ticket, "internal" if reason == "internal" else "transport"
                )
                key = reason
            if ok:
                self._charges[key] = self._charges.get(key, 0) + 1
                self._open_tickets.discard(ticket.request_id)
            return ok

    def _record_end(self, status: int | None, *, complete: bool, error_event: bool) -> None:
        with self._stats_lock:
            if status is not None and 200 <= status <= 299:
                self._successes += 1
            klass = _classify(status, complete=complete, error_event=error_event)
            if klass is not None and not self._revoked.is_set():
                self._last_failure = klass

    def _record_refusal(self, case: str, path: str | None) -> None:
        if self._gate.status() is not None:
            return  # not counted after a cap_hit, cut_off, stop, internal error or failure
        with self._stats_lock:
            self._refusals[case] = self._refusals.get(case, 0) + 1
            if path == "/v1/messages" and not self._revoked.is_set():
                self._last_failure = "refused"

    def _build_report(self, state: State) -> ProxyReport:
        run = state.runs[self._run_id]
        observed = None
        if self._record:
            observed = Observed(
                fields=frozenset(self._obs["fields"]),
                tool_types=frozenset(self._obs["tool_types"]),
                content_types=frozenset(self._obs["content_types"]),
                context_edits=frozenset(self._obs["context_edits"]),
                refused_models=frozenset(self._obs["refused_models"]),
                largest_expanded=self._largest_expanded,
                overflow=self._obs_overflow,
            )
        with self._stats_lock, self._charge_lock:
            return ProxyReport(
                run_id=self._run_id,
                known=run.known,
                estimated=run.estimated,
                cap_hit=run.cap_hit,
                cut_off=run.cut_off,
                stops=tuple(run.stops),
                requests=self._requests,
                successes=self._successes,
                last_failure=self._last_failure,
                refusals=dict(self._refusals),
                probes=self._probes,
                charges=dict(self._charges),
                betas=frozenset(self._betas),
                betas_overflow=self._betas_overflow,
                observed=observed,
                models=frozenset(self._models),
                models_overflow=self._models_overflow,
            )

    # --- record mode and betas ----------------------------------------------------------------

    def _observe(self, accepted: Accepted) -> None:
        self._add_names("fields", accepted.fields)
        self._add_names("tool_types", accepted.tool_types)
        self._add_names("content_types", accepted.content_types)
        self._add_names("context_edits", accepted.context_edits)
        self._largest_expanded = max(self._largest_expanded, accepted.expanded)

    def _observe_refused_model(self, model: str) -> None:
        self._add_names("refused_models", (model,))

    def _add_names(self, which: str, names: Iterable[str]) -> None:
        bucket = self._obs[which]
        for name in names:
            if name in bucket:
                continue
            if len(bucket) >= _NAME_CAP:
                self._obs_overflow = True
                continue
            bucket.add(name)

    def _record_model(self, model: str) -> None:
        """Note a model the proxy forwarded (priced), bounded by `_NAME_CAP` like the betas."""
        with self._stats_lock:
            if model in self._models:
                return
            if len(self._models) >= _NAME_CAP:
                self._models_overflow = True
                return
            self._models.add(model)

    def _record_betas(self, head: Head) -> None:
        names: list[str] = []
        for value in head.values("anthropic-beta"):
            for part in value.split(","):
                part = part.strip()
                if part:
                    names.append(part)
        if not names:
            return
        with self._stats_lock:
            for name in short_names(names):
                if name in self._betas:
                    continue
                if len(self._betas) >= _NAME_CAP:
                    self._betas_overflow = True
                    continue
                self._betas.add(name)

    # --- registry and error paths -------------------------------------------------------------

    def _abort_kind(self, kind: str | None) -> None:
        """Abort client and upstream of registered connections (caller holds the registry lock).
        ``kind`` None means all of them."""
        for live in list(self._live.values()):
            if kind is None or live.kind == kind:
                live.client.abort()
                live.upstream.abort()

    def _deliver(self, conn: Conn, req: _Req, ans: _LocalAnswer) -> None:
        # count the refusal *before* answering, so a client that reads the answer and then forces a
        # revoke cannot race the counter into the revoked state (the refusal happened while live).
        if ans.counts:
            self._record_refusal(ans.case, ans.path)
        head_only = req.head is not None and req.head.method == "HEAD"
        self._answer(conn, ans.status, ans.errtype, _MESSAGES.get(ans.case, "error"),
                     retry_false=ans.retry_false, head=head_only)  # fmt: skip

    def _on_connect_failed(self, conn: Conn, req: _Req, fail: _ConnectFailed) -> None:
        if req.ticket is not None:
            self._settle(req.ticket, None, "transport")
            self._record_end(None, complete=False, error_event=False)
            status, case = (504, "timeout") if fail.timeout else (502, "upstream")
            self._answer(conn, status, _ERRTYPE[status], _MESSAGES[case], retry_false=False)
        else:  # count_tokens
            status, case = (504, "timeout") if fail.timeout else (502, "upstream")
            self._answer(conn, status, _ERRTYPE[status], _MESSAGES[case], retry_false=False)

    def _on_internal_error(self, conn: Conn, req: _Req) -> None:
        self._gate.internal()
        self._settle_internal_ticket(req, transport=False)
        if not req.token_ok or req.client_sent:
            if req.client_sent:
                conn.abort()
            # before the token check: just close (finally closes it)
            return
        self._answer(conn, 503, "api_error", _MESSAGES["down"], retry_false=True)

    def _settle_internal_ticket(self, req: _Req, *, transport: bool) -> None:
        if req.ticket is not None:
            self._settle(req.ticket, None, "transport" if transport else "internal")

    # --- a local answer -----------------------------------------------------------------------

    def _answer(self, conn: Conn, status: int, errtype: str, message: str, *,
                retry_false: bool, head: bool = False) -> None:  # fmt: skip
        if head:
            body = b""
        else:
            body = json.dumps(
                {"type": "error", "error": {"type": errtype, "message": message}}
            ).encode("utf-8")
        reason = _PHRASE.get(status, "")
        lines = [f"HTTP/1.1 {status} {reason}".rstrip(), f"Content-Length: {len(body)}"]
        if body:
            lines.append("Content-Type: application/json")
        lines.append("Connection: close")
        if retry_false:
            lines.append("x-should-retry: false")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body
        try:
            conn.send(raw)
        except Gone:
            pass
        conn.finish()


def _classify(status: int | None, *, complete: bool, error_event: bool) -> Failure | None:
    if status is None:  # a transport failure before the headers
        return "api"
    if 200 <= status <= 299:
        if not complete or error_event:
            return "api"
        return None
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate"
    if 500 <= status <= 599:
        return "api"
    return "other"


def _wants_close(head: Head) -> bool:
    return "close" in _connection_named(head.values("connection"))


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


def _as_int(value: int | None) -> int:
    assert value is not None  # /v1/messages always has an int max_tokens (check_body guarantees)
    return value


def _connection_named(values: list[str]) -> set[str]:
    named: set[str] = set()
    for value in values:
        for token in value.split(","):
            token = token.strip().lower()
            if token:
                named.add(token)
    return named


def _shut(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass
    _close(sock)


def _close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass
