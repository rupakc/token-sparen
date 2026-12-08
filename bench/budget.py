"""Records, rules and admission of the E4 budget journal (plan
``2026-11-30-e4-budget-journal.md``; spec ``2026-11-30-e4-credential-proxy.md``, D5).

`bench.budget_log` stores the bytes; this module gives them their meaning. `check_shape` checks
one record on its own, `check` whether it may follow a `State`, and `apply` changes the state.
`replay` does that for a whole file, so an existing record that breaks a rule makes the journal
invalid. `admission` decides whether a request may reserve money. `Budget` writes a record only
after `check` accepted it, and changes its state only after the record is synced.

Amounts are integer micro-USD, and a ``bool`` is never a number. Error messages name only known
kinds and fields, never a value.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from bench import budget_log
from bench.budget_log import (
    JournalBusy,
    JournalError,
    JournalFailed,
    JournalInvalid,
    JournalLost,
    JournalMissing,
    JournalUsage,
)
from token_sparen.store.jsonstore import StoreBusy, locked

# The account lock and its location (moved from bench.quota, D7). The lock allows one scheduler per
# account; `run`, `smoke` and `rehearse` hold it for their whole life.
ACCOUNT_ENV = "TOKEN_SPAREN_BENCH_STATE"
ACCOUNT_DIRNAME = ".token-sparen-bench"


class AccountBusy(RuntimeError):
    """Another scheduler holds the account lock."""


def default_account_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get(ACCOUNT_ENV)
    return Path(override) if override else Path.home() / ACCOUNT_DIRNAME


@contextmanager
def account_lock(root: Path) -> Iterator[None]:
    """The exclusive account lock ``<root>/account.lock`` for a scheduler's lifetime
    (`AccountBusy` if another holds it)."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        cm = locked(root / "account", timeout=0)
        cm.__enter__()
    except StoreBusy as exc:
        raise AccountBusy(f"another scheduler holds the bench account lock in {root}") from exc
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


SCOPES = frozenset({"smoke-screening", "screening", "smoke-confirmation", "confirmation"})
REHEARSAL_SCOPE = "rehearsal"
STAGES = frozenset({"screening", "confirmation"})
STOP_REASONS = frozenset(
    {"key_leak", "unscanned", "other_leak", "internal", "provider", "overcharge"}
)
RETIRING = frozenset({"key_leak", "unscanned"})
CUT_OFF_REASONS = frozenset({"provider", "overcharge", "scope"})
CHECKPOINTS = frozenset(
    {
        "baseline-smoke-screening",
        "smokes-screening",
        "screening",
        "baseline-smoke-confirmation",
        "smokes-confirmation",
        "confirmation",
    }
)
MAX_INT = 2**63 - 1
MAX_DEPTH = 32
MAX_NODES = 100_000  # values in one object, counted each time one is used

Code = Literal["shape", "funds", "ended", "stopped", "reconcile", "retired", "open_run", "rule"]


class RecordRefused(JournalError):
    """A NEW record breaks a rule; nothing was written."""

    def __init__(self, code: Code, message: str) -> None:
        super().__init__(message)
        self.code: Code = code


# --- shapes -----------------------------------------------------------------------------------

Check = Callable[[Any], bool]


def _matches(pattern: str) -> Check:
    regex = re.compile(pattern, re.ASCII)
    return lambda v: isinstance(v, str) and regex.fullmatch(v) is not None


def _int(v: Any) -> bool:
    return type(v) is int and -MAX_INT <= v <= MAX_INT


def _pos(v: Any) -> bool:
    return _int(v) and v > 0


def _nat(v: Any) -> bool:
    return _int(v) and v >= 0


def _bool(v: Any) -> bool:
    return type(v) is bool


def _true(v: Any) -> bool:
    return v is True


def _utf8(v: Any) -> bool:
    if type(v) is not str:
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate
        return False
    return True


def _text(v: Any) -> bool:
    return _utf8(v) and v != ""


def _texts(v: Any) -> bool:
    return type(v) is list and all(_text(x) for x in v)


def _one_of(values: frozenset[str]) -> Check:
    return lambda v: type(v) is str and v in values


def _or_none(check: Check) -> Check:
    return lambda v: v is None or check(v)


_DATE_FORM = _matches(r"\d{4}-\d{2}-\d{2}")


