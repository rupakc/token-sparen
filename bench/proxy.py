"""Listener, checks and forwarding of the E4 proxy (plan ``2026-11-30-e4-proxy-server.md``,
Task 3; spec ``2026-11-30-e4-credential-proxy.md``, D1-D6).

One `Proxy` serves one open run on loopback. It accepts only what the policy allows, syncs a
reservation through the `Gate` before it forwards a request, and syncs the charge before the end
of the response reaches the client. The real key is held only here and in the upstream request's
header; it is never in a ``repr``, exception, log, report or thread name. The proxy is a TLS
*client* only: the hop from Claude Code is plain loopback HTTP.
"""

from __future__ import annotations

import os
import re
import secrets
import ssl
import threading
from dataclasses import dataclass, field, replace
from typing import Literal

from bench.budget import Budget
from bench.proxy_gate import Gate
from bench.proxy_meter import MAX_EVENT
from bench.proxy_policy import Policy
from bench.proxy_wire import Timeouts

# refused under TLS: key logging, the trust store, and configs/providers that change trust or crypto
_TLS_ENV = ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "OPENSSL_CONF", "OPENSSL_MODULES")
_KEY = re.compile(r"sk-ant-api[A-Za-z0-9_-]+", re.ASCII)
_NAME_CAP = 1000  # at most this many distinct names in each observed/betas set

Failure = Literal["auth", "rate", "api", "other", "refused"]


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
            # never log TLS keys (None disables it; the stub types this as str, hence the ignore)
            ctx.keylog_filename = None  # type: ignore[assignment]
            self._context = ctx
        self.run_token = secrets.token_urlsafe(32)
        self._gate = Gate(
            budget, budget_id, run_id, in_flight=limits.in_flight, waiting=limits.waiting
        )
        self.failed = self._gate.failed
        self.port = 0
        self.url = ""
        self._upstream_timeouts = replace(limits.wire, idle=limits.read)

    def __repr__(self) -> str:
        return f"<Proxy run={self._run_id!r} port={self.port}>"  # holds neither secret

    def start(self) -> None:
        """Bind loopback and start accepting. `StartFailed` on any failure (no text, no chain)."""
        raise NotImplementedError

    def revoke(self) -> None:
        """Revoke the run and abort every count_tokens connection. Idempotent."""
        raise NotImplementedError

    def close(self, drain: float = 120.0) -> ProxyReport:
        """Revoke, drain the open tickets, settle the rest, close, and return the report.
        `HandOver` if the journal is or goes down."""
        raise NotImplementedError
