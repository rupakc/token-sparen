"""The spending gate of the E4 proxy (plan 2026-11-30-e4-proxy-server.md, Task 2).

Every test uses a real journal in ``tmp_path``. Races are driven with ``threading`` events and
barriers, never fixed sleeps; each blocking call runs in a worker joined with its own timeout.
"""

from __future__ import annotations

import hashlib
import itertools
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from bench import budget as bd
from bench import budget_log as bl
from bench import proxy_gate as pg
from bench.proxy_meter import Charge

TIMEOUT = 10.0
Rec = dict[str, Any]
_ids = itertools.count(1)


def nid() -> str:
    return f"{next(_ids):032x}"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _fast_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Syncs are tested in the journal's own suite; here they only slow the race tests."""
    monkeypatch.setattr(bl, "_full_sync", lambda fd: None)
    bl._marks.clear()


# --- records -----------------------------------------------------------------------------------


def _rec(kind: str, bid: str, **fields: Any) -> Rec:
    return {"kind": kind, "budget_id": bid, **fields}


def init_rec(bid: str, workspace: str = "/w") -> Rec:
    return _rec("init", bid, campaign="m5", workspace=workspace, workspace_sha256=sha(workspace))


def authorise_rec(
    bid: str, *, scope: str = "smoke-screening", cap: int = 10**9, r: int = 1000
) -> Rec:
    return _rec(
        "authorise",
        bid,
        scope=scope,
        cap=cap,
        r=r,
        provider_limit=max(cap, 10**12),
        price_date="2026-11-30",
        price_sha256=sha("price"),
        policy_sha256=sha("policy"),
        global_inference=True,
        no_priority_tier=True,
    )


def run_open_rec(
    bid: str, run_id: str, *, scope: str = "smoke-screening", r: int = 1000, m: int = 500
) -> Rec:
    return _rec(
        "run_open",
        bid,
        run_id=run_id,
        scope=scope,
        key_id="k/" + scope,
        attempt=1,
        run_dir=f"runs/{run_id[-6:]}",
        r=r,
        m=m,
        rehearsal_id=sha("rehearsal"),
        fingerprint="f" * 16,
    )


def reserve_rec(bid: str, run_id: str, *, request_id: str, amount: int) -> Rec:
    return _rec(
        "reserve", bid, run_id=run_id, request_id=request_id, model="claude-sonnet-5-5",
        amount=amount,
    )  # fmt: skip


def settle_rec(
    bid: str, run_id: str, *, request_id: str, amount: int, cost: str = "known", reason: str = "ok"
) -> Rec:
    return _rec(
        "settle", bid, run_id=run_id, request_id=request_id, amount=amount, cost=cost,
        reason=reason, usage=None,
    )  # fmt: skip


def put(store: bd.Budget, *recs: Rec) -> None:
    for rec in recs:
        store.write(lambda _state, rec=rec: rec)  # type: ignore[misc]


def journal_recs(parent: Path) -> list[Rec]:
    raw = (parent / "budget" / "journal.jsonl").read_bytes()
    recs, _ = bl.decode(raw)
    return recs


def kinds(parent: Path) -> list[str]:
    return [r["kind"] for r in journal_recs(parent)]


# --- the budget wrapper ------------------------------------------------------------------------


class WrapBudget:
    """Delegates to a real `Budget`, but can hold or fail a chosen write for the race tests."""

    def __init__(self, real: bd.Budget) -> None:
        self._real = real
        self.calls = 0
        self.before: Callable[[int], None] | None = None
        self.fault: Callable[[int], BaseException | None] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def write(self, build: Any) -> Any:
        self.calls += 1
        n = self.calls
        if self.before is not None:
            self.before(n)
        if self.fault is not None:
            exc = self.fault(n)
            if exc is not None:
                raise exc
        return self._real.write(build)


@dataclass
class Env:
    parent: Path
    real: bd.Budget
    wrap: WrapBudget
    bid: str
    run_id: str
    gate: pg.Gate


