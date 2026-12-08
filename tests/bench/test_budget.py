"""Records, rules and store of the E4 budget journal (plan 2026-11-30-e4-budget-journal.md)."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import itertools
import json
import os
import random
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import budget as bd
from bench import budget_log as bl
from token_sparen.store.jsonstore import StoreBusy

Rec = dict[str, Any]
_ids = itertools.count(1)


def nid() -> str:
    """A new id (32 hex digits)."""
    return f"{next(_ids):032x}"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


B, RUN, FP = "b" * 32, "c" * 32, "f" * 16
POLICY, PRICES = sha("policy"), sha("prices")


def _rec(kind: str, defaults: Rec, over: Rec) -> Rec:
    base: Rec = {"kind": kind, "at": 1}
    if kind != "host":
        base["budget_id"] = B
    return base | defaults | over


def host(**o: Any) -> Rec:
    return _rec("host", {"host_id": "a" * 32, "salt": sha("salt")}, o)


def init(**o: Any) -> Rec:
    workspace = o.get("workspace", "/w")
    d = {"campaign": "m5", "workspace": workspace, "workspace_sha256": sha(workspace)}
    return _rec("init", d, o)


def authorise(**o: Any) -> Rec:
    d: Rec = {
        "scope": "smoke-screening",
        "cap": 1000,
        "r": 100,
        "provider_limit": 10_000,
        "price_date": "2026-11-30",
        "price_sha256": PRICES,
        "policy_sha256": POLICY,
        "global_inference": True,
        "no_priority_tier": True,
    }
    return _rec("authorise", d, o)


def stage_fixed(**o: Any) -> Rec:
    plan = '{"a": "\\u00e9 é"}' if o.get("stage") == "confirmation" else None
    d: Rec = {
        "stage": "screening",
        "header": {"campaign": "m5", "arms": ["baseline"], "n": 1, "x": 0.5, "y": None},
        "r": 100,
        "price_date": "2026-11-30",
        "policy_sha256": POLICY,
        "prices": {"claude-sonnet-5-5": {"input": 2.0}},
        "plan": plan,
        "plan_sha256": sha(plan) if plan is not None else None,
    }
    return _rec("stage_fixed", d, o)


def run_open(**o: Any) -> Rec:
    run_id = o.get("run_id", RUN)
    d: Rec = {
        "run_id": run_id,
        "scope": "smoke-screening",
        "key_id": "m5/smoke-screening/baseline/0/t",
        "attempt": 1,
        "run_dir": f"runs/screening/ab/{run_id[-4:]}",
        "r": 100,
        "m": 50,
        "rehearsal_id": sha("rehearsal"),
        "fingerprint": FP,
    }
    return _rec("run_open", d, o)


def reserve(**o: Any) -> Rec:
    d = {"run_id": RUN, "request_id": "d" * 32, "model": "claude-sonnet-5-5", "amount": 10}
    return _rec("reserve", d, o)


def settle(**o: Any) -> Rec:
    d: Rec = {
        "run_id": RUN,
        "request_id": "d" * 32,
        "amount": 10,
        "cost": "known",
        "reason": "ok",
        "usage": {"input_tokens": 1, "cache": {"a": [1, 2]}},
    }
    return _rec("settle", d, o)


def cap_hit(**o: Any) -> Rec:
    return _rec("cap_hit", {"run_id": RUN, "known": 100}, o)


def cut_off(**o: Any) -> Rec:
    return _rec("cut_off", {"run_id": RUN, "reason": "scope"}, o)


def run_close(**o: Any) -> Rec:
    return _rec("run_close", {"run_id": RUN}, o)


def smoke_result(**o: Any) -> Rec:
    d = {"run_id": RUN, "clean": True, "reasons": [], "rehearsal_id": sha("rehearsal")}
    return _rec("smoke_result", d, o)


def stop(**o: Any) -> Rec:
    reason = o.get("reason", "internal")
    fp = FP if reason in ("key_leak", "unscanned") else None
    return _rec("stop", {"stop_id": nid(), "run_id": RUN, "reason": reason, "fingerprint": fp}, o)


def clear_stop(**o: Any) -> Rec:
    return _rec("clear_stop", {"stop_id": "e" * 32, "text": "fixed"}, o)


def campaign_end(**o: Any) -> Rec:
    return _rec("campaign_end", {"text": "done"}, o)


def reconcile(**o: Any) -> Rec:
    d: Rec = {
        "reconcile_id": nid(),
        "checkpoint": "screening",
        "console": 0,
        "last_run": RUN,
        "passed": True,
        "correction": None,
        "corrects": None,
    }
    return _rec("reconcile", d, o)


BUILDERS: list[Callable[..., Rec]] = [
    host, init, authorise, stage_fixed, run_open, reserve, settle, cap_hit, cut_off, run_close,
    smoke_result, stop, clear_stop, campaign_end, reconcile,
]  # fmt: skip
NAMES = [b.__name__ for b in BUILDERS]


def shape_refused(rec: Rec) -> bd.RecordRefused:
    with pytest.raises(bd.RecordRefused) as err:
        bd.check_shape(rec)
    assert err.value.code == "shape"
    return err.value


# --- shapes -----------------------------------------------------------------------------------


def _same(a: Any, b: Any) -> bool:
    """Equal in value and in type, at every level."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return bool(a == b)


@pytest.mark.parametrize("build", BUILDERS, ids=NAMES)
def test_every_valid_record_is_accepted(build: Callable[..., Rec]) -> None:
    rec = build()
    bd.check_shape(rec)
    (copy,), _ = bl.decode(bl.encode(rec))
    bd.check_shape(copy)
    assert _same(copy, rec)


@pytest.mark.parametrize(
    "rec",
    [
        stage_fixed(stage="confirmation"),
        stop(reason="key_leak"),
        stop(reason="unscanned"),
        smoke_result(clean=False, reasons=["timeout"]),
        settle(usage=None, amount=0, cost="estimated"),
        reconcile(corrects="1" * 32, correction="typo", passed=False),
        run_open(scope="rehearsal", rehearsal_id="record"),
        authorise(scope="rehearsal"),
    ],
)
def test_other_valid_forms(rec: Rec) -> None:
    bd.check_shape(rec)
    assert _same(bl.decode(bl.encode(rec))[0], [rec])


@pytest.mark.parametrize("build", BUILDERS, ids=NAMES)
def test_missing_and_extra_fields_are_refused(build: Callable[..., Rec]) -> None:
    rec = build()
    for name in rec:
        shape_refused({k: v for k, v in rec.items() if k != name})
    shape_refused(rec | {"extra": 1})
    shape_refused(rec | {"kind": "other"})
    shape_refused(rec | {"kind": ["host"]})


POS = [(authorise, "cap"), (authorise, "r"), (authorise, "provider_limit"), (stage_fixed, "r"),
       (run_open, "attempt"), (run_open, "r"), (run_open, "m"), (reserve, "amount")]  # fmt: skip
NAT = [(settle, "amount"), (cap_hit, "known"), (reconcile, "console"), (host, "at")]


@pytest.mark.parametrize(("build", "field"), POS + NAT)
def test_numbers_must_be_real_integers(build: Callable[..., Rec], field: str) -> None:
    for bad in (True, 1.0, "1", -1, None, 2**63):
        shape_refused(build(**{field: bad}))
    bd.check_shape(build(**{field: 2**63 - 1}))
    if (build, field) in POS:
        shape_refused(build(**{field: 0}))
    else:
        bd.check_shape(build(**{field: 0}))


@pytest.mark.parametrize(
    "rec",
    [
        init(workspace_sha256=sha("/other")),
        init(campaign="M5"),
        init(campaign="-a"),
        init(campaign="a" * 41),
        init(campaign="m5\n"),
        init(budget_id="B" * 32),
        host(host_id="a" * 31),
        host(salt="a" * 63),
        authorise(scope="other"),
        authorise(global_inference=False),
        authorise(no_priority_tier=1),
        authorise(price_date="20261130"),
        authorise(price_date="2026-W49-1"),
        authorise(price_date="2026-02-30"),
        authorise(price_date="２０２６-11-30"),
        authorise(price_date="2026-11-30\n"),
        stage_fixed(stage="other"),
        stage_fixed(plan="{}", plan_sha256=sha("{}")),
        stage_fixed(stage="confirmation", plan=None, plan_sha256=None),
        stage_fixed(stage="confirmation", plan_sha256=None),
        stage_fixed(stage="confirmation", plan_sha256=sha("x")),
        stage_fixed(stage="confirmation", plan="{}\n", plan_sha256=sha("{}\n")),
        stage_fixed(stage="confirmation", plan=None),
        stage_fixed(plan="{}"),
        stage_fixed(plan_sha256=sha("{}")),
        run_open(scope="rehearsal", rehearsal_id="other"),
        run_open(scope="other"),
        run_open(rehearsal_id="record"),
        run_open(fingerprint="F" * 16),
        settle(cost="other"),
        settle(usage=[]),
        cut_off(reason="internal"),
        smoke_result(clean=True, reasons=["x"]),
        smoke_result(clean=False, reasons=[]),
        smoke_result(clean=False, reasons=[""]),
        smoke_result(clean=1),
        stop(reason="other"),
        stop(reason="reconcile"),
        stop(reason="key_leak", fingerprint=None),
        stop(reason="internal", fingerprint=FP),
        clear_stop(text=""),
        reconcile(checkpoint="other"),
        reconcile(correction="typo"),
        reconcile(corrects="1" * 32),
        reconcile(passed=1),
    ],
)
def test_cross_field_rules(rec: Rec) -> None:
    shape_refused(rec)


