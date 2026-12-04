"""Per-run proxy factory (D1): open a run in the journal and a loopback listener, as one session.

The factory holds the real key in memory. It only ever hands the key to the `Proxy` (which sends
it to the upstream) and exposes it as `ProxySession.secret` for the backend's in-memory leak scan.
It never writes, logs or reprs the key.

`close()` does **not** write ``run_close``: the backend (or crash recovery) writes any leak stop
and then ``run_close``, through the module helpers `write_run_stop`/`close_run`, which recovery
reuses with no live session (spec D1; the two cold reviews' finding M2/#1/#2). ``run_close`` is the
last record, written only after the scan and any stop, so a closed run never holds leaked contents.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from bench import budget as bd
from bench.budget import Budget, RecordRefused
from bench.budget_log import JournalError
from bench.proxy import Proxy, ProxyReport, StartFailed, Upstream
from bench.proxy_policy import Policy

Build = Callable[[bd.State], "dict[str, Any] | None"]


class RunNotOpened(Exception):
    """`ProxyFactory.open` could not open the run; **no** container must start and the ledger gets
    no ``end`` (treated as a crash before the container). ``paused_budget`` maps to exit 3 (too
    little left); ``handover`` to exit 13 (a journal/sync/lock failure at ``run_open``)."""

    def __init__(
        self, message: str, *, paused_budget: bool = False, handover: bool = False
    ) -> None:
        super().__init__(message)
        self.paused_budget = paused_budget
        self.handover = handover


@dataclass(frozen=True)
class OpenReq:
    """What `ProxyFactory.open` needs of a run request (the backend builds it from its
    `RunRequest`; kept separate so the factory never imports the backend)."""

    key_id: str  # the D9 logical path: campaign/stage/arm/seed/instance_id
    attempt: int
    run_dir: Path  # absolute; stored in ``run_open`` relative to the workspace
    rehearsal_id: str  # per-arm (D9): the id of the arm's passing rehearsal check file, or "record"


def _run(state: bd.State, run_id: str) -> bd.Run:
    run = state.runs.get(run_id)
    if run is None:
        raise RunNotOpened(f"no open run {run_id!r}")
    return run


def write_run_stop(
    budget: Budget, run_id: str, reason: str, *, fingerprint: str | None = None
) -> None:
    """Write one ``stop`` for this run and reason; a repeat (recovery reuse) is a no-op. The
    retiring reasons (``key_leak``/``unscanned``) carry the fingerprint; the others must not."""

    def build(state: bd.State) -> dict[str, Any] | None:
        run = _run(state, run_id)
        if reason in run.stops:
            return None
        return {
            "kind": "stop",
            "budget_id": run.budget_id,
            "stop_id": bd.new_id(),
            "run_id": run_id,
            "reason": reason,
            "fingerprint": fingerprint,
        }

    budget.write(build)


def close_run(budget: Budget, run_id: str) -> None:
    """Write the final ``run_close`` (idempotent); the engine refuses it while reservations hold."""

    def build(state: bd.State) -> dict[str, Any] | None:
        run = _run(state, run_id)
        if run.closed:
            return None
        return {"kind": "run_close", "budget_id": run.budget_id, "run_id": run_id}

    budget.write(build)


def settle_open_full(budget: Budget, run_id: str, *, reason: str) -> None:
    """Settle every still-open reservation in full as ``estimated`` (crash recovery; normal
    teardown settles through `Proxy.close`)."""
    while True:

        def build(state: bd.State) -> dict[str, Any] | None:
            run = _run(state, run_id)
            if not run.reservations:
                return None
            request_id = next(iter(run.reservations))
            return {
                "kind": "settle",
                "budget_id": run.budget_id,
                "run_id": run_id,
                "request_id": request_id,
                "amount": run.reservations[request_id],
                "cost": "estimated",
                "reason": reason,
                "usage": None,
            }

        if budget.write(build) is None:
            return


class ProxySession:
    """A live run's proxy: the loopback URL and run token for the container, the real key for the
    scan, and the run's identity for the stop/``run_close`` the backend writes after the scan."""

    def __init__(
        self,
        proxy: Proxy,
        *,
        budget: Budget,
        key: str,
        key_id: str,
        fingerprint: str,
        run_id: str,
    ) -> None:
        self._proxy = proxy
        self.budget = budget  # the backend writes the leak stop and ``run_close`` through it
        self.url = proxy.url  # "" if the listener failed to start (an internal error)
        self.run_token = proxy.run_token
        self.secret = key  # the real key, in memory only; never logged, written or reprd
        self.key_id = key_id
        self.fingerprint = fingerprint
        self.run_id = run_id

    @property
    def started(self) -> bool:
        return bool(self.url)

    @property
    def failed(self) -> Event:
        """The gate's event: set once the journal has failed and the run is being handed over."""
        return self._proxy.failed

    def __repr__(self) -> str:  # never the secret
        return f"<ProxySession run={self.run_id!r} started={self.started}>"

    def revoke(self) -> None:
        self._proxy.revoke()

    def mark_internal(self) -> None:
        """Record one internal stop for this run (idempotent); the backend calls it when it routes
        a listener/secret/proxy failure, so the stop lands in the journal and the report (D6)."""
        self._proxy.internal()

    def close(self, drain: float = 120.0) -> ProxyReport:
        """Drain, settle open reservations, close the listener, return the report. Does **not**
        write ``run_close`` (the backend/recovery does, after the scan)."""
        return self._proxy.close(drain)


