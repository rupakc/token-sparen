"""Paid smoke (D9c): the clean-decision, the attempt gate, and `bench smoke`'s orchestration.

A smoke is one ungraded proxy run of ``django__django-9296`` charged to the ``smoke-<stage>`` scope.
It never feeds screening/power/gate/report; its charge sets the ``R`` floor for ``stage_fixed`` and
a clean smoke per arm (with the current rehearsal id) gates a real ``run`` (spec 1035-1062).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bench.backends import RunOutcome

# The two measured arms whose smoke cost must be comparable (spec 1059); competitors report-only.
MEASURED_ARMS = frozenset({"baseline", "token-sparen"})
# a status is a clean smoke if ok, or agent_fail other than these two (spec 1057)
_UNCLEAN_AGENT_FAIL = frozenset({"budget", "timeout"})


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
