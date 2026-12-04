"""D6 outcome mapping: turn a run's `S0` status (from `classify`) plus its in-memory `ProxyReport`
into the final E4 status and the reason stored at ``end.proxy.proxy_reason``.

`apply_d6` is a pure function (spec D6, status rows 1-8, first match wins). It never writes; the
caller supplies the row-1 inputs (leak/backstop/unsafe/bookkeeping) that it already knows from the
teardown, and reads everything else from the report. The ``internal`` **flag** on ``end.proxy`` is
derived separately from ``report.stops`` (even under row 1); this function only decides the status
and reason."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bench.classify import RunStatus
from bench.proxy import ProxyReport

_CORROBORATED = {"auth", "rate", "api"}  # S0 sub-statuses a matching upstream failure supports


def apply_d6(
    s0: RunStatus,
    report: ProxyReport,
    *,
    leaked: bool,
    backstop: bool,
    unsafe: bool,
    bad_bookkeeping: bool,
    live: bool,
) -> tuple[RunStatus, str | None]:
    """The D6 status and ``proxy_reason`` for a proxy run. First matching row wins. ``live`` is the
    run's liveness (``collect_outcome``'s ``is_live``): row 4 needs it because a not-live capped run
    whose final result also carries an auth/rate/api error is classified auth/rate/api by
    ``classify`` (which runs before its not-live check), masking the not-live — so row 4 cannot rely
    on ``S0 == load`` alone (spec D6 rows 4/5; the budget grade requires a live arm, line 706)."""
    graded = s0[0] in ("ok", "agent_fail")

    # row 1 — a leak hit, a backstop kill, unsafe outputs or failed bookkeeping keep S0 as today
    if leaked or backstop or unsafe or bad_bookkeeping:
        return s0, None

    # row 2 — an internal proxy error (wins over every later row; the flag is set even under row 1)
    if "internal" in report.stops:
        return ("infra_fail", "proxy"), "internal"

    # row 3 — a cut_off, or a provider spending stop without a cap_hit when S0 is not graded
    if report.cut_off is not None:
        return ("infra_fail", "billing"), report.cut_off
    if "provider" in report.stops and not report.cap_hit and not graded:
        return ("infra_fail", "billing"), "provider"

    # rows 4 and 5 — a cap hit
    if report.cap_hit:
        # row 4: load problems (S0 == load) or an arm that is not live -> not graded
        if s0 == ("infra_fail", "load") or not live:
            return ("infra_fail", "load"), None
        return ("agent_fail", "budget"), None  # row 5: graded, even after an OOM or timeout

    # row 6 — corroboration of auth/rate/api, and the unknown + local-refusal case
    if s0[0] == "infra_fail" and s0[1] in _CORROBORATED and report.last_failure != s0[1]:
        reason = "refused" if report.last_failure == "refused" else "uncorroborated"
        return ("infra_fail", "proxy"), reason
    if s0 == ("infra_fail", "unknown") and report.last_failure == "refused":
        return ("infra_fail", "proxy"), "refused"

    # row 7 — a graded run that never got a 2xx /v1/messages response measured nothing
    if graded and report.successes == 0:
        return ("infra_fail", "proxy"), "no_route"

    # row 8 — otherwise S0; a wrapper arm's existing infra_fail/proxy carries reason "wrapper"
    if s0 == ("infra_fail", "proxy"):
        return s0, "wrapper"
    return s0, None


@dataclass(frozen=True)
class D6End:
    """The D6 fields an `end` record carries for a proxy run: the final status, the `run_cost`
    (USD float) with its `cost_source`, and the `proxy` object (spec D6, end of section)."""

    status: RunStatus
    run_cost: float | None
    cost_source: str  # "client" or "proxy"
    proxy: dict[str, Any]


def d6_outcome(
    s0: RunStatus,
    report: ProxyReport,
    *,
    client_cost: float | None,
    leaked: bool,
    backstop: bool,
    unsafe: bool,
    bad_bookkeeping: bool,
    live: bool,
    all_stops: tuple[str, ...] | None = None,
) -> D6End:
    """Assemble the D6 `end`-record fields for a proxy run: the `apply_d6` status/reason, the
    `proxy` object, and `run_cost`/`cost_source`. `client_cost` is the caller's `run_cost(m)` (a USD
    float or None). `run_cost` is `client_cost`, except a row-5 (`agent_fail/budget`) run whose
    `client_cost` is null falls back to the known proxy charges in USD (`report.known / 1e6`).
    `all_stops` is the run's full stop list in journal order (the proxy's, then the leak scan's that
    the backend appends); `end.proxy["stops"]` copies it so a normal leak never counts as a journal
    mismatch (D1 line 83). When omitted, only the proxy's own stops are recorded."""
    status, reason = apply_d6(
        s0,
        report,
        leaked=leaked,
        backstop=backstop,
        unsafe=unsafe,
        bad_bookkeeping=bad_bookkeeping,
        live=live,
    )
    if status == ("agent_fail", "budget") and client_cost is None:
        run_cost: float | None = report.known / 1_000_000
        cost_source = "proxy"
    else:
        run_cost = client_cost
        cost_source = "client"
    proxy = {
        "requests": report.requests,
        "probes": report.probes,
        "refusals": dict(report.refusals),
        "models": sorted(report.models),
        "betas": sorted(report.betas),
        "client_cost": client_cost,
        "known": report.known,
        "estimated": report.estimated,
        "cap_hit": report.cap_hit,
        "cut_off": report.cut_off,
        "stops": list(all_stops) if all_stops is not None else list(report.stops),
        "internal": "internal" in report.stops,
        "proxy_reason": reason,
    }
    return D6End(status=status, run_cost=run_cost, cost_source=cost_source, proxy=proxy)
