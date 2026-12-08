"""Paid smoke (D9c): the clean-decision, the attempt gate, and `bench smoke`'s orchestration.

A smoke is one ungraded proxy run of ``django__django-9296`` charged to the ``smoke-<stage>`` scope.
It never feeds screening/power/gate/report; its charge sets the ``R`` floor for ``stage_fixed`` and
a clean smoke per arm (with the current rehearsal id) gates a real ``run`` (spec 1035-1062).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench.backends import Backend, RunOutcome, RunRequest
from bench.budget import Budget, RecordRefused, State
from bench.credentials import CliError
from bench.proxy_factory import RunNotOpened
from bench.proxy_gate import HandOver
from bench.scheduler import EXIT_CODES

SMOKE_TASK = "django__django-9296"  # the one task every smoke runs (spec 1035)
# The two measured arms whose smoke cost must be comparable (spec 1059); competitors report-only.
MEASURED_ARMS = frozenset({"baseline", "token-sparen"})
# a status is a clean smoke if ok, or agent_fail other than these two (spec 1057)
_UNCLEAN_AGENT_FAIL = frozenset({"budget", "timeout"})
HANDOVER_EXIT = 13  # D1: a hand-over leaves the run open; no smoke_result is written


def smoke_key_id(campaign: str, stage: str, arm: str) -> str:
    """The smoke's run key id (spec 1037): it carries the ``smoke-<stage>`` SCOPE in segment 2, so
    its budget/attempt namespace stays separate from the real run's ``<stage>``."""
    return f"{campaign}/smoke-{stage}/{arm}/0/{SMOKE_TASK}"


@dataclass(frozen=True)
class SmokePaths:
    scope: str
    key_id: str
    run_dir: Path
    state_in: Path
    result_path: Path


def smoke_paths(
    workspace: Path, *, campaign: str, stage: str, arm: str, rehearsal_id: str, n: int
) -> SmokePaths:
    """The scope, key id and on-disk paths of a smoke (spec 1037-1041). The key id carries the
    ``smoke-<stage>`` scope, while the run directory and the result file use the bare ``<stage>``:
    ``<W>/smoke/runs/<stage>/<arm>/a<n>`` and ``<W>/smoke/<stage>/<arm>-<rid>-<n>.json``."""
    run_dir = workspace / "smoke" / "runs" / stage / arm / f"a{n}"
    return SmokePaths(
        scope=f"smoke-{stage}",
        key_id=smoke_key_id(campaign, stage, arm),
        run_dir=run_dir,
        state_in=run_dir.parent / f"state-in-a{n}",
        result_path=workspace / "smoke" / stage / f"{arm}-{rehearsal_id}-{n}.json",
    )


def cost_mismatch(proxy: Mapping[str, Any]) -> str | None:
    """The D6 intra-run cost cross-check (spec 746-751), over a run's own ``proxy`` dict: not
    comparable if it has an estimated charge or no client cost; otherwise a mismatch if the proxy's
    known charge and the client cost disagree by more than max($0.01, 5 % of the client cost).
    Returns a reason, or None when comparable."""
    client = proxy.get("client_cost")
    if proxy.get("estimated", 0) > 0 or client is None:
        return "the run cost is not comparable (an estimated charge or no client cost)"
    known_usd = proxy.get("known", 0) / 1_000_000
    if abs(known_usd - client) > max(0.01, 0.05 * client):
        return "the proxy and client costs disagree (mismatch)"
    return None


def smoke_clean(
    outcome: RunOutcome, *, planned_model: str, planned_version: str, cost_must_match: bool
) -> tuple[bool, list[str]]:
    """Whether a finished smoke is clean, and why not (spec 1056-1059). Clean iff: the status is
    ``ok`` or ``agent_fail`` other than ``budget``/``timeout``; the model and Claude Code version
    are the planned ones; and the proxy saw no refusal, no stop and no estimated charge. For a
    measured arm (``cost_must_match``) the cost must also be comparable (no mismatch). Liveness is
    not a separate check: an accepted status already implies the arm was live (classify maps a
    not-live run to ``infra_fail/load``). A smoke with no ``d6`` (no proxy run) is never clean."""
    reasons: list[str] = []
    d6 = outcome.d6
    if d6 is None:
        return False, ["the smoke did not run through the proxy"]
    proxy = d6.proxy
    kind, sub = outcome.status
    if not (kind == "ok" or (kind == "agent_fail" and sub not in _UNCLEAN_AGENT_FAIL)):
        reasons.append(f"the status {kind}/{sub} is not a clean smoke")
    m = outcome.metrics
    if m is None or m.model != planned_model:
        reasons.append("the model is not the planned one")
    if m is None or m.claude_code_version != planned_version:
        reasons.append("the Claude Code version is not the planned one")
    if proxy.get("refusals"):
        reasons.append("the proxy refused a request")
    if proxy.get("stops"):
        reasons.append("the run has a stop")
    if proxy.get("estimated", 0) > 0:
        reasons.append("the run has an estimated charge")
    if cost_must_match:
        mismatch = cost_mismatch(proxy)
        if mismatch is not None:
            reasons.append(mismatch)
    return (not reasons, reasons)


