"""D6 status mapping `apply_d6` (E4 proxy outcomes, Task 2)."""

from __future__ import annotations

from typing import Any

from bench import outcomes as oc
from bench.classify import RunStatus
from bench.proxy import ProxyReport

OK: RunStatus = ("ok", "success")
AUTH: RunStatus = ("infra_fail", "auth")
RATE: RunStatus = ("infra_fail", "rate")
API: RunStatus = ("infra_fail", "api")
UNKNOWN: RunStatus = ("infra_fail", "unknown")
LOAD: RunStatus = ("infra_fail", "load")
LEAK: RunStatus = ("infra_fail", "leak")
TIMEOUT: RunStatus = ("agent_fail", "timeout")
WRAPPER: RunStatus = ("infra_fail", "proxy")


def _report(**kw: Any) -> ProxyReport:
    base: dict[str, Any] = {
        "run_id": "r",
        "known": 0,
        "estimated": 0,
        "cap_hit": False,
        "cut_off": None,
        "stops": (),
        "requests": 1,
        "successes": 1,
        "last_failure": None,
        "refusals": {},
        "probes": 0,
        "charges": {},
        "betas": frozenset(),
        "betas_overflow": False,
        "observed": None,
    }
    base.update(kw)
    return ProxyReport(**base)


def _d6(s0: RunStatus, report: ProxyReport, **flags: bool) -> tuple[RunStatus, str | None]:
    base = {
        "leaked": False,
        "backstop": False,
        "unsafe": False,
        "bad_bookkeeping": False,
        "live": True,
    }
    base.update(flags)
    return oc.apply_d6(s0, report, **base)  # type: ignore[arg-type]


# row 1: a leak / backstop / unsafe / bad bookkeeping keeps S0 (and wins over internal)
def test_row1_keeps_s0_for_each_flag() -> None:
    for flag in ("leaked", "backstop", "unsafe", "bad_bookkeeping"):
        assert _d6(LEAK, _report(), **{flag: True}) == (LEAK, None)


def test_row1_wins_over_internal() -> None:
    assert _d6(LEAK, _report(stops=("internal",)), leaked=True) == (LEAK, None)


# row 2: an internal proxy error -> infra_fail/proxy "internal", wins over billing/cap
def test_row2_internal() -> None:
    assert _d6(OK, _report(stops=("internal",))) == (("infra_fail", "proxy"), "internal")


def test_row2_internal_wins_over_cutoff_and_cap() -> None:
    r = _report(stops=("internal",), cut_off="provider", cap_hit=True)
    assert _d6(OK, r) == (("infra_fail", "proxy"), "internal")


# row 3: a cut_off, or a provider spending stop without cap_hit when S0 is not graded
def test_row3_cutoff_each_reason() -> None:
    for reason in ("provider", "overcharge", "scope"):
        assert _d6(OK, _report(cut_off=reason)) == (("infra_fail", "billing"), reason)


def test_row3_provider_spending_stop_without_cap_when_not_graded() -> None:
    r = _report(stops=("provider",), cap_hit=False)
    assert _d6(UNKNOWN, r) == (("infra_fail", "billing"), "provider")


def test_row3_provider_stop_ignored_when_s0_graded() -> None:
    # S0 graded + a provider stop but no cut_off and no cap_hit -> not billing (row 8 keeps S0)
    assert _d6(OK, _report(stops=("provider",))) == (OK, None)


def test_row3_overcharge_stop_without_cutoff_keeps_s0() -> None:
    # an overcharge is NOT a "provider spending stop" (spec D6: stopped_budget vs stopped_billing):
    # the request completed (that is how the overcharge was measured), so the run keeps its graded
    # S0; the overcharge stop ends the campaign separately. Only an overcharge cut_off is billing.
    assert _d6(OK, _report(stops=("overcharge",))) == (OK, None)
    assert _d6(OK, _report(cut_off="overcharge")) == (("infra_fail", "billing"), "overcharge")


# rows 4 and 5: a cap hit
def test_row4_cap_hit_with_load_is_load() -> None:
    assert _d6(LOAD, _report(cap_hit=True)) == (LOAD, None)


def test_row5_cap_hit_is_budget_even_after_timeout() -> None:
    assert _d6(TIMEOUT, _report(cap_hit=True)) == (("agent_fail", "budget"), None)
    assert _d6(OK, _report(cap_hit=True)) == (("agent_fail", "budget"), None)


def test_row4_cap_hit_not_live_is_load_even_when_s0_masks_it() -> None:
    # a not-live capped run whose final result also carried a 401/429 is classified auth/rate by
    # classify (which runs before its not-live check), masking the not-live; row 4 must still fire
    assert _d6(AUTH, _report(cap_hit=True), live=False) == (LOAD, None)
    assert _d6(OK, _report(cap_hit=True), live=False) == (LOAD, None)
    # a live capped run is still graded budget
    assert _d6(OK, _report(cap_hit=True), live=True) == (("agent_fail", "budget"), None)


# row 6: corroboration of auth/rate/api, and the unknown+local-refusal case
def test_row6_uncorroborated_when_last_failure_does_not_match() -> None:
    assert _d6(AUTH, _report(last_failure="api")) == (("infra_fail", "proxy"), "uncorroborated")
    assert _d6(RATE, _report(last_failure=None)) == (("infra_fail", "proxy"), "uncorroborated")