def make(tmp_path: Path, *, r: int = 1000, m: int = 500, cap: int = 10**9,
         in_flight: int = 4, waiting: int = 8, extra: list[Rec] | None = None) -> Env:  # fmt: skip
    bid, run_id = nid(), nid()
    tmp_path = tmp_path / f"j{next(_ids)}"
    tmp_path.mkdir()
    real = bd.Budget.create(tmp_path, clock=lambda: 1.0)
    put(real, init_rec(bid), authorise_rec(bid, cap=cap, r=r))
    put(real, run_open_rec(bid, run_id, r=r, m=m))
    for rec in extra or []:
        put(real, rec)
    wrap = WrapBudget(real)
    gate = pg.Gate(wrap, bid, run_id, in_flight=in_flight, waiting=waiting)
    return Env(tmp_path, real, wrap, bid, run_id, gate)


# --- workers -----------------------------------------------------------------------------------


class Worker(threading.Thread):
    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self._fn = fn
        self.result: Any = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self._fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised by done()
            self.error = exc


def spawn(fn: Callable[[], Any]) -> Worker:
    w = Worker(fn)
    w.start()
    return w


def done(w: Worker, timeout: float = TIMEOUT) -> Any:
    w.join(timeout)
    assert not w.is_alive(), "worker did not finish in time"
    if w.error is not None:
        raise w.error
    return w.result


def refused(w: Worker, timeout: float = TIMEOUT) -> str:
    w.join(timeout)
    assert not w.is_alive(), "worker did not finish in time"
    assert isinstance(w.error, pg.Refused), f"expected Refused, got {w.result!r}/{w.error!r}"
    return w.error.why


def charge(amount: int, *, cost: str = "known", reason: str = "ok",
           usage: dict[str, int] | None = None, stop: str | None = None,
           error_event: bool = False) -> Charge:  # fmt: skip
    return Charge(amount, cost, reason, usage, stop, error_event)  # type: ignore[arg-type]


def cond_free(gate: pg.Gate) -> bool:
    """Whether the gate's Condition is free, checked from a separate thread (its lock is an
    RLock, so the owning thread would spuriously re-acquire it)."""
    got: list[bool] = []

    def probe() -> None:
        ok = gate._cond.acquire(blocking=False)
        got.append(ok)
        if ok:
            gate._cond.release()

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return got[0]


def wait_true(pred: Callable[[], bool], timeout: float = TIMEOUT) -> None:
    ev = threading.Event()
    deadline = threading.Timer(timeout, ev.set)
    deadline.start()
    try:
        while not pred():
            if ev.is_set():
                raise AssertionError("condition not reached in time")
    finally:
        deadline.cancel()


# --- tests -------------------------------------------------------------------------------------


def test_admit_and_settle(tmp_path: Path) -> None:
    env = make(tmp_path)
    reserve_seen = threading.Event()

    def alive() -> bool:
        return True

    ticket = env.gate.admit("claude-sonnet-5-5", 50, alive)
    assert isinstance(ticket, pg.Ticket)
    assert ticket.amount == 50

    # admit returns only after another Budget can read the reserve
    other = bd.Budget(env.parent)
    assert other.view().runs[env.run_id].reservations.get(ticket.request_id) == 50
    reserve_seen.set()

    assert env.gate.settle(ticket, charge(40, usage={"input_tokens": 3})) is True
    assert kinds(env.parent) == [
        "host", "init", "authorise", "run_open", "reserve", "settle",
    ]  # fmt: skip
    run = bd.Budget(env.parent).view().runs[env.run_id]
    assert run.known == 40 and not run.reservations