def _date(v: Any) -> bool:
    if not _DATE_FORM(v):
        return False
    try:
        dt.date.fromisoformat(v)
    except ValueError:
        return False
    return True


_RUN_DIR_FORM = _matches(r"[a-z0-9._-]+(/[a-z0-9._-]+)*")


def _run_dir(v: Any) -> bool:
    """A relative path. Only lowercase ASCII, so that two paths are never one directory on a
    case-insensitive disk."""
    return _RUN_DIR_FORM(v) and all(part not in (".", "..") for part in v.split("/"))


def _obj(v: Any) -> bool:
    """A JSON object that comes back from the file unchanged: only JSON types, nested at most
    `MAX_DEPTH` levels (``v`` itself is level 1), and at most `MAX_NODES` values. A loop, so
    depth cannot exhaust the stack; a value that is used many times counts every time."""
    if type(v) is not dict:
        return False
    todo: list[tuple[Any, int]] = [(v, 1)]
    nodes = 0
    while todo:
        nodes += 1
        if nodes > MAX_NODES:
            return False
        item, depth = todo.pop()
        if type(item) is dict or type(item) is list:
            if depth > MAX_DEPTH:
                return False
            if type(item) is dict and not all(map(_utf8, item)):
                return False
            children = item.values() if type(item) is dict else item
            todo.extend((child, depth + 1) for child in children)
        elif type(item) is float:
            if not math.isfinite(item):
                return False
        elif not (item is None or _bool(item) or _int(item) or _utf8(item)):
            return False
    return True


_id = _matches(r"[0-9a-f]{32}")
_sha = _matches(r"[0-9a-f]{64}")
_fp = _matches(r"[0-9a-f]{16}")
_scope = _one_of(SCOPES | {REHEARSAL_SCOPE})

_FIELDS: dict[str, dict[str, Check]] = {
    "host": {"host_id": _id, "salt": _sha},
    "init": {
        "campaign": _matches(r"[a-z0-9][a-z0-9-]{0,39}"),
        "workspace": _text,
        "workspace_sha256": _sha,
    },
    "authorise": {
        "scope": _scope,
        "cap": _pos,
        "r": _pos,
        "provider_limit": _pos,
        "price_date": _date,
        "price_sha256": _sha,
        "policy_sha256": _sha,
        "global_inference": _true,
        "no_priority_tier": _true,
    },
    "stage_fixed": {
        "stage": _one_of(STAGES),
        "header": _obj,
        "r": _pos,
        "price_date": _date,
        "policy_sha256": _sha,
        "prices": _obj,
        "plan": _or_none(_text),
        "plan_sha256": _or_none(_sha),
    },
    "run_open": {
        "run_id": _id,
        "scope": _scope,
        "key_id": _text,
        "attempt": _pos,
        "run_dir": _run_dir,
        "r": _pos,
        "m": _pos,
        "rehearsal_id": _text,
        "fingerprint": _fp,
    },
    "reserve": {"run_id": _id, "request_id": _id, "model": _text, "amount": _pos},
    "settle": {
        "run_id": _id,
        "request_id": _id,
        "amount": _nat,
        "cost": _one_of(frozenset({"known", "estimated"})),
        "reason": _text,
        "usage": _or_none(_obj),
    },
    "cap_hit": {"run_id": _id, "known": _nat},
    "cut_off": {"run_id": _id, "reason": _one_of(CUT_OFF_REASONS)},
    "run_close": {"run_id": _id},
    "smoke_result": {"run_id": _id, "clean": _bool, "reasons": _texts, "rehearsal_id": _sha},
    "stop": {
        "stop_id": _id,
        "run_id": _id,
        "reason": _one_of(STOP_REASONS),
        "fingerprint": _or_none(_fp),
    },
    "clear_stop": {"stop_id": _id, "text": _text},
    "campaign_end": {"text": _text},
    "reconcile": {
        "reconcile_id": _id,
        "checkpoint": _one_of(CHECKPOINTS),
        "console": _nat,
        "last_run": _id,
        "passed": _bool,
        "correction": _or_none(_text),
        "corrects": _or_none(_id),
    },
}
for _kind, _checks in _FIELDS.items():
    _checks["at"] = _nat
    if _kind != "host":
        _checks["budget_id"] = _id


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cross_field_problem(kind: str, rec: Mapping[str, Any]) -> str | None:
    """What is wrong between the (valid) fields of one record, or None."""
    if kind == "init" and rec["workspace_sha256"] != _sha256(rec["workspace"]):
        return "workspace_sha256 is not the hash of workspace"
    if kind == "stage_fixed":
        plan, digest = rec["plan"], rec["plan_sha256"]
        if rec["stage"] == "screening":
            return None if plan is None and digest is None else "screening has no plan"
        if plan is None or digest != _sha256(plan):
            return "plan_sha256 is not the hash of plan"
        return "plan ends in a newline" if plan.endswith("\n") else None
    if kind == "run_open" and not _sha(rec["rehearsal_id"]):
        if (rec["rehearsal_id"], rec["scope"]) != ("record", REHEARSAL_SCOPE):
            return "rehearsal_id is not valid in this scope"
    if kind == "smoke_result" and rec["clean"] != (not rec["reasons"]):
        return "reasons must be empty exactly if clean"
    if kind == "stop" and (rec["fingerprint"] is not None) != (rec["reason"] in RETIRING):
        return "fingerprint does not match reason"
    if kind == "reconcile" and (rec["correction"] is None) != (rec["corrects"] is None):
        return "correction and corrects belong together"
    return None