class ProxyFactory:
    """Holds the key, journal, scope, policy and host salt, and opens one run at a time."""

    def __init__(
        self,
        key: str,
        budget: Budget,
        budget_id: str,
        scope: str,
        policy: Policy,
        salt: str,
        workspace: Path,
        *,
        upstream: Upstream | None = None,
    ) -> None:
        self._key = key
        self._budget = budget
        self._budget_id = budget_id
        self._scope = scope
        self._policy = policy
        self._salt = salt
        self._workspace = workspace
        self._upstream = upstream if upstream is not None else Upstream()

    def __repr__(self) -> str:  # never the key
        return f"<ProxyFactory scope={self._scope!r}>"

    def open(self, req: OpenReq) -> ProxySession:
        """Write ``run_open`` and start the listener. Raises `RunNotOpened` (no listener, no
        ``end``) if the run cannot be opened. A listener failure after ``run_open`` is an internal
        error, not a refusal: the session is returned with ``started`` False so the backend tears
        the open run down (scan, stop, ``run_close``) and reports it (spec D1)."""
        fingerprint = bd.fingerprint(self._salt, self._key)
        m = self._policy.max_reservation
        run_dir = req.run_dir.relative_to(self._workspace).as_posix()
        state = self._budget.view()
        r = int(state.campaigns[self._budget_id].authorised[self._scope]["r"])
        run_id = bd.new_id()

        def build(_state: bd.State) -> dict[str, Any]:
            return {
                "kind": "run_open",
                "budget_id": self._budget_id,
                "run_id": run_id,
                "scope": self._scope,
                "key_id": req.key_id,
                "attempt": req.attempt,
                "run_dir": run_dir,
                "r": r,
                "m": m,
                "rehearsal_id": req.rehearsal_id,
                "fingerprint": fingerprint,
            }

        try:
            self._budget.write(build)
        except RecordRefused as exc:
            raise RunNotOpened(str(exc), paused_budget=exc.code == "funds") from None
        except JournalError as exc:  # a write/sync/lock failure at run_open -> hand-over
            raise RunNotOpened(
                f"journal failure at run_open: {type(exc).__name__}", handover=True
            ) from None

        proxy = Proxy(
            self._budget,
            self._budget_id,
            run_id,
            self._policy,
            self._key,
            upstream=self._upstream,
        )
        try:
            proxy.start()
        except StartFailed:
            pass  # internal error: the run is open (an internal stop was recorded); url stays ""
        return ProxySession(
            proxy,
            budget=self._budget,
            key=self._key,
            key_id=req.key_id,
            fingerprint=fingerprint,
            run_id=run_id,
        )