def test_each_decision(tmp_path: Path) -> None:
    # admit
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    assert [r["kind"] for r in journal_recs(env.parent)][-1] == "reserve"
    assert env.gate.settle(t, charge(10)) is True

    # wait: a reservation that does not fit yet (amounts stay at or below M)
    env = make(tmp_path, r=1000, m=1000)
    a = env.gate.admit("m", 800, lambda: True)  # open 800
    env.gate.admit("m", 800, lambda: True)  # open 1600; still <= r+m=2000
    entered = threading.Event()
    w = spawn(lambda: env.gate.admit("m", 800, lambda: entered.set() or True))
    wait_true(entered.is_set)
    w.join(0.2)
    assert w.is_alive()  # 0+1600+800 > 2000 -> waits, no record
    assert kinds(env.parent).count("reserve") == 2
    env.gate.settle(a, charge(10))  # known 10 < r, frees funds
    assert isinstance(done(w), pg.Ticket)

    # cap_hit
    env = make(tmp_path, r=100, m=100)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.settle(t, charge(100))  # known 100 >= r
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "ended"
    assert kinds(env.parent).count("cap_hit") == 1
    # a second request adds no record
    before = len(journal_recs(env.parent))
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "ended"
    assert len(journal_recs(env.parent)) == before

    # scope: spent eats the cap, no reservation open, known below r
    env = make(tmp_path, r=100, m=50, cap=150)
    for amt in (50, 50, 10):  # estimated settles raise spent to 110, known stays 0
        x = env.gate.admit("m", amt, lambda: True)
        env.gate.settle(x, charge(amt, cost="estimated", reason="incomplete"))
    assert refused(spawn(lambda: env.gate.admit("m", 50, lambda: True))) == "ended"
    cut = [r for r in journal_recs(env.parent) if r["kind"] == "cut_off"]
    assert len(cut) == 1 and cut[0]["reason"] == "scope"

    # internal: a reservation above M
    env = make(tmp_path, r=100, m=50)
    assert refused(spawn(lambda: env.gate.admit("m", 60, lambda: True))) == "internal"
    stops = [r for r in journal_recs(env.parent) if r["kind"] == "stop"]
    assert len(stops) == 1 and stops[0]["reason"] == "internal"

    # a cap reached by parallel requests gives exactly one cap_hit
    env = make(tmp_path, r=100, m=100)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.settle(t, charge(100))
    bar = threading.Barrier(6)
    workers = [spawn(lambda: env.gate.admit("m", 10, lambda: bar.wait() or True)) for _ in range(6)]
    for w in workers:
        assert refused(w) == "ended"
    assert kinds(env.parent).count("cap_hit") == 1


def test_status_and_check(tmp_path: Path) -> None:
    # individual states
    env = make(tmp_path)
    assert env.gate.status() is None
    env.gate.revoke()
    assert env.gate.status() == "revoked"

    env = make(tmp_path)
    env.gate.internal()
    assert env.gate.status() == "internal"

    env = make(tmp_path, r=100, m=100)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.settle(t, charge(100))
    refused(spawn(lambda: env.gate.admit("m", 10, lambda: True)))
    assert env.gate.status() == "ended"

    # order: down > revoked > internal > ended
    env = make(tmp_path)
    env.gate.internal()
    env.gate.revoke()
    assert env.gate.status() == "revoked"  # revoked wins over internal

    env = make(tmp_path)
    env.wrap.fault = lambda n: bl.JournalFailed("x")
    env.gate.internal()  # the write fails -> down
    env.gate.revoke()
    assert env.gate.status() == "down"  # down wins over revoked

    # status and busy return at once while a write holds the journal for a long time
    env = make(tmp_path, waiting=1)
    hold = threading.Event()
    started = threading.Event()
    env.wrap.before = lambda n: (started.set(), hold.wait())[0]
    held = spawn(lambda: env.gate.admit("m", 10, lambda: True))
    wait_true(started.is_set)  # the held write now owns the Condition
    assert not cond_free(env.gate)
    assert env.gate.status() is None  # never blocks
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True)), timeout=2.0) == "busy"
    hold.set()
    assert isinstance(done(held), pg.Ticket)

    # check syncs one missing cut_off, and status never writes
    env = make(tmp_path)
    t = env.gate.admit("m", 50, lambda: True)
    assert env.gate.settle(t, charge(50, cost="estimated", reason="incomplete", stop="provider"))
    assert [r["kind"] for r in journal_recs(env.parent) if r["kind"] == "cut_off"] == []
    before = len(journal_recs(env.parent))
    for _ in range(5):
        assert env.gate.status() is None or env.gate.status() == "ended"
    assert len(journal_recs(env.parent)) == before  # status never writes
    with pytest.raises(pg.Refused) as err:
        env.gate.check()
    assert err.value.why == "ended"
    cut = [r for r in journal_recs(env.parent) if r["kind"] == "cut_off"]
    assert len(cut) == 1 and cut[0]["reason"] == "provider"
    # a second check adds no further cut_off
    with pytest.raises(pg.Refused):
        env.gate.check()
    assert len([r for r in journal_recs(env.parent) if r["kind"] == "cut_off"]) == 1