def smoke_attempt(
    state: State,
    *,
    budget_id: str,
    key_id: str,
    rehearsal_id: str,
    is_baseline: bool,
    owner_approved_baseline: bool,
    owner_approved_retry: bool,
) -> int:
    """The attempt number ``n`` for a new smoke, after the gate (spec 1046-1053). ``n`` is 1 plus
    the ``run_open`` records with this key id over all rehearsal ids, so run directories and
    container names never repeat. Raises :class:`CliError` when the smoke is not allowed: a clean
    smoke already exists for this rehearsal id (no more are needed); a stop on the campaign is
    uncleared; this (stage, arm, rehearsal id) already has three attempts; a retry (the 2nd or 3rd
    attempt for the id) lacks ``owner_approved_retry``; or a non-baseline arm's first smoke lacks
    ``owner_approved_baseline``."""
    runs = state.runs
    all_n = sum(1 for r in runs.values() if r.key_id == key_id)
    same_id = sum(1 for r in runs.values() if r.key_id == key_id and r.rehearsal_id == rehearsal_id)
    has_clean = any(
        sr["clean"]
        and sr["rehearsal_id"] == rehearsal_id
        and (run := runs.get(rid)) is not None
        and run.key_id == key_id
        for rid, sr in state.smoke_results.items()
    )
    campaign = state.campaigns.get(budget_id)
    if has_clean:
        raise CliError("there is already a clean smoke for this rehearsal id")
    if campaign is not None and campaign.uncleared:
        raise CliError("a stop must be cleared before another smoke")
    if same_id >= 3:
        raise CliError("this (stage, arm, rehearsal id) already has three attempts")
    if same_id >= 1 and not owner_approved_retry:
        raise CliError("a retry (the 2nd or 3rd attempt) needs --owner-approved-retry")
    if same_id == 0 and not is_baseline and not owner_approved_baseline:
        raise CliError("a non-baseline arm's first smoke needs --owner-approved-baseline")
    return all_n + 1


def run_smoke(
    budget: Budget,
    backend: Backend,
    req: RunRequest,
    *,
    planned_model: str,
    planned_version: str,
    cost_must_match: bool,
    result_path: Path,
) -> int:
    """Run one smoke through the proxy backend, record its ``smoke_result`` and write the readable
    JSON copy; return the exit code (spec 1046, 1055-1059). The run opens, forwards and closes
    inside ``backend.run``; a ``RunNotOpened`` (nothing opened) maps to exit 3 (too little left) or
    13 (hand-over) or a :class:`CliError` (a setup error the owner must fix), and a ``HandOver``
    during the run leaves it open with no ``smoke_result`` (exit 13). Otherwise the run closed, so
    its ``smoke_result`` is written against the run located by ``(key_id, attempt)``; a record the
    engine refuses counts as not clean. Exit 0 if clean, 1 if not."""
    try:
        outcome = backend.run(req)
    except RunNotOpened as exc:
        if exc.paused_budget:
            return EXIT_CODES["paused_budget"]
        if exc.handover:
            return HANDOVER_EXIT
        raise CliError(f"the smoke run_open was refused: {exc}") from exc
    except HandOver as exc:
        raise CliError(
            f"the smoke handed over for recovery; the run is left open ({exc})", HANDOVER_EXIT
        ) from exc
    clean, reasons = smoke_clean(
        outcome,
        planned_model=planned_model,
        planned_version=planned_version,
        cost_must_match=cost_must_match,
    )
    state = budget.view()
    run = next(
        (r for r in state.runs.values() if r.key_id == req.key_id and r.attempt == req.attempt),
        None,
    )
    if run is None:
        # spec 1056: a smoke with no smoke_result record (here, no run to attach one to) is not
        # clean. Only reachable if the backend returned an outcome without an open run.
        clean, reasons = False, [*reasons, "no run record for the smoke; it cannot be clean"]
    else:
        try:
            budget.write(
                lambda _s: {
                    "kind": "smoke_result",
                    "budget_id": run.budget_id,
                    "run_id": run.run_id,
                    "clean": clean,
                    "reasons": reasons,
                    "rehearsal_id": req.rehearsal_id,
                }
            )
        except RecordRefused as exc:
            clean, reasons = False, [*reasons, f"the smoke_result record was refused: {exc}"]
    # For a competitor arm the cost comparison is only reported, never enforced (spec 1060): the
    # mismatch reason (if any) goes in the JSON copy, never in the clean verdict.
    cost_note = (
        cost_mismatch(outcome.d6.proxy) if not cost_must_match and outcome.d6 is not None else None
    )
    _write_result(result_path, outcome, req, clean=clean, reasons=reasons, cost_note=cost_note)
    return 0 if clean else 1


def _write_result(
    path: Path,
    outcome: RunOutcome,
    req: RunRequest,
    *,
    clean: bool,
    reasons: list[str],
    cost_note: str | None = None,
) -> None:
    """The readable JSON copy of a smoke (spec 1055: only a copy; the journal record decides)."""
    summary: dict[str, Any] = {
        "clean": clean,
        "reasons": reasons,
        "status": list(outcome.status),
        "key_id": req.key_id,
        "attempt": req.attempt,
        "rehearsal_id": req.rehearsal_id,
        "wall_s": round(outcome.wall_s, 3),
    }
    if outcome.d6 is not None:
        summary["cost"] = {
            k: outcome.d6.proxy.get(k) for k in ("known", "estimated", "client_cost")
        }
    if cost_note is not None:  # a competitor arm's reported-only cost comparison
        summary["cost_note"] = cost_note
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
