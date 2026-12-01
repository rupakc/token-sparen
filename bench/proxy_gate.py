"""The spending gate of the E4 proxy (plan ``2026-11-30-e4-proxy-server.md``, Task 2; spec
``2026-11-30-e4-credential-proxy.md``, D4-D6).

One `Gate` steers the money of **one** open run. Every decision -- admission, a settle, a stop,
a cut-off -- happens under a single `threading.Condition`, which is also held during every
journal write, so nothing is admitted between a decision and its sync. After each change all
waiters are woken. The gate fails closed: a journal failure (or any unexpected error during a
write) marks the run ``down`` and sets `Gate.failed`, and from then on the `Budget` is never
touched again. No exception text is ever re-raised; only an interruption passes on.

This module imports from ``bench`` only `bench.budget`, `bench.budget_log` (indirectly, for its
error types) and `bench.proxy_meter.Charge`. It never imports the host adapters or the proxy
itself.
"""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from bench.budget import Budget, RecordRefused, State, admission, new_id
from bench.proxy_meter import Charge

Denied = Literal["down", "internal", "revoked", "gone", "ended", "busy"]
Status = Literal["down", "revoked", "internal", "ended"]
_Context = Literal["money", "terminal"]
_Admitted = Literal["reserved", "wait"]


class Refused(Exception):
    """A request may not go on. ``str()`` is only the reason."""

    def __init__(self, why: Denied) -> None:
        super().__init__(why)
        self.why: Denied = why

    def __str__(self) -> str:
        return self.why


class HandOver(Exception):
    """The journal failed while finishing; the caller hands the run to recovery. No text."""


@dataclass(eq=False)
class Ticket:
    """An admitted ``/v1/messages`` reservation. Settled exactly once."""

    request_id: str
    amount: int
    _settled: bool = field(default=False, repr=False)


