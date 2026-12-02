"""D6 outcome mapping: turn a run's `S0` status (from `classify`) plus its in-memory `ProxyReport`
into the final E4 status and the reason stored at ``end.proxy.proxy_reason``.

`apply_d6` is a pure function (spec D6, status rows 1-8, first match wins). It never writes; the
caller supplies the row-1 inputs (leak/backstop/unsafe/bookkeeping) that it already knows from the
teardown, and reads everything else from the report. The ``internal`` **flag** on ``end.proxy`` is
derived separately from ``report.stops`` (even under row 1); this function only decides the status
and reason."""

from __future__ import annotations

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
) -> tuple[RunStatus, str | None]:
    """The D6 status and ``proxy_reason`` for a proxy run. First matching row wins."""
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
        if s0 == ("infra_fail", "load"):  # classify collapses load problems / not live to load
            return ("infra_fail", "load"), None
        return ("agent_fail", "budget"), None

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