def check_shape(rec: Mapping[str, Any]) -> None:
    """`RecordRefused` (``shape``) unless ``rec`` has exactly the valid fields of its kind."""
    kind = rec.get("kind")
    fields = _FIELDS.get(kind) if type(kind) is str else None
    if fields is None:
        raise RecordRefused("shape", "unknown kind")
    if rec.keys() - fields.keys() != {"kind"}:
        raise RecordRefused("shape", f"{kind}: unknown field")
    for name, valid in fields.items():
        if name not in rec:
            raise RecordRefused("shape", f"{kind}: {name} is missing")
        if not valid(rec[name]):
            raise RecordRefused("shape", f"{kind}: {name} is not valid")
    problem = _cross_field_problem(str(kind), rec)
    if problem is not None:
        raise RecordRefused("shape", f"{kind}: {problem}")


# --- state ------------------------------------------------------------------------------------


@dataclass
class Run:
    run_id: str
    budget_id: str
    scope: str
    key_id: str
    attempt: int
    run_dir: str
    r: int
    m: int
    cap: int  # the scope's cap when the run opened
    rehearsal_id: str
    fingerprint: str
    reservations: dict[str, int] = field(default_factory=dict)  # open request_id -> amount
    known: int = 0
    estimated: int = 0
    cap_hit: bool = False
    cut_off: str | None = None
    closed: bool = False
    stops: dict[str, str] = field(default_factory=dict)  # reason -> stop_id

    @property
    def open_amount(self) -> int:
        return sum(self.reservations.values())


@dataclass
class Campaign:
    budget_id: str
    campaign: str
    workspace: str
    workspace_sha256: str
    authorised: dict[str, dict[str, Any]] = field(default_factory=dict)  # scope -> latest
    # (record number, record) of every authorisation, in order
    authorisations: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    fixed: dict[str, dict[str, Any]] = field(default_factory=dict)  # stage -> stage_fixed
    spent: dict[str, int] = field(default_factory=dict)  # scope -> known + estimated charges
    uncleared: dict[str, str] = field(default_factory=dict)  # stop_id -> reason
    failed_reconcile: str | None = None  # a failed record that has no correction yet
    ended: bool = False


@dataclass
class State:
    host_id: str
    salt: str
    count: int = 0  # records applied
    campaigns: dict[str, Campaign] = field(default_factory=dict)  # by budget_id
    runs: dict[str, Run] = field(default_factory=dict)  # all runs, by run_id
    open_run: str | None = None
    retired: set[str] = field(default_factory=set)  # key fingerprints
    smoke_results: dict[str, dict[str, Any]] = field(default_factory=dict)  # by run_id
    reconciles: list[dict[str, Any]] = field(default_factory=list)
    closed: dict[str, list[str]] = field(default_factory=dict)  # budget_id -> closed run_ids
    _ids: set[str] = field(default_factory=set)  # every id of every type
    _attempts: set[tuple[str, str, int]] = field(default_factory=set)  # budget, key, attempt
    _run_dirs: set[tuple[str, str]] = field(default_factory=set)  # budget, run_dir
    _internal: dict[tuple[str, str], int] = field(default_factory=dict)  # stops per key