def test_waiters(tmp_path: Path) -> None:
    env = make(tmp_path, r=10_000, m=5_000, in_flight=4, waiting=8)
    tickets = [env.gate.admit("m", 100, lambda: True) for _ in range(4)]  # fill in_flight

    # 8 concurrent admits all wait (in_flight full); the 9th is busy at once
    events = [threading.Event() for _ in range(8)]
    waiters = [
        spawn(lambda ev=ev: env.gate.admit("m", 100, lambda: ev.set() or True)) for ev in events
    ]
    for ev in events:
        wait_true(ev.is_set)
    wait_true(lambda: env.gate._in_admit == 8)
    for w in waiters:  # none has finished: all wait
        w.join(0.0)
        assert w.is_alive()
    assert refused(spawn(lambda: env.gate.admit("m", 100, lambda: True)), timeout=2.0) == "busy"

    # a settle wakes exactly one waiter; a place is free again
    assert env.gate.settle(tickets[0], charge(10)) is True
    wait_true(lambda: sum(not w.is_alive() for w in waiters) == 1)
    freed = [w for w in waiters if not w.is_alive()][0]
    assert isinstance(done(freed), pg.Ticket)
    wait_true(lambda: env.gate._in_admit == 7)
    assert env.gate._in_admit < env.gate._max_admit  # a place is free, so not busy

    # a reservation that does not fit waits, and a settle wakes it
    env2 = make(tmp_path, r=1000, m=1000)
    big = env2.gate.admit("m", 800, lambda: True)
    env2.gate.admit("m", 800, lambda: True)  # open 1600
    entered = threading.Event()
    w = spawn(lambda: env2.gate.admit("m", 800, lambda: entered.set() or True))
    wait_true(entered.is_set)
    w.join(0.2)
    assert w.is_alive()  # does not fit: 0+1600+800 > 2000
    env2.gate.settle(big, charge(10))
    assert isinstance(done(w), pg.Ticket)

    # drain the rest
    env.gate.revoke()
    for w in waiters:
        if w.is_alive():
            refused(w)


def test_everything_wakes_the_waiters(tmp_path: Path) -> None:
    def waiters_only(env: Env, n: int) -> list[Worker]:
        evs = [threading.Event() for _ in range(n)]
        ws = [spawn(lambda ev=ev: env.gate.admit("m", 100, lambda: ev.set() or True)) for ev in evs]
        for ev in evs:
            wait_true(ev.is_set)
        wait_true(lambda: env.gate._in_admit == n)
        return ws

    def waiters(env: Env, n: int = 3) -> list[Worker]:
        [env.gate.admit("m", 100, lambda: True) for _ in range(4)]  # fill in_flight
        return waiters_only(env, n)

    # revoke
    env = make(tmp_path, r=10_000, m=5_000)
    ws = waiters(env)
    env.gate.revoke()
    for w in ws:
        assert refused(w) == "revoked"

    # internal
    env = make(tmp_path, r=10_000, m=5_000)
    ws = waiters(env)
    env.gate.internal()
    for w in ws:
        assert refused(w) == "internal"

    # a cap_hit reached while others wait on funds
    env = make(tmp_path, r=100, m=100, in_flight=4)
    r1 = env.gate.admit("m", 100, lambda: True)  # open 100
    env.gate.admit("m", 100, lambda: True)  # open 200 == r+m
    ws = waiters_only(env, 3)  # each 100 waits: 0+200+100 > 200
    env.gate.settle(r1, charge(100))  # known 100 >= r
    for w in ws:
        assert refused(w) == "ended"
    assert kinds(env.parent).count("cap_hit") == 1

    # a stop (via a settle with a provider stop)
    env = make(tmp_path, r=10_000, m=5_000, in_flight=4)
    fillers = [env.gate.admit("m", 100, lambda: True) for _ in range(4)]  # in_flight full
    ws = waiters_only(env, 3)
    env.gate.settle(fillers[0], charge(100, cost="estimated", reason="incomplete", stop="provider"))
    for w in ws:
        assert refused(w) == "ended"
    assert kinds(env.parent).count("cut_off") == 1

    # a journal failure
    env = make(tmp_path, r=10_000, m=5_000)
    ws = waiters(env)
    env.wrap.fault = lambda n: bl.JournalFailed("x")
    env.gate.internal()  # the write fails -> down, wakes everyone
    for w in ws:
        assert refused(w) == "down"
    assert env.gate.failed.is_set()