def _nested(levels: int) -> Rec:
    out: Rec = {"n": 1}
    for _ in range(levels - 1):
        out = {"d": out}
    return out


OBJECTS = [(stage_fixed, "header"), (stage_fixed, "prices"), (settle, "usage")]


@pytest.mark.parametrize(("build", "field"), OBJECTS)
def test_objects_survive_the_file(build: Callable[..., Rec], field: str) -> None:
    for bad in (
        {"a": (1, 2)},
        {1: 0},
        {None: 0},
        {1: 0, "1": 0},
        {"a": float("nan")},
        {"a": float("inf")},
        {"a": object()},
        {"a": [2**63]},
        {"a": -(2**63)},
        {"a": "\ud800"},
        {"\ud800": 1},
        _nested(33),
    ):
        shape_refused(build(**{field: bad}))
    for good in ({}, _nested(32), {"a": [True, None, 1.5, -(2**63 - 1), "é", [{}]]}):
        rec = build(**{field: good})
        bd.check_shape(rec)
        assert _same(bl.decode(bl.encode(rec))[0], [rec])


def test_an_object_that_is_used_many_times_is_refused_quickly() -> None:
    shared: Rec = {"n": 1}
    for _ in range(30):
        shared = {"a": shared, "b": shared}
    cycle: Rec = {}
    cycle |= {"a": cycle, "b": cycle}
    start = time.monotonic()
    for bad in (shared, cycle, {"a": [0] * bd.MAX_NODES}):
        shape_refused(settle(usage=bad))
    assert time.monotonic() - start < 10  # without a limit: about half an hour
    bd.check_shape(settle(usage={"a": [0] * (bd.MAX_NODES - 2)}))


TEXTS = [(init, "workspace"), (run_open, "key_id"), (reserve, "model"), (settle, "reason"),
         (clear_stop, "text"), (campaign_end, "text")]  # fmt: skip


@pytest.mark.parametrize(("build", "field"), TEXTS)
def test_text_must_be_utf8(build: Callable[..., Rec], field: str) -> None:
    rec = build()
    for bad in ("\ud800", "", 1, None):
        shape_refused(rec | {field: bad})
    shape_refused(smoke_result(clean=False, reasons=["\ud800"]))
    shape_refused(reconcile(corrects="1" * 32, correction="\ud800"))
    shape_refused(stage_fixed(stage="confirmation", plan="\ud800"))


@pytest.mark.parametrize(
    "path",
    [
        "/a",
        "../a",
        "a/../b",
        "a//b",
        "./a",
        "a/",
        "a\\b",
        "C:/a",
        "a:b",
        "a\0b",
        "",
        ".",
        "..",
        "runs/A/a1",
        "runs/é/a1",
        "a b",
        "a\n",
    ],
)
def test_run_dir_stays_inside(path: str) -> None:
    shape_refused(run_open(run_dir=path))
    bd.check_shape(run_open(run_dir="runs/screening/ab/a1"))


@pytest.mark.parametrize("build", BUILDERS, ids=NAMES)
def test_error_messages_hold_no_values(build: Callable[..., Rec]) -> None:
    rec = build()
    for name in rec:
        for bad in ("SECRET", ["SECRET"], {"SECRET": {1: "SECRET"}}):
            try:
                bd.check_shape(rec | {name: bad})
            except bd.RecordRefused as exc:
                assert "SECRET" not in str(exc)
    assert "SECRET" not in str(shape_refused(rec | {"SECRET": 1}))
    assert json.dumps(rec)  # the builders make plain JSON


# --- state and rules --------------------------------------------------------------------------

B2 = "7" * 32


def _base(*extra: Rec) -> bd.State:
    recs = [host(), init(), authorise(), authorise(scope="screening"), *extra]
    state = bd.replay(recs)
    assert state is not None
    return state


def _with_b(*extra: Rec) -> bd.State:
    b = init(budget_id=B2, campaign="other", workspace="/w2")
    return _base(b, authorise(budget_id=B2), *extra)


def _fixed(*extra: Rec) -> bd.State:
    return _base(stage_fixed(), *extra)


def feed(state: bd.State, *recs: Rec) -> bd.State:
    for rec in recs:
        state = bd.apply(state, rec)
    return state


def refused(state: bd.State | None, rec: Rec, code: str = "rule") -> None:
    before = copy.deepcopy(state)
    with pytest.raises(bd.RecordRefused) as err:
        bd.check(state, rec)
    assert err.value.code == code, str(err.value)
    with pytest.raises(bd.RecordRefused):
        bd.apply(state, rec)
    assert state == before


def accepted(state: bd.State | None, rec: Rec) -> None:
    before = copy.deepcopy(state)
    bd.check(state, rec)
    assert state == before
    bd.apply(copy.deepcopy(state), rec)


def spend(n: int, *, run_id: str = RUN, cost: str = "known", **over: Any) -> list[Rec]:
    """One request of ``n`` micro-USD, reserved and settled."""
    rid = nid()
    return [
        reserve(run_id=run_id, request_id=rid, amount=n, **over),
        settle(run_id=run_id, request_id=rid, amount=n, cost=cost, **over),
    ]


def a_run(*body: Rec, run_id: str = RUN, **over: Any) -> list[Rec]:
    """A whole run: open, ``body``, close."""
    bid = {"budget_id": over["budget_id"]} if "budget_id" in over else {}
    return [run_open(run_id=run_id, **over), *body, run_close(run_id=run_id, **bid)]


KNOWN_100 = [*spend(50), *spend(50)]
# with a cap of 150 and m = 50, one more request of m no longer fits
POOR = [*spend(50, cost="estimated"), *spend(50, cost="estimated"), *spend(1, cost="estimated")]
OVER = stop(reason="overcharge")
FAILED = reconcile(console=20_000, passed=False)
CONFIRM = authorise(scope="confirmation")

# (state, refused record, its code, the same record or state with only this condition fixed)
Case = tuple[bd.State | None, Rec, str, bd.State | None, Rec]