def fingerprint(salt: str, key: str) -> str:
    """What the journal stores instead of an API key."""
    return hashlib.sha256((salt + key).encode("utf-8")).hexdigest()[:16]


def reconcile_passes(known: int, estimated: int, console: int) -> bool:
    """Whether the Console total fits the charges (the tolerance is 1 %, at least $0.01)."""
    tolerance = max(10_000, known // 100)
    return known - tolerance <= console <= known + estimated + tolerance


# --- admission --------------------------------------------------------------------------------

Admission = Literal["admit", "wait", "cap_hit", "scope", "refused", "internal"]


def admission(state: State, run_id: str, amount: int) -> Admission:
    """What happens to a request that would reserve ``amount``; the first match wins.
    ``ValueError`` (a caller error) for an unknown run or an amount that is not an int > 0."""
    run = state.runs.get(run_id)
    if run is None or type(amount) is not int or amount <= 0:  # no upper limit: see `internal`
        raise ValueError("admission needs a known run and a positive integer")
    if run.closed or run.cap_hit or run.cut_off is not None or run.stops:
        return "refused"
    if run.known >= run.r:
        return "cap_hit"
    if amount > run.m:
        return "internal"
    if run.known + run.open_amount + amount > run.r + run.m:
        return "wait"
    if _spent(state, run) + run.open_amount + amount > run.cap:
        return "wait" if run.reservations else "scope"
    return "admit"


def _spent(state: State, run: Run) -> int:
    return state.campaigns[run.budget_id].spent.get(run.scope, 0)


# --- rules ------------------------------------------------------------------------------------

Problem = tuple[Code, str]
Problems = Iterator[Problem]
# of several broken rules, the first code in this order is reported (``shape``, an unknown
# budget or run, and ``ended`` come before all of them)
_ORDER: tuple[Code, ...] = ("open_run", "stopped", "reconcile", "retired", "rule", "funds")
_RUN_KINDS = frozenset(
    {"reserve", "settle", "cap_hit", "cut_off", "run_close", "stop", "smoke_result"}
)
_AFTER_END = frozenset({"settle", "stop", "cut_off", "run_close", "smoke_result"})
_NEW_ID = {
    "host": "host_id",
    "init": "budget_id",
    "run_open": "run_id",
    "reserve": "request_id",
    "stop": "stop_id",
    "reconcile": "reconcile_id",
}
Rec = Mapping[str, Any]


def _blockers(state: State, campaign: Campaign) -> Problems:
    """What forbids both a new run and a new stage."""
    yield from _no_open_run(state)
    if campaign.uncleared:
        yield "stopped", "there is an uncleared stop"
    if campaign.failed_reconcile is not None:
        yield "reconcile", "a failed reconciliation has no correction"


def _no_open_run(state: State) -> Problems:
    if state.open_run is not None:
        yield "open_run", "a run is open on this host"


def _check_init(state: State, rec: Rec) -> Problems:
    for campaign in state.campaigns.values():
        if rec["campaign"] == campaign.campaign:
            yield "rule", "this campaign already exists"
        if rec["workspace_sha256"] == campaign.workspace_sha256:
            yield "rule", "this workspace already has a campaign"


def _check_authorise(state: State, rec: Rec) -> Problems:
    campaign, scope = state.campaigns[rec["budget_id"]], rec["scope"]
    caps = {s: int(a["cap"]) for s, a in campaign.authorised.items()} | {scope: rec["cap"]}
    if rec["provider_limit"] < sum(caps.values()):
        yield "rule", "provider_limit is below the sum of the caps"
    fixed = campaign.fixed.get(scope)
    if fixed is not None and rec["r"] != fixed["r"]:
        yield "rule", "r of a fixed stage cannot change"
    if (scope == REHEARSAL_SCOPE) != (campaign.campaign == REHEARSAL_SCOPE):
        yield "rule", "only the rehearsal campaign has the rehearsal scope, and no other scope"


def largest_clean_smoke_known(state: State, budget_id: str, stage: str) -> int:
    """The largest known charge of any clean smoke of ``stage`` in this campaign (D5 448): the
    max ``known`` over runs in the ``smoke-<stage>`` scope with a clean ``smoke_result``; 0 if none.
    Estimated charges never count (only ``run.known``), so an outage cannot raise the floor."""
    scope = f"smoke-{stage}"
    return max(
        (
            run.known
            for run in state.runs.values()
            if run.budget_id == budget_id
            and run.scope == scope
            and state.smoke_results.get(run.run_id, {}).get("clean")
        ),
        default=0,
    )


def _check_stage_fixed(state: State, rec: Rec) -> Problems:
    campaign, stage = state.campaigns[rec["budget_id"]], rec["stage"]
    yield from _blockers(state, campaign)
    if stage in campaign.fixed:
        yield "rule", "the stage is already fixed"
    auth = campaign.authorised.get(stage)
    if auth is None:
        yield "rule", "the stage is not authorised"
    elif any(rec[name] != auth[name] for name in ("r", "price_date", "policy_sha256")):
        yield "rule", "r, price_date or policy_sha256 differs from the authorisation"
    if stage == "confirmation" and "screening" not in campaign.fixed:
        yield "rule", "screening must be fixed first"
    floor = 5 * largest_clean_smoke_known(state, rec["budget_id"], stage)
    if rec["r"] < floor:
        yield "rule", f"R must be at least 5x the largest clean smoke known charge ({floor})"


def _check_run_open(state: State, rec: Rec) -> Problems:
    bid, scope = rec["budget_id"], rec["scope"]
    campaign = state.campaigns[bid]
    yield from _blockers(state, campaign)
    if rec["fingerprint"] in state.retired:
        yield "retired", "this key is retired"
    if (bid, rec["key_id"], rec["attempt"]) in state._attempts:
        yield "rule", "this attempt already exists"
    if (bid, rec["run_dir"]) in state._run_dirs:
        yield "rule", "this run directory was already used"
    if scope in STAGES and scope not in campaign.fixed:
        yield "rule", "the stage is not fixed"
    if scope.removeprefix("smoke-") != scope and scope.removeprefix("smoke-") in campaign.fixed:
        yield "rule", "the stage of this smoke is already fixed"
    auth = campaign.authorised.get(scope)
    if auth is None:
        yield "rule", "the scope is not authorised"
        return
    if rec["r"] != auth["r"]:
        yield "rule", "r differs from the authorisation"
    if campaign.spent.get(scope, 0) + rec["r"] + rec["m"] > auth["cap"]:
        yield "funds", "the scope has too little left"


def _check_reserve(state: State, rec: Rec) -> Problems:
    if admission(state, rec["run_id"], rec["amount"]) != "admit":
        yield "rule", "this reservation is not admitted"


def _check_settle(state: State, rec: Rec) -> Problems:
    run = state.runs[rec["run_id"]]
    reserved = run.reservations.get(rec["request_id"])
    if reserved is None:
        yield "rule", "there is no such open reservation"
    elif rec["amount"] > reserved and "overcharge" not in run.stops:
        yield "rule", "a charge above its reservation needs an overcharge stop first"
    elif rec["cost"] == "estimated" and rec["amount"] < reserved:
        yield "rule", "an estimated charge is below its reservation"


def _check_cap_hit(state: State, rec: Rec) -> Problems:
    run = state.runs[rec["run_id"]]
    if run.cap_hit or run.cut_off is not None or run.stops:
        yield "rule", "the run already has a cap_hit, a cut_off or a stop"
    if rec["known"] != run.known or run.known < run.r:
        yield "rule", "known is wrong or below r"


def _check_cut_off(state: State, rec: Rec) -> Problems:
    run, reason = state.runs[rec["run_id"]], rec["reason"]
    if run.cap_hit or run.cut_off is not None:
        yield "rule", "the run already has a cap_hit or a cut_off"
    if reason != "scope":
        if reason not in run.stops:
            yield "rule", "this cut_off needs its stop first"
    elif (
        run.stops or run.reservations or run.known >= run.r or _spent(state, run) + run.m <= run.cap
    ):
        yield "rule", "the scope is not the reason"


def _check_run_close(state: State, rec: Rec) -> Problems:
    if state.runs[rec["run_id"]].reservations:
        yield "rule", "a reservation is open"


def _check_smoke_result(state: State, rec: Rec) -> Problems:
    run = state.runs[rec["run_id"]]
    if not run.closed:
        yield "rule", "the run is open"
    if not run.scope.startswith("smoke-"):
        yield "rule", "the run is not a smoke"
    if run.run_id in state.smoke_results:
        yield "rule", "the run already has a result"
    if rec["rehearsal_id"] != run.rehearsal_id:
        yield "rule", "rehearsal_id is not the run's"
    if rec["clean"] and (run.stops or run.cap_hit or run.cut_off is not None or run.estimated):
        yield "rule", "this run cannot be clean"


def _check_stop(state: State, rec: Rec) -> Problems:
    run = state.runs[rec["run_id"]]
    if rec["reason"] in run.stops:
        yield "rule", "the run already has this stop"
    if rec["fingerprint"] not in (None, run.fingerprint):
        yield "rule", "fingerprint is not the run's"


def _check_clear_stop(state: State, rec: Rec) -> Problems:
    yield from _no_open_run(state)
    if rec["stop_id"] not in state.campaigns[rec["budget_id"]].uncleared:
        yield "rule", "there is no such uncleared stop"


def _check_campaign_end(state: State, rec: Rec) -> Problems:
    run = state.runs[state.open_run] if state.open_run is not None else None
    if run is not None and (
        run.budget_id != rec["budget_id"] or "unscanned" not in run.stops or run.reservations
    ):
        yield from _no_open_run(state)


def _check_reconcile(state: State, rec: Rec) -> Problems:
    bid = rec["budget_id"]
    failed = state.campaigns[bid].failed_reconcile
    yield from _no_open_run(state)
    if [rec["last_run"]] != state.closed.get(bid, [])[-1:]:
        yield "rule", "last_run is not the most recently closed run"
    runs = [run for run in state.runs.values() if run.budget_id == bid]
    known, estimated = sum(r.known for r in runs), sum(r.estimated for r in runs)
    if rec["passed"] != reconcile_passes(known, estimated, rec["console"]):
        yield "rule", "passed does not fit the charges"
    place = (bid, rec["checkpoint"], rec["last_run"])
    same = [
        old
        for old in state.reconciles
        if (old["budget_id"], old["checkpoint"], old["last_run"]) == place
    ]
    if rec["corrects"] is None:
        if failed is not None:
            yield "reconcile", "a failed reconciliation has no correction"
        if same:
            yield "rule", "this checkpoint already has a record for this run"
    elif rec["corrects"] != failed:
        yield "rule", "corrects is not the failed record"
    elif not any(old["reconcile_id"] == failed for old in same):
        yield "rule", "a correction needs the same checkpoint and run"


_CHECKS: dict[str, Callable[[State, Rec], Problems]] = {
    "init": _check_init,
    "authorise": _check_authorise,
    "stage_fixed": _check_stage_fixed,
    "run_open": _check_run_open,
    "reserve": _check_reserve,
    "settle": _check_settle,
    "cap_hit": _check_cap_hit,
    "cut_off": _check_cut_off,
    "run_close": _check_run_close,
    "smoke_result": _check_smoke_result,
    "stop": _check_stop,
    "clear_stop": _check_clear_stop,
    "campaign_end": _check_campaign_end,
    "reconcile": _check_reconcile,
}


def check(state: State | None, rec: Rec) -> None:
    """`RecordRefused` unless ``rec`` may be the next record; never changes ``state``."""
    check_shape(rec)
    kind = str(rec["kind"])
    if (state is None) != (kind == "host"):
        raise RecordRefused("rule", f"{kind}: host must be the first record, and only once")
    if state is None:
        return
    if kind != "init":
        campaign = state.campaigns.get(rec["budget_id"])
        if campaign is None:
            raise RecordRefused("rule", f"{kind}: unknown budget_id")
        if kind in _RUN_KINDS:
            run = state.runs.get(rec["run_id"])
            if run is None or run.budget_id != campaign.budget_id:
                raise RecordRefused("rule", f"{kind}: unknown run")
            if run.closed and kind != "smoke_result":
                raise RecordRefused("rule", f"{kind}: the run is closed")
        if campaign.ended and kind not in _AFTER_END:
            raise RecordRefused("ended", f"{kind}: the campaign has ended")
    problems = list(_CHECKS[kind](state, rec))
    if kind in _NEW_ID and rec[_NEW_ID[kind]] in state._ids:
        problems.append(("rule", f"{_NEW_ID[kind]} was already used"))
    if problems:
        code, message = min(problems, key=lambda p: _ORDER.index(p[0]))
        raise RecordRefused(code, f"{kind}: {message}")


# --- changes ----------------------------------------------------------------------------------


def _open(state: State, rec: Rec) -> None:
    bid, run_id = rec["budget_id"], rec["run_id"]
    names = ("scope", "key_id", "attempt", "run_dir", "r", "m", "rehearsal_id", "fingerprint")
    cap = state.campaigns[bid].authorised[rec["scope"]]["cap"]
    values = {name: rec[name] for name in names}
    state.runs[run_id] = Run(run_id=run_id, budget_id=bid, cap=cap, **values)
    state.open_run = run_id
    state._attempts.add((bid, rec["key_id"], rec["attempt"]))
    state._run_dirs.add((bid, rec["run_dir"]))


def _settle(run: Run, campaign: Campaign, rec: Rec) -> None:
    del run.reservations[rec["request_id"]]
    if rec["cost"] == "known":
        run.known += rec["amount"]
    else:
        run.estimated += rec["amount"]
    campaign.spent[run.scope] = campaign.spent.get(run.scope, 0) + rec["amount"]


def _stop(state: State, run: Run, campaign: Campaign, rec: Rec) -> None:
    reason = rec["reason"]
    run.stops[reason] = rec["stop_id"]
    campaign.uncleared[rec["stop_id"]] = reason
    if rec["fingerprint"] is not None:
        state.retired.add(rec["fingerprint"])
    if reason == "internal":
        key = (run.budget_id, run.key_id)
        state._internal[key] = state._internal.get(key, 0) + 1
        campaign.ended |= state._internal[key] >= 2
    campaign.ended |= reason == "overcharge"


def _change_run(state: State, run: Run, campaign: Campaign, rec: Rec) -> None:
    match rec["kind"]:
        case "reserve":
            run.reservations[rec["request_id"]] = rec["amount"]
        case "settle":
            _settle(run, campaign, rec)
        case "cap_hit":
            run.cap_hit = True
        case "cut_off":
            run.cut_off = rec["reason"]
        case "run_close":
            run.closed = True
            state.open_run = None
            state.closed.setdefault(run.budget_id, []).append(run.run_id)
        case "smoke_result":
            state.smoke_results[run.run_id] = dict(rec)
        case "stop":
            _stop(state, run, campaign, rec)


def _change_campaign(state: State, campaign: Campaign, rec: Rec) -> None:
    match rec["kind"]:
        case "authorise":
            campaign.authorised[rec["scope"]] = dict(rec)
            campaign.authorisations.append((state.count + 1, dict(rec)))
        case "stage_fixed":
            campaign.fixed[rec["stage"]] = dict(rec)
        case "run_open":
            _open(state, rec)
        case "clear_stop":
            del campaign.uncleared[rec["stop_id"]]
        case "campaign_end":
            campaign.ended = True
        case "reconcile":
            state.reconciles.append(dict(rec))
            if rec["corrects"] is not None:
                campaign.failed_reconcile = None
                campaign.ended |= not rec["passed"]
            elif not rec["passed"]:
                campaign.failed_reconcile = rec["reconcile_id"]


def apply(state: State | None, rec: Rec) -> State:
    """`check` ``rec``, then change ``state`` (created by the ``host`` record) and return it.
    Only a copy of ``rec`` is kept."""
    check(state, rec)
    rec = copy.deepcopy(dict(rec))
    kind = rec["kind"]
    if state is None:
        state = State(host_id=rec["host_id"], salt=rec["salt"])
    elif kind == "init":
        names = ("budget_id", "campaign", "workspace", "workspace_sha256")
        state.campaigns[rec["budget_id"]] = Campaign(**{name: rec[name] for name in names})
    elif kind in _RUN_KINDS:
        _change_run(state, state.runs[rec["run_id"]], state.campaigns[rec["budget_id"]], rec)
    else:
        _change_campaign(state, state.campaigns[rec["budget_id"]], rec)
    if kind in _NEW_ID:
        state._ids.add(rec[_NEW_ID[kind]])
    state.count += 1
    return state


def replay(records: Iterable[Rec], state: State | None = None, *, start: int = 0) -> State | None:
    """Apply existing ``records``. A refused one is `JournalInvalid` with its number in the
    file (``start`` = the number of records before them)."""
    for number, rec in enumerate(records, start + 1):
        try:
            state = apply(state, rec)
        except RecordRefused as exc:
            raise JournalInvalid(f"record {number}: {exc}") from None
    return state


# --- the store --------------------------------------------------------------------------------

Build = Callable[[State], Rec | None]


def new_id() -> str:
    return uuid.uuid4().hex


def _same(a: Any, b: Any) -> bool:
    """Equal in value and type at every level (``1``, ``1.0`` and ``True`` differ)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return bool(a == b)


def _normalise(rec: Rec) -> dict[str, Any]:
    """``rec`` as it will come back from the file; refused if that differs in value or type."""
    plain = dict(rec)
    check_shape(plain)
    try:
        (back,), _ = budget_log.decode(budget_log.encode(plain))
        if _same(back, plain):
            return back
    except (TypeError, ValueError, RecursionError, JournalInvalid):
        pass
    raise RecordRefused("shape", "the record does not survive the file")


class Budget:
    """The journal and its state. Every call first reads what other processes have written.

    A file failure blocks the whole process (`bench.budget_log`). If a call ends between a read or
    append and the matching change of the state, only this object is blocked (``_stale``): a new
    one replays the whole file. `JournalInvalid` is permanent for this object."""

    def __init__(self, parent: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._log = budget_log.Log(parent)
        self._clock = clock
        self._lock = threading.Lock()
        self._state: State | None = None
        self._stale = False
        self._invalid: str | None = None

    @classmethod
    def create(cls, parent: Path, *, clock: Callable[[], float] = time.time) -> Budget:
        """A new journal with its ``host`` record (`JournalExists` if there is one)."""
        salt = secrets.token_hex(32)
        host = {"kind": "host", "at": int(clock()), "host_id": new_id(), "salt": salt}
        check(None, host)
        with budget_log.journal_lock(parent, create_parent=True):
            budget_log.create(parent, host)
        return cls(parent, clock=clock)

    def view(self) -> State:
        """A copy of the current state."""
        with self._session():
            return copy.deepcopy(self._refresh())

    def write(self, build: Build) -> dict[str, Any] | None:
        """Write the record that ``build`` returns for the current state, with the current time
        as ``at`` (replaced if given). Returns a copy of it once it is synced, or None if
        ``build`` returns None. ``build`` must only read the state, and only during this call.
        `RecordRefused` always means that nothing was written."""
        with self._session():
            state = self._refresh()
            fields = build(state)
            if fields is None:
                return None
            rec = _normalise({**fields, "at": int(self._clock())})
            check(state, rec)
            result = copy.deepcopy(rec)
            self._stale = True
            try:
                with self._keep_invalid():
                    self._log.append(rec)
            except JournalUsage:  # nothing changed
                self._stale = False
                raise
            problem = None
            try:
                self._state = apply(state, rec)
            except Exception as exc:
                problem = type(exc).__name__
            if problem is not None:  # the record IS in the file: never report a refusal
                # raised outside the handler, so no value of the first error is chained
                raise JournalFailed(f"the state could not follow a written record: {problem}")
            self._stale = False
            return result

    @contextmanager
    def _session(self) -> Iterator[None]:
        """Both locks, with one deadline."""
        timeout = budget_log.LOCK_TIMEOUT_S
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            raise JournalBusy("the budget is in use by another thread")
        try:
            if self._invalid is not None:
                raise JournalInvalid(self._invalid)
            if self._stale:
                raise JournalFailed("an earlier call was interrupted: use a new Budget")
            lock = self._log.locked(max(0.0, deadline - time.monotonic()))
            with self._keep_invalid():
                lock.__enter__()
            try:
                yield
            finally:
                lock.__exit__(None, None, None)
        finally:
            self._lock.release()

    @contextmanager
    def _keep_invalid(self) -> Iterator[None]:
        try:
            yield
        except JournalInvalid as exc:
            self._invalid = str(exc)
            raise

    def _refresh(self) -> State:
        self._stale = True
        with self._keep_invalid():
            try:
                records = self._log.read_new()
            except (JournalMissing, JournalLost):  # only before the first read
                self._stale = False
                raise
            start = self._state.count if self._state is not None else 0
            state = replay(records, self._state, start=start)
        if state is None:  # pragma: no cover - the first read always returns a record
            raise JournalLost("the journal has no complete record")
        self._state, self._stale = state, False
        return state