def test_a_client_that_leaves_while_waiting(tmp_path: Path) -> None:
    env = make(tmp_path, r=10_000, m=5_000, in_flight=1)
    env.gate.admit("m", 100, lambda: True)  # fill the single slot

    leave = threading.Event()
    free_calls: list[bool] = []

    def alive() -> bool:
        free_calls.append(cond_free(env.gate))  # alive is never called under the lock
        return not leave.is_set()

    before = len(journal_recs(env.parent))
    w = spawn(lambda: env.gate.admit("m", 100, alive))
    wait_true(lambda: len(free_calls) >= 1)
    w.join(0.2)
    assert w.is_alive()  # waiting
    leave.set()
    assert refused(w, timeout=2.0) == "gone"  # within about a second
    assert len(journal_recs(env.parent)) == before  # no record
    assert all(free_calls), "alive was called while the Condition was held"

    # a revoke while a slow alive runs is still seen
    env = make(tmp_path, r=10_000, m=5_000, in_flight=1)
    env.gate.admit("m", 100, lambda: True)
    in_alive = threading.Event()
    release = threading.Event()

    def slow_alive() -> bool:
        in_alive.set()
        release.wait(TIMEOUT)
        return True

    w = spawn(lambda: env.gate.admit("m", 100, slow_alive))
    wait_true(in_alive.is_set)
    env.gate.revoke()
    release.set()
    assert refused(w) == "revoked"


def test_stops(tmp_path: Path) -> None:
    for stop in ("provider", "overcharge"):
        env = make(tmp_path, r=1000, m=500)
        t = env.gate.admit("m", 100, lambda: True)
        amount = 100 if stop == "provider" else 200  # overcharge: above its reservation
        assert env.gate.settle(t, charge(amount, cost="estimated", reason=stop, stop=stop)) is True
        recs = [r["kind"] for r in journal_recs(env.parent)]
        assert recs[-2:] == ["stop", "settle"]  # stop first, then settle
        assert kinds(env.parent).count("cut_off") == 0  # not yet
        # the first refused request adds exactly one cut_off
        with pytest.raises(pg.Refused) as err:
            env.gate.check()
        assert err.value.why == "ended"
        cut = [r for r in journal_recs(env.parent) if r["kind"] == "cut_off"]
        assert len(cut) == 1 and cut[0]["reason"] == stop

    # none after a cap_hit: a cap_hit, not a cut_off, ends the run
    env = make(tmp_path, r=100, m=100)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.settle(t, charge(100))  # known 100 -> cap on next admit
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "ended"
    assert kinds(env.parent).count("cap_hit") == 1
    assert kinds(env.parent).count("cut_off") == 0

    # two responses with the same stop give one stop
    env = make(tmp_path, r=1000, m=500)
    a = env.gate.admit("m", 100, lambda: True)
    b = env.gate.admit("m", 100, lambda: True)
    assert env.gate.settle(a, charge(100, cost="estimated", reason="incomplete", stop="provider"))
    assert env.gate.settle(b, charge(100, cost="estimated", reason="incomplete", stop="provider"))
    assert kinds(env.parent).count("stop") == 1

    # both stops in both orders, the cut_off takes the first reason
    for order in (("provider", "overcharge"), ("overcharge", "provider")):
        env = make(tmp_path, r=1000, m=500)
        a = env.gate.admit("m", 100, lambda: True)
        b = env.gate.admit("m", 100, lambda: True)
        amt0 = 100 if order[0] == "provider" else 200
        amt1 = 100 if order[1] == "provider" else 200
        assert env.gate.settle(a, charge(amt0, cost="estimated", reason=order[0], stop=order[0]))
        assert env.gate.settle(b, charge(amt1, cost="estimated", reason=order[1], stop=order[1]))
        assert kinds(env.parent).count("stop") == 2
        with pytest.raises(pg.Refused):
            env.gate.check()
        cut = [r for r in journal_recs(env.parent) if r["kind"] == "cut_off"]
        assert len(cut) == 1 and cut[0]["reason"] == order[0]