class Gate:
    """Admission, settles and stops of one run, all under one `threading.Condition`."""

    failed: threading.Event

    def __init__(
        self,
        budget: Budget,
        budget_id: str,
        run_id: str,
        *,
        in_flight: int = 4,
        waiting: int = 8,
    ) -> None:
        self._budget = budget
        self._budget_id = budget_id
        self._run_id = run_id
        self._in_flight = in_flight
        self._max_admit = waiting
        self._cond = threading.Condition()
        self.failed = threading.Event()
        # state flags; set only under the Condition, read by `status` without it
        self._down = False
        self._revoked = False
        self._internal = False
        self._ended = False  # a cap_hit or cut_off is synced
        self._finished = False
        self._pending_stop_reason: Literal["provider", "overcharge"] | None = None
        self._open: dict[str, Ticket] = {}  # request_id -> open Ticket
        # the second, short lock: the number of requests inside `admit`, never held over a write
        self._admit_lock = threading.Lock()
        self._in_admit = 0

    # --- reading the state

    def status(self) -> Status | None:
        """The run's terminal state, or None. Never waits and takes no lock held during a write."""
        if self._down:
            return "down"
        if self._revoked:
            return "revoked"
        if self._internal:
            return "internal"
        if self._ended:
            return "ended"
        return None

    def check(self) -> None:
        """For a ``/v1/messages`` request: raise the `status`, first syncing a missing ``cut_off``
        for a pending stop. ``count_tokens`` uses only `status`, so it never writes."""
        with self._cond:
            denied = self._terminal_locked()
            if denied is not None:
                raise Refused(denied)

    # --- admission

    def admit(self, model: str, amount: int, alive: Callable[[], bool]) -> Ticket:
        """Reserve ``amount`` micro-USD for one request, or raise `Refused`. Waits for a free
        slot or for funds, waking at least once a second and whenever the state changes."""
        ticket = Ticket(new_id(), amount)
        state = self.status()
        if state is not None:
            raise Refused(state)
        with self._admit_lock:
            if self._in_admit >= self._max_admit:
                raise Refused("busy")
            self._in_admit += 1
        try:
            while True:
                reachable = alive()  # a socket call: never under the Condition
                with self._cond:
                    denied = self._terminal_locked()
                    if denied is not None:
                        raise Refused(denied)
                    if not reachable:
                        raise Refused("gone")
                    if len(self._open) >= self._in_flight:
                        self._cond.wait(1.0)
                        continue
                    result = self._admit_once(ticket, model, amount)
                    if result == "reserved":
                        return ticket
                    if result == "wait":
                        self._cond.wait(1.0)
                        continue
                    raise Refused(result)
        finally:
            with self._admit_lock:
                self._in_admit -= 1

    def _admit_once(self, ticket: Ticket, model: str, amount: int) -> _Admitted | Denied:
        """One admission write (caller holds the Condition). Returns ``"reserved"``, ``"wait"``
        or a `Denied` to raise."""

        def build(state: State) -> dict[str, object] | None:
            run = state.runs[self._run_id]
            result = admission(state, self._run_id, amount)
            if result == "admit":
                return self._rec(
                    "reserve", request_id=ticket.request_id, model=model, amount=amount
                )
            if result == "cap_hit":
                return self._rec("cap_hit", known=run.known)
            if result == "scope":
                return self._rec("cut_off", reason="scope")
            if result in ("internal", "refused"):  # refused is impossible after the checks above
                return self._rec("stop", stop_id=new_id(), reason="internal", fingerprint=None)
            return None  # "wait"

        rec, denied = self._write(build, "money")
        if denied is not None:
            return denied
        if rec is None:
            return "wait"
        kind = rec["kind"]
        if kind == "reserve":
            self._open[ticket.request_id] = ticket
            return "reserved"
        if kind in ("cap_hit", "cut_off"):
            self._ended = True
            self._cond.notify_all()
            return "ended"
        # an internal stop
        self._internal = True
        self._cond.notify_all()
        return "internal"

    # --- sending, settling and stops

    def start(self, ticket: Ticket) -> None:
        """Right before the request is forwarded. `Refused` if the run is ``down`` or ``revoked``;
        a later stop or limit does not stop a request already in flight."""
        with self._cond:
            if self._down:
                raise Refused("down")
            if self._revoked or self._finished:
                raise Refused("revoked")

    def settle(self, ticket: Ticket, charge: Charge) -> bool:
        """Sync any ``stop`` carried by ``charge`` and then the ``settle``. True only after both;
        False (and nothing written) if the ticket was already settled or the run is ``down``."""
        with self._cond:
            if self._down or ticket._settled or self._finished:
                return False
            if charge.stop is not None and not self._sync_stop(charge.stop):
                return False
            return self._settle(ticket, charge.amount, charge.cost, charge.reason, charge.usage)

    def settle_unknown(self, ticket: Ticket, reason: Literal["transport", "internal"]) -> bool:
        """Charge the whole reservation as ``estimated``."""
        with self._cond:
            if self._down or ticket._settled or self._finished:
                return False
            return self._settle(ticket, None, "estimated", reason, None)

    def internal(self) -> None:
        """Sync an internal stop once; later requests get ``internal``, those in flight finish."""
        with self._cond:
            if self._down or self._finished:
                return
            self._write_internal_stop()

    def revoke(self) -> None:
        """Revoke the run. Sets the flag **before** waiting for the Condition, so it counts at
        once; when it returns, no decision from before it is still mid-write. Idempotent."""
        self._revoked = True
        with self._cond:
            self._cond.notify_all()

    def drain(self, timeout: float) -> bool:
        """Wait until nothing is in flight. True then; False at once if ``down`` or at timeout."""
        with self._cond:
            deadline = time.monotonic() + timeout
            while True:
                if self._down:
                    return False
                if not self._open:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return not self._open
                self._cond.wait(min(remaining, 1.0))

    def finish(self) -> State:
        """Settle every open ticket in full as ``estimated``/``drain`` and return a copy of the
        state. Only after `revoke`. `HandOver` if the run is or becomes ``down``. Never writes
        ``run_close``; a late settle then returns False."""
        with self._cond:
            if not self._revoked:
                raise RuntimeError("finish must come after revoke")
            self._finished = True
            if self._down:
                raise HandOver()
            for request_id in list(self._open):
                ticket = self._open[request_id]
                if not self._settle(ticket, None, "estimated", "drain", None):
                    raise HandOver()
            if self._down:
                raise HandOver()
            try:
                return copy.deepcopy(self._budget.view())
            except KeyboardInterrupt:
                self._set_down()
                raise
            except Exception:
                self._set_down()
                raise HandOver() from None

    # --- helpers (all under the Condition)

    def _terminal_locked(self) -> Denied | None:
        """The current refusal (down/revoked/internal/ended), syncing a missing ``cut_off`` for a
        pending stop first. None if the run may still admit."""
        if self._down:
            return "down"
        if self._revoked or self._finished:
            return "revoked"
        if self._internal:
            return "internal"
        if self._ended:
            return "ended"
        if self._pending_stop_reason is not None:
            return self._sync_cut_off(self._pending_stop_reason)
        return None

    def _settle(
        self,
        ticket: Ticket,
        amount: int | None,
        cost: str,
        reason: str,
        usage: dict[str, int] | None,
    ) -> bool:
        """Write one ``settle`` for ``ticket`` (caller holds the Condition). ``amount`` None means
        the whole open reservation. Returns True once synced, False on a down/absent reservation."""

        def build(state: State) -> dict[str, object] | None:
            run = state.runs[self._run_id]
            reserved = run.reservations.get(ticket.request_id)
            if reserved is None:
                return None
            return self._rec(
                "settle",
                request_id=ticket.request_id,
                amount=reserved if amount is None else amount,
                cost=cost,
                reason=reason,
                usage=usage,
            )

        rec, denied = self._write(build, "terminal")
        if denied is not None or rec is None:
            return False
        ticket._settled = True
        self._open.pop(ticket.request_id, None)
        self._cond.notify_all()
        return True

    def _sync_stop(self, reason: Literal["provider", "overcharge"]) -> bool:
        """Write a ``stop`` for ``reason`` if the run has none yet (caller holds the Condition).
        Records the pending cut-off reason. False only if the run went ``down``."""

        def build(state: State) -> dict[str, object] | None:
            if reason in state.runs[self._run_id].stops:
                return None
            return self._rec("stop", stop_id=new_id(), reason=reason, fingerprint=None)

        _, denied = self._write(build, "terminal")
        if denied is not None:
            return False
        if self._pending_stop_reason is None:
            self._pending_stop_reason = reason
        self._cond.notify_all()
        return True

    def _sync_cut_off(self, reason: Literal["provider", "overcharge", "scope"]) -> Denied:
        """Write a ``cut_off`` for ``reason`` unless one (or a cap_hit) is already there (caller
        holds the Condition). Returns the resulting `Denied`."""

        def build(state: State) -> dict[str, object] | None:
            run = state.runs[self._run_id]
            if run.cap_hit or run.cut_off is not None:
                return None
            return self._rec("cut_off", reason=reason)

        _, denied = self._write(build, "money")
        if denied is not None:
            return denied
        self._ended = True
        self._cond.notify_all()
        return "ended"

    def _write_internal_stop(self) -> None:
        """Sync an internal stop once (caller holds the Condition)."""
        if self._internal or self._down or self._finished:
            return

        def build(state: State) -> dict[str, object] | None:
            if "internal" in state.runs[self._run_id].stops:
                return None
            return self._rec("stop", stop_id=new_id(), reason="internal", fingerprint=None)

        _, denied = self._write(build, "terminal")
        if denied is None:
            self._internal = True
            self._cond.notify_all()

    def _write(
        self, build: Callable[[State], dict[str, object] | None], context: _Context
    ) -> tuple[dict[str, object] | None, Denied | None]:
        """One guarded journal write (caller holds the Condition). Returns ``(record, None)`` on
        success or ``(None, denial)`` on failure, after setting the state. A `RecordRefused` on a
        ``stop``/``settle`` goes ``down``; on a reserve/cap_hit/cut_off it is an internal error.
        Any other exception (a journal failure, ``MemoryError``) goes ``down``. Only an
        interruption passes on. No exception text or chain is ever re-raised."""
        if self._down:
            return None, "down"
        produced: dict[str, dict[str, object] | None] = {}

        def wrapped(state: State) -> dict[str, object] | None:
            rec = build(state)
            produced["rec"] = rec
            return rec

        try:
            rec = self._budget.write(wrapped)
            return rec, None
        except KeyboardInterrupt:
            self._set_down()
            raise
        except RecordRefused:
            kind = (produced.get("rec") or {}).get("kind")
            if context == "money" and kind not in ("stop", "settle"):
                self._write_internal_stop()
                return None, ("down" if self._down else "internal")
            self._set_down()
            return None, "down"
        except Exception:
            self._set_down()
            return None, "down"

    def _set_down(self) -> None:
        """Mark the run down (caller holds the Condition). The `Budget` is never touched again."""
        self._down = True
        self.failed.set()
        self._cond.notify_all()

    def _rec(self, kind: str, **fields: object) -> dict[str, object]:
        rec: dict[str, object] = {"kind": kind, "budget_id": self._budget_id}
        rec["run_id"] = self._run_id
        rec.update(fields)
        return rec
