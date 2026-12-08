"""Paid smoke (D9c): the clean-decision, the cost cross-check and the attempt gate."""

from __future__ import annotations

from typing import Any

import pytest

from bench import smoke
from bench.backends import RunOutcome
from bench.budget import Campaign, Run, State
from bench.credentials import CliError
from bench.outcomes import D6End
from bench.streamjson import RunMetrics

MODEL, VERSION = "claude-sonnet-5-5", "1.2.3"


def _proxy(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "refusals": {},
        "stops": [],
        "estimated": 0,
        "known": 5000,  # $0.005 micro-USD
        "client_cost": 0.005,
    }
    base.update(kw)
    return base


def _outcome(
    status: tuple[str, str] = ("ok", "success"), *, model: str = MODEL, **proxy: Any
) -> RunOutcome:
    d6 = D6End(status=status, run_cost=0.005, cost_source="client", proxy=_proxy(**proxy))
    return RunOutcome(
        status, RunMetrics(model=model, claude_code_version=VERSION), "", None, 1.0, [], d6=d6
    )


def _clean(outcome: RunOutcome, *, cost: bool = True) -> tuple[bool, list[str]]:
    return smoke.smoke_clean(
        outcome, planned_model=MODEL, planned_version=VERSION, cost_must_match=cost
    )


def test_a_clean_smoke() -> None:
    assert _clean(_outcome()) == (True, [])


def test_agent_fail_context_is_clean_but_budget_and_timeout_are_not() -> None:
    assert _clean(_outcome(("agent_fail", "context")))[0]
    assert not _clean(_outcome(("agent_fail", "budget")))[0]
    assert not _clean(_outcome(("agent_fail", "timeout")))[0]
    assert not _clean(_outcome(("infra_fail", "proxy")))[0]


def test_wrong_model_or_version_is_unclean() -> None:
    assert not _clean(_outcome(model="other-model"))[0]


def test_refusal_stop_or_estimated_is_unclean() -> None:
    assert not _clean(_outcome(refusals={"tool": 1}))[0]
    assert not _clean(_outcome(stops=["key_leak"]))[0]
    assert not _clean(_outcome(estimated=100))[0]


def test_cost_mismatch_only_fails_a_measured_arm() -> None:
    far = {"known": 5_000_000, "client_cost": 0.005}  # $5 known vs $0.005 client
    assert not _clean(_outcome(**far), cost=True)[0]  # measured: mismatch fails clean
    assert _clean(_outcome(**far), cost=False)[0]  # competitor: reported only, still clean


def test_no_proxy_report_is_never_clean() -> None:
    bare = RunOutcome(("ok", "success"), None, "", None, 1.0, [])
    assert smoke.smoke_clean(
        bare, planned_model=MODEL, planned_version=VERSION, cost_must_match=True
    ) == (
        False,
        ["the smoke did not run through the proxy"],
    )


def test_cost_mismatch_helper() -> None:
    assert smoke.cost_mismatch(_proxy()) is None
    assert smoke.cost_mismatch(_proxy(estimated=50)) is not None  # an estimated charge
    assert smoke.cost_mismatch(_proxy(client_cost=None)) is not None  # no client cost
    assert smoke.cost_mismatch(_proxy(known=5_000_000)) is not None  # far apart


# --- the attempt gate (Task 2) ----------------------------------------------------------------

KEY = "C/smoke-screening/baseline/0/django__django-9296"
NB_KEY = "C/smoke-screening/comp/0/django__django-9296"
RID = "a" * 64


def _run(rid: str, key_id: str = KEY, rehearsal_id: str = RID) -> Run:
    return Run(
        run_id=rid,
        budget_id="b",
        scope="smoke-screening",
        key_id=key_id,
        attempt=0,
        run_dir="",
        r=5,
        m=0,
        cap=100,
        rehearsal_id=rehearsal_id,
        fingerprint="f",
    )


def _state(
    *runs: Run, smokes: tuple[dict[str, Any], ...] = (), uncleared: dict[str, str] | None = None
) -> State:
    st = State(host_id="h", salt="s")
    camp = Campaign(budget_id="b", campaign="C", workspace="/w", workspace_sha256="x")
    camp.uncleared = dict(uncleared or {})
    st.campaigns["b"] = camp
    for r in runs:
        st.runs[r.run_id] = r
    for sr in smokes:
        st.smoke_results[sr["run_id"]] = sr
    return st


def _attempt(
    st: State,
    *,
    key_id: str = KEY,
    is_baseline: bool = True,
    retry: bool = False,
    baseline: bool = False,
) -> int:
    return smoke.smoke_attempt(
        st,
        budget_id="b",
        key_id=key_id,
        rehearsal_id=RID,
        is_baseline=is_baseline,
        owner_approved_baseline=baseline,
        owner_approved_retry=retry,
    )


def test_first_baseline_smoke_is_attempt_one() -> None:
    assert _attempt(_state()) == 1


def test_second_attempt_needs_the_retry_flag() -> None:
    st = _state(_run("r1"))
    with pytest.raises(CliError):
        _attempt(st)
    assert _attempt(st, retry=True) == 2


def test_at_most_three_attempts_per_rehearsal_id() -> None:
    st = _state(_run("r1"), _run("r2"), _run("r3"))
    with pytest.raises(CliError):
        _attempt(st, retry=True)


def test_a_clean_smoke_for_the_id_blocks_more() -> None:
    sr = {"run_id": "r1", "clean": True, "reasons": [], "rehearsal_id": RID}
    st = _state(_run("r1"), smokes=(sr,))
    with pytest.raises(CliError):
        _attempt(st, retry=True)


def test_non_baseline_first_smoke_needs_the_baseline_flag() -> None:
    st = _state()
    with pytest.raises(CliError):
        _attempt(st, key_id=NB_KEY, is_baseline=False)
    assert _attempt(st, key_id=NB_KEY, is_baseline=False, baseline=True) == 1


def test_an_uncleared_stop_refuses() -> None:
    st = _state(uncleared={"stop1": "key_leak"})
    with pytest.raises(CliError):
        _attempt(st)


def test_n_counts_run_open_over_all_rehearsal_ids() -> None:
    # a prior run with a DIFFERENT rehearsal id still bumps n (dir/container uniqueness),
    # though it is not an attempt against THIS id (so no retry flag is needed).
    st = _state(_run("r1", rehearsal_id="b" * 64))
    assert _attempt(st) == 2


# --- paths / key id (Task 3b, the stage asymmetry) --------------------------------------------


def test_smoke_key_id_carries_the_smoke_scope() -> None:
    assert smoke.smoke_key_id("C", "screening", "baseline") == (
        "C/smoke-screening/baseline/0/django__django-9296"
    )


def test_smoke_paths_key_id_uses_the_scope_but_dirs_use_the_bare_stage() -> None:
    from pathlib import Path

    p = smoke.smoke_paths(
        Path("/w"), campaign="C", stage="screening", arm="baseline", rehearsal_id="a" * 64, n=2
    )
    assert p.scope == "smoke-screening"
    assert p.key_id == "C/smoke-screening/baseline/0/django__django-9296"
    # the run dir and result file use the BARE stage, not the smoke- scope
    assert p.run_dir == Path("/w/smoke/runs/screening/baseline/a2")
    assert p.state_in == Path("/w/smoke/runs/screening/baseline/state-in-a2")
    assert p.result_path == Path(f"/w/smoke/screening/baseline-{'a' * 64}-2.json")