def test_start(tmp_path: Path) -> None:
    # after a limit or a stop: start is still allowed (requests in flight finish)
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.internal()
    env.gate.start(t)  # no exception
    assert env.gate.settle(t, charge(50)) is True

    # after revoke: refused
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.revoke()
    with pytest.raises(pg.Refused) as err:
        env.gate.start(t)
    assert err.value.why == "revoked"

    # after a failure: refused with down
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    env.wrap.fault = lambda n: bl.JournalFailed("x")
    env.gate.internal()  # -> down
    with pytest.raises(pg.Refused) as err:
        env.gate.start(t)
    assert err.value.why == "down"

    # a race of revoke and start: after revoke returned, start is always revoked
    for _ in range(50):
        env = make(tmp_path, r=1000, m=500)
        t = env.gate.admit("m", 100, lambda: True)
        barrier = threading.Barrier(2)
        results: dict[str, Any] = {}

        def do_start(
            env: Env = env, t: pg.Ticket = t, bar: threading.Barrier = barrier,
            out: dict[str, Any] = results,
        ) -> None:  # fmt: skip
            bar.wait()
            try:
                env.gate.start(t)
                out["start"] = "ok"
            except pg.Refused as exc:
                out["start"] = exc.why

        def do_revoke(env: Env = env, bar: threading.Barrier = barrier) -> None:
            bar.wait()
            env.gate.revoke()

        ws = spawn(do_start), spawn(do_revoke)
        for w in ws:
            done(w)
        # after revoke has returned, any new start is revoked
        with pytest.raises(pg.Refused) as err:
            env.gate.start(t)
        assert err.value.why == "revoked"
        assert results["start"] in ("ok", "revoked")


def test_internal(tmp_path: Path) -> None:
    # one stop for many calls; tickets in flight settle
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    env.gate.internal()
    env.gate.internal()
    env.gate.internal()
    assert kinds(env.parent).count("stop") == 1
    assert env.gate.settle(t, charge(50)) is True  # in flight still settles
    # later requests get internal
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "internal"

    # a reservation above M is never admitted (writes one internal stop)
    env = make(tmp_path, r=1000, m=500)
    assert refused(spawn(lambda: env.gate.admit("m", 600, lambda: True))) == "internal"
    assert kinds(env.parent).count("stop") == 1


def test_a_failure_at_every_write(tmp_path: Path) -> None:
    exceptions: list[BaseException] = [
        bl.JournalFailed("x"),
        bl.JournalBusy("x"),
        MemoryError(),
        KeyboardInterrupt(),
    ]
    # a non-RecordRefused failure during admit's reserve write -> down
    for exc in exceptions:
        env = make(tmp_path, r=1000, m=500)
        env.wrap.fault = lambda n, exc=exc: exc

        def go(env: Env = env) -> Any:
            return env.gate.admit("m", 100, lambda: True)

        w = spawn(go)
        w.join(TIMEOUT)
        assert not w.is_alive()
        if isinstance(exc, KeyboardInterrupt):
            assert isinstance(w.error, KeyboardInterrupt)
        else:
            assert isinstance(w.error, pg.Refused) and w.error.why == "down"
            assert w.error.__cause__ is None and w.error.__context__ is None
        assert env.gate.failed.is_set()
        # no later call to Budget
        after = env.wrap.calls
        assert env.gate.settle(pg.Ticket("x" * 32, 1), charge(1)) is False
        assert env.gate.status() == "down"
        assert env.wrap.calls == after

    # RecordRefused during a settle -> down, failed set
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)
    env.wrap.fault = lambda n: bd.RecordRefused("rule", "boom")
    assert env.gate.settle(t, charge(50)) is False
    assert env.gate.status() == "down" and env.gate.failed.is_set()

    # RecordRefused during admit's reserve -> internal (the internal stop is written), not failed
    env = make(tmp_path, r=1000, m=500)
    env.wrap.fault = lambda n: bd.RecordRefused("rule", "boom") if n == 1 else None
    assert refused(spawn(lambda: env.gate.admit("m", 100, lambda: True))) == "internal"
    assert kinds(env.parent).count("stop") == 1
    assert env.gate.status() == "internal" and not env.gate.failed.is_set()