def _cases() -> dict[str, Case]:
    base, fixed, b = _base(), _fixed(), _with_b()
    opened = _base(run_open())
    closed = _base(*a_run())
    stopped_rec = stop()
    stopped = _base(*a_run(stopped_rec))
    failed = _base(*a_run(), FAILED)
    ended = _base(campaign_end())
    open_res = _base(run_open(), reserve())
    capped = _base(run_open(), *KNOWN_100)
    poor = _base(authorise(cap=150), run_open(), *POOR)
    smoke2 = run_open(run_id="9" * 32, attempt=2)
    fixed_run = run_open(scope="screening")
    rehearsal = init(budget_id=B2, campaign="rehearsal", workspace="/w2")
    in_b = {"budget_id": B2}
    known = settle(request_id="d" * 32, amount=11)
    fix2 = stage_fixed(stage="confirmation")
    none = None
    return {
        "host twice": (base, host(host_id=nid()), "rule", none, host()),
        "first is host": (none, init(), "rule", none, host()),
        "unknown budget": (base, authorise(budget_id=B2), "rule", b, authorise(budget_id=B2)),
        "run of another budget": (
            _with_b(run_open()), run_close(budget_id=B2), "rule", opened, run_close(),
        ),
        "unknown run": (base, run_close(), "rule", opened, run_close()),
        "closed run": (closed, run_close(), "rule", opened, run_close()),
        "reserve in a closed run": (closed, reserve(), "rule", opened, reserve()),
        "ended": (ended, authorise(), "ended", base, authorise()),
        "ended twice": (ended, campaign_end(), "ended", base, campaign_end()),
        "campaign twice": (
            base, init(budget_id=B2, workspace="/w2"), "rule", base,
            init(budget_id=B2, workspace="/w2", campaign="other"),
        ),
        "workspace twice": (
            base, init(budget_id=B2, campaign="other"), "rule", base,
            init(budget_id=B2, workspace="/w2", campaign="other"),
        ),
        "budget id twice": (
            base, init(workspace="/w2", campaign="other"), "rule", base,
            init(budget_id=B2, workspace="/w2", campaign="other"),
        ),
        "an id of another type": (
            base, run_open(run_id=B), "rule", base, run_open(),
        ),
        "provider limit": (
            base, authorise(scope="confirmation", provider_limit=2999), "rule", base,
            authorise(scope="confirmation", provider_limit=3000),
        ),
        "provider limit replaces the old cap": (
            base, authorise(cap=2000, provider_limit=2999), "rule", base,
            authorise(cap=2000, provider_limit=3000),
        ),
        "fixed r": (
            fixed, authorise(scope="screening", r=101), "rule", fixed,
            authorise(scope="screening", r=100, cap=5),
        ),
        "rehearsal scope": (
            base, authorise(scope="rehearsal"), "rule", _base(rehearsal),
            authorise(scope="rehearsal", budget_id=B2),
        ),
        "rehearsal campaign": (
            _base(rehearsal), authorise(budget_id=B2), "rule", _base(rehearsal),
            authorise(scope="rehearsal", budget_id=B2),
        ),
        "fixed: run open": (_with_b(run_open(**in_b)), stage_fixed(), "open_run", base,
                            stage_fixed()),
        "fixed twice": (fixed, stage_fixed(), "rule", base, stage_fixed()),
        "fixed: stop": (
            stopped, stage_fixed(), "stopped",
            feed(copy.deepcopy(stopped), clear_stop(stop_id=stopped_rec["stop_id"])),
            stage_fixed(),
        ),
        "fixed: reconcile": (failed, stage_fixed(), "reconcile", closed, stage_fixed()),
        "fixed: no authorise": (
            _fixed(), fix2, "rule", _fixed(CONFIRM), fix2,
        ),
        "fixed: r": (base, stage_fixed(r=99), "rule", base, stage_fixed()),
        "fixed: date": (base, stage_fixed(price_date="2026-11-29"), "rule", base, stage_fixed()),
        "fixed: policy": (base, stage_fixed(policy_sha256=sha("x")), "rule", base, stage_fixed()),
        "confirmation first": (_base(CONFIRM), fix2, "rule", _fixed(CONFIRM), fix2),
        "open: run open": (opened, smoke2, "open_run", closed, smoke2),
        "open: run open in another campaign": (
            _with_b(run_open(**in_b)), run_open(run_id="9" * 32), "open_run", b,
            run_open(run_id="9" * 32),
        ),
        "open: stop": (
            stopped, smoke2, "stopped",
            feed(copy.deepcopy(stopped), clear_stop(stop_id=stopped_rec["stop_id"])), smoke2,
        ),
        "open: reconcile": (failed, smoke2, "reconcile", closed, smoke2),
        "open: unauthorised": (
            base, run_open(scope="smoke-confirmation"), "rule",
            _base(authorise(scope="smoke-confirmation")), run_open(scope="smoke-confirmation"),
        ),
        "open: r": (base, run_open(r=99), "rule", base, run_open()),
        "open: attempt": (
            closed, run_open(run_id="9" * 32, run_dir="x"), "rule", closed, smoke2,
        ),
        "open: run dir": (
            closed, smoke2 | {"run_dir": run_open()["run_dir"]}, "rule", closed, smoke2,
        ),
        "open: not fixed": (base, fixed_run, "rule", fixed, fixed_run),
        "open: smoke of a fixed stage": (fixed, run_open(), "rule", base, run_open()),
        "open: funds": (
            _base(authorise(cap=149)), run_open(), "funds", _base(authorise(cap=150)), run_open(),
        ),
        "reserve: above m": (opened, reserve(amount=51), "rule", opened, reserve(amount=50)),
        "reserve: id twice": (
            open_res, reserve(), "rule", open_res, reserve(request_id="8" * 32),
        ),
        "settle: no reservation": (opened, settle(), "rule", open_res, settle()),
        "settle: twice": (
            _base(run_open(), reserve(), settle()), settle(), "rule", open_res, settle(),
        ),
        "settle: above its reservation": (
            open_res, known, "rule", _base(run_open(), reserve(), OVER), known,
        ),
        "settle: estimate too low": (
            open_res, settle(amount=9, cost="estimated"), "rule", open_res,
            settle(amount=9, cost="known"),
        ),
        "cap_hit: below r": (opened, cap_hit(known=0), "rule", capped, cap_hit()),
        "cap_hit: other total": (capped, cap_hit(known=101), "rule", capped, cap_hit()),
        "cap_hit: twice": (feed(copy.deepcopy(capped), cap_hit()), cap_hit(), "rule", capped,
                           cap_hit()),
        "cap_hit: after a stop": (
            feed(copy.deepcopy(capped), stop(reason="provider")), cap_hit(), "rule", capped,
            cap_hit(),
        ),
        "cut_off: after cap_hit": (
            _base(run_open(), *KNOWN_100, cap_hit(), stop(reason="provider")),
            cut_off(reason="provider"), "rule",
            _base(run_open(), *KNOWN_100, stop(reason="provider")), cut_off(reason="provider"),
        ),
        "cut_off: twice": (feed(copy.deepcopy(poor), cut_off()), cut_off(), "rule", poor,
                           cut_off()),
        "cut_off: provider without its stop": (
            _base(run_open(), stop()), cut_off(reason="provider"), "rule",
            _base(run_open(), stop(reason="provider")), cut_off(reason="provider"),
        ),
        "cut_off: overcharge without its stop": (
            opened, cut_off(reason="overcharge"), "rule",
            _base(run_open(), OVER), cut_off(reason="overcharge"),
        ),
        "cut_off: scope with a stop": (
            feed(copy.deepcopy(poor), stop()), cut_off(), "rule", poor, cut_off(),
        ),
        "cut_off: scope with a reservation": (
            feed(copy.deepcopy(poor), reserve(amount=10)), cut_off(), "rule", poor, cut_off(),
        ),
        "cut_off: scope at the run cap": (
            _base(authorise(cap=150), run_open(), *spend(1, cost="estimated"), *KNOWN_100),
            cut_off(), "rule", poor,
            cut_off(),
        ),
        "cut_off: scope with money left": (
            _base(authorise(cap=150), run_open(), *spend(50), *spend(49)), cut_off(), "rule",
            _base(authorise(cap=150), run_open(), *spend(50), *spend(49),
                  *spend(2, cost="estimated")), cut_off(),
        ),
        "close: reservation": (open_res, run_close(), "rule", opened, run_close()),
        "smoke: open": (opened, smoke_result(), "rule", closed, smoke_result()),
        "smoke: twice": (
            _base(*a_run(), smoke_result()), smoke_result(), "rule", closed, smoke_result(),
        ),
        "smoke: scope": (
            _fixed(*a_run(scope="screening")), smoke_result(), "rule", closed, smoke_result(),
        ),
        "smoke: rehearsal": (
            closed, smoke_result(rehearsal_id=sha("x")), "rule", closed, smoke_result(),
        ),
        "smoke: stop": (
            stopped, smoke_result(), "rule", stopped, smoke_result(clean=False, reasons=["s"]),
        ),
        "smoke: estimate": (
            _base(*a_run(*spend(1, cost="estimated"))), smoke_result(), "rule",
            _base(*a_run(*spend(1))), smoke_result(),
        ),
        "smoke: cap": (
            _base(*a_run(*KNOWN_100, cap_hit())), smoke_result(), "rule",
            _base(*a_run(*KNOWN_100)), smoke_result(),
        ),
        "smoke: cut off": (
            _base(authorise(cap=150), *a_run(*POOR, cut_off())),
            smoke_result(), "rule", closed, smoke_result(),
        ),
        "stop: same reason": (
            _base(run_open(), stop()), stop(), "rule", opened, stop(),
        ),
        "stop: other key": (
            opened, stop(reason="key_leak", fingerprint="0" * 16), "rule", opened,
            stop(reason="key_leak"),
        ),
        "clear: run open": (
            feed(copy.deepcopy(stopped),
                 init(budget_id=B2, campaign="other", workspace="/w2"),
                 authorise(budget_id=B2), run_open(run_id="9" * 32, **in_b)),
            clear_stop(stop_id=stopped_rec["stop_id"]), "open_run", stopped,
            clear_stop(stop_id=stopped_rec["stop_id"]),
        ),
        "clear: unknown": (stopped, clear_stop(), "rule", stopped,
                           clear_stop(stop_id=stopped_rec["stop_id"])),
        "clear: twice": (
            feed(copy.deepcopy(stopped), clear_stop(stop_id=stopped_rec["stop_id"])),
            clear_stop(stop_id=stopped_rec["stop_id"]), "rule", stopped,
            clear_stop(stop_id=stopped_rec["stop_id"]),
        ),
        "clear: other campaign": (
            feed(copy.deepcopy(stopped), init(budget_id=B2, campaign="other", workspace="/w2")),
            clear_stop(stop_id=stopped_rec["stop_id"], **in_b), "rule", stopped,
            clear_stop(stop_id=stopped_rec["stop_id"]),
        ),
        "end: run open": (opened, campaign_end(), "open_run", closed, campaign_end()),
        "end: lost workspace with a reservation": (
            feed(copy.deepcopy(open_res), stop(reason="unscanned")), campaign_end(), "open_run",
            _base(run_open(), stop(reason="unscanned")), campaign_end(),
        ),
        "end: the lost run is another campaign's": (
            _with_b(run_open(**in_b), stop(reason="unscanned", **in_b)), campaign_end(),
            "open_run", base, campaign_end(),
        ),
        "reconcile: run open": (
            feed(copy.deepcopy(closed), smoke2), reconcile(), "open_run", closed, reconcile(),
        ),
        "reconcile: unknown run": (
            closed, reconcile(last_run="9" * 32), "rule", closed, reconcile(),
        ),
        "reconcile: older run": (
            feed(copy.deepcopy(closed), smoke2, run_close(run_id="9" * 32)), reconcile(), "rule",
            feed(copy.deepcopy(closed), smoke2, run_close(run_id="9" * 32)),
            reconcile(last_run="9" * 32),
        ),
        "reconcile: passed is wrong": (
            closed, reconcile(console=10_001), "rule", closed, reconcile(console=10_000),
        ),
        "reconcile: failed is wrong": (
            closed, reconcile(passed=False), "rule", closed,
            reconcile(console=10_001, passed=False),
        ),
        "reconcile: after a failure": (failed, reconcile(checkpoint="confirmation"), "reconcile",
                                       closed, reconcile(checkpoint="confirmation")),
        "reconcile: twice": (
            feed(copy.deepcopy(closed), reconcile()), reconcile(), "rule", closed, reconcile(),
        ),
        "correction: nothing failed": (
            closed, reconcile(corrects=FAILED["reconcile_id"], correction="t"), "rule", failed,
            reconcile(corrects=FAILED["reconcile_id"], correction="t"),
        ),
        "correction: other record": (
            failed, reconcile(corrects="1" * 32, correction="t"), "rule", failed,
            reconcile(corrects=FAILED["reconcile_id"], correction="t"),
        ),
        "correction: other checkpoint": (
            failed,
            reconcile(corrects=FAILED["reconcile_id"], correction="t", checkpoint="confirmation"),
            "rule", failed, reconcile(corrects=FAILED["reconcile_id"], correction="t"),
        ),
    }  # fmt: skip