def test_row6_refused_when_last_failure_is_a_local_refusal() -> None:
    assert _d6(API, _report(last_failure="refused")) == (("infra_fail", "proxy"), "refused")
    assert _d6(UNKNOWN, _report(last_failure="refused")) == (("infra_fail", "proxy"), "refused")


def test_row6_matching_upstream_failure_keeps_s0() -> None:
    # auth corroborated by an upstream auth failure -> not row 6; falls through to row 8
    assert _d6(AUTH, _report(last_failure="auth")) == (AUTH, None)


# row 7: a graded run that never got a 2xx
def test_row7_no_route() -> None:
    assert _d6(OK, _report(successes=0)) == (("infra_fail", "proxy"), "no_route")
    assert _d6(TIMEOUT, _report(successes=0)) == (("infra_fail", "proxy"), "no_route")


# row 8: otherwise S0; a wrapper arm's infra_fail/proxy gets reason "wrapper"
def test_row8_graded_run_untouched() -> None:
    assert _d6(OK, _report(successes=1)) == (OK, None)


def test_row8_wrapper_reason() -> None:
    assert _d6(WRAPPER, _report(successes=1)) == (WRAPPER, "wrapper")


# --- d6_outcome: the end-record status + proxy object + cost_source/run_cost ---------------


def _outcome(
    s0: RunStatus, report: ProxyReport, *, client_cost: float | None = 0.05, **flags: bool
) -> oc.D6End:
    base = {
        "leaked": False,
        "backstop": False,
        "unsafe": False,
        "bad_bookkeeping": False,
        "live": True,
    }
    base.update(flags)
    return oc.d6_outcome(s0, report, client_cost=client_cost, **base)  # type: ignore[arg-type]


def test_d6_outcome_graded_run_client_cost() -> None:
    end = _outcome(OK, _report(successes=1, known=4200, models=frozenset({"m"})), client_cost=0.05)
    assert end.status == OK
    assert end.cost_source == "client" and end.run_cost == 0.05
    assert end.proxy["client_cost"] == 0.05 and end.proxy["known"] == 4200
    assert end.proxy["internal"] is False and end.proxy["proxy_reason"] is None
    assert end.proxy["models"] == ["m"] and end.proxy["cap_hit"] is False


def test_d6_outcome_row5_null_cost_falls_back_to_proxy_charges() -> None:
    end = _outcome(OK, _report(cap_hit=True, known=5_500_000), client_cost=None)
    assert end.status == ("agent_fail", "budget")
    assert end.cost_source == "proxy" and end.run_cost == 5.5  # known / 1e6 USD
    assert end.proxy["client_cost"] is None


def test_d6_outcome_row5_with_cost_stays_client() -> None:
    end = _outcome(OK, _report(cap_hit=True, known=9), client_cost=0.08)
    assert end.status == ("agent_fail", "budget")
    assert end.cost_source == "client" and end.run_cost == 0.08


def test_d6_outcome_internal_sets_flag_and_reason() -> None:
    end = _outcome(OK, _report(stops=("internal",)), client_cost=0.01)
    assert end.status == ("infra_fail", "proxy")
    assert end.proxy["internal"] is True and end.proxy["proxy_reason"] == "internal"


def test_d6_outcome_cutoff_billing() -> None:
    end = _outcome(OK, _report(cut_off="provider"), client_cost=0.01)
    assert end.status == ("infra_fail", "billing")
    assert end.proxy["proxy_reason"] == "provider" and end.proxy["cut_off"] == "provider"


def test_d6_outcome_internal_flag_set_even_under_row1() -> None:
    # a leaked run keeps S0 (row 1) but the internal flag still records the internal error
    end = _outcome(LEAK, _report(stops=("internal", "key_leak")), leaked=True, client_cost=0.01)
    assert end.status == LEAK and end.proxy["internal"] is True


# --- integration: the five scenario types through the full d6_outcome pipeline -------------


def test_d6_outcome_scenarios_end_to_end() -> None:
    cases = [
        ("graded", OK, _report(successes=1), 0.05, OK, "client", None, False),
        (
            "capped",
            OK,
            _report(cap_hit=True, known=3_000_000),
            None,
            ("agent_fail", "budget"),
            "proxy",
            None,
            False,
        ),
        (
            "internal",
            OK,
            _report(stops=("internal",)),
            0.02,
            ("infra_fail", "proxy"),
            "client",
            "internal",
            True,
        ),
        (
            "cut_off",
            OK,
            _report(cut_off="overcharge"),
            0.02,
            ("infra_fail", "billing"),
            "client",
            "overcharge",
            False,
        ),
        (
            "refused",
            API,
            _report(last_failure="refused"),
            0.02,
            ("infra_fail", "proxy"),
            "client",
            "refused",
            False,
        ),
    ]
    for name, s0, report, cc, status, source, reason, internal in cases:
        end = _outcome(s0, report, client_cost=cc)
        assert end.status == status, name
        assert end.cost_source == source, name
        assert end.proxy["proxy_reason"] == reason, name
        assert end.proxy["internal"] is internal, name