def test_finish(tmp_path: Path) -> None:
    # without revoke it is a RuntimeError
    env = make(tmp_path, r=1000, m=500)
    env.gate.admit("m", 100, lambda: True)
    with pytest.raises(RuntimeError):
        env.gate.finish()

    # open tickets are settled in full once as estimated/drain
    env = make(tmp_path, r=1000, m=500)
    t1 = env.gate.admit("m", 100, lambda: True)
    t2 = env.gate.admit("m", 150, lambda: True)
    env.gate.revoke()
    state = env.gate.finish()
    run = state.runs[env.run_id]
    assert not run.reservations and run.estimated == 250
    settles = [r for r in journal_recs(env.parent) if r["kind"] == "settle"]
    assert len(settles) == 2 and all(
        s["reason"] == "drain" and s["cost"] == "estimated" for s in settles
    )
    assert {s["amount"] for s in settles} == {100, 150}

    # late results return False and write nothing; every method writes nothing
    before = len(journal_recs(env.parent))
    assert env.gate.settle(t1, charge(10)) is False
    assert env.gate.settle_unknown(t2, "transport") is False
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "revoked"
    with pytest.raises(pg.Refused) as err:
        env.gate.start(t1)
    assert err.value.why == "revoked"
    env.gate.internal()
    assert len(journal_recs(env.parent)) == before
    assert not env.gate.failed.is_set()

    # run_close is accepted afterwards, and methods still write nothing
    put(env.real, {"kind": "run_close", "budget_id": env.bid, "run_id": env.run_id})
    before = len(journal_recs(env.parent))
    assert env.gate.settle(t1, charge(10)) is False
    env.gate.internal()
    assert refused(spawn(lambda: env.gate.admit("m", 10, lambda: True))) == "revoked"
    assert len(journal_recs(env.parent)) == before

    # if the gate is down, finish raises HandOver
    env = make(tmp_path, r=1000, m=500)
    env.gate.admit("m", 100, lambda: True)
    env.gate.revoke()
    env.wrap.fault = lambda n: bl.JournalFailed("x")
    with pytest.raises(pg.HandOver) as he:
        env.gate.finish()
    assert str(he.value) == ""
    assert env.gate.failed.is_set()


def test_drain_ends_at_a_failure(tmp_path: Path) -> None:
    env = make(tmp_path, r=1000, m=500)
    t = env.gate.admit("m", 100, lambda: True)

    # drain returns True when the ticket settles within the time
    quick = make(tmp_path, r=1000, m=500)
    qt = quick.gate.admit("m", 100, lambda: True)
    dw = spawn(lambda: quick.gate.drain(5.0))
    quick.gate.settle(qt, charge(10))
    assert done(dw) is True

    # a failed settle during a drain of 120 s ends it at once
    started = threading.Event()
    dw = spawn(lambda: (started.set(), env.gate.drain(120.0))[1])
    wait_true(started.is_set)
    env.wrap.fault = lambda n: bl.JournalFailed("x")
    assert env.gate.settle(t, charge(10)) is False  # -> down, wakes the drain
    assert done(dw, timeout=5.0) is False
    assert env.gate.failed.is_set()

    # drain returns False at once if already down
    assert env.gate.drain(120.0) is False


def test_many_threads(tmp_path: Path) -> None:
    import random

    env = make(tmp_path, r=5_000, m=1_000, cap=10**9, in_flight=4, waiting=64)
    errors: list[BaseException] = []

    def work(seed: int) -> None:
        rng = random.Random(seed)
        try:
            for _ in range(200 // 16 + 1):
                amount = rng.randint(1, 1_000)
                try:
                    ticket = env.gate.admit("m", amount, lambda: True)
                except pg.Refused:
                    return  # the run ended; stop this worker
                env.gate.start(ticket)
                roll = rng.random()
                if roll < 0.7:
                    env.gate.settle(ticket, charge(rng.randint(0, amount)))
                elif roll < 0.9:
                    env.gate.settle(ticket, charge(amount, cost="estimated", reason="incomplete"))
                else:
                    env.gate.settle_unknown(ticket, "transport")
        except pg.Refused:
            return
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT)
        assert not t.is_alive()
    assert errors == []

    env.gate.revoke()
    state = env.gate.finish()
    run = state.runs[env.run_id]
    assert not run.reservations  # no reservation stays open
    assert run.known <= run.r + run.m  # known charges stay at or below R + M
    spent = state.campaigns[env.bid].spent.get("smoke-screening", 0)
    assert spent <= run.cap  # the scope never costs more than its cap

    # replaying the journal gives the same state
    raw = (env.parent / "budget" / "journal.jsonl").read_bytes()
    replayed = bd.replay(bl.decode(raw)[0])
    assert replayed == bd.Budget(env.parent).view()