CASES = _cases()


@pytest.mark.parametrize("name", CASES)
def test_each_rule(name: str) -> None:
    state, bad, code, good_state, good = CASES[name]
    refused(state, bad, code)
    accepted(good_state, good)


def test_a_retired_key_has_its_own_code() -> None:
    leak = stop(reason="key_leak")
    state = _base(*a_run(leak), clear_stop(stop_id=leak["stop_id"]))
    again = run_open(run_id=nid(), attempt=2)
    refused(state, again, "retired")
    accepted(state, again | {"fingerprint": "0" * 16})


def test_the_first_code_wins() -> None:
    leak = stop(reason="key_leak")
    closed = [*a_run(leak)]
    new = run_open(run_id=nid(), attempt=1, r=99)  # wrong r and attempt, retired key
    ended = _base(*closed, campaign_end())
    refused(ended, new | {"at": -1}, "shape")
    refused(ended, new | {"budget_id": B2}, "rule")
    refused(ended, new, "ended")
    refused(ended, reserve(), "rule")  # a closed run comes before the end of the campaign
    other = init(budget_id=B2, campaign="other", workspace="/w2")
    in_b = {"budget_id": B2}
    busy = _base(*closed, other, authorise(**in_b),
                 run_open(run_id=nid(), fingerprint="0" * 16, **in_b))  # fmt: skip
    refused(busy, new, "open_run")
    refused(_base(*closed), new, "stopped")
    both = _base(*a_run(stop(), leak), FAILED)
    refused(both, new, "stopped")
    cleared = _base(*closed, FAILED, clear_stop(stop_id=leak["stop_id"]))
    refused(cleared, new, "reconcile")
    refused(_base(*closed, clear_stop(stop_id=leak["stop_id"])), new, "retired")
    low = _base(authorise(cap=10))
    refused(low, run_open(r=99), "rule")  # every other rule comes before funds
    refused(low, run_open(), "funds")


def test_run_open_at_the_exact_limit() -> None:
    state = _base(*a_run(*spend(50)), authorise(cap=200))
    accepted(state, run_open(run_id=nid(), attempt=2))
    refused(state, run_open(run_id=nid(), attempt=2, m=51), "funds")


# --- admission --------------------------------------------------------------------------------


def test_admission_order() -> None:
    opened = _base(run_open())
    assert bd.admission(opened, RUN, 50) == "admit"
    assert bd.admission(opened, RUN, 51) == "internal"
    capped = _base(run_open(), *KNOWN_100)
    assert bd.admission(capped, RUN, 1) == "cap_hit"
    assert bd.admission(capped, RUN, 51) == "cap_hit"  # before internal
    waiting = _base(run_open(), *(reserve(request_id=nid(), amount=50) for _ in range(3)))
    assert bd.admission(waiting, RUN, 1) == "wait"
    assert bd.admission(waiting, RUN, 51) == "internal"  # before wait
    tight = _base(
        authorise(cap=150), run_open(), *spend(50, cost="estimated"),
        reserve(request_id=nid(), amount=50),
    )  # fmt: skip
    assert bd.admission(tight, RUN, 50) == "admit"
    assert bd.admission(feed(tight, reserve(request_id=nid(), amount=40)), RUN, 11) == "wait"
    poor = _base(authorise(cap=150), run_open(), *spend(50, cost="estimated"),
                 *spend(50, cost="estimated"), *spend(1, cost="estimated"))  # fmt: skip
    assert bd.admission(poor, RUN, 50) == "scope"
    assert bd.admission(poor, RUN, 51) == "internal"  # before scope
    assert bd.admission(poor, RUN, 49) == "admit"
    # cap_hit comes before scope and wait: here all of them apply
    both = _base(authorise(cap=150), run_open(), *spend(1, cost="estimated"), *KNOWN_100)
    assert both.campaigns[B].spent["smoke-screening"] + 50 > 150
    assert bd.admission(both, RUN, 50) == "cap_hit"
    last = reserve(request_id=nid(), amount=50)
    racing = _base(run_open(), *spend(50), reserve(amount=50), last, settle(amount=50))
    assert racing.runs[RUN].known == 100 and racing.runs[RUN].open_amount == 50
    assert bd.admission(racing, RUN, 1) == "cap_hit"
    # refused comes before wait
    assert bd.admission(feed(waiting, stop()), RUN, 1) == "refused"


def test_after_a_scope_cut_off_a_smaller_request_is_refused_too() -> None:
    state = _base(authorise(cap=150), run_open(), *POOR)
    assert bd.admission(state, RUN, 49) == "admit" and not state.runs[RUN].stops
    state = feed(state, cut_off())
    assert [bd.admission(state, RUN, n) for n in (1, 49, 50, 51)] == ["refused"] * 4
    refused(state, reserve(amount=49))


@pytest.mark.parametrize(
    "build", [run_close, reserve, settle, cap_hit, cut_off, stop, smoke_result]
)
def test_the_early_run_check_covers_every_kind(build: Callable[..., Rec]) -> None:
    # in an ended campaign, "rule" can only come from the early check
    ended = _with_b(*a_run(), campaign_end(), run_open(run_id="9" * 32, budget_id=B2))
    refused(ended, build(run_id=nid()))
    refused(ended, build(run_id="9" * 32))
    if build is not smoke_result:
        refused(ended, build())


def test_a_scope_cut_off_needs_that_the_largest_request_does_not_fit() -> None:
    state = _base(authorise(cap=150), run_open(), *spend(50), *spend(50, cost="estimated"))
    assert bd.admission(state, RUN, 50) == "admit"  # 100 + 50 is exactly the cap
    refused(state, cut_off())
    accepted(feed(state, *spend(1, cost="estimated")), cut_off())


@pytest.mark.parametrize("build", [reserve, cap_hit])
def test_no_new_spending_records_after_the_end(build: Callable[..., Rec]) -> None:
    refused(_base(run_open(), *KNOWN_100, OVER), build(), "ended")


def test_stop_and_reconcile_ids_are_never_used_twice() -> None:
    first, ok = stop(), reconcile()
    state = _base(run_open(), first)
    refused(state, stop(reason="provider", stop_id=first["stop_id"]))
    accepted(state, stop(reason="provider"))
    refused(state, stop(reason="provider", stop_id=RUN))  # an id of another type
    closed = _base(*a_run(), ok)
    again = reconcile(checkpoint="confirmation", reconcile_id=ok["reconcile_id"])
    refused(closed, again)
    accepted(closed, again | {"reconcile_id": nid()})


