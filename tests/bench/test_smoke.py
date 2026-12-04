"""Paid smoke (D9c): the clean-decision and the cost cross-check (pure functions)."""

from __future__ import annotations

from typing import Any

from bench import smoke
from bench.backends import RunOutcome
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