def test_an_estimate_is_never_below_its_reservation() -> None:
    state = _base(run_open(), reserve())
    for low in (0, 9):
        refused(state, settle(amount=low, cost="estimated"))
    accepted(state, settle(amount=10, cost="estimated"))
    state = feed(state, settle(amount=10, cost="estimated"), run_close())
    refused(state, smoke_result())
    accepted(state, smoke_result(clean=False, reasons=["estimated"]))


@pytest.mark.parametrize(
    "ending",
    [
        [run_close()],
        [*KNOWN_100, cap_hit()],
        [stop(reason="provider"), cut_off(reason="provider")],
        *([stop(reason=reason)] for reason in sorted(bd.STOP_REASONS)),
    ],
)
def test_after_any_ending_every_request_is_refused(ending: list[Rec]) -> None:
    state = _base(run_open(), *ending)
    for amount in (1, 50, 51):
        assert bd.admission(state, RUN, amount) == "refused"


def test_admission_caller_errors() -> None:
    state = _base(run_open())
    for bad in (0, -1, True, 1.0):
        with pytest.raises(ValueError):
            bd.admission(state, RUN, bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        bd.admission(state, nid(), 1)


def test_a_huge_amount_is_a_result_not_an_error() -> None:
    state = _base(run_open())
    assert bd.admission(state, RUN, 2**63) == "internal"
    assert bd.admission(feed(state, stop()), RUN, 2**63) == "refused"


def test_the_run_cap_ignores_the_request_size() -> None:
    state = _base(run_open(), *spend(50), *spend(49))
    assert [bd.admission(state, RUN, n) for n in (1, 50)] == ["admit", "admit"]
    state = feed(state, *spend(1))
    assert [bd.admission(state, RUN, n) for n in (1, 50)] == ["cap_hit", "cap_hit"]


def test_one_request_always_fits_rule_2() -> None:
    state = _base(run_open())
    for known in range(100):
        state.runs[RUN].known = known
        assert {bd.admission(state, RUN, n) for n in range(1, 51)} == {"admit"}


def test_estimated_charges_use_up_only_the_scope() -> None:
    state = _base(run_open())
    for _ in range(19):
        state = feed(state, *spend(50, cost="estimated"))
    assert state.runs[RUN].estimated == 950 > 150
    assert bd.admission(state, RUN, 50) == "admit"  # fits exactly
    state = feed(state, *spend(1, cost="estimated"))
    assert bd.admission(state, RUN, 50) == "scope"
    assert bd.admission(state, RUN, 49) == "admit"
    accepted(state, cut_off())


def test_waiting_and_then_scope() -> None:
    state = _base(authorise(cap=150), run_open(), *spend(50, cost="estimated"))
    state = feed(state, reserve(amount=50), reserve(request_id="8" * 32, amount=50))
    assert bd.admission(state, RUN, 10) == "wait"
    state = feed(state, settle(amount=50, cost="estimated"))
    assert bd.admission(state, RUN, 10) == "wait"
    state = feed(state, settle(request_id="8" * 32, amount=50, cost="estimated"))
    assert bd.admission(state, RUN, 10) == "scope"


def test_a_changed_cap_applies_to_the_next_run() -> None:
    state = _base(run_open(), authorise(cap=1))
    assert bd.admission(state, RUN, 50) == "admit"
    state = feed(state, run_close())
    refused(state, run_open(run_id=nid(), attempt=2), "funds")


def _random_records(rng: random.Random, *, estimates: bool) -> Iterator[tuple[bd.State, Rec]]:
    """A random valid run, one applied record at a time, checked against its limits."""
    state = _base(authorise(cap=400), run_open())
    run = state.runs[RUN]
    for _ in range(40):
        rec: Rec | None = None
        if run.reservations and rng.random() < 0.5:
            rid = rng.choice(sorted(run.reservations))
            amount, cost = run.reservations[rid], "estimated"
            if not (estimates and rng.random() < 0.4):
                amount, cost = rng.randint(0, amount), "known"
            rec = settle(request_id=rid, amount=amount, cost=cost)
        else:
            amount = rng.randint(1, 50)
            if bd.admission(state, RUN, amount) == "admit":
                rec = reserve(request_id=nid(), amount=amount)
        if rec is not None:
            state = bd.apply(state, rec)
            yield state, rec


@pytest.mark.parametrize("estimates", [False, True])
def test_the_run_and_the_scope_never_pass_their_limits(estimates: bool) -> None:
    rng = random.Random(0)
    for _ in range(250):
        first = [host(), init(), authorise(), authorise(scope="screening")]
        recs = [*first, authorise(cap=400), run_open()]
        state = None
        for state, rec in _random_records(rng, estimates=estimates):
            recs.append(rec)
            run = state.runs[RUN]
            assert run.known + run.open_amount <= run.r + run.m
            spent = state.campaigns[B].spent.get("smoke-screening", 0)
            assert spent == run.known + run.estimated
            assert spent + run.open_amount <= run.cap
        assert state is not None and bd.replay(recs) == state


# --- stops, ends and evidence -----------------------------------------------------------------


@pytest.mark.parametrize("cost", ["known", "estimated"])
def test_an_overcharge_is_stopped_before_it_is_settled(cost: str) -> None:
    state = _base(run_open(), reserve())
    over = settle(amount=11, cost=cost)
    refused(state, over)
    state = feed(state, OVER)
    assert state.campaigns[B].ended
    state = feed(state, over, cut_off(reason="overcharge"), run_close())
    assert state.campaigns[B].spent["smoke-screening"] == 11
    for rec in (run_open(run_id=nid(), attempt=2), authorise(), reconcile(),
                clear_stop(stop_id=OVER["stop_id"]), campaign_end(), stage_fixed()):  # fmt: skip
        refused(state, rec, "ended")
    accepted(state, smoke_result(clean=False, reasons=["overcharge"]))


@pytest.mark.parametrize("reason", sorted(bd.RETIRING))
def test_retired_keys_are_refused_in_every_campaign(reason: str) -> None:
    leak = stop(reason=reason)
    state = _with_b(*a_run(leak))
    other = run_open(run_id=nid(), budget_id=B2)
    refused(state, other, "retired")
    state = feed(state, clear_stop(stop_id=leak["stop_id"]))
    refused(state, other, "retired")
    accepted(state, other | {"fingerprint": "0" * 16})


def test_the_second_internal_stop_for_a_key_ends_the_campaign() -> None:
    first, r2 = stop(), nid()
    state = _base(*a_run(first), clear_stop(stop_id=first["stop_id"]))
    same = feed(copy.deepcopy(state), run_open(run_id=r2, attempt=2), stop(run_id=r2))
    assert same.campaigns[B].ended and not state.campaigns[B].ended
    accepted(same, run_close(run_id=r2))
    other = feed(state, run_open(run_id=r2, key_id="another"), stop(run_id=r2))
    assert not other.campaigns[B].ended


def test_only_one_failed_reconciliation_and_one_correction() -> None:
    state = _base(*a_run(), FAILED)
    assert state.campaigns[B].failed_reconcile == FAILED["reconcile_id"]
    over = {"corrects": FAILED["reconcile_id"], "correction": "typo"}
    good = feed(copy.deepcopy(state), reconcile(**over))
    assert good.campaigns[B].failed_reconcile is None and not good.campaigns[B].ended
    accepted(good, run_open(run_id=nid(), attempt=2))
    refused(good, reconcile(**over))
    bad = feed(state, reconcile(console=20_000, passed=False, **over))
    assert bad.campaigns[B].ended
    refused(bad, reconcile(**over), "ended")


def test_reconcile_limits() -> None:
    for known, tolerance in ((0, 10_000), (999_999, 10_000), (2_000_000, 20_000)):
        low, high = known - tolerance, known + 500 + tolerance
        assert bd.reconcile_passes(known, 500, low) and bd.reconcile_passes(known, 500, high)
        assert not bd.reconcile_passes(known, 500, low - 1)
        assert not bd.reconcile_passes(known, 500, high + 1)


def test_reconcile_counts_every_scope_of_its_campaign_only() -> None:
    r2, r3 = nid(), nid()
    big = {"cap": 10**7, "r": 10**6, "provider_limit": 10**8}
    state = _with_b(
        authorise(**big), authorise(budget_id=B2, **big), authorise(scope="screening", **big),
        *a_run(*spend(30_000), r=10**6, m=30_000),
        *a_run(*spend(30_000, run_id=r2, budget_id=B2), run_id=r2, budget_id=B2, r=10**6,
               m=30_000),
        stage_fixed(r=10**6),
        *a_run(*spend(5_000, run_id=r3, cost="estimated"), run_id=r3, scope="screening", attempt=2,
               r=10**6, m=30_000),
    )  # fmt: skip
    accepted(state, reconcile(last_run=r3, console=45_000))
    refused(state, reconcile(last_run=r3, console=45_001))
    accepted(state, reconcile(last_run=r3, console=20_000))
    refused(state, reconcile(last_run=r3, console=19_999))


def test_later_parts_can_read_the_evidence() -> None:
    result, passed = smoke_result(), reconcile()
    later = authorise(at=0, cap=2000)  # clocks can go backwards
    recs = [host(), init(), authorise(), *a_run(), result, passed, later]
    state = bd.replay(recs)
    assert state is not None
    assert state.smoke_results == {RUN: result} and state.reconciles == [passed]
    assert state.closed == {B: [RUN]} and state.count == len(recs) == 8
    assert state.campaigns[B].authorisations == [(3, recs[2]), (8, later)]
    assert state.campaigns[B].authorised == {"smoke-screening": later}


def test_a_lost_workspace_can_be_closed() -> None:
    state = _with_b(run_open(), *spend(10))
    refused(state, campaign_end(), "open_run")
    state = feed(state, reserve(), stop(reason="unscanned"))
    refused(state, campaign_end(), "open_run")  # a reservation is still open
    state = feed(state, settle(cost="estimated"), campaign_end(), run_close())
    assert state.open_run is None and state.campaigns[B].ended
    accepted(state, run_open(run_id=nid(), budget_id=B2, fingerprint="0" * 16))


@pytest.mark.parametrize("how", ["overcharge", "internal"])
def test_a_lost_workspace_after_an_automatic_end(how: str) -> None:
    if how == "overcharge":
        state = _with_b(run_open(), OVER)
        run_id = RUN
    else:
        first, run_id = stop(), nid()
        state = _with_b(*a_run(first), clear_stop(stop_id=first["stop_id"]),
                        run_open(run_id=run_id, attempt=2), stop(run_id=run_id))  # fmt: skip
    refused(state, campaign_end(), "ended")
    state = feed(state, stop(run_id=run_id, reason="unscanned"))
    refused(state, campaign_end(), "ended")
    state = feed(state, run_close(run_id=run_id))
    accepted(state, run_open(run_id=nid(), budget_id=B2, fingerprint="0" * 16))


def test_campaigns_are_independent() -> None:
    other = run_open(run_id=nid(), budget_id=B2)
    for mine in ([stop()], [OVER], spend(50)):
        accepted(_with_b(*a_run(*mine)), other)
    accepted(_with_b(*a_run(), FAILED), other)
    accepted(_with_b(campaign_end()), other)
    assert _with_b(*a_run(*spend(50))).campaigns[B2].spent.get("smoke-screening", 0) == 0


def test_fixed_stages() -> None:
    state = _fixed(authorise(scope="smoke-confirmation"), authorise(r=7))
    refused(state, run_open(r=7))
    accepted(state, run_open(scope="smoke-confirmation"))
    state = feed(state, authorise(scope="screening", cap=5000))
    refused(state, authorise(scope="screening", cap=5000, r=101))


def test_apply_keeps_copies() -> None:
    auth, fix = authorise(cap=500), stage_fixed()
    state = _base(auth, fix)
    auth["cap"] = 1
    fix["header"]["arms"].append("x")
    assert state.campaigns[B].authorised["smoke-screening"]["cap"] == 500
    assert state.campaigns[B].fixed["screening"]["header"]["arms"] == ["baseline"]


def test_replay_continues_and_names_the_record_but_no_value() -> None:
    assert bd.replay([]) is None
    state = bd.replay([host(), init()])
    assert state is not None and bd.replay([], state, start=2) is state
    secret = authorise(scope="SECRET")
    for recs, start, prior in (([host(), init(), secret], 0, None), ([secret], 2, state)):
        with pytest.raises(bl.JournalInvalid) as err:
            bd.replay(recs, prior, start=start)
        text = str(err.value)
        assert "record 3" in text and "authorise" in text and "SECRET" not in text


def test_fingerprint() -> None:
    assert bd.fingerprint("ab", "c") == hashlib.sha256(b"abc").hexdigest()[:16]


# --- the store --------------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _fresh_process() -> Iterator[None]:
    bl._marks.clear()
    yield
    bl._marks.clear()


def put(store: bd.Budget, *recs: Rec) -> None:
    for rec in recs:
        store.write(lambda _state, rec=rec: rec)  # type: ignore[misc]


def journal(parent: Path) -> Path:
    return parent / "budget" / "journal.jsonl"


def new_store(parent: Path, *recs: Rec) -> bd.Budget:
    store = bd.Budget.create(parent, clock=lambda: 1.5)
    put(store, init(), authorise(), *recs)
    return store


def _raiser(exc: BaseException) -> Callable[..., Any]:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise exc

    return fail


def _python(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    names = ("HOME", "USERPROFILE", "PATH", "SYSTEMROOT")
    env = {k: os.environ[k] for k in names if k in os.environ}
    return subprocess.run(
        [sys.executable, "-c", code, *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )


def test_create_and_reopen(tmp_path: Path) -> None:
    store = bd.Budget.create(tmp_path, clock=lambda: 7.9)
    state = store.view()
    (first,), _ = bl.decode(journal(tmp_path).read_bytes())
    bd.check_shape(first)
    assert first["at"] == 7 and (state.host_id, state.salt) == (first["host_id"], first["salt"])
    put(store, init())
    assert bd.Budget(tmp_path).view() == store.view()
    before = journal(tmp_path).read_bytes()
    with pytest.raises(bl.JournalExists):
        bd.Budget.create(tmp_path)
    assert journal(tmp_path).read_bytes() == before
    assert bd.new_id() != bd.new_id() and bd._id(bd.new_id())


def test_write_returns_only_after_the_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = new_store(tmp_path)
    real, seen = bl.sync_file, []

    def sync(fd: int) -> None:
        assert store._state is not None
        seen.append((journal(tmp_path).read_bytes().endswith(b"\n"), store._state.open_run))
        real(fd)

    monkeypatch.setattr(bl, "sync_file", sync)
    written = store.write(lambda _: {k: v for k, v in run_open().items() if k != "at"})
    assert seen == [(True, None)] and written == run_open()
    assert bl.decode(journal(tmp_path).read_bytes())[0][-1] == written
    assert store.view().open_run == RUN


def test_a_refused_record_is_not_written(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    before = journal(tmp_path).read_bytes()
    with pytest.raises(bd.RecordRefused):
        put(store, run_close())
    with pytest.raises(ZeroDivisionError):
        store.write(lambda _: {"x": 1 // 0})
    assert store.write(lambda _: None) is None
    assert journal(tmp_path).read_bytes() == before
    put(store, run_open())


@pytest.mark.parametrize("exc", [OSError("mine"), StoreBusy("mine")])
def test_errors_from_build_pass_unchanged(tmp_path: Path, exc: Exception) -> None:
    store = new_store(tmp_path)
    before = journal(tmp_path).read_bytes()
    with pytest.raises(type(exc)) as err:
        store.write(_raiser(exc))
    assert err.value is exc and journal(tmp_path).read_bytes() == before
    put(store, run_open())


def test_view_and_records_are_copies(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    given = stage_fixed() | {"header": {"arms": ["a"]}}
    put(store, authorise(scope="screening"))
    returned = store.write(lambda _: given)
    before = store.view()
    given["header"]["arms"].append("x")
    assert returned is not None
    returned["header"]["arms"].append("y")  # type: ignore[index]
    changed = store.view()
    for f in dataclasses.fields(changed.campaigns[B]):
        setattr(changed.campaigns[B], f.name, None)
    for f in dataclasses.fields(changed):
        value = getattr(changed, f.name)
        if isinstance(value, dict | set | list):
            value.clear()
        setattr(changed, f.name, None)
    assert store.view() == before == bd.Budget(tmp_path).view()


def test_a_record_that_does_not_survive_the_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = new_store(tmp_path, authorise(scope="screening"))
    before = journal(tmp_path).read_bytes()
    deep: Any = {}
    for _ in range(5000):
        deep = {"d": deep}
    with monkeypatch.context() as m:
        m.setattr(bd, "check_shape", lambda _rec: None)
        for bad in ({"a": (1,)}, {1: 0}, {"a": object()}, {"a": float("nan")}, deep):
            with pytest.raises(bd.RecordRefused) as err:
                put(store, stage_fixed() | {"header": bad})
            assert err.value.code == "shape"
    assert journal(tmp_path).read_bytes() == before
    put(store, stage_fixed())


def test_another_process_is_seen_before_the_check(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    store.view()
    code = (
        "import json, sys\nfrom pathlib import Path\nfrom bench import budget as bd\n"
        "bd.Budget(Path(sys.argv[1])).write(lambda _: json.loads(sys.argv[2]))\n"
    )
    proc = _python(code, str(tmp_path), json.dumps(authorise(cap=149)))
    assert proc.returncode == 0, proc.stderr
    with pytest.raises(bd.RecordRefused) as err:
        put(store, run_open())
    assert err.value.code == "funds"


def test_a_failed_sync_ends_this_store_and_a_new_process_counts_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = new_store(tmp_path, run_open())
    with monkeypatch.context() as m:
        m.setattr(bl, "sync_file", _raiser(OSError("x")))
        with pytest.raises(bl.JournalFailed):
            put(store, reserve())
    for use in (store.view, lambda: put(store, settle()), bd.Budget(tmp_path).view):
        with pytest.raises(bl.JournalFailed):
            use()
    bl._marks.clear()  # a new process
    assert bd.Budget(tmp_path).view().runs[RUN].reservations == {"d" * 32: 10}


INTERRUPTIONS = [KeyboardInterrupt(), MemoryError()]


@pytest.mark.parametrize("exc", INTERRUPTIONS, ids=["interrupt", "memory"])
@pytest.mark.parametrize(
    "step", ["after_read", "in_replay", "in_append", "before_apply", "in_apply"]
)
def test_an_interruption_never_loses_or_repeats_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, exc: BaseException
) -> None:
    store = new_store(tmp_path, run_open(), reserve())
    charge = settle()
    if step in ("after_read", "in_replay"):  # the charge comes from another writer
        put(bd.Budget(tmp_path), charge)
        use: Callable[[], Any] = store.view
    else:
        use = lambda: put(store, charge)  # noqa: E731
    real_apply, real_settle = bd.apply, bd._settle

    def part_apply(run: Any, campaign: Any, rec: Any) -> None:
        real_settle(run, campaign, rec)
        raise exc

    with monkeypatch.context() as m:
        if step == "after_read":
            m.setattr(bd, "replay", _raiser(exc))
        elif step == "before_apply":
            m.setattr(bd, "apply", _raiser(exc))
        elif step == "in_append":
            m.setattr(bl, "sync_file", _raiser(exc))
        else:
            m.setattr(bd, "_settle", part_apply)
        expected: type[BaseException] = type(exc)
        if isinstance(exc, MemoryError) and step in ("before_apply", "in_apply"):
            expected = bl.JournalFailed  # an Exception after the append
        with pytest.raises(expected):
            use()
    assert bd.apply is real_apply
    before = journal(tmp_path).read_bytes()
    assert before.count(b'"settle"') == 1
    for again in (store.view, lambda: put(store, charge)):
        with pytest.raises(bl.JournalFailed):
            again()
    if step == "in_append":
        with pytest.raises(bl.JournalFailed):
            bd.Budget(tmp_path).view()
        bl._marks.clear()  # a new process
    fresh = bd.Budget(tmp_path)
    assert fresh.view().runs[RUN].known == 10 and not fresh.view().runs[RUN].reservations
    code = (
        "import sys\nfrom pathlib import Path\nfrom bench import budget as bd\n"
        "run = bd.Budget(Path(sys.argv[1])).view().runs[sys.argv[2]]\n"
        "print(run.known, len(run.reservations))\n"
    )
    assert _python(code, str(tmp_path), RUN).stdout.split() == ["10", "0"]
    with pytest.raises(bd.RecordRefused):
        put(fresh, charge)
    assert journal(tmp_path).read_bytes() == before


@pytest.mark.parametrize("exc", [bd.RecordRefused("funds", "x"), ValueError("x")])
def test_an_error_after_the_append_is_never_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    store = new_store(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(bd, "apply", _raiser(exc))
        with pytest.raises(bl.JournalFailed):
            put(store, run_open())
    with pytest.raises(bl.JournalFailed):
        store.view()
    assert bd.Budget(tmp_path).view().open_run == RUN


def _histories() -> dict[str, list[Rec]]:
    """For each kind, a valid history that ends with it."""
    leak = stop(reason="key_leak")
    return {
        "init": [init()],
        "authorise": [init(), authorise()],
        "stage_fixed": [init(), authorise(scope="screening"), stage_fixed()],
        "run_open": [init(), authorise(), run_open()],
        "reserve": [init(), authorise(), run_open(), reserve()],
        "settle": [init(), authorise(), run_open(), reserve(), settle()],
        "cap_hit": [init(), authorise(), run_open(), *KNOWN_100, cap_hit()],
        "cut_off": [init(), authorise(cap=150), run_open(), *POOR, cut_off()],
        "run_close": [init(), authorise(), *a_run()],
        "smoke_result": [init(), authorise(), *a_run(), smoke_result()],
        "stop": [init(), authorise(), run_open(), leak],
        "clear_stop": [init(), authorise(), *a_run(leak), clear_stop(stop_id=leak["stop_id"])],
        "campaign_end": [init(), campaign_end()],
        "reconcile": [init(), authorise(), *a_run(), reconcile()],
    }


HISTORIES = _histories()


def test_the_histories_cover_every_kind() -> None:
    assert set(HISTORIES) == set(NAMES) - {"host"}
    assert all(recs[-1]["kind"] == kind for kind, recs in HISTORIES.items())


@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("kind", HISTORIES)
def test_recovery_after_every_record_type(tmp_path: Path, kind: str, synced: bool) -> None:
    recs = HISTORIES[kind]
    code = (
        "import json, os, sys\nfrom pathlib import Path\n"
        "from bench import budget as bd, budget_log as bl\n"
        "parent, synced, recs = Path(sys.argv[1]), sys.argv[2] == 'True', json.load(sys.stdin)\n"
        "store = bd.Budget.create(parent)\n"
        "for rec in recs[:-1]:\n    store.write(lambda _: rec)\n"
        "store.view()  # its first read syncs what it found\n"
        "real = bl.sync_file\n"
        "def die(fd):\n    if synced:\n        real(fd)\n    os._exit(9)\n"
        "bl.sync_file = die\nstore.write(lambda _: recs[-1])\n"
    )
    names = ("HOME", "USERPROFILE", "PATH", "SYSTEMROOT")
    env = {k: os.environ[k] for k in names if k in os.environ}
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), str(synced)],
        cwd=REPO_ROOT, env=env, input=json.dumps(recs), capture_output=True, text=True,
    )  # fmt: skip
    assert proc.returncode == 9, proc.stderr
    store = bd.Budget(tmp_path)
    state = store.view()
    assert state.count == len(recs) + 1
    charges = [r["amount"] for r in recs if r["kind"] == "settle"]
    assert sum(sum(c.spent.values()) for c in state.campaigns.values()) == sum(charges)
    put(store, init(budget_id=B2, campaign="other", workspace="/w2"))
    assert bd.Budget(tmp_path).view() == store.view()


def test_a_busy_lock_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = new_store(tmp_path)
    monkeypatch.setattr(bl, "LOCK_TIMEOUT_S", 0.05)
    for hold, rec in ((bl.journal_lock(tmp_path), run_open()), (store._lock, reserve())):
        before = journal(tmp_path).read_bytes()
        with hold, pytest.raises(bl.JournalBusy):
            put(store, rec)
        assert journal(tmp_path).read_bytes() == before
        put(store, rec)


def test_both_locks_share_one_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a fake clock: no real waiting, so a slow machine cannot change the result."""
    store = new_store(tmp_path)
    now, waits = [100.0], []

    class SlowLock:
        def acquire(self, timeout: float) -> bool:
            waits.append(timeout)
            now[0] += 20.0  # the thread lock takes 20 of the 30 seconds
            return True

        def release(self) -> None:
            pass

    def never_free(_path: Path, timeout: float | None = None) -> Any:
        waits.append(timeout)
        raise StoreBusy("held")

    before = journal(tmp_path).read_bytes()
    with monkeypatch.context() as m:
        m.setattr(bd, "time", SimpleNamespace(monotonic=lambda: now[0]))
        m.setattr(store, "_lock", SlowLock())
        m.setattr(bl, "locked", never_free)
        with pytest.raises(bl.JournalBusy):
            put(store, run_open())
    assert waits == [30.0, 10.0] and journal(tmp_path).read_bytes() == before
    put(store, run_open())


def test_refused_and_invalid_are_different(tmp_path: Path) -> None:
    store = new_store(tmp_path, authorise(cap=149))
    with pytest.raises(bd.RecordRefused) as refusal:
        put(store, run_open())
    assert refusal.value.code == "funds"
    count = store.view().count
    with journal(tmp_path).open("ab") as fh:
        fh.write(b"".join(map(bl.encode, (authorise(), run_close(), authorise()))))
    for use in (store.view, store.view, lambda: put(store, run_open()), bd.Budget(tmp_path).view):
        with pytest.raises(bl.JournalInvalid, match=f"record {count + 2}:"):
            use()


def test_invalid_history_is_never_extended(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    with journal(tmp_path).open("ab") as fh:
        fh.write(b"nonsense\n")
    before = journal(tmp_path).read_bytes()
    for use in (store.view, lambda: put(store, run_open()), store.view):
        with pytest.raises(bl.JournalInvalid, match="record 4 "):
            use()
    assert journal(tmp_path).read_bytes() == before


def test_errors_keep_their_type(tmp_path: Path) -> None:
    store = bd.Budget(tmp_path)
    for use in (store.view, lambda: put(store, init())):
        with pytest.raises(bl.JournalMissing):
            use()
    box = tmp_path / "budget"
    box.mkdir(mode=0o700)
    with pytest.raises(bl.JournalLost):
        store.view()
    box.rmdir()
    new_store(tmp_path)
    assert store.view().count == 3
    put(store, run_open())


def test_a_file_replaced_during_a_write_is_permanently_invalid(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    path = journal(tmp_path)

    def replace_file(_state: bd.State) -> Rec:
        other = path.with_name("copy")
        other.write_bytes(path.read_bytes())
        other.chmod(0o600)
        os.replace(other, path)
        return run_open()

    before = path.read_bytes()
    for use in (lambda: store.write(replace_file), store.view, lambda: put(store, run_open())):
        with pytest.raises(bl.JournalInvalid):
            use()
    assert path.read_bytes() == before


def test_a_caller_error_in_append_does_not_block_the_store(tmp_path: Path) -> None:
    store = new_store(tmp_path)
    extra = authorise(cap=2000)

    def ignore_the_lock(_state: bd.State) -> Rec:
        with journal(tmp_path).open("ab") as fh:
            fh.write(bl.encode(extra))
        return run_open()

    with pytest.raises(bl.JournalUsage):
        store.write(ignore_the_lock)
    state = store.view()
    assert state.campaigns[B].authorised["smoke-screening"] == extra and state.open_run is None
    put(store, run_open())


def test_an_error_after_the_append_hides_its_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = new_store(tmp_path)
    monkeypatch.setattr(bd, "apply", _raiser(KeyError("SECRET")))
    with pytest.raises(bl.JournalFailed) as err:
        put(store, run_open())
    assert err.value.__cause__ is None and err.value.__context__ is None
    assert "SECRET" not in str(err.value)


def test_a_lost_parent_is_permanent(tmp_path: Path) -> None:
    parent = tmp_path / "state"
    store = new_store(parent)
    store.view()
    parent.rename(tmp_path / "away")
    for use in (store.view, lambda: put(store, run_open())):
        with pytest.raises(bl.JournalInvalid):
            use()
    (tmp_path / "away").rename(parent)
    with pytest.raises(bl.JournalInvalid):
        store.view()
    assert bd.Budget(parent).view().count == 3


def test_a_missing_parent(tmp_path: Path) -> None:
    parent = tmp_path / "state"
    store = bd.Budget(parent)
    for use in (store.view, lambda: put(store, init())):
        with pytest.raises(bl.JournalMissing):
            use()
        assert not parent.exists()
    bd.Budget.create(parent)
    assert store.view().count == 1
    with pytest.raises(bl.JournalMissing):
        bd.Budget.create(tmp_path / "a" / "b")


def test_parallel_reservations_never_pass_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = new_store(tmp_path, run_open())
    monkeypatch.setattr(bl, "_full_sync", lambda fd: None)  # speed; syncs are tested elsewhere
    errors: list[BaseException] = []

    def work(seed: int) -> None:
        rng = random.Random(seed)
        try:
            for _ in range(20):
                amount, rid = rng.randint(1, 50), bd.new_id()

                def build(
                    state: bd.State, amount: int = amount, rid: str = rid
                ) -> Mapping[str, Any] | None:
                    if bd.admission(state, RUN, amount) != "admit":
                        return None
                    return reserve(request_id=rid, amount=amount)

                if store.write(build) is not None:
                    put(store, settle(request_id=rid, amount=amount))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    state = store.view()
    run = state.runs[RUN]
    assert run.r <= run.known <= run.r + run.m and not run.reservations
    assert bd.replay(bl.decode(journal(tmp_path).read_bytes())[0]) == state


def test_a_write_applies_only_new_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bl, "_full_sync", lambda fd: None)
    store = new_store(tmp_path, authorise(cap=10**6, provider_limit=10**7))
    lines = []
    for n in range(200):
        run_id = nid()
        lines += a_run(*spend(1, run_id=run_id), run_id=run_id, attempt=n + 1)
    with journal(tmp_path).open("ab") as fh:
        fh.write(b"".join(map(bl.encode, lines)))
    assert len(store.view().runs) == 200
    applied, copied, decoded = [], [], []
    real_apply, real_copy, real_decode = bd.apply, copy.deepcopy, bl.decode

    def apply(state: Any, rec: Any) -> Any:
        applied.append(rec)
        return real_apply(state, rec)

    def deepcopy(value: Any, *args: Any) -> Any:
        copied.append(value)
        return real_copy(value, *args)

    def decode(raw: bytes, *, start: int = 0) -> Any:
        decoded.append(raw)
        return real_decode(raw, start=start)

    with monkeypatch.context() as m:
        m.setattr(bd, "apply", apply)
        m.setattr(bd.copy, "deepcopy", deepcopy)
        m.setattr(bl, "decode", decode)
        put(store, run_open(attempt=1000))
    assert len(applied) == 1
    record = {"kind", "at", "budget_id"}
    assert copied and all(type(v) is not bd.State for v in copied)
    whole = [v for v in copied if isinstance(v, dict | list | set)]
    assert whole and all(isinstance(v, dict) and record <= v.keys() for v in whole)
    assert all(raw.count(b"\n") <= 1 for raw in decoded)


def test_imports_stay_small() -> None:
    banned = [f"bench.{m}" for m in ("ledger", "quota", "cli", "pilot", "backends")]
    code = f"import sys, bench.budget\nprint([m for m in {banned!r} if m in sys.modules])"
    proc = _python(code)
    assert proc.stdout.strip() == "[]", proc.stderr


# --- account lock + constants moved from quota.py (D7 scheduler-core, Task 1) ---------------


def test_account_lock_is_exclusive(tmp_path: Path) -> None:
    root = tmp_path / "acct"
    with bd.account_lock(root):
        with pytest.raises(bd.AccountBusy):
            with bd.account_lock(root):
                pass
    # released: it can be taken again
    with bd.account_lock(root):
        pass


def test_default_account_dir_prefers_env_else_home() -> None:
    from pathlib import Path as _P

    assert bd.default_account_dir({"TOKEN_SPAREN_BENCH_STATE": "/tmp/x"}) == _P("/tmp/x")
    assert bd.default_account_dir({}).name == ".token-sparen-bench"


# --- the stage_fixed R floor (D5 448-452) -----------------------------------------------------


def _smoke(
    state: bd.State,
    known: int,
    *,
    clean: bool = True,
    scope: str = "smoke-screening",
    tag: str = "s",
) -> bd.State:
    """Seed one finished smoke of `scope` with a `known` charge and a clean/unclean smoke_result."""
    rid = nid()
    return feed(
        state,
        *a_run(
            *spend(known, run_id=rid),
            run_id=rid,
            scope=scope,
            key_id=f"m5/{scope}/baseline/0/{tag}",
        ),
        smoke_result(run_id=rid, clean=clean, reasons=[] if clean else ["unclean"]),
    )


def test_stage_fixed_r_floor_accepts_exactly_five_times_the_largest_clean_smoke() -> None:
    accepted(_smoke(_base(), 20), stage_fixed(r=100))  # 5*20 == 100 (>= is allowed)


def test_stage_fixed_r_floor_refuses_below_five_times() -> None:
    refused(_smoke(_base(), 21), stage_fixed(r=100))  # 5*21 = 105 > 100


def test_stage_fixed_r_floor_is_zero_without_a_clean_smoke() -> None:
    accepted(_base(), stage_fixed(r=100))  # no smoke -> floor 0 -> any r passes (spec 448-452)


def test_stage_fixed_r_floor_ignores_an_unclean_smoke() -> None:
    accepted(_smoke(_base(), 40, clean=False), stage_fixed(r=100))  # 5*40=200 if it counted


def test_stage_fixed_r_floor_ignores_another_stages_smoke() -> None:
    state = _smoke(
        _base(authorise(scope="smoke-confirmation")), 40, scope="smoke-confirmation", tag="c"
    )
    accepted(state, stage_fixed(r=100))  # the screening floor is unaffected


def test_largest_clean_smoke_known_counts_known_only_not_estimated() -> None:
    # a clean smoke never has an estimated charge (the engine forbids it), but the helper is
    # known-only by construction: even a run carrying estimated returns its known (spec 450-451).
    st = bd.State(host_id="a" * 32, salt=sha("s"))
    st.campaigns[B] = bd.Campaign(
        budget_id=B, campaign="m5", workspace="/w", workspace_sha256=sha("/w")
    )
    st.runs[RUN] = bd.Run(
        run_id=RUN,
        budget_id=B,
        scope="smoke-screening",
        key_id="k",
        attempt=1,
        run_dir="d",
        r=100,
        m=50,
        cap=1000,
        rehearsal_id=sha("r"),
        fingerprint=FP,
        known=20,
        estimated=999,
        closed=True,
    )
    st.smoke_results[RUN] = {"run_id": RUN, "clean": True, "reasons": [], "rehearsal_id": sha("r")}
    assert bd.largest_clean_smoke_known(st, B, "screening") == 20
